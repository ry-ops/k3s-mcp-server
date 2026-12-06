# Roadmap

What to fix and build next in k3s-mcp-server. It comes from a full review of the code (1.6.0) and a
check of every API group in the Kubernetes Python client, plus the CRDs K3s ships, against the tools
the server has today. Items are roughly in priority order within each section.

Each item says **why** it matters. Strike an item through, or move it to **Done**, when it merges.

## Done

- **1.7.0: API coverage.** Every item in **4. API coverage** and **5. K3s-specific** below, as 38 new
  tools (72 in all, 74 with provisioning), in a new module, `api.py`, dispatched from one table.
  Also from this list: tool annotations (MCP 1), `K3S_READ_ONLY` (MCP 2), API server messages
  instead of whole ApiExceptions (Fixes 3), kubectl-style pod status with restarts (Fixes 6),
  ServiceLB addresses in `get_services` (Fixes 7), `get_logs` byte and line caps (part of Fixes 5),
  `[tool.ruff.lint]` (part of Fixes 10), and unit tests plus a live-cluster smoke test (part of
  Health 2). `deploy/rbac.yaml` gains `k3s-mcp-cluster-reader` for the kinds `view` leaves out, and
  `deploy/rbac-node-ops.yaml` gains `pods/eviction` for `drain_node`. Dependencies refreshed
  (kubernetes 37.0.3; mcp stays on 1.x). Raw API paths go through `DynamicClient.request`,
  because kubernetes-client 37 changed `ApiClient.call_api`'s signature.
- **1.6.1: `get_services` crashed on every call** ([#22](https://github.com/ry-ops/k3s-mcp-server/issues/22)).
  kubernetes-client 36.0.0 renamed `V1ServiceSpec.external_i_ps` to `external_ips`, and the lockfile
  installs 37.0.0, so `_format_service_info` raised `AttributeError`. It now reads either name, and
  `tests/test_services.py` covers both. Reported by [@Tomte-Fan](https://github.com/Tomte-Fan). Thank you!

## 1. Fixes

1. ~~**Kubernetes calls block the event loop.**~~ Done in 1.7.1: each call runs on a worker thread. Every `async def` in `K3sClient` calls the synchronous
   client directly. A slow `get_logs`, `execute_command`, a large list, or `rollout_status` polling
   stalls the whole stdio server, including cancellations and pings. Wrap the calls in
   `asyncio.to_thread`, as `provision.py` already does.
2. ~~**No request timeouts.**~~ Done in 1.7.1: `K3S_REQUEST_TIMEOUT` and `execute_command` `timeout_seconds`. No call passes `_request_timeout`, so an unreachable API server or a
   command that never exits (`execute_command` with `tail -f`, say) hangs the tool forever. Add a
   default timeout (env `K3S_REQUEST_TIMEOUT`) and a `timeout_seconds` argument on `execute_command`.
3. ~~**Error messages dump the whole ApiException.**~~ Done in 1.7.0. The older methods (`get_pods`, `get_deployments`,
   `get_services`, `get_nodes`, `get_logs`, `get_events`, `describe_pod`, `execute_command`,
   `get_namespaces`, `get_cluster_info`, `_list`) format `{e}`, which includes the HTTP response headers.
   Use `_api_error_message` everywhere, as the newer tools do.
4. ~~**`get_resource` on a Pod (or any workload) returns literal env values.**~~ Done in 1.7.1, and in `diff_manifest`. `describe_pod` leaves
   env out because it can hold credentials, but `get_resource kind=Pod name=…` returns the whole spec.
   Redact `env[].value` in pod specs and pod templates the same way, so the "no credentials in the
   conversation" rule holds across tools.
5. ~~**Output size is unbounded.**~~ Done: `get_logs` caps in 1.7.0, list caps with a `note:` in 1.7.1. `get_logs` has no `limit_bytes`, and `tail_lines` has no cap. Lists
   (`get_pods` across all namespaces, `get_events`) have no server-side `limit`. A busy cluster can
   return more than a client can take. Cap the sizes and say so when the output is cut, the way
   `get_resource` reports `truncated`.
6. ~~**Pod status is the phase, not what kubectl shows.**~~ Done in 1.7.0. `_format_pod_info` reports `Running` for a pod
   whose container is in `CrashLoopBackOff`. Derive the status the way kubectl's STATUS column does,
   from waiting and terminated reasons, and add a `restarts` total.
7. ~~**Services hide ServiceLB addresses.**~~ Done in 1.7.0 (`load_balancer`, and `get_servicelb`). `get_services` shows `spec.externalIPs` but not
   `status.loadBalancer.ingress`, which is where K3s ServiceLB (Klipper) puts the address of a
   LoadBalancer service: kubectl's EXTERNAL-IP column. Add `load_balancer` to the output.
8. ~~**The import exits the process.**~~ Done in 1.7.1: the server starts and reports a tool error. `k3s = K3sClient()` runs at import and calls `sys.exit(1)` if
   the kubeconfig is missing. That makes the module hard to test and gives the MCP client only a
   dead pipe. Create the client in `main()` and report a missing kubeconfig as a tool error.
9. ~~**Tool counts are hand-written in the docs.**~~ Done in 1.7.1: `tests/test_hardening.py` checks them. `docs/QUICKSTART.md` still said 32 (fixed in 1.6.1;
   there are 34, or 36 with provisioning). The README badge and ARCHITECTURE.md will drift the same
   way with the next tool. Check the count in CI, or drop the number from the prose.
10. ~~**`pyproject.toml` lint config is stale.**~~ Done: `[tool.ruff.lint]` in 1.7.0, and the 133 findings in `server.py` and `provision.py` fixed (124 by `ruff --fix`, 11 `raise … from` by hand). CI runs `ruff check src tests` and holds it at zero.

## 2. Project health

1. ~~**CI.**~~ Done: `.github/workflows/ci.yml` runs lint, unit tests (Python 3.10 to 3.14, and kubernetes-client 29.0.0, the floor), an integration job against `rancher/k3s` in Docker, and a build. Action SHAs are pinned. Was: there is no `.github/workflows`. Add one that runs `ruff`, `pytest`, and a build on pull
   requests, with action SHAs pinned (the git-steer ruleset expects that).
2. ~~**Tests.**~~ Mostly done in 1.7.0 and 1.7.1: unit tests, and an integration job against K3s in CI. `tests/` has one file. Add unit tests for the formatters, `_resolve_kind`,
   `_rollout_state`, and `call_tool` routing with a faked client, and run an integration job against a
   throwaway K3s (k3d or `rancher/k3s` in Docker) in CI.
3. ~~**A CHANGELOG.**~~ Done in 1.7.1: `CHANGELOG.md`. Releases are only in PR titles. Keep a `CHANGELOG.md` and tag each version.
4. ~~**The MCP SDK pin.**~~ Done: the server runs on mcp 2.3 (`mcp>=2.3.0,<3`), still on the
   lowlevel `Server`, with `on_list_tools` and `on_call_tool` handlers. The `except TypeError`
   fallback for `instructions` is gone.
5. ~~**The kubernetes-client range.**~~ Done in 1.7.0: CI tests 29.0.0 and the locked version. `kubernetes>=29.0.0` spans the 36.0.0 attribute rename that caused
   #22. Run CI on the lowest and the newest supported version, or raise the floor.

## 3. MCP improvements

1. ~~**Tool annotations.**~~ Done in 1.7.0. Set `readOnlyHint` on the reads, and `destructiveHint` and `idempotentHint`
   on the writes (`delete_resource`, `restart_pod`, `rollout_undo`, `apply_manifest`,
   `execute_command`, `cordon_node`, `create_cluster`). Clients use them to decide what to confirm.
2. ~~**Read-only mode.**~~ Done in 1.7.0. An env flag, `K3S_READ_ONLY=true`, that leaves out every tool that changes the
   cluster. RBAC already enforces this, but hiding the tools stops the model from trying them.
3. ~~**Structured output.**~~ Done: every JSON tool returns `structuredContent` and declares an `outputSchema` (exact for pods, deployments, nodes and events). Was: Return `structuredContent` with an `outputSchema` alongside the JSON text,
   so clients can render results without parsing them.
4. ~~**A dispatch table instead of the `if/elif` chain**~~ Done: `ROUTES` in `server.py` maps each tool
   to its handler and defaults, and a test requires exactly one route per tool.
5. ~~**Resources and prompts.**~~ Done: five resources, two templates and three prompts (`resources.py`). Was: Expose cluster info and `api-resources` as MCP resources. Add prompts
   for common jobs: "why is this pod failing", "is this rollout healthy", "what changed in this
   namespace".
6. ~~**Progress for long calls.**~~ Done: `rollout_status`, `wait_for`, `drain_node` and `create_cluster` send progress notifications. Was: `rollout_status` with `wait_seconds` and `create_cluster` should send
   MCP progress notifications.

## 4. API coverage

**Done in 1.7.0**: every operation and summary below has a tool. Kept for the record.

The review went through every API group in kubernetes-client 37.0.0. Two things cover most of it
already. `get_resource` and `delete_resource` work on any kind, including CRDs, and `apply_manifest`
creates or updates any kind. The gaps are dedicated summaries, where a generic dump is hard to read,
and **operations** that are neither apply nor delete.

### Covered today

| API group | Kinds with a dedicated tool | Reachable through `get_resource` / `apply_manifest` / `delete_resource` |
|---|---|---|
| core/v1 | Pod, Service, Node, Namespace, ConfigMap, PersistentVolumeClaim, Event | Endpoints, LimitRange, PersistentVolume, PodTemplate, ReplicationController, ResourceQuota, ServiceAccount. Secrets are refused on purpose. |
| apps/v1 | Deployment, StatefulSet, DaemonSet | ReplicaSet, ControllerRevision |
| batch/v1 | Job, CronJob | – |
| networking.k8s.io/v1 | Ingress | IngressClass, NetworkPolicy, IPAddress, ServiceCIDR |
| metrics.k8s.io/v1beta1 | Pod and node usage (`get_resource_usage`) | – |
| Everything else (autoscaling, policy, rbac, storage, discovery, coordination, scheduling, node, certificates, admissionregistration, apiextensions, apiregistration, flowcontrol, resource) | – | Yes |

### Operations to add

These map onto kubectl commands that people ask an assistant for and that no current tool can do.

1. **`can_i`**, like `kubectl auth can-i` (SelfSubjectAccessReview), plus a `whoami` and
   `list_permissions` (SelfSubjectRulesReview). It lets the model check before it acts, and explain a
   403 instead of guessing. This is the most useful gap for a server whose safety model is RBAC.
2. **`drain_node`.** Cordon, then evict pods through the Eviction API (policy/v1), which respects
   PodDisruptionBudgets. Skip DaemonSet and mirror pods, and add a dry-run. `cordon_node` alone
   doesn't free a node for maintenance.
3. **`scale`** for any kind with a scale subresource (StatefulSet, ReplicaSet, CRDs), replacing
   Deployment-only `scale_deployment`, which stays as an alias.
4. **`patch_resource`**: strategic-merge, JSON merge and JSON patch on any kind. Server-side apply
   replaces the fields you own, which is the wrong tool for "set this one label".
5. **`label` / `annotate`** on any object, and **`taint_node`**.
6. **`rollout_pause` / `rollout_resume`** for Deployments, and **`rollout_history` and
   `rollout_undo` for StatefulSets and DaemonSets** through ControllerRevisions.
7. **`trigger_cronjob`**: create a Job from a CronJob (`kubectl create job --from=cronjob/…`), and
   **`suspend_cronjob` / `resume_cronjob`**.
8. **`wait_for`**: wait until an object meets a condition or is deleted (`kubectl wait`).
9. **`diff_manifest`**: a server-side dry-run apply that returns what would change, field by field,
   before `apply_manifest` runs for real.
10. **`get_logs` upgrades**: `since_seconds`, `timestamps`, a label selector that reads every matching
    pod (`kubectl logs -l`), and logs for a whole Deployment or Job.
11. **`api_resources`** and **`explain`**: list the kinds the cluster serves, with short names and
    scope, and the OpenAPI v3 schema of a field. Both help the model write correct manifests.
12. **`cluster_health`**: `/readyz?verbose` and `/livez?verbose`, node conditions and pressure, and
    pods that aren't Ready, in one call. A first stop when someone says "the cluster is broken".

### Dedicated summaries to add

Kinds that people look at often and that `get_resource` shows as raw objects:

1. **HorizontalPodAutoscaler** (autoscaling/v2): targets, current and desired replicas, metrics.
2. **PersistentVolume** and **StorageClass**, including the K3s `local-path` default class.
3. **ReplicaSet**: for following a rollout.
4. **PodDisruptionBudget**: allowed disruptions, which matters before a drain.
5. **NetworkPolicy**: which pods each policy selects, and what it allows.
6. **RBAC**: Roles and ClusterRoles with their rules, and who a binding grants them to.
7. **ServiceAccount**, **ResourceQuota** and **LimitRange**: usage against the hard limits.
8. **EndpointSlice**: why a service has no ready endpoints.

## 5. K3s-specific

**Done in 1.7.0**, except taking and restoring etcd snapshots, which stays with item 6.3.

K3s adds these to the Kubernetes API. Today they're reachable only through `get_resource` and
`apply_manifest`.

1. **HelmChart and HelmChartConfig** (helm.cattle.io/v1). K3s's built-in Helm controller installs
   Traefik, and anything in `/var/lib/rancher/k3s/server/manifests`. Add `get_helm_charts` with chart,
   version, repo, target namespace and the status of the `helm-install-*` Job. Add a tool that sets
   `valuesContent` through HelmChartConfig, which is how K3s wants bundled charts customised.
2. **Addon** (k3s.cattle.io/v1). The packaged manifests K3s applies: list them, with the source file
   and checksum, so the model knows what K3s manages and won't fight the deploy controller.
3. **ETCDSnapshotFile** (k3s.cattle.io/v1). List etcd snapshots, with node, size, time, S3 location and
   status, on clusters that run embedded etcd. Taking or restoring a snapshot is a `k3s` CLI command
   on a server node, so it belongs in the SSH module behind `K3S_PROVISIONING`, not the API side.
4. **Traefik** (traefik.io/v1alpha1: IngressRoute, IngressRouteTCP, IngressRouteUDP, Middleware,
   TLSOption, TraefikService, ServersTransport). A `get_ingressroutes` tool with hosts, rules, services
   and middlewares, like `get_ingresses` does for Ingress.
5. **ServiceLB.** Show which `svclb-*` DaemonSet pods serve each LoadBalancer service and on which
   nodes. See Fixes #7.
6. **system-upgrade-controller Plans** (upgrade.cattle.io/v1), when installed. List them, with version,
   channel and node progress. This is the supported way to upgrade K3s from inside the cluster.
7. **Node details K3s adds.** Show the `k3s.io/*` node annotations and labels (node args, external IP,
   hostname), and whether each server node is etcd, control-plane or both.

## 6. Provisioning (`K3S_PROVISIONING`)

1. ~~**High-availability control planes.**~~ Done: `servers`, `datastore` and `registration_address` on `create_cluster`. Was: `create_cluster` builds one server. Add `--cluster-init`
   with three or more servers on embedded etcd, and a fixed registration address.
2. ~~**`add_node` / `remove_node`**~~ Done: dry runs, version pinning, etcd member removal checked live. Was: for existing clusters. Removing one drains it, deletes the Node and
   runs `k3s-agent-uninstall.sh`.
3. ~~**`etcd_snapshot`** (save, list, prune) and **`rotate_certificates`** over SSH.~~ Done, with delete too. See K3s item 3.
4. ~~**`upgrade_cluster`**~~ Done, node by node over SSH with a drain in between (not through system-upgrade-controller). Was: through a system-upgrade-controller Plan, or node by node over SSH with a
   drain in between.
5. ~~**`destroy_cluster`**~~ Done, dry run by default. Was: run the uninstall scripts and remove both kubeconfigs, behind a dry run that
   lists what it will delete.
6. **Distributions.** `list_distributions` already lists RKE2 and kubeadm (phase 2) and Talos
   (phase 3) as planned. RKE2 v1.37.3 reaches Ready in the Docker harness, so it can be built and
   tested there; kubeadm and Talos can't be tested in it.
7. **Test against a real cluster.** Every provisioning tool has so far been tested only in the Docker
   harness (`tests/provisioning/`): containers on one bridge network, one CPU architecture, no real
   disks, reboots or network faults. Run the whole lifecycle on real machines or VMs before calling it
   ready: `plan_cluster` and `create_cluster` (one server, and three behind a registration address),
   `add_node` and `remove_node`, `etcd_snapshot`, `rotate_certificates`, `upgrade_cluster` across a
   minor version with workloads running (and API availability measured from outside), and
   `destroy_cluster`. Record what differs from the harness.
