#!/usr/bin/env bash
# Inject each scenario after a reset and capture the resulting signals (lab calibration).
set -u
cd "$(dirname "$0")/.."
OUT=${OUT:-evals/reports/calibration}
mkdir -p "$OUT"
L="uv run -q --project lab python scripts/labctl.py"
for s in "$@"; do
  echo "=== $s $(date +%T)"
  $L reset > "$OUT/$s.reset.json"
  sleep "${WARMUP:-60}"
  $L fault "$s" > "$OUT/$s.inject.txt" 2>&1
  sleep "${SETTLE:-75}"
  {
    echo "### $s"
    $L watch --seconds 1
    echo "### error logs (last 2m)"
    curl -s -G "localhost:3100/loki/api/v1/query_range" \
      --data-urlencode 'query=sum by (service) (count_over_time({env="lab", level=~"error|critical|fatal|warning"}[2m]))' \
      --data-urlencode "start=$(( $(date +%s) - 10 ))000000000" --data-urlencode "step=60" | head -c 600; echo
    curl -s -G "localhost:3100/loki/api/v1/query_range" \
      --data-urlencode 'query={env="lab", level=~"error|critical|fatal|warning"}' --data-urlencode "limit=6" \
      --data-urlencode "start=$(( $(date +%s) - 90 ))000000000" | uv run --no-project --python 3.12 python -c "import json,sys; d=json.load(sys.stdin); [print('  ', s['stream'].get('service'), v[1][:260]) for s in d['data']['result'] for v in s['values'][:2]]"
  } > "$OUT/$s.signals.txt" 2>&1
done
$L reset > /dev/null
echo "done $(date +%T)"
