#!/usr/bin/env bash
# Run the Kubernetes variant locally on k3s inside Docker (no extra tools besides docker + kubectl).
#   ./scripts/k8s_local.sh up       # create cluster, side-load images, apply the local overlay
#   ./scripts/k8s_local.sh forward  # port-forward API (18000), Grafana (13000), lab platform (18090)
#   ./scripts/k8s_local.sh down     # delete the cluster
# Stop the Docker Compose stack first: both together need more than 8 GB.
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER=incident-agents-k3s
K3S_IMAGE=rancher/k3s:v1.31.4-k3s1
KUBECONFIG_FILE="$PWD/infra/kubernetes/overlays/local/secrets/kubeconfig"
export KUBECONFIG="$KUBECONFIG_FILE"

up() {
  if ! docker ps -a --format '{{.Names}}' | grep -qx "$CLUSTER"; then
    docker run -d --name "$CLUSTER" --privileged --restart unless-stopped -p 6443:6443 \
      "$K3S_IMAGE" server --disable traefik --tls-san 127.0.0.1 >/dev/null
  fi
  echo "waiting for the API server..."
  until docker exec "$CLUSTER" kubectl get nodes >/dev/null 2>&1; do sleep 2; done
  mkdir -p "$(dirname "$KUBECONFIG_FILE")"
  docker exec "$CLUSTER" cat /etc/rancher/k3s/k3s.yaml > "$KUBECONFIG_FILE"

  echo "building and side-loading images..."
  docker compose build >/dev/null
  images=$(docker images --format '{{.Repository}}:{{.Tag}}' | grep -E '^(incident-agents-lab/|incident-agents/control-plane)' | sort -u)
  # shellcheck disable=SC2086
  docker save $images | docker exec -i "$CLUSTER" ctr -n k8s.io images import - >/dev/null

  python scripts/k8s_secrets.py
  kubectl apply -k infra/kubernetes/overlays/local
  kubectl -n incident-agents-lab rollout status statefulset/shop-db --timeout=600s
  for d in gateway auth catalog checkout payment lab-platform; do kubectl -n incident-agents-lab rollout status deploy/$d --timeout=300s; done
  for d in incident-agents-api incident-agents-orchestrator incident-agents-worker incident-agents-executor; do kubectl -n incident-agents rollout status deploy/$d --timeout=300s; done
  echo "ready. run: $0 forward"
}

forward() {
  kubectl -n incident-agents port-forward svc/incident-agents-api 18000:8000 &
  kubectl -n incident-agents-observability port-forward svc/grafana 13000:3000 &
  kubectl -n incident-agents-lab port-forward svc/lab-platform 18090:8090 &
  echo "API http://localhost:18000  Grafana http://localhost:13000  lab platform http://localhost:18090"
  wait
}

down() {
  docker rm -f "$CLUSTER"
}

"${1:-up}"
