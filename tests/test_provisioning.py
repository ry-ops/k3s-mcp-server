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


# add_node / remove_node guard rails ---------------------------------------------

KUBECONFIG = """apiVersion: v1
kind: Config
clusters: [{name: c, cluster: {server: "https://10.0.0.1:6443"}}]
users: [{name: u, user: {token: t}}]
contexts: [{name: c, context: {cluster: c, user: u}}]
current-context: c
"""


def _cluster(tmp_path, **meta):
    record = {"servers": ["10.0.0.1"], "agents": ["10.0.0.2"], "ssh_user": "ubuntu", "ssh_key": None,
              "datastore": "etcd", "registration_address": None, **meta}
    (tmp_path / "lab.cluster.json").write_text(json.dumps(record))
    (tmp_path / "lab-admin.yaml").write_text(KUBECONFIG)
    return str(tmp_path)


async def _no_drain(*a):
    raise AssertionError("must not drain")


async def test_add_node_guards(tmp_path):
    d = _cluster(tmp_path)
    with pytest.raises(ValueError, match="already part"):
        await provision.add_node("lab", "10.0.0.2", d)
    with pytest.raises(ValueError, match="role must be"):
        await provision.add_node("lab", "10.0.0.9", d, role="master")
    d = _cluster(tmp_path, datastore="sqlite")
    with pytest.raises(ValueError, match="only agents can be added"):
        await provision.add_node("lab", "10.0.0.9", d, role="server")


async def test_day2_needs_a_record(tmp_path):
    with pytest.raises(Exception, match="has none"):
        await provision.add_node("lab", "10.0.0.9", str(tmp_path))


async def test_remove_node_guards(tmp_path):
    d = _cluster(tmp_path)
    with pytest.raises(ValueError, match="only server"):
        await provision.remove_node("lab", "10.0.0.1", d, drain=_no_drain, dry_run=False)
    with pytest.raises(ValueError, match="isn't in"):
        await provision.remove_node("lab", "10.0.0.9", d, drain=_no_drain)
    d = _cluster(tmp_path, servers=["10.0.0.1", "10.0.0.3", "10.0.0.4"])
    with pytest.raises(ValueError, match="cut them off"):
        await provision.remove_node("lab", "10.0.0.1", d, drain=_no_drain, dry_run=False)
    # A registration address that resolves to the server counts too
    d = _cluster(tmp_path, servers=["127.0.0.1", "10.0.0.3", "10.0.0.4"], registration_address="localhost")
    with pytest.raises(ValueError, match="cut them off"):
        await provision.remove_node("lab", "127.0.0.1", d, drain=_no_drain, dry_run=False)


def test_quorum_warning():
    assert provision._quorum_warning(1) is None
    assert provision._quorum_warning(3) is None
    assert "tolerate 0" in provision._quorum_warning(2)
    assert "tolerate 1" in provision._quorum_warning(4)


# etcd snapshots and certificates --------------------------------------------------

def test_cert_summary_skips_cas_and_finds_the_soonest():
    raw = json.dumps({"Certificates": [
        {"Filename": "a.crt", "Usages": ["ClientAuth"], "ExpiryTime": "2027-12-06T21:40:00Z", "Status": "OK"},
        {"Filename": "a.crt", "Usages": ["CertSign"], "ExpiryTime": "2026-01-01T00:00:00Z", "Status": "OK"},
        {"Filename": "b.crt", "Usages": ["ServerAuth"], "ExpiryTime": "2027-03-01T00:00:00Z", "Status": "WARNING"},
    ]})
    s = provision._cert_summary(raw)
    assert s == {"certificates": 2, "soonest_expiry": "2027-03-01T00:00:00Z", "soonest": "b.crt",
                 "not_ok": ["b.crt"]}


async def test_etcd_snapshot_guards(tmp_path):
    with pytest.raises(Exception, match="get_etcd_snapshots"):
        await provision.etcd_snapshot("lab", str(tmp_path))
    d = _cluster(tmp_path, datastore="sqlite")
    with pytest.raises(Exception, match="no etcd snapshots"):
        await provision.etcd_snapshot("lab", d)
    d = _cluster(tmp_path)
    with pytest.raises(ValueError, match="prefix"):
        await provision.etcd_snapshot("lab", d, action="save", prefix="x; rm -rf /")


# Upgrades -------------------------------------------------------------------------

def test_version_helpers():
    assert provision._minor("v1.37.3+k3s1") == (1, 37)
    assert provision._semver("v1.37.3+k3s2") > provision._semver("v1.37.3+k3s1") > provision._semver("v1.36.9+k3s1")
    assert provision._semver("v1.37.10+k3s1") > provision._semver("v1.37.9+k3s1")
    with pytest.raises(ValueError):
        provision._minor("latest")


async def test_resolve_version_keeps_exact_releases():
    assert await provision._resolve_version("v1.37.3+k3s1") == "v1.37.3+k3s1"
    with pytest.raises(ValueError):
        await provision._resolve_version("v1.37; reboot")


async def test_upgrade_needs_a_record(tmp_path):
    with pytest.raises(Exception, match="has none"):
        await provision.upgrade_cluster("lab", str(tmp_path), "stable", drain=_no_drain)
