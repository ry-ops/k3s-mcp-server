# Provisioning test harness

Disposable machines for testing `plan_cluster`, `create_cluster` and `destroy_cluster` over real
SSH, without VMs. Each "machine" is a privileged Docker container running systemd, sshd and sudo
(as [kind](https://kind.sigs.k8s.io/) runs its nodes), with `/var/lib/rancher` on a volume, since
containerd can't put overlayfs on Docker's overlay root. A controller container on the same network
runs the provisioning code, because the host can't reach container IPs on Docker Desktop.

```bash
tests/provisioning/harness.sh up 4      # nodes 172.30.0.11-14, user ubuntu, key in .provisioning/keys
tests/provisioning/harness.sh run uv run python - <<'EOF'
import asyncio, os
os.environ["K3S_PROVISIONING"] = "true"
from k3s_mcp_server import server
print(asyncio.run(server.call_tool("plan_cluster", {
    "name": "lab", "nodes": ["172.30.0.11", "172.30.0.12", "172.30.0.13"], "servers": 3,
    "ssh_key": "~/.ssh/id_ed25519"}))[0].text)
EOF
tests/provisioning/harness.sh down
```

Kubeconfigs land in `.provisioning/clusters` (git-ignored). The nodes download K3s, so they need
internet access. Four nodes with a three-server cluster fit in Docker Desktop's default 8 GB.
