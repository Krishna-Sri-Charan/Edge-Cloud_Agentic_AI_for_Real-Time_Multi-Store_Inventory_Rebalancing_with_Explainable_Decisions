#!/usr/bin/env bash
# Start the whole system locally: cloud + 3 edge nodes + dashboard.
# Usage:  ./scripts/run_local_demo.sh [days] [tick_seconds]
# Stop everything with Ctrl-C.

set -euo pipefail
cd "$(dirname "$0")/.."

DAYS="${1:-30}"
TICK="${2:-2}"
PORT="${PORT:-8000}"
export CLOUD_URL="${CLOUD_URL:-http://127.0.0.1:$PORT}"
export NO_PROXY="127.0.0.1,localhost"

if [ ! -f data/sales_history.csv ]; then
  echo ">> generating sales history"
  python -m simulation.generate_data
fi
if [ ! -f ml_models/artifacts/forecaster.joblib ]; then
  echo ">> training forecaster"
  python -m ml_models.train_forecaster
fi

PIDS=()
cleanup() {
  echo; echo ">> shutting down"
  for pid in "${PIDS[@]:-}"; do kill "$pid" 2>/dev/null || true; done
  wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo ">> starting cloud service on port $PORT"
uvicorn cloud_service.main:app --host 0.0.0.0 --port "$PORT" > logs_cloud.txt 2>&1 &
PIDS+=($!)

echo ">> waiting for the cloud to come up"
for _ in $(seq 1 30); do
  if curl -sf "$CLOUD_URL/health" > /dev/null; then break; fi
  sleep 1
done
curl -sf "$CLOUD_URL/health" > /dev/null || { echo "cloud failed to start - see logs_cloud.txt"; exit 1; }

for STORE in S1 S2 S3; do
  echo ">> starting edge node $STORE"
  python -m edge_service.main --store-id "$STORE" --days "$DAYS" --tick-seconds "$TICK" \
    > "logs_edge_$STORE.txt" 2>&1 &
  PIDS+=($!)
done

echo ">> starting dashboard on http://localhost:8501"
streamlit run dashboard/app.py --server.headless true > logs_dashboard.txt 2>&1 &
PIDS+=($!)

echo
echo "=============================================================="
echo " dashboard : http://localhost:8501"
echo " API docs  : $CLOUD_URL/docs"
echo " edge logs : tail -f logs_edge_S1.txt"
echo " running $DAYS simulated days at ${TICK}s per day"
echo "=============================================================="
echo

tail -f logs_edge_S1.txt
