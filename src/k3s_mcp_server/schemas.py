"""
Output schemas for MCP structured results.

Every tool that returns JSON also returns it as structuredContent, so a client
can read fields without parsing the text. MCP needs that to be an object, so a
list result becomes {"items": [...]}; notes such as "this list was cut" go in
"notes". The tools people use most have exact schemas; the rest declare a plain
object, which keeps 70-odd hand-written schemas from drifting out of date.
"""

from __future__ import annotations

from typing import Any

# Plain-text tools: no structured result, no output schema
TEXT_TOOLS = {"get_logs", "execute_command"}

_NOTES = {"type": "array", "items": {"type": "string"},
          "description": "Things to know about this result, such as a list that was cut short"}
_STR = {"type": ["string", "null"]}
_INT = {"type": ["integer", "null"]}
_STR_MAP = {"type": "object", "additionalProperties": {"type": "string"}}

LOOSE: dict[str, Any] = {
    "type": "object",
    "description": "The tool's JSON result; a list comes as items",
    "properties": {"items": {"type": "array"}, "notes": _NOTES},
}


def _list_of(item: dict, what: str) -> dict:
    return {
        "type": "object",
        "properties": {"items": {"type": "array", "description": what, "items": item}, "notes": _NOTES},
        "required": ["items"],
    }


def _obj(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required}


POD = _obj({
    "name": {"type": "string"},
    "namespace": {"type": "string"},
    "status": {"type": "string", "description": "As kubectl shows it: Running, CrashLoopBackOff, Init:1/2, Terminating, ..."},
    "phase": _STR,
    "restarts": {"type": "integer"},
    "node": _STR,
    "pod_ip": _STR,
    "host_ip": _STR,
    "containers": {"type": "array", "items": _obj({
        "name": {"type": "string"}, "image": _STR, "ready": {"type": "boolean"},
        "restart_count": {"type": "integer"},
    }, ["name", "ready"])},
    "created": _STR,
    "labels": _STR_MAP,
}, ["name", "namespace", "status", "containers"])

DEPLOYMENT = _obj({
    "name": {"type": "string"},
    "namespace": {"type": "string"},
    "replicas": _obj(dict.fromkeys(("desired", "current", "ready", "available", "unavailable"), _INT),
                     ["desired", "ready"]),
    "strategy": _STR,
    "containers": {"type": "array", "items": _obj({"name": {"type": "string"}, "image": _STR}, ["name"])},
    "created": _STR,
    "labels": _STR_MAP,
    "selector": _STR_MAP,
}, ["name", "namespace", "replicas"])

_RESOURCES = _obj({"cpu": _STR, "memory": _STR, "pods": _STR}, [])
NODE = _obj({
    "name": {"type": "string"},
    "status": {"type": "string", "enum": ["Ready", "NotReady"]},
    "roles": {"type": "array", "items": {"type": "string"}},
    "version": _STR,
    "os": _STR,
    "kernel": _STR,
    "container_runtime": _STR,
    "capacity": _RESOURCES,
    "allocatable": _RESOURCES,
    "addresses": {"type": "array", "items": _obj({"type": _STR, "address": _STR}, [])},
    "conditions": {"type": "object", "additionalProperties": {"type": "string"},
                   "description": "Condition type to status, such as Ready: True"},
    "unschedulable": {"type": "boolean"},
    "taints": {"type": "array", "items": {"type": "string"}},
    "k3s": {"type": ["object", "null"], "description": "K3s roles and redacted server flags; null on other distributions"},
    "created": _STR,
    "labels": _STR_MAP,
}, ["name", "status", "roles"])

EVENT = _obj({
    "type": _STR,
    "reason": _STR,
    "object": {**_STR, "description": "Kind/name of the object the event is about"},
    "namespace": _STR,
    "message": _STR,
    "count": {"type": "integer"},
    "last_seen": _STR,
}, ["type", "reason", "object", "message"])

EXACT: dict[str, dict] = {
    "get_pods": _list_of(POD, "Pods"),
    "get_deployments": _list_of(DEPLOYMENT, "Deployments"),
    "get_nodes": _list_of(NODE, "Nodes"),
    "get_events": _list_of(EVENT, "Events, newest first"),
}


def output_schema(tool: str) -> dict | None:
    """The tool's output schema, or None for a plain-text tool."""
    if tool in TEXT_TOOLS:
        return None
    return EXACT.get(tool, LOOSE)


def structured(result: Any, notes: list[str]) -> dict:
    """A tool's result as an MCP structured result: always an object."""
    if isinstance(result, dict):
        data = dict(result)
    elif isinstance(result, list):
        data = {"items": result}
    else:  # not expected from a JSON tool, but keep the result valid
        data = {"text": str(result)}
    if notes:
        data["notes"] = list(notes)
    return data
