# Changelog

Notable changes to k3s-mcp-server. Versions follow [semantic versioning](https://semver.org/);
each one has a [GitHub release](https://github.com/ry-ops/k3s-mcp-server/releases) with fuller notes.

## Unreleased

### Added
- **Highly available clusters.** `plan_cluster` and `create_cluster` take `servers` (1, 3 or 5; on
  embedded etcd), `datastore` (`etcd` by default, or `sqlite` for one small server) and
  `registration_address` (a DNS name or load balancer in front of the servers).
- **`destroy_cluster`** uninstalls K3s from every node and deletes the cluster's files, as a dry run
  by default. `create_cluster` now records each cluster's hosts in `<name>.cluster.json`, no secrets.
- **`add_node` and `remove_node`** for clusters `create_cluster` built. Adding installs the version the
  cluster runs; removing drains, deletes the Node (K3s drops a server's etcd member) and uninstalls,
  as a dry run by default, and refuses the only server or the one the kubeconfigs point at.
- **`etcd_snapshot`** (list, save, prune, delete) and **`rotate_certificates`** (servers one at a time, then
  agents; refreshes the local admin kubeconfig; dry run by default) for clusters `create_cluster` built.
- **`upgrade_cluster`**: servers one at a time, then agents, each drained, upgraded with the installer and
  uncordoned once it reports the new version; one minor version at a time; dry run by default.
- **A provisioning test harness** (`tests/provisioning/`): SSH "machines" in Docker.
- **Following logs.** `get_logs` takes `follow_seconds` (up to 120) to wait for new lines from one pod,
  with progress as they arrive, and `since_time` to continue from the timestamp the last call's note
  gave. Lines are matched by their nanosecond timestamps, so nothing repeats or goes missing.
- **MCP resources and prompts.** Resources `k3s://cluster/info`, `health`, `nodes`, `namespaces` and
  `api-resources`, and templates for a pod's details and a namespace's events, each backed by a read
  tool. Prompts `diagnose_pod`, `check_rollout` and `namespace_changes`.
- **Progress notifications** for long calls, when the client asks for them: `rollout_status` with
  `wait_seconds`, `wait_for`, `drain_node` (pods evicted, then pods still terminating) and
  `create_cluster` (each of its six steps).

### Changed
- QUICKSTART's "What it can't do" no longer lists node drains and StatefulSet/DaemonSet rollbacks,
  which 1.7.0 added.
- Tool calls are routed through a table (`ROUTES`) instead of a 40-branch `if/elif` chain; a test
  requires exactly one route per tool. No change in behaviour.

## 1.8.0 — 2026-12-06

### Added
- **Structured output.** Every tool that returns JSON also returns it as `structuredContent`, and
  declares an `outputSchema`. A list comes as `{"items": [...]}` and notes as `notes`.
  `get_pods`, `get_deployments`, `get_nodes` and `get_events` have exact schemas; the others
  declare an object. `get_logs` and `execute_command` stay plain text. The JSON text is unchanged.

### Changed
- **MCP Python SDK 2.x.** The server now needs `mcp>=2.3.0,<3` (was `<2`). It still uses the
  lowlevel `Server`, now with `on_list_tools` and `on_call_tool` handlers. Tool failures still
  come back as results with `isError: true`, and arguments are still checked against each tool's
  input schema before it runs; both are now done by the server, since the 2.x lowlevel API dropped them.
  Run `uv sync` after pulling. Nothing changes for MCP clients.

## 1.7.1 — 2026-12-06

Hardening. No new tools.

### Security
- `get_resource` with a name hides literal `env` values in pod specs and pod templates
  (Pods, Deployments, Jobs, CronJobs, custom resources) and in kubectl's last-applied annotation,
  as `describe_pod` always has. `valueFrom` references still show.
- `diff_manifest` hides env values in the changes it reports; it still says what changed.

### Fixed
- **Calls no longer block the server.** Each tool runs on a worker thread, so a slow call can't
  stall the stdio loop, pings and cancellations included, and other calls proceed beside it.
- **Requests time out.** Every Kubernetes API request gives up after `K3S_REQUEST_TIMEOUT` seconds
  (default 30, `0` to wait forever), per attempt; urllib3 retries a failed connection up to 3 times.
  `execute_command` takes `timeout_seconds` (default 60, max 600) and returns what has arrived by
  then, so `tail -f` can't hang it.
- **A missing kubeconfig no longer exits the server.** It starts, says so in its MCP instructions,
  and returns a tool error naming the problem; `list_clusters` and `use_cluster` still work, so you
  can switch to a cluster that does.
- **Lists are capped.** List calls read at most 1,000 objects, `get_pods` 500 by default (`limit`
  up to 1,000), and `get_events` sorts the first 2,000. A `note:` line in the result says when
  something was cut.
- `get_resource` with a `name` and no `namespace` now looks in `K3S_DEFAULT_NAMESPACE`, like the
  other single-object tools. It used to fail with "could not find the requested resource".

### Project
- A test fails when a tool count written in the README, QUICKSTART, ARCHITECTURE or
  `docs/rbac.svg` stops matching the code.
- This changelog.

## 1.7.0 — 2026-12-06

38 new tools (72 in all, 74 with provisioning): permissions (`can_i`, `whoami`,
`list_permissions`), `drain_node` and `taint_node`, generic `scale`, `patch_resource`,
`label_resource` and `annotate_resource`, rollout pause and resume, StatefulSet and DaemonSet
rollbacks, CronJob trigger, suspend and resume, `wait_for`, `diff_manifest`, `api_resources`,
`explain`, `cluster_health`, summaries for a dozen more kinds, and the K3s kinds (HelmCharts,
Addons, etcd snapshots, Traefik IngressRoutes, ServiceLB, upgrade Plans). Tool annotations and
`K3S_READ_ONLY`. CI. ([#24](https://github.com/ry-ops/k3s-mcp-server/pull/24), [release](https://github.com/ry-ops/k3s-mcp-server/releases/tag/v1.7.0))

## 1.6.1

`get_services` crashed on kubernetes-client 36 and newer, which renamed `external_i_ps`.
([#22](https://github.com/ry-ops/k3s-mcp-server/issues/22)) Not released separately; shipped in 1.7.0.

## 1.6.0 — 2026-10-09

Build K3s clusters over SSH: `plan_cluster` and `create_cluster`, opt-in with
`K3S_PROVISIONING=true`; `list_distributions` and `cluster_status`. ([#20](https://github.com/ry-ops/k3s-mcp-server/pull/20))

## 1.5.0 — 2026-10-09

`list_clusters` and `use_cluster`: switch clusters without a restart. ([#19](https://github.com/ry-ops/k3s-mcp-server/pull/19))

## 1.4.1 — 2026-10-09

Tool errors are flagged with `isError`; packaging tidied. ([#18](https://github.com/ry-ops/k3s-mcp-server/pull/18))

## 1.4.0 — 2026-10-09

Rollouts (`rollout_status`, `rollout_history`, `rollout_restart`, `rollout_undo`), node
cordoning, and `get_resource` for any kind. ([#17](https://github.com/ry-ops/k3s-mcp-server/pull/17))

## 1.3.0 — 2026-10-09

List tools for StatefulSets, DaemonSets, Jobs, CronJobs, Ingresses, ConfigMaps and volume claims;
`delete_resource` for any kind. ([#16](https://github.com/ry-ops/k3s-mcp-server/pull/16))

## 1.2.0 — 2026-10-09

Troubleshooting tools (`get_events`, `describe_pod`, `get_resource_usage`) and server-side apply.
([#15](https://github.com/ry-ops/k3s-mcp-server/pull/15))

## 1.1.0 — 2026-10-09

Guides and README refreshed. ([#14](https://github.com/ry-ops/k3s-mcp-server/pull/14))
