"""Unit tests for the API-coverage tools: pure helpers, registration and routing."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from kubernetes import client

from k3s_mcp_server import api
from k3s_mcp_server.api import ApiCoverageMixin, _diff, _dig

# Registration --------------------------------------------------------------------

def test_every_tool_has_a_handler_or_route(server_module):
    names = [t.name for t in server_module.TOOLS + server_module.PROVISIONING_TOOLS]
    assert len(names) == len(set(names)), "tool names must be unique"
    assert set(api.API_HANDLERS) <= set(names)
    assert set(server_module.ROUTES) == set(names), "every tool needs exactly one route"


def test_every_tool_is_annotated(server_module):
    for tool in server_module.TOOLS + server_module.PROVISIONING_TOOLS:
        assert tool.annotations is not None, tool.name
        read = tool.name in server_module.READ_TOOLS
        assert tool.annotations.read_only_hint is read, tool.name
        if not read:
            assert tool.annotations.destructive_hint is not None, tool.name


def test_api_read_sets_are_consistent():
    assert not (api.READ_ONLY_TOOLS & api.DESTRUCTIVE_TOOLS)
    assert (api.READ_ONLY_TOOLS | api.DESTRUCTIVE_TOOLS) <= set(api.API_HANDLERS)


async def test_read_only_mode_hides_and_refuses_writes(server_module, monkeypatch):
    monkeypatch.setattr(server_module, "READ_ONLY", True)
    names = {t.name for t in await server_module.list_tools()}
    assert "get_pods" in names and "use_cluster" in names
    assert not names & {"delete_resource", "drain_node", "patch_resource", "execute_command"}
    with pytest.raises(Exception, match="K3S_READ_ONLY"):
        await server_module.call_tool("delete_resource", {"kind": "pod", "name": "x"})


async def test_call_tool_routes_api_tools_with_defaults(server_module, monkeypatch):
    fake = NS(scale=AsyncMock(return_value={"ok": True}),
              set_cronjob_suspended=AsyncMock(return_value={"ok": True}),
              multi_cluster=lambda: False, cluster_name="test", load_error=None)
    monkeypatch.setattr(server_module, "k3s", fake)
    await server_module.call_tool("scale", {"kind": "sts", "name": "db", "replicas": 3})
    fake.scale.assert_awaited_once_with("sts", "db", 3, None, None)
    await server_module.call_tool("suspend_cronjob", {"name": "tick"})
    fake.set_cronjob_suspended.assert_awaited_once_with("tick", server_module.DEFAULT_NAMESPACE, True)


# Pure helpers ---------------------------------------------------------------------

def test_diff_reports_changes_additions_and_removals():
    before = {"spec": {"replicas": 2, "paused": True, "ports": [{"port": 80}]}}
    after = {"spec": {"replicas": 3, "ports": [{"port": 8080}], "new": "x"}}
    changes = {c["path"]: c for c in _diff(before, after)}
    assert changes["spec.replicas"]["after"] == 3
    assert changes["spec.paused"]["change"] == "removed"
    assert changes["spec.new"]["change"] == "added"
    assert changes["spec.ports[0].port"]["before"] == 80
    assert _diff({"a": 1}, {"a": 1}) == []


def test_dig_follows_dicts_and_list_indexes():
    obj = {"status": {"conditions": [{"type": "Ready"}]}}
    assert _dig(obj, "status.conditions.0.type") == "Ready"
    assert _dig(obj, "status.missing.x") is None


def _mixin():
    m = ApiCoverageMixin()
    m.api_client = client.ApiClient()
    return m


def test_selector_str_handles_labels_and_expressions():
    sel = client.V1LabelSelector(
        match_labels={"app": "web"},
        match_expressions=[
            client.V1LabelSelectorRequirement(key="tier", operator="In", values=["a", "b"]),
            client.V1LabelSelectorRequirement(key="canary", operator="DoesNotExist"),
        ])
    assert _mixin()._selector_str(sel) == "app=web,tier in (a,b),!canary"
    assert _mixin()._selector_str({"matchLabels": {"x": "1"}}) == "x=1"
    assert _mixin()._selector_str(None) == ""


def _pod(statuses=None, init_statuses=None, init_specs=0, deleting=False, phase="Running"):
    return client.V1Pod(
        metadata=client.V1ObjectMeta(name="p", deletion_timestamp="2026-01-01T00:00:00Z" if deleting else None),
        spec=client.V1PodSpec(
            containers=[client.V1Container(name="c")],
            init_containers=[client.V1Container(name=f"i{n}") for n in range(init_specs)] or None),
        status=client.V1PodStatus(phase=phase, container_statuses=statuses,
                                  init_container_statuses=init_statuses))


def _cs(name="c", ready=False, waiting=None, terminated=None, running=False, exit_code=0):
    state = client.V1ContainerState(
        waiting=client.V1ContainerStateWaiting(reason=waiting) if waiting else None,
        terminated=client.V1ContainerStateTerminated(reason=terminated, exit_code=exit_code)
        if terminated is not None else None,
        running=client.V1ContainerStateRunning() if running else None)
    return client.V1ContainerStatus(name=name, ready=ready, restart_count=0, image="i",
                                    image_id="", state=state)


def test_pod_status_matches_kubectl():
    status = ApiCoverageMixin._pod_status
    assert status(_pod([_cs(waiting="CrashLoopBackOff")])) == "CrashLoopBackOff"
    assert status(_pod([_cs(ready=True, running=True)])) == "Running"
    assert status(_pod([_cs(terminated="Completed")], phase="Succeeded")) == "Completed"
    assert status(_pod([_cs(ready=True, running=True)], deleting=True)) == "Terminating"
    init = [_cs("i0", terminated="Completed"), _cs("i1", running=True)]
    assert status(_pod([_cs(waiting="PodInitializing")], init, init_specs=2)) == "Init:1/2"
    init = [_cs("i0", terminated="Error", exit_code=1)]
    assert status(_pod([_cs(waiting="PodInitializing")], init, init_specs=1)) == "Init:Error"


def test_k3s_node_info_redacts_secrets_in_node_args():
    node = client.V1Node(metadata=client.V1ObjectMeta(
        name="n1",
        labels={"node-role.kubernetes.io/control-plane": "true", "node-role.kubernetes.io/etcd": "true"},
        annotations={"k3s.io/hostname": "n1", "k3s.io/node-args":
                     '["server","--token","s3cret","--datastore-endpoint=postgres://u:p@db","--disable","traefik"]'}))
    info = ApiCoverageMixin._k3s_node_info(node)
    assert info["server"] and info["etcd"] and info["hostname"] == "n1"
    assert "s3cret" not in str(info) and "u:p@db" not in str(info)
    assert info["node_args"][-2:] == ["--disable", "traefik"]
    assert ApiCoverageMixin._k3s_node_info(client.V1Node(metadata=client.V1ObjectMeta(name="x"))) is None


def test_manifest_objects_expands_lists():
    objs = ApiCoverageMixin._manifest_objects(
        "kind: List\nitems:\n- {kind: A}\n- {kind: B}\n---\nkind: C\n")
    assert [o["kind"] for o in objs] == ["A", "B", "C"]
    with pytest.raises(Exception, match="no objects"):
        ApiCoverageMixin._manifest_objects("")
