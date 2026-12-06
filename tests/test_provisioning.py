"""Provisioning checks that run without machines: topology, records, destroy's guard rails."""

import json

import pytest

from k3s_mcp_server import provision
from k3s_mcp_server.provision import _topology

N = ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4"]


@pytest.mark.parametrize("servers, datastore, problem", [
    (0, "etcd", "between 1 and"),
    (5, "etcd", "between 1 and"),
    (2, "etcd", "odd number"),
    (3, "sqlite", "sqlite is single-server"),
    (1, "mysql", "etcd or sqlite"),
])
def test_topology_rejects(servers, datastore, problem):
    with pytest.raises(ValueError, match=problem):
        _topology(N, servers, datastore, None)


def test_topology_accepts():
    _topology(N, 1, "sqlite", None)
    _topology(N, 3, "etcd", "k3s.example.com")
    with pytest.raises(ValueError, match="Not a hostname"):
        _topology(N, 3, "etcd", "https://lb/")


async def test_destroy_without_a_record_asks_for_nodes(tmp_path):
    with pytest.raises(Exception, match="Pass its nodes"):
        await provision.destroy_cluster("old", str(tmp_path))


async def test_destroy_dry_run_changes_nothing(tmp_path, monkeypatch):
    (tmp_path / "lab.yaml").write_text("x")
    (tmp_path / "lab-admin.yaml").write_text("x")
    (tmp_path / "lab.cluster.json").write_text(json.dumps(
        {"servers": ["10.0.0.1"], "agents": ["10.0.0.2"], "ssh_user": "pi", "ssh_key": None}))
    seen = []

    class FakeSSH:
        def __init__(self, host, user, key):
            seen.append((host, user))
            self.host = host

        async def run(self, command, stdin=None, timeout=600):
            assert "uninstall.sh >/dev/null" not in command, "a dry run must not uninstall"
            role = "server" if self.host == "10.0.0.1" else "agent"
            return 0, f"found={role}\nhostname=h\n", ""

    monkeypatch.setattr(provision, "SSH", FakeSSH)
    out = await provision.destroy_cluster("lab", str(tmp_path))
    assert out["dry_run"] and len(out["would_delete_files"]) == 3
    assert [n["k3s"] for n in out["would_uninstall"]] == ["server", "agent"]
    assert seen == [("10.0.0.1", "pi"), ("10.0.0.2", "pi")]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["lab-admin.yaml", "lab.cluster.json", "lab.yaml"]


async def test_destroy_keeps_files_when_a_node_fails(tmp_path, monkeypatch):
    (tmp_path / "lab.yaml").write_text("x")
    (tmp_path / "lab.cluster.json").write_text(json.dumps(
        {"servers": ["10.0.0.1"], "agents": ["10.0.0.2"], "ssh_user": "ubuntu", "ssh_key": None}))

    class FakeSSH:
        def __init__(self, host, user, key):
            self.host = host

        async def run(self, command, stdin=None, timeout=600):
            if "uninstall.sh >/dev/null" in command:
                if self.host == "10.0.0.2":
                    return 255, "", "ssh: connect to host 10.0.0.2 port 22: No route to host"
                return 0, "uninstalled=server\n", ""
            return 0, "found=server\nhostname=h\n", ""

    monkeypatch.setattr(provision, "SSH", FakeSSH)
    out = await provision.destroy_cluster("lab", str(tmp_path), dry_run=False)
    assert out["deleted_files"] == [] and "failed" in out["status"]
    assert (tmp_path / "lab.cluster.json").exists()
