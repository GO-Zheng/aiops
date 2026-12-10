#!/usr/bin/env bash
# 初始化 Kvrocks 6 节点 (3M3S) 集群槽位拓扑
set -euo pipefail

CLUSTER_HOST="${1:-127.0.0.1}"
PORTS=(6379 6380 6381 6382 6383 6384)
IDS=()

for port in "${PORTS[@]}"; do
  until redis-cli -h "${CLUSTER_HOST}" -p "${port}" PING >/dev/null 2>&1; do
    sleep 1
  done
  nid="$(redis-cli -h "${CLUSTER_HOST}" -p "${port}" CLUSTERX MYID | tr -d '\r')"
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

echo "kvrocks cluster-6 initialized on ${CLUSTER_HOST}:6379-6384"
