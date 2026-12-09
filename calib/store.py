"""校准表存储：一份物理 64 MiB 原表 + 4 KiB 块覆盖层。

磁盘模型（满足“修复期间卷上新增实占峰值 ≤ 65 MiB”）
------------------------------------------------------
- ``table.bin``：唯一的 64 MiB 物理表，由确定性格式生成。
  * 原始视图 ``original`` 永远读取其前 ``TABLE_SIZE`` 字节；
  * 旧模式缺陷路径会以 O_APPEND 在其后追加 4 KiB 错写块（演练三笔 +
    回退后一笔，共 +16 KiB），但前缀 64 MiB 永不被改写；
  * 修复模式**绝不**就地改写 ``table.bin``，因此不存在第二份 64 MiB 拷贝。
- ``overlay/blocks/<seq>-b<block>.bin``：修复模式每笔已确认更正的 4 KiB
  不可变载荷；同一 block 以 journal 中最大 seq 的记录为准（最后一笔已确认）。
- ``overlay/journal.jsonl``：只增审计日志（提交、尾部恢复均落账）。
- ``state.json``：当前模式、提交序号、旧模式错写计数（原子替换）。

逻辑上存在三张“表视图”，但物理上只有一份 64 MiB 数据 + 若干 4 KiB 块：
``original``（原始 64 MiB）、``fixed``（原表 + 覆盖拼装的补正 64 MiB）、
``legacy``（旧模式原始文件，含追加尾部，长度 > 64 MiB）。

下载在请求开始时快照覆盖映射，因此一个暂停在半路的旧下载即使在期间发生
切换/恢复/新更正，仍按发起时绑定的视图交付（``original`` 更是直接绑定
永不改变的前 64 MiB 前缀）。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import tablefmt
from .config import (
    BLOCK_SIZE,
    DISK_BUDGET_BYTES,
    INITIAL_MODE,
    TABLE_BLOCKS,
    TABLE_SIZE,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def dir_accounting(root: Path | str) -> dict[str, int]:
    """统计目录实际占用：apparent=逻辑字节和，allocated=st_blocks*512 实占。"""
    root = Path(root)
    apparent = 0
    allocated = 0
    files = 0
    if not root.exists():
        return {"files": 0, "apparent_bytes": 0, "allocated_bytes": 0}
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            p = Path(dirpath) / name
            try:
                st = p.stat()
            except OSError:
                continue
            files += 1
            apparent += st.st_size
            # st_blocks 以 512B 为单位；这是卷上真实分配的块数
            allocated += st.st_blocks * 512
    return {"files": files, "apparent_bytes": apparent, "allocated_bytes": allocated}


class Store:
    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.table_path = self.data_dir / "table.bin"
        self.overlay_dir = self.data_dir / "overlay"
        self.blocks_dir = self.overlay_dir / "blocks"
        self.journal_path = self.overlay_dir / "journal.jsonl"
        self.state_path = self.data_dir / "state.json"
        self.base_sha_path = self.data_dir / "base.sha256"
        self.lock_path = self.data_dir / ".store.lock"

        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.blocks_dir.mkdir(parents=True, exist_ok=True)

        self._thread_lock = threading.RLock()
        # 跨进程串行化（compose 若未来扩多 worker 也安全）
        self._lock_fh = open(self.lock_path, "a+")

        self.mode: str = INITIAL_MODE
        self.seq: int = 0
        self.legacy_count: int = 0
        self.overrides: dict[int, dict[str, Any]] = {}
        self.started_at = _utc_now()

        self._load_state()
        self._rebuild_from_journal()
        self.ensure_sample()

    # ------------------------------------------------------------------ #
    # 事务 / 状态
    # ------------------------------------------------------------------ #
    @contextmanager
    def _tx(self) -> Iterator[None]:
        self._thread_lock.acquire()
        fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            self._thread_lock.release()

    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        if state.get("mode") in ("legacy", "fixed"):
            self.mode = state["mode"]
        try:
            self.seq = int(state.get("seq", 0))
            self.legacy_count = int(state.get("legacy_count", 0))
        except (TypeError, ValueError):
            pass

    def _write_state_locked(self) -> None:
        tmp = self.state_path.with_name("state.json.tmp")
        payload = {
            "mode": self.mode,
            "seq": self.seq,
            "legacy_count": self.legacy_count,
            "updated_at": _utc_now(),
        }
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)
        _fsync_dir(self.data_dir)

    def _rebuild_from_journal(self) -> None:
        """journal 是更正事实来源；重放以重建同块“最后一笔生效”索引。"""
        if not self.journal_path.exists():
            return
        with open(self.journal_path, "r", encoding="utf-8") as j:
            for line in j:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("kind") != "correction":
                    continue
                block = int(rec["block"])
                seq = int(rec["seq"])
                if seq > self.seq:
                    self.seq = seq
                # 顺序重放：后到的同块记录覆盖前者 => 最后一笔已确认生效
                self.overrides[block] = rec

    def ensure_sample(self) -> str:
        """确保 64 MiB 原始样表存在；已存在（含被旧模式追加过）则保留。"""
        if not self.table_path.exists():
            sha = tablefmt.write_sample_table(self.table_path)
            self._write_base_sha(sha)
            return sha
        if not self.base_sha_path.exists():
            sha = self._prefix_sha()
            self._write_base_sha(sha)
        return self.base_sha_path.read_text(encoding="utf-8").split()[0]

    def _write_base_sha(self, sha: str) -> None:
        self.base_sha_path.write_text(
            f"{sha}  table.bin  pristine first {TABLE_SIZE} bytes (64 MiB)\n",
            encoding="utf-8",
        )

    def _prefix_sha(self) -> str:
        h = hashlib.sha256()
        with open(self.table_path, "rb") as f:
            remaining = TABLE_SIZE
            while remaining > 0:
                chunk = f.read(min(1 << 20, remaining))
                if not chunk:
                    break
                h.update(chunk)
                remaining -= len(chunk)
        return h.hexdigest()

    def set_mode(self, mode: str) -> dict[str, Any]:
        if mode not in ("legacy", "fixed"):
            raise ValueError(f"unknown mode: {mode!r}")
        with self._tx():
            old = self.mode
            self.mode = mode
            self._write_state_locked()
            return {"changed": old != mode, "old_mode": old, "new_mode": mode,
                    "status": self.status()}

    def note_legacy_write(self) -> None:
        with self._tx():
            self.legacy_count += 1
            self._write_state_locked()

    def reset(self) -> dict[str, Any]:
        """演练重置：清覆盖层/日志/计数，并在原路径重建确定性 64 MiB 样表。"""
        with self._tx():
            shutil.rmtree(self.overlay_dir, ignore_errors=True)
            self.blocks_dir.mkdir(parents=True, exist_ok=True)
            if self.state_path.exists():
                self.state_path.unlink()
            if self.base_sha_path.exists():
                self.base_sha_path.unlink()
            # 直接截断重写，避免 temp+rename 瞬间并存两份 64 MiB
            sha = tablefmt.write_sample_table(self.table_path)
            self._write_base_sha(sha)
            self.overrides.clear()
            self.seq = 0
            self.legacy_count = 0
            self.mode = INITIAL_MODE
            self._write_state_locked()
            return self.status()

    # ------------------------------------------------------------------ #
    # 修复模式：块覆盖提交 / 尾部错写恢复
    # ------------------------------------------------------------------ #
    def _commit_locked(
        self, block: int, payload: bytes, source: str = "api", extra: dict | None = None
    ) -> dict[str, Any]:
        if not isinstance(block, int) or not (0 <= block < TABLE_BLOCKS):
            raise ValueError(f"block out of range: {block!r}")
        if len(payload) != BLOCK_SIZE:
            raise ValueError(
                f"correction must be exactly {BLOCK_SIZE} bytes, got {len(payload)}"
            )
        self.seq += 1
        seq = self.seq
        sha = hashlib.sha256(payload).hexdigest()
        try:
            tag = tablefmt.parse_block(payload).get("tag") or ""
        except Exception:  # 块头不规范也允许提交原始 4 KiB
            tag = ""
        fname = f"{seq:06d}-b{block}.bin"
        fpath = self.blocks_dir / fname
        tmp = self.blocks_dir / f"{fname}.tmp"
        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, fpath)
        rec: dict[str, Any] = {
            "seq": seq,
            "ts": _utc_now(),
            "kind": "correction",
            "source": source,
            "block": block,
            "bytes": len(payload),
            "sha256": sha,
            "tag": tag,
            "file": str(fpath.relative_to(self.data_dir)),
        }
        if extra:
            rec.update(extra)
        with open(self.journal_path, "a", encoding="utf-8") as j:
            j.write(json.dumps(rec, ensure_ascii=False) + "\n")
            j.flush()
            os.fsync(j.fileno())
        self.overrides[block] = rec  # 同块后写覆盖先写 => 最后一笔已确认生效
        self._write_state_locked()
        return rec

    def commit_correction(
        self, block: int, payload: bytes, source: str = "api"
    ) -> dict[str, Any]:
        with self._tx():
            return self._commit_locked(block, payload, source=source)

    def recover_legacy_tail(self) -> dict[str, Any]:
        """把旧模式追加在 table.bin 尾部的 4 KiB 错写槽位按序恢复为更正。

        每个槽位必须通过 magic + CRC + 块号范围校验；按槽位顺序提交，
        因此同一目标块出现两笔时，journal 中后一笔（最后一笔已确认）生效。
        已恢复过的 tail_offset 不会重复入账。
        """
        with self._tx():
            if not self.table_path.exists():
                raise FileNotFoundError(self.table_path)
            size = self.table_path.stat().st_size
            tail_bytes = max(0, size - TABLE_SIZE)
            slot_count = tail_bytes // BLOCK_SIZE

            recovered_offsets: set[int] = set()
            if self.journal_path.exists():
                with open(self.journal_path, "r", encoding="utf-8") as j:
                    for line in j:
                        try:
                            old = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if "tail_offset" in old:
                            recovered_offsets.add(int(old["tail_offset"]))

            recovered: list[dict[str, Any]] = []
            invalid: list[dict[str, Any]] = []
            with open(self.table_path, "rb") as f:
                for slot in range(slot_count):
                    offset = TABLE_SIZE + slot * BLOCK_SIZE
                    if offset in recovered_offsets:
                        continue
                    f.seek(offset)
                    buf = f.read(BLOCK_SIZE)
                    info = tablefmt.parse_block(buf)
                    valid = (
                        info["magic_ok"]
                        and info["crc_ok"]
                        and info["block_id"] is not None
                        and 0 <= int(info["block_id"]) < TABLE_BLOCKS
                    )
                    if not valid:
                        invalid.append({"slot": slot, "offset": offset,
                                        "magic_ok": info["magic_ok"],
                                        "crc_ok": info["crc_ok"]})
                        continue
                    block = int(info["block_id"])
                    rec = self._commit_locked(
                        block,
                        buf,
                        source="legacy-tail-recovery",
                        extra={
                            "tail_slot": slot,
                            "tail_offset": offset,
                            "embedded_seq": info["record_seq"],
                            "embedded_tag": info["tag"],
                        },
                    )
                    recovered.append({
                        "slot": slot,
                        "tail_offset": offset,
                        "block": block,
                        "tag": info["tag"],
                        "embedded_seq": info["record_seq"],
                        "commit_seq": rec["seq"],
                        "sha256": rec["sha256"],
                    })
            return {
                "ok": True,
                "raw_size": size,
                "tail_bytes": tail_bytes,
                "tail_slots": slot_count,
                "recovered_count": len(recovered),
                "recovered": recovered,
                "invalid_slots": invalid,
                "override_summary": self.override_summary(),
            }

    def override_summary(self) -> dict[str, Any]:
        return {str(b): {
            "seq": r["seq"], "tag": r.get("tag", ""),
            "source": r.get("source", ""), "sha256": r["sha256"],
        } for b, r in sorted(self.overrides.items())}

    # ------------------------------------------------------------------ #
    # 读回 / 下载视图
    # ------------------------------------------------------------------ #
    def resolve_view(self, view: str | None) -> tuple[str, int]:
        v = (view or "current").strip().lower()
        if v == "current":
            v = "fixed" if self.mode == "fixed" else "legacy"
        if v not in ("original", "fixed", "legacy", "raw"):
            raise ValueError(f"unknown view: {view!r}")
        if v == "raw":
            v = "legacy"
        if v == "original":
            return v, TABLE_SIZE
        if v == "fixed":
            return v, TABLE_SIZE
        return v, self.table_path.stat().st_size if self.table_path.exists() else 0

    def read_block(self, block: int, view: str = "current") -> tuple[bytes, dict]:
        if not isinstance(block, int) or not (0 <= block < TABLE_BLOCKS):
            raise ValueError(f"block out of range: {block!r}")
        resolved, _length = self.resolve_view(view)
        offset = block * BLOCK_SIZE
        if resolved == "fixed":
            rec = self.overrides.get(block)
            if rec is not None:
                payload = (self.data_dir / rec["file"]).read_bytes()
                return payload, {"view": resolved, "source": "overlay",
                                 "commit_seq": rec["seq"], "tag": rec.get("tag", "")}
            with open(self.table_path, "rb") as f:
                f.seek(offset)
                return f.read(BLOCK_SIZE), {"view": resolved, "source": "base",
                                            "commit_seq": None, "tag": None}
        # original 与 legacy 的前 16384 块都落在原表前缀（legacy 只在 EOF 追加）
        with open(self.table_path, "rb") as f:
            f.seek(offset)
            data = f.read(BLOCK_SIZE)
        source = "pristine-prefix" if resolved == "original" else "raw-prefix"
        return data, {"view": resolved, "source": source,
                      "commit_seq": None, "tag": None}

    def stream_view(self, view: str | None) -> Iterator[bytes]:
        """返回字节生成器。快照在生成器首次迭代时（响应开始）固化。"""
        resolved, length = self.resolve_view(view)
        snapshot = dict(self.overrides) if resolved == "fixed" else None
        table_path = self.table_path
        block_size = BLOCK_SIZE

        def generate() -> Iterator[bytes]:
            if resolved == "legacy":
                with open(table_path, "rb") as f:
                    while True:
                        chunk = f.read(1 << 20)
                        if not chunk:
                            break
                        yield chunk
                return

            if resolved == "original":
                with open(table_path, "rb") as f:
                    remaining = TABLE_SIZE
                    while remaining > 0:
                        chunk = f.read(min(1 << 20, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk
                return

            # fixed：原表按块顺序读取，命中覆盖则替换为不可变更正载荷
            out = bytearray()
            with open(table_path, "rb") as f:
                for block in range(TABLE_BLOCKS):
                    base = f.read(block_size)
                    rec = snapshot.get(block) if snapshot else None
                    if rec is not None:
                        block_bytes = (self.data_dir / rec["file"]).read_bytes()
                    else:
                        block_bytes = base
                    out.extend(block_bytes)
                    if len(out) >= (1 << 20):
                        yield bytes(out)
                        out.clear()
            if out:
                yield bytes(out)

        return generate()

    def hash_view(self, view: str | None) -> tuple[str, int]:
        resolved, length = self.resolve_view(view)
        h = hashlib.sha256()
        for chunk in self.stream_view(resolved):
            h.update(chunk)
        return h.hexdigest(), length

    # ------------------------------------------------------------------ #
    # 状态 / 计量
    # ------------------------------------------------------------------ #
    def status(self) -> dict[str, Any]:
        accounting = dir_accounting(self.data_dir)
        try:
            usage = shutil.disk_usage(self.data_dir)
            volume = {"total_bytes": usage.total, "free_bytes": usage.free,
                      "used_bytes": usage.used}
        except OSError:
            volume = {}
        try:
            raw_size = self.table_path.stat().st_size
        except OSError:
            raw_size = 0
        return {
            "ok": True,
            "service_pid": os.getpid(),
            "started_at": self.started_at,
            "time": _utc_now(),
            "mode": self.mode,
            "initial_mode": INITIAL_MODE,
            "reset_allowed": False,  # 由 app 层覆盖为 config.ALLOW_RESET
            "block_size": BLOCK_SIZE,
            "table_blocks": TABLE_BLOCKS,
            "nominal_table_bytes": TABLE_SIZE,
            "disk_budget_bytes": DISK_BUDGET_BYTES,
            "table": {
                "path": str(self.table_path),
                "raw_size": raw_size,
                "grown_bytes": max(0, raw_size - TABLE_SIZE),
            },
            "corrections": {
                "committed_seq": self.seq,
                "overridden_block_count": len(self.overrides),
                "overridden_blocks": sorted(self.overrides.keys()),
                "last_per_block": self.override_summary(),
                "legacy_write_count": self.legacy_count,
            },
            "disk": {**accounting, "volume": volume},
        }
