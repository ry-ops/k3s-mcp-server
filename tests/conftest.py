"""Shared fixtures: import the server against a kubeconfig that is never dialled."""

import importlib
import os
import sys
import tempfile

import pytest
import yaml

_KUBECONFIG = {
    "apiVersion": "v1",
    "kind": "Config",
    "clusters": [{"name": "test", "cluster": {"server": "https://127.0.0.1:6443"}}],
    "users": [{"name": "test", "user": {"token": "unused"}}],
    "contexts": [{"name": "test", "context": {"cluster": "test", "user": "test"}}],
    "current-context": "test",
}


@pytest.fixture(scope="session")
def server_module():
    """The server module, imported with a throwaway kubeconfig."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "test.yaml")
        with open(path, "w") as f:
            yaml.safe_dump(_KUBECONFIG, f)
        os.environ["KUBECONFIG"] = path
        os.environ["K3S_KUBECONFIG_DIR"] = os.path.join(tmp, "clusters")
        sys.modules.pop("k3s_mcp_server.server", None)
        yield importlib.import_module("k3s_mcp_server.server")
