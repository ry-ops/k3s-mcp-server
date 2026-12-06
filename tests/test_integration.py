"""
Smoke test against a real cluster. Skipped unless K3S_MCP_TEST_KUBECONFIG names a
kubeconfig, for example a throwaway K3s:

    docker run -d --privileged --name k3s -p 16443:6443 rancher/k3s server --cluster-init
    docker exec k3s cat /etc/rancher/k3s/k3s.yaml | sed s/6443/16443/ > /tmp/k3s.yaml
    K3S_MCP_TEST_KUBECONFIG=/tmp/k3s.yaml uv run pytest tests/test_integration.py

Calls every read-only tool that needs no arguments and checks it succeeds.
"""

import importlib
import os
import sys

import pytest
from jsonschema import Draft202012Validator

KUBECONFIG = os.getenv("K3S_MCP_TEST_KUBECONFIG")
pytestmark = pytest.mark.skipif(not KUBECONFIG, reason="K3S_MCP_TEST_KUBECONFIG not set")

# Need arguments, or an optional controller
SKIP = {"cluster_status", "get_logs", "get_upgrade_plans", "list_distributions", "plan_cluster"}


@pytest.fixture(scope="module")
def live():
    os.environ["KUBECONFIG"] = KUBECONFIG
    sys.modules.pop("k3s_mcp_server.server", None)
    # import_module, not "from k3s_mcp_server import server", which would hand back
    # the copy an earlier test imported with another kubeconfig
    server = importlib.import_module("k3s_mcp_server.server")

    yield server
    sys.modules.pop("k3s_mcp_server.server", None)


async def test_every_argument_free_read_tool_succeeds(live):
    failures = {}
    for tool in live.TOOLS:
        required = tool.input_schema.get("required")
        if tool.name not in live.READ_TOOLS or required or tool.name in SKIP:
            continue
        try:
            _, data = await live._execute(tool.name, {})
        except Exception as e:  # collect them all
            failures[tool.name] = str(e)
            continue
        # The structured result must match the schema the tool declares
        for problem in Draft202012Validator(tool.output_schema).iter_errors(data):
            failures[tool.name] = f"output schema: {problem.message} at {list(problem.absolute_path)}"
    assert not failures


async def test_get_resource_by_name_defaults_the_namespace(live):
    # The kubernetes Service lives in default; no namespace given
    out = await live.call_tool("get_resource", {"kind": "service", "name": "kubernetes"})
    assert '"name": "kubernetes"' in out[0].text


async def test_explain_and_can_i(live):
    out = await live.call_tool("explain", {"kind": "deploy", "field": "spec.replicas"})
    assert '"type": "integer"' in out[0].text
    out = await live.call_tool("can_i", {"verb": "list", "resource": "pods"})
    assert '"allowed"' in out[0].text
