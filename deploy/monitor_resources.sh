#!/usr/bin/env bash
set -euo pipefail

METRICS_DIR="${GMP_METRICS_DIR:-/opt/git-my-parts/data/metrics}"
mkdir -p "$METRICS_DIR"

MONTH="$(date -u +%Y%m)"
CSV_FILE="$METRICS_DIR/resource_${MONTH}.csv"

if [[ ! -f "$CSV_FILE" ]]; then
  echo "timestamp_utc,load_1m,load_5m,mem_used_mb,mem_avail_mb,swap_used_mb,gmp_server_mb,gmp_crawl_active,docker_mb,disk_used_pct" > "$CSV_FILE"
fi

TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
read -r LOAD_1M LOAD_5M _ < /proc/loadavg

read -r MEM_USED_MB MEM_AVAIL_MB SWAP_USED_MB < <(
  awk '
    /^MemTotal:/     { mt = $2 }
    /^MemAvailable:/ { ma = $2 }
    /^SwapTotal:/    { st = $2 }
    /^SwapFree:/     { sf = $2 }
    END {
      printf "%.1f %.1f %.1f\n", (mt - ma) / 1024, ma / 1024, (st - sf) / 1024
    }
  ' /proc/meminfo
)

service_mem_mb() {
  local unit="$1"
  local bytes
  bytes="$(systemctl show -p MemoryCurrent --value "$unit" 2>/dev/null || echo 0)"
  if [[ "$bytes" =~ ^[0-9]+$ ]]; then
    awk -v b="$bytes" 'BEGIN { printf "%.1f", b / 1048576 }'
  else
    echo "0.0"
  fi
}

GMP_SERVER_MB="$(service_mem_mb gmp-server.service)"
DOCKER_MB="$(service_mem_mb docker.service)"
if systemctl is-active --quiet gmp-crawl.service 2>/dev/null; then
  GMP_CRAWL_ACTIVE=1
else
  GMP_CRAWL_ACTIVE=0
fi

DISK_USED_PCT="$(df -P / | awk 'NR==2 { gsub(/%/, "", $5); print $5 }')"

echo "${TS},${LOAD_1M},${LOAD_5M},${MEM_USED_MB},${MEM_AVAIL_MB},${SWAP_USED_MB},${GMP_SERVER_MB},${GMP_CRAWL_ACTIVE},${DOCKER_MB},${DISK_USED_PCT}" >> "$CSV_FILE"

find "$METRICS_DIR" -name 'resource_*.csv' -mtime +35 -delete 2>/dev/null || true
