#!/usr/bin/env bash
# 一键等待服务就绪并运行端到端演练（纯标准库，宿主机执行）。
#
# 对 Docker Compose 部署（默认 http://127.0.0.1:8080，数据在命名卷内）：
#   bash tools/run_drill.sh
# 对本机直跑（数据目录在仓库 data/，可做宿主机 st_blocks 口径计量）：
#   DATA_DIR="$PWD/data" bash tools/run_drill.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE_URL="${BASE_URL:-http://127.0.0.1:8080}"
EVIDENCE_DIR="${EVIDENCE_DIR:-$ROOT/evidence}"
PY="${PYTHON:-python3}"

echo "[run-drill] waiting for $BASE_URL/api/healthz ..."
for i in $(seq 1 90); do
  if curl -fsS --max-time 3 "$BASE_URL/api/healthz" >/dev/null 2>&1; then
    echo "[run-drill] service ready after ${i}s"
    break
  fi
  sleep 1
  if [ "$i" -eq 90 ]; then
    echo "[run-drill] service not ready; start it with: docker compose up --build" >&2
    exit 3
  fi
done

ARGS=(--base-url "$BASE_URL" --evidence-dir "$EVIDENCE_DIR")
if [ -n "${DATA_DIR:-}" ]; then
  ARGS+=(--data-dir "$DATA_DIR")
fi
# 默认带 --reset（演练脚本默认开启）；如要保留现状可设 RESET=0
if [ "${RESET:-1}" != "1" ]; then
  ARGS+=(--no-reset)
fi

"$PY" "$ROOT/drill/drill.py" "${ARGS[@]}" 2>&1 | tee "$EVIDENCE_DIR/drill-transcript.log"
