"""The server over MCP itself, through the SDK's in-memory client."""

import pytest
from mcp.client import Client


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


async def test_successful_call_returns_text(server, monkeypatch):
    async with Client(server.app) as client:
        result = await client.call_tool("list_clusters", {})
    assert not result.is_error
    assert '"clusters"' in result.content[0].text


async def test_instructions_reach_the_client(server):
    async with Client(server.app) as client:
        assert "K3s" in (client.instructions or "")
