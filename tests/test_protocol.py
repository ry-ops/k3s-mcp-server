"""The server over MCP itself, through the SDK's in-memory client."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from mcp.client import Client

from k3s_mcp_server import api


@pytest.fixture
def server(server_module):
    return server_module


async def test_lists_tools_with_annotations(server):
    async with Client(server.app) as client:
        tools = (await client.list_tools()).tools
    names = {t.name for t in tools}
    assert {"get_pods", "drain_node", "list_clusters"} <= names
    pods = next(t for t in tools if t.name == "get_pods")
    assert pods.annotations.read_only_hint is True
    assert pods.input_schema["type"] == "object"


async def test_bad_arguments_are_a_tool_error(server):
    async with Client(server.app) as client:
        result = await client.call_tool("scale_deployment", {"name": "web"})
    assert result.is_error
    assert "Input validation error" in result.content[0].text
    assert "replicas" in result.content[0].text


async def test_tool_failures_are_tool_errors_not_protocol_errors(server):
    # The fake kubeconfig points at a port nothing listens on
    async with Client(server.app) as client:
        result = await client.call_tool("use_cluster", {"name": "no-such-cluster"})
    assert result.is_error
    assert result.content[0].text.startswith("Error executing use_cluster")


async def test_successful_call_returns_text_and_structured_data(server):
    async with Client(server.app) as client:
        result = await client.call_tool("list_clusters", {})
    assert not result.is_error
    assert '"clusters"' in result.content[0].text
    assert "clusters" in result.structured_content


async def test_output_schemas(server):
    async with Client(server.app) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert tools["get_logs"].output_schema is None
    assert tools["execute_command"].output_schema is None
    pods = tools["get_pods"].output_schema
    assert pods["required"] == ["items"] and "status" in pods["properties"]["items"]["items"]["properties"]
    assert tools["get_quotas"].output_schema["type"] == "object"


def test_structured_wraps_lists_and_adds_notes():
    from k3s_mcp_server.schemas import structured
    assert structured([{"a": 1}], []) == {"items": [{"a": 1}]}
    assert structured({"a": 1}, ["cut"]) == {"a": 1, "notes": ["cut"]}
    assert structured("odd", []) == {"text": "odd"}


async def test_instructions_reach_the_client(server):
    async with Client(server.app) as client:
        assert "K3s" in (client.instructions or "")


async def test_progress_reaches_the_client(server, monkeypatch):
    async def get_nodes():
        api.report_progress(1, 2, "halfway")
        api.report_progress(2, 2, "done")
        return []

    fake = NS(get_nodes=AsyncMock(side_effect=get_nodes), multi_cluster=lambda: False,
              cluster_name="test", load_error=None)
    monkeypatch.setattr(server, "k3s", fake)
    seen = []

    async def on_progress(progress, total, message):
        seen.append((progress, total, message))

    async with Client(server.app) as client:
        result = await client.call_tool("get_nodes", {}, progress_callback=on_progress)
    assert not result.is_error
    assert seen == [(1, 2, "halfway"), (2, 2, "done")]


def test_report_progress_outside_a_call_is_a_no_op():
    api.report_progress(1, 2, "nobody listening")
