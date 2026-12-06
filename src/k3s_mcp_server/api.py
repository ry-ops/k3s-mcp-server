"""
API coverage beyond the core tools: permissions, node drain, generic scale, patch,
labels and taints, more rollout and CronJob operations, waiting, diffs, discovery,
health, summaries for the kinds people read most, and the CRDs K3s adds.

The methods live on a mixin that K3sClient inherits, so they share its API client,
kind resolution and error formatting. Each tool is declared once in API_TOOLS and
dispatched through API_HANDLERS.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import Counter
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

import yaml
from kubernetes import client
from kubernetes.client.rest import ApiException
from kubernetes.dynamic.exceptions import NotFoundError
from kubernetes.utils import parse_quantity
from mcp.types import Tool

DEFAULT_NAMESPACE = os.getenv("K3S_DEFAULT_NAMESPACE", "default")
FIELD_MANAGER = "k3s-mcp-server"

# Seconds before any Kubernetes API request gives up (0 waits forever)
REQUEST_TIMEOUT = float(os.getenv("K3S_REQUEST_TIMEOUT", "30"))
# Most objects one list call returns; more are reported, not returned
LIST_LIMIT = 1000

ENV_HIDDEN = "(hidden: env values can hold credentials)"
_LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"
_ENV_VALUE_PATH = re.compile(r"\benv\[\d+\]\.value$")
_ENV_PATH = re.compile(r"\benv(\[\d+\])?$")

# Notes a tool call collects for the client, such as "output was cut"
_NOTES: ContextVar[list | None] = ContextVar("k3s_mcp_notes", default=None)


def add_note(message: str) -> None:
    """Tell the client something about this call's result, such as a cut list."""
    notes = _NOTES.get()
    if notes is not None and message not in notes:
        notes.append(message)


# Where report_progress sends updates for the current call (set per tools/call)
_PROGRESS: ContextVar[Any] = ContextVar("k3s_mcp_progress", default=None)


def report_progress(progress: float, total: float | None = None, message: str | None = None) -> None:
    """
    Tell the client how a long call is going. Safe from any thread; does nothing
    when the client didn't ask for progress or outside a tool call.
    """
    send = _PROGRESS.get()
    if send is not None:
        send(progress, total, message)


def set_progress(send) -> None:
    """Route report_progress for the current call to send(progress, total, message)."""
    _PROGRESS.set(send)


def collect_notes() -> list:
    """Start collecting notes for the current call; returns the list they land in."""
    notes: list = []
    _NOTES.set(notes)
    return notes


def apply_request_timeout(api_client):
    """
    Give every request through this ApiClient a default timeout.

    The client has no global setting, and a call without _request_timeout waits
    forever on an API server that stops answering. Both the old and the new
    (37+) generated transports call rest_client.request, so wrapping it covers
    typed, dynamic and raw calls alike.
    """
    rest = api_client.rest_client
    if REQUEST_TIMEOUT <= 0 or getattr(rest, "_k3s_mcp_timeout", False):
        return api_client
    original = rest.request

    def request(*args, **kwargs):
        if kwargs.get("_request_timeout") is None:
            kwargs["_request_timeout"] = REQUEST_TIMEOUT
        return original(*args, **kwargs)

    rest.request = request
    rest._k3s_mcp_timeout = True
    return api_client


def _redact_last_applied(text: Any) -> Any:
    """kubectl's last-applied annotation holds the whole manifest, env values included."""
    if not isinstance(text, str):
        return text
    try:
        return json.dumps(redact_env(json.loads(text)), separators=(",", ":"))
    except ValueError:
        return "(hidden: not valid JSON)"


def redact_env(obj: Any) -> Any:
    """
    A copy with every literal env value hidden: in pod specs, pod templates
    (Deployments, Jobs, CronJobs, custom resources) and kubectl's last-applied
    annotation. valueFrom references are kept; they name a source, not a value.
    """
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if key == "env" and isinstance(value, list):
                out[key] = [{**e, "value": ENV_HIDDEN}
                            if isinstance(e, dict) and e.get("value") not in (None, "")
                            else redact_env(e) for e in value]
            elif key == _LAST_APPLIED:
                out[key] = _redact_last_applied(value)
            else:
                out[key] = redact_env(value)
        return out
    if isinstance(obj, list):
        return [redact_env(x) for x in obj]
    return obj


def _redact_change(change: dict) -> dict:
    """Hide env values in one diff_manifest change."""
    path = change["path"]
    for side in ("before", "after"):
        if side not in change:
            continue
        value = change[side]
        if _ENV_VALUE_PATH.search(path):
            change[side] = ENV_HIDDEN
        elif _ENV_PATH.search(path):
            change[side] = (redact_env({"env": value})["env"] if isinstance(value, list)
                            else redact_env({"env": [value]})["env"][0])
        elif path.endswith(_LAST_APPLIED):
            change[side] = _redact_last_applied(value)
        else:
            change[side] = redact_env(value)
    return change

_PATCH_TYPES = {
    "merge": "application/merge-patch+json",
    "strategic": "application/strategic-merge-patch+json",
    "json": "application/json-patch+json",
}
_TAINT_EFFECTS = ("NoSchedule", "PreferNoSchedule", "NoExecute")
_SENSITIVE_ARG_WORDS = ("token", "password", "secret", "datastore-endpoint", "key")
_MAX_LOG_PODS = 10


def _log_time_ns(text: str | None) -> int | None:
    """An RFC 3339 time as nanoseconds since the epoch, keeping all 9 fractional digits."""
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)", (text or "").strip())
    if not m:
        return None
    zone = "+00:00" if m.group(3) == "Z" else m.group(3)
    seconds = datetime.fromisoformat(m.group(1) + zone).timestamp()
    return int(seconds) * 1_000_000_000 + int((m.group(2) or "0").ljust(9, "0"))


def _first_sentence(text: str | None, limit: int = 200) -> str | None:
    """The first sentence of an OpenAPI description, cut to a readable length."""
    if not text:
        return None
    sentence = text.split(". ")[0].strip()
    return sentence if len(sentence) <= limit else sentence[: limit - 1] + "…"


def _dig(obj: Any, path: str) -> Any:
    """Follow a dotted path through dicts and list indexes (status.conditions.0.type)."""
    for part in [p for p in path.strip(".").split(".") if p]:
        if isinstance(obj, list) and part.isdigit() and int(part) < len(obj):
            obj = obj[int(part)]
        elif isinstance(obj, dict):
            obj = obj.get(part)
        else:
            return None
    return obj


def _diff(before: Any, after: Any, path: str = "", out: list | None = None) -> list:
    """Field-by-field differences between two JSON-like values."""
    out = [] if out is None else out
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            sub = f"{path}.{key}" if path else str(key)
            if key not in before:
                out.append({"path": sub, "change": "added", "after": after[key]})
            elif key not in after:
                out.append({"path": sub, "change": "removed", "before": before[key]})
            else:
                _diff(before[key], after[key], sub, out)
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for i, (b, a) in enumerate(zip(before, after, strict=True)):
            _diff(b, a, f"{path}[{i}]", out)
    elif before != after:
        out.append({"path": path, "change": "changed", "before": before, "after": after})
    return out


class ApiCoverageMixin:
    """Tools for the parts of the Kubernetes and K3s APIs the core tools don't reach."""

    # Helpers -----------------------------------------------------------------

    def _call(self, what: str, fn, *args, **kwargs):
        """Run one API call, turning ApiException into a readable error."""
        try:
            return fn(*args, **kwargs)
        except ApiException as e:
            raise Exception(f"Failed to {what}: {self._api_error_message(e)}") from None

    def _api(self, cls):
        return cls(self.api_client)

    def _selector_str(self, sel) -> str:
        """A LabelSelector (object or dict) as a label-selector string."""
        if sel is None:
            return ""
        if not isinstance(sel, dict):
            sel = self.api_client.sanitize_for_serialization(sel)
        parts = [f"{k}={v}" for k, v in (sel.get("matchLabels") or {}).items()]
        for e in sel.get("matchExpressions") or []:
            op, key, vals = e.get("operator"), e.get("key"), ",".join(e.get("values") or [])
            if op == "In":
                parts.append(f"{key} in ({vals})")
            elif op == "NotIn":
                parts.append(f"{key} notin ({vals})")
            elif op == "Exists":
                parts.append(key)
            elif op == "DoesNotExist":
                parts.append(f"!{key}")
        return ",".join(parts)

    def _list_custom(self, group: str, versions: tuple, plural: str,
                     namespace: str | None = None, labels: str | None = None):
        """List a custom resource, trying each version; None when the CRD isn't installed."""
        for version in versions:
            try:
                if namespace:
                    r = self.custom_objects.list_namespaced_custom_object(
                        group, version, namespace, plural, label_selector=labels or "")
                else:
                    r = self.custom_objects.list_cluster_custom_object(
                        group, version, plural, label_selector=labels or "")
                return r.get("items", [])
            except ApiException as e:
                if e.status == 404:
                    continue
                raise Exception(f"Failed to list {plural}.{group}: "
                                f"{self._api_error_message(e)}") from None
        return None

    @staticmethod
    def _meta(item: dict) -> dict:
        m = item.get("metadata", {})
        out = {"name": m.get("name")}
        if m.get("namespace"):
            out["namespace"] = m["namespace"]
        return out

    def _raw_get(self, path: str, query: list | None = None):
        """GET a raw API path; returns (status, body text)."""
        # DynamicClient.request keeps one signature across kubernetes-client
        # releases, while ApiClient.call_api changed in 37
        try:
            resp = self.dynamic.request("get", path, query_params=list(query or []),
                                        header_params={"Accept": "application/json, */*"},
                                        serialize=False)
            data = resp.data
            return resp.status, data.decode("utf-8", "replace") if isinstance(data, bytes) else data
        except ApiException as e:
            return e.status, (e.body.decode("utf-8", "replace") if isinstance(e.body, bytes)
                              else e.body or "")

    def _job_status(self, j) -> str:
        conditions = {c.type for c in j.status.conditions or [] if c.status == "True"}
        for t in ("Complete", "Failed", "Suspended"):
            if t in conditions:
                return t
        return "Running" if j.status.active else "Pending"

    @staticmethod
    def _pod_status(pod) -> str:
        """A pod's status as kubectl's STATUS column shows it."""
        status = pod.status
        reason = status.reason or status.phase or "Unknown"
        init_specs = pod.spec.init_containers or []
        initializing = False
        for i, cs in enumerate(status.init_container_statuses or []):
            t, w = cs.state.terminated if cs.state else None, cs.state.waiting if cs.state else None
            if t and t.exit_code == 0:
                continue
            initializing = True
            if t:
                reason = "Init:" + (t.reason or (f"Signal:{t.signal}" if t.signal else f"ExitCode:{t.exit_code}"))
            elif w and w.reason and w.reason != "PodInitializing":
                reason = "Init:" + w.reason
            else:
                reason = f"Init:{i}/{len(init_specs)}"
            break
        if not initializing:
            running = False
            for cs in reversed(status.container_statuses or []):
                state = cs.state
                if state and state.waiting and state.waiting.reason:
                    reason = state.waiting.reason
                elif state and state.terminated and state.terminated.reason:
                    reason = state.terminated.reason
                elif state and state.terminated:
                    t = state.terminated
                    reason = f"Signal:{t.signal}" if t.signal else f"ExitCode:{t.exit_code}"
                elif cs.ready and state and state.running:
                    running = True
            if reason == "Completed" and running:
                ready = any(c.type == "Ready" and c.status == "True" for c in status.conditions or [])
                reason = "Running" if ready else "NotReady"
        if pod.metadata.deletion_timestamp and status.reason != "NodeLost":
            reason = "Terminating"
        return reason

    # Permissions ---------------------------------------------------------------

    async def can_i(self, verb: str, resource: str, namespace: str | None = None,
                    name: str | None = None, group: str | None = None) -> dict:
        """Ask the API server whether the current identity may do something."""
        authz = self._api(client.AuthorizationV1Api)
        if resource.startswith("/"):
            attrs = {"non_resource_attributes": client.V1NonResourceAttributes(path=resource, verb=verb)}
            target = resource
        else:
            plural, _, sub = resource.partition("/")
            namespaced = True
            if group is None:
                try:
                    r = self._resolve_kind(plural)
                    plural, group, namespaced = r.name, r.group or "", r.namespaced
                except Exception:
                    group = ""
            ns = namespace if namespaced else None
            attrs = {"resource_attributes": client.V1ResourceAttributes(
                verb=verb, resource=plural, subresource=sub or None, group=group,
                namespace=ns, name=name)}
            target = f"{plural}{'.' + group if group else ''}{'/' + sub if sub else ''}"
            if name:
                target += f" {name}"
            if ns:
                target += f" in {ns}"
            elif namespaced:
                target += " in all namespaces"
        review = client.V1SelfSubjectAccessReview(spec=client.V1SelfSubjectAccessReviewSpec(**attrs))
        result = self._call("check access", authz.create_self_subject_access_review, review)
        st = result.status
        return {"verb": verb, "target": target, "allowed": bool(st.allowed),
                "denied": bool(st.denied), "reason": st.reason or None,
                "error": st.evaluation_error or None}

    async def whoami(self) -> dict:
        """Who the API server thinks the current identity is."""
        api = self._api(client.AuthenticationV1Api)
        try:
            review = api.create_self_subject_review(client.V1SelfSubjectReview())
        except ApiException as e:
            if e.status == 404:
                raise Exception("SelfSubjectReview needs Kubernetes 1.28 or newer") from None
            raise Exception(f"Failed to ask who I am: {self._api_error_message(e)}") from None
        user = review.status.user_info
        return {"cluster": self.cluster_name, "username": user.username, "uid": user.uid,
                "groups": user.groups or [], "extra_keys": sorted((user.extra or {}).keys())}

    async def list_permissions(self, namespace: str) -> dict:
        """Everything the current identity may do in a namespace."""
        authz = self._api(client.AuthorizationV1Api)
        review = client.V1SelfSubjectRulesReview(
            spec=client.V1SelfSubjectRulesReviewSpec(namespace=namespace))
        st = self._call("list permissions", authz.create_self_subject_rules_review, review).status

        def res(r):
            groups = r.api_groups or [""]
            return [f"{n}.{g}" if g else n for g in groups for n in r.resources or []]

        return {
            "namespace": namespace,
            "rules": [{"verbs": r.verbs, "resources": res(r),
                       **({"names": r.resource_names} if r.resource_names else {})}
                      for r in st.resource_rules or []],
            "non_resource_rules": [{"verbs": r.verbs, "urls": r.non_resource_ur_ls
                                    if hasattr(r, "non_resource_ur_ls") else r.non_resource_urls}
                                   for r in st.non_resource_rules or []],
            "incomplete": bool(st.incomplete),
            "error": st.evaluation_error or None,
        }

    # Nodes ---------------------------------------------------------------------

    def _evict(self, pod, dry_run: bool, grace: int | None):
        body = client.V1Eviction(
            metadata=client.V1ObjectMeta(name=pod.metadata.name, namespace=pod.metadata.namespace),
            delete_options=client.V1DeleteOptions(grace_period_seconds=grace) if grace is not None else None)
        self.core_v1.create_namespaced_pod_eviction(
            name=pod.metadata.name, namespace=pod.metadata.namespace, body=body,
            dry_run="All" if dry_run else None)

    async def drain_node(self, name: str, dry_run: bool = False, ignore_daemonsets: bool = True,
                         delete_emptydir_data: bool = False, force: bool = False,
                         grace_period_seconds: int | None = None,
                         timeout_seconds: int = 120) -> dict:
        """Cordon a node and evict its pods through the Eviction API, like kubectl drain."""
        pods = self._call("list the node's pods", self.core_v1.list_pod_for_all_namespaces,
                          field_selector=f"spec.nodeName={name}").items
        to_evict, skipped, blockers = [], [], []
        for p in pods:
            ref = f"{p.metadata.namespace}/{p.metadata.name}"
            if "kubernetes.io/config.mirror" in (p.metadata.annotations or {}):
                skipped.append({"pod": ref, "reason": "static (mirror) pod, managed by the kubelet"})
                continue
            if p.status.phase in ("Succeeded", "Failed"):
                to_evict.append(p)
                continue
            owner = next((o for o in p.metadata.owner_references or [] if o.controller), None)
            if owner and owner.kind == "DaemonSet":
                if ignore_daemonsets:
                    skipped.append({"pod": ref, "reason": "DaemonSet pod"})
                else:
                    blockers.append({"pod": ref, "reason": "managed by a DaemonSet; pass ignore_daemonsets"})
                continue
            if not owner and not force:
                blockers.append({"pod": ref, "reason": "no controller will recreate it; pass force to delete it"})
                continue
            if any(v.empty_dir for v in p.spec.volumes or []) and not delete_emptydir_data:
                blockers.append({"pod": ref, "reason": "uses emptyDir, whose data is lost; pass delete_emptydir_data"})
                continue
            to_evict.append(p)

        if blockers and dry_run:
            return {"node": name, "dry_run": True, "would_drain": False, "blockers": blockers,
                    "skipped": skipped,
                    "status": "drain_node would refuse: allow these pods with the flags named, or move them first"}
        if blockers:
            raise Exception(f"Not draining {name}; nothing was changed. These pods block it: "
                            + json.dumps(blockers))

        if dry_run:
            plan = []
            for p in to_evict:
                ref = f"{p.metadata.namespace}/{p.metadata.name}"
                try:
                    self._evict(p, True, grace_period_seconds)
                    plan.append({"pod": ref, "evict": "allowed"})
                except ApiException as e:
                    plan.append({"pod": ref, "evict": "blocked now", "reason": self._api_error_message(e)})
            return {"node": name, "dry_run": True, "would_cordon": True, "would_evict": plan,
                    "skipped": skipped}

        await self.set_node_schedulable(name, False)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0, min(timeout_seconds, 600))
        pending = {p.metadata.uid: p for p in to_evict}
        evicted, blocked = [], {}
        while pending:
            for uid, p in list(pending.items()):
                ref = f"{p.metadata.namespace}/{p.metadata.name}"
                try:
                    self._evict(p, False, grace_period_seconds)
                    evicted.append(ref)
                    pending.pop(uid)
                    blocked.pop(ref, None)
                except ApiException as e:
                    if e.status == 404:
                        evicted.append(ref)
                        pending.pop(uid)
                    elif e.status == 429:
                        blocked[ref] = self._api_error_message(e)
                    else:
                        raise Exception(f"Eviction of {ref} failed: {self._api_error_message(e)}; "
                                        f"node {name} stays cordoned") from None
            report_progress(len(evicted), len(to_evict),
                            f"Evicted {len(evicted)} of {len(to_evict)} pods from {name}"
                            + (f"; {len(blocked)} blocked by a PodDisruptionBudget" if blocked else ""))
            if not pending or loop.time() >= deadline:
                break
            await asyncio.sleep(5)

        # Wait for the evicted pods to go
        terminating = []
        evicted_uids = {p.metadata.uid for p in to_evict} - set(pending)
        while True:
            left = {p.metadata.uid for p in self.core_v1.list_pod_for_all_namespaces(
                field_selector=f"spec.nodeName={name}").items}
            terminating = [f"{p.metadata.namespace}/{p.metadata.name}" for p in to_evict
                           if p.metadata.uid in evicted_uids & left]
            if not terminating or loop.time() >= deadline:
                break
            report_progress(len(evicted), len(to_evict),
                            f"Waiting for {len(terminating)} evicted pods to terminate")
            await asyncio.sleep(2)

        done = not pending and not terminating
        return {
            "node": name, "cordoned": True, "evicted": evicted, "skipped": skipped,
            "blocked_by_disruption_budget": [{"pod": k, "reason": v} for k, v in blocked.items()
                                             if any(f"{p.metadata.namespace}/{p.metadata.name}" == k
                                                    for p in pending.values())],
            "still_terminating": terminating,
            "status": "Drained" if done else
            "Timed out: the node is cordoned but not empty; run drain_node again to retry",
        }

    async def taint_node(self, name: str, key: str, effect: str | None = None,
                         value: str | None = None, remove: bool = False) -> dict:
        """Add, change or remove a taint on a node."""
        if effect and effect not in _TAINT_EFFECTS:
            raise Exception(f"effect must be one of {', '.join(_TAINT_EFFECTS)}")
        if not remove and not effect:
            raise Exception("effect is required when adding a taint")
        node = self._call(f"read node {name}", self.core_v1.read_node, name)
        taints = [self.api_client.sanitize_for_serialization(t) for t in node.spec.taints or []]
        if remove:
            kept = [t for t in taints if not (t["key"] == key and (effect is None or t["effect"] == effect))]
            if len(kept) == len(taints):
                raise Exception(f"Node {name} has no taint {key}{':' + effect if effect else ''}")
        else:
            kept = [t for t in taints if not (t["key"] == key and t["effect"] == effect)]
            new = {"key": key, "effect": effect}
            if value:
                new["value"] = value
            kept.append(new)
        body = {"metadata": {"resourceVersion": node.metadata.resource_version},
                "spec": {"taints": kept or None}}
        node = self._call(f"taint node {name}", self.core_v1.patch_node, name, body,
                          field_manager=FIELD_MANAGER)
        return {"node": name, "taints": [
            f"{t.key}{'=' + t.value if t.value else ''}:{t.effect}" for t in node.spec.taints or []]}

    # Generic object operations -----------------------------------------------

    def _target(self, kind: str, api_version: str | None, namespace: str | None):
        resource = self._resolve_kind(kind, api_version)
        return resource, (namespace or DEFAULT_NAMESPACE) if resource.namespaced else None

    async def scale(self, kind: str, name: str, replicas: int, namespace: str | None = None,
                    api_version: str | None = None) -> dict:
        """Set replicas through the scale subresource of any kind that has one."""
        if replicas < 0:
            raise Exception("replicas can't be negative")
        resource, ns = self._target(kind, api_version, namespace)
        sub = resource.subresources.get("scale")
        if sub is None:
            raise Exception(f"{resource.kind} has no scale subresource")
        try:
            before = sub.get(name=name, namespace=ns).spec.replicas
            sub.patch(body={"spec": {"replicas": replicas}}, name=name, namespace=ns,
                      content_type=_PATCH_TYPES["merge"])
        except ApiException as e:
            raise Exception(f"Failed to scale {resource.kind} {name}: {self._api_error_message(e)}") from None
        return {"kind": resource.kind, "name": name, "namespace": ns, "replicas": replicas,
                "previous": before, "status": "Scaled"}

    async def patch_resource(self, kind: str, name: str, patch: Any, namespace: str | None = None,
                             patch_type: str = "merge", api_version: str | None = None,
                             dry_run: bool = False) -> dict:
        """Patch any object with a JSON merge, strategic merge or JSON patch."""
        if patch_type not in _PATCH_TYPES:
            raise Exception(f"patch_type must be one of {', '.join(_PATCH_TYPES)}")
        if isinstance(patch, str):
            try:
                patch = yaml.safe_load(patch)
            except yaml.YAMLError as e:
                raise Exception(f"Can't parse patch: {e}") from None
        if patch_type == "json" and not isinstance(patch, list):
            raise Exception("A json patch is a list of operations, e.g. "
                            '[{"op": "replace", "path": "/spec/replicas", "value": 3}]')
        if patch_type != "json" and not isinstance(patch, dict):
            raise Exception("A merge or strategic patch is an object")
        resource, ns = self._target(kind, api_version, namespace)
        try:
            before = resource.get(name=name, namespace=ns).metadata.resourceVersion
            after = resource.patch(body=patch, name=name, namespace=ns,
                                   content_type=_PATCH_TYPES[patch_type],
                                   field_manager=FIELD_MANAGER, dry_run="All" if dry_run else None)
        except ApiException as e:
            raise Exception(f"Failed to patch {resource.kind} {name}: {self._api_error_message(e)}") from None
        changed = after.metadata.resourceVersion != before
        return {"kind": resource.kind, "name": name, "namespace": ns, "dry_run": dry_run,
                "changed": changed if not dry_run else None,
                "status": ("Patch is valid (dry run)" if dry_run else
                           "Patched" if changed else "No change: the object already matched")}

    async def _set_metadata(self, field: str, kind: str, name: str, values: dict,
                            namespace: str | None, api_version: str | None,
                            overwrite: bool) -> dict:
        if not values:
            raise Exception(f"Give at least one {field[:-1]}")
        resource, ns = self._target(kind, api_version, namespace)
        try:
            current = (resource.get(name=name, namespace=ns).to_dict()
                       .get("metadata", {}).get(field) or {})
        except ApiException as e:
            raise Exception(f"Failed to read {resource.kind} {name}: {self._api_error_message(e)}") from None
        clash = [k for k, v in values.items() if v is not None and k in current and current[k] != str(v)]
        if clash and not overwrite:
            raise Exception(f"{', '.join(clash)} already set to another value; pass overwrite to replace")
        body = {"metadata": {field: {k: (None if v is None else str(v)) for k, v in values.items()}}}
        try:
            after = resource.patch(body=body, name=name, namespace=ns,
                                   content_type=_PATCH_TYPES["merge"], field_manager=FIELD_MANAGER)
        except ApiException as e:
            raise Exception(f"Failed to update {resource.kind} {name}: {self._api_error_message(e)}") from None
        now = after.to_dict().get("metadata", {}).get(field) or {}
        return {"kind": resource.kind, "name": name, "namespace": ns,
                "set": {k: now.get(k) for k, v in values.items() if v is not None},
                "removed": [k for k, v in values.items() if v is None]}

    async def label_resource(self, kind, name, labels, namespace=None, api_version=None,
                             overwrite=False):
        r = await self._set_metadata("labels", kind, name, labels, namespace, api_version, overwrite)
        return r

    async def annotate_resource(self, kind, name, annotations, namespace=None, api_version=None,
                                overwrite=False):
        return await self._set_metadata("annotations", kind, name, annotations, namespace,
                                        api_version, overwrite)

    # Rollouts and CronJobs -----------------------------------------------------

    async def set_deployment_paused(self, name: str, namespace: str, paused: bool) -> dict:
        self._call(f"{'pause' if paused else 'resume'} deployment {name}",
                   self.apps_v1.patch_namespaced_deployment, name, namespace,
                   {"spec": {"paused": paused}}, field_manager=FIELD_MANAGER)
        return {"name": name, "namespace": namespace, "paused": paused,
                "status": "Paused: template changes won't roll out until resumed" if paused
                else "Resumed: pending template changes roll out now"}

    def _controller_revisions(self, suffix: str, name: str, namespace: str):
        """A StatefulSet or DaemonSet and its ControllerRevisions by revision number."""
        obj = self._call(f"read {name}", getattr(self.apps_v1, f"read_namespaced_{suffix}"),
                         name, namespace)
        revs = self._call("list controller revisions", self.apps_v1.list_namespaced_controller_revision,
                          namespace, label_selector=self._selector_str(obj.spec.selector)).items
        owned = {r.revision: r for r in revs
                 if any(o.uid == obj.metadata.uid for o in r.metadata.owner_references or [])}
        return obj, owned

    @staticmethod
    def _revision_images(rev) -> list:
        spec = _dig(rev.data or {}, "spec.template.spec") or {}
        return [c.get("image") for c in spec.get("containers") or []]

    async def revision_history(self, suffix: str, name: str, namespace: str) -> dict:
        """StatefulSet or DaemonSet revisions from ControllerRevisions."""
        obj, revs = self._controller_revisions(suffix, name, namespace)
        if suffix == "stateful_set":
            current = next((n for n, r in revs.items() if r.metadata.name == obj.status.update_revision), None)
        else:
            current = max(revs) if revs else None
        return {"kind": self._KIND_NAMES[suffix], "name": name, "namespace": namespace,
                "current_revision": current,
                "revisions": [{"revision": n, "images": self._revision_images(r),
                               "change_cause": (r.metadata.annotations or {}).get("kubernetes.io/change-cause"),
                               "created": self._ts(r.metadata.creation_timestamp)}
                              for n, r in sorted(revs.items(), reverse=True)]}

    async def revision_undo(self, suffix: str, name: str, namespace: str,
                            to_revision: int | None = None) -> dict:
        """Roll a StatefulSet or DaemonSet back to a ControllerRevision, like kubectl rollout undo."""
        obj, revs = self._controller_revisions(suffix, name, namespace)
        kind = self._KIND_NAMES[suffix]
        if not revs:
            raise Exception(f"{kind} {name} has no revision history")
        current = max(revs)
        if to_revision is None:
            older = [n for n in revs if n < current]
            if not older:
                raise Exception(f"{kind} {name} has no earlier revision to roll back to")
            to_revision = max(older)
        if to_revision not in revs:
            raise Exception(f"Revision {to_revision} not found; available: {sorted(revs)}")
        if to_revision == current:
            return {"kind": kind, "name": name, "namespace": namespace, "revision": current,
                    "status": "Already at that revision; nothing to do"}
        # The revision's data is a strategic merge patch that replaces the template
        self._call(f"roll back {kind} {name}", getattr(self.apps_v1, f"patch_namespaced_{suffix}"),
                   name, namespace, revs[to_revision].data, field_manager=FIELD_MANAGER)
        return {"kind": kind, "name": name, "namespace": namespace, "rolled_back_to": to_revision,
                "images": self._revision_images(revs[to_revision]),
                "status": "Rollback started; check progress with rollout_status"}

    async def trigger_cronjob(self, name: str, namespace: str, job_name: str | None = None,
                              dry_run: bool = False) -> dict:
        """Create a Job from a CronJob's template now, like kubectl create job --from=cronjob/NAME."""
        cj = self._call(f"read cronjob {name}", self.batch_v1.read_namespaced_cron_job, name, namespace)
        tmpl = cj.spec.job_template
        job_name = job_name or f"{name[:42]}-manual-{datetime.now(timezone.utc).strftime('%m%d%H%M%S')}"
        tmeta = tmpl.metadata or client.V1ObjectMeta()
        job = client.V1Job(
            api_version="batch/v1", kind="Job",
            metadata=client.V1ObjectMeta(
                name=job_name, namespace=namespace, labels=tmeta.labels,
                annotations={**(tmeta.annotations or {}), "cronjob.kubernetes.io/instantiate": "manual"},
                owner_references=[client.V1OwnerReference(
                    api_version="batch/v1", kind="CronJob", name=cj.metadata.name,
                    uid=cj.metadata.uid, controller=True, block_owner_deletion=True)]),
            spec=tmpl.spec)
        self._call(f"create job from cronjob {name}", self.batch_v1.create_namespaced_job, namespace,
                   job, field_manager=FIELD_MANAGER, dry_run="All" if dry_run else None)
        return {"cronjob": name, "namespace": namespace, "job": job_name, "dry_run": dry_run,
                "status": "Would be created (dry run)" if dry_run else
                "Job created; follow it with get_jobs or get_logs workload=job/" + job_name}

    async def set_cronjob_suspended(self, name: str, namespace: str, suspend: bool) -> dict:
        self._call(f"{'suspend' if suspend else 'resume'} cronjob {name}",
                   self.batch_v1.patch_namespaced_cron_job, name, namespace,
                   {"spec": {"suspend": suspend}}, field_manager=FIELD_MANAGER)
        return {"name": name, "namespace": namespace, "suspended": suspend,
                "status": "Suspended: no new runs are scheduled; running Jobs continue" if suspend
                else "Resumed: runs follow the schedule again"}

    # Waiting and diffs -----------------------------------------------------------

    async def wait_for(self, kind: str, name: str, condition: str = "Ready",
                       namespace: str | None = None, api_version: str | None = None,
                       timeout_seconds: int = 60) -> dict:
        """
        Wait until an object meets a condition, like kubectl wait.

        condition is a status condition type (Ready, Available, Complete), optionally
        with =False/=True; "delete" to wait for it to go away; or
        "jsonpath=<dotted.path>=<value>", e.g. jsonpath=status.phase=Running.
        """
        resource, ns = self._target(kind, api_version, namespace)
        loop = asyncio.get_running_loop()
        start = loop.time()
        deadline = start + max(0, min(timeout_seconds, 300))
        cond = condition.strip()
        mode, want_path, want = "condition", None, "True"
        if cond.lower() in ("delete", "deleted"):
            mode = "delete"
        elif cond.startswith("jsonpath="):
            mode = "jsonpath"
            want_path, _, want = cond[len("jsonpath="):].rpartition("=")
            if not want_path:
                raise Exception("Use jsonpath=<path>=<value>, e.g. jsonpath=status.phase=Running")
        elif "=" in cond:
            cond, _, want = cond.partition("=")
        current: Any = None
        while True:
            try:
                obj = resource.get(name=name, namespace=ns).to_dict()
            except NotFoundError:
                obj = None
            except ApiException as e:
                raise Exception(f"Failed to read {resource.kind} {name}: {self._api_error_message(e)}") from None
            if mode == "delete":
                met, current = obj is None, "exists" if obj else "deleted"
            elif obj is None:
                met, current = False, "not found"
            elif mode == "jsonpath":
                current = _dig(obj, want_path)
                met = str(current) == want or (isinstance(current, bool) and str(current).lower() == want.lower())
            else:
                c = next((c for c in (obj.get("status") or {}).get("conditions") or []
                          if c.get("type", "").lower() == cond.lower()), None)
                current = {"status": c.get("status"), "reason": c.get("reason"),
                           "message": c.get("message")} if c else "condition not reported yet"
                met = bool(c) and c.get("status", "").lower() == want.lower()
            if met or loop.time() >= deadline:
                break
            report_progress(round(loop.time() - start), deadline - start,
                            f"Waiting for {condition} on {resource.kind} {name}: now {current}")
            await asyncio.sleep(2)
        return {"kind": resource.kind, "name": name, "namespace": ns, "condition": condition,
                "met": met, "waited_seconds": round(loop.time() - start), "current": current}

    @staticmethod
    def _manifest_objects(manifest_yaml: str) -> list:
        """The objects in a YAML manifest, with List kinds expanded."""
        try:
            docs = [d for d in yaml.safe_load_all(manifest_yaml) if d]
        except yaml.YAMLError as e:
            raise Exception(f"Failed to parse YAML manifest: {e}") from None
        objects = []
        for doc in docs:
            if not isinstance(doc, dict):
                raise Exception("Each YAML document must be a mapping")
            if doc.get("kind", "").endswith("List") and isinstance(doc.get("items"), list):
                objects.extend(doc["items"])
            else:
                objects.append(doc)
        if not objects:
            raise Exception("Manifest contains no objects")
        return objects

    @staticmethod
    def _comparable(obj: dict | None) -> dict | None:
        if obj is None:
            return None
        obj = dict(obj)
        obj.pop("status", None)
        meta = dict(obj.get("metadata") or {})
        for key in ("managedFields", "resourceVersion", "generation", "uid", "creationTimestamp"):
            meta.pop(key, None)
        obj["metadata"] = meta
        return obj

    async def diff_manifest(self, manifest_yaml: str, namespace: str | None = None) -> dict:
        """What apply_manifest would change, from a server-side dry-run apply."""
        results = []
        for obj in self._manifest_objects(manifest_yaml):
            kind, api_version = obj.get("kind"), obj.get("apiVersion")
            meta = obj.setdefault("metadata", {})
            name = meta.get("name")
            entry: dict = {"kind": kind, "name": name}
            try:
                if not kind or not api_version or not name:
                    raise ValueError("apiVersion, kind and metadata.name are required")
                resource = self.dynamic.resources.get(api_version=api_version, kind=kind)
                ns = None
                if resource.namespaced:
                    ns = namespace or meta.get("namespace") or DEFAULT_NAMESPACE
                    meta["namespace"] = ns
                    entry["namespace"] = ns
                try:
                    live = resource.get(name=name, namespace=ns).to_dict()
                except NotFoundError:
                    live = None
                try:
                    applied = resource.server_side_apply(
                        body=obj, name=name, namespace=ns, field_manager=FIELD_MANAGER,
                        dry_run="All").to_dict()
                except ApiException as e:
                    if e.status != 409:
                        raise
                    # Show the diff anyway, and say apply_manifest will need force
                    entry["conflicts"] = (self._api_error_message(e)
                                          + "; apply_manifest needs force=true to take these fields")
                    applied = resource.server_side_apply(
                        body=obj, name=name, namespace=ns, field_manager=FIELD_MANAGER,
                        dry_run="All", force_conflicts=True).to_dict()
                if live is None:
                    entry["action"] = "create"
                else:
                    changes = [_redact_change(c) for c in
                               _diff(self._comparable(live), self._comparable(applied))]
                    if resource.group_version == "v1" and kind == "Secret":
                        for c in changes:
                            if c["path"].startswith(("data", "stringData")) or "last-applied" in c["path"]:
                                c.pop("before", None)
                                c.pop("after", None)
                                c["values"] = "hidden (Secret)"
                    entry["action"] = "update" if changes else "no change"
                    if changes:
                        entry["changes"] = changes[:200]
                        if len(changes) > 200:
                            entry["truncated"] = f"{len(changes)} changes; showing 200"
            except ApiException as e:
                entry["error"] = self._api_error_message(e)
            except Exception as e:
                entry["error"] = str(e)
            results.append(entry)
        return {"results": results,
                "note": "From a server-side dry run: defaults and admission webhooks are included"}

    # Logs ----------------------------------------------------------------------

    def _workload_selector(self, workload: str, namespace: str) -> str:
        kind, _, name = workload.partition("/")
        if not name:
            raise Exception("workload looks like kind/name, e.g. deployment/web or job/backup")
        resource = self._resolve_kind(kind)
        try:
            obj = resource.get(name=name, namespace=namespace).to_dict()
        except ApiException as e:
            raise Exception(f"Failed to read {workload}: {self._api_error_message(e)}") from None
        sel = (obj.get("spec") or {}).get("selector")
        if isinstance(sel, dict) and "matchLabels" not in sel and "matchExpressions" not in sel:
            sel = {"matchLabels": sel}  # Services and ReplicationControllers use a plain map
        selector = self._selector_str(sel)
        if not selector:
            raise Exception(f"{workload} has no pod selector")
        return selector

    @staticmethod
    def _log_containers(pod) -> list:
        default = (pod.metadata.annotations or {}).get("kubectl.kubernetes.io/default-container")
        names = [c.name for c in pod.spec.containers]
        return [default] if default in names else names

    async def get_logs(self, pod_name: str | None = None, namespace: str = DEFAULT_NAMESPACE,
                       container: str | None = None, tail_lines: int = 100,
                       previous: bool = False, since_seconds: int | None = None,
                       timestamps: bool = False, labels: str | None = None,
                       workload: str | None = None, limit_bytes: int | None = None,
                       follow_seconds: int | None = None, since_time: str | None = None) -> str:
        """Logs from one pod, or from every pod a label selector or workload matches."""
        tail = max(1, min(int(tail_lines or 100), 5000))
        limit = max(1024, min(int(limit_bytes or 200_000), 2_000_000))
        opts = {"tail_lines": tail, "previous": previous, "limit_bytes": limit,
                "timestamps": timestamps or None, "since_seconds": since_seconds or None}
        if follow_seconds or since_time:
            if not pod_name or labels or workload:
                raise Exception("follow_seconds and since_time read one pod; give pod_name "
                                "(get_pods with the workload's labels lists them)")
            return await self._follow_logs(pod_name, namespace, container, opts, limit, timestamps,
                                           follow_seconds or 0, since_time)

        def read(pod: str, c: str | None) -> str:
            text = self.core_v1.read_namespaced_pod_log(name=pod, namespace=namespace,
                                                        container=c, **opts)
            if len(text.encode()) >= limit:
                text += f"\n… [cut at {limit} bytes; raise limit_bytes or lower tail_lines]"
            return text

        if pod_name and not labels and not workload:
            try:
                return read(pod_name, container)
            except ApiException as e:
                raise Exception(f"Failed to get logs for pod {pod_name}: "
                                f"{self._api_error_message(e)}") from None
        if not (labels or workload):
            raise Exception("Give pod_name, labels or workload")
        selector = labels or self._workload_selector(workload, namespace)
        pods = self._call("list pods", self.core_v1.list_namespaced_pod, namespace,
                          label_selector=selector).items
        if not pods:
            raise Exception(f"No pods in {namespace} match {selector}")
        pods.sort(key=lambda p: p.metadata.name)
        parts = []
        for p in pods[:_MAX_LOG_PODS]:
            for c in [container] if container else self._log_containers(p):
                try:
                    text = read(p.metadata.name, c).rstrip()
                except ApiException as e:
                    text = f"(no logs: {self._api_error_message(e)})"
                parts.append(f"==> {p.metadata.name}/{c} <==\n{text}")
        if len(pods) > _MAX_LOG_PODS:
            parts.append(f"… {len(pods) - _MAX_LOG_PODS} more pods match {selector}; narrow the selector")
        return "\n\n".join(parts)

    async def _follow_logs(self, pod: str, namespace: str, container: str | None, opts: dict,
                           limit: int, timestamps: bool, follow_seconds: int, since_time: str | None) -> str:
        """
        Lines newer than since_time, then any that arrive within follow_seconds.

        MCP can't stream a result, so this waits and returns what arrived, sending
        progress as lines come in. The last note gives the newest line's timestamp;
        passing it back as since_time continues without repeats. Timestamps are
        compared in nanoseconds, since the API sends RFC 3339 with up to 9 digits.
        """
        cursor = _log_time_ns(since_time) if since_time else None
        if since_time and cursor is None:
            raise Exception(f"since_time must be an RFC 3339 time, such as 2026-12-06T22:20:34.857Z, "
                            f"not {since_time!r}")
        loop = asyncio.get_running_loop()
        lines: list[tuple[str, str]] = []   # (timestamp, line)
        size = 0

        def fetch(after: int | None) -> list[tuple[str, str]]:
            o = {**opts, "timestamps": True}
            if after is not None:
                # Everything after the cursor, not the last tail_lines of it, so a busy
                # pod loses nothing between polls. The API filters by whole seconds;
                # the overlap is trimmed below.
                age = time.time() - after / 1e9
                o["since_seconds"] = max(1, int(age) + 2)
                o["tail_lines"] = None
            try:
                text = self.core_v1.read_namespaced_pod_log(name=pod, namespace=namespace, container=container, **o)
            except ApiException as e:
                raise Exception(f"Failed to get logs for pod {pod}: {self._api_error_message(e)}") from None
            out = []
            for raw in text.splitlines():
                ts, _, line = raw.partition(" ")
                t = _log_time_ns(ts)
                if t is None or (after is not None and t <= after):
                    continue
                out.append((ts, line))
            return out

        def take(new: list[tuple[str, str]]) -> None:
            nonlocal size, cursor
            for ts, line in new:
                if size >= limit:
                    return
                lines.append((ts, line))
                size += len(line) + 1
            if lines:
                cursor = _log_time_ns(lines[-1][0])

        take(fetch(cursor))
        deadline = loop.time() + max(0, min(int(follow_seconds), 120))
        while loop.time() < deadline and size < limit:
            await asyncio.sleep(min(2, max(0.1, deadline - loop.time())))
            new = fetch(cursor)
            if new:
                take(new)
                report_progress(len(lines), None, new[-1][1][:200])
        if size >= limit:
            add_note(f"Stopped at {limit} bytes; raise limit_bytes, or continue with since_time")
        if lines:
            add_note(f"Newest line at {lines[-1][0]}; pass since_time={lines[-1][0]} for only newer lines")
        elif since_time:
            add_note(f"No lines after {since_time}; pass the same since_time to try again")
        if not lines:
            return "(no new log lines)"
        return "\n".join(f"{ts} {line}" if timestamps else line for ts, line in lines)

    # Discovery and health --------------------------------------------------------

    async def api_resources(self, group: str | None = None, namespaced: bool | None = None) -> dict:
        """The kinds the cluster serves, like kubectl api-resources."""
        rows = {}
        for r in self.dynamic.resources.search():
            if not r.name or "/" in r.name or (r.kind or "List").endswith("List") \
                    or not getattr(r, "verbs", None):
                continue
            if group is not None and (r.group or "") != group and r.group_version != group:
                continue
            if namespaced is not None and r.namespaced != namespaced:
                continue
            rows.setdefault((r.group or "", r.name), {
                "name": r.name, "short_names": r.short_names or [], "api_version": r.group_version,
                "kind": r.kind, "namespaced": r.namespaced, "verbs": r.verbs})
        items = [rows[k] for k in sorted(rows)]
        return {"count": len(items), "resources": items}

    def _openapi_schemas(self, group_version: str) -> dict:
        cache = self.__dict__.setdefault("_openapi_cache", {})
        key = (id(self.api_client), group_version)
        if key not in cache:
            status, body = self._raw_get("/openapi/v3")
            if status != 200:
                raise Exception(f"OpenAPI v3 isn't available ({status})")
            path = "api/v1" if group_version == "v1" else f"apis/{group_version}"
            entry = json.loads(body).get("paths", {}).get(path)
            if not entry:
                raise Exception(f"No OpenAPI schema for {group_version}")
            status, body = self._raw_get(entry["serverRelativeURL"].split("?")[0])
            if status != 200:
                raise Exception(f"Failed to read the OpenAPI schema for {group_version} ({status})")
            cache[key] = json.loads(body).get("components", {}).get("schemas", {})
        return cache[key]

    async def explain(self, kind: str, field: str | None = None,
                      api_version: str | None = None) -> dict:
        """A kind's fields and their documentation from OpenAPI v3, like kubectl explain."""
        resource = self._resolve_kind(kind, api_version)
        schemas = self._openapi_schemas(resource.group_version)
        group, _, version = resource.group_version.rpartition("/")
        root = next((s for s in schemas.values()
                     if any(g.get("group", "") == group and g.get("version") == version
                            and g.get("kind") == resource.kind
                            for g in s.get("x-kubernetes-group-version-kind") or [])), None)
        if root is None:
            raise Exception(f"No schema for {resource.kind} in {resource.group_version}")

        def deref(s: dict) -> dict:
            for _ in range(20):
                if "$ref" in s:
                    s = {**schemas.get(s["$ref"].split("/")[-1], {}),
                         **{k: v for k, v in s.items() if k != "$ref"}}
                elif len(s.get("allOf") or []) == 1:
                    s = {**deref(s["allOf"][0]), **{k: v for k, v in s.items() if k != "allOf"}}
                else:
                    break
            return s

        def type_name(s: dict) -> str:
            ref = s.get("$ref") or ((s.get("allOf") or [{}])[0].get("$ref"))
            if ref:
                return ref.split(".")[-1]
            t = s.get("type") or ("object" if "properties" in s else "any")
            if t == "array":
                return "[]" + type_name(s.get("items") or {})
            if t == "object" and isinstance(s.get("additionalProperties"), dict):
                return "map[string]" + type_name(s["additionalProperties"])
            return t

        node, walked = deref(root), []
        for part in [p for p in (field or "").split(".") if p]:
            while node.get("type") == "array" or ("items" in node and "properties" not in node):
                node = deref(node.get("items") or {})
            props = node.get("properties") or {}
            if part not in props:
                where = ".".join(walked) or resource.kind
                raise Exception(f"{where} has no field {part!r}; fields: {', '.join(sorted(props))}")
            walked.append(part)
            node = deref(props[part])
        shown = node
        while shown.get("type") == "array" or ("items" in shown and "properties" not in shown):
            shown = deref(shown.get("items") or {})
        required = set(shown.get("required") or [])
        return {
            "kind": resource.kind, "api_version": resource.group_version,
            "field": ".".join(walked) or None, "type": type_name(node),
            "description": node.get("description"),
            "fields": {k: {"type": type_name(v), "required": k in required,
                           "description": _first_sentence(deref(v).get("description") or v.get("description"))}
                       for k, v in sorted((shown.get("properties") or {}).items())},
        }

    def _health_checks(self, path: str) -> dict:
        status, body = self._raw_get(path, [("verbose", "true")])
        if status == 403:
            return {"status": "not allowed to read " + path}
        failed = [line[3:].strip() for line in body.splitlines() if line.startswith("[-]")]
        return {"status": "ok" if status == 200 else f"failing ({status})",
                "failed_checks": failed}

    async def cluster_health(self) -> dict:
        """API server health checks, node conditions, unhealthy pods and recent warnings."""
        out: dict = {"cluster": self.cluster_name, "readyz": self._health_checks("/readyz"),
                     "livez": self._health_checks("/livez")}
        problems = []
        if out["readyz"]["status"] != "ok":
            problems.append("API server readyz is " + out["readyz"]["status"])
        try:
            nodes = []
            for n in self.core_v1.list_node().items:
                conds = {c.type: c.status for c in n.status.conditions or []}
                pressure = [t for t in ("MemoryPressure", "DiskPressure", "PIDPressure",
                                        "NetworkUnavailable") if conds.get(t) == "True"]
                ready = conds.get("Ready") == "True"
                nodes.append({"name": n.metadata.name, "ready": ready, "pressure": pressure,
                              "schedulable": not n.spec.unschedulable,
                              "version": n.status.node_info.kubelet_version})
                if not ready:
                    problems.append(f"node {n.metadata.name} is NotReady")
                if pressure:
                    problems.append(f"node {n.metadata.name} has {', '.join(pressure)}")
            out["nodes"] = nodes
        except ApiException as e:
            out["nodes"] = f"Can't list nodes: {self._api_error_message(e)}"
        try:
            bad = []
            for p in self.core_v1.list_pod_for_all_namespaces().items:
                if p.status.phase == "Succeeded":
                    continue
                status = self._pod_status(p)
                statuses = p.status.container_statuses or []
                ready = bool(statuses) and all(cs.ready for cs in statuses)
                if status != "Running" or not ready:
                    if status == "Completed":
                        continue
                    bad.append({"pod": f"{p.metadata.namespace}/{p.metadata.name}", "status": status,
                                "ready": f"{sum(1 for cs in statuses if cs.ready)}/{len(p.spec.containers)}",
                                "restarts": sum(cs.restart_count for cs in statuses),
                                "node": p.spec.node_name})
            out["unhealthy_pods"] = bad[:50]
            if len(bad) > 50:
                out["unhealthy_pods_truncated"] = f"{len(bad)} in all; showing 50"
            if bad:
                problems.append(f"{len(bad)} pods not Running and Ready")
        except ApiException as e:
            out["unhealthy_pods"] = f"Can't list pods: {self._api_error_message(e)}"
        try:
            warnings = await self.get_events(event_type="Warning", limit=500)
            reasons = Counter(w["reason"] for w in warnings)
            out["recent_warnings"] = {"top_reasons": dict(reasons.most_common(8)),
                                      "latest": warnings[:10]}
        except Exception as e:
            out["recent_warnings"] = str(e)
        out["healthy"] = not problems
        out["problems"] = problems
        return out

    # Summaries -------------------------------------------------------------------

    def _list_any(self, namespaced_fn, all_fn, namespace, what, labels=None):
        try:
            if namespace:
                result = namespaced_fn(namespace, label_selector=labels or "", limit=LIST_LIMIT)
            else:
                result = all_fn(label_selector=labels or "", limit=LIST_LIMIT)
        except ApiException as e:
            raise Exception(f"Failed to list {what}: {self._api_error_message(e)}") from None
        self._note_if_cut(result, what)
        return result.items

    @staticmethod
    def _note_if_cut(result, what: str, limit: int = LIST_LIMIT) -> None:
        """Add a note when a list call stopped at its limit."""
        if getattr(result.metadata, "_continue", None):
            add_note(f"Only the first {limit} {what} were read; narrow with a namespace or labels")

    async def get_hpas(self, namespace: str | None = None) -> list:
        api = self._api(client.AutoscalingV2Api)
        items = self._list_any(api.list_namespaced_horizontal_pod_autoscaler,
                               api.list_horizontal_pod_autoscaler_for_all_namespaces,
                               namespace, "horizontalpodautoscalers")

        def target(t) -> str | None:
            if t is None:
                return None
            if t.average_utilization is not None:
                return f"{t.average_utilization}%"
            return t.average_value or t.value

        out = []
        for h in items:
            current = {}
            for m in h.status.current_metrics or []:
                if m.type == "Resource" and m.resource:
                    c = m.resource.current
                    current[m.resource.name] = (f"{c.average_utilization}%" if c.average_utilization is not None
                                                else c.average_value)
            metrics = []
            for m in h.spec.metrics or []:
                if m.type == "Resource" and m.resource:
                    metrics.append({"metric": m.resource.name, "target": target(m.resource.target),
                                    "current": current.get(m.resource.name)})
                elif m.type == "ContainerResource" and m.container_resource:
                    metrics.append({"metric": f"{m.container_resource.container}/{m.container_resource.name}",
                                    "target": target(m.container_resource.target)})
                else:
                    src = m.pods or m.object or m.external
                    metrics.append({"metric": f"{m.type}:{src.metric.name if src else '?'}",
                                    "target": target(src.target) if src else None})
            out.append({
                "name": h.metadata.name, "namespace": h.metadata.namespace,
                "target": f"{h.spec.scale_target_ref.kind}/{h.spec.scale_target_ref.name}",
                "min": h.spec.min_replicas or 1, "max": h.spec.max_replicas,
                "current": h.status.current_replicas, "desired": h.status.desired_replicas,
                "metrics": metrics,
                "conditions": {c.type: c.status for c in h.status.conditions or []},
                "problems": [f"{c.type}: {c.message}" for c in h.status.conditions or []
                             if c.status != "True" and c.type != "ScalingLimited"],
            })
        return out

    async def get_persistent_volumes(self) -> list:
        items = self._call("list persistentvolumes", self.core_v1.list_persistent_volume).items
        out = []
        for v in items:
            s = v.spec
            if s.host_path:
                source = f"hostPath {s.host_path.path}"
            elif s.local:
                source = f"local {s.local.path}"
            elif s.csi:
                source = f"csi {s.csi.driver}"
            elif s.nfs:
                source = f"nfs {s.nfs.server}:{s.nfs.path}"
            else:
                source = next((k for k, val in s.to_dict().items() if val and k not in (
                    "access_modes", "capacity", "claim_ref", "persistent_volume_reclaim_policy",
                    "storage_class_name", "volume_mode", "node_affinity", "mount_options")), None)
            node = None
            if s.node_affinity and s.node_affinity.required:
                for term in s.node_affinity.required.node_selector_terms or []:
                    for e in term.match_expressions or []:
                        if e.key == "kubernetes.io/hostname" and e.values:
                            node = ",".join(e.values)
            out.append({
                "name": v.metadata.name, "status": v.status.phase,
                "capacity": (s.capacity or {}).get("storage"), "access_modes": s.access_modes or [],
                "reclaim_policy": s.persistent_volume_reclaim_policy,
                "storage_class": s.storage_class_name,
                "claim": f"{s.claim_ref.namespace}/{s.claim_ref.name}" if s.claim_ref else None,
                "source": source, "node": node, "created": self._ts(v.metadata.creation_timestamp),
            })
        return out

    async def get_storage_classes(self) -> list:
        api = self._api(client.StorageV1Api)
        return [{
            "name": c.metadata.name,
            "default": (c.metadata.annotations or {}).get(
                "storageclass.kubernetes.io/is-default-class") == "true",
            "provisioner": c.provisioner, "reclaim_policy": c.reclaim_policy,
            "binding_mode": c.volume_binding_mode,
            "allow_expansion": bool(c.allow_volume_expansion),
            "parameters": c.parameters or {},
        } for c in self._call("list storageclasses", api.list_storage_class).items]

    async def get_replicasets(self, namespace: str | None = None, labels: str | None = None,
                              include_empty: bool = False) -> list:
        items = self._list_any(self.apps_v1.list_namespaced_replica_set,
                               self.apps_v1.list_replica_set_for_all_namespaces,
                               namespace, "replicasets", labels)
        out = []
        for r in items:
            if not include_empty and not r.spec.replicas and not r.status.replicas:
                continue
            out.append({
                "name": r.metadata.name, "namespace": r.metadata.namespace,
                "owner": next((f"{o.kind}/{o.name}" for o in r.metadata.owner_references or []), None),
                "revision": (r.metadata.annotations or {}).get("deployment.kubernetes.io/revision"),
                "desired": r.spec.replicas, "current": r.status.replicas or 0,
                "ready": r.status.ready_replicas or 0, "available": r.status.available_replicas or 0,
                "images": self._images(r.spec.template.spec),
                "created": self._ts(r.metadata.creation_timestamp),
            })
        return out

    async def get_pdbs(self, namespace: str | None = None) -> list:
        api = self._api(client.PolicyV1Api)
        items = self._list_any(api.list_namespaced_pod_disruption_budget,
                               api.list_pod_disruption_budget_for_all_namespaces,
                               namespace, "poddisruptionbudgets")
        return [{
            "name": p.metadata.name, "namespace": p.metadata.namespace,
            "selector": self._selector_str(p.spec.selector),
            "min_available": str(p.spec.min_available) if p.spec.min_available is not None else None,
            "max_unavailable": str(p.spec.max_unavailable) if p.spec.max_unavailable is not None else None,
            "expected_pods": p.status.expected_pods, "current_healthy": p.status.current_healthy,
            "desired_healthy": p.status.desired_healthy,
            "disruptions_allowed": p.status.disruptions_allowed,
        } for p in items]

    def _peer(self, peer) -> str:
        if peer.ip_block:
            ex = f" except {', '.join(peer.ip_block._except)}" if getattr(peer.ip_block, "_except", None) else ""
            return f"cidr {peer.ip_block.cidr}{ex}"
        pods = self._selector_str(peer.pod_selector) if peer.pod_selector else None
        nss = self._selector_str(peer.namespace_selector) if peer.namespace_selector else None
        if peer.namespace_selector is not None:
            where = f"namespaces({nss})" if nss else "all namespaces"
            who = f"pods({pods})" if pods else "all pods"
            return f"{who} in {where}"
        return f"pods({pods}) in this namespace" if pods else "all pods in this namespace"

    @staticmethod
    def _ports(ports) -> list:
        return [f"{p.protocol or 'TCP'}/{p.port}{'-' + str(p.end_port) if p.end_port else ''}"
                if p.port is not None else f"{p.protocol or 'TCP'}/all" for p in ports or []] or ["all ports"]

    async def get_network_policies(self, namespace: str | None = None) -> list:
        items = self._list_any(self.networking_v1.list_namespaced_network_policy,
                               self.networking_v1.list_network_policy_for_all_namespaces,
                               namespace, "networkpolicies")
        out = []
        for np in items:
            s = np.spec
            types = s.policy_types or (["Ingress", "Egress"] if s.egress else ["Ingress"])
            entry = {"name": np.metadata.name, "namespace": np.metadata.namespace,
                     "selects": self._selector_str(s.pod_selector) or "all pods in the namespace",
                     "policy_types": types}
            if "Ingress" in types:
                entry["ingress"] = [{"from": [self._peer(p) for p in r._from or []] or ["anywhere"],
                                     "ports": self._ports(r.ports)} for r in s.ingress or []] \
                    or "deny all ingress"
            if "Egress" in types:
                entry["egress"] = [{"to": [self._peer(p) for p in r.to or []] or ["anywhere"],
                                    "ports": self._ports(r.ports)} for r in s.egress or []] \
                    or "deny all egress"
            out.append(entry)
        return out

    @staticmethod
    def _rules(rules) -> list:
        out = []
        for r in rules or []:
            groups = r.api_groups or [""]
            entry = {"verbs": r.verbs}
            if r.resources:
                entry["resources"] = [f"{n}.{g}" if g else n for g in groups for n in r.resources]
            if r.resource_names:
                entry["names"] = r.resource_names
            if r.non_resource_ur_ls if hasattr(r, "non_resource_ur_ls") else getattr(r, "non_resource_urls", None):
                entry["urls"] = getattr(r, "non_resource_ur_ls", None) or getattr(r, "non_resource_urls", None)
            out.append(entry)
        return out

    async def get_roles(self, namespace: str | None = None, name: str | None = None,
                        include_cluster_roles: bool = True, include_system: bool = False) -> list:
        rbac = self._api(client.RbacAuthorizationV1Api)
        out = []
        roles = self._list_any(rbac.list_namespaced_role, rbac.list_role_for_all_namespaces,
                               namespace, "roles")
        for r in roles:
            if name and r.metadata.name != name:
                continue
            out.append({"kind": "Role", "name": r.metadata.name, "namespace": r.metadata.namespace,
                        "rules": self._rules(r.rules)})
        if include_cluster_roles:
            for r in self._call("list clusterroles", rbac.list_cluster_role).items:
                if name and r.metadata.name != name:
                    continue
                if not include_system and not name and r.metadata.name.startswith("system:"):
                    continue
                entry = {"kind": "ClusterRole", "name": r.metadata.name, "rules": self._rules(r.rules)}
                if r.aggregation_rule:
                    entry["aggregated_from"] = [self._selector_str(s) for s in
                                                r.aggregation_rule.cluster_role_selectors or []]
                out.append(entry)
        return out

    @staticmethod
    def _subject(s) -> str:
        if s.kind == "ServiceAccount":
            return f"ServiceAccount {s.namespace}/{s.name}"
        return f"{s.kind} {s.name}"

    def _bindings(self, namespace: str | None, include_system: bool = True) -> list:
        rbac = self._api(client.RbacAuthorizationV1Api)
        out = []
        for b in self._list_any(rbac.list_namespaced_role_binding,
                                rbac.list_role_binding_for_all_namespaces, namespace, "rolebindings"):
            out.append({"kind": "RoleBinding", "name": b.metadata.name,
                        "namespace": b.metadata.namespace,
                        "role": f"{b.role_ref.kind}/{b.role_ref.name}",
                        "subjects": [self._subject(s) for s in b.subjects or []]})
        for b in self._call("list clusterrolebindings", rbac.list_cluster_role_binding).items:
            if not include_system and b.metadata.name.startswith("system:"):
                continue
            out.append({"kind": "ClusterRoleBinding", "name": b.metadata.name,
                        "role": f"{b.role_ref.kind}/{b.role_ref.name}",
                        "subjects": [self._subject(s) for s in b.subjects or []]})
        return out

    async def get_role_bindings(self, namespace: str | None = None, subject: str | None = None,
                                include_system: bool = False) -> list:
        out = self._bindings(namespace, include_system or bool(subject))
        if subject:
            needle = subject.lower()
            out = [b for b in out if any(needle in s.lower() for s in b["subjects"])]
        return out

    async def get_service_accounts(self, namespace: str | None = None) -> list:
        items = self._list_any(self.core_v1.list_namespaced_service_account,
                               self.core_v1.list_service_account_for_all_namespaces,
                               namespace, "serviceaccounts")
        try:
            bindings = self._bindings(namespace)
        except Exception:
            bindings = None
        out = []
        for sa in items:
            subject = f"ServiceAccount {sa.metadata.namespace}/{sa.metadata.name}"
            entry = {"name": sa.metadata.name, "namespace": sa.metadata.namespace,
                     "automount_token": sa.automount_service_account_token,
                     "image_pull_secrets": [s.name for s in sa.image_pull_secrets or []],
                     "created": self._ts(sa.metadata.creation_timestamp)}
            if bindings is not None:
                entry["roles"] = sorted({f"{b['role']}" + (f" in {b['namespace']}" if b.get("namespace") else " (cluster-wide)")
                                         for b in bindings if subject in b["subjects"]})
            out.append(entry)
        return out

    async def get_quotas(self, namespace: str | None = None) -> dict:
        quotas = self._list_any(self.core_v1.list_namespaced_resource_quota,
                                self.core_v1.list_resource_quota_for_all_namespaces,
                                namespace, "resourcequotas")
        limits = self._list_any(self.core_v1.list_namespaced_limit_range,
                                self.core_v1.list_limit_range_for_all_namespaces,
                                namespace, "limitranges")

        def usage(hard: dict, used: dict) -> dict:
            out = {}
            for k, h in sorted(hard.items()):
                u = used.get(k, "0")
                row = {"used": u, "hard": h}
                try:
                    if parse_quantity(h):
                        row["percent"] = round(100 * float(parse_quantity(u) / parse_quantity(h)))
                except (ValueError, ZeroDivisionError):
                    pass
                out[k] = row
            return out

        return {
            "resource_quotas": [{"name": q.metadata.name, "namespace": q.metadata.namespace,
                                 "usage": usage(q.status.hard or q.spec.hard or {}, q.status.used or {})}
                                for q in quotas],
            "limit_ranges": [{"name": lr.metadata.name, "namespace": lr.metadata.namespace,
                              "limits": [{k: v for k, v in {
                                  "type": lim.type, "default": lim.default,
                                  "default_request": lim.default_request, "min": lim.min,
                                  "max": lim.max}.items() if v} for lim in lr.spec.limits or []]}
                             for lr in limits],
        }

    async def get_endpoints(self, namespace: str | None = None, service: str | None = None) -> list:
        api = self._api(client.DiscoveryV1Api)
        labels = f"kubernetes.io/service-name={service}" if service else None
        if service and not namespace:
            namespace = DEFAULT_NAMESPACE
        slices = self._list_any(api.list_namespaced_endpoint_slice,
                                api.list_endpoint_slice_for_all_namespaces,
                                namespace, "endpointslices", labels)
        by_service: dict = {}
        for s in slices:
            svc = (s.metadata.labels or {}).get("kubernetes.io/service-name")
            if not svc:
                continue
            entry = by_service.setdefault((s.metadata.namespace, svc), {
                "service": svc, "namespace": s.metadata.namespace, "ports": set(),
                "ready": [], "not_ready": []})
            for p in s.ports or []:
                entry["ports"].add(f"{p.name + ':' if p.name else ''}{p.port}/{p.protocol or 'TCP'}")
            for ep in s.endpoints or []:
                ready = ep.conditions.ready if ep.conditions and ep.conditions.ready is not None else True
                row = {"addresses": ep.addresses,
                       "target": f"{ep.target_ref.kind}/{ep.target_ref.name}" if ep.target_ref else None,
                       "node": ep.node_name}
                if ep.conditions and ep.conditions.terminating:
                    row["terminating"] = True
                (entry["ready"] if ready else entry["not_ready"]).append(row)
        out = []
        for entry in by_service.values():
            entry["ports"] = sorted(entry["ports"])
            out.append(entry)
        if service:
            if not out:
                out = [{"service": service, "namespace": namespace, "ports": [], "ready": [],
                        "not_ready": []}]
            for entry in out:
                if not entry["ready"]:
                    entry["diagnosis"] = self._why_no_endpoints(service, entry["namespace"])
        return out

    def _why_no_endpoints(self, service: str, namespace: str) -> str:
        try:
            svc = self.core_v1.read_namespaced_service(service, namespace)
        except ApiException as e:
            return f"Can't read the service: {self._api_error_message(e)}"
        if svc.spec.type == "ExternalName":
            return "ExternalName service: it has no endpoints by design"
        if not svc.spec.selector:
            return "The service has no selector, so endpoints must be managed by hand"
        sel = ",".join(f"{k}={v}" for k, v in svc.spec.selector.items())
        pods = self.core_v1.list_namespaced_pod(namespace, label_selector=sel).items
        if not pods:
            return f"No pods match the selector {sel}: check the labels on the pods"
        ready = sum(1 for p in pods if any(c.type == "Ready" and c.status == "True"
                                           for c in p.status.conditions or []))
        if not ready:
            return (f"{len(pods)} pods match {sel} but none is Ready: "
                    + ", ".join(f"{p.metadata.name} ({self._pod_status(p)})" for p in pods[:5]))
        return f"{ready} ready pods match {sel}; the endpoint controller may not have caught up yet"

    async def get_secrets(self, namespace: str | None = None) -> list:
        """Secret names, types and key names. Values never leave the server."""
        items = self._list_any(self.core_v1.list_namespaced_secret,
                               self.core_v1.list_secret_for_all_namespaces, namespace, "secrets")
        return [{"name": s.metadata.name, "namespace": s.metadata.namespace, "type": s.type,
                 "keys": sorted((s.data or {}).keys()),
                 "created": self._ts(s.metadata.creation_timestamp)} for s in items]

    # K3s -----------------------------------------------------------------------------

    async def get_helm_charts(self, namespace: str | None = None, name: str | None = None) -> Any:
        charts = self._list_custom("helm.cattle.io", ("v1",), "helmcharts", namespace)
        if charts is None:
            raise Exception("This cluster has no HelmChart kind (helm.cattle.io): it isn't K3s, "
                            "or the Helm controller is disabled")
        configs = {(c["metadata"]["namespace"], c["metadata"]["name"]): c for c in
                   self._list_custom("helm.cattle.io", ("v1",), "helmchartconfigs", namespace) or []}
        out = []
        for c in charts:
            meta, spec, status = c["metadata"], c.get("spec", {}), c.get("status", {}) or {}
            if name and meta["name"] != name:
                continue
            job_name = status.get("jobName") or f"helm-install-{meta['name']}"
            try:
                job = self.batch_v1.read_namespaced_job(job_name, meta["namespace"])
                job_status = self._job_status(job)
            except ApiException as e:
                job_status = "not found" if e.status == 404 else self._api_error_message(e)
            entry = {
                "name": meta["name"], "namespace": meta["namespace"],
                "chart": spec.get("chart") or ("(bundled chartContent)" if spec.get("chartContent") else None),
                "version": spec.get("version"), "repo": spec.get("repo"),
                "target_namespace": spec.get("targetNamespace") or meta["namespace"],
                "bootstrap": bool(spec.get("bootstrap")),
                # K3s's deploy controller owns charts it installs from its manifests folder
                # (owner-gvk looks like "k3s.cattle.io/v1, Kind=Addon")
                "managed_by_k3s": (meta.get("annotations") or {}).get(
                    "objectset.rio.cattle.io/owner-gvk", "").split("/", 1)[0] == "k3s.cattle.io",
                "install_job": {"name": job_name, "status": job_status},
                "has_values": bool(spec.get("valuesContent") or spec.get("set")),
                "has_config_override": (meta["namespace"], meta["name"]) in configs,
                "conditions": {x.get("type"): x.get("status") for x in status.get("conditions") or []},
            }
            if name:
                vals = spec.get("valuesContent") or ""
                entry["values"] = vals if len(vals) <= 4000 else vals[:4000] + "\n… [truncated]"
                cfg = configs.get((meta["namespace"], meta["name"]))
                if cfg:
                    cvals = (cfg.get("spec") or {}).get("valuesContent") or ""
                    entry["config_values"] = cvals if len(cvals) <= 4000 else cvals[:4000] + "\n… [truncated]"
            out.append(entry)
        if name and not out:
            raise Exception(f"No HelmChart named {name}")
        return out[0] if name else out

    async def set_helm_chart_values(self, name: str, values_yaml: str,
                                    namespace: str = "kube-system", dry_run: bool = False) -> dict:
        """Override a HelmChart's values with a HelmChartConfig, K3s's way to customise bundled charts."""
        try:
            parsed = yaml.safe_load(values_yaml)
        except yaml.YAMLError as e:
            raise Exception(f"values_yaml isn't valid YAML: {e}") from None
        if parsed is not None and not isinstance(parsed, dict):
            raise Exception("values_yaml must be a YAML mapping")
        charts = self._list_custom("helm.cattle.io", ("v1",), "helmcharts", namespace) or []
        if not any(c["metadata"]["name"] == name for c in charts):
            raise Exception(f"No HelmChart {name} in {namespace}; a HelmChartConfig must share its "
                            "name and namespace (bundled charts live in kube-system)")
        manifest = yaml.safe_dump({"apiVersion": "helm.cattle.io/v1", "kind": "HelmChartConfig",
                                   "metadata": {"name": name, "namespace": namespace},
                                   "spec": {"valuesContent": values_yaml}})
        result = await self.apply_manifest(manifest, namespace=namespace, dry_run=dry_run)
        entry = result["results"][0]
        if "error" in entry:
            raise Exception(entry["error"])
        return {"chart": name, "namespace": namespace, "action": entry["action"], "dry_run": dry_run,
                "status": "The Helm controller re-runs the install job with these values; watch it "
                          "with get_helm_charts" if not dry_run else "Valid (dry run)"}

    async def get_k3s_addons(self) -> list:
        items = self._list_custom("k3s.cattle.io", ("v1",), "addons")
        if items is None:
            raise Exception("This cluster has no Addon kind (k3s.cattle.io): it isn't K3s")
        return [{**self._meta(a), "source": (a.get("spec") or {}).get("source"),
                 "checksum": ((a.get("spec") or {}).get("checksum") or "")[:12] or None}
                for a in items]

    async def get_etcd_snapshots(self) -> list:
        items = self._list_custom("k3s.cattle.io", ("v1",), "etcdsnapshotfiles")
        if items is None:
            raise Exception("This cluster has no ETCDSnapshotFile kind: it isn't K3s 1.29 or newer")
        out = []
        for s in items:
            spec, status = s.get("spec", {}), s.get("status", {}) or {}
            s3 = spec.get("s3")
            out.append({
                "name": spec.get("snapshotName") or s["metadata"]["name"],
                "node": spec.get("nodeName"), "location": spec.get("location"),
                "s3": {k: s3.get(k) for k in ("endpoint", "bucket", "prefix", "region") if s3.get(k)} if s3 else None,
                "size": status.get("size"), "created": status.get("creationTime"),
                "ready": status.get("readyToUse"),
                "error": (status.get("error") or {}).get("message"),
            })
        out.sort(key=lambda x: x["created"] or "", reverse=True)
        return out

    async def get_ingressroutes(self, namespace: str | None = None,
                                protocol: str = "all") -> list:
        kinds = {"http": "ingressroutes", "tcp": "ingressroutetcps", "udp": "ingressrouteudps"}
        wanted = kinds if protocol == "all" else {protocol: kinds[protocol]}
        out, found_crd = [], False
        for proto, plural in wanted.items():
            items = None
            for group in ("traefik.io", "traefik.containo.us"):
                items = self._list_custom(group, ("v1alpha1",), plural, namespace)
                if items is not None:
                    break
            if items is None:
                continue
            found_crd = True
            for r in items:
                spec = r.get("spec", {})
                tls = spec.get("tls")
                out.append({
                    **self._meta(r), "protocol": proto,
                    "entry_points": spec.get("entryPoints") or [],
                    "routes": [{
                        "match": rt.get("match"), "priority": rt.get("priority"),
                        "services": [f"{s.get('kind', 'Service')}/{s.get('name')}:{s.get('port')}"
                                     if s.get("kind") not in (None, "Service")
                                     else f"{s.get('name')}:{s.get('port')}" for s in rt.get("services") or []],
                        "middlewares": [m.get("name") for m in rt.get("middlewares") or []],
                    } for rt in spec.get("routes") or []],
                    "tls": ({k: tls.get(k) for k in ("secretName", "certResolver", "options", "passthrough")
                             if tls.get(k)} or True) if tls is not None else None,
                })
        if not found_crd:
            raise Exception("This cluster has no Traefik IngressRoute kinds: Traefik isn't installed "
                            "or K3s runs with --disable=traefik")
        return out

    async def get_servicelb(self, namespace: str | None = None) -> list:
        """LoadBalancer services, their addresses, and the K3s ServiceLB pods behind them."""
        services = self._list_any(self.core_v1.list_namespaced_service,
                                  self.core_v1.list_service_for_all_namespaces, namespace, "services")
        lbs = [s for s in services if s.spec.type == "LoadBalancer"]
        try:
            svclb = self.core_v1.list_pod_for_all_namespaces(
                label_selector="svccontroller.k3s.cattle.io/svcname").items
        except ApiException:
            svclb = []
        out = []
        for s in lbs:
            pods = [p for p in svclb
                    if (p.metadata.labels or {}).get("svccontroller.k3s.cattle.io/svcname") == s.metadata.name
                    and (p.metadata.labels or {}).get("svccontroller.k3s.cattle.io/svcnamespace",
                                                      s.metadata.namespace) == s.metadata.namespace]
            ingress = s.status.load_balancer.ingress if s.status and s.status.load_balancer else None
            entry = {
                "name": s.metadata.name, "namespace": s.metadata.namespace,
                "load_balancer_class": s.spec.load_balancer_class,
                "addresses": [i.ip or i.hostname for i in ingress or []],
                "ports": [f"{p.port}/{p.protocol}" for p in s.spec.ports or []],
                "svclb_pods": [{"pod": f"{p.metadata.namespace}/{p.metadata.name}",
                                "node": p.spec.node_name, "status": self._pod_status(p),
                                "host_ip": p.status.host_ip} for p in pods],
            }
            if not entry["addresses"]:
                entry["pending"] = ("Another controller owns this class" if s.spec.load_balancer_class
                                    else "No address yet: check the svclb pods; a port already used "
                                    "on every node leaves them Pending")
            out.append(entry)
        return out

    async def get_upgrade_plans(self, namespace: str | None = None) -> list:
        items = self._list_custom("upgrade.cattle.io", ("v1",), "plans", namespace)
        if items is None:
            raise Exception("system-upgrade-controller isn't installed (no upgrade.cattle.io Plan kind). "
                            "See https://docs.k3s.io/upgrades/automated")
        out = []
        for p in items:
            spec, status = p.get("spec", {}), p.get("status", {}) or {}
            out.append({
                **self._meta(p), "version": spec.get("version"), "channel": spec.get("channel"),
                "latest_version": status.get("latestVersion"),
                "concurrency": spec.get("concurrency"),
                "node_selector": self._selector_str(spec.get("nodeSelector")) or "all nodes",
                "cordon": spec.get("cordon"), "drain": bool(spec.get("drain")),
                "upgrade_image": (spec.get("upgrade") or {}).get("image"),
                "applying": status.get("applying") or [],
                "conditions": {c.get("type"): c.get("status") for c in status.get("conditions") or []},
            })
        return out

    @staticmethod
    def _k3s_node_info(node) -> dict | None:
        ann, labels = node.metadata.annotations or {}, node.metadata.labels or {}
        # Keys K3s sets look like k3s.io/hostname; compare the prefix exactly
        if not any(k.split("/", 1)[0] == "k3s.io" for k in [*ann, *labels]):
            return None
        try:
            args = json.loads(ann.get("k3s.io/node-args", "[]"))
        except ValueError:
            args = []
        redacted, hide_next = [], False
        for a in args:
            if hide_next:
                redacted.append("********")
                hide_next = False
                continue
            flag = a.split("=", 1)[0].lower()
            if a.startswith("-") and any(w in flag for w in _SENSITIVE_ARG_WORDS):
                if "=" in a:
                    redacted.append(flag + "=********")
                else:
                    redacted.append(a)
                    hide_next = True
            else:
                redacted.append(a)
        return {
            "server": labels.get("node-role.kubernetes.io/control-plane") == "true",
            "etcd": labels.get("node-role.kubernetes.io/etcd") == "true",
            "hostname": ann.get("k3s.io/hostname"),
            "internal_ip": ann.get("k3s.io/internal-ip"),
            "external_ip": ann.get("k3s.io/external-ip"),
            "node_args": redacted,
        }


# Tool definitions ------------------------------------------------------------------

def _tool(name: str, description: str, properties: dict | None = None,
          required: list | None = None) -> Tool:
    schema: dict = {"type": "object", "properties": properties or {}}
    if required:
        schema["required"] = required
    return Tool(name=name, description=description, input_schema=schema)


_NS = {"type": "string", "description": "Namespace (default: default)"}
_NS_ALL = {"type": "string", "description": "Namespace (omit for all namespaces)"}
_KIND = {"type": "string", "description": "Kind, plural or short name, e.g. Deployment, sts, HelmChart"}
_APIV = {"type": "string", "description": "API group/version; only needed when the kind exists in several groups"}
_DRY = {"type": "boolean", "description": "Check on the server without changing anything (default: false)"}
_STR_MAP = {"type": "object", "additionalProperties": {"type": ["string", "null"]}}

API_TOOLS = [
    # Permissions
    _tool("can_i", "Ask the API server whether this server's identity may do something, like kubectl auth can-i. Use it before a write, or to explain a 403.", {
        "verb": {"type": "string", "description": "get, list, watch, create, update, patch, delete, or * "},
        "resource": {"type": "string", "description": "Kind or plural, optionally with a subresource (pods/exec, deployments/scale), or a non-resource URL such as /healthz"},
        "namespace": _NS_ALL, "name": {"type": "string", "description": "One object's name (optional)"},
        "group": {"type": "string", "description": "API group; resolved from the kind when omitted"},
    }, ["verb", "resource"]),
    _tool("whoami", "The user name and groups the API server sees for this server's kubeconfig, like kubectl auth whoami"),
    _tool("list_permissions", "Every action this server's identity may take in a namespace, like kubectl auth can-i --list", {"namespace": _NS}),
    # Nodes
    _tool("drain_node", "Cordon a node and evict its pods through the Eviction API, which respects PodDisruptionBudgets, like kubectl drain. Skips DaemonSet and static pods. Refuses, changing nothing, if a pod has no controller or uses emptyDir unless allowed. Needs patch nodes and create pods/eviction.", {
        "name": {"type": "string", "description": "Node name"},
        "dry_run": {"type": "boolean", "description": "List what would be evicted and which disruption budgets block it, without cordoning (default: false)"},
        "ignore_daemonsets": {"type": "boolean", "description": "Leave DaemonSet pods in place (default: true)"},
        "delete_emptydir_data": {"type": "boolean", "description": "Evict pods with emptyDir volumes, losing that data (default: false)"},
        "force": {"type": "boolean", "description": "Evict pods no controller will recreate (default: false)"},
        "grace_period_seconds": {"type": "integer", "description": "Override each pod's termination grace period"},
        "timeout_seconds": {"type": "integer", "description": "How long to retry blocked evictions and wait for pods to go (default: 120, max: 600)"},
    }, ["name"]),
    _tool("taint_node", "Add, change or remove a node taint, like kubectl taint. Needs patch nodes.", {
        "name": {"type": "string", "description": "Node name"},
        "key": {"type": "string", "description": "Taint key"},
        "value": {"type": "string", "description": "Taint value (optional)"},
        "effect": {"type": "string", "enum": list(_TAINT_EFFECTS), "description": "Required to add; when removing, omit to remove every effect for the key"},
        "remove": {"type": "boolean", "description": "Remove the taint instead of adding it (default: false)"},
    }, ["name", "key"]),
    # Generic operations
    _tool("scale", "Set the replica count of anything with a scale subresource: Deployment, StatefulSet, ReplicaSet, or a custom resource", {
        "kind": _KIND, "name": {"type": "string", "description": "Object name"},
        "replicas": {"type": "integer", "description": "Desired replica count"}, "namespace": _NS, "api_version": _APIV,
    }, ["kind", "name", "replicas"]),
    _tool("patch_resource", "Patch one object of any kind with a JSON merge patch (default), strategic merge patch, or JSON patch. Better than apply_manifest for changing one field.", {
        "kind": _KIND, "name": {"type": "string", "description": "Object name"},
        "patch": {"description": "The patch: an object for merge and strategic, a list of operations for json; or the same as a YAML/JSON string"},
        "patch_type": {"type": "string", "enum": list(_PATCH_TYPES), "description": "merge (default), strategic (built-in kinds only) or json"},
        "namespace": _NS, "api_version": _APIV, "dry_run": _DRY,
    }, ["kind", "name", "patch"]),
    _tool("label_resource", "Add, change or remove labels on any object, like kubectl label. A null value removes the label.", {
        "kind": _KIND, "name": {"type": "string", "description": "Object name"},
        "labels": {**_STR_MAP, "description": "Labels to set, e.g. {\"tier\": \"web\", \"old\": null}"},
        "namespace": _NS, "api_version": _APIV,
        "overwrite": {"type": "boolean", "description": "Replace labels that already have another value (default: false)"},
    }, ["kind", "name", "labels"]),
    _tool("annotate_resource", "Add, change or remove annotations on any object, like kubectl annotate. A null value removes the annotation.", {
        "kind": _KIND, "name": {"type": "string", "description": "Object name"},
        "annotations": {**_STR_MAP, "description": "Annotations to set; null removes one"},
        "namespace": _NS, "api_version": _APIV,
        "overwrite": {"type": "boolean", "description": "Replace annotations that already have another value (default: false)"},
    }, ["kind", "name", "annotations"]),
    # Rollouts and CronJobs
    _tool("rollout_pause", "Pause a Deployment so template changes don't roll out until rollout_resume", {"name": {"type": "string", "description": "Deployment name"}, "namespace": _NS}, ["name"]),
    _tool("rollout_resume", "Resume a paused Deployment; pending template changes roll out", {"name": {"type": "string", "description": "Deployment name"}, "namespace": _NS}, ["name"]),
    _tool("trigger_cronjob", "Run a CronJob now by creating a Job from its template, like kubectl create job --from=cronjob/NAME", {
        "name": {"type": "string", "description": "CronJob name"}, "namespace": _NS,
        "job_name": {"type": "string", "description": "Name for the Job (default: <cronjob>-manual-<time>)"}, "dry_run": _DRY,
    }, ["name"]),
    _tool("suspend_cronjob", "Stop a CronJob from scheduling new runs; running Jobs continue", {"name": {"type": "string", "description": "CronJob name"}, "namespace": _NS}, ["name"]),
    _tool("resume_cronjob", "Let a suspended CronJob schedule runs again", {"name": {"type": "string", "description": "CronJob name"}, "namespace": _NS}, ["name"]),
    # Waiting and diffs
    _tool("wait_for", "Wait until an object meets a condition, like kubectl wait: a status condition (Ready, Available, Complete, or Type=False), deletion, or a field value.", {
        "kind": _KIND, "name": {"type": "string", "description": "Object name"},
        "condition": {"type": "string", "description": "Condition type such as Ready (default), Available, Complete or Ready=False; delete; or jsonpath=status.phase=Running"},
        "namespace": _NS, "api_version": _APIV,
        "timeout_seconds": {"type": "integer", "description": "Give up after this long (default: 60, max: 300)"},
    }, ["kind", "name"]),
    _tool("diff_manifest", "Show what apply_manifest would change, field by field, from a server-side dry-run apply. Changes nothing. Secret values are hidden.", {
        "manifest_yaml": {"type": "string", "description": "YAML manifest (one or more documents)"},
        "namespace": {"type": "string", "description": "Namespace for namespaced objects; overrides metadata.namespace (optional)"},
    }, ["manifest_yaml"]),
    # Discovery and health
    _tool("api_resources", "List the kinds this cluster serves, with short names, API version, scope and verbs, like kubectl api-resources. Includes every CRD.", {
        "group": {"type": "string", "description": "Only this API group, e.g. apps, helm.cattle.io ('' for core)"},
        "namespaced": {"type": "boolean", "description": "Only namespaced (true) or cluster-scoped (false) kinds"},
    }),
    _tool("explain", "Documentation for a kind or one of its fields from the cluster's OpenAPI schema, like kubectl explain. Use it to write correct manifests, including for CRDs.", {
        "kind": _KIND, "field": {"type": "string", "description": "Dotted field path, e.g. spec.template.spec.containers.resources"},
        "api_version": _APIV,
    }, ["kind"]),
    _tool("cluster_health", "One-call health check: API server readyz and livez checks, node Ready and pressure conditions, pods that aren't Running and Ready, and the most common recent warnings. A first stop when something is broken."),
    # Summaries
    _tool("get_hpas", "List HorizontalPodAutoscalers with target, min and max, current and desired replicas, each metric's current and target value, and problems", {"namespace": _NS_ALL}),
    _tool("get_persistent_volumes", "List PersistentVolumes with status, size, reclaim policy, storage class, the claim they're bound to, and where the data lives (path, driver, node)"),
    _tool("get_storage_classes", "List StorageClasses with provisioner, which is the default (local-path on K3s), reclaim policy, binding mode and expansion"),
    _tool("get_replicasets", "List ReplicaSets with owner, Deployment revision, counts and images. Scaled-to-zero old ReplicaSets are hidden unless asked for.", {
        "namespace": _NS_ALL, "labels": {"type": "string", "description": "Label selector"},
        "include_empty": {"type": "boolean", "description": "Include ReplicaSets scaled to zero (default: false)"},
    }),
    _tool("get_pdbs", "List PodDisruptionBudgets with selector, min available or max unavailable, healthy counts and how many disruptions are allowed now. Check before drain_node.", {"namespace": _NS_ALL}),
    _tool("get_network_policies", "List NetworkPolicies with the pods each selects and, in plain terms, what ingress and egress it allows", {"namespace": _NS_ALL}),
    _tool("get_roles", "List RBAC Roles and ClusterRoles with their rules. system: ClusterRoles are hidden unless asked for or named.", {
        "namespace": _NS_ALL, "name": {"type": "string", "description": "Only the role with this name"},
        "include_cluster_roles": {"type": "boolean", "description": "Include ClusterRoles (default: true)"},
        "include_system": {"type": "boolean", "description": "Include system: ClusterRoles (default: false)"},
    }),
    _tool("get_role_bindings", "List RoleBindings and ClusterRoleBindings: which role each grants to which users, groups and service accounts", {
        "namespace": _NS_ALL, "subject": {"type": "string", "description": "Only bindings whose subjects contain this text, e.g. a user or service account name"},
        "include_system": {"type": "boolean", "description": "Include system: ClusterRoleBindings (default: false)"},
    }),
    _tool("get_service_accounts", "List ServiceAccounts with token automount, image pull secrets and the roles bound to each", {"namespace": _NS_ALL}),
    _tool("get_quotas", "ResourceQuotas with used against hard limits (and percent), and LimitRanges with defaults, min and max", {"namespace": _NS_ALL}),
    _tool("get_endpoints", "Service endpoints from EndpointSlices: ready and not-ready addresses, pods and nodes. Name a service to get a diagnosis when it has no ready endpoints.", {
        "namespace": _NS_ALL, "service": {"type": "string", "description": "Service name (namespace defaults to default)"},
    }),
    _tool("get_secrets", "List Secrets by name, type and key names only. Values are never returned.", {"namespace": _NS_ALL}),
    # K3s
    _tool("get_helm_charts", "K3s HelmCharts (helm.cattle.io), including bundled Traefik: chart, version, repo, target namespace, install job status and whether a HelmChartConfig overrides values. Name one to see its values.", {
        "namespace": _NS_ALL, "name": {"type": "string", "description": "One chart's name, to include its values"},
    }),
    _tool("set_helm_chart_values", "Customise a K3s HelmChart, such as bundled Traefik, by server-side applying a HelmChartConfig with valuesContent. The Helm controller then reinstalls the chart.", {
        "name": {"type": "string", "description": "HelmChart name, e.g. traefik"},
        "values_yaml": {"type": "string", "description": "Helm values as YAML; they replace any earlier HelmChartConfig values"},
        "namespace": {"type": "string", "description": "Namespace of the HelmChart (default: kube-system)"}, "dry_run": _DRY,
    }, ["name", "values_yaml"]),
    _tool("get_k3s_addons", "List K3s Addons: the manifests K3s applies from its server manifests folder, with source file and checksum. Don't edit these objects by hand; K3s reapplies them."),
    _tool("get_etcd_snapshots", "List K3s etcd snapshots (ETCDSnapshotFile) with node, location or S3 bucket, size, time and status, newest first. Clusters on embedded etcd only."),
    _tool("get_ingressroutes", "List Traefik IngressRoutes (HTTP, TCP, UDP) with entry points, match rules, services, middlewares and TLS", {
        "namespace": _NS_ALL, "protocol": {"type": "string", "enum": ["all", "http", "tcp", "udp"], "description": "Which kinds (default: all)"},
    }),
    _tool("get_servicelb", "LoadBalancer services with their external addresses and the K3s ServiceLB (svclb) pods and nodes serving them, and why an address is pending", {"namespace": _NS_ALL}),
    _tool("get_upgrade_plans", "List system-upgrade-controller Plans (upgrade.cattle.io): target version or channel, node selector, concurrency, drain and cordon settings, and nodes upgrading now", {"namespace": _NS_ALL}),
]

# Tool behaviour for MCP annotations and read-only mode
READ_ONLY_TOOLS = {
    "can_i", "whoami", "list_permissions", "wait_for", "diff_manifest", "api_resources", "explain",
    "cluster_health", "get_hpas", "get_persistent_volumes", "get_storage_classes", "get_replicasets",
    "get_pdbs", "get_network_policies", "get_roles", "get_role_bindings", "get_service_accounts",
    "get_quotas", "get_endpoints", "get_secrets", "get_helm_charts", "get_k3s_addons",
    "get_etcd_snapshots", "get_ingressroutes", "get_servicelb", "get_upgrade_plans",
}
DESTRUCTIVE_TOOLS = {"drain_node", "taint_node", "patch_resource", "label_resource",
                     "annotate_resource", "set_helm_chart_values"}
IDEMPOTENT_TOOLS = {"scale", "rollout_pause", "rollout_resume", "suspend_cronjob",
                    "resume_cronjob", "set_helm_chart_values", "label_resource", "annotate_resource",
                    "taint_node"}


def _ns(a: dict) -> str:
    return a.get("namespace") or DEFAULT_NAMESPACE


API_HANDLERS = {
    "can_i": lambda k, a: k.can_i(a["verb"], a["resource"], a.get("namespace"), a.get("name"), a.get("group")),
    "whoami": lambda k, a: k.whoami(),
    "list_permissions": lambda k, a: k.list_permissions(_ns(a)),
    "drain_node": lambda k, a: k.drain_node(
        a["name"], dry_run=a.get("dry_run", False), ignore_daemonsets=a.get("ignore_daemonsets", True),
        delete_emptydir_data=a.get("delete_emptydir_data", False), force=a.get("force", False),
        grace_period_seconds=a.get("grace_period_seconds"), timeout_seconds=a.get("timeout_seconds", 120)),
    "taint_node": lambda k, a: k.taint_node(a["name"], a["key"], a.get("effect"), a.get("value"), a.get("remove", False)),
    "scale": lambda k, a: k.scale(a["kind"], a["name"], a["replicas"], a.get("namespace"), a.get("api_version")),
    "patch_resource": lambda k, a: k.patch_resource(
        a["kind"], a["name"], a["patch"], a.get("namespace"), a.get("patch_type", "merge"),
        a.get("api_version"), a.get("dry_run", False)),
    "label_resource": lambda k, a: k.label_resource(
        a["kind"], a["name"], a["labels"], a.get("namespace"), a.get("api_version"), a.get("overwrite", False)),
    "annotate_resource": lambda k, a: k.annotate_resource(
        a["kind"], a["name"], a["annotations"], a.get("namespace"), a.get("api_version"), a.get("overwrite", False)),
    "rollout_pause": lambda k, a: k.set_deployment_paused(a["name"], _ns(a), True),
    "rollout_resume": lambda k, a: k.set_deployment_paused(a["name"], _ns(a), False),
    "trigger_cronjob": lambda k, a: k.trigger_cronjob(a["name"], _ns(a), a.get("job_name"), a.get("dry_run", False)),
    "suspend_cronjob": lambda k, a: k.set_cronjob_suspended(a["name"], _ns(a), True),
    "resume_cronjob": lambda k, a: k.set_cronjob_suspended(a["name"], _ns(a), False),
    "wait_for": lambda k, a: k.wait_for(a["kind"], a["name"], a.get("condition") or "Ready",
                                        a.get("namespace"), a.get("api_version"), a.get("timeout_seconds", 60)),
    "diff_manifest": lambda k, a: k.diff_manifest(a["manifest_yaml"], a.get("namespace")),
    "api_resources": lambda k, a: k.api_resources(a.get("group"), a.get("namespaced")),
    "explain": lambda k, a: k.explain(a["kind"], a.get("field"), a.get("api_version")),
    "cluster_health": lambda k, a: k.cluster_health(),
    "get_hpas": lambda k, a: k.get_hpas(a.get("namespace")),
    "get_persistent_volumes": lambda k, a: k.get_persistent_volumes(),
    "get_storage_classes": lambda k, a: k.get_storage_classes(),
    "get_replicasets": lambda k, a: k.get_replicasets(a.get("namespace"), a.get("labels"), a.get("include_empty", False)),
    "get_pdbs": lambda k, a: k.get_pdbs(a.get("namespace")),
    "get_network_policies": lambda k, a: k.get_network_policies(a.get("namespace")),
    "get_roles": lambda k, a: k.get_roles(a.get("namespace"), a.get("name"), a.get("include_cluster_roles", True),
                                          a.get("include_system", False)),
    "get_role_bindings": lambda k, a: k.get_role_bindings(a.get("namespace"), a.get("subject"), a.get("include_system", False)),
    "get_service_accounts": lambda k, a: k.get_service_accounts(a.get("namespace")),
    "get_quotas": lambda k, a: k.get_quotas(a.get("namespace")),
    "get_endpoints": lambda k, a: k.get_endpoints(a.get("namespace"), a.get("service")),
    "get_secrets": lambda k, a: k.get_secrets(a.get("namespace")),
    "get_helm_charts": lambda k, a: k.get_helm_charts(a.get("namespace"), a.get("name")),
    "set_helm_chart_values": lambda k, a: k.set_helm_chart_values(
        a["name"], a["values_yaml"], a.get("namespace") or "kube-system", a.get("dry_run", False)),
    "get_k3s_addons": lambda k, a: k.get_k3s_addons(),
    "get_etcd_snapshots": lambda k, a: k.get_etcd_snapshots(),
    "get_ingressroutes": lambda k, a: k.get_ingressroutes(a.get("namespace"), a.get("protocol") or "all"),
    "get_servicelb": lambda k, a: k.get_servicelb(a.get("namespace")),
    "get_upgrade_plans": lambda k, a: k.get_upgrade_plans(a.get("namespace")),
}

assert set(API_HANDLERS) == {t.name for t in API_TOOLS}, "every API tool needs a handler"
