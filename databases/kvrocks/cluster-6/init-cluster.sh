#!/usr/bin/env bash
# 初始化 Kvrocks 6 节点 (3M3S) 集群槽位拓扑 (先显式写入确定性节点 ID, 再下发拓扑)
set -euo pipefail

CLUSTER_HOST="${1:-127.0.0.1}"
PORTS=(6379 6380 6381 6382 6383 6384)
IDS=()

for idx in "${!PORTS[@]}"; do
  port="${PORTS[$idx]}"
  until redis-cli -h "${CLUSTER_HOST}" -p "${port}" PING >/dev/null 2>&1; do
    sleep 0.5
  done
  nid="$(printf '%040x' "$((idx + 1))")"
  redis-cli -h "${CLUSTER_HOST}" -p "${port}" CLUSTERX SETNODEID "${nid}" >/dev/null
  IDS+=("${nid}")
done

TOPOLOGY="$(cat <<EOF
${IDS[0]} ${CLUSTER_HOST} 6379 master - 0-5460
${IDS[1]} ${CLUSTER_HOST} 6380 master - 5461-10922
${IDS[2]} ${CLUSTER_HOST} 6381 master - 10923-16383
${IDS[3]} ${CLUSTER_HOST} 6382 slave ${IDS[0]}
${IDS[4]} ${CLUSTER_HOST} 6383 slave ${IDS[1]}
${IDS[5]} ${CLUSTER_HOST} 6384 slave ${IDS[2]}
EOF
)"

for port in "${PORTS[@]}"; do
  redis-cli -h "${CLUSTER_HOST}" -p "${port}" CLUSTERX SETNODES "${TOPOLOGY}" 1 >/dev/null
done

for _ in $(seq 1 30); do
  info="$(redis-cli -h "${CLUSTER_HOST}" -p 6379 CLUSTER INFO 2>/dev/null || true)"
  if echo "${info}" | grep -q "cluster_state:ok" && echo "${info}" | grep -q "cluster_slots_assigned:16384"; then
    echo "kvrocks cluster-6 initialized on ${CLUSTER_HOST}:6379-6384"
    exit 0
  fi
  sleep 0.5
done

echo "kvrocks cluster-6 failed to converge on ${CLUSTER_HOST}:6379-6384" >&2
exit 1
