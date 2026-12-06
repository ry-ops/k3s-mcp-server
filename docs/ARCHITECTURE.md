# Architecture

k3s-mcp-server is three Python modules: [`server.py`](../src/k3s_mcp_server/server.py) (client, core tools, router), [`api.py`](../src/k3s_mcp_server/api.py) (the wider API coverage and K3s kinds) and [`provision.py`](../src/k3s_mcp_server/provision.py) (cluster building over SSH), plus [`schemas.py`](../src/k3s_mcp_server/schemas.py) for output schemas. It turns MCP tool calls into Kubernetes API calls through the official Python client. It has no database, no cache and no state between calls. The kubeconfig decides which cluster it reaches and what it may do there.

```mermaid
flowchart LR
    C["MCP client<br/>Claude Code, Claude Desktop, …"]
    subgraph P["k3s-mcp-server process (uv run)"]
        direction TB
        S["MCP Server<br/>list_tools / call_tool"]
        R["Tool router<br/>namespace defaults, JSON output, errors"]
        K["K3sClient<br/>CoreV1 · AppsV1 · Version APIs"]
        S --> R --> K
    end
    A["Kubernetes API server<br/>:6443"]
    C <-->|"stdio (JSON-RPC)"| S
    K -->|"HTTPS, kubeconfig credentials"| A
    A -.->|"RBAC allows or returns 403"| K
```

## Components

| Piece | What it does |
|---|---|
| **MCP server** | The lowlevel `mcp.server.Server` from the MCP Python SDK 2.x, with `on_list_tools` and `on_call_tool` handlers. `list_tools` returns 72 tool definitions, or 80 with `K3S_PROVISIONING=true`, with JSON Schemas and MCP annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`). With `K3S_READ_ONLY=true` it lists only the reading tools, and `call_tool` refuses the others. `on_call_tool` checks the arguments against the tool's input schema (the 2.x lowlevel server no longer does), then `call_tool` hands the call to the router. It runs over stdio until the client closes the pipe. |
| **Tool router** | `call_tool` fills in the default namespace and checks read-only mode, then looks the tool up in `ROUTES`, a table of tool name to handler (the `api.py` tools come in from `API_HANDLERS`), and formats the result. A test fails unless every tool has exactly one route. |
| **`K3sClient`** | Loads the kubeconfig once and holds the API clients. It inherits `ApiCoverageMixin` from `api.py`, which holds the tools added in 1.7.0 and registers them in `API_TOOLS` and `API_HANDLERS`, which `ROUTES` includes. The tools use `CoreV1Api`, `AppsV1Api`, `BatchV1Api`, `NetworkingV1Api`, `CustomObjectsApi` for metrics, and a `DynamicClient` for `apply_manifest`, `get_resource` and `delete_resource`, which is created on first use because it runs API discovery. Each method is a thin wrapper over one or two API calls that trims the response down to the fields worth reading. |
| **Kubernetes API** | Does all the real work, including authentication and authorization. The server never checks permissions itself. |

## Startup

1. The client runs `uv --directory <repo> run k3s-mcp-server`. That console script calls `run()`, which runs the async `main()`.
2. Importing the module creates the single `K3sClient`, which loads `$KUBECONFIG` (default `~/.kube/config`) into its own `ApiClient`. A missing or unreadable file doesn't stop the server: it prints the error to stderr, starts anyway, puts the problem at the front of its MCP `instructions`, and answers each cluster tool with a tool error naming it. `list_clusters` and `use_cluster` still work, so the model can switch to a cluster that does load. Every API client (core, apps, batch, networking, custom objects, dynamic, version) is built from that one `ApiClient`, so `use_cluster` can swap them all at once. Each `ApiClient` gets a default request timeout of `K3S_REQUEST_TIMEOUT` seconds (30), since the Kubernetes client has none.
3. The server's MCP `instructions`, sent to the client on connect, say that tool results follow the kubeconfig's RBAC, and whether cluster building (`K3S_PROVISIONING`) is on. While it's off, they tell the model how to enable it and not to build a cluster another way.
4. `main()` opens the stdio transport and serves requests. Everything the server prints goes to stderr, because stdout carries the protocol.

Loading the kubeconfig doesn't contact the cluster. An unreachable API server shows up as an error on the first tool call, not at startup.

## A tool call

```mermaid
sequenceDiagram
    participant C as MCP client
    participant R as call_tool
    participant K as K3sClient
    participant A as API server
    C->>R: tools/call scale_deployment {name: "web", replicas: 3}
    R->>R: namespace missing → K3S_DEFAULT_NAMESPACE
    R->>K: scale_deployment("web", "demo", 3)
    K->>A: PATCH apps/v1 …/deployments/web/scale
    A-->>K: 200, or 403 / 404
    K-->>R: dict, or raises
    R-->>C: JSON, or isError with "Error executing scale_deployment: …"
```

### Namespaces

- **List tools** (`get_pods`, `get_deployments`, `get_statefulsets`, `get_daemonsets`, `get_jobs`, `get_cronjobs`, `get_services`, `get_ingresses`, `get_configmaps`, `get_pvcs`, `get_events`, `get_resource_usage`): no namespace means **all namespaces** (`list_*_for_all_namespaces`).
- **Single-object tools**: no namespace means `K3S_DEFAULT_NAMESPACE` (default `default`). That includes `get_configmaps` when it's given a `name`, the rollout tools, and `delete_resource` for namespaced kinds. `get_resource` follows the list rule: no namespace lists all namespaces.
- **`apply_manifest`**: for namespaced kinds, uses the `namespace` argument, then the manifest's own `metadata.namespace`, then `K3S_DEFAULT_NAMESPACE`. Cluster-scoped kinds get no namespace.

### Results and errors

- JSON results come back twice: as pretty-printed JSON in a `TextContent`, for clients that only read text, and as `structuredContent`. A list becomes `{"items": [...]}`, since structured results must be objects, and any notes go in `notes`. Every tool except `get_logs` and `execute_command` declares an `outputSchema` (in `schemas.py`): exact ones for `get_pods`, `get_deployments`, `get_nodes` and `get_events`, a plain object for the rest. Logs and command output are plain text only.
- `apply_manifest` reports each document separately: `created`, `configured`, `unchanged`, or the API server's error message. One failing document doesn't stop the rest.
- Any other exception, whether an API error, unsupported kind or bad YAML, becomes an MCP error result: `isError: true` with the text `Error executing <tool>: <message>`, with the API server's message (for example `deployments.apps is forbidden: User … cannot delete …`). Arguments that don't match a tool's input schema are rejected the same way before the tool runs.
- When a result was cut, a `note:` line follows it: list calls read at most 1,000 objects (`get_pods` 500 by default), and `get_events` sorts the first 2,000 it reads.
- **Resources and prompts** (`resources.py`): five resources (`k3s://cluster/info`, `health`, `nodes`, `namespaces`, `api-resources`) and two templates (`k3s://namespaces/{namespace}/pods/{name}`, `.../events`). Each resource maps to a read tool and runs through `call_tool`, so read-only mode, RBAC, redaction and caps apply; a failure is a JSON-RPC error, since resources have no `isError`, and notes are folded into the JSON as `notes`. Three prompts (`diagnose_pod`, `check_rollout`, `namespace_changes`) give the model a tool-by-tool plan; a test checks that every tool they name exists.
- Long calls send MCP progress notifications when the client asks for them (a `progressToken`): `rollout_status` with `wait_seconds`, `wait_for`, `drain_node` (pods evicted out of the total, then pods still terminating) and `create_cluster` (six steps). Tools call `api.report_progress`, which hops from the worker thread back to the server's loop; the last updates are flushed before the result is sent.
- Each call runs on a worker thread with its own event loop (`asyncio.to_thread`), because the Kubernetes client is synchronous; the stdio loop stays free for pings, cancellations and other calls. `provision.py`'s tools are asyncio-native and stay on the main loop.

## Tools and the API calls behind them

| Tool | Kubernetes API | RBAC it needs |
|---|---|---|
| `get_pods` | `list_namespaced_pod` / `list_pod_for_all_namespaces`, with an optional label selector | `list pods` |
| `get_deployments` | `list_namespaced_deployment` / `list_deployment_for_all_namespaces` | `list deployments.apps` |
| `get_deployment` | `read_namespaced_deployment` | `get deployments.apps` |
| `get_statefulsets` | `list_namespaced_stateful_set` / `list_stateful_set_for_all_namespaces` | `list statefulsets.apps` |
| `get_daemonsets` | `list_namespaced_daemon_set` / `list_daemon_set_for_all_namespaces` | `list daemonsets.apps` |
| `get_jobs` | `list_namespaced_job` / `list_job_for_all_namespaces`; status comes from the `Complete`, `Failed` and `Suspended` conditions | `list jobs.batch` |
| `get_cronjobs` | `list_namespaced_cron_job` / `list_cron_job_for_all_namespaces` | `list cronjobs.batch` |
| `get_services` | `list_namespaced_service` / `list_service_for_all_namespaces` | `list services` |
| `get_ingresses` | `list_namespaced_ingress` / `list_ingress_for_all_namespaces` | `list ingresses.networking.k8s.io` |
| `get_configmaps` | `list_namespaced_config_map` / `list_config_map_for_all_namespaces` (keys only), or `read_namespaced_config_map` with `name` (values over 4,000 characters are truncated) | `list` or `get configmaps` |
| `get_pvcs` | `list_namespaced_persistent_volume_claim` / `list_persistent_volume_claim_for_all_namespaces` | `list persistentvolumeclaims` |
| `get_nodes` | `list_node` | `list nodes` (cluster-scoped; the built-in `view` role doesn't include it) |
| `get_namespaces` | `list_namespace` | `list namespaces` |
| `get_events` | `list_namespaced_event` / `list_event_for_all_namespaces`, with field selectors for object name, kind and type; sorted newest first | `list events` |
| `describe_pod` | `read_namespaced_pod` + `list_namespaced_event` for that pod. Environment variables are left out because they can hold credentials. | `get pods`, `list events` |
| `get_resource_usage` | `metrics.k8s.io/v1beta1` pods or nodes through `CustomObjectsApi`, plus `list_node` for node allocatable | `list pods.metrics.k8s.io` or `nodes.metrics.k8s.io` (metrics-server aggregates these into `view`), and `list nodes` |
| `get_resource` | Discovery resolves the kind, then a dynamic `get` (list with `limit` and a label selector, or one object without `managedFields`, in `K3S_DEFAULT_NAMESPACE` when no namespace is given). Literal `env` values in pod specs, pod templates and kubectl's last-applied annotation are replaced with a placeholder. Secrets are refused before any call. | `list` or `get` on that kind |
| `rollout_status` | `read_namespaced_{deployment,stateful_set,daemon_set}`, polled every 2 s up to `wait_seconds` (max 300). Done and failed follow kubectl's rules, including `ProgressDeadlineExceeded`. | `get` on that kind |
| `rollout_history` | `read_namespaced_deployment` + `list_namespaced_replica_set` by the deployment's selector, kept if owned by it, keyed by `deployment.kubernetes.io/revision` | `get deployments.apps`, `list replicasets.apps` |
| `get_cluster_info` | `VersionApi.get_code` + `list_node` + `list_namespace` | `list nodes`, `list namespaces` |
| `list_clusters` | No API call: reads the kubeconfigs in `K3S_KUBECONFIG_DIR` (skipping `*-admin.yaml`) plus `KUBECONFIG`, and returns each current context's server and namespace | none |
| `list_distributions` | No cluster call: reads K3s's release channels from `update.k3s.io` | none |
| `cluster_status` | `list_node` + `VersionApi.get_code` with the cluster's scoped kubeconfig, without switching | `list nodes` |
| `plan_cluster` | No cluster call: one SSH command per node (`ssh -o BatchMode=yes`) reading CPUs, RAM, OS, hostname, `sudo -n`, `curl`, an existing K3s, and HTTPS to `get.k3s.io` | SSH as the user (outside RBAC) |
| `create_cluster` | Over SSH: write `/etc/rancher/k3s/config.yaml` from stdin (mode 600), run the K3s installer on the first server (`cluster-init` for embedded etcd), then on further servers one at a time, then agents in parallel; read the admin kubeconfig. Then with that kubeconfig: wait for nodes Ready and CoreDNS, server-side apply the `deploy/rbac.yaml` objects, read the service account token, write both kubeconfigs (mode 600) and `<name>.cluster.json` (hosts and roles, no secrets) | root over SSH, then cluster-admin on the new cluster |
| `add_node` | Over SSH: the `plan_cluster` checks on the new machine; read `/var/lib/rancher/k3s/server/token` from a server into memory; write the new node's `config.yaml` from stdin and install the version the cluster reports (`/version`). With the admin kubeconfig: wait until the node is Ready; update `<name>.cluster.json` | root over SSH, cluster-admin |
| `remove_node` | With the admin kubeconfig: `drain_node`'s logic (on a client bound to that kubeconfig), then `delete_node`, after which K3s removes a server's etcd member. Over SSH: the uninstall script. Then update the record | cluster-admin, root over SSH |
| `etcd_snapshot` | Over SSH on the first server that answers: `k3s etcd-snapshot ls -o json`, `save --name`, `prune --name --snapshot-retention`, or `delete` | root over SSH |
| `rotate_certificates` | Over SSH, one node at a time (servers first): `k3s certificate check --output json`; stop K3s, `k3s certificate rotate`, start; with the admin kubeconfig, wait for a Ready heartbeat newer than the restart. Then read the new admin certificate and rewrite the local admin kubeconfig | root over SSH, cluster-admin |
| `upgrade_cluster` | Resolve a channel to one release from K3s's channel server. With the admin kubeconfig: each node's kubelet version. Then node by node (servers first): `drain_node`'s logic, over SSH the K3s installer with `INSTALL_K3S_VERSION`, wait for that kubelet version and a newer Ready heartbeat, uncordon | cluster-admin, root over SSH |
| `destroy_cluster` | Over SSH: find `k3s-uninstall.sh` or `k3s-agent-uninstall.sh` on each node (the dry run stops here), run them agents first, then delete the kubeconfigs and record if every node succeeded | root over SSH |
| `use_cluster` | `new_client_from_config` for that file, then `VersionApi.get_code` to check it; only on success are the API clients swapped | whatever the new file's identity has |
| `scale_deployment` | `patch_namespaced_deployment_scale` | `patch deployments.apps/scale` |
| `restart_pod` | `delete_namespaced_pod`; the owning controller re-creates it | `delete pods` |
| `execute_command` | `connect_get_namespaced_pod_exec` over a WebSocket stream, no TTY or stdin; returns the output received within `timeout_seconds` (default 60, max 600) | `create pods/exec` |
| `apply_manifest` | Per document: discovery for the kind, `get`, then a server-side apply `PATCH` (`application/apply-patch+yaml`, field manager `k3s-mcp-server`, optional `dryRun=All` and `force`) | `get` and `patch` on that kind (apply creates through `patch`) |
| `rollout_restart` | Strategic merge patch of `spec.template.metadata.annotations["kubectl.kubernetes.io/restartedAt"]` | `patch` on that kind |
| `rollout_undo` | As `rollout_history`, then a JSON patch replacing `spec.template` with the target ReplicaSet's template (minus `pod-template-hash`) | `patch deployments.apps`, `list replicasets.apps` |
| `cordon_node` / `uncordon_node` | `patch_node` setting `spec.unschedulable` | `patch nodes` (cluster-scoped; only from [`deploy/rbac-node-ops.yaml`](../deploy/rbac-node-ops.yaml)) |
| `taint_node` | `read_node`, then a merge patch of `spec.taints` guarded by `resourceVersion` | `get`, `patch nodes` (node-ops) |
| `drain_node` | `list_pod_for_all_namespaces` by `spec.nodeName`; mirror and DaemonSet pods skipped; refuses before any change if a pod has no controller or uses emptyDir (unless `force` / `delete_emptydir_data`). Then cordon and `create_namespaced_pod_eviction` per pod, retrying 429 (PodDisruptionBudget) every 5 s until `timeout_seconds`, and waits for the pods to go. `dry_run` sends evictions with `dryRun=All` and doesn't cordon. | `list pods`, `patch nodes`, `create pods/eviction` (node-ops) |
| `get_logs` | `read_namespaced_pod_log` with `tail_lines` (default 100, max 5000), `limit_bytes` (default 200 KB), `since_seconds`, `timestamps`, `previous`. For one pod, `follow_seconds` (max 120) polls every 2 s for new lines and `since_time` returns only lines after a time; both read with timestamps, compare them in nanoseconds so nothing repeats or goes missing, ignore `tail_lines` after the cursor, and end with a note giving the newest line's time. With `labels` or `workload`, `list_namespaced_pod` by that selector (a workload's `spec.selector`), then up to 10 pods | `get pods/log`, `list pods` |
| `rollout_history` / `rollout_undo` for StatefulSets and DaemonSets | `list_namespaced_controller_revision` by the workload's selector, kept if owned by it; undo sends the revision's `data` as a strategic merge patch, like kubectl | `list controllerrevisions.apps`, `patch` on that kind |
| `rollout_pause` / `rollout_resume` | Patch `spec.paused` on a Deployment | `patch deployments.apps` |
| `scale` | Discovery, then `GET` and merge `PATCH` on the kind's `/scale` subresource | `get`, `patch` on `<kind>/scale` |
| `patch_resource` | Discovery, then `PATCH` with `application/merge-patch+json`, `strategic-merge-patch+json` or `json-patch+json`, optional `dryRun=All`; returns whether `resourceVersion` moved, never the object | `get`, `patch` on that kind |
| `label_resource` / `annotate_resource` | `GET`, refuse changed keys unless `overwrite`, then a merge patch of `metadata.labels` / `annotations` (`null` removes) | `get`, `patch` on that kind |
| `trigger_cronjob` | `read_namespaced_cron_job`, then `create_namespaced_job` from `spec.jobTemplate`, owned by the CronJob and annotated `cronjob.kubernetes.io/instantiate: manual` | `get cronjobs.batch`, `create jobs.batch` |
| `suspend_cronjob` / `resume_cronjob` | Patch `spec.suspend` | `patch cronjobs.batch` |
| `wait_for` | Dynamic `GET` every 2 s up to `timeout_seconds` (max 300): a status condition, a dotted field path, or 404 for `delete` | `get` on that kind |
| `diff_manifest` | Per document: `GET` the live object, then server-side apply with `dryRun=All` (retried with `force` on a conflict, which is reported); compares the two without `status` and bookkeeping metadata. Secret data paths show no values. | `get`, `patch` on that kind |
| `can_i` / `list_permissions` / `whoami` | `SelfSubjectAccessReview`, `SelfSubjectRulesReview`, `SelfSubjectReview` (Kubernetes 1.28+) | none: every authenticated identity may ask about itself |
| `api_resources` | The dynamic client's discovery cache, minus subresources and List kinds | discovery (allowed to all authenticated users) |
| `explain` | `GET /openapi/v3`, then the group-version's schema document (cached per cluster); walks `$ref` and `allOf` down the field path | none beyond authentication |
| `cluster_health` | `GET /readyz?verbose` and `/livez?verbose`, `list_node`, `list_pod_for_all_namespaces`, Warning events | `list nodes`, `list pods`, `list events` |
| `get_hpas` · `get_pdbs` · `get_replicasets` · `get_network_policies` · `get_quotas` · `get_service_accounts` · `get_endpoints` | List calls on `autoscaling/v2`, `policy/v1`, `apps/v1`, `networking.k8s.io/v1`, core `resourcequotas` and `limitranges`, `serviceaccounts` (plus bindings when readable), `discovery.k8s.io/v1` EndpointSlices by `kubernetes.io/service-name` | `list` on each (all in `view`) |
| `get_persistent_volumes` · `get_storage_classes` · `get_roles` · `get_role_bindings` | `list_persistent_volume`, `list_storage_class`, RBAC v1 list calls | `list` on each (`k3s-mcp-cluster-reader` in `deploy/rbac.yaml`) |
| `get_secrets` | `list_namespaced_secret`; only names, types and key names leave the server | `list secrets` (only where `edit` is bound) |
| `get_helm_charts` · `set_helm_chart_values` | `helm.cattle.io/v1` HelmCharts and HelmChartConfigs, `read_namespaced_job` for each install job; setting values is a server-side apply of a HelmChartConfig | `list helmcharts`, `get jobs`; `patch helmchartconfigs` to set |
| `get_k3s_addons` · `get_etcd_snapshots` | `k3s.cattle.io/v1` Addons and ETCDSnapshotFiles | `list` on each (`k3s-mcp-cluster-reader`) |
| `get_ingressroutes` | `traefik.io/v1alpha1` (falling back to `traefik.containo.us`) IngressRoutes, IngressRouteTCPs and IngressRouteUDPs | `list` on each (`k3s-mcp-cluster-reader`) |
| `get_servicelb` | LoadBalancer services, and pods labelled `svccontroller.k3s.cattle.io/svcname` | `list services`, `list pods` |
| `get_upgrade_plans` | `upgrade.cattle.io/v1` Plans | `list plans` (`k3s-mcp-cluster-reader`) |
| `delete_resource` | Discovery resolves the kind (kind, plural, singular or short name; core and `apps` win ties, otherwise `api_version` is required), then `DELETE` with `propagationPolicy: Background` and optional `dryRun` in the body | `delete` on that kind |

[`deploy/rbac.yaml`](../deploy/rbac.yaml) grants all of the read rows cluster-wide (`view`, a node-reader role, and `k3s-mcp-cluster-reader` for volumes, storage classes, RBAC objects and the K3s, Traefik and upgrade-controller kinds) and the write rows only in namespaces bound to `edit`. Other custom resources are covered only when their CRD's ClusterRoles aggregate into `view` and `edit`: cert-manager's do. Writing K3s and Traefik kinds (`set_helm_chart_values`, say) needs a Role of your own. Cordoning, tainting and draining nodes need the opt-in [`deploy/rbac-node-ops.yaml`](../deploy/rbac-node-ops.yaml).

## Security boundary

The server holds no secrets of its own and adds no permission checks beyond the optional `K3S_READ_ONLY` switch. **The kubeconfig's RBAC is the boundary.** 21 tools change state, `execute_command` runs arbitrary commands inside containers, and `drain_node` evicts pods in every namespace, so:

- Give the server a scoped service account, not cluster-admin. See the README's [Safety](../README.md#safety) section.
- Keep tool approval on in your MCP client, so a person sees each write before it runs.
- The kubeconfig holds a bearer token. Keep it at mode `600`; deleting the `k3s-mcp-token` Secret revokes it.
- **The one exception to RBAC as the boundary is cluster building.** `plan_cluster`, `create_cluster` and `destroy_cluster` act over SSH with your key and `sudo`, so no kubeconfig limits them. They're absent unless `K3S_PROVISIONING=true`, and the SSH user and hosts you allow are the boundary. Join tokens and kubeconfigs are written to disk, never returned.

## Known limits

These are properties of the current code, not of Kubernetes:

- **`apply_manifest` needs a name.** Server-side apply addresses objects by name, so `generateName` isn't supported.
- **Log following is bounded.** MCP can't stream a tool result, so `follow_seconds` waits at most 120 s and returns what arrived (with progress as lines come in); `since_time` continues from there. Following works on one pod at a time.
- **Building is K3s-only, single control plane, with no teardown tool.** See [PROVISIONING.md](PROVISIONING.md#limits-in-this-release).
- **`drain_node` holds the call.** It retries evictions blocked by a PodDisruptionBudget for up to `timeout_seconds` (max 600), then reports what's left; the node stays cordoned.
- **Usage needs metrics-server.** K3s bundles it; on other clusters `get_resource_usage` returns *Metrics API not available* until it's installed.
- **Cancelling doesn't stop a running call.** A tool runs on a worker thread; if the client cancels, the reply is dropped but the thread finishes its current request, bounded by `K3S_REQUEST_TIMEOUT`.

## Repository layout

```
src/k3s_mcp_server/server.py   K3sClient, the core tool definitions, router, entry points
src/k3s_mcp_server/api.py      ApiCoverageMixin and the tools added in 1.7.0 (API_TOOLS, API_HANDLERS)
src/k3s_mcp_server/schemas.py  output schemas and the structured-result shape
src/k3s_mcp_server/resources.py  MCP resources and prompts
src/k3s_mcp_server/__init__.py package metadata (__version__)
deploy/rbac.yaml               least-privilege service account for the server
deploy/rbac-node-ops.yaml      optional ClusterRole for cordon_node and uncordon_node
scripts/setup.sh               checks uv, runs uv sync
scripts/test-connection.sh     exercises K3sClient against your cluster
docs/                          these guides and the README animations
```
