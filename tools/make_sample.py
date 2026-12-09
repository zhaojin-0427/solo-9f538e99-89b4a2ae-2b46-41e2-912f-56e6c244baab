#!/usr/bin/env python3
"""生成 64 MiB 确定性校准样表（16384 × 4096 B）。

示例：
    python3 tools/make_sample.py --out data/table.bin
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from calib import tablefmt  # noqa: E402
from calib.config import BLOCK_SIZE, TABLE_BLOCKS  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 64 MiB 校准样表")
    ap.add_argument("--out", required=True, help="输出表文件路径")
    ap.add_argument("--blocks", type=int, default=TABLE_BLOCKS)
    ap.add_argument("--block-size", type=int, default=BLOCK_SIZE)
    args = ap.parse_args()

    out = Path(args.out)
    sha = tablefmt.write_sample_table(out, blocks=args.blocks, block_size=args.block_size)
    size = out.stat().st_size
    print(f"[make-sample] {out}")
    print(f"[make-sample] blocks={args.blocks} block_size={args.block_size} bytes={size}")
    print(f"[make-sample] sha256={sha}")
    if size != args.blocks * args.block_size:
        print("[make-sample] ERROR: size mismatch", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
