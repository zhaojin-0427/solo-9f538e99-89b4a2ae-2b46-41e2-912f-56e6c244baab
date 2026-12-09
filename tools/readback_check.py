#!/usr/bin/env python3
"""读回字节核查：定位旧模式错写。

输出：
  1. 表长与标称 64 MiB 的差值（文件是否变长）；
  2. 目标块（默认 1000/2000/3000/4000）在前缀中的字节是否仍是原始样表；
  3. 64 MiB 之后的每个 4 KiB 尾部槽位：块头解析（magic/block/tag/seq/CRC）
     与载荷 SHA-256，证明错写载荷按顺序堆在 EOF。

可输出文本报告（--out）或 JSON（--json）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from calib import tablefmt  # noqa: E402
from calib.config import BLOCK_SIZE, TABLE_SIZE  # noqa: E402


def inspect(table: Path, target_blocks: list[int]) -> dict:
    size = table.stat().st_size
    tail_bytes = max(0, size - TABLE_SIZE)
    tail_slots = tail_bytes // BLOCK_SIZE

    targets = []
    with open(table, "rb") as f:
        for b in target_blocks:
            f.seek(b * BLOCK_SIZE)
            raw = f.read(BLOCK_SIZE)
            expected = tablefmt.sample_block(b)
            info = tablefmt.parse_block(raw)
            targets.append({
                "block": b,
                "offset": b * BLOCK_SIZE,
                "prefix_sha256": hashlib.sha256(raw).hexdigest(),
                "original_sha256": hashlib.sha256(expected).hexdigest(),
                "unchanged_vs_sample": raw == expected,
                "header_tag": info["tag"],
                "header_magic_ok": info["magic_ok"],
                "header_crc_ok": info["crc_ok"],
            })

    slots = []
    with open(table, "rb") as f:
        for i in range(tail_slots):
            off = TABLE_SIZE + i * BLOCK_SIZE
            f.seek(off)
            buf = f.read(BLOCK_SIZE)
            info = tablefmt.parse_block(buf)
            slots.append({
                "tail_slot": i,
                "offset": off,
                "sha256": hashlib.sha256(buf).hexdigest(),
                "magic_ok": info["magic_ok"],
                "crc_ok": info["crc_ok"],
                "block_id": info["block_id"],
                "tag": info["tag"],
                "record_seq": info["record_seq"],
            })

    return {
        "table": str(table),
        "size_bytes": size,
        "nominal_bytes": TABLE_SIZE,
        "growth_bytes": size - TABLE_SIZE,
        "growth_kiB": (size - TABLE_SIZE) / 1024,
        "tail_slot_count": tail_slots,
        "target_blocks": targets,
        "tail_slots": slots,
    }


def render_text(rep: dict) -> str:
    lines = []
    lines.append("=== 读回字节定位报告 ===")
    lines.append(f"table            : {rep['table']}")
    lines.append(f"size             : {rep['size_bytes']} bytes")
    lines.append(f"nominal 64 MiB   : {rep['nominal_bytes']} bytes")
    lines.append(f"growth           : +{rep['growth_bytes']} bytes "
                 f"(+{rep['growth_kiB']:.1f} KiB), tail 4KiB slots={rep['tail_slot_count']}")
    lines.append("")
    lines.append("--- 目标块在前缀中的读回（旧故障：应仍是原始系数） ---")
    for t in rep["target_blocks"]:
        lines.append(
            f"block {t['block']:>5} @offset {t['offset']:>9}  "
            f"unchanged_vs_sample={t['unchanged_vs_sample']}  "
            f"tag={t['header_tag']!r} magic_ok={t['header_magic_ok']} crc_ok={t['header_crc_ok']}"
        )
        lines.append(f"        read_sha={t['prefix_sha256']}")
        lines.append(f"        orig_sha={t['original_sha256']}")
    lines.append("")
    lines.append("--- 文件尾部 4 KiB 错写槽位（载荷真实落点） ---")
    for s in rep["tail_slots"]:
        lines.append(
            f"slot {s['tail_slot']} @offset {s['offset']:>9}  -> intended block "
            f"{s['block_id']} tag={s['tag']!r} seq={s['record_seq']} "
            f"magic_ok={s['magic_ok']} crc_ok={s['crc_ok']}"
        )
        lines.append(f"        payload_sha={s['sha256']}")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--table", required=True)
    ap.add_argument("--out", help="文本报告输出路径")
    ap.add_argument("--json-out", help="JSON 结果输出路径")
    ap.add_argument("--target-blocks", type=int, nargs="*", default=[1000, 2000, 3000, 4000])
    args = ap.parse_args()

    rep = inspect(Path(args.table), args.target_blocks)
    text = render_text(rep)
    print(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
