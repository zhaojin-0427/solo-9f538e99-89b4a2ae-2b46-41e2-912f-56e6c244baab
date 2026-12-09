#!/usr/bin/env bash
# 在 strace 下用生产同款 legacy 代码复现三笔错写，并生成读回定位报告。
#
# 可用环境变量：
#   STRACE        strace 可执行文件（默认取 PATH 中的 strace）
#   CALIB_TABLE   目标表（默认 <repo>/data/table.bin）
#   EVIDENCE_DIR  证据目录（默认 <repo>/evidence）
#
# 本机无 root 时，可用解包的 strace + 其 libunwind：
#   STRACE=/workspace/.toolchain/bin/strace bash tools/strace_repro.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TABLE="${CALIB_TABLE:-$ROOT/data/table.bin}"
EVID="${EVIDENCE_DIR:-$ROOT/evidence}"
STRACE_BIN="${STRACE:-$(command -v strace || true)}"
PY="${PYTHON:-python3}"

mkdir -p "$EVID" "$(dirname "$TABLE")"

if [ -z "$STRACE_BIN" ]; then
  echo "[strace-repro] 未找到 strace（PATH 中没有，且未设置 STRACE）" >&2
  echo "[strace-repro] Debian/Ubuntu: apt-get install -y strace" >&2
  exit 2
fi

NOMINAL=$((64 * 1024 * 1024))
SIZE="$(stat -c%s "$TABLE" 2>/dev/null || echo 0)"
if [ "$SIZE" != "$NOMINAL" ]; then
  echo "[strace-repro] 重建干净的 64 MiB 样表: $TABLE (current size=$SIZE)"
  "$PY" "$ROOT/tools/make_sample.py" --out "$TABLE"
fi

LOG="$EVID/strace-legacy.log"
echo "[strace-repro] strace=$STRACE_BIN"
echo "[strace-repro] table=$TABLE"
echo "[strace-repro] trace -> $LOG"

# -f 跟踪线程/子进程；只留定位所需调用；-s 192 足以看到块头 magic/block/tag。
"$STRACE_BIN" -f -tt \
  -e trace=openat,creat,lseek,pread64,pwrite64,write,ftruncate,fsync,statx,newfstatat \
  -s 192 -o "$LOG" \
  "$PY" "$ROOT/tools/legacy_writer_cli.py" --table "$TABLE" \
  | tee "$EVID/legacy-writer-receipts.json"

"$PY" "$ROOT/tools/readback_check.py" --table "$TABLE" \
  --out "$EVID/readback-before-fix.txt" \
  --json-out "$EVID/readback-before-fix.json"

echo "[strace-repro] 完成。关键证据："
grep -nE 'O_APPEND|CALBLK01' "$LOG" | head -40 || true
