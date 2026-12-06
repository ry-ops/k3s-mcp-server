"""Service formatting across kubernetes-client versions (issue #22)."""

import os
import sys
import tempfile

import pytest
import yaml
from kubernetes import client

# server.py loads a kubeconfig on import; give it one that never gets dialled
_KUBECONFIG = {
    "apiVersion": "v1",
    "kind": "Config",
    "clusters": [{"name": "test", "cluster": {"server": "https://127.0.0.1:6443"}}],
    "users": [{"name": "test", "user": {"token": "unused"}}],
    "contexts": [{"name": "test", "context": {"cluster": "test", "user": "test"}}],
    "current-context": "test",
}


@pytest.fixture(scope="module")
def k3s():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "test.yaml")
        with open(path, "w") as f:
            yaml.safe_dump(_KUBECONFIG, f)
        os.environ["KUBECONFIG"] = path
        os.environ["K3S_KUBECONFIG_DIR"] = os.path.join(tmp, "clusters")
        sys.modules.pop("k3s_mcp_server.server", None)
        from k3s_mcp_server import server

        yield server.k3s


def _service(**spec):
    return client.V1Service(
        metadata=client.V1ObjectMeta(name="web", namespace="default"),
        spec=client.V1ServiceSpec(
            type="ClusterIP",
            cluster_ip="10.43.0.10",
            ports=[client.V1ServicePort(name="http", port=80, target_port=8080, protocol="TCP")],
            **spec,
        ),
    )


def _external_ips_kwarg():
    """The constructor argument for externalIPs in the installed client."""
    attrs = client.V1ServiceSpec.attribute_map
    return "external_ips" if "external_ips" in attrs else "external_i_ps"


def test_service_without_external_ips(k3s):
    info = k3s._format_service_info(_service())
    assert info["external_ips"] == []
    assert info["ports"][0]["target_port"] == "8080"


def test_service_with_external_ips(k3s):
    info = k3s._format_service_info(_service(**{_external_ips_kwarg(): ["192.0.2.10"]}))
    assert info["external_ips"] == ["192.0.2.10"]
