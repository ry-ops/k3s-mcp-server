"""1.7.1: env redaction, request timeouts, list notes, a missing kubeconfig, doc counts."""

import importlib
import re
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from k3s_mcp_server import api
from k3s_mcp_server.api import ENV_HIDDEN, _diff, _redact_change, redact_env

ROOT = Path(__file__).resolve().parent.parent


# Env redaction ----------------------------------------------------------------------

POD_SPEC = {"containers": [{"name": "app", "env": [
    {"name": "DB_PASSWORD", "value": "hunter2"},
    {"name": "TOKEN", "valueFrom": {"secretKeyRef": {"name": "s", "key": "t"}}},
    {"name": "EMPTY", "value": ""},
]}]}


def test_redact_env_hides_values_and_keeps_references():
    out = redact_env({"kind": "Pod", "spec": POD_SPEC})
    env = out["spec"]["containers"][0]["env"]
    assert env[0] == {"name": "DB_PASSWORD", "value": ENV_HIDDEN}
    assert env[1]["valueFrom"]["secretKeyRef"]["key"] == "t"
    assert env[2]["value"] == ""
    assert POD_SPEC["containers"][0]["env"][0]["value"] == "hunter2", "input must not change"


def test_redact_env_covers_templates_and_last_applied():
    import json
    deploy = {"kind": "Deployment", "spec": {"template": {"spec": POD_SPEC}}}
    obj = {**deploy, "metadata": {"annotations": {
        "kubectl.kubernetes.io/last-applied-configuration": json.dumps(deploy)}}}
    out = redact_env(obj)
    assert "hunter2" not in json.dumps(out)
    cron = {"spec": {"jobTemplate": {"spec": {"template": {"spec": POD_SPEC}}}}}
    assert "hunter2" not in json.dumps(redact_env(cron))


def test_diff_changes_hide_env_values():
    import json
    before = {"spec": {"template": {"spec": {"containers": [
        {"name": "app", "env": [{"name": "P", "value": "old-secret"}]}]}}}}
    after = {"spec": {"template": {"spec": {"containers": [
        {"name": "app", "env": [{"name": "P", "value": "new-secret"},
                                {"name": "Q", "value": "added-secret"}]}]}}}}
    changes = [_redact_change(c) for c in _diff(before, after)]
    text = json.dumps(changes)
    assert changes, "the change itself is still reported"
    assert "secret" not in text.replace("hidden", "")


# Timeouts ---------------------------------------------------------------------------

def test_apply_request_timeout_sets_a_default_once(monkeypatch):
    monkeypatch.setattr(api, "REQUEST_TIMEOUT", 12.0)
    seen = []
    rest = NS(request=lambda *a, **kw: seen.append(kw.get("_request_timeout")))
    api_client = NS(rest_client=rest)
    api.apply_request_timeout(api_client)
    api.apply_request_timeout(api_client)  # idempotent
    rest.request("GET", "/x")
    rest.request("GET", "/x", _request_timeout=3)
    assert seen == [12.0, 3]


# Notes and routing ------------------------------------------------------------------

async def test_notes_reach_the_client(server_module, monkeypatch):
    async def get_pods(**_):
        api.add_note("Only the first 500 pods were read")
        return [{"name": "p"}]

    fake = NS(get_pods=AsyncMock(side_effect=get_pods), multi_cluster=lambda: False,
              cluster_name="test", load_error=None)
    monkeypatch.setattr(server_module, "k3s", fake)
    out = await server_module.call_tool("get_pods", {})
    assert out[-1].text == "note: Only the first 500 pods were read"


# A missing kubeconfig ---------------------------------------------------------------

@pytest.fixture
def no_kubeconfig(tmp_path, monkeypatch):
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "missing.yaml"))
    monkeypatch.setenv("K3S_KUBECONFIG_DIR", str(tmp_path / "clusters"))
    sys.modules.pop("k3s_mcp_server.server", None)
    yield importlib.import_module("k3s_mcp_server.server")
    sys.modules.pop("k3s_mcp_server.server", None)


async def test_missing_kubeconfig_is_a_tool_error_not_an_exit(no_kubeconfig):
    server = no_kubeconfig
    assert "not found" in server.k3s.load_error
    assert server.INSTRUCTIONS.startswith("No cluster is connected yet")
    with pytest.raises(Exception, match="No cluster is connected"):
        await server.call_tool("get_pods", {})
    out = await server.call_tool("list_clusters", {})
    assert '"clusters"' in out[0].text


# Documented tool counts --------------------------------------------------------------

def test_documented_tool_counts_match(server_module):
    s = server_module
    total = len(s.TOOLS)
    with_provisioning = total + len(s.PROVISIONING_TOOLS)
    writes = {t.name for t in s.TOOLS} - s.READ_ONLY_MODE_TOOLS
    cluster = total - len(s.NO_CLUSTER_TOOLS - {"plan_cluster", "create_cluster"})
    looks = cluster - len(writes)

    def numbers(path, pattern):
        found = re.findall(pattern, (ROOT / path).read_text())
        assert found, f"{pattern!r} not found in {path}"
        return found

    expect = [
        ("README.md", r"badge/tools-(\d+)", with_provisioning),
        ("README.md", r"any MCP client, (\d+) tools", with_provisioning),
        ("README.md", r"Reads and writes, (\d+) tools", with_provisioning),
        ("README.md", r"and (\d+) tools change things", len(writes)),
        ("docs/QUICKSTART.md", r"one or two of the (\d+) tools", total),
        ("docs/QUICKSTART.md", r"lists (\d+) tools", total),
        ("docs/QUICKSTART.md", r"\((\d+) with `K3S_PROVISIONING=true`\)", with_provisioning),
        ("docs/ARCHITECTURE.md", r"returns (\d+) tool definitions", total),
        ("docs/ARCHITECTURE.md", r"or (\d+) with `K3S_PROVISIONING=true`", with_provisioning),
        ("docs/ARCHITECTURE.md", r"(\d+) tools change state", len(writes)),
        ("docs/rbac.svg", r">(\d+) cluster tools", cluster),
        ("docs/rbac.svg", r'fill:#3ddc84">(\d+)<', looks),
        ("docs/rbac.svg", r'fill:#ffb02e">(\d+)<', len(writes)),
    ]
    wrong = [f"{path}: {pattern} says {n}, expected {want}"
             for path, pattern, want in expect
             for n in numbers(path, pattern) if int(n) != want]
    assert not wrong, "\n".join(wrong)
