#!/usr/bin/env python3
"""独立测量数据目录的卷上新增实占峰值（st_blocks 口径 + df 口径）。

演练脚本会在每个检查点调用同口径采样并写 disk-peak.json；本工具供交付前
人工复核：

    python3 tools/measure_disk.py --data-dir data --out evidence/disk-final.json
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from calib.config import DISK_BUDGET_BYTES  # noqa: E402
from calib.store import dir_accounting  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--out")
    args = ap.parse_args()

    root = Path(args.data_dir)
    acc = dir_accounting(root)
    usage = shutil.disk_usage(root)
    report = {
        "data_dir": str(root.resolve()),
        "accounting": acc,
        "disk_usage": {"total_bytes": usage.total, "used_bytes": usage.used,
                       "free_bytes": usage.free},
        "budget_bytes": DISK_BUDGET_BYTES,
        "peak_allocated_mib": round(acc["allocated_bytes"] / (1024 * 1024), 3),
        "peak_apparent_mib": round(acc["apparent_bytes"] / (1024 * 1024), 3),
        "within_65mib_budget": acc["allocated_bytes"] <= DISK_BUDGET_BYTES,
        "headroom_bytes": DISK_BUDGET_BYTES - acc["allocated_bytes"],
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    return 0 if report["within_65mib_budget"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
