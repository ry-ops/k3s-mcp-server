#!/usr/bin/env python3
"""
K3s MCP Server

An MCP server for interacting with Kubernetes (K3s) clusters.
Provides comprehensive tools for managing pods, deployments, services, nodes, and more.

GitHub: https://github.com/ry-ops/k3s-mcp-server
Documentation: https://github.com/ry-ops/k3s-mcp-server#readme

Configuration via environment variables:
    KUBECONFIG: Path to kubeconfig file (default: ~/.kube/config); the cluster active at startup
    K3S_KUBECONFIG_DIR: Folder of kubeconfigs that use_cluster switches between (default: ~/.kube/clusters)
    K3S_DEFAULT_NAMESPACE: Default namespace for operations (default: default)
    K3S_DEBUG: Enable debug logging (default: false)
    K3S_PROVISIONING: Enable plan_cluster and create_cluster, which run commands over SSH (default: false)
    K3S_READ_ONLY: Offer only the tools that read, never the ones that change the cluster (default: false)
    K3S_REQUEST_TIMEOUT: Seconds before a Kubernetes API request gives up; 0 waits forever (default: 30)

Author: ry-ops
License: MIT
Version: 1.8.0
"""

import asyncio
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import mcp.server.stdio
import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.exceptions import NotFoundError, ResourceNotFoundError
from kubernetes.stream import stream
from kubernetes.utils import parse_quantity
from mcp.server import Server, ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS,
    CallToolRequestParams,
    CallToolResult,
    GetPromptRequestParams,
    GetPromptResult,
    ListPromptsResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    PaginatedRequestParams,
    Prompt,
    PromptArgument,
    PromptMessage,
    ReadResourceRequestParams,
    ReadResourceResult,
    Resource,
    ResourceTemplate,
    TextContent,
    TextResourceContents,
    Tool,
    ToolAnnotations,
)

from k3s_mcp_server import __version__, provision, resources
from k3s_mcp_server.api import (
    API_HANDLERS,
    API_TOOLS,
    DESTRUCTIVE_TOOLS,
    IDEMPOTENT_TOOLS,
    LIST_LIMIT,
    READ_ONLY_TOOLS,
    ApiCoverageMixin,
    add_note,
    apply_request_timeout,
    collect_notes,
    redact_env,
    report_progress,
    set_progress,
)
from k3s_mcp_server.schemas import output_schema, structured

# Configuration
KUBECONFIG = os.getenv("KUBECONFIG", str(Path.home() / ".kube" / "config"))
KUBECONFIG_DIR = os.path.expanduser(
    os.getenv("K3S_KUBECONFIG_DIR", str(Path.home() / ".kube" / "clusters")))
DEFAULT_NAMESPACE = os.getenv("K3S_DEFAULT_NAMESPACE", "default")
DEBUG = os.getenv("K3S_DEBUG", "false").lower() == "true"
# Building clusters runs root commands over SSH with the user's key, outside any
# kubeconfig's RBAC, so those tools are opt-in
PROVISIONING = os.getenv("K3S_PROVISIONING", "false").lower() == "true"
# Hide and refuse every tool that changes the cluster
READ_ONLY = os.getenv("K3S_READ_ONLY", "false").lower() == "true"

# Field manager name recorded on objects changed by server-side apply
FIELD_MANAGER = "k3s-mcp-server"

# Anchored regex for Kubernetes role label parsing
_ROLE_LABEL_RE = re.compile(r'^node-role\.kubernetes\.io/(.+)$')


class K3sClient(ApiCoverageMixin):
    """
    Client for interacting with Kubernetes (K3s) cluster.

    Handles kubeconfig loading and provides high-level API methods.
    """

    def __init__(self):
        """Initialize the Kubernetes client for the startup cluster."""
        self.kubeconfig_path = KUBECONFIG
        self.cluster_name = self._startup_name()
        self._load_config()

        if DEBUG:
            print(f"K3s MCP Server initialized with kubeconfig: {self.kubeconfig_path}", file=sys.stderr)

    def _load_config(self):
        """
        Load the startup kubeconfig. On failure the server still starts, with
        load_error set, so the client gets a tool error that explains it (and
        list_clusters and use_cluster still work) instead of a dead pipe.
        """
        self.load_error: str | None = None
        self.api_client = None
        self._dynamic = None
        if not os.path.exists(self.kubeconfig_path):
            self.load_error = (f"Kubeconfig not found at {self.kubeconfig_path}; set KUBECONFIG "
                               "to the right path, or pick a cluster with use_cluster")
        else:
            try:
                self._connect(config.new_client_from_config(config_file=self.kubeconfig_path))
                print(f"Loaded kubeconfig from: {self.kubeconfig_path}", file=sys.stderr)
            except Exception as e:
                self.load_error = f"Can't load kubeconfig {self.kubeconfig_path}: {e}"
        if self.load_error:
            print(f"Error: {self.load_error}", file=sys.stderr)

    def _connect(self, api_client) -> None:
        """Point every API client at one cluster's ApiClient."""
        apply_request_timeout(api_client)
        self.api_client = api_client
        self.core_v1 = client.CoreV1Api(api_client)
        self.apps_v1 = client.AppsV1Api(api_client)
        self.batch_v1 = client.BatchV1Api(api_client)
        self.networking_v1 = client.NetworkingV1Api(api_client)
        self.custom_objects = client.CustomObjectsApi(api_client)
        self._dynamic = None

    # Clusters ---------------------------------------------------------------

    @staticmethod
    def _startup_name() -> str:
        """Name for the KUBECONFIG cluster: its file name without the extension."""
        return os.path.splitext(os.path.basename(KUBECONFIG))[0] or "startup"

    @staticmethod
    def _folder_clusters() -> dict[str, str]:
        """Kubeconfigs in K3S_KUBECONFIG_DIR, by name. Admin kubeconfigs are skipped
        so switching clusters can never swap a scoped identity for an admin one."""
        found: dict[str, str] = {}
        if not os.path.isdir(KUBECONFIG_DIR):
            return found
        for entry in sorted(os.listdir(KUBECONFIG_DIR)):
            name, ext = os.path.splitext(entry)
            if ext in (".yaml", ".yml") and not name.endswith("-admin"):
                found[name] = os.path.join(KUBECONFIG_DIR, entry)
        return found

    def _all_clusters(self) -> dict[str, str]:
        """The folder's clusters plus the startup KUBECONFIG, by name."""
        clusters = self._folder_clusters()
        startup = os.path.realpath(KUBECONFIG)
        if not any(os.path.realpath(p) == startup for p in clusters.values()):
            name = self._startup_name()
            clusters = {(name if name not in clusters else "startup"): KUBECONFIG, **clusters}
        return clusters

    def multi_cluster(self) -> bool:
        """True when more than one cluster is available, so results should name theirs."""
        return len(self._all_clusters()) > 1

    @staticmethod
    def _describe_kubeconfig(path: str) -> dict[str, Any]:
        """Server and namespace of a kubeconfig's current context. No credentials."""
        try:
            with open(path) as f:
                kc = yaml.safe_load(f) or {}
            current = kc.get("current-context")
            ctx = next((c.get("context", {}) for c in kc.get("contexts") or []
                        if c.get("name") == current), {})
            cluster = next((c.get("cluster", {}) for c in kc.get("clusters") or []
                            if c.get("name") == ctx.get("cluster")), {})
            info: dict[str, Any] = {"server": cluster.get("server"),
                                    "namespace": ctx.get("namespace")}
        except (OSError, yaml.YAMLError) as e:
            return {"error": f"Can't read kubeconfig: {e}"}
        if os.stat(path).st_mode & 0o077:
            info["warning"] = "File is readable by other users; chmod 600 it"
        return info

    async def list_clusters(self) -> dict[str, Any]:
        """List the clusters use_cluster can switch to, and which one is active."""
        active = os.path.realpath(self.kubeconfig_path)
        startup = os.path.realpath(KUBECONFIG)
        return {
            "folder": KUBECONFIG_DIR,
            "active": self.cluster_name,
            "clusters": [
                {
                    "name": name,
                    "active": os.path.realpath(path) == active,
                    "startup": os.path.realpath(path) == startup,
                    **self._describe_kubeconfig(path),
                }
                for name, path in self._all_clusters().items()
            ],
        }

    async def use_cluster(self, name: str) -> dict[str, Any]:
        """
        Switch every later call to another cluster, without a restart.

        Connects and checks the API server first; if that fails, the current
        cluster stays active.
        """
        clusters = self._all_clusters()
        path = clusters.get(name)
        if path is None:
            raise Exception(f"No cluster named {name!r}; available: {', '.join(clusters) or 'none'}")
        try:
            api_client = apply_request_timeout(config.new_client_from_config(config_file=path))
            version = client.VersionApi(api_client).get_code()
        except Exception as e:
            raise Exception(f"Couldn't connect to {name}, so {self.cluster_name} stays active: {e}") from e

        previous = self.cluster_name
        self._connect(api_client)
        self.load_error = None
        self.kubeconfig_path = path
        self.cluster_name = name
        return {
            "active": name,
            "previous": previous,
            "server": self._describe_kubeconfig(path).get("server"),
            "version": version.git_version,
            "status": f"Switched from {previous} to {name}; later calls go to {name}",
        }

    def _format_pod_info(self, pod) -> dict[str, Any]:
        """Format pod information for display."""
        return {
            "name": pod.metadata.name,
            "namespace": pod.metadata.namespace,
            "status": self._pod_status(pod),
            "phase": pod.status.phase,
            "restarts": sum(cs.restart_count for cs in pod.status.container_statuses or []),
            "node": pod.spec.node_name,
            "pod_ip": pod.status.pod_ip,
            "host_ip": pod.status.host_ip,
            "containers": [
                {
                    "name": c.name,
                    "image": c.image,
                    "ready": next((cs.ready for cs in pod.status.container_statuses if cs.name == c.name), False) if pod.status.container_statuses else False,
                    "restart_count": next((cs.restart_count for cs in pod.status.container_statuses if cs.name == c.name), 0) if pod.status.container_statuses else 0,
                }
                for c in pod.spec.containers
            ],
            "created": pod.metadata.creation_timestamp.isoformat() if pod.metadata.creation_timestamp else None,
            "labels": pod.metadata.labels or {},
        }

    def _format_deployment_info(self, deployment) -> dict[str, Any]:
        """Format deployment information for display."""
        return {
            "name": deployment.metadata.name,
            "namespace": deployment.metadata.namespace,
            "replicas": {
                "desired": deployment.spec.replicas,
                "current": deployment.status.replicas or 0,
                "ready": deployment.status.ready_replicas or 0,
                "available": deployment.status.available_replicas or 0,
                "unavailable": deployment.status.unavailable_replicas or 0,
            },
            "strategy": deployment.spec.strategy.type,
            "containers": [
                {
                    "name": c.name,
                    "image": c.image,
                }
                for c in deployment.spec.template.spec.containers
            ],
            "created": deployment.metadata.creation_timestamp.isoformat() if deployment.metadata.creation_timestamp else None,
            "labels": deployment.metadata.labels or {},
            "selector": deployment.spec.selector.match_labels or {},
        }

    def _format_service_info(self, service) -> dict[str, Any]:
        """Format service information for display."""
        return {
            "name": service.metadata.name,
            "namespace": service.metadata.namespace,
            "type": service.spec.type,
            "cluster_ip": service.spec.cluster_ip,
            # kubernetes-client 36 renamed external_i_ps to external_ips (issue #22);
            # read either so older installs keep working
            "external_ips": (getattr(service.spec, "external_ips", None)
                             or getattr(service.spec, "external_i_ps", None) or []),
            # Where K3s ServiceLB (or another controller) puts a LoadBalancer's address
            "load_balancer": [
                i.ip or i.hostname
                for i in ((service.status.load_balancer.ingress or [])
                          if service.status and service.status.load_balancer else [])
            ],
            "ports": [
                {
                    "name": p.name,
                    "port": p.port,
                    "target_port": str(p.target_port),
                    "protocol": p.protocol,
                    "node_port": p.node_port if hasattr(p, 'node_port') else None,
                }
                for p in service.spec.ports or []
            ],
            "selector": service.spec.selector or {},
            "created": service.metadata.creation_timestamp.isoformat() if service.metadata.creation_timestamp else None,
            "labels": service.metadata.labels or {},
        }

    def _format_node_info(self, node) -> dict[str, Any]:
        """Format node information for display."""
        # Get node conditions
        conditions = {c.type: c.status for c in node.status.conditions or []}

        # Get resource capacity and allocatable
        capacity = node.status.capacity or {}
        allocatable = node.status.allocatable or {}

        return {
            "name": node.metadata.name,
            "status": "Ready" if conditions.get("Ready") == "True" else "NotReady",
            "roles": [m.group(1) for label in (node.metadata.labels or {}) for m in [_ROLE_LABEL_RE.match(label)] if m],
            "version": node.status.node_info.kubelet_version,
            "os": f"{node.status.node_info.os_image} ({node.status.node_info.architecture})",
            "kernel": node.status.node_info.kernel_version,
            "container_runtime": node.status.node_info.container_runtime_version,
            "capacity": {
                "cpu": capacity.get("cpu"),
                "memory": capacity.get("memory"),
                "pods": capacity.get("pods"),
            },
            "allocatable": {
                "cpu": allocatable.get("cpu"),
                "memory": allocatable.get("memory"),
                "pods": allocatable.get("pods"),
            },
            "addresses": [
                {"type": addr.type, "address": addr.address}
                for addr in node.status.addresses or []
            ],
            "conditions": conditions,
            "unschedulable": bool(node.spec.unschedulable),
            "taints": [f"{t.key}{'=' + t.value if t.value else ''}:{t.effect}" for t in node.spec.taints or []],
            "k3s": self._k3s_node_info(node),
            "created": node.metadata.creation_timestamp.isoformat() if node.metadata.creation_timestamp else None,
            "labels": node.metadata.labels or {},
        }

    async def get_pods(self, namespace: str | None = None, labels: str | None = None,
                       limit: int = 500) -> list[dict[str, Any]]:
        """
        List pods in a namespace or across all namespaces.

        Args:
            namespace: Namespace to filter pods (None for all namespaces)
            labels: Label selector (e.g., 'app=nginx,env=prod')

        Returns:
            List of pod information dictionaries
        """
        try:
            limit = max(1, min(int(limit or 500), LIST_LIMIT))
            if namespace:
                pods = self.core_v1.list_namespaced_pod(
                    namespace=namespace,
                    label_selector=labels or "",
                    limit=limit,
                )
            else:
                pods = self.core_v1.list_pod_for_all_namespaces(
                    label_selector=labels or "",
                    limit=limit,
                )
            self._note_if_cut(pods, "pods", limit)
            return [self._format_pod_info(pod) for pod in pods.items]
        except ApiException as e:
            raise Exception(f"Failed to list pods: {self._api_error_message(e)}") from None

    async def get_deployments(self, namespace: str | None = None) -> list[dict[str, Any]]:
        """
        List deployments in a namespace or across all namespaces.

        Args:
            namespace: Namespace to filter deployments (None for all namespaces)

        Returns:
            List of deployment information dictionaries
        """
        try:
            if namespace:
                deployments = self.apps_v1.list_namespaced_deployment(namespace=namespace,
                                                                      limit=LIST_LIMIT)
            else:
                deployments = self.apps_v1.list_deployment_for_all_namespaces(limit=LIST_LIMIT)
            self._note_if_cut(deployments, "deployments")

            return [self._format_deployment_info(d) for d in deployments.items]
        except ApiException as e:
            raise Exception(f"Failed to list deployments: {self._api_error_message(e)}") from None

    async def get_deployment(self, name: str, namespace: str) -> dict[str, Any]:
        """
        Get a specific deployment.

        Args:
            name: Deployment name
            namespace: Namespace

        Returns:
            Deployment information dictionary
        """
        try:
            deployment = self.apps_v1.read_namespaced_deployment(name=name, namespace=namespace)
            return self._format_deployment_info(deployment)
        except ApiException as e:
            raise Exception(f"Failed to get deployment {name}: {self._api_error_message(e)}") from None

    async def get_services(self, namespace: str | None = None) -> list[dict[str, Any]]:
        """
        List services in a namespace or across all namespaces.

        Args:
            namespace: Namespace to filter services (None for all namespaces)

        Returns:
            List of service information dictionaries
        """
        try:
            if namespace:
                services = self.core_v1.list_namespaced_service(namespace=namespace,
                                                                limit=LIST_LIMIT)
            else:
                services = self.core_v1.list_service_for_all_namespaces(limit=LIST_LIMIT)
            self._note_if_cut(services, "services")

            return [self._format_service_info(s) for s in services.items]
        except ApiException as e:
            raise Exception(f"Failed to list services: {self._api_error_message(e)}") from None

    async def get_nodes(self) -> list[dict[str, Any]]:
        """
        List all nodes in the cluster.

        Returns:
            List of node information dictionaries
        """
        try:
            nodes = self.core_v1.list_node()
            return [self._format_node_info(node) for node in nodes.items]
        except ApiException as e:
            raise Exception(f"Failed to list nodes: {self._api_error_message(e)}") from None

    @staticmethod
    def _ts(value) -> str | None:
        """ISO timestamp or None."""
        return value.isoformat() if value else None

    @staticmethod
    def _images(pod_spec) -> list[str]:
        """Container images in a pod spec."""
        return [c.image for c in pod_spec.containers] if pod_spec else []

    def _list(self, namespaced_fn, all_fn, namespace: str | None, what: str,
              labels: str | None = None):
        """List objects in one namespace or all of them."""
        try:
            if namespace:
                result = namespaced_fn(namespace=namespace, label_selector=labels or "",
                                       limit=LIST_LIMIT)
            else:
                result = all_fn(label_selector=labels or "", limit=LIST_LIMIT)
        except ApiException as e:
            raise Exception(f"Failed to list {what}: {self._api_error_message(e)}") from None
        self._note_if_cut(result, what)
        return result.items

    async def get_statefulsets(self, namespace: str | None = None) -> list[dict[str, Any]]:
        """List StatefulSets with replica counts and images."""
        items = self._list(self.apps_v1.list_namespaced_stateful_set,
                           self.apps_v1.list_stateful_set_for_all_namespaces, namespace, "statefulsets")
        return [
            {
                "name": s.metadata.name,
                "namespace": s.metadata.namespace,
                "replicas": s.spec.replicas,
                "ready": s.status.ready_replicas or 0,
                "updated": s.status.updated_replicas or 0,
                "service": s.spec.service_name,
                "images": self._images(s.spec.template.spec),
                "created": self._ts(s.metadata.creation_timestamp),
            }
            for s in items
        ]

    async def get_daemonsets(self, namespace: str | None = None) -> list[dict[str, Any]]:
        """List DaemonSets with scheduling and readiness counts."""
        items = self._list(self.apps_v1.list_namespaced_daemon_set,
                           self.apps_v1.list_daemon_set_for_all_namespaces, namespace, "daemonsets")
        return [
            {
                "name": d.metadata.name,
                "namespace": d.metadata.namespace,
                "desired": d.status.desired_number_scheduled,
                "current": d.status.current_number_scheduled,
                "ready": d.status.number_ready,
                "updated": d.status.updated_number_scheduled or 0,
                "available": d.status.number_available or 0,
                "node_selector": d.spec.template.spec.node_selector or {},
                "images": self._images(d.spec.template.spec),
            }
            for d in items
        ]

    async def get_jobs(self, namespace: str | None = None) -> list[dict[str, Any]]:
        """List Jobs with their outcome and the CronJob that created them."""
        items = self._list(self.batch_v1.list_namespaced_job,
                           self.batch_v1.list_job_for_all_namespaces, namespace, "jobs")
        jobs = []
        for j in items:
            conditions = {c.type: c for c in j.status.conditions or [] if c.status == "True"}
            if "Complete" in conditions:
                status = "Complete"
            elif "Failed" in conditions:
                status = "Failed"
            elif "Suspended" in conditions:
                status = "Suspended"
            else:
                status = "Running" if j.status.active else "Pending"
            failed = conditions.get("Failed")
            jobs.append({
                "name": j.metadata.name,
                "namespace": j.metadata.namespace,
                "status": status,
                "reason": failed.reason if failed else None,
                "completions": j.spec.completions,
                "succeeded": j.status.succeeded or 0,
                "failed": j.status.failed or 0,
                "active": j.status.active or 0,
                "started": self._ts(j.status.start_time),
                "completed": self._ts(j.status.completion_time),
                "owner": next((f"{o.kind}/{o.name}" for o in j.metadata.owner_references or []), None),
            })
        return jobs

    async def get_cronjobs(self, namespace: str | None = None) -> list[dict[str, Any]]:
        """List CronJobs with schedule and last run times."""
        items = self._list(self.batch_v1.list_namespaced_cron_job,
                           self.batch_v1.list_cron_job_for_all_namespaces, namespace, "cronjobs")
        return [
            {
                "name": c.metadata.name,
                "namespace": c.metadata.namespace,
                "schedule": c.spec.schedule,
                "time_zone": c.spec.time_zone,
                "suspended": bool(c.spec.suspend),
                "active": len(c.status.active or []),
                "last_scheduled": self._ts(c.status.last_schedule_time),
                "last_successful": self._ts(c.status.last_successful_time),
            }
            for c in items
        ]

    async def get_ingresses(self, namespace: str | None = None) -> list[dict[str, Any]]:
        """List Ingresses with hosts, paths, backends, TLS and load balancer addresses."""
        items = self._list(self.networking_v1.list_namespaced_ingress,
                           self.networking_v1.list_ingress_for_all_namespaces, namespace, "ingresses")

        def backend(b) -> str | None:
            if b is None:
                return None
            if b.service:
                port = b.service.port.number or b.service.port.name if b.service.port else None
                return f"{b.service.name}:{port}" if port else b.service.name
            if b.resource:
                return f"{b.resource.kind}/{b.resource.name}"
            return None

        ingresses = []
        for i in items:
            rules = []
            for r in i.spec.rules or []:
                paths = r.http.paths if r.http else []
                rules.append({
                    "host": r.host or "*",
                    "paths": [
                        {"path": p.path or "/", "type": p.path_type, "backend": backend(p.backend)}
                        for p in paths
                    ],
                })
            lb = i.status.load_balancer.ingress if i.status and i.status.load_balancer else None
            ingresses.append({
                "name": i.metadata.name,
                "namespace": i.metadata.namespace,
                "class": i.spec.ingress_class_name,
                "rules": rules,
                "default_backend": backend(i.spec.default_backend),
                "tls_hosts": [h for t in i.spec.tls or [] for h in t.hosts or []],
                "addresses": [a.ip or a.hostname for a in lb or []],
            })
        return ingresses

    async def get_configmaps(self, namespace: str | None = None,
                             name: str | None = None) -> Any:
        """
        List ConfigMaps with their keys, or return one ConfigMap's data.

        Args:
            namespace: Namespace (None lists all namespaces; required with name)
            name: ConfigMap name; returns its data, with long values truncated

        Returns:
            List of ConfigMap summaries, or one ConfigMap's data
        """
        if name:
            try:
                cm = self.core_v1.read_namespaced_config_map(name=name, namespace=namespace)
            except ApiException as e:
                raise Exception(f"Failed to get configmap {name}: {self._api_error_message(e)}") from None
            limit = 4000
            data = {
                k: v if len(v) <= limit else v[:limit] + f"\n… [truncated, {len(v)} chars]"
                for k, v in (cm.data or {}).items()
            }
            return {
                "name": cm.metadata.name,
                "namespace": cm.metadata.namespace,
                "data": data,
                "binary_keys": sorted((cm.binary_data or {}).keys()),
            }

        items = self._list(self.core_v1.list_namespaced_config_map,
                           self.core_v1.list_config_map_for_all_namespaces, namespace, "configmaps")
        return [
            {
                "name": c.metadata.name,
                "namespace": c.metadata.namespace,
                "keys": sorted((c.data or {}).keys()) + sorted((c.binary_data or {}).keys()),
                "created": self._ts(c.metadata.creation_timestamp),
            }
            for c in items
        ]

    async def get_pvcs(self, namespace: str | None = None) -> list[dict[str, Any]]:
        """List PersistentVolumeClaims with status, size, storage class and bound volume."""
        items = self._list(self.core_v1.list_namespaced_persistent_volume_claim,
                           self.core_v1.list_persistent_volume_claim_for_all_namespaces,
                           namespace, "persistentvolumeclaims")
        return [
            {
                "name": c.metadata.name,
                "namespace": c.metadata.namespace,
                "status": c.status.phase,
                "requested": (c.spec.resources.requests or {}).get("storage") if c.spec.resources else None,
                "capacity": (c.status.capacity or {}).get("storage"),
                "access_modes": c.spec.access_modes or [],
                "storage_class": c.spec.storage_class_name,
                "volume": c.spec.volume_name,
            }
            for c in items
        ]

    async def scale_deployment(self, name: str, namespace: str, replicas: int) -> dict[str, Any]:
        """
        Scale a deployment to a specific number of replicas.

        Args:
            name: Deployment name
            namespace: Namespace
            replicas: Desired replica count

        Returns:
            Updated deployment information
        """
        try:
            # Patch the deployment
            body = {"spec": {"replicas": replicas}}
            self.apps_v1.patch_namespaced_deployment_scale(
                name=name,
                namespace=namespace,
                body=body
            )

            return {
                "name": name,
                "namespace": namespace,
                "replicas": replicas,
                "status": "Scaled successfully"
            }
        except ApiException as e:
            raise Exception(f"Failed to scale deployment {name}: {self._api_error_message(e)}") from None

    async def restart_pod(self, name: str, namespace: str) -> dict[str, Any]:
        """
        Restart a pod by deleting it (will be recreated by controller).

        Args:
            name: Pod name
            namespace: Namespace

        Returns:
            Deletion status
        """
        try:
            self.core_v1.delete_namespaced_pod(name=name, namespace=namespace)
            return {
                "name": name,
                "namespace": namespace,
                "status": "Pod deleted (will be recreated by controller)"
            }
        except ApiException as e:
            raise Exception(f"Failed to delete pod {name}: {self._api_error_message(e)}") from None

    # Rollouts ---------------------------------------------------------------

    _ROLLOUT_KINDS = {
        "deployment": "deployment", "deployments": "deployment", "deploy": "deployment",
        "statefulset": "stateful_set", "statefulsets": "stateful_set", "sts": "stateful_set",
        "daemonset": "daemon_set", "daemonsets": "daemon_set", "ds": "daemon_set",
    }

    _KIND_NAMES = {"deployment": "Deployment", "stateful_set": "StatefulSet",
                   "daemon_set": "DaemonSet"}

    def _rollout_kind(self, kind: str) -> str:
        """Map a workload kind to the AppsV1Api method suffix."""
        suffix = self._ROLLOUT_KINDS.get(kind.lower())
        if not suffix:
            raise Exception(f"Rollouts work on Deployments, StatefulSets and DaemonSets, not {kind!r}")
        return suffix

    async def rollout_restart(self, kind: str, name: str, namespace: str) -> dict[str, Any]:
        """
        Restart a workload's pods with a rolling update, like `kubectl rollout restart`.

        Sets the kubectl.kubernetes.io/restartedAt annotation on the pod template.
        """
        suffix = self._rollout_kind(kind)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {"spec": {"template": {"metadata": {"annotations": {
            "kubectl.kubernetes.io/restartedAt": now}}}}}
        try:
            getattr(self.apps_v1, f"patch_namespaced_{suffix}")(
                name=name, namespace=namespace, body=body, field_manager=FIELD_MANAGER)
        except ApiException as e:
            raise Exception(f"Failed to restart {self._KIND_NAMES[suffix]} {name}: "
                            f"{self._api_error_message(e)}") from None
        return {"kind": self._KIND_NAMES[suffix], "name": name, "namespace": namespace,
                "restarted_at": now,
                "status": "Rolling restart started; check progress with rollout_status"}

    def _rollout_state(self, suffix: str, obj) -> dict[str, Any]:
        """Work out whether a rollout is finished, following kubectl's rules."""
        spec, status = obj.spec, obj.status
        observed = (status.observed_generation or 0) >= (obj.metadata.generation or 0)

        if suffix == "deployment":
            want = spec.replicas if spec.replicas is not None else 1
            updated, ready, available = (status.updated_replicas or 0,
                                         status.ready_replicas or 0, status.available_replicas or 0)
            total = status.replicas or 0
            progressing = next((c for c in status.conditions or [] if c.type == "Progressing"), None)
            # Like kubectl, trust the deadline condition only once the controller has
            # seen the latest spec; otherwise it may describe the previous rollout.
            if observed and progressing and progressing.reason == "ProgressDeadlineExceeded":
                return {"done": False, "failed": True,
                        "message": f"Rollout exceeded its progress deadline: {progressing.message}"}
            if not observed:
                message, done = "Waiting for the controller to see the new spec", False
            elif updated < want:
                message, done = f"{updated} of {want} replicas updated", False
            elif total > updated:
                message, done = f"{total - updated} old replicas pending termination", False
            elif available < updated:
                message, done = f"{available} of {updated} updated replicas available", False
            else:
                message, done = f"Rolled out: {available}/{want} available", True
            counts = {"desired": want, "updated": updated, "ready": ready, "available": available}

        elif suffix == "stateful_set":
            want = spec.replicas if spec.replicas is not None else 1
            updated, ready = status.updated_replicas or 0, status.ready_replicas or 0
            on_delete = spec.update_strategy and spec.update_strategy.type == "OnDelete"
            if on_delete:
                return {"done": True, "message": "OnDelete strategy: pods update only when deleted",
                        "desired": want, "updated": updated, "ready": ready}
            if not observed:
                message, done = "Waiting for the controller to see the new spec", False
            elif ready < want:
                message, done = f"{ready} of {want} pods ready", False
            elif status.update_revision != status.current_revision:
                message, done = f"{updated} of {want} pods updated", False
            else:
                message, done = f"Rolled out: {ready}/{want} ready", True
            counts = {"desired": want, "updated": updated, "ready": ready}

        else:
            want = status.desired_number_scheduled or 0
            updated, available = status.updated_number_scheduled or 0, status.number_available or 0
            if not observed:
                message, done = "Waiting for the controller to see the new spec", False
            elif updated < want:
                message, done = f"{updated} of {want} pods updated", False
            elif available < want:
                message, done = f"{available} of {want} updated pods available", False
            else:
                message, done = f"Rolled out: {available}/{want} available", True
            counts = {"desired": want, "updated": updated, "available": available}

        return {"done": done, "message": message, **counts}

    async def rollout_status(self, kind: str, name: str, namespace: str,
                             wait_seconds: int = 0) -> dict[str, Any]:
        """
        Report whether a workload's rollout has finished, optionally waiting for it.

        Args:
            kind: Deployment, StatefulSet or DaemonSet
            name: Workload name
            namespace: Namespace
            wait_seconds: Poll until done or this many seconds pass (0 checks once; max 300)
        """
        suffix = self._rollout_kind(kind)
        read = getattr(self.apps_v1, f"read_namespaced_{suffix}")
        wait = max(0, min(wait_seconds, 300))
        start = asyncio.get_running_loop().time()
        deadline = start + wait
        while True:
            try:
                obj = read(name=name, namespace=namespace)
            except ApiException as e:
                raise Exception(f"Failed to get {self._KIND_NAMES[suffix]} {name}: "
                                f"{self._api_error_message(e)}") from None
            state = self._rollout_state(suffix, obj)
            now = asyncio.get_running_loop().time()
            if state["done"] or state.get("failed") or now >= deadline:
                break
            report_progress(round(now - start), wait, state.get("message") or f"Waiting for {name} to roll out")
            await asyncio.sleep(2)
        return {"kind": self._KIND_NAMES[suffix], "name": name, "namespace": namespace, **state}

    def _deployment_revisions(self, name: str, namespace: str):
        """The deployment and its ReplicaSets keyed by revision number."""
        try:
            deployment = self.apps_v1.read_namespaced_deployment(name=name, namespace=namespace)
            selector = ",".join(f"{k}={v}" for k, v in
                                (deployment.spec.selector.match_labels or {}).items())
            replica_sets = self.apps_v1.list_namespaced_replica_set(
                namespace=namespace, label_selector=selector).items
        except ApiException as e:
            raise Exception(f"Failed to read deployment {name}: {self._api_error_message(e)}") from None

        revisions = {}
        for rs in replica_sets:
            if not any(o.uid == deployment.metadata.uid for o in rs.metadata.owner_references or []):
                continue
            rev = (rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision")
            if rev and rev.isdigit():
                revisions[int(rev)] = rs
        return deployment, revisions

    async def rollout_history(self, name: str, namespace: str) -> dict[str, Any]:
        """List a deployment's revisions with their images and change cause."""
        deployment, revisions = self._deployment_revisions(name, namespace)
        current = (deployment.metadata.annotations or {}).get("deployment.kubernetes.io/revision")
        return {
            "name": name,
            "namespace": namespace,
            "current_revision": int(current) if current and current.isdigit() else None,
            "revisions": [
                {
                    "revision": rev,
                    "images": self._images(rs.spec.template.spec),
                    "change_cause": (rs.metadata.annotations or {}).get("kubernetes.io/change-cause"),
                    "replicas": rs.status.replicas or 0,
                    "created": self._ts(rs.metadata.creation_timestamp),
                }
                for rev, rs in sorted(revisions.items(), reverse=True)
            ],
        }

    async def rollout_undo(self, name: str, namespace: str,
                           to_revision: int | None = None) -> dict[str, Any]:
        """
        Roll a deployment back to an earlier revision, like `kubectl rollout undo`.

        Args:
            name: Deployment name
            namespace: Namespace
            to_revision: Revision to roll back to (default: the one before the current)
        """
        deployment, revisions = self._deployment_revisions(name, namespace)
        if not revisions:
            raise Exception(f"Deployment {name} has no revision history")
        current = max(revisions)
        if to_revision is None:
            older = [r for r in revisions if r < current]
            if not older:
                raise Exception(f"Deployment {name} has no earlier revision to roll back to")
            to_revision = max(older)
        if to_revision not in revisions:
            raise Exception(f"Revision {to_revision} not found; available: {sorted(revisions)}")
        if to_revision == current:
            return {"name": name, "namespace": namespace, "revision": current,
                    "status": "Already at that revision; nothing to do"}

        template = self.apps_v1.api_client.sanitize_for_serialization(
            revisions[to_revision].spec.template)
        template.get("metadata", {}).get("labels", {}).pop("pod-template-hash", None)
        patch = [{"op": "replace", "path": "/spec/template", "value": template}]
        try:
            self.apps_v1.patch_namespaced_deployment(
                name=name, namespace=namespace, body=patch, field_manager=FIELD_MANAGER)
        except ApiException as e:
            raise Exception(f"Failed to roll back deployment {name}: {self._api_error_message(e)}") from None
        return {
            "name": name,
            "namespace": namespace,
            "rolled_back_to": to_revision,
            "images": self._images(revisions[to_revision].spec.template.spec),
            "status": "Rollback started; check progress with rollout_status",
        }

    # Nodes ------------------------------------------------------------------

    async def set_node_schedulable(self, name: str, schedulable: bool) -> dict[str, Any]:
        """Cordon (schedulable=False) or uncordon (schedulable=True) a node."""
        try:
            node = self.core_v1.patch_node(
                name=name, body={"spec": {"unschedulable": not schedulable}},
                field_manager=FIELD_MANAGER)
        except ApiException as e:
            action = "uncordon" if schedulable else "cordon"
            raise Exception(f"Failed to {action} node {name}: {self._api_error_message(e)}") from None
        return {
            "name": name,
            "schedulable": not node.spec.unschedulable,
            "status": "Uncordoned: new pods can be scheduled here" if schedulable
            else "Cordoned: no new pods will be scheduled here; running pods stay",
        }

    @staticmethod
    def _format_event(event) -> dict[str, Any]:
        """Format an event for output."""
        last_seen = event.last_timestamp or event.event_time or event.metadata.creation_timestamp
        obj = event.involved_object
        return {
            "type": event.type,
            "reason": event.reason,
            "object": f"{obj.kind}/{obj.name}" if obj else None,
            "namespace": event.metadata.namespace,
            "message": event.message,
            "count": event.count or 1,
            "last_seen": last_seen.isoformat() if last_seen else None,
        }

    async def get_events(self, namespace: str | None = None, name: str | None = None,
                         kind: str | None = None, event_type: str | None = None,
                         limit: int = 50) -> list[dict[str, Any]]:
        """
        List events, newest first.

        Args:
            namespace: Namespace to filter events (None for all namespaces)
            name: Only events about the object with this name
            kind: Only events about objects of this kind (e.g., Pod, Deployment)
            event_type: Only events of this type (Normal or Warning)
            limit: Maximum number of events to return

        Returns:
            List of event information dictionaries
        """
        selectors = []
        if name:
            selectors.append(f"involvedObject.name={name}")
        if kind:
            selectors.append(f"involvedObject.kind={kind}")
        if event_type:
            selectors.append(f"type={event_type}")
        field_selector = ",".join(selectors)

        try:
            # The API can't sort, so read a bounded batch and sort that
            if namespace:
                events = self.core_v1.list_namespaced_event(
                    namespace=namespace, field_selector=field_selector, limit=2000
                )
            else:
                events = self.core_v1.list_event_for_all_namespaces(
                    field_selector=field_selector, limit=2000)
            if getattr(events.metadata, "_continue", None):
                add_note("Read the first 2000 matching events, so newest-first covers only those; "
                         "narrow with namespace, name, kind or type")
        except ApiException as e:
            raise Exception(f"Failed to list events: {self._api_error_message(e)}") from None

        formatted = [self._format_event(ev) for ev in events.items]
        formatted.sort(key=lambda ev: ev["last_seen"] or "", reverse=True)
        return formatted[:limit]

    @staticmethod
    def _format_container_state(state) -> dict[str, Any] | None:
        """Format a container state (waiting, running or terminated)."""
        if state is None:
            return None
        if state.waiting:
            return {"state": "waiting", "reason": state.waiting.reason,
                    "message": state.waiting.message}
        if state.running:
            started = state.running.started_at
            return {"state": "running", "started": started.isoformat() if started else None}
        if state.terminated:
            t = state.terminated
            return {
                "state": "terminated",
                "reason": t.reason,
                "exit_code": t.exit_code,
                "message": t.message,
                "finished": t.finished_at.isoformat() if t.finished_at else None,
            }
        return None

    async def describe_pod(self, name: str, namespace: str) -> dict[str, Any]:
        """
        Describe a pod: status, conditions, container states and recent events.

        Environment variables are left out because they can hold credentials.

        Args:
            name: Pod name
            namespace: Namespace

        Returns:
            Pod details dictionary
        """
        try:
            pod = self.core_v1.read_namespaced_pod(name=name, namespace=namespace)
        except ApiException as e:
            raise Exception(f"Failed to get pod {name}: {self._api_error_message(e)}") from None

        specs = {c.name: c for c in (pod.spec.init_containers or []) + pod.spec.containers}
        statuses = (pod.status.init_container_statuses or []) + (pod.status.container_statuses or [])
        init_names = {c.name for c in pod.spec.init_containers or []}

        containers = []
        for cs in statuses:
            spec = specs.get(cs.name)
            resources = spec.resources if spec else None
            containers.append({
                "name": cs.name,
                "init": cs.name in init_names,
                "image": cs.image,
                "ready": cs.ready,
                "restart_count": cs.restart_count,
                "state": self._format_container_state(cs.state),
                "last_state": self._format_container_state(cs.last_state),
                "requests": (resources.requests or {}) if resources else {},
                "limits": (resources.limits or {}) if resources else {},
            })

        return {
            "name": pod.metadata.name,
            "namespace": pod.metadata.namespace,
            "phase": pod.status.phase,
            "reason": pod.status.reason,
            "message": pod.status.message,
            "node": pod.spec.node_name,
            "pod_ip": pod.status.pod_ip,
            "qos_class": pod.status.qos_class,
            "owners": [f"{o.kind}/{o.name}" for o in pod.metadata.owner_references or []],
            "labels": pod.metadata.labels or {},
            "conditions": [
                {"type": c.type, "status": c.status, "reason": c.reason, "message": c.message}
                for c in pod.status.conditions or []
            ],
            "containers": containers,
            "events": await self.get_events(namespace=namespace, name=name, kind="Pod", limit=20),
        }

    @staticmethod
    def _format_usage(usage: dict[str, str]) -> dict[str, Any]:
        """Convert metrics-server quantities to millicores and MiB."""
        return {
            "cpu_millicores": round(parse_quantity(usage.get("cpu", "0")) * 1000),
            "memory_mib": round(parse_quantity(usage.get("memory", "0")) / 2**20),
        }

    async def get_resource_usage(self, kind: str = "pods",
                                 namespace: str | None = None) -> list[dict[str, Any]]:
        """
        Get current CPU and memory usage from metrics-server.

        Args:
            kind: "pods" or "nodes"
            namespace: Namespace to filter pods (None for all namespaces; ignored for nodes)

        Returns:
            List of usage dictionaries
        """
        group, version = "metrics.k8s.io", "v1beta1"
        try:
            if kind == "nodes":
                items = self.custom_objects.list_cluster_custom_object(group, version, "nodes")
                allocatable = {
                    n.metadata.name: self._format_usage(n.status.allocatable or {})
                    for n in self.core_v1.list_node().items
                }
                nodes = []
                for i in items.get("items", []):
                    name = i["metadata"]["name"]
                    usage = self._format_usage(i.get("usage", {}))
                    alloc = allocatable.get(name)
                    if alloc:
                        usage["cpu_percent"] = round(
                            100 * usage["cpu_millicores"] / alloc["cpu_millicores"]
                        ) if alloc["cpu_millicores"] else None
                        usage["memory_percent"] = round(
                            100 * usage["memory_mib"] / alloc["memory_mib"]
                        ) if alloc["memory_mib"] else None
                    nodes.append({"name": name, **usage})
                return nodes
            if kind != "pods":
                raise ValueError(f"kind must be 'pods' or 'nodes', not {kind!r}")
            if namespace:
                items = self.custom_objects.list_namespaced_custom_object(
                    group, version, namespace, "pods"
                )
            else:
                items = self.custom_objects.list_cluster_custom_object(group, version, "pods")
        except ApiException as e:
            if e.status == 404:
                raise Exception("Metrics API not available: is metrics-server installed?") from None
            raise Exception(f"Failed to get resource usage: {self._api_error_message(e)}") from None

        return [
            {
                "name": i["metadata"]["name"],
                "namespace": i["metadata"]["namespace"],
                "containers": [
                    {"name": c["name"], **self._format_usage(c.get("usage", {}))}
                    for c in i.get("containers", [])
                ],
            }
            for i in items.get("items", [])
        ]

    async def execute_command(self, pod_name: str, namespace: str, command: list[str],
                             container: str | None = None, timeout_seconds: int = 60) -> str:
        """
        Execute a command in a pod.

        Args:
            pod_name: Pod name
            namespace: Namespace
            command: Command to execute (as list of strings)
            container: Container name (optional)
            timeout_seconds: Stop waiting after this long and return what has arrived
                (default 60, max 600), so tail -f and the like can't hang the call

        Returns:
            Command output
        """
        timeout = max(1, min(int(timeout_seconds or 60), 600))
        try:
            resp = stream(
                self.core_v1.connect_get_namespaced_pod_exec,
                pod_name,
                namespace,
                container=container,
                command=command,
                stderr=True,
                stdin=False,
                stdout=True,
                tty=False,
                _request_timeout=timeout,
            )
            return resp
        except ApiException as e:
            raise Exception(f"Failed to execute command in pod {pod_name}: {self._api_error_message(e)}") from None

    @property
    def dynamic(self) -> DynamicClient:
        """Dynamic client for any kind, created on first use (it runs API discovery)."""
        if self._dynamic is None:
            self._dynamic = DynamicClient(self.api_client)
        return self._dynamic

    @staticmethod
    def _api_error_message(e: ApiException) -> str:
        """Pull the API server's message out of an ApiException."""
        try:
            return json.loads(e.body)["message"]
        except (TypeError, ValueError, KeyError):
            return f"{e.status} {e.reason}"

    @staticmethod
    def _content(obj) -> dict[str, Any]:
        """An object as a dict, minus field-ownership bookkeeping."""
        data = obj.to_dict()
        meta = data.get("metadata", {})
        for key in ("managedFields", "resourceVersion"):
            meta.pop(key, None)
        return data

    async def apply_manifest(self, manifest_yaml: str, namespace: str | None = None,
                             dry_run: bool = False, force: bool = False) -> dict[str, Any]:
        """
        Apply a Kubernetes manifest with server-side apply, like `kubectl apply --server-side`.

        Creates objects that don't exist and updates ones that do. Accepts several
        YAML documents separated by `---`, List kinds, and any kind the cluster
        knows, including custom resources. Each document is applied on its own,
        so one failure doesn't stop the rest.

        Args:
            manifest_yaml: YAML manifest content (one or more documents)
            namespace: Namespace for namespaced objects; overrides metadata.namespace
            dry_run: Validate on the server without saving anything
            force: Take ownership of fields another manager owns (resolves conflicts)

        Returns:
            Per-document results
        """
        objects = self._manifest_objects(manifest_yaml)

        results = []
        for obj in objects:
            kind = obj.get("kind")
            api_version = obj.get("apiVersion")
            metadata = obj.setdefault("metadata", {})
            name = metadata.get("name")
            entry: dict[str, Any] = {"kind": kind, "name": name}

            try:
                if not kind or not api_version:
                    raise ValueError("apiVersion and kind are required")
                if not name:
                    raise ValueError("metadata.name is required (generateName isn't supported)")

                resource = self.dynamic.resources.get(api_version=api_version, kind=kind)
                obj_namespace = None
                if resource.namespaced:
                    obj_namespace = namespace or metadata.get("namespace") or DEFAULT_NAMESPACE
                    metadata["namespace"] = obj_namespace
                    entry["namespace"] = obj_namespace

                try:
                    before = self._content(resource.get(name=name, namespace=obj_namespace))
                except NotFoundError:
                    before = None

                applied = resource.server_side_apply(
                    body=obj,
                    name=name,
                    namespace=obj_namespace,
                    field_manager=FIELD_MANAGER,
                    force_conflicts=force or None,
                    dry_run="All" if dry_run else None,
                )

                # Compare content only: a first apply over kubectl-made objects adds a
                # managedFields entry (and a new resourceVersion) without changing them
                if before is None:
                    entry["action"] = "created"
                elif self._content(applied) == before:
                    entry["action"] = "unchanged"
                else:
                    entry["action"] = "configured"
            except ResourceNotFoundError:
                entry["error"] = f"The cluster has no kind {kind} in {api_version}"
            except ApiException as e:
                entry["error"] = self._api_error_message(e)
            except ValueError as e:
                entry["error"] = str(e)
            results.append(entry)

        failed = sum(1 for r in results if "error" in r)
        return {
            "dry_run": dry_run,
            "applied": len(results) - failed,
            "failed": failed,
            "results": results,
        }

    def _resolve_kind(self, kind: str, api_version: str | None = None):
        """
        Find the API resource for a kind, like kubectl does.

        Accepts the kind (Deployment), plural (deployments), singular (deployment)
        or short name (deploy), in any case. When a kind exists in several API
        groups, the core and apps groups win; otherwise api_version is required.
        """
        resources = self.dynamic.resources
        lowered = kind.lower()
        filters = {} if api_version is None else {"api_version": api_version}

        candidates = []
        for kw in ({"kind": kind}, {"singular_name": lowered}, {"name": lowered},
                   {"short_names": [lowered]}):
            candidates.extend(resources.search(**kw, **filters))
        if api_version is None:
            # Case-insensitive match on the kind itself, e.g. "configmap"
            candidates.extend(r for r in resources.search()
                              if getattr(r, "kind", "").lower() == lowered)

        unique = {}
        for r in candidates:
            if r.kind.endswith("List") or "/" in r.name:
                continue
            unique.setdefault((r.group_version, r.kind), r)
        found = list(unique.values())

        if not found:
            where = f" in {api_version}" if api_version else ""
            raise Exception(f"The cluster has no kind {kind!r}{where}")
        if len(found) > 1:
            preferred = [r for r in found if r.group_version in ("v1", "apps/v1")]
            if len(preferred) == 1:
                return preferred[0]
            options = ", ".join(f"{r.group_version} {r.kind}" for r in found)
            raise Exception(f"{kind!r} is ambiguous ({options}); pass api_version")
        return found[0]

    async def get_resource(self, kind: str, name: str | None = None,
                           namespace: str | None = None, api_version: str | None = None,
                           labels: str | None = None, limit: int = 100) -> Any:
        """
        Read objects of any kind, including custom resources.

        Without a name, lists objects with a short summary. With a name, returns
        the whole object minus managedFields. Secrets are refused so their values
        never reach the conversation.

        Args:
            kind: Kind, plural, singular or short name
            name: Object name (omit to list)
            namespace: Namespace (omit to list all namespaces; ignored for cluster-scoped kinds)
            api_version: API group/version, needed only when the kind is ambiguous
            labels: Label selector when listing
            limit: Maximum number of objects when listing
        """
        resource = self._resolve_kind(kind, api_version)
        if resource.group_version == "v1" and resource.kind == "Secret":
            raise Exception("Reading Secrets isn't supported: their values would end up in "
                            "the conversation")
        obj_namespace = namespace if resource.namespaced else None
        if name and resource.namespaced and not obj_namespace:
            # One object needs a namespace; listing without one means all of them
            obj_namespace = DEFAULT_NAMESPACE

        try:
            if name:
                obj = resource.get(name=name, namespace=obj_namespace).to_dict()
                obj.get("metadata", {}).pop("managedFields", None)
                # Same rule as describe_pod: env values can hold credentials
                return redact_env(obj)
            result = resource.get(namespace=obj_namespace, label_selector=labels or None,
                                  limit=limit)
        except ApiException as e:
            target = f"{resource.kind} {name}" if name else resource.name
            raise Exception(f"Failed to get {target}: {self._api_error_message(e)}") from None

        items = []
        for item in result.to_dict().get("items", []):
            meta = item.get("metadata", {})
            summary = {"name": meta.get("name")}
            if resource.namespaced:
                summary["namespace"] = meta.get("namespace")
            summary["created"] = meta.get("creationTimestamp")
            conditions = (item.get("status") or {}).get("conditions") or []
            ready = next((c for c in conditions if c.get("type") in ("Ready", "Available")), None)
            if ready:
                summary["ready"] = ready.get("status")
                if ready.get("status") != "True" and ready.get("message"):
                    summary["message"] = ready.get("message")
            items.append(summary)
        response = {"kind": resource.kind, "api_version": resource.group_version,
                    "count": len(items), "items": items}
        if (result.to_dict().get("metadata") or {}).get("continue"):
            response["truncated"] = f"More than {limit} objects; narrow with namespace or labels"
        return response

    async def delete_resource(self, kind: str, name: str, namespace: str,
                              api_version: str | None = None,
                              dry_run: bool = False) -> dict[str, Any]:
        """
        Delete a Kubernetes object of any kind, including custom resources.

        Args:
            kind: Kind, plural, singular or short name (Deployment, deployments, deploy)
            name: Object name
            namespace: Namespace (ignored for cluster-scoped kinds)
            api_version: API group/version, needed only when the kind is ambiguous
            dry_run: Check the delete on the server without doing it

        Returns:
            Deletion status
        """
        resource = self._resolve_kind(kind, api_version)
        obj_namespace = namespace if resource.namespaced else None
        # The API server reads delete options from the body when there is one and
        # then ignores the query string, so dryRun must go in the body too.
        options: dict[str, Any] = {"propagationPolicy": "Background"}
        if dry_run:
            options["dryRun"] = ["All"]
        try:
            resource.delete(name=name, namespace=obj_namespace, body=options)
        except ApiException as e:
            raise Exception(f"Failed to delete {resource.kind} {name}: {self._api_error_message(e)}") from None

        result = {"kind": resource.kind, "api_version": resource.group_version, "name": name}
        if obj_namespace:
            result["namespace"] = obj_namespace
        result["status"] = "Would be deleted (dry run)" if dry_run else "Deleted"
        return result

    async def get_namespaces(self) -> list[dict[str, Any]]:
        """
        List all namespaces in the cluster.

        Returns:
            List of namespace information dictionaries
        """
        try:
            namespaces = self.core_v1.list_namespace()
            return [
                {
                    "name": ns.metadata.name,
                    "status": ns.status.phase,
                    "created": ns.metadata.creation_timestamp.isoformat() if ns.metadata.creation_timestamp else None,
                    "labels": ns.metadata.labels or {},
                }
                for ns in namespaces.items
            ]
        except ApiException as e:
            raise Exception(f"Failed to list namespaces: {self._api_error_message(e)}") from None

    async def get_cluster_info(self) -> dict[str, Any]:
        """
        Get cluster information.

        Returns:
            Cluster information dictionary
        """
        try:
            # Get version
            version = client.VersionApi(self.api_client).get_code()

            # Get nodes summary
            nodes = await self.get_nodes()

            # Get namespaces count
            namespaces = await self.get_namespaces()

            return {
                "version": {
                    "major": version.major,
                    "minor": version.minor,
                    "git_version": version.git_version,
                    "platform": version.platform,
                },
                "nodes": {
                    "total": len(nodes),
                    "ready": sum(1 for n in nodes if n["status"] == "Ready"),
                },
                "namespaces": {
                    "total": len(namespaces),
                    "list": [ns["name"] for ns in namespaces],
                },
            }
        except ApiException as e:
            raise Exception(f"Failed to get cluster info: {self._api_error_message(e)}") from None


# Initialize K3s client
k3s = K3sClient()

# What the client is told on connect, so a model asked to build a cluster knows
# whether it can and why not
PROVISIONING_TOOLS_NAMES = ["plan_cluster", "create_cluster", "add_node", "remove_node", "etcd_snapshot",
                            "rotate_certificates", "upgrade_cluster", "destroy_cluster"]
if PROVISIONING:
    PROVISIONING_STATUS = (
        "Cluster building is ON (K3S_PROVISIONING=true). plan_cluster, create_cluster, add_node, "
        "remove_node, etcd_snapshot, rotate_certificates, upgrade_cluster and destroy_cluster run root commands over SSH with the user's key; no "
        "kubeconfig's RBAC limits them. Always run plan_cluster first and show its steps and blockers "
        "before calling create_cluster. Run remove_node, rotate_certificates, upgrade_cluster and destroy_cluster as dry runs first, show "
        "what they would do, and get the user's go-ahead before dry_run=false."
    )
else:
    PROVISIONING_STATUS = (
        "Cluster building is OFF: the provisioning tools (plan_cluster, create_cluster and the day-2 tools) are not available because "
        "K3S_PROVISIONING is not set to true. They run root commands over SSH with the user's key, "
        "which no kubeconfig's RBAC can limit, so they are opt-in. If the user asks to build a "
        "cluster, tell them this and that enabling it means adding K3S_PROVISIONING=true to this "
        "server's environment and restarting their MCP client. Don't build one another way, such as "
        "running installers through execute_command or a hypervisor's guest agent."
    )
INSTRUCTIONS = (
    (f"No cluster is connected yet: {k3s.load_error} " if k3s.load_error else "")
    + "k3s-mcp-server manages K3s clusters through the active kubeconfig. "
    "That kubeconfig's RBAC decides what every cluster tool can do; a 403 means the identity isn't "
    "allowed, not a bug. Secrets are never read. list_clusters and use_cluster switch between the "
    "kubeconfigs in the cluster folder. " + PROVISIONING_STATUS
)

# Define tools
TOOLS = [
    Tool(
        name="get_pods",
        description="List pods in a namespace or across all namespaces. Supports label selectors for filtering.",
        input_schema={
            "type": "object",
            "properties": {
                "namespace": {
                    "type": "string",
                    "description": "Namespace to filter pods (omit for all namespaces)"
                },
                "labels": {
                    "type": "string",
                    "description": "Label selector (e.g., 'app=nginx,env=prod')"
                },
                "limit": {"type": "integer", "description": "Maximum pods (default: 500, max: 1000); a note says when there are more"}
            }
        },
    ),
    Tool(
        name="get_deployments",
        description="List deployments in a namespace or across all namespaces",
        input_schema={
            "type": "object",
            "properties": {
                "namespace": {
                    "type": "string",
                    "description": "Namespace to filter deployments (omit for all namespaces)"
                }
            }
        },
    ),
    Tool(
        name="get_deployment",
        description="Get detailed information about a specific deployment",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Deployment name"},
                "namespace": {"type": "string", "description": "Namespace (default: default)"}
            },
            "required": ["name"]
        },
    ),
    Tool(
        name="get_services",
        description="List services in a namespace or across all namespaces",
        input_schema={
            "type": "object",
            "properties": {
                "namespace": {
                    "type": "string",
                    "description": "Namespace to filter services (omit for all namespaces)"
                }
            }
        },
    ),
    Tool(
        name="get_statefulsets",
        description="List StatefulSets in a namespace or across all namespaces, with replica counts, governing service and images",
        input_schema={
            "type": "object",
            "properties": {
                "namespace": {
                    "type": "string",
                    "description": "Namespace to filter StatefulSets (omit for all namespaces)"
                }
            }
        },
    ),
    Tool(
        name="get_daemonsets",
        description="List DaemonSets in a namespace or across all namespaces, with desired, ready and available counts, node selector and images",
        input_schema={
            "type": "object",
            "properties": {
                "namespace": {
                    "type": "string",
                    "description": "Namespace to filter DaemonSets (omit for all namespaces)"
                }
            }
        },
    ),
    Tool(
        name="get_jobs",
        description="List Jobs in a namespace or across all namespaces, with status (Complete, Failed, Running), succeeded and failed counts, times and the CronJob that created them",
        input_schema={
            "type": "object",
            "properties": {
                "namespace": {
                    "type": "string",
                    "description": "Namespace to filter Jobs (omit for all namespaces)"
                }
            }
        },
    ),
    Tool(
        name="get_cronjobs",
        description="List CronJobs in a namespace or across all namespaces, with schedule, suspended flag, active runs and last scheduled and successful times",
        input_schema={
            "type": "object",
            "properties": {
                "namespace": {
                    "type": "string",
                    "description": "Namespace to filter CronJobs (omit for all namespaces)"
                }
            }
        },
    ),
    Tool(
        name="get_ingresses",
        description="List Ingresses in a namespace or across all namespaces, with class, hosts, paths and backend services, TLS hosts and load balancer addresses",
        input_schema={
            "type": "object",
            "properties": {
                "namespace": {
                    "type": "string",
                    "description": "Namespace to filter Ingresses (omit for all namespaces)"
                }
            }
        },
    ),
    Tool(
        name="get_configmaps",
        description="List ConfigMaps with their keys, or pass a name to read one ConfigMap's data (long values are truncated)",
        input_schema={
            "type": "object",
            "properties": {
                "namespace": {"type": "string", "description": "Namespace (omit to list all namespaces; with name, defaults to the default namespace)"},
                "name": {"type": "string", "description": "ConfigMap name, to return its data"}
            }
        },
    ),
    Tool(
        name="get_pvcs",
        description="List PersistentVolumeClaims in a namespace or across all namespaces, with status, requested and actual size, access modes, storage class and bound volume",
        input_schema={
            "type": "object",
            "properties": {
                "namespace": {
                    "type": "string",
                    "description": "Namespace to filter PersistentVolumeClaims (omit for all namespaces)"
                }
            }
        },
    ),
    Tool(
        name="get_resource",
        description="Read objects of any kind, including custom resources such as K3s HelmCharts, Traefik IngressRoutes or cert-manager Certificates. Without a name it lists objects with a short summary; with a name it returns the whole object, with env values hidden. Secrets are refused.",
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "Kind, plural or short name, e.g. HelmChart, certificates, sts"},
                "name": {"type": "string", "description": "Object name (omit to list)"},
                "namespace": {"type": "string", "description": "Namespace (omit to list all namespaces; ignored for cluster-scoped kinds)"},
                "api_version": {"type": "string", "description": "API group/version, e.g. traefik.io/v1alpha1; only needed when the kind exists in several groups"},
                "labels": {"type": "string", "description": "Label selector when listing"},
                "limit": {"type": "integer", "description": "Maximum objects when listing (default: 100)"}
            },
            "required": ["kind"]
        },
    ),
    Tool(
        name="rollout_status",
        description="Check whether a Deployment, StatefulSet or DaemonSet has finished rolling out, with updated, ready and available counts. Can wait for it to finish.",
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["Deployment", "StatefulSet", "DaemonSet"], "description": "Workload kind (default: Deployment)"},
                "name": {"type": "string", "description": "Workload name"},
                "namespace": {"type": "string", "description": "Namespace (default: default)"},
                "wait_seconds": {"type": "integer", "description": "Keep checking until done or this many seconds pass (default: 0, max: 300)"}
            },
            "required": ["name"]
        },
    ),
    Tool(
        name="rollout_history",
        description="List a Deployment's, StatefulSet's or DaemonSet's revisions with their images and change cause, newest first",
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["Deployment", "StatefulSet", "DaemonSet"], "description": "Workload kind (default: Deployment)"},
                "name": {"type": "string", "description": "Workload name"},
                "namespace": {"type": "string", "description": "Namespace (default: default)"}
            },
            "required": ["name"]
        },
    ),
    Tool(
        name="list_clusters",
        description="List the clusters this server can switch to (kubeconfigs in K3S_KUBECONFIG_DIR plus the startup KUBECONFIG), with each one's API server and which is active. Never returns credentials.",
        input_schema={"type": "object", "properties": {}},
    ),
    Tool(
        name="use_cluster",
        description="Switch every later call to another cluster from list_clusters, without a restart. Checks the connection first; on failure the current cluster stays active.",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Cluster name from list_clusters"}},
            "required": ["name"]
        },
    ),
    Tool(
        name="list_distributions",
        description="List the Kubernetes distributions this server can build, with their status and, for K3s, the release channels and the three newest supported minor versions.",
        input_schema={"type": "object", "properties": {}},
    ),
    Tool(
        name="cluster_status",
        description="Nodes, Kubernetes version and Ready state of a cluster in the kubeconfig folder, without switching to it",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Cluster name from list_clusters"}},
            "required": ["name"]
        },
    ),
    Tool(
        name="get_nodes",
        description="List all nodes in the cluster with resource information",
        input_schema={"type": "object", "properties": {}},
    ),
    Tool(
        name="scale_deployment",
        description="Scale a deployment to a specific number of replicas",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Deployment name"},
                "namespace": {"type": "string", "description": "Namespace (default: default)"},
                "replicas": {"type": "integer", "description": "Desired replica count"}
            },
            "required": ["name", "replicas"]
        },
    ),
    Tool(
        name="restart_pod",
        description="Restart a pod by deleting it (will be recreated by its controller)",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Pod name"},
                "namespace": {"type": "string", "description": "Namespace (default: default)"}
            },
            "required": ["name"]
        },
    ),
    Tool(
        name="get_logs",
        description="Get logs from one pod, or from every pod a label selector or workload (deployment/web, job/backup) matches, like kubectl logs -l. Output is capped by tail_lines and limit_bytes. For one pod, follow_seconds waits for new lines (like kubectl logs -f, for a while), and since_time continues from the timestamp the last call's note gave, without repeats.",
        input_schema={
            "type": "object",
            "properties": {
                "pod_name": {"type": "string", "description": "Pod name (or give labels or workload)"},
                "labels": {"type": "string", "description": "Label selector; reads up to 10 matching pods"},
                "workload": {"type": "string", "description": "kind/name whose pods to read, e.g. deployment/web, statefulset/db, job/backup"},
                "namespace": {"type": "string", "description": "Namespace (default: default)"},
                "container": {"type": "string", "description": "Container name (default: the pod's default container, or each container)"},
                "tail_lines": {"type": "integer", "description": "Lines per container (default: 100, max: 5000)"},
                "since_seconds": {"type": "integer", "description": "Only lines newer than this many seconds"},
                "timestamps": {"type": "boolean", "description": "Prefix each line with its timestamp (default: false)"},
                "limit_bytes": {"type": "integer", "description": "Cap per container (default: 200000)"},
                "previous": {
                    "type": "boolean",
                    "description": "Logs from the previous container instance, e.g. after a crash (default: false)"
                },
                "follow_seconds": {"type": "integer", "minimum": 0, "maximum": 120, "description": "One pod only: also wait this long for new lines and return them too (max: 120)"},
                "since_time": {"type": "string", "description": "One pod only: just the lines after this RFC 3339 time, e.g. the one the previous call's note gave"}
            }
        },
    ),
    Tool(
        name="get_events",
        description="List cluster events, newest first. Filter by namespace, object name, kind, or type (Warning) to see why something is failing.",
        input_schema={
            "type": "object",
            "properties": {
                "namespace": {"type": "string", "description": "Namespace to filter events (omit for all namespaces)"},
                "name": {"type": "string", "description": "Only events about the object with this name"},
                "kind": {"type": "string", "description": "Only events about this kind, e.g. Pod or Deployment"},
                "type": {"type": "string", "enum": ["Normal", "Warning"], "description": "Only events of this type"},
                "limit": {"type": "integer", "description": "Maximum number of events (default: 50)"}
            }
        },
    ),
    Tool(
        name="describe_pod",
        description="Describe a pod: phase, conditions, each container's state, restarts, last termination reason and exit code, resources, and recent events. Environment variables are not included.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Pod name"},
                "namespace": {"type": "string", "description": "Namespace (default: default)"}
            },
            "required": ["name"]
        },
    ),
    Tool(
        name="get_resource_usage",
        description="Current CPU (millicores) and memory (MiB) usage for pods or nodes, from metrics-server (bundled with K3s). Nodes include percent of allocatable.",
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["pods", "nodes"], "description": "pods or nodes (default: pods)"},
                "namespace": {"type": "string", "description": "Namespace to filter pods (omit for all namespaces)"}
            }
        },
    ),
    Tool(
        name="rollout_restart",
        description="Restart all pods of a Deployment, StatefulSet or DaemonSet with a rolling update, like kubectl rollout restart",
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["Deployment", "StatefulSet", "DaemonSet"], "description": "Workload kind (default: Deployment)"},
                "name": {"type": "string", "description": "Workload name"},
                "namespace": {"type": "string", "description": "Namespace (default: default)"}
            },
            "required": ["name"]
        },
    ),
    Tool(
        name="rollout_undo",
        description="Roll a Deployment, StatefulSet or DaemonSet back to an earlier revision (default: the previous one), like kubectl rollout undo",
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["Deployment", "StatefulSet", "DaemonSet"], "description": "Workload kind (default: Deployment)"},
                "name": {"type": "string", "description": "Workload name"},
                "namespace": {"type": "string", "description": "Namespace (default: default)"},
                "to_revision": {"type": "integer", "description": "Revision to roll back to (see rollout_history)"}
            },
            "required": ["name"]
        },
    ),
    Tool(
        name="cordon_node",
        description="Mark a node unschedulable so no new pods land on it; running pods stay. Needs permission to patch nodes, which deploy/rbac.yaml doesn't grant by default.",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Node name"}},
            "required": ["name"]
        },
    ),
    Tool(
        name="uncordon_node",
        description="Mark a node schedulable again after cordon_node",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Node name"}},
            "required": ["name"]
        },
    ),
    Tool(
        name="execute_command",
        description="Execute a command in a pod container",
        input_schema={
            "type": "object",
            "properties": {
                "pod_name": {"type": "string", "description": "Pod name"},
                "namespace": {"type": "string", "description": "Namespace (default: default)"},
                "command": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Command to execute as array (e.g., ['ls', '-la'])"
                },
                "container": {"type": "string", "description": "Container name (optional)"},
                "timeout_seconds": {"type": "integer", "description": "Return whatever output has arrived after this long (default: 60, max: 600)"}
            },
            "required": ["pod_name", "command"]
        },
    ),
    Tool(
        name="apply_manifest",
        description="Apply a Kubernetes YAML manifest with server-side apply: creates objects or updates existing ones. Accepts several documents separated by ---, and any kind the cluster knows, including custom resources.",
        input_schema={
            "type": "object",
            "properties": {
                "manifest_yaml": {"type": "string", "description": "YAML manifest content (one or more documents)"},
                "namespace": {"type": "string", "description": "Namespace for namespaced objects; overrides metadata.namespace (optional)"},
                "dry_run": {"type": "boolean", "description": "Validate on the server without saving anything (default: false)"},
                "force": {"type": "boolean", "description": "Take over fields owned by another field manager to resolve apply conflicts (default: false)"}
            },
            "required": ["manifest_yaml"]
        },
    ),
    Tool(
        name="delete_resource",
        description="Delete a Kubernetes object of any kind, including custom resources. Accepts kind, plural or short names (Deployment, deployments, deploy).",
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "Kind, e.g. Pod, Deployment, ConfigMap, Ingress, or a custom resource kind"},
                "name": {"type": "string", "description": "Object name"},
                "namespace": {"type": "string", "description": "Namespace (default: default; ignored for cluster-scoped kinds)"},
                "api_version": {"type": "string", "description": "API group/version, e.g. apps/v1; only needed when the kind exists in several groups"},
                "dry_run": {"type": "boolean", "description": "Check the delete on the server without doing it (default: false)"}
            },
            "required": ["kind", "name"]
        },
    ),
    Tool(
        name="get_namespaces",
        description="List all namespaces in the cluster",
        input_schema={"type": "object", "properties": {}},
    ),
    Tool(
        name="get_cluster_info",
        description="Get cluster information including version, nodes, and namespaces",
        input_schema={"type": "object", "properties": {}},
    ),
]


_NODES_SCHEMA = {
    "name": {"type": "string", "description": "Cluster name: lowercase letters, digits and '-', e.g. lab2"},
    "nodes": {"type": "array", "items": {"type": "string"},
              "description": "Node IPs or hostnames reachable over SSH; the first 'servers' of them become control-plane servers, the rest join as agents"},
    "distribution": {"type": "string", "enum": ["k3s"], "description": "Distribution (default k3s; see list_distributions)"},
    "version": {"type": "string", "description": "K3s channel (stable, latest, v1.34) or exact version (v1.34.1+k3s1); default stable"},
    "ssh_user": {"type": "string", "description": "SSH user with passwordless sudo (default ubuntu)"},
    "ssh_key": {"type": "string", "description": "Private key path (default: your ssh config and agent)"},
    "servers": {"type": "integer", "minimum": 1, "description": "How many of the nodes are control-plane servers: 1, or 3 or 5 for a highly available control plane on embedded etcd (default 1)"},
    "datastore": {"type": "string", "enum": ["etcd", "sqlite"], "description": "etcd (default): embedded etcd, needed for more servers later and for etcd snapshots. sqlite: one server, less memory"},
    "registration_address": {"type": "string", "description": "A DNS name or load-balancer address in front of the servers; agents and kubeconfigs use it, and it goes into the certificates (default: the first server)"},
}

PROVISIONING_TOOLS = [
    Tool(
        name="plan_cluster",
        description="Dry run for create_cluster: checks each node over SSH (reachable, passwordless sudo, CPU and RAM, K3s not already installed, can download K3s) and lists the steps. Changes nothing.",
        input_schema={"type": "object", "properties": _NODES_SCHEMA, "required": ["name", "nodes"]},
    ),
    Tool(
        name="create_cluster",
        description="Build a cluster over SSH: K3s servers on the first 'servers' nodes (one, or three or more for high availability on embedded etcd), agents on the rest, wait until Ready, then write an admin kubeconfig and a scoped one (k3s-mcp service account) to the kubeconfig folder, plus a record of the cluster's hosts. Returns paths and a CA fingerprint, never tokens or kubeconfig contents. Run plan_cluster first.",
        input_schema={
            "type": "object",
            "properties": {
                **_NODES_SCHEMA,
                "edit_namespaces": {"type": "array", "items": {"type": "string"},
                                    "description": "Namespaces where the scoped identity gets edit (default ['default'])"},
            },
            "required": ["name", "nodes"],
        },
    ),
    Tool(
        name="add_node",
        description="Join a machine to a cluster create_cluster built, as an agent (default) or another server, at the version the cluster runs. Checks the machine over SSH first; dry_run shows the plan. The join token is read from a server and never returned.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Cluster name, as in list_clusters"},
                "host": {"type": "string", "description": "The new machine's IP or hostname, reachable over SSH as the cluster's SSH user"},
                "role": {"type": "string", "enum": ["agent", "server"], "description": "agent (default) or server; servers need the etcd datastore"},
                "dry_run": {"type": "boolean", "description": "Only check the machine and show the plan (default: false)"},
            },
            "required": ["name", "host"],
        },
    ),
    Tool(
        name="remove_node",
        description="Take a node out of a cluster create_cluster built: drain it (emptyDir data is lost), delete the Node (K3s removes a server's etcd member), uninstall K3s over SSH and update the record. Dry run by default; a drain that doesn't finish stops it with the node cordoned and nothing uninstalled. Refuses the only server, and the server the kubeconfigs point at.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Cluster name, as in list_clusters"},
                "host": {"type": "string", "description": "The node's IP or hostname, as recorded (cluster_status lists them)"},
                "dry_run": {"type": "boolean", "description": "Only show the steps (default: true)"},
                "force": {"type": "boolean", "description": "Also delete pods no controller manages, as kubectl drain --force (default: false)"},
            },
            "required": ["name", "host"],
        },
    ),
    Tool(
        name="etcd_snapshot",
        description="etcd snapshots on a cluster create_cluster built (embedded etcd), over SSH: list them, save one now, prune old ones past a retention count, or delete one. get_etcd_snapshots reads them on any K3s cluster.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Cluster name, as in list_clusters"},
                "action": {"type": "string", "enum": ["list", "save", "prune", "delete"], "description": "Default: list"},
                "prefix": {"type": "string", "description": "Snapshot name prefix for save and prune (default: mcp); K3s adds the node and a timestamp. prune matches every name starting with it, so 'mcp' also matches 'mcp-test-…'; K3s's scheduled 'etcd-snapshot-…' ones need prefix etcd-snapshot"},
                "retention": {"type": "integer", "minimum": 1, "description": "prune: how many snapshots with the prefix to keep per server (default: 5)"},
                "snapshot": {"type": "string", "description": "delete: the snapshot's name from action=list"},
            },
            "required": ["name"],
        },
    ),
    Tool(
        name="rotate_certificates",
        description="Renew the K3s certificates on every node of a cluster create_cluster built: servers one at a time, then agents (stop, k3s certificate rotate, start, wait for Ready), then refresh the local admin kubeconfig. The CAs stay, so kubeconfigs keep working. Dry run by default, showing each node's soonest expiry. With one server, the API is down for its restart.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Cluster name, as in list_clusters"},
                "dry_run": {"type": "boolean", "description": "Only show expiry dates and the plan (default: true)"},
            },
            "required": ["name"],
        },
    ),
    Tool(
        name="upgrade_cluster",
        description="Upgrade every node of a cluster create_cluster built to one K3s release, over SSH: servers one at a time, then agents; each is drained, upgraded with the installer, and uncordoned once it reports the new version and is Ready. One minor version at a time; no downgrades. Dry run by default, showing each node's version. A drain that doesn't finish stops it with that node cordoned.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Cluster name, as in list_clusters"},
                "version": {"type": "string", "description": "K3s channel (stable, latest, v1.37) or exact release (v1.37.3+k3s1); a channel is resolved to one release for every node"},
                "dry_run": {"type": "boolean", "description": "Only show versions and the plan (default: true)"},
                "force": {"type": "boolean", "description": "Drains also delete pods no controller manages (default: false)"},
            },
            "required": ["name", "version"],
        },
    ),
    Tool(
        name="destroy_cluster",
        description="Uninstall K3s from every node of a cluster built by create_cluster, then delete its kubeconfigs and record. Defaults to a dry run that lists the nodes and files; pass dry_run=false to do it. Can't be undone: confirm with the user first. Files are kept if any node fails, so it can be retried.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Cluster name, as in list_clusters"},
                "dry_run": {"type": "boolean", "description": "Only list what would be removed (default: true)"},
                "nodes": {"type": "array", "items": {"type": "string"}, "description": "Hosts to uninstall, for a cluster with no record (built elsewhere or before 1.9)"},
                "ssh_user": {"type": "string", "description": "SSH user (default: the recorded one, or ubuntu)"},
                "ssh_key": {"type": "string", "description": "Private key path (default: the recorded one)"},
            },
            "required": ["name"],
        },
    ),
]


TOOLS.extend(API_TOOLS)

# Tools that only read; everything else changes the cluster (or, for the
# provisioning tools, machines)
READ_TOOLS = READ_ONLY_TOOLS | {
    "get_pods", "get_deployments", "get_deployment", "get_services", "get_statefulsets",
    "get_daemonsets", "get_jobs", "get_cronjobs", "get_ingresses", "get_configmaps", "get_pvcs",
    "get_resource", "rollout_status", "rollout_history", "list_clusters", "list_distributions",
    "cluster_status", "get_nodes", "get_logs", "get_events", "describe_pod", "get_resource_usage",
    "get_namespaces", "get_cluster_info", "plan_cluster",
}
# Switching clusters changes nothing in any cluster, so read-only mode keeps it
READ_ONLY_MODE_TOOLS = READ_TOOLS | {"use_cluster"}
DESTRUCTIVE = DESTRUCTIVE_TOOLS | {"restart_pod", "execute_command", "apply_manifest",
                                   "delete_resource", "rollout_undo", "create_cluster", "remove_node",
                                   "etcd_snapshot", "rotate_certificates", "upgrade_cluster", "destroy_cluster"}
IDEMPOTENT = IDEMPOTENT_TOOLS | {"scale_deployment", "cordon_node", "uncordon_node",
                                 "apply_manifest", "delete_resource", "use_cluster"}

for _tool in TOOLS + PROVISIONING_TOOLS:
    _read = _tool.name in READ_TOOLS
    _tool.annotations = ToolAnnotations(
        read_only_hint=_read,
        destructive_hint=None if _read else _tool.name in DESTRUCTIVE,
        idempotent_hint=None if _read else _tool.name in IDEMPOTENT,
        open_world_hint=_tool.name in ("list_distributions", *PROVISIONING_TOOLS_NAMES),
    )
    _tool.output_schema = output_schema(_tool.name)


async def list_tools() -> list[Tool]:
    """List available tools."""
    tools = TOOLS + PROVISIONING_TOOLS if PROVISIONING else TOOLS
    if READ_ONLY:
        tools = [t for t in tools if t.name in READ_ONLY_MODE_TOOLS]
    return tools


# Tools that never touch the active cluster, so they work before one is connected
NO_CLUSTER_TOOLS = {"list_clusters", "use_cluster", "list_distributions", "cluster_status",
                    *PROVISIONING_TOOLS_NAMES}
# provision.py is asyncio-native (subprocesses, and its blocking calls already in
# threads), so its tools stay on the server's event loop
EVENT_LOOP_TOOLS = {"list_distributions", "cluster_status", *PROVISIONING_TOOLS_NAMES}


def _ns(a: dict) -> str:
    """The namespace argument, or the default namespace."""
    return a.get("namespace") or DEFAULT_NAMESPACE


async def _rollout_history(a: dict) -> Any:
    suffix = k3s._rollout_kind(a.get("kind") or "Deployment")
    if suffix == "deployment":
        return await k3s.rollout_history(name=a["name"], namespace=_ns(a))
    return await k3s.revision_history(suffix, a["name"], _ns(a))


async def _rollout_undo(a: dict) -> Any:
    suffix = k3s._rollout_kind(a.get("kind") or "Deployment")
    if suffix == "deployment":
        return await k3s.rollout_undo(name=a["name"], namespace=_ns(a), to_revision=a.get("to_revision"))
    return await k3s.revision_undo(suffix, a["name"], _ns(a), a.get("to_revision"))


async def _list_distributions(a: dict) -> Any:
    result = await provision.list_distributions()
    result["provisioning"] = {
        "enabled": PROVISIONING,
        "tools": PROVISIONING_TOOLS_NAMES,
        "note": PROVISIONING_STATUS,
    }
    return result


async def _drain_with(api_client, node: str, force: bool) -> dict:
    """drain_node's logic against another cluster's admin ApiClient, on a worker thread."""
    other = object.__new__(K3sClient)
    other.load_error, other.cluster_name = None, "(provisioning)"
    other._connect(api_client)
    return await asyncio.to_thread(asyncio.run, other.drain_node(
        node, delete_emptydir_data=True, force=force, timeout_seconds=300))


async def _build_cluster(name: str, a: dict) -> Any:
    if not PROVISIONING:
        raise ValueError(
            f"{name} is disabled: K3S_PROVISIONING isn't set to true. It runs root commands over SSH "
            "with your key, which no kubeconfig's RBAC can limit, so it's opt-in. Add "
            "K3S_PROVISIONING=true to this server's environment and restart your MCP client.")
    if name == "add_node":
        return await provision.add_node(a["name"], a["host"], KUBECONFIG_DIR, role=a.get("role", "agent"),
                                        dry_run=a.get("dry_run", False))
    if name == "remove_node":
        return await provision.remove_node(a["name"], a["host"], KUBECONFIG_DIR, drain=_drain_with,
                                           dry_run=a.get("dry_run", True), force=a.get("force", False))
    if name == "etcd_snapshot":
        return await provision.etcd_snapshot(a["name"], KUBECONFIG_DIR, action=a.get("action", "list"),
                                             prefix=a.get("prefix", "mcp"), snapshot=a.get("snapshot"),
                                             retention=a.get("retention"))
    if name == "rotate_certificates":
        return await provision.rotate_certificates(a["name"], KUBECONFIG_DIR, dry_run=a.get("dry_run", True))
    if name == "upgrade_cluster":
        return await provision.upgrade_cluster(a["name"], KUBECONFIG_DIR, a["version"], drain=_drain_with,
                                               dry_run=a.get("dry_run", True), force=a.get("force", False))
    if name == "destroy_cluster":
        result = await provision.destroy_cluster(
            a["name"], KUBECONFIG_DIR, dry_run=a.get("dry_run", True), nodes=a.get("nodes"),
            ssh_user=a.get("ssh_user"), ssh_key=a.get("ssh_key"))
        if not result["dry_run"] and k3s.cluster_name == a["name"]:
            add_note(f"{a['name']} was the active cluster; use_cluster another one")
        return result
    build = {k: a[k] for k in ("distribution", "version", "ssh_user", "ssh_key", "servers", "datastore",
                               "registration_address") if a.get(k)}
    if name == "plan_cluster":
        return await provision.plan_cluster(a["name"], a["nodes"], KUBECONFIG_DIR, **build)
    return await provision.create_cluster(a["name"], a["nodes"], KUBECONFIG_DIR,
                                          edit_namespaces=a.get("edit_namespaces"), **build)


def _namespace_list(tool: str):
    return lambda a: getattr(k3s, tool)(namespace=a.get("namespace"))


# Tool name -> handler taking the arguments. Handlers look up k3s when they run,
# so use_cluster (and tests) can swap it. Adding a tool: its Tool definition, one
# entry here (or in api.API_HANDLERS), and its read/write sets.
ROUTES: dict[str, Any] = {
    **{name: (lambda h: lambda a: h(k3s, a))(handler) for name, handler in API_HANDLERS.items()},
    **{tool: _namespace_list(tool) for tool in (
        "get_deployments", "get_services", "get_statefulsets", "get_daemonsets", "get_jobs",
        "get_cronjobs", "get_ingresses", "get_pvcs")},
    "get_pods": lambda a: k3s.get_pods(namespace=a.get("namespace"), labels=a.get("labels"),
                                       limit=a.get("limit", 500)),
    "get_deployment": lambda a: k3s.get_deployment(name=a["name"], namespace=_ns(a)),
    "get_configmaps": lambda a: k3s.get_configmaps(
        namespace=a.get("namespace") or (DEFAULT_NAMESPACE if a.get("name") else None),
        name=a.get("name")),
    "get_resource": lambda a: k3s.get_resource(
        kind=a["kind"], name=a.get("name"), namespace=a.get("namespace"),
        api_version=a.get("api_version"), labels=a.get("labels"), limit=a.get("limit", 100)),
    "rollout_status": lambda a: k3s.rollout_status(
        kind=a.get("kind", "Deployment"), name=a["name"], namespace=_ns(a),
        wait_seconds=a.get("wait_seconds", 0)),
    "rollout_history": _rollout_history,
    "rollout_restart": lambda a: k3s.rollout_restart(
        kind=a.get("kind", "Deployment"), name=a["name"], namespace=_ns(a)),
    "rollout_undo": _rollout_undo,
    "cordon_node": lambda a: k3s.set_node_schedulable(name=a["name"], schedulable=False),
    "uncordon_node": lambda a: k3s.set_node_schedulable(name=a["name"], schedulable=True),
    "list_distributions": _list_distributions,
    "cluster_status": lambda a: provision.cluster_status(a["name"], KUBECONFIG_DIR),
    "plan_cluster": lambda a: _build_cluster("plan_cluster", a),
    "create_cluster": lambda a: _build_cluster("create_cluster", a),
    "add_node": lambda a: _build_cluster("add_node", a),
    "remove_node": lambda a: _build_cluster("remove_node", a),
    "etcd_snapshot": lambda a: _build_cluster("etcd_snapshot", a),
    "rotate_certificates": lambda a: _build_cluster("rotate_certificates", a),
    "upgrade_cluster": lambda a: _build_cluster("upgrade_cluster", a),
    "destroy_cluster": lambda a: _build_cluster("destroy_cluster", a),
    "list_clusters": lambda a: k3s.list_clusters(),
    "use_cluster": lambda a: k3s.use_cluster(name=a["name"]),
    "get_nodes": lambda a: k3s.get_nodes(),
    "scale_deployment": lambda a: k3s.scale_deployment(
        name=a["name"], namespace=_ns(a), replicas=a["replicas"]),
    "restart_pod": lambda a: k3s.restart_pod(name=a["name"], namespace=_ns(a)),
    "get_logs": lambda a: k3s.get_logs(
        pod_name=a.get("pod_name"), namespace=_ns(a), container=a.get("container"),
        tail_lines=a.get("tail_lines", 100), previous=a.get("previous", False),
        since_seconds=a.get("since_seconds"), timestamps=a.get("timestamps", False),
        labels=a.get("labels"), workload=a.get("workload"), limit_bytes=a.get("limit_bytes"),
        follow_seconds=a.get("follow_seconds"), since_time=a.get("since_time")),
    "get_events": lambda a: k3s.get_events(
        namespace=a.get("namespace"), name=a.get("name"), kind=a.get("kind"),
        event_type=a.get("type"), limit=a.get("limit", 50)),
    "describe_pod": lambda a: k3s.describe_pod(name=a["name"], namespace=_ns(a)),
    "get_resource_usage": lambda a: k3s.get_resource_usage(
        kind=a.get("kind", "pods"), namespace=a.get("namespace")),
    "execute_command": lambda a: k3s.execute_command(
        pod_name=a["pod_name"], namespace=_ns(a), command=a["command"],
        container=a.get("container"), timeout_seconds=a.get("timeout_seconds", 60)),
    "apply_manifest": lambda a: k3s.apply_manifest(
        manifest_yaml=a["manifest_yaml"], namespace=a.get("namespace"),
        dry_run=a.get("dry_run", False), force=a.get("force", False)),
    "delete_resource": lambda a: k3s.delete_resource(
        kind=a["kind"], name=a["name"], namespace=_ns(a), api_version=a.get("api_version"),
        dry_run=a.get("dry_run", False)),
    "get_namespaces": lambda a: k3s.get_namespaces(),
    "get_cluster_info": lambda a: k3s.get_cluster_info(),
}


async def _route(name: str, arguments: dict) -> Any:
    """Run one tool and return its result."""
    handler = ROUTES.get(name)
    if handler is None:
        raise ValueError(f"Unknown tool: {name}")
    return await handler(arguments)


async def _run(name: str, arguments: dict) -> Any:
    """
    Run a tool without blocking the server.

    The Kubernetes client is synchronous, so a slow call would stall the stdio
    loop, pings and cancellations included. Each call runs on a worker thread
    with its own event loop instead; the notes list is shared through the
    copied context.
    """
    if name in EVENT_LOOP_TOOLS:
        return await _route(name, arguments)
    return await asyncio.to_thread(asyncio.run, _route(name, arguments))


async def call_tool(name: str, arguments: Any) -> list[TextContent]:
    """Run a tool and return its text content; raises on failure."""
    return (await _execute(name, arguments))[0]


async def _execute(name: str, arguments: Any) -> tuple[list[TextContent], dict | None]:
    """
    Run a tool.

    Returns:
        The text content, and the structured result for tools with an output schema
    """
    try:
        # Get default namespace if not provided
        if "namespace" in arguments and not arguments.get("namespace"):
            arguments["namespace"] = DEFAULT_NAMESPACE

        if READ_ONLY and name not in READ_ONLY_MODE_TOOLS:
            raise ValueError(f"{name} changes the cluster and K3S_READ_ONLY is on")

        if k3s.load_error and name not in NO_CLUSTER_TOOLS:
            raise RuntimeError(f"No cluster is connected. {k3s.load_error}")

        notes = collect_notes()
        result = await _run(name, arguments)

        # Format response
        if isinstance(result, str):
            # For logs and command output
            content = [TextContent(type="text", text=result)]
        else:
            # For structured data
            content = [TextContent(type="text", text=json.dumps(result, indent=2))]
        # With several clusters available, say which one answered
        if k3s.multi_cluster() and name not in ("list_clusters", "use_cluster", "list_distributions",
                                                 "cluster_status", "plan_cluster", "create_cluster"):
            content.append(TextContent(type="text", text=f"cluster: {k3s.cluster_name}"))
        content.extend(TextContent(type="text", text=f"note: {n}") for n in notes)
        data = structured(result, notes) if output_schema(name) is not None else None
        return content, data

    except Exception as e:
        # _on_call_tool turns this into a result with isError: true, so clients
        # can tell a failure from a result without parsing the text
        # Name the cluster only for tools that act on the active one
        where = (f" on {k3s.cluster_name}"
                 if k3s.multi_cluster() and not k3s.load_error and name not in NO_CLUSTER_TOOLS else "")
        error_msg = f"Error executing {name}{where}: {str(e)}"
        print(error_msg, file=sys.stderr)
        raise Exception(error_msg) from e


# Arguments are checked against each tool's input schema before it runs; the
# 1.x SDK did this itself, the 2.x lowlevel Server leaves it to the handler
_VALIDATORS = {t.name: Draft202012Validator(t.input_schema) for t in TOOLS + PROVISIONING_TOOLS}


def _error(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


async def _on_list_tools(ctx: ServerRequestContext,
                         params: PaginatedRequestParams | None) -> ListToolsResult:
    return ListToolsResult(tools=await list_tools())


async def _on_call_tool(ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
    """
    The MCP tools/call handler. Failures come back as results with isError: true,
    not as JSON-RPC errors, so the model sees the message and can correct itself.
    """
    arguments = dict(params.arguments or {})
    # Tools run on worker threads, so progress hops back to this loop to be sent
    loop = asyncio.get_running_loop()
    sent: list = []

    def progress(value: float, total: float | None, message: str | None) -> None:
        sent.append(asyncio.run_coroutine_threadsafe(
            ctx.session.report_progress(value, total, message), loop))

    set_progress(progress)
    validator = _VALIDATORS.get(params.name)
    if validator:
        problem = best_match(validator.iter_errors(arguments))
        if problem:
            where = ".".join(str(p) for p in problem.absolute_path)
            return _error(f"Input validation error{f' at {where}' if where else ''}: {problem.message}")
    try:
        content, data = await _execute(params.name, arguments)
        if sent:  # let the last updates go out before the result
            await asyncio.wait([asyncio.wrap_future(f) for f in sent], timeout=2)
        return CallToolResult(content=content, structured_content=data)
    except Exception as e:
        return _error(str(e))


async def _on_list_resources(ctx: ServerRequestContext,
                             params: PaginatedRequestParams | None) -> ListResourcesResult:
    return ListResourcesResult(resources=[
        Resource(uri=uri, name=name, description=description, mime_type="application/json")
        for uri, (name, description, _, _) in resources.RESOURCES.items()])


async def _on_list_resource_templates(ctx: ServerRequestContext,
                                      params: PaginatedRequestParams | None) -> ListResourceTemplatesResult:
    return ListResourceTemplatesResult(resource_templates=[
        ResourceTemplate(uri_template=uri, name=name, description=description, mime_type="application/json")
        for uri, name, description, _, _ in resources.TEMPLATES])


async def _on_read_resource(ctx: ServerRequestContext, params: ReadResourceRequestParams) -> ReadResourceResult:
    """A resource is a read tool's result; failures are JSON-RPC errors, as resources have no isError."""
    uri = str(params.uri)
    target = resources.resolve(uri)
    if target is None:
        raise MCPError(INVALID_PARAMS, f"Unknown resource: {uri}")
    tool, arguments = target
    try:
        content = await call_tool(tool, arguments)
    except Exception as e:
        raise MCPError(INVALID_PARAMS, str(e)) from None
    text = content[0].text
    notes = [c.text for c in content[1:] if c.text.startswith("note: ")]
    if notes:  # keep the resource valid JSON
        text = json.dumps({"items" if text.lstrip().startswith("[") else "result": json.loads(text),
                           "notes": [n[len("note: "):] for n in notes]}, indent=2)
    return ReadResourceResult(contents=[TextResourceContents(uri=uri, text=text, mime_type="application/json")])


async def _on_list_prompts(ctx: ServerRequestContext, params: PaginatedRequestParams | None) -> ListPromptsResult:
    return ListPromptsResult(prompts=[
        Prompt(name=name, description=description,
               arguments=[PromptArgument(name=a, description=d, required=r) for a, d, r in args])
        for name, (description, args, _) in resources.PROMPTS.items()])


async def _on_get_prompt(ctx: ServerRequestContext, params: GetPromptRequestParams) -> GetPromptResult:
    if params.name not in resources.PROMPTS:
        raise MCPError(INVALID_PARAMS, f"Unknown prompt: {params.name}")
    try:
        description, text = resources.render_prompt(params.name, dict(params.arguments or {}), DEFAULT_NAMESPACE)
    except ValueError as e:
        raise MCPError(INVALID_PARAMS, str(e)) from None
    return GetPromptResult(description=description, messages=[
        PromptMessage(role="user", content=TextContent(type="text", text=text))])


app = Server(
    "k3s-mcp-server",
    version=__version__,
    instructions=INSTRUCTIONS,
    on_list_tools=_on_list_tools,
    on_call_tool=_on_call_tool,
    on_list_resources=_on_list_resources,
    on_list_resource_templates=_on_list_resource_templates,
    on_read_resource=_on_read_resource,
    on_list_prompts=_on_list_prompts,
    on_get_prompt=_on_get_prompt,
)


async def main():
    """Main entry point for the MCP server."""
    print("Starting K3s MCP Server...", file=sys.stderr)
    print(f"Using kubeconfig: {KUBECONFIG}", file=sys.stderr)
    print(f"Cluster folder: {KUBECONFIG_DIR}", file=sys.stderr)
    print(f"Default namespace: {DEFAULT_NAMESPACE}", file=sys.stderr)

    # Run the server
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await app.run(
            read_stream,
            write_stream,
            app.create_initialization_options()
        )


def run():
    """Console-script entry point."""
    import asyncio
    asyncio.run(main())


if __name__ == "__main__":
    run()
