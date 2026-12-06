#!/usr/bin/env bash
# Disposable SSH "machines" for testing provisioning, in Docker.
#
#   tests/provisioning/harness.sh up [N]    build images, start N nodes (default 4) and a controller
#   tests/provisioning/harness.sh run CMD   run CMD in the controller, at the repo root
#   tests/provisioning/harness.sh down      remove everything
#
# Nodes are 172.30.0.11, .12, ... with user ubuntu and the key in $STATE/id_ed25519.
# The controller reaches them (and their API servers) directly; the host can't.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
STATE=${K3S_PROV_STATE:-$REPO/.provisioning}
NET=k3s-mcp-prov
PREFIX=k3s-mcp-node

up() {
  local n=${1:-4}
  mkdir -p "$STATE/keys" "$STATE/clusters"
  [ -f "$STATE/keys/id_ed25519" ] || ssh-keygen -q -t ed25519 -N '' -f "$STATE/keys/id_ed25519"
  docker build -q -t k3s-mcp-node -f "$HERE/Dockerfile.node" "$HERE" >/dev/null
  docker build -q -t k3s-mcp-controller -f "$HERE/Dockerfile.controller" "$HERE" >/dev/null
  docker network inspect $NET >/dev/null 2>&1 || docker network create --subnet 172.30.0.0/24 $NET >/dev/null
  for i in $(seq 1 "$n"); do
    docker rm -f $PREFIX-$i >/dev/null 2>&1 || true
    docker run -d --name $PREFIX-$i --hostname node-$i --network $NET --ip 172.30.0.$((10 + i)) \
      --privileged --cgroupns=private --tmpfs /run --tmpfs /run/lock --tmpfs /tmp \
      -v /lib/modules:/lib/modules:ro -v $PREFIX-$i-rancher:/var/lib/rancher -v $PREFIX-$i-kubelet:/var/lib/kubelet \
      -v "$STATE/keys:/keys:ro" k3s-mcp-node >/dev/null
  done
  docker rm -f k3s-mcp-controller >/dev/null 2>&1 || true
  docker run -d --name k3s-mcp-controller --network $NET --ip 172.30.0.10 \
    -v "$REPO:/repo" -v "$STATE/keys:/keys:ro" -v "$STATE/clusters:/clusters" \
    -v k3s-mcp-controller-venv:/venv k3s-mcp-controller sleep infinity >/dev/null
  docker exec k3s-mcp-controller sh -c 'mkdir -p ~/.ssh && cp /keys/id_ed25519 ~/.ssh/ && chmod 600 ~/.ssh/id_ed25519'
  for i in $(seq 1 "$n"); do
    for _ in $(seq 1 30); do
      docker exec k3s-mcp-controller ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=2 \
        ubuntu@172.30.0.$((10 + i)) true 2>/dev/null && break
      sleep 1
    done
  done
  echo "nodes: $(seq -s ' ' -f '172.30.0.%g' 11 $((10 + n)))"
}

run() { docker exec -w /repo -e K3S_KUBECONFIG_DIR=/clusters k3s-mcp-controller "$@"; }

down() {
  docker ps -aq --filter "name=$PREFIX-" --filter name=k3s-mcp-controller | xargs -r docker rm -f >/dev/null
  docker volume ls -q --filter "name=$PREFIX-" | xargs -r docker volume rm >/dev/null || true
  docker network rm $NET >/dev/null 2>&1 || true
  rm -rf "$STATE/clusters"
}

cmd=${1:-}; shift || true
case "$cmd" in
  up) up "$@" ;;
  run) run "$@" ;;
  down) down ;;
  *) sed -n '2,10p' "$0"; exit 1 ;;
esac
