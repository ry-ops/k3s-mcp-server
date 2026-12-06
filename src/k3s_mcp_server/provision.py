"""
Build clusters over SSH and hand them to k3s-mcp-server.

Phase 1 of the cluster provisioning design: a K3s provider. The first node
becomes a control-plane server (the first `servers` nodes, for a highly
available control plane on embedded etcd), the rest join as agents.

Each cluster built here gets <dir>/<name>.cluster.json: its hosts and their
roles, the SSH user and key path, and the version. It holds no secrets; the
tools that change an existing cluster (destroy_cluster, and later ones) read it.

Secrets never leave this module in a result:
- The join token is generated here and written to each node through stdin
  into /etc/rancher/k3s/config.yaml (mode 600), never on a command line.
- The admin kubeconfig is written to <dir>/<name>-admin.yaml (mode 600),
  which use_cluster never offers.
- The scoped kubeconfig for the k3s-mcp service account is written to
  <dir>/<name>.yaml (mode 600); results carry paths and a CA fingerprint only.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import ssl
import urllib.request
from datetime import datetime, timezone
from typing import Any

import yaml
from kubernetes import client, config
from kubernetes.client.rest import ApiException

from k3s_mcp_server.api import apply_request_timeout, report_progress

NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$")
K3S_CHANNELS_URL = "https://update.k3s.io/v1-release/channels"
SERVICE_ACCOUNT = "k3s-mcp"

# What every provider reports; phase 1 implements K3s only.
DISTRIBUTIONS = [
    {"name": "k3s", "status": "available", "transport": "SSH",
     "min_server": {"cpus": 2, "memory_mb": 2048}, "min_agent": {"cpus": 1, "memory_mb": 1024}},
    {"name": "rke2", "status": "planned (phase 2)", "transport": "SSH"},
    {"name": "kubeadm", "status": "planned (phase 2)", "transport": "SSH"},
    {"name": "talos", "status": "planned (phase 3)", "transport": "Talos API"},
]


# SSH -------------------------------------------------------------------------

class SSH:
    """Run commands on one node with the system ssh client (keys, agent and known_hosts as usual)."""

    def __init__(self, host: str, user: str, key: str | None = None):
        self.host, self.user, self.key = host, user, key

    def _argv(self, command: str) -> list[str]:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                "-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=15"]
        if self.key:
            argv += ["-i", os.path.expanduser(self.key)]
        return argv + [f"{self.user}@{self.host}", command]

    async def run(self, command: str, stdin: bytes | None = None, timeout: float = 600) -> tuple:
        proc = await asyncio.create_subprocess_exec(
            *self._argv(command), stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise Exception(f"{self.host}: timed out after {timeout:.0f}s") from None
        return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")

    async def check(self, command: str, what: str, stdin: bytes | None = None, timeout: float = 600) -> str:
        """Run a command that must succeed; on failure report only the tail of stderr."""
        rc, out, err = await self.run(command, stdin, timeout)
        if rc != 0:
            tail = " | ".join(line for line in err.strip().splitlines()[-3:] if line)
            raise Exception(f"{self.host}: {what} failed (exit {rc}): {tail or 'no output'}")
        return out


# Versions --------------------------------------------------------------------

def _k3s_channels() -> dict[str, Any]:
    """K3s release channels: stable, latest and the newest three minors."""
    try:
        with urllib.request.urlopen(K3S_CHANNELS_URL, timeout=10) as resp:
            data = json.load(resp)
    except Exception as e:  # network trouble shouldn't break the listing
        return {"default": "stable", "error": f"Couldn't read {K3S_CHANNELS_URL}: {e}"}
    channels = {c["name"]: c.get("latest") for c in data.get("data", [])}
    minors = sorted((n for n in channels if re.fullmatch(r"v1\.\d+", n)),
                    key=lambda n: int(n.split(".")[1]), reverse=True)[:3]
    return {"default": "stable", "stable": channels.get("stable"), "latest": channels.get("latest"),
            "supported_minors": [{"channel": m, "version": channels[m]} for m in minors]}


def _install_env(version: str) -> str:
    """INSTALL_K3S_* for a channel ('stable', 'v1.34') or an exact version ('v1.34.1+k3s1')."""
    if not re.fullmatch(r"[a-z0-9.+-]+", version):
        raise ValueError(f"Not a K3s version or channel: {version!r}")
    if re.fullmatch(r"v\d+\.\d+\.\d+\+k3s\d+", version):
        return f"INSTALL_K3S_VERSION={version}"
    return f"INSTALL_K3S_CHANNEL={version}"


async def list_distributions() -> dict[str, Any]:
    k3s = dict(DISTRIBUTIONS[0])
    k3s["versions"] = await asyncio.to_thread(_k3s_channels)
    return {"distributions": [k3s] + DISTRIBUTIONS[1:]}


# Plan ------------------------------------------------------------------------

PROBE = ("echo arch=$(uname -m); echo cpus=$(nproc); "
         "echo mem_mb=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo); "
         "echo os=$(. /etc/os-release && echo $ID-$VERSION_ID); "
         "echo hostname=$(hostname); "
         "echo sudo=$(sudo -n true 2>/dev/null && echo yes || echo no); "
         "echo curl=$(command -v curl >/dev/null && echo yes || echo no); "
         "echo k3s=$(test -e /usr/local/bin/k3s && echo yes || echo no); "
         "echo internet=$(curl -sfI -m 8 https://get.k3s.io >/dev/null && echo yes || echo no)")


async def _probe(host: str, role: str, ssh_user: str, ssh_key: str | None) -> dict[str, Any]:
    """Check one machine over SSH: reachable, sudo, curl, internet, no K3s yet, size."""
    entry: dict[str, Any] = {"host": host, "role": role, "blockers": [], "warnings": []}
    rc, out, err = await SSH(host, ssh_user, ssh_key).run(PROBE, timeout=60)
    if rc != 0:
        entry["blockers"].append(f"SSH as {ssh_user} failed: {err.strip().splitlines()[-1] if err.strip() else f'exit {rc}'}")
        return entry
    facts = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    entry.update({k: facts.get(k) for k in ("hostname", "os", "arch", "cpus", "mem_mb")})
    need = DISTRIBUTIONS[0]["min_server" if role == "server" else "min_agent"]
    if facts.get("sudo") != "yes":
        entry["blockers"].append(f"{ssh_user} can't run sudo without a password")
    if facts.get("k3s") == "yes":
        entry["blockers"].append("K3s is already installed here")
    if facts.get("curl") != "yes":
        entry["blockers"].append("curl is missing; the K3s installer needs it")
    if facts.get("internet") != "yes":
        entry["blockers"].append("Can't reach https://get.k3s.io to download K3s")
    if int(facts.get("cpus") or 0) < need["cpus"]:
        entry["warnings"].append(f"{facts.get('cpus')} CPUs; K3s recommends {need['cpus']} for a {role}")
    if int(facts.get("mem_mb") or 0) < need["memory_mb"]:
        entry["warnings"].append(f"{facts.get('mem_mb')} MB RAM; K3s recommends {need['memory_mb']} for a {role}")
    return entry


def _validate(name: str, distribution: str, hosts: list[str], kubeconfig_dir: str) -> None:
    if not NAME_RE.fullmatch(name or ""):
        raise ValueError("name must be 1-40 lowercase letters, digits or '-', not starting or ending with '-'")
    if name.endswith("-admin"):
        raise ValueError("name can't end in '-admin': that suffix marks admin kubeconfigs")
    if distribution != "k3s":
        raise ValueError(f"{distribution!r} isn't available yet; list_distributions shows what is")
    if not hosts:
        raise ValueError("nodes must list at least one host")
    if len(set(hosts)) != len(hosts):
        raise ValueError("nodes must be unique")
    for path in (_paths(kubeconfig_dir, name).values()):
        if os.path.exists(path):
            raise ValueError(f"{path} already exists; pick another name or remove the old cluster's files")


def _paths(kubeconfig_dir: str, name: str) -> dict[str, str]:
    return {"kubeconfig": os.path.join(kubeconfig_dir, f"{name}.yaml"),
            "admin_kubeconfig": os.path.join(kubeconfig_dir, f"{name}-admin.yaml"),
            "metadata": os.path.join(kubeconfig_dir, f"{name}.cluster.json")}


HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.:-]{0,251}[A-Za-z0-9])?$")


def _topology(nodes: list[str], servers: int, datastore: str, registration_address: str | None) -> None:
    """Check the control-plane shape before touching any node."""
    if datastore not in ("etcd", "sqlite"):
        raise ValueError("datastore must be etcd or sqlite")
    if not isinstance(servers, int) or servers < 1 or servers > len(nodes):
        raise ValueError(f"servers must be between 1 and the number of nodes ({len(nodes)})")
    if servers > 1 and servers % 2 == 0:
        raise ValueError("Use an odd number of servers (1, 3, 5): etcd needs a majority to stay up, "
                         f"so {servers} servers tolerate no more failures than {servers - 1}")
    if servers > 1 and datastore == "sqlite":
        raise ValueError("Several servers need the embedded etcd datastore; sqlite is single-server only")
    if registration_address is not None and not HOST_RE.fullmatch(registration_address):
        raise ValueError(f"Not a hostname or IP: {registration_address!r}")


def load_metadata(kubeconfig_dir: str, name: str) -> dict[str, Any] | None:
    """What create_cluster recorded about a cluster, or None for clusters built elsewhere."""
    if not NAME_RE.fullmatch(name or ""):
        raise ValueError(f"Not a cluster name: {name!r}")
    path = _paths(kubeconfig_dir, name)["metadata"]
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def _write_metadata(path: str, data: dict[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)


async def plan_cluster(name: str, nodes: list[str], kubeconfig_dir: str, distribution: str = "k3s",
                       version: str = "stable", ssh_user: str = "ubuntu",
                       ssh_key: str | None = None, servers: int = 1, datastore: str = "etcd",
                       registration_address: str | None = None) -> dict[str, Any]:
    """Check every node and list what create_cluster would do. Changes nothing."""
    _validate(name, distribution, nodes, kubeconfig_dir)
    _topology(nodes, servers, datastore, registration_address)
    _install_env(version)

    checks = await asyncio.gather(*(_probe(h, "server" if i < servers else "agent", ssh_user, ssh_key)
                                    for i, h in enumerate(nodes)))
    hostnames = [c.get("hostname") for c in checks if c.get("hostname")]
    dupes = sorted({h for h in hostnames if hostnames.count(h) > 1})
    blockers = [f"{c['host']}: {b}" for c in checks for b in c["blockers"]]
    if dupes:
        blockers.append(f"Duplicate hostnames {', '.join(dupes)}: Kubernetes node names must be unique")
    paths = _paths(kubeconfig_dir, name)
    endpoint = registration_address or nodes[0]
    agents = len(nodes) - servers
    first = (f"Install the K3s server on {nodes[0]} ({_install_env(version)}) with a generated join token"
             + (", starting embedded etcd (cluster-init)" if datastore == "etcd" else ", on sqlite"))
    steps = [first]
    if servers > 1:
        steps.append(f"Join {servers - 1} more server(s) one at a time ({', '.join(nodes[1:servers])}), "
                     f"for a {servers}-member etcd that survives {(servers - 1) // 2} server failure(s)")
    steps += [
        f"Join {agents} agent(s) to https://{endpoint}:6443" if agents else "No agents to join",
        "Wait until every node is Ready and CoreDNS is available",
        f"Write the admin kubeconfig to {paths['admin_kubeconfig']} (mode 600; never offered by use_cluster)",
        "Create the k3s-mcp service account (view + node reads cluster-wide, edit in the chosen namespaces)",
        f"Write its scoped kubeconfig to {paths['kubeconfig']} (mode 600) for use_cluster, "
        f"and the cluster's hosts to {paths['metadata']}",
    ]
    warnings = []
    if servers > 1 and not registration_address:
        warnings.append(f"No registration_address: agents and kubeconfigs use {nodes[0]}, so if that server "
                        "is down, kubectl and new joins fail even though the cluster keeps running. Put a "
                        "DNS name or load balancer in front of the servers and pass it as registration_address.")
    return {
        "name": name,
        "distribution": distribution,
        "version": version,
        "servers": servers,
        "datastore": datastore,
        "api_server": f"https://{endpoint}:6443",
        "ready": not blockers,
        "blockers": blockers,
        "warnings": warnings,
        "nodes": checks,
        "steps": steps,
    }


# Create ----------------------------------------------------------------------

def _write_private(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        yaml.safe_dump(data, f, sort_keys=False)


def _fingerprint(ca_b64: str) -> str:
    der = ssl.PEM_cert_to_DER_cert(base64.b64decode(ca_b64).decode())
    digest = hashlib.sha256(der).hexdigest().upper()
    return "SHA256:" + ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def _rbac_objects(edit_namespaces: list[str]) -> list[dict[str, Any]]:
    """The objects in deploy/rbac.yaml, with edit bound in each chosen namespace."""
    sa = {"kind": "ServiceAccount", "name": SERVICE_ACCOUNT, "namespace": SERVICE_ACCOUNT}
    objs: list[dict[str, Any]] = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": SERVICE_ACCOUNT}},
        {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": SERVICE_ACCOUNT, "namespace": SERVICE_ACCOUNT}},
        {"apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/service-account-token",
         "metadata": {"name": f"{SERVICE_ACCOUNT}-token", "namespace": SERVICE_ACCOUNT,
                      "annotations": {"kubernetes.io/service-account.name": SERVICE_ACCOUNT}}},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole",
         "metadata": {"name": f"{SERVICE_ACCOUNT}-node-reader"},
         "rules": [{"apiGroups": [""], "resources": ["nodes"], "verbs": ["get", "list", "watch"]}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding",
         "metadata": {"name": f"{SERVICE_ACCOUNT}-view"},
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "view"}, "subjects": [sa]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding",
         "metadata": {"name": f"{SERVICE_ACCOUNT}-node-reader"},
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                     "name": f"{SERVICE_ACCOUNT}-node-reader"}, "subjects": [sa]},
    ]
    for ns in edit_namespaces:
        objs.append({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}})
        objs.append({"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
                     "metadata": {"name": f"{SERVICE_ACCOUNT}-edit", "namespace": ns},
                     "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "edit"},
                     "subjects": [sa]})
    return objs


async def _wait_ready(api: client.ApiClient, expected: int, timeout: float = 600) -> list[dict[str, Any]]:
    core, apps = client.CoreV1Api(api), client.AppsV1Api(api)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        nodes = []
        try:
            for n in (await asyncio.to_thread(core.list_node)).items:
                ready = next((c.status for c in n.status.conditions or [] if c.type == "Ready"), "Unknown")
                ip = next((a.address for a in n.status.addresses or [] if a.type == "InternalIP"), None)
                nodes.append({"name": n.metadata.name, "ip": ip, "ready": ready == "True",
                              "version": n.status.node_info.kubelet_version,
                              "control_plane": "node-role.kubernetes.io/control-plane" in (n.metadata.labels or {})})
            dns = await asyncio.to_thread(apps.read_namespaced_deployment, "coredns", "kube-system")
            dns_ok = (dns.status.available_replicas or 0) >= 1
        except ApiException:
            dns_ok = False
        if len(nodes) >= expected and all(n["ready"] for n in nodes) and dns_ok:
            return nodes
        if loop.time() > deadline:
            raise Exception(f"Cluster not ready after {timeout:.0f}s: "
                            f"{sum(n['ready'] for n in nodes)}/{expected} nodes Ready, CoreDNS available: {dns_ok}")
        await asyncio.sleep(5)


async def create_cluster(name: str, nodes: list[str], kubeconfig_dir: str, distribution: str = "k3s",
                         version: str = "stable", ssh_user: str = "ubuntu", ssh_key: str | None = None,
                         edit_namespaces: list[str] | None = None, servers: int = 1, datastore: str = "etcd",
                         registration_address: str | None = None) -> dict[str, Any]:
    """Build the cluster, then write its admin and scoped kubeconfigs. Returns paths, never secrets."""
    steps = 6
    report_progress(0, steps, f"Checking {len(nodes)} node(s) over SSH")
    plan = await plan_cluster(name, nodes, kubeconfig_dir, distribution, version, ssh_user, ssh_key,
                              servers, datastore, registration_address)
    if not plan["ready"]:
        raise Exception("plan_cluster found blockers: " + "; ".join(plan["blockers"]))
    edit_namespaces = edit_namespaces or ["default"]
    for ns in edit_namespaces:
        if not NAME_RE.fullmatch(ns):
            raise ValueError(f"Not a namespace name: {ns!r}")

    server_ips, agents = nodes[:servers], nodes[servers:]
    server_ip = server_ips[0]
    endpoint = registration_address or server_ip
    token = secrets.token_hex(32)
    install = f"curl -sfL https://get.k3s.io | sudo env {_install_env(version)} sh -s - "
    write_config = "sudo install -D -m 600 /dev/stdin /etc/rancher/k3s/config.yaml"
    wait_kubeconfig = "sudo timeout 180 sh -c 'until [ -s /etc/rancher/k3s/k3s.yaml ]; do sleep 2; done'"

    # Every server's certificate names every server and the registration address
    base_cfg = {"token": token, "write-kubeconfig-mode": "0600",
                "tls-san": [*server_ips, *([registration_address] if registration_address else [])]}
    server = SSH(server_ip, ssh_user, ssh_key)
    server_cfg = {**base_cfg, **({"cluster-init": True} if datastore == "etcd" else {})}
    report_progress(1, steps, f"Installing the K3s server on {server_ip}")
    await server.check(write_config, "writing the server config", stdin=yaml.safe_dump(server_cfg).encode())
    await server.check(install + "server", "installing the K3s server", timeout=900)
    await server.check(wait_kubeconfig, "waiting for the server's kubeconfig", timeout=200)

    # More servers join the first directly, one at a time: etcd adds members one by one,
    # and a registration address (say, a load balancer) may not route anywhere yet
    for i, host in enumerate(server_ips[1:], start=2):
        report_progress(1, steps, f"Joining server {i} of {servers} ({host})")
        node = SSH(host, ssh_user, ssh_key)
        cfg = {**base_cfg, "server": f"https://{server_ip}:6443"}
        await node.check(write_config, "writing the server config", stdin=yaml.safe_dump(cfg).encode())
        await node.check(install + "server", "joining the K3s server", timeout=900)
        await node.check(wait_kubeconfig, "waiting for the server's kubeconfig", timeout=200)

    agent_cfg = yaml.safe_dump({"server": f"https://{endpoint}:6443", "token": token}).encode()

    async def join(host: str) -> None:
        node = SSH(host, ssh_user, ssh_key)
        await node.check(write_config, "writing the agent config", stdin=agent_cfg)
        await node.check(install + "agent", "installing the K3s agent", timeout=900)

    if agents:
        report_progress(2, steps, f"Joining {len(agents)} agent(s)")
    await asyncio.gather(*(join(h) for h in agents))

    # Admin kubeconfig: read over SSH, point it at the node, write it to disk only
    admin = yaml.safe_load(await server.check("sudo cat /etc/rancher/k3s/k3s.yaml", "reading the admin kubeconfig"))
    admin["clusters"][0]["name"] = name
    admin["clusters"][0]["cluster"]["server"] = f"https://{endpoint}:6443"
    admin["users"][0]["name"] = f"{name}-admin"
    admin["contexts"][0] = {"name": f"{name}-admin", "context": {"cluster": name, "user": f"{name}-admin"}}
    admin["current-context"] = f"{name}-admin"
    ca = admin["clusters"][0]["cluster"]["certificate-authority-data"]
    paths = _paths(kubeconfig_dir, name)
    _write_private(paths["admin_kubeconfig"], admin)

    api = apply_request_timeout(config.new_client_from_config_dict(admin))
    report_progress(3, steps, f"Waiting for {len(nodes)} node(s) to be Ready")
    ready_nodes = await _wait_ready(api, expected=len(nodes))
    report_progress(4, steps, "Creating the k3s-mcp service account and its RBAC")

    # The MCP's own identity, as in deploy/rbac.yaml
    from kubernetes.dynamic import DynamicClient
    dyn = DynamicClient(api)
    for obj in _rbac_objects(edit_namespaces):
        res = dyn.resources.get(api_version=obj["apiVersion"], kind=obj["kind"])
        await asyncio.to_thread(res.server_side_apply, body=obj, name=obj["metadata"]["name"],
                                namespace=obj["metadata"].get("namespace"), field_manager="k3s-mcp-server")

    report_progress(5, steps, "Writing the kubeconfigs")
    core = client.CoreV1Api(api)
    sa_token = None
    for _ in range(30):
        secret = await asyncio.to_thread(core.read_namespaced_secret, f"{SERVICE_ACCOUNT}-token", SERVICE_ACCOUNT)
        if (secret.data or {}).get("token"):
            sa_token = base64.b64decode(secret.data["token"]).decode()
            break
        await asyncio.sleep(1)
    if not sa_token:
        raise Exception("The k3s-mcp service account token was never issued")

    _write_private(paths["kubeconfig"], {
        "apiVersion": "v1", "kind": "Config",
        "clusters": [{"name": name, "cluster": {"server": f"https://{endpoint}:6443",
                                                "certificate-authority-data": ca}}],
        "users": [{"name": SERVICE_ACCOUNT, "user": {"token": sa_token}}],
        "contexts": [{"name": name, "context": {"cluster": name, "user": SERVICE_ACCOUNT,
                                                "namespace": edit_namespaces[0]}}],
        "current-context": name,
    })

    _write_metadata(paths["metadata"], {
        "name": name, "distribution": distribution, "version": version, "datastore": datastore,
        "servers": server_ips, "agents": agents, "registration_address": registration_address,
        "api_server": f"https://{endpoint}:6443", "ssh_user": ssh_user, "ssh_key": ssh_key,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })

    return {
        "name": name,
        "distribution": distribution,
        "api_server": f"https://{endpoint}:6443",
        "servers": len(server_ips),
        "datastore": datastore,
        "nodes": ready_nodes,
        "kubeconfig": paths["kubeconfig"],
        "admin_kubeconfig": paths["admin_kubeconfig"],
        "metadata": paths["metadata"],
        "ca_fingerprint": _fingerprint(ca),
        "edit_namespaces": edit_namespaces,
        "next": f"use_cluster with name {name!r} to manage it with the scoped identity",
    }


# Status ----------------------------------------------------------------------

async def cluster_status(name: str, kubeconfig_dir: str) -> dict[str, Any]:
    """Nodes, versions and Ready state of a cluster in the folder, without switching to it."""
    path = _paths(kubeconfig_dir, name)["kubeconfig"]
    if not NAME_RE.fullmatch(name or "") or not os.path.exists(path):
        raise Exception(f"No cluster named {name!r} in {kubeconfig_dir}")
    api = apply_request_timeout(config.new_client_from_config(config_file=path))
    try:
        items = (await asyncio.to_thread(client.CoreV1Api(api).list_node)).items
        version = (await asyncio.to_thread(client.VersionApi(api).get_code)).git_version
    except Exception as e:
        raise Exception(f"Couldn't reach {name}: {e}") from e
    nodes = [{
        "name": n.metadata.name,
        "ready": next((c.status == "True" for c in n.status.conditions or [] if c.type == "Ready"), False),
        "ip": next((a.address for a in n.status.addresses or [] if a.type == "InternalIP"), None),
        "version": n.status.node_info.kubelet_version,
        "control_plane": "node-role.kubernetes.io/control-plane" in (n.metadata.labels or {}),
    } for n in items]
    meta = load_metadata(kubeconfig_dir, name)
    out = {"name": name, "version": version, "ready": f"{sum(n['ready'] for n in nodes)}/{len(nodes)}",
           "nodes": nodes}
    if meta:
        out["built_by_create_cluster"] = {k: meta.get(k) for k in (
            "servers", "agents", "datastore", "registration_address", "ssh_user", "created")}
    return out


# Day 2: nodes -----------------------------------------------------------------

def _existing(name: str, kubeconfig_dir: str, what: str) -> tuple[dict, dict, Any]:
    """A cluster's record, paths and an admin API client, for tools that change it."""
    meta = load_metadata(kubeconfig_dir, name)
    paths = _paths(kubeconfig_dir, name)
    if not meta:
        raise Exception(f"{what} works on clusters create_cluster built, which have a record at "
                        f"{paths['metadata']}; {name!r} has none")
    if not os.path.exists(paths["admin_kubeconfig"]):
        raise Exception(f"{what} needs the admin kubeconfig {paths['admin_kubeconfig']}, which is missing")
    api = apply_request_timeout(config.new_client_from_config(config_file=paths["admin_kubeconfig"]))
    return meta, paths, api


def _endpoint(meta: dict) -> str:
    """Where agents and kubeconfigs reach the API server."""
    return meta.get("registration_address") or meta["servers"][0]


async def _server_token(meta: dict) -> tuple[str, str]:
    """The cluster's join token, read from the first server that answers; never returned to callers."""
    for host in meta["servers"]:
        rc, out, _ = await SSH(host, meta["ssh_user"], meta.get("ssh_key")).run(
            "sudo cat /var/lib/rancher/k3s/server/token", timeout=60)
        if rc == 0 and out.strip():
            return out.strip(), host
    raise Exception("Couldn't read the join token from any server over SSH")


async def _node_by_host(api, host: str, hostname: str | None = None):
    """The Node whose InternalIP is host (or whose name is hostname), or None."""
    for n in (await asyncio.to_thread(client.CoreV1Api(api).list_node)).items:
        ips = {a.address for a in n.status.addresses or [] if a.type in ("InternalIP", "Hostname")}
        if host in ips or n.metadata.name in (host, hostname):
            return n
    return None


async def _resolves_to(address: str, host: str) -> bool:
    """Whether address is host, or a name that resolves to it (from this machine)."""
    if address == host:
        return True
    loop = asyncio.get_running_loop()
    try:
        a = {i[4][0] for i in await loop.getaddrinfo(address, 6443)}
        b = {i[4][0] for i in await loop.getaddrinfo(host, 22)}
    except OSError:
        return False
    return bool(a & b)


def _quorum_warning(servers: int) -> str | None:
    if servers > 1 and servers % 2 == 0:
        return (f"{servers} servers tolerate {(servers - 1) // 2} failure(s), no more than {servers - 1} "
                "would; use an odd number")
    return None


async def add_node(name: str, host: str, kubeconfig_dir: str, role: str = "agent",
                   dry_run: bool = False) -> dict[str, Any]:
    """Join a machine to a cluster create_cluster built, as an agent or a server."""
    if role not in ("agent", "server"):
        raise ValueError("role must be agent or server")
    meta, paths, api = _existing(name, kubeconfig_dir, "add_node")
    if host in meta["servers"] + meta["agents"]:
        raise ValueError(f"{host} is already part of {name}")
    if role == "server" and meta.get("datastore") != "etcd":
        raise ValueError(f"{name} runs on sqlite, which has one server; only agents can be added")
    version = (await asyncio.to_thread(client.VersionApi(api).get_code)).git_version
    check = await _probe(host, role, meta["ssh_user"], meta.get("ssh_key"))
    existing = await _node_by_host(api, host, check.get("hostname"))
    if existing is not None:
        check["blockers"].append(f"The cluster already has a node named {existing.metadata.name} at this "
                                 "address or hostname")
    servers_after = len(meta["servers"]) + (role == "server")
    warning = _quorum_warning(servers_after) if role == "server" else None
    join = f"https://{meta['servers'][0] if role == 'server' else _endpoint(meta)}:6443"
    plan = {"name": name, "host": host, "role": role, "version": version, "join": join,
            "blockers": check["blockers"], "warnings": check["warnings"] + ([warning] if warning else []),
            "hostname": check.get("hostname")}
    if dry_run:
        return {**plan, "dry_run": True,
                "steps": ["Read the join token from a server over SSH (never returned)",
                          f"Install K3s {version} as {role} on {host}, joining {join}",
                          "Wait until the node is Ready", f"Add {host} to {paths['metadata']}"]}
    if check["blockers"]:
        raise Exception(f"{host} isn't ready: " + "; ".join(check["blockers"]))

    token, token_from = await _server_token(meta)
    node = SSH(host, meta["ssh_user"], meta.get("ssh_key"))
    if role == "server":
        cfg = {"token": token, "server": f"https://{token_from}:6443", "write-kubeconfig-mode": "0600",
               "tls-san": [*meta["servers"], host,
                           *([meta["registration_address"]] if meta.get("registration_address") else [])]}
    else:
        cfg = {"token": token, "server": f"https://{_endpoint(meta)}:6443"}
    report_progress(1, 3, f"Installing K3s {version} as {role} on {host}")
    await node.check("sudo install -D -m 600 /dev/stdin /etc/rancher/k3s/config.yaml",
                     f"writing the {role} config", stdin=yaml.safe_dump(cfg).encode())
    await node.check(f"curl -sfL https://get.k3s.io | sudo env {_install_env(version)} sh -s - {role}",
                     f"installing the K3s {role}", timeout=900)

    report_progress(2, 3, f"Waiting for {host} to be Ready")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 300
    while True:
        n = await _node_by_host(api, host, check.get("hostname"))
        ready = n is not None and any(c.type == "Ready" and c.status == "True" for c in n.status.conditions or [])
        if ready:
            break
        if loop.time() > deadline:
            raise Exception(f"{host} installed K3s but isn't Ready after 300s; check it with cluster_status")
        await asyncio.sleep(5)
    meta["servers" if role == "server" else "agents"].append(host)
    _write_metadata(paths["metadata"], meta)
    return {**plan, "dry_run": False, "node": n.metadata.name, "servers": len(meta["servers"]),
            "agents": len(meta["agents"]), "status": "Joined"}


async def remove_node(name: str, host: str, kubeconfig_dir: str, drain, dry_run: bool = True,
                      force: bool = False) -> dict[str, Any]:
    """
    Take a node out of a cluster create_cluster built: drain it, delete the Node
    (K3s then removes a server's etcd member), uninstall K3s and update the record.

    drain(api_client, node_name, force) runs the drain_node tool's logic and returns
    its result. A drain that doesn't finish stops here, with the node cordoned and
    nothing uninstalled.
    """
    meta, paths, api = _existing(name, kubeconfig_dir, "remove_node")
    if host in meta["servers"]:
        role = "server"
    elif host in meta["agents"]:
        role = "agent"
    else:
        raise ValueError(f"{host} isn't in {name}'s record; cluster_status lists its nodes")
    if role == "server" and len(meta["servers"]) == 1:
        raise ValueError(f"{host} is {name}'s only server; use destroy_cluster to remove the whole cluster")
    if role == "server" and await _resolves_to(_endpoint(meta), host):
        raise ValueError(f"The kubeconfigs and agents reach {name} through {host}, so removing it would cut "
                         "them off. Give the cluster a registration_address in front of its servers first")
    node = await _node_by_host(api, host)
    warning = _quorum_warning(len(meta["servers"]) - 1) if role == "server" else None
    steps = ([f"Drain {node.metadata.name} (evicting pods, emptyDir data included)",
              f"Delete the Node {node.metadata.name}" + (" (K3s then removes its etcd member)" if role == "server" else "")]
             if node is not None else [f"No Node for {host} in the cluster; skip the drain"])
    steps += [f"Run k3s-{'agent-' if role == 'agent' else ''}uninstall.sh on {host}",
              f"Remove {host} from {paths['metadata']}"]
    if dry_run:
        return {"name": name, "host": host, "role": role, "dry_run": True, "steps": steps,
                "warnings": [warning] if warning else [],
                "next": "Nothing changed. Call remove_node again with dry_run=false to do it."}

    drained = None
    if node is not None:
        report_progress(0, 3, f"Draining {node.metadata.name}")
        drained = await drain(api, node.metadata.name, force)
        if drained.get("status") != "Drained":
            return {"name": name, "host": host, "role": role, "dry_run": False, "drain": drained,
                    "status": "Stopped: the drain didn't finish, so the node is cordoned and nothing "
                              "was uninstalled. Resolve the blockers and run remove_node again."}
        report_progress(1, 3, f"Deleting the Node {node.metadata.name}")
        await asyncio.to_thread(client.CoreV1Api(api).delete_node, node.metadata.name)
    report_progress(2, 3, f"Uninstalling K3s from {host}")
    rc, out, err = await SSH(host, meta["ssh_user"], meta.get("ssh_key")).run(_UNINSTALL, timeout=600)
    uninstalled = rc == 0 and "uninstalled=" in out
    meta["servers" if role == "server" else "agents"].remove(host)
    _write_metadata(paths["metadata"], meta)
    return {
        "name": name, "host": host, "role": role, "dry_run": False,
        "node": node.metadata.name if node is not None else None,
        "evicted": len((drained or {}).get("evicted", [])),
        "uninstalled": uninstalled,
        "warnings": ([warning] if warning else []) + ([] if uninstalled else [
            f"K3s couldn't be uninstalled from {host} ({err.strip().splitlines()[-1] if err.strip() else f'exit {rc}'}); "
            "it's out of the cluster, so remove it by hand or delete the machine"]),
        "servers": len(meta["servers"]), "agents": len(meta["agents"]), "status": "Removed",
    }


# Day 2: etcd snapshots and certificates -----------------------------------------

SNAPSHOT_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,120}$")


async def _first_server(meta: dict) -> SSH:
    """An SSH session to the first server that answers."""
    for host in meta["servers"]:
        node = SSH(host, meta["ssh_user"], meta.get("ssh_key"))
        rc, _, _ = await node.run("sudo -n true", timeout=30)
        if rc == 0:
            return node
    raise Exception("No server answered over SSH")


async def _snapshots(node: SSH) -> list[dict[str, Any]]:
    out = await node.check("sudo k3s etcd-snapshot ls -o json 2>/dev/null", "listing etcd snapshots")
    items = json.loads(out or "{}").get("items") or []
    rows = [{"name": (i.get("spec") or {}).get("snapshotName"),
             "node": (i.get("spec") or {}).get("nodeName"),
             "location": (i.get("spec") or {}).get("location"),
             "size_bytes": int((i.get("status") or {}).get("size") or 0),
             "created": (i.get("status") or {}).get("creationTime"),
             "ready": (i.get("status") or {}).get("readyToUse")} for i in items]
    return sorted(rows, key=lambda r: r["created"] or "", reverse=True)


async def etcd_snapshot(name: str, kubeconfig_dir: str, action: str = "list", prefix: str = "mcp",
                        snapshot: str | None = None, retention: int | None = None) -> dict[str, Any]:
    """List, save, prune or delete etcd snapshots on a cluster create_cluster built."""
    meta = load_metadata(kubeconfig_dir, name)
    if not meta:
        raise Exception(f"etcd_snapshot works on clusters create_cluster built; {name!r} has no record. "
                        "get_etcd_snapshots lists snapshots on any K3s cluster")
    if meta.get("datastore") != "etcd":
        raise Exception(f"{name} runs on sqlite, which has no etcd snapshots; back up "
                        "/var/lib/rancher/k3s/server/db on the server instead")
    if not SNAPSHOT_RE.fullmatch(prefix):
        raise ValueError("prefix must be lowercase letters, digits, '.' and '-'")
    node = await _first_server(meta)
    if action == "list":
        return {"name": name, "server": node.host, "snapshots": await _snapshots(node)}
    if action == "save":
        report_progress(0, 1, f"Saving an etcd snapshot on {node.host}")
        await node.check(f"sudo k3s etcd-snapshot save --name {prefix} 2>&1", "saving the etcd snapshot",
                         timeout=600)
        rows = await _snapshots(node)
        return {"name": name, "saved": [r for r in rows if (r["name"] or "").startswith(prefix + "-")][:len(meta["servers"])],
                "snapshots": len(rows)}
    if action == "prune":
        keep = int(retention or 5)
        if keep < 1:
            raise ValueError("retention must be at least 1")
        before = await _snapshots(node)
        await node.check(f"sudo k3s etcd-snapshot prune --name {prefix} --snapshot-retention {keep} 2>&1",
                         "pruning etcd snapshots", timeout=600)
        after = await _snapshots(node)
        gone = {r["name"] for r in before} - {r["name"] for r in after}
        return {"name": name, "prefix": prefix, "retention": keep, "deleted": sorted(gone), "left": len(after)}
    if action == "delete":
        if not snapshot or not SNAPSHOT_RE.fullmatch(snapshot):
            raise ValueError("delete needs snapshot, a name from action=list")
        await node.check(f"sudo k3s etcd-snapshot delete {snapshot} 2>&1", "deleting the etcd snapshot")
        return {"name": name, "deleted": snapshot, "left": len(await _snapshots(node))}
    raise ValueError("action must be list, save, prune or delete")


_CERT_CHECK = "sudo k3s certificate check --output json 2>/dev/null"


def _cert_summary(raw: str) -> dict[str, Any]:
    """The soonest-expiring leaf certificate (CAs aside) and any not OK."""
    certs = [c for c in json.loads(raw or "{}").get("Certificates") or [] if "CertSign" not in (c.get("Usages") or [])]
    if not certs:
        return {"certificates": 0}
    soonest = min(certs, key=lambda c: c.get("ExpiryTime") or "")
    return {"certificates": len(certs), "soonest_expiry": soonest.get("ExpiryTime"),
            "soonest": soonest.get("Filename"),
            "not_ok": sorted({c["Filename"] for c in certs if c.get("Status") != "OK"})}


async def _wait_heartbeat(api, hostname: str, since: datetime, timeout: float = 300) -> bool:
    """Wait until the node's kubelet reports Ready after a restart (the API may be down meanwhile)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    core = client.CoreV1Api(api)
    while loop.time() < deadline:
        try:
            n = await asyncio.to_thread(core.read_node, hostname)
            ready = next((c for c in n.status.conditions or [] if c.type == "Ready"), None)
            if ready and ready.status == "True" and ready.last_heartbeat_time and ready.last_heartbeat_time > since:
                return True
        except Exception:
            pass  # the API server restarts with a single server
        await asyncio.sleep(5)
    return False


async def rotate_certificates(name: str, kubeconfig_dir: str, dry_run: bool = True) -> dict[str, Any]:
    """
    Renew the K3s component certificates on every node: servers one at a time,
    then agents, each stopped, rotated with `k3s certificate rotate` and started.
    The CAs stay, so existing kubeconfigs keep working; the local admin kubeconfig
    is refreshed with the new admin certificate.
    """
    meta, paths, api = _existing(name, kubeconfig_dir, "rotate_certificates")
    hosts = [(h, "server") for h in meta["servers"]] + [(h, "agent") for h in meta["agents"]]

    async def check(host: str) -> dict[str, Any]:
        node = SSH(host, meta["ssh_user"], meta.get("ssh_key"))
        rc, out, err = await node.run(f"{_CERT_CHECK}; echo; hostname", timeout=60)
        if rc != 0:
            return {"host": host, "error": err.strip().splitlines()[-1] if err.strip() else f"exit {rc}"}
        body, _, hostname = out.rstrip().rpartition("\n")
        return {"host": host, "hostname": hostname.strip(), **_cert_summary(body)}

    before = {c["host"]: c for c in await asyncio.gather(*(check(h) for h, _ in hosts))}
    unreachable = [h for h, c in before.items() if "error" in c]
    if dry_run:
        downtime = ("The API server is down for each server's restart (about 30 s), since there's only one"
                    if len(meta["servers"]) == 1 else
                    "Servers restart one at a time, so the API stays up")
        return {"name": name, "dry_run": True,
                "nodes": [{**before[h], "role": r} for h, r in hosts],
                "steps": [f"On each server in turn ({', '.join(meta['servers'])}), then each agent: stop K3s, "
                          "run k3s certificate rotate, start K3s, wait until its kubelet reports Ready",
                          f"Refresh {paths['admin_kubeconfig']} with the new admin certificate"],
                "notes": [downtime, "The CAs aren't changed, so kubeconfigs and joined nodes keep working",
                          *([f"Unreachable now: {', '.join(unreachable)}"] if unreachable else [])],
                "next": "Nothing changed. Call rotate_certificates again with dry_run=false to do it."}
    if unreachable:
        raise Exception(f"Not every node answers over SSH ({', '.join(unreachable)}); nothing was rotated")

    results = []
    for i, (host, role) in enumerate(hosts):
        service = "k3s" if role == "server" else "k3s-agent"
        report_progress(i, len(hosts), f"Rotating certificates on {host} ({role})")
        node = SSH(host, meta["ssh_user"], meta.get("ssh_key"))
        started = datetime.now(timezone.utc)
        await node.check(f"sudo systemctl stop {service} && sudo k3s certificate rotate >/dev/null 2>&1 "
                         f"&& sudo systemctl start {service}", f"rotating certificates on {host}", timeout=300)
        ready = await _wait_heartbeat(api, before[host]["hostname"], started)
        after = (await check(host))
        results.append({"host": host, "role": role, "ready": ready,
                        "soonest_expiry_before": before[host].get("soonest_expiry"),
                        "soonest_expiry_after": after.get("soonest_expiry")})
        if not ready:
            return {"name": name, "dry_run": False, "nodes": results,
                    "status": f"Stopped: {host} didn't report Ready within 300 s after the restart; the "
                              "remaining nodes weren't touched. Check it, then run rotate_certificates again"}

    # The admin kubeconfig: the same CA and address, the new admin client certificate
    endpoint_server = SSH(meta["servers"][0], meta["ssh_user"], meta.get("ssh_key"))
    fresh = yaml.safe_load(await endpoint_server.check("sudo cat /etc/rancher/k3s/k3s.yaml", "reading the admin kubeconfig"))
    with open(paths["admin_kubeconfig"]) as f:
        admin = yaml.safe_load(f)
    admin["users"][0]["user"] = fresh["users"][0]["user"]
    fd = os.open(paths["admin_kubeconfig"], os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        yaml.safe_dump(admin, f, sort_keys=False)
    return {"name": name, "dry_run": False, "nodes": results, "admin_kubeconfig_refreshed": True,
            "status": "Rotated"}


# Day 2: upgrades --------------------------------------------------------------

def _minor(version: str) -> tuple[int, int]:
    m = re.match(r"v?(\d+)\.(\d+)", version or "")
    if not m:
        raise ValueError(f"Not a Kubernetes version: {version!r}")
    return int(m.group(1)), int(m.group(2))


def _semver(version: str) -> tuple[int, int, int, int]:
    """v1.37.3+k3s2 -> (1, 37, 3, 2), for ordering (the "3" in "k3s" isn't a number here)."""
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)(?:\+k3s(\d+))?", version or "")
    if not m:
        raise ValueError(f"Not a K3s version: {version!r}")
    return tuple(int(g or 0) for g in m.groups())


async def _resolve_version(version: str) -> str:
    """An exact K3s release for a channel (stable, latest, v1.36) or an exact version."""
    _install_env(version)
    if re.fullmatch(r"v\d+\.\d+\.\d+\+k3s\d+", version):
        return version
    channels = await asyncio.to_thread(_k3s_channels)
    if channels.get("error"):
        raise Exception(f"Couldn't resolve the {version} channel: {channels['error']}")
    exact = channels.get(version) or next(
        (m["version"] for m in channels.get("supported_minors", []) if m["channel"] == version), None)
    if not exact:
        raise ValueError(f"No K3s channel named {version!r}; list_distributions shows them")
    return exact


async def upgrade_cluster(name: str, kubeconfig_dir: str, version: str, drain, dry_run: bool = True,
                          force: bool = False) -> dict[str, Any]:
    """
    Upgrade every node of a cluster create_cluster built to one K3s release:
    servers one at a time, then agents, each drained, upgraded with the installer
    and uncordoned once it reports the new version. One minor version at a time.
    """
    meta, paths, api = _existing(name, kubeconfig_dir, "upgrade_cluster")
    target = await _resolve_version(version)
    core = client.CoreV1Api(api)
    items = (await asyncio.to_thread(core.list_node)).items

    def node_for(host: str):
        return next((n for n in items if host in {a.address for a in n.status.addresses or []}
                     or n.metadata.name == host), None)

    plan, problems = [], []
    for host, role in [(h, "server") for h in meta["servers"]] + [(h, "agent") for h in meta["agents"]]:
        n = node_for(host)
        current = n.status.node_info.kubelet_version if n is not None else None
        if n is None:
            problems.append(f"{host} has no Node in the cluster")
        elif _semver(current) > _semver(target):
            problems.append(f"{host} runs {current}, newer than {target}; downgrades aren't supported")
        elif _minor(target)[1] - _minor(current)[1] > 1:
            problems.append(f"{host} runs {current}: Kubernetes upgrades one minor version at a time, so "
                            f"go to v{_minor(current)[0]}.{_minor(current)[1] + 1} first")
        plan.append({"host": host, "role": role, "node": n.metadata.name if n is not None else None,
                     "current": current, "upgrade": current != target})
    todo = [p for p in plan if p["upgrade"] and p["node"]]
    single = len(items) == 1
    if dry_run or problems or not todo:
        return {"name": name, "dry_run": dry_run, "target": target, "nodes": plan, "problems": problems,
                "steps": [] if not todo else [
                    f"For each of {', '.join(p['host'] for p in todo)} in turn (servers first): "
                    + ("" if single else "drain it, ")
                    + f"run the K3s installer with INSTALL_K3S_VERSION={target}, wait until it reports "
                    "that version and is Ready" + ("" if single else ", uncordon it")],
                "notes": ([f"{name} has one node, so it isn't drained; its pods restart with K3s and the API "
                           "is down for about a minute"] if single else
                          ["With one server, the API is down while it upgrades"] if len(meta["servers"]) == 1 else []),
                "status": ("Refused: " + "; ".join(problems)) if problems else
                          ("Nothing to do: every node runs " + target) if not todo else
                          "Nothing changed. Call upgrade_cluster again with dry_run=false to do it."}

    done = []
    for i, p in enumerate(todo):
        report_progress(i, len(todo), f"Upgrading {p['host']} ({p['role']}) to {target}")
        if not single:
            drained = await drain(api, p["node"], force)
            if drained.get("status") != "Drained":
                return {"name": name, "dry_run": False, "target": target, "upgraded": done, "drain": drained,
                        "status": f"Stopped: {p['node']} didn't drain, so it's cordoned and wasn't upgraded. "
                                  "Resolve the blockers and run upgrade_cluster again; upgraded nodes stay upgraded"}
        started = datetime.now(timezone.utc)
        node = SSH(p["host"], meta["ssh_user"], meta.get("ssh_key"))
        await node.check(f"curl -sfL https://get.k3s.io | sudo env INSTALL_K3S_VERSION={target} sh -s - {p['role']}",
                         f"upgrading K3s on {p['host']}", timeout=900)
        deadline = asyncio.get_running_loop().time() + 300
        while True:
            try:
                n = await asyncio.to_thread(core.read_node, p["node"])
                ready = next((c for c in n.status.conditions or [] if c.type == "Ready"), None)
                if (n.status.node_info.kubelet_version == target and ready and ready.status == "True"
                        and ready.last_heartbeat_time and ready.last_heartbeat_time > started):
                    break
            except Exception:
                pass  # the API server restarts with the server it runs on
            if asyncio.get_running_loop().time() > deadline:
                return {"name": name, "dry_run": False, "target": target, "upgraded": done,
                        "status": f"Stopped: {p['node']} didn't come back Ready on {target} within 300 s; "
                                  "it stays cordoned. Check it, then run upgrade_cluster again"}
            await asyncio.sleep(5)
        if not single:
            await asyncio.to_thread(core.patch_node, p["node"], {"spec": {"unschedulable": None}})
        done.append({"host": p["host"], "node": p["node"], "from": p["current"], "to": target})
    meta["version"] = target
    _write_metadata(paths["metadata"], meta)
    return {"name": name, "dry_run": False, "target": target, "upgraded": done, "status": "Upgraded"}


# Destroy ---------------------------------------------------------------------

_UNINSTALL = ("sudo sh -c 'if [ -x /usr/local/bin/k3s-uninstall.sh ]; then /usr/local/bin/k3s-uninstall.sh "
              ">/dev/null 2>&1 && echo uninstalled=server; "
              "elif [ -x /usr/local/bin/k3s-agent-uninstall.sh ]; then /usr/local/bin/k3s-agent-uninstall.sh "
              ">/dev/null 2>&1 && echo uninstalled=agent; else echo uninstalled=none; fi'")
_FIND = ("if [ -x /usr/local/bin/k3s-uninstall.sh ]; then echo found=server; "
         "elif [ -x /usr/local/bin/k3s-agent-uninstall.sh ]; then echo found=agent; else echo found=none; fi; "
         "echo hostname=$(hostname)")


async def destroy_cluster(name: str, kubeconfig_dir: str, dry_run: bool = True,
                          nodes: list[str] | None = None, ssh_user: str | None = None,
                          ssh_key: str | None = None) -> dict[str, Any]:
    """
    Uninstall K3s from every node of a cluster and delete its kubeconfigs.

    Defaults to a dry run that lists what it would remove. The files go only when
    every node is uninstalled, so a run that fails partway can be repeated.
    """
    meta = load_metadata(kubeconfig_dir, name)
    paths = _paths(kubeconfig_dir, name)
    if nodes:
        hosts = list(dict.fromkeys(nodes))
    elif meta:
        hosts = [*meta["servers"], *meta["agents"]]
    else:
        raise Exception(f"No record of {name!r} in {kubeconfig_dir} ({paths['metadata']} is missing): it was "
                        "built before destroy_cluster existed, or elsewhere. Pass its nodes (and ssh_user, "
                        "ssh_key) to say which machines to uninstall.")
    user = ssh_user or (meta or {}).get("ssh_user") or "ubuntu"
    key = ssh_key or (meta or {}).get("ssh_key")
    files = [p for p in paths.values() if os.path.exists(p)]

    async def find(host: str) -> dict[str, Any]:
        rc, out, err = await SSH(host, user, key).run(_FIND, timeout=60)
        if rc != 0:
            return {"host": host, "error": f"SSH as {user} failed: "
                                           f"{err.strip().splitlines()[-1] if err.strip() else f'exit {rc}'}"}
        facts = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        return {"host": host, "hostname": facts.get("hostname"), "k3s": facts.get("found")}

    found = await asyncio.gather(*(find(h) for h in hosts))
    if dry_run:
        return {"name": name, "dry_run": True, "would_uninstall": found, "would_delete_files": files,
                "next": "Nothing changed. Call destroy_cluster again with dry_run=false to do it; "
                        "it can't be undone."}

    async def uninstall(host: str) -> dict[str, Any]:
        rc, out, err = await SSH(host, user, key).run(_UNINSTALL, timeout=600)
        facts = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        if rc != 0 or "uninstalled" not in facts:
            tail = err.strip().splitlines()[-1] if err.strip() else f"exit {rc}"
            return {"host": host, "ok": False, "error": tail}
        return {"host": host, "ok": True, "removed": facts["uninstalled"]}

    # Agents first, so none of them is left trying to reach a server that's gone
    roles = {f["host"]: f.get("k3s") for f in found}
    agent_hosts = [h for h in hosts if roles.get(h) == "agent"]
    other_hosts = [h for h in hosts if h not in agent_hosts]
    results = []
    for group in (agent_hosts, other_hosts):
        report_progress(len(results), len(hosts), f"Uninstalling K3s from {len(group)} node(s)")
        results += await asyncio.gather(*(uninstall(h) for h in group))
    failed = [r for r in results if not r["ok"]]
    deleted = []
    if not failed:
        for p in files:
            os.remove(p)
            deleted.append(p)
    return {
        "name": name, "dry_run": False, "nodes": results, "deleted_files": deleted,
        "status": "Destroyed" if not failed else
        f"{len(failed)} node(s) failed; the kubeconfigs and record are kept so you can run destroy_cluster again",
    }
