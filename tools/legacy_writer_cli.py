#!/usr/bin/env python3
"""用与 Flask 路由完全相同的 ``calib.legacy.legacy_write_block`` 复现三笔错写。

三笔：
  1) block=1000, tag=BAD-A, 客户端序号 1
  2) block=1000, tag=BAD-B, 客户端序号 2   <- 与第 1 笔更正同一块
  3) block=2000, tag=BAD-C, 客户端序号 3

该脚本通常在 strace 下运行（见 tools/strace_repro.sh），用于拿到
openat(O_APPEND) + write(4096) 且无块偏移寻址的系统调用证据。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from calib import legacy, tablefmt  # noqa: E402

WRITES = [
    (1000, "BAD-A", 1),
    (1000, "BAD-B", 2),  # 两笔更正同一块：1000
    (2000, "BAD-C", 3),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--table", required=True)
    args = ap.parse_args()

    table = Path(args.table)
    receipts = []
    for block, tag, seq in WRITES:
        payload = tablefmt.make_block(block, tag=tag, seq=seq)
        receipt = legacy.legacy_write_block(table, block, payload)
        receipt["client_tag"] = tag
        receipt["client_seq"] = seq
        receipts.append(receipt)
    print(json.dumps(receipts, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
