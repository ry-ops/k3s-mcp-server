"""MCP resources and prompts, through the SDK's in-memory client."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from mcp.client import Client
from mcp.shared.exceptions import MCPError

from k3s_mcp_server import api, resources


def _fake(**methods):
    return NS(multi_cluster=lambda: False, cluster_name="test", load_error=None,
              **{k: AsyncMock(side_effect=v) for k, v in methods.items()})


async def test_lists_resources_and_templates(server_module):
    async with Client(server_module.app) as client:
        listed = {r.uri for r in (await client.list_resources()).resources}
        templates = {t.uri_template for t in (await client.list_resource_templates()).resource_templates}
    assert listed == set(resources.RESOURCES)
    assert "k3s://namespaces/{namespace}/pods/{name}" in templates


def test_every_resource_reads_through_a_read_tool(server_module):
    tools = {tool for _, _, tool, _ in resources.RESOURCES.values()}
    tools |= {tool for *_, tool in resources.TEMPLATES}
    assert tools <= server_module.READ_TOOLS


async def test_read_resource_returns_the_tool_result(server_module, monkeypatch):
    async def get_nodes():
        api.add_note("a note")
        return [{"name": "n1"}]

    monkeypatch.setattr(server_module, "k3s", _fake(get_nodes=get_nodes))
    async with Client(server_module.app) as client:
        result = await client.read_resource("k3s://cluster/nodes")
    body = json.loads(result.contents[0].text)
    assert body == {"items": [{"name": "n1"}], "notes": ["a note"]}


async def test_read_resource_template(server_module, monkeypatch):
    async def describe_pod(name, namespace):
        return {"name": name, "namespace": namespace}

    fake = _fake(describe_pod=describe_pod)
    monkeypatch.setattr(server_module, "k3s", fake)
    async with Client(server_module.app) as client:
        result = await client.read_resource("k3s://namespaces/web/pods/api-1")
    assert json.loads(result.contents[0].text) == {"name": "api-1", "namespace": "web"}


async def test_unknown_resource_is_an_error(server_module):
    async with Client(server_module.app) as client:
        with pytest.raises(MCPError, match="Unknown resource"):
            await client.read_resource("k3s://nope")


async def test_prompts(server_module):
    async with Client(server_module.app) as client:
        prompts = {p.name: p for p in (await client.list_prompts()).prompts}
        assert set(prompts) == {"diagnose_pod", "check_rollout", "namespace_changes"}
        assert [a.name for a in prompts["diagnose_pod"].arguments if a.required] == ["name"]
        result = await client.get_prompt("diagnose_pod", {"name": "api-1"})
        text = result.messages[0].content.text
        assert "pod api-1 in namespace default" in text and "describe_pod" in text
        result = await client.get_prompt("check_rollout", {"name": "web", "kind": "StatefulSet"})
        assert "StatefulSet web" in result.messages[0].content.text
        with pytest.raises(MCPError, match="needs name"):
            await client.get_prompt("diagnose_pod", {})


def test_prompts_only_name_tools_that_exist(server_module):
    import re
    names = {t.name for t in server_module.TOOLS}
    for name, (_, _, text) in resources.PROMPTS.items():
        mentioned = set(re.findall(r"\b([a-z]+(?:_[a-z]+)+)\b", text)) - {"wait_seconds", "previous"}
        assert mentioned <= names, (name, mentioned - names)
