"""整表核验引擎：把仪器带回的 64 MiB 表与“已确认版本链”逐字节比对。

业务语义（校准员没有版本号，只能靠字节匹配找回回执序号）
--------------------------------------------------------
- 回执序号 ``0`` 永远对应原始表：``table.bin`` 的前 ``TABLE_SIZE`` 字节
  （确定性 64 MiB 样表，SHA-256 见 ``data/base.sha256``）。
- ``overlay/journal.jsonl`` 中每一笔 ``kind=correction`` 的已确认更正都有
  全局递增的 ``seq``，它就是该笔更正回执的序号（与
  ``POST /api/corrections`` 返回的 ``receipt.seq`` 一致）。
- 按 seq 顺序重放全部已确认更正（同块取 seq 最大者），每一笔更正之后的
  逻辑整表就是一个“版本”：版本 ``v`` = 原表 + 所有 ``seq <= v`` 的更正
  覆盖（同块最后一笔已确认）。
- 核验上传表 U 时，按 **seq 从小到大** 找第一个与 U 逐字节相同的版本，
  返回它的回执序号；原表匹配返回 ``0``。
- 各块即使都曾在某笔更正中出现过，只要历史上从未有一个版本让这些块
  **同时**处于该组合，就没有任何版本与 U 相同 => 无匹配。本引擎比对的
  正是“累计版本快照”，而不是“每块各自的最新载荷”，所以该情形自然判无匹配。

并发与快照时点
--------------
候选版本链在视图层“开始接收上传之前”通过 :meth:`Store.snapshot_version_chain`
固化（持有存储短锁读取 journal 前缀与 ``store.seq`` 水位）。64 MiB 上传
（可能被慢速链路拖很久）与逐块比对都在锁外进行，因此上传期间新确认的
更正照常落账、不被阻塞；但它们的 seq 高于本次快照水位，**不参与本次核验**。
下一次核验（或重启后）自然能查到新序号；journal 与块载荷均在数据卷上，
服务/容器重启后同一旧表仍匹配同一回执序号。

内存预算
--------
上传体按 4 KiB 块流式读取；每个表块只与该块在各候选版本中的“期望字节组”
比较（同一生效来源的版本合并为一组，每组一次 4 KiB ``memcmp``）。任意
时刻驻留内存的只有数个 4 KiB 缓冲与 O(版本数) 的存活标记，**不会**把
64 MiB 上传表或任何版本整表读入内存，核验期间进程 RSS 增量远低于 32 MiB。
"""
from __future__ import annotations

import bisect
import hashlib
import json
import os
from pathlib import Path
from typing import Any, BinaryIO

from .config import BLOCK_SIZE, TABLE_BLOCKS, TABLE_SIZE


class VerifyLengthError(Exception):
    """上传字节数不是恰好 64 MiB。"""

    def __init__(self, expected: int, received: int):
        super().__init__(
            f"calibration table length mismatch: expected {expected} bytes "
            f"(64 MiB), received {received}"
        )
        self.expected = expected
        self.received = received


def snapshot_version_chain(store: Any) -> dict[str, Any]:
    """在“服务开始接收上传”的瞬间固化已确认版本链。

    必须在读取请求体之前调用。短持存储事务锁，保证读到的 journal 前缀与
    ``store.seq`` 水位一致（更正提交全程在同一把锁内）。返回的结构在之后
    的流式比对中只读使用，上传期间的新更正不会改变它。
    """
    with store._tx():  # noqa: SLF001 - 与 Store 同一包内的协作接口
        watermark = int(store.seq)
        records: list[dict[str, Any]] = []
        journal = store.journal_path
        if journal.exists():
            with open(journal, "r", encoding="utf-8") as j:
                for line in j:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        # 与 Store._rebuild_from_journal 相同的容错：跳过半行
                        continue
                    if rec.get("kind") != "correction":
                        continue
                    try:
                        seq = int(rec["seq"])
                        block = int(rec["block"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if 0 <= block < TABLE_BLOCKS and seq <= watermark:
                        records.append(rec)
        records.sort(key=lambda r: int(r["seq"]))

        # 版本序号序列：0（原始表）+ 每笔已确认更正的回执 seq（升序）
        versions: list[int] = [0]
        chains: dict[int, list[tuple[int, Path]]] = {}
        for rec in records:
            seq = int(rec["seq"])
            block = int(rec["block"])
            versions.append(seq)
            rel = rec.get("file")
            if rel:
                payload_path = store.data_dir / str(rel)
            else:  # 极端旧记录缺 file 字段时按命名约定推导
                payload_path = (
                    store.blocks_dir / f"{seq:06d}-b{block}.bin"
                )
            chains.setdefault(block, []).append((seq, payload_path))
        for chain in chains.values():
            chain.sort(key=lambda item: item[0])

    return {
        "watermark_seq": watermark,
        "versions": versions,
        "records": records,
        "chains": chains,
    }


def _read_exact_block(stream: BinaryIO) -> bytes:
    """从流中读满一个 4 KiB 块；EOF 提前返回短字节（由调用方判长度）。"""
    buf = bytearray(BLOCK_SIZE)
    view = memoryview(buf)
    got = 0
    while got < BLOCK_SIZE:
        chunk = stream.read(BLOCK_SIZE - got)
        if not chunk:
            break
        view[got:got + len(chunk)] = chunk
        got += len(chunk)
    if got == BLOCK_SIZE:
        return bytes(buf)
    return bytes(buf[:got])


def version_brief(records: list[dict[str, Any]], seq: int) -> dict[str, Any] | None:
    if seq == 0:
        return {
            "seq": 0,
            "receipt_seq": 0,
            "kind": "original",
            "block": None,
            "tag": "ORIGINAL",
            "source": "original-table-prefix",
            "ts": None,
            "sha256": None,
        }
    for rec in records:
        if int(rec["seq"]) == seq:
            return {
                "seq": seq,
                "receipt_seq": seq,
                "kind": "correction",
                "block": int(rec["block"]),
                "tag": rec.get("tag", ""),
                "source": rec.get("source", ""),
                "ts": rec.get("ts"),
                "sha256": rec.get("sha256"),
                "file": rec.get("file"),
            }
    return None


def verify_stream(
    store: Any,
    stream: BinaryIO,
    chain: dict[str, Any],
) -> dict[str, Any]:
    """流式比对上传整表与版本链，返回核验结果字典。

    长度不符抛 :class:`VerifyLengthError`；存储载荷缺失/损坏抛 ``OSError``。
    """
    versions: list[int] = chain["versions"]
    records: list[dict[str, Any]] = chain["records"]
    chains: dict[int, list[tuple[int, Path]]] = chain["chains"]
    alive = [True] * len(versions)

    digest = hashlib.sha256()
    received = 0

    table_fd = os.open(str(store.table_path), os.O_RDONLY)
    try:
        for block in range(TABLE_BLOCKS):
            uploaded = _read_exact_block(stream)
            if len(uploaded) < BLOCK_SIZE:
                received += len(uploaded)
                raise VerifyLengthError(TABLE_SIZE, received)
            received += BLOCK_SIZE
            digest.update(uploaded)

            base = os.pread(table_fd, BLOCK_SIZE, block * BLOCK_SIZE)
            if len(base) != BLOCK_SIZE:
                raise OSError(
                    f"base table short read at block {block}: "
                    f"got {len(base)} of {BLOCK_SIZE}"
                )

            chain_block = chains.get(block)
            if not chain_block:
                # 该块在快照水位前从未被更正：所有版本在此块都期望原表字节
                if uploaded != base:
                    for i in range(len(versions)):
                        alive[i] = False
                continue

            chain_seqs = [seq for seq, _path in chain_block]

            # 基础组：版本 seq < 该块第一笔更正 seq => 期望原表块
            base_end = bisect.bisect_left(versions, chain_seqs[0])
            if base_end > 0 and uploaded != base:
                for i in range(base_end):
                    alive[i] = False

            # 每个更正载荷组：[该笔 seq 在 versions 中的下标, 下一笔同块更正下标)
            for idx, (seq, payload_path) in enumerate(chain_block):
                start = bisect.bisect_left(versions, seq)
                if idx + 1 < len(chain_block):
                    end = bisect.bisect_left(versions, chain_block[idx + 1][0])
                else:
                    end = len(versions)
                try:
                    expected = Path(payload_path).read_bytes()
                except OSError as exc:
                    raise OSError(
                        f"无法读取已确认更正载荷 {payload_path}: {exc}"
                    ) from exc
                if len(expected) != BLOCK_SIZE:
                    raise OSError(
                        f"更正载荷 {payload_path} 长度 {len(expected)} "
                        f"!= {BLOCK_SIZE}"
                    )
                if uploaded != expected:
                    for j in range(start, end):
                        alive[j] = False

        # 恰好读完 16384 个块；若还有尾随字节说明整表超长。
        trailing = stream.read(1)
        if trailing:
            raise VerifyLengthError(TABLE_SIZE, TABLE_SIZE + 1)
    finally:
        os.close(table_fd)

    matched_seqs = [versions[i] for i, ok in enumerate(alive) if ok]
    upload_sha = digest.hexdigest()

    if matched_seqs:
        earliest = matched_seqs[0]  # versions 升序，第一个存活即最早匹配
        brief = version_brief(records, earliest)
        if earliest == 0:
            message = (
                "逐字节匹配：上传表就是永不改变的原始 64 MiB 样表，"
                "原表回执序号记为 0。"
            )
        else:
            extra = ""
            if brief and brief.get("tag"):
                extra = f"（块 {brief['block']}，标签 {brief['tag']}）"
            message = (
                f"逐字节匹配：与最早一版已确认表相同，对应回执序号 "
                f"{earliest}{extra}。"
            )
        return {
            "ok": True,
            "match": True,
            "matched": True,
            "found": True,
            "code": "match",
            "receipt_seq": earliest,
            "earliest_receipt_seq": earliest,
            "version_seq": earliest,
            "receipt_no": f"{earliest:06d}" if earliest else "000000",
            "matched_seqs": matched_seqs,
            "snapshot_seq": chain["watermark_seq"],
            "candidate_versions": len(versions),
            "checked_blocks": TABLE_BLOCKS,
            "block_size": BLOCK_SIZE,
            "expected_bytes": TABLE_SIZE,
            "upload_bytes": received,
            "upload_sha256": upload_sha,
            "earliest_version": brief,
            "message": message,
        }

    return {
        "ok": True,
        "match": False,
        "matched": False,
        "found": False,
        "code": "no_match",
        "receipt_seq": None,
        "earliest_receipt_seq": None,
        "version_seq": None,
        "receipt_no": None,
        "matched_seqs": [],
        "snapshot_seq": chain["watermark_seq"],
        "candidate_versions": len(versions),
        "checked_blocks": TABLE_BLOCKS,
        "block_size": BLOCK_SIZE,
        "expected_bytes": TABLE_SIZE,
        "upload_bytes": received,
        "upload_sha256": upload_sha,
        "earliest_version": None,
        "message": (
            "无匹配：上传的 64 MiB 表与服务开始接收时已确认的全部版本"
            f"（回执序号 0..{chain['watermark_seq']}，共 {len(versions)} 版）"
            "均不逐字节相同。即使各块都曾分别出现过，只要它们从未在同一版"
            "本表中同时生效，就不会匹配任何回执序号。"
        ),
    }
