# Building clusters

k3s-mcp-server can build a K3s cluster on machines you can SSH into, then manage it straight away. Paired with [proxmox-mcp-server](https://github.com/ry-ops/proxmox-mcp-server), which makes the VMs, one conversation goes from nothing to a working cluster:

> *"Make three Ubuntu VMs on pve01, vmbr1 VLAN 145, 10.88.145.181–183, and build a K3s cluster called lab2 on them."*

1. proxmox-mcp-server's `deploy_cloud_vms` creates the VMs from a cloud image, with your SSH key and a static IP each.
2. `plan_cluster` checks every node over SSH and lists the steps. It changes nothing.
3. `create_cluster` installs the K3s server on the first node (or the first three, for high availability), joins the rest as agents, waits until every node is Ready and CoreDNS is up, and writes two kubeconfigs and a record of the cluster's hosts.
4. `use_cluster("lab2")` switches to the new cluster with its scoped identity. Every other tool works on it from there.

## Turn it on

`plan_cluster`, `create_cluster` and `destroy_cluster` run commands as root over SSH with your key. No kubeconfig's RBAC limits that, so they're **off by default**. Turn them on per registration:

```bash
claude mcp add k3s --scope user \
  -e KUBECONFIG=$HOME/.kube/k3s-mcp.yaml \
  -e K3S_PROVISIONING=true \
  -- uv --directory /path/to/k3s-mcp-server run k3s-mcp-server
```

`list_distributions` and `cluster_status` are always available. Keep your client's tool approval on, so you see the plan and approve `create_cluster` before it runs.

The server reports the setting to your MCP client when it connects (in its server instructions) and in `list_distributions`. While it's off, a request to build a cluster gets an explanation of how to enable it, and Claude is told not to build one some other way, such as running installers through `execute_command`.

## High availability

`servers` sets how many nodes run the control plane: 1 (the default), or 3 or 5. With more than one, K3s runs embedded etcd on each server, and the cluster keeps working while a minority of them is down: one of three, two of five. An even count is refused, since it tolerates no more failures than the odd number below it.

> *"Build lab3 on 10.0.0.11–15 with three servers, behind k3s.lab.example.com."*

| Argument | Default | What it does |
|---|---|---|
| `servers` | `1` | The first *N* nodes become servers. They join one at a time, as etcd adds members one by one |
| `datastore` | `etcd` | Embedded etcd (`--cluster-init`), even on one server, so you can add servers and take etcd snapshots later. `sqlite` uses less memory, and works with one server only |
| `registration_address` | the first server | A DNS name or load balancer in front of the servers. Agents join through it, both kubeconfigs point at it, and every server's certificate includes it |

Without a `registration_address`, agents and kubeconfigs use the first server. The cluster still survives losing it, but `kubectl` and new joins through that address don't until it's back; `plan_cluster` warns about this.

## Adding and removing nodes

For clusters `create_cluster` built (they have a record), `add_node` and `remove_node` change the membership:

> *"Add 10.0.0.16 to lab3 as an agent."* · *"Take 10.0.0.13 out of lab3."*

- **`add_node`** checks the machine over SSH like `plan_cluster` does, reads the join token from a server (into memory, written to the new node through stdin, never returned), installs **the version the cluster runs** (not the channel's newest), waits until the node is Ready and adds it to the record. `role: server` needs the etcd datastore; it warns when that leaves an even number of servers. `dry_run: true` shows the plan.
- **`remove_node`** drains the node with `drain_node`'s logic (emptyDir data is lost, as the node is going away), deletes the Node (K3s then removes a server's etcd member), runs the uninstall script and updates the record. It's a **dry run by default**. If the drain doesn't finish, say a PodDisruptionBudget blocks it, it stops with the node cordoned and nothing uninstalled. It refuses the only server, and the server the kubeconfigs reach the cluster through (directly or by the registration address resolving to it).

## etcd snapshots

`etcd_snapshot` runs `k3s etcd-snapshot` on a server of a cluster `create_cluster` built with the etcd datastore:

| `action` | What it does |
|---|---|
| `list` (default) | Every snapshot: name, node, location, size, time |
| `save` | Take one now, named `<prefix>-<node>-<timestamp>` (prefix default `mcp`) |
| `prune` | Keep the newest `retention` (default 5) whose names start with `prefix`, delete the rest |
| `delete` | Delete one, by its name from `list` |

`prune` matches names by plain prefix, so `mcp` also matches `mcp-test-…`. K3s's own scheduled snapshots are `etcd-snapshot-…` and are only touched with that prefix. Restoring a snapshot resets the cluster (`k3s server --cluster-reset --cluster-reset-restore-path=…` on one server, then rejoining the others), so it's left to you. `get_etcd_snapshots` reads snapshots on any K3s cluster, without SSH.

## Certificates

K3s's component certificates last a year. `rotate_certificates` renews them: as a **dry run** (the default) it shows each node's soonest expiry; for real, it stops K3s on each server in turn, runs `k3s certificate rotate`, starts it and waits until the node's kubelet reports Ready again, then does the same on each agent, and finally refreshes the local admin kubeconfig. The CAs don't change, so both kubeconfigs and every node keep working. With one server, the API is down while it restarts (about 30 seconds); with three or more, it stays up.

## Upgrades

`upgrade_cluster` moves every node to one K3s release: pass a channel (`stable`, `v1.37`), which is resolved to one exact release for all nodes, or an exact release. As a **dry run** (the default) it shows each node's version and the plan. For real, it takes the servers one at a time, then the agents: drain the node, run the K3s installer with that release (the node's `config.yaml` stays as it is), wait until the node reports the new version with a fresh Ready heartbeat, and uncordon it.

- **One minor version at a time**, as Kubernetes supports: from v1.36 to v1.37, not v1.38. Downgrades are refused.
- **If a drain doesn't finish** (a PodDisruptionBudget, say), it stops with that node cordoned and not upgraded; the nodes already done stay upgraded. Running it again picks up where it stopped.
- **With three or more servers** the API stays up, apart from the server that's restarting. With one, it's down while that server upgrades (about a minute). A one-node cluster isn't drained, since its pods would have nowhere to go.

## Removing a cluster

`destroy_cluster` uninstalls K3s from every node (agents first, then servers) and deletes the cluster's kubeconfigs and record. It runs as a **dry run by default**, listing each node with what's installed there and the files it would delete; pass `dry_run: false` to do it. It can't be undone, so Claude is told to show you the dry run and wait for your go-ahead.

If any node fails (say it's unreachable), the files are kept and the result says which nodes failed, so you can run it again. Clusters built before 1.9 have no record: pass their `nodes` (and `ssh_user`, `ssh_key`). If you reuse the IPs for new machines, remove their old host keys: `ssh-keygen -R <ip>`.

## What the nodes need

| Need | Why |
|---|---|
| SSH from this machine as a user with passwordless `sudo` (default `ubuntu`) | Every step runs over SSH, using your normal keys, agent and `~/.ssh/config` |
| `curl`, and outbound HTTPS to `get.k3s.io` and GitHub | The K3s installer downloads K3s |
| 2 CPUs and 2 GB RAM for the server, 1 CPU and 1 GB per agent | The sizes `plan_cluster` checks for; smaller nodes get a warning, not a refusal |
| Unique hostnames, and no K3s already installed | Node names come from hostnames; an existing install is a blocker |

Ubuntu cloud images made by `deploy_cloud_vms` meet all of these. `plan_cluster` reports anything missing, per node, before anything changes.

## What it writes

| File | Mode | Holds | Used by |
|---|---|---|---|
| `~/.kube/clusters/<name>.yaml` | 600 | A token for the `k3s-mcp` service account: `view` and node reads cluster-wide, `edit` in the namespaces you choose (default `default`) | `use_cluster`, and any tool that reads a kubeconfig |
| `~/.kube/clusters/<name>-admin.yaml` | 600 | The cluster-admin kubeconfig from the server node, pointed at its address | You. `use_cluster` never offers `-admin` files |
| `~/.kube/clusters/<name>.cluster.json` | 600 | The cluster's servers and agents, SSH user and key path, version, datastore and registration address. No secrets | The day-2 tools and `cluster_status` |
| `/etc/rancher/k3s/config.yaml` on each node | 600, root | The join token, and the server address on agents | K3s |

The service account matches [`deploy/rbac.yaml`](../deploy/rbac.yaml).

## Secrets stay out of the conversation

- **The join token** is generated on this machine and written to each node's `config.yaml` through SSH's standard input. It never appears on a command line, in a log or in a tool result.
- **Kubeconfigs** are written to disk, never returned. `create_cluster` returns the file paths and the CA's SHA-256 fingerprint, so you can check which cluster you got.
- **Errors** carry the last lines of the failing command's stderr, never its input.

## Versions

`list_distributions` reads K3s's release channels and shows `stable`, `latest` and the three newest minor versions. Pass `version` as a channel (`stable`, `v1.36`) or an exact release (`v1.36.5+k3s1`); the default is `stable`.

## Limits in this release

- **K3s only.** RKE2 and kubeadm (phase 2) and Talos (phase 3) are planned; `list_distributions` shows their status.
- **No load balancer.** `registration_address` must already point at your servers (DNS round robin, a VIP, or a load balancer); `create_cluster` doesn't set one up.
- **A failed build isn't rolled back.** Fix what the error names, run `destroy_cluster` with the cluster's `nodes`, and run `create_cluster` again.

## Testing it without machines

[`tests/provisioning/`](../tests/provisioning/) runs disposable SSH "machines" in Docker (systemd, sshd and sudo, run privileged like kind's nodes), plus a controller container on the same network to run the provisioning code. `harness.sh up 4` starts four, `harness.sh run …` runs a command in the controller, and `harness.sh down` removes everything.
