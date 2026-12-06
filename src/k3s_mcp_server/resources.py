"""
MCP resources and prompts.

Resources are read-only views of the active cluster that a client can attach as
context without a tool call. Each one is backed by a read tool, so it follows
the same RBAC, redaction and caps. Prompts are starting points for common jobs;
they tell the model which tools to use, in what order, and what to look for.
"""

from __future__ import annotations

import re

# URI -> (name, description, tool, arguments)
RESOURCES: dict[str, tuple[str, str, str, dict]] = {
    "k3s://cluster/info": ("Cluster info", "Version, platform, node and namespace counts of the active cluster",
                           "get_cluster_info", {}),
    "k3s://cluster/health": ("Cluster health", "API server readyz and livez checks, node conditions and "
                             "problem pods", "cluster_health", {}),
    "k3s://cluster/nodes": ("Nodes", "Every node with status, roles, versions, capacity and K3s details",
                            "get_nodes", {}),
    "k3s://cluster/namespaces": ("Namespaces", "Every namespace with its status", "get_namespaces", {}),
    "k3s://cluster/api-resources": ("API resources", "Every kind the cluster serves, with short names, "
                                    "groups and verbs, like kubectl api-resources", "api_resources", {}),
}

# Templates: (uri_template, name, description, pattern, tool, how to build the arguments)
TEMPLATES = [
    ("k3s://namespaces/{namespace}/pods/{name}", "Pod details",
     "One pod: status, conditions, container states and recent events (env values hidden)",
     re.compile(r"^k3s://namespaces/(?P<namespace>[a-z0-9-]+)/pods/(?P<name>[a-z0-9.-]+)$"), "describe_pod"),
    ("k3s://namespaces/{namespace}/events", "Namespace events",
     "The 50 newest events in a namespace",
     re.compile(r"^k3s://namespaces/(?P<namespace>[a-z0-9-]+)/events$"), "get_events"),
]


def resolve(uri: str) -> tuple[str, dict] | None:
    """The tool and arguments behind a resource URI, or None."""
    if uri in RESOURCES:
        _, _, tool, args = RESOURCES[uri]
        return tool, dict(args)
    for _, _, _, pattern, tool in TEMPLATES:
        m = pattern.match(uri)
        if m:
            return tool, m.groupdict()
    return None


# name -> (description, [(argument, description, required)], template)
PROMPTS: dict[str, tuple[str, list[tuple[str, str, bool]], str]] = {
    "diagnose_pod": (
        "Find out why a pod is failing, pending or restarting",
        [("name", "Pod name", True), ("namespace", "Namespace (default: the server's default)", False)],
        "Find out why pod {name} in namespace {namespace} isn't healthy, and say what to do about it.\n\n"
        "1. describe_pod: phase, conditions, each container's state, last termination reason and exit "
        "code, restart counts and recent events.\n"
        "2. If a container restarted or crashed, get_logs with previous=true for the crashed run, then "
        "the current logs.\n"
        "3. If it's Pending: get_events for the pod (scheduling and image pull messages), get_nodes for "
        "capacity, taints and cordons, and get_pvcs if it mounts a claim.\n"
        "4. If it belongs to a Deployment, rollout_status and rollout_history show whether a recent change "
        "caused it.\n\n"
        "Give the cause first, with the evidence (the exact message, exit code or event), then the fix. "
        "Don't change anything in the cluster unless asked.",
    ),
    "check_rollout": (
        "Check whether a Deployment, StatefulSet or DaemonSet rollout is healthy",
        [("name", "Workload name", True), ("namespace", "Namespace (default: the server's default)", False),
         ("kind", "Deployment, StatefulSet or DaemonSet (default: Deployment)", False)],
        "Is the rollout of {kind} {name} in namespace {namespace} healthy?\n\n"
        "1. rollout_status with wait_seconds=60: done, stuck, or failed (progress deadline exceeded).\n"
        "2. rollout_history: what the latest revision changed (images, change cause).\n"
        "3. get_pods with the workload's labels: are the new pods Ready, and are any restarting?\n"
        "4. For pods that aren't Ready, describe_pod and get_logs.\n"
        "5. get_events for the workload and its pods.\n\n"
        "Answer healthy or not, then why. If it's broken, say whether rollout_undo would help and to "
        "which revision, but don't run it unless asked.",
    ),
    "namespace_changes": (
        "Summarise what changed in a namespace recently",
        [("namespace", "Namespace (default: the server's default)", False)],
        "What changed in namespace {namespace} recently?\n\n"
        "1. get_events for the namespace (newest first): scaling, rollouts, kills, failures.\n"
        "2. get_deployments, get_statefulsets and get_daemonsets, then rollout_history for any workload "
        "whose events show a rollout.\n"
        "3. get_replicasets: new ReplicaSets mark new Deployment revisions.\n"
        "4. get_pods: recent restarts and pods that aren't Running.\n\n"
        "List the changes newest first, with time, object and what changed. Point out anything that "
        "looks like a problem.",
    ),
}


def render_prompt(name: str, arguments: dict, default_namespace: str) -> tuple[str, str]:
    """A prompt's description and text, with its arguments filled in."""
    description, args, template = PROMPTS[name]
    missing = [a for a, _, required in args if required and not arguments.get(a)]
    if missing:
        raise ValueError(f"{name} needs {', '.join(missing)}")
    values = {"namespace": default_namespace, "kind": "Deployment", **{k: v for k, v in arguments.items() if v}}
    return description, template.format(**values)
