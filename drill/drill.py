#!/usr/bin/env python3
"""校准页端到端演练脚本（仅用 Python 标准库，可在宿主机直接跑）。

情节与验收点（对应任务书）
--------------------------
0. 等待服务 /api/healthz、/api/status，记录服务 PID；启动全程状态监视线程。
1. 旧模式下提交三笔 4 KiB 错写：block 1000 两笔（BAD-A/BAD-B）、block 2000
   一笔（BAD-C）。三笔回执都报成功；读回证明目标块原字节未变、表长 +3×4KiB、
   三笔载荷按序落在 64 MiB 之后的尾部槽位。
2. 发起 ``view=original`` 整表下载，读到 32 MiB（半途）后挂起连接。
3. 挂起期间切换到 fixed（启用修复），并从尾部槽位恢复三笔错写：
   同块 1000 以最后一笔 BAD-B 为准，2000 = BAD-C。
4. 旧下载仍暂停时发起新下载（current→fixed）：长度 64 MiB，块 1000=BAD-B、
   块 2000=BAD-C，其余 16381 块与确定性样表逐字节一致。
5. 放行旧下载：完整交付 64 MiB 原始表，SHA-256 与样表一致。
6. 修复后再更正 block 3000（FIX-D）：下一份下载在该块读到新值，表长不变，
   与上一份补正表仅差 block 3000 的 4096 字节。
7. 回退到 legacy：状态查询全程成功、PID 不变；回退后新提交 block 4000
   （RB-BAD）复现旧故障（追加、变长、目标块不变）。
8. 回退后显式 ``view=fixed`` 仍可下载含 B/C/D 的补正 64 MiB 表。
9. 各检查点采样数据目录实占（st_blocks），输出 disk-peak.json，峰值须 ≤ 65 MiB。

用法
----
    python3 drill/drill.py \
        --base-url http://127.0.0.1:8080 \
        --reset --data-dir /workspace/data \
        --evidence-dir /workspace/evidence

对 Docker Compose（端口 8080、命名卷在容器内）可不传 --data-dir，
磁盘口径改用服务端 /api/status 上报的目录计量。
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from calib import tablefmt  # noqa: E402  （仅依赖标准库）

BLOCK = 4096
N_BLOCKS = 16384
TABLE_SIZE = BLOCK * N_BLOCKS          # 64 MiB
BUDGET = 65 * 1024 * 1024              # 65 MiB
PAUSE_AT = 32 * 1024 * 1024            # 半途 = 32 MiB

# 三笔错写载荷（客户端构造，服务端原样存储/追加）
PAYLOADS = [
    ("BAD-A", 1000, 1),
    ("BAD-B", 1000, 2),   # 与 BAD-A 更正同一块 1000
    ("BAD-C", 2000, 3),
]
EXTRA_TAG, EXTRA_BLOCK, EXTRA_SEQ = "FIX-D", 3000, 4
ROLLBACK_TAG, ROLLBACK_BLOCK, ROLLBACK_SEQ = "RB-BAD", 4000, 5


# ---------------------------------------------------------------------- #
# 基础工具
# ---------------------------------------------------------------------- #
def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def local_disk_accounting(data_dir: str | None) -> dict | None:
    if not data_dir:
        return None
    root = Path(data_dir)
    if not root.exists():
        return None
    apparent = allocated = files = 0
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            try:
                st = (Path(dirpath) / name).stat()
            except OSError:
                continue
            files += 1
            apparent += st.st_size
            allocated += st.st_blocks * 512
    return {"files": files, "apparent_bytes": apparent,
            "allocated_bytes": allocated, "source": "host-walk"}


def http_json(base: str, method: str, path: str, obj=None, timeout: int = 60):
    u = urlparse(base)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    body = None
    headers = {}
    if obj is not None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, u.path.rstrip("/") + path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            data = {"_raw_text": raw.decode("utf-8", errors="replace")}
        return resp.status, hdrs, data
    finally:
        conn.close()


def http_get_raw(base: str, path: str, timeout: int = 300):
    """一次性完整下载并哈希，返回 (status, headers, bytes, sha)。"""
    u = urlparse(base)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        conn.request("GET", u.path.rstrip("/") + path)
        resp = conn.getresponse()
        status = resp.status
        headers = {k.lower(): v for k, v in resp.getheaders()}
        h = hashlib.sha256()
        buf = bytearray()
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            h.update(chunk)
            buf.extend(chunk)
        return status, headers, bytes(buf), h.hexdigest()
    finally:
        conn.close()


class PausedDownload(threading.Thread):
    """下载到 PAUSE_AT 后挂起（停止读取，保持连接），release 后读完。"""

    def __init__(self, base: str, path: str, pause_at: int):
        super().__init__(name="paused-download", daemon=True)
        u = urlparse(base)
        self.host = u.hostname
        self.port = u.port or 80
        self.prefix = u.path.rstrip("/")
        self.path = path
        self.pause_at = pause_at
        self.halfway = threading.Event()
        self.release = threading.Event()
        self.done = threading.Event()
        self.conn: http.client.HTTPConnection | None = None
        self.status = None
        self.headers: dict[str, str] = {}
        self.data = bytearray()
        self.sha = hashlib.sha256()
        self.read_bytes = 0
        self.error: str | None = None

    def run(self) -> None:
        try:
            self.conn = http.client.HTTPConnection(self.host, self.port, timeout=180)
            self.conn.request("GET", self.prefix + self.path,
                              headers={"Accept": "application/octet-stream"})
            resp = self.conn.getresponse()
            self.status = resp.status
            self.headers = {k.lower(): v for k, v in resp.getheaders()}
            if self.status != 200:
                self.error = f"HTTP {self.status}: {resp.read()[:500]!r}"
                self.halfway.set()
                return
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                self.data.extend(chunk)
                self.sha.update(chunk)
                self.read_bytes += len(chunk)
                if not self.halfway.is_set() and self.read_bytes >= self.pause_at:
                    self.halfway.set()
                    if not self.release.wait(timeout=180):
                        self.error = "等待放行超时"
                        break
            self.final_sha = self.sha.hexdigest()
        except Exception as exc:  # noqa: BLE001
            self.error = repr(exc)
            self.halfway.set()
        finally:
            if self.conn is not None:
                try:
                    self.conn.close()
                except Exception:  # noqa: BLE001
                    pass
            self.done.set()


class StatusWatcher(threading.Thread):
    """贯穿演练的状态查询监视：任何非 200 / 异常 / PID 变化都记录。"""

    def __init__(self, base: str, interval: float = 0.15):
        super().__init__(name="status-watcher", daemon=True)
        self.base = base
        self.interval = interval
        self.stop_ev = threading.Event()
        self.samples: list[dict] = []

    def run(self) -> None:
        while not self.stop_ev.is_set():
            sample: dict = {"t": round(time.time(), 3)}
            try:
                status, _h, data = http_json(self.base, "GET", "/api/status", timeout=10)
                sample.update(http=status, ok=bool(data.get("ok")),
                              pid=data.get("pid") or data.get("service_pid"),
                              mode=data.get("mode"))
            except Exception as exc:  # noqa: BLE001
                sample.update(error=repr(exc))
            self.samples.append(sample)
            self.stop_ev.wait(self.interval)

    def stop(self) -> None:
        self.stop_ev.set()
        self.join(timeout=10)


class FastStatusPoller(threading.Thread):
    """高频状态轮询，用于切换/回退进行中的并发可用性验证。"""

    def __init__(self, base: str):
        super().__init__(name="fast-status-poller", daemon=True)
        self.base = base
        self.stop_ev = threading.Event()
        self.samples: list[dict] = []

    def run(self) -> None:
        while not self.stop_ev.is_set():
            sample: dict = {}
            try:
                status, _h, data = http_json(self.base, "GET", "/api/status", timeout=5)
                sample.update(http=status, ok=bool(data.get("ok")),
                              pid=data.get("pid") or data.get("service_pid"),
                              mode=data.get("mode"))
            except Exception as exc:  # noqa: BLE001
                sample.update(error=repr(exc))
            self.samples.append(sample)

    def stop(self) -> None:
        self.stop_ev.set()
        self.join(timeout=10)


class Report:
    def __init__(self):
        self.checks: list[dict] = []

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(cond), "detail": detail[:4000]})
        print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        return bool(cond)

    @property
    def passed(self) -> int:
        return sum(1 for c in self.checks if c["ok"])

    @property
    def failed(self) -> int:
        return sum(1 for c in self.checks if not c["ok"])


def block_slice(table: bytes, block: int) -> bytes:
    return table[block * BLOCK:(block + 1) * BLOCK]


def expected_assembled(overrides: dict[int, bytes]) -> bytes:
    return b"".join(
        overrides.get(b, tablefmt.sample_block(b)) for b in range(N_BLOCKS)
    )


# ---------------------------------------------------------------------- #
# 主流程
# ---------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="校准页端到端演练")
    ap.add_argument("--base-url", default=os.environ.get("CALIB_BASE_URL", "http://127.0.0.1:8080"))
    ap.add_argument("--evidence-dir", default=str(ROOT / "evidence"))
    ap.add_argument("--data-dir", default=os.environ.get("CALIB_DATA_DIR_FOR_DRILL"))
    ap.add_argument("--reset", action="store_true", default=True,
                    help="演练前调用 /api/admin/reset（默认开启）")
    ap.add_argument("--no-reset", dest="reset", action="store_false")
    ap.add_argument("--pause-bytes", type=int, default=PAUSE_AT)
    args = ap.parse_args()

    evidence = Path(args.evidence_dir)
    payload_dir = evidence / "drill-payloads"
    payload_dir.mkdir(parents=True, exist_ok=True)

    rep = Report()
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    print("=" * 78)
    print(f"校准页演练  base={args.base_url}  evidence={evidence}")
    print(f"table={TABLE_SIZE} B (64 MiB), block={BLOCK} B, pause@{args.pause_bytes}")
    print("=" * 78)

    # 构造三笔错写 + 后续更正载荷，并落盘留证
    payload = {tag: tablefmt.make_block(block, tag=tag, seq=seq)
               for tag, block, seq in [(t, b, s) for t, b, s in PAYLOADS]
               + [(EXTRA_TAG, EXTRA_BLOCK, EXTRA_SEQ),
                  (ROLLBACK_TAG, ROLLBACK_BLOCK, ROLLBACK_SEQ)]}
    for tag, data in payload.items():
        (payload_dir / f"{tag}.bin").write_bytes(data)

    watcher = StatusWatcher(args.base_url)
    watcher.start()
    disk_samples: list[dict] = []
    artifacts: dict = {}
    stress_stats: dict = {"polls": 0, "bad": 0, "toggles": 0, "bad_samples": []}
    fatal: str | None = None
    initial_pid = None

    def disk_checkpoint(name: str) -> None:
        local = local_disk_accounting(args.data_dir)
        api_disk = None
        try:
            _s, _h, st = http_json(args.base_url, "GET", "/api/status", timeout=10)
            api_disk = st.get("disk")
            if initial_pid is None and st.get("pid"):
                pass
        except Exception:  # noqa: BLE001
            st = {}
        point = {"checkpoint": name, "ts": round(time.time(), 3),
                 "local": local,
                 "api_allocated_bytes": (api_disk or {}).get("allocated_bytes"),
                 "api_apparent_bytes": (api_disk or {}).get("apparent_bytes")}
        disk_samples.append(point)
        alloc = (local or {}).get("allocated_bytes") or point["api_allocated_bytes"] or 0
        print(f"  [disk] {name}: allocated={alloc} B ({alloc/1048576:.3f} MiB)")

    try:
        # ---- Phase 0: 健康 / 状态 ------------------------------------ #
        print("\n[Phase 0] 健康检查与初始状态")
        for attempt in range(60):
            try:
                st_code, _h, hz = http_json(args.base_url, "GET", "/api/healthz", timeout=5)
                if st_code == 200 and hz.get("ok"):
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1)
        else:
            raise RuntimeError("服务 60s 内未就绪：请先启动校准页（docker compose up 或 python -m calib.serve）")
        rep.check("GET /api/healthz 200", st_code == 200 and hz.get("ok") is True,
                  f"http={st_code} body={hz}")

        sc, _h, status0 = http_json(args.base_url, "GET", "/api/status")
        initial_pid = status0.get("pid") or status0.get("service_pid")
        rep.check("GET /api/status 200 且返回 PID", sc == 200 and bool(initial_pid),
                  f"pid={initial_pid} mode={status0.get('mode')}")
        rep.check("样表标称 64 MiB / 16384 块",
                  status0.get("nominal_table_bytes") == TABLE_SIZE
                  and status0.get("table_blocks") == N_BLOCKS
                  and status0.get("block_size") == BLOCK,
                  f"nominal={status0.get('nominal_table_bytes')}")

        pc, _ph, page_bytes, _page_sha = http_get_raw(args.base_url, "/", timeout=15)
        page_text = page_bytes.decode("utf-8", errors="replace")
        rep.check("Flask 校准页 / 可访问且包含提交/下载/切换/回退控件",
                  pc == 200 and "测量台校准页" in page_text
                  and "/api/corrections" in page_text
                  and "/api/table/download" in page_text
                  and "setMode('fixed')" in page_text and "setMode('legacy')" in page_text,
                  f"http={pc} page_bytes={len(page_bytes)}")

        if args.reset:
            print("\n[Phase 0b] 调用 /api/admin/reset 获得确定起点")
            rc, _h, rj = http_json(args.base_url, "POST", "/api/admin/reset",
                                   {"confirm": True}, timeout=120)
            rep.check("重置接口可用并重建 64 MiB 样表",
                      rc == 200 and rj.get("ok") is True
                      and rj.get("status", {}).get("table", {}).get("raw_size") == TABLE_SIZE,
                      f"http={rc} keys={list(rj)[:6]} err={rj.get('error')}")
            sc, _h, status0 = http_json(args.base_url, "GET", "/api/status")
            initial_pid = status0.get("pid") or initial_pid
            rep.check("重置后模式回到 legacy", status0.get("mode") == "legacy",
                      f"mode={status0.get('mode')}")
        disk_checkpoint("0-reset-sample")

        sample_sha = tablefmt.hash_sample_table()
        rep.check("本地确定性样表 SHA-256 可重建", len(sample_sha) == 64, sample_sha)

        # ---- Phase 1: 旧模式三笔错写 --------------------------------- #
        print("\n[Phase 1] 旧模式复现三笔错写（block 1000 两笔、block 2000 一笔）")
        mc, _h, mj = http_json(args.base_url, "POST", "/api/mode", {"mode": "legacy"})
        rep.check("确保处于 legacy 模式", mc == 200 and mj.get("ok") and mj.get("new_mode") == "legacy",
                  f"http={mc}")

        raw_size_before = TABLE_SIZE
        receipts = []
        for tag, block, seq in PAYLOADS:
            p = payload[tag]
            code, _h, rj = http_json(
                args.base_url, "POST", "/api/corrections",
                {"block": block, "data_hex": p.hex()}, timeout=60)
            receipts.append(rj)
            ok = (code == 200 and rj.get("ok") is True and rj.get("mode") == "legacy"
                  and rj.get("block") == block
                  and rj.get("table_size_before") == raw_size_before
                  and rj.get("table_size_after") == raw_size_before + BLOCK
                  and rj.get("bytes_grew") == BLOCK
                  and rj.get("placement") == "eof-append"
                  and rj.get("appended_offset") == raw_size_before
                  and rj.get("requested_offset") == block * BLOCK)
            rep.check(f"错写回执成功且暴露追加特征 {tag}@block{block}", ok,
                      f"http={code} before={rj.get('table_size_before')} "
                      f"after={rj.get('table_size_after')} offset={rj.get('appended_offset')} "
                      f"requested={rj.get('requested_offset')} bug={rj.get('bug')}")
            raw_size_before += BLOCK
        artifacts["legacy_receipts"] = receipts

        sc, _h, st1 = http_json(args.base_url, "GET", "/api/status")
        rep.check("状态记录旧模式错写 3 笔且表长 = 64MiB+12KiB",
                  st1.get("corrections", {}).get("legacy_write_count") == 3
                  and st1.get("table", {}).get("raw_size") == TABLE_SIZE + 3 * BLOCK,
                  f"legacy_count={st1.get('corrections',{}).get('legacy_write_count')} "
                  f"raw_size={st1.get('table',{}).get('raw_size')}")
        disk_checkpoint("1-after-three-bad-writes")

        # 读回 API：目标块前缀仍是原始系数
        for block in (1000, 2000):
            code, _h, bj = http_json(args.base_url, "GET",
                                     f"/api/blocks/{block}?view=original")
            unchanged = bj.get("data_hex") == tablefmt.sample_block(block).hex()
            rep.check(f"读回 block {block} 原始视图未被错写改变",
                      code == 200 and unchanged and bj.get("header", {}).get("tag") == "ORIGINAL",
                      f"sha={bj.get('sha256')} tag={bj.get('header',{}).get('tag')}")
            code2, _h, bj2 = http_json(args.base_url, "GET",
                                       f"/api/blocks/{block}?view=current")
            rep.check(f"legacy/current 读回 block {block} 仍为原字节",
                      code2 == 200 and bj2.get("data_hex") == tablefmt.sample_block(block).hex(),
                      f"view={bj2.get('view')} source={bj2.get('source')}")

        # 整表读回：长度变长 + 前缀原表 + 尾部三槽位 == 三笔载荷
        code, hdr, legacy_raw, legacy_sha = http_get_raw(
            args.base_url, "/api/table/download?view=legacy", timeout=300)
        rep.check("legacy 整表下载长度 = 64MiB + 3×4KiB",
                  code == 200 and len(legacy_raw) == TABLE_SIZE + 3 * BLOCK
                  and hdr.get("content-length") == str(TABLE_SIZE + 3 * BLOCK),
                  f"http={code} len={len(legacy_raw)} cl={hdr.get('content-length')} "
                  f"view={hdr.get('x-table-view')}")
        prefix_ok = sha256_bytes(legacy_raw[:TABLE_SIZE]) == sample_sha
        rep.check("错写后前 64 MiB 仍逐字节等于确定性样表", prefix_ok,
                  f"prefix_sha={sha256_bytes(legacy_raw[:TABLE_SIZE])}")
        tail_report = ["=== drill readback: legacy tail slots ==="]
        tail_ok = True
        for i, (tag, block, seq) in enumerate(PAYLOADS):
            off = TABLE_SIZE + i * BLOCK
            slot = legacy_raw[off:off + BLOCK]
            match = slot == payload[tag]
            info = tablefmt.parse_block(slot)
            tail_ok &= match and info["magic_ok"] and info["crc_ok"] and info["block_id"] == block
            tail_report.append(
                f"slot={i} offset={off} tag={tag} intended_block={block} "
                f"match_payload={match} parsed_tag={info['tag']} parsed_block={info['block_id']} "
                f"crc_ok={info['crc_ok']} sha={sha256_bytes(slot)}")
        rep.check("尾部 3 个 4KiB 槽位按序等于三笔错写载荷（两笔同块 1000）", tail_ok,
                  "; ".join(tail_report[1:]))
        (evidence / "readback-drill.txt").write_text("\n".join(tail_report) + "\n",
                                                     encoding="utf-8")
        artifacts["legacy_raw_sha256"] = legacy_sha
        artifacts["legacy_raw_size"] = len(legacy_raw)
        del legacy_raw  # 释放 64MiB

        # ---- Phase 2: 整表下载停在半途 -------------------------------- #
        print("\n[Phase 2] 发起 original 整表下载并在 32 MiB 处暂停")
        old_dl = PausedDownload(args.base_url,
                                 "/api/table/download?view=original", args.pause_bytes)
        old_dl.start()
        if not old_dl.halfway.wait(timeout=40):
            raise RuntimeError(f"旧下载未在 40s 内到达半途：error={old_dl.error}")
        time.sleep(0.2)
        rep.check("旧下载响应 200 且 Content-Length=64MiB / view=original",
                  old_dl.status == 200 and old_dl.headers.get("content-length") == str(TABLE_SIZE)
                  and old_dl.headers.get("x-table-view") == "original",
                  f"status={old_dl.status} cl={old_dl.headers.get('content-length')} "
                  f"view={old_dl.headers.get('x-table-view')} err={old_dl.error}")
        rep.check("旧下载已读到约 32 MiB 后挂起（连接保持、未读完）",
                  args.pause_bytes <= old_dl.read_bytes < TABLE_SIZE
                  and not old_dl.done.is_set(),
                  f"read={old_dl.read_bytes} ({old_dl.read_bytes/1048576:.2f} MiB)")
        old_first_half_sha = sha256_bytes(bytes(old_dl.data[:args.pause_bytes]))
        artifacts["old_download_first_half_sha256"] = old_first_half_sha
        print(f"  [pause] old download parked at {old_dl.read_bytes} bytes; "
              f"first-half sha={old_first_half_sha[:16]}...")

        # ---- Phase 3: 切换修复 + 恢复尾部错写（旧下载仍暂停） ---------- #
        print("\n[Phase 3] 暂停期间切换 fixed 并恢复尾部三笔错写")
        mc, _h, mj = http_json(args.base_url, "POST", "/api/mode", {"mode": "fixed"})
        pid_after_switch = mj.get("pid")
        rep.check("切换到 fixed 成功且服务 PID 不变",
                  mc == 200 and mj.get("ok") and mj.get("new_mode") == "fixed"
                  and pid_after_switch == initial_pid,
                  f"http={mc} pid={pid_after_switch} initial={initial_pid}")
        # 切换瞬间连续状态查询
        burst_ok = True
        for _ in range(10):
            bc, _bh, bj = http_json(args.base_url, "GET", "/api/status", timeout=10)
            burst_ok &= bc == 200 and bj.get("ok") is True and bj.get("pid") == initial_pid
        rep.check("切换后连续 10 次状态查询全部成功且 PID 不变", burst_ok)

        rc, _h, rj = http_json(args.base_url, "POST", "/api/repair/recover-legacy",
                               None, timeout=120)
        recovered = rj.get("recovered", [])
        rec_seq = [(r["slot"], r["block"], r["tag"], r["commit_seq"]) for r in recovered]
        recovery_ok = (rc == 200 and rj.get("ok") is True
                       and rj.get("recovered_count") == 3
                       and rec_seq == [(0, 1000, "BAD-A", 1),
                                       (1, 1000, "BAD-B", 2),
                                       (2, 2000, "BAD-C", 3)]
                       and rj.get("override_summary", {}).get("1000", {}).get("tag") == "BAD-B"
                       and rj.get("override_summary", {}).get("2000", {}).get("tag") == "BAD-C")
        rep.check("尾部三槽位按序恢复，同块 1000 最后一笔 BAD-B 生效",
                  recovery_ok, f"recovered={rec_seq} summary={rj.get('override_summary')} "
                               f"invalid={rj.get('invalid_slots')}")
        disk_checkpoint("2-after-recovery")

        # ---- Phase 4: 暂停期间新下载 = 补正后 64 MiB 表 --------------- #
        print("\n[Phase 4] 旧下载暂停中，发起新下载（current=fixed）")
        code, hdr, new_tbl, new_sha = http_get_raw(
            args.base_url, "/api/table/download?view=current", timeout=300)
        expected_after_recovery = expected_assembled({
            1000: payload["BAD-B"],   # 同块最后一笔已确认
            2000: payload["BAD-C"],
        })
        diff_blocks = [b for b in range(N_BLOCKS)
                       if block_slice(new_tbl, b) != tablefmt.sample_block(b)]
        new_ok = (code == 200 and len(new_tbl) == TABLE_SIZE
                  and hdr.get("content-length") == str(TABLE_SIZE)
                  and hdr.get("x-table-view") == "fixed"
                  and new_tbl == expected_after_recovery
                  and block_slice(new_tbl, 1000) == payload["BAD-B"]
                  and block_slice(new_tbl, 2000) == payload["BAD-C"]
                  and block_slice(new_tbl, 3000) == tablefmt.sample_block(3000)
                  and diff_blocks == [1000, 2000])
        rep.check("新下载得到补正后 64MiB 表：1000=BAD-B(最后一笔)、2000=BAD-C、其余照旧",
                  new_ok, f"http={code} len={len(new_tbl)} view={hdr.get('x-table-view')} "
                          f"sha={new_sha} differing_blocks={diff_blocks}")
        artifacts["new_fixed_sha256"] = new_sha
        code, _h, bj = http_json(args.base_url, "GET", "/api/blocks/1000?view=fixed")
        rep.check("/api/blocks/1000?view=fixed 读回为最后一笔 BAD-B",
                  code == 200 and bj.get("data_hex") == payload["BAD-B"].hex()
                  and bj.get("header", {}).get("tag") == "BAD-B",
                  f"tag={bj.get('header',{}).get('tag')} commit_seq={bj.get('commit_seq')}")
        del new_tbl

        # ---- Phase 5: 放行旧下载，必须交付完整原表 -------------------- #
        print("\n[Phase 5] 放行旧下载，等待其读完")
        old_dl.release.set()
        if not old_dl.done.wait(timeout=180):
            raise RuntimeError("旧下载放行后 180s 未完成")
        old_ok = (old_dl.error is None and old_dl.status == 200
                  and old_dl.read_bytes == TABLE_SIZE
                  and len(old_dl.data) == TABLE_SIZE
                  and old_dl.sha.hexdigest() == sample_sha)
        physical_prefix_sha = None
        if args.data_dir:
            tpath = Path(args.data_dir) / "table.bin"
            if tpath.exists():
                h = hashlib.sha256()
                with open(tpath, "rb") as f:
                    h.update(f.read(TABLE_SIZE))
                physical_prefix_sha = h.hexdigest()
                old_ok &= physical_prefix_sha == sample_sha
        rep.check("旧下载放行后交付完整原始 64MiB 表（SHA 与样表/物理前缀一致）",
                  old_ok, f"read={old_dl.read_bytes} sha={old_dl.sha.hexdigest()} "
                          f"sample_sha={sample_sha} physical_prefix={physical_prefix_sha} "
                          f"error={old_dl.error}")
        artifacts["old_original_download_sha256"] = old_dl.sha.hexdigest()
        del old_dl

        # ---- Phase 6: 修复后再更正一块，表长不变 ---------------------- #
        print("\n[Phase 6] 修复模式再更正 block 3000 = FIX-D")
        dcode, _h, dj = http_json(
            args.base_url, "POST", "/api/corrections",
            {"block": EXTRA_BLOCK, "data_hex": payload[EXTRA_TAG].hex()}, timeout=60)
        rep.check("新增更正 block3000 已确认（fixed, seq=4）",
                  dcode == 200 and dj.get("ok") and dj.get("mode") == "fixed"
                  and dj.get("receipt", {}).get("seq") == 4,
                  f"http={dcode} receipt={dj.get('receipt')} err={dj.get('error')}")
        disk_checkpoint("3-after-extra-fix")

        code, hdr, after_d, after_d_sha = http_get_raw(
            args.base_url, "/api/table/download?view=fixed", timeout=300)
        expected_after_d = expected_assembled({
            1000: payload["BAD-B"], 2000: payload["BAD-C"], 3000: payload["FIX-D"]})
        diffs = [(b, block_slice(after_d, b)) for b in range(N_BLOCKS)
                 if block_slice(after_d, b) != tablefmt.sample_block(b)]
        only_3000 = (len(diffs) == 3 and [b for b, _ in diffs] == [1000, 2000, 3000])
        rep.check("下一份下载在 block3000 读到新值 FIX-D，长度仍 64MiB",
                  code == 200 and len(after_d) == TABLE_SIZE
                  and hdr.get("content-length") == str(TABLE_SIZE)
                  and block_slice(after_d, 3000) == payload["FIX-D"]
                  and after_d == expected_after_d and only_3000,
                  f"len={len(after_d)} sha={after_d_sha} changed_blocks={[b for b,_ in diffs]}")
        code, _h, meta = http_json(args.base_url, "GET", "/api/table/meta?view=fixed")
        rep.check("/api/table/meta fixed 哈希与下载一致",
                  code == 200 and meta.get("sha256") == after_d_sha
                  and meta.get("length") == TABLE_SIZE,
                  f"meta_sha={meta.get('sha256')}")
        artifacts["after_extra_fix_sha256"] = after_d_sha
        del after_d

        # ---- Phase 7: 回退 + 状态监视 + 旧故障复现 -------------------- #
        print("\n[Phase 7] 回退 legacy；状态监视全程运行；回退后新错写 block4000")
        rb_code, _h, rbj = http_json(args.base_url, "POST", "/api/rollback", None)
        rep.check("回退到 legacy 成功且 PID 不变",
                  rb_code == 200 and rbj.get("ok") and rbj.get("action") == "rollback"
                  and rbj.get("new_mode") == "legacy" and rbj.get("pid") == initial_pid,
                  f"http={rb_code} pid={rbj.get('pid')}")
        burst_ok = True
        for _ in range(20):
            bc, _bh, bj = http_json(args.base_url, "GET", "/api/status", timeout=10)
            burst_ok &= bc == 200 and bj.get("ok") is True and bj.get("pid") == initial_pid
        rep.check("回退后连续 20 次状态查询全部成功且 PID 不变", burst_ok)

        # 并发压测：高频状态轮询的同时连续 12 次切换/回退（偶数次，结束于 legacy）
        poller = FastStatusPoller(args.base_url)
        poller.start()
        toggle_log = []
        try:
            for i in range(12):
                target = "fixed" if i % 2 == 0 else "legacy"
                tc, _th, tj = http_json(args.base_url, "POST", "/api/mode",
                                        {"mode": target}, timeout=10)
                toggle_log.append({"i": i, "target": target, "http": tc,
                                   "pid": tj.get("pid"), "new_mode": tj.get("new_mode")})
                time.sleep(0.02)
        finally:
            poller.stop()
        poll_bad = [s for s in poller.samples
                    if s.get("error") or s.get("http") != 200
                    or not s.get("ok") or s.get("pid") != initial_pid]
        stress_stats = {
            "polls": len(poller.samples), "bad": len(poll_bad),
            "toggles": len(toggle_log), "bad_samples": poll_bad[:5],
            "last_toggle": toggle_log[-1] if toggle_log else None,
        }
        rep.check("切换/回退并发期间高频状态查询全部成功且 PID 不变（12 次切换 + 轮询）",
                  len(poller.samples) >= 20 and not poll_bad
                  and all(t["http"] == 200 and t["pid"] == initial_pid
                          and t["new_mode"] == t["target"] for t in toggle_log)
                  and toggle_log[-1]["target"] == "legacy",
                  f"polls={len(poller.samples)} poll_bad={len(poll_bad)} toggles={len(toggle_log)} "
                  f"last={toggle_log[-1] if toggle_log else None}")

        sc, _h, st_before_e = http_json(args.base_url, "GET", "/api/status")
        size_before_e = st_before_e["table"]["raw_size"]
        e_code, _h, ej = http_json(
            args.base_url, "POST", "/api/corrections",
            {"block": ROLLBACK_BLOCK, "data_hex": payload[ROLLBACK_TAG].hex()}, timeout=60)
        e_ok = (e_code == 200 and ej.get("ok") is True and ej.get("mode") == "legacy"
                and ej.get("table_size_before") == TABLE_SIZE + 3 * BLOCK
                and ej.get("table_size_after") == TABLE_SIZE + 4 * BLOCK
                and ej.get("appended_offset") == TABLE_SIZE + 3 * BLOCK
                and ej.get("requested_offset") == ROLLBACK_BLOCK * BLOCK)
        rep.check("回退后新提交复现旧故障（成功回执 + E 追加到第 4 个尾部槽）",
                  e_ok, f"receipt={ej}")
        code, _h, eb = http_json(args.base_url, "GET",
                                 f"/api/blocks/{ROLLBACK_BLOCK}?view=original")
        rep.check("回退错写后 block4000 原系数仍未变",
                  code == 200 and eb.get("data_hex") == tablefmt.sample_block(ROLLBACK_BLOCK).hex(),
                  f"sha={eb.get('sha256')}")
        code, hdr, raw_after_rb, raw_rb_sha = http_get_raw(
            args.base_url, "/api/table/download?view=legacy", timeout=300)
        e_slot_ok = (len(raw_after_rb) == TABLE_SIZE + 4 * BLOCK
                     and raw_after_rb[TABLE_SIZE + 3 * BLOCK:TABLE_SIZE + 4 * BLOCK]
                     == payload[ROLLBACK_TAG]
                     and sha256_bytes(raw_after_rb[:TABLE_SIZE]) == sample_sha)
        rep.check("回退后 legacy 下载表长 64MiB+16KiB，末槽为 RB-BAD，前缀仍原表",
                  code == 200 and e_slot_ok,
                  f"len={len(raw_after_rb)} cl={hdr.get('content-length')} "
                  f"tail4_sha={sha256_bytes(raw_after_rb[TABLE_SIZE+3*BLOCK:])}")
        sc, _h, st_end = http_json(args.base_url, "GET", "/api/status")
        rep.check("状态计数：旧模式错写 4 笔",
                  st_end.get("corrections", {}).get("legacy_write_count") == 4,
                  f"count={st_end.get('corrections',{}).get('legacy_write_count')}")
        disk_checkpoint("4-after-rollback-bad-write")
        del raw_after_rb

        # ---- Phase 8: 回退后补正表仍可下载 ---------------------------- #
        print("\n[Phase 8] 回退后显式下载 fixed 补正表（B/C/D 仍在）")
        code, hdr, fixed_after_rb, fixed_rb_sha = http_get_raw(
            args.base_url, "/api/table/download?view=fixed", timeout=300)
        expected_final = expected_assembled({
            1000: payload["BAD-B"], 2000: payload["BAD-C"], 3000: payload["FIX-D"]})
        rep.check("回退后 view=fixed 仍交付含 B/C/D 的完整补正 64MiB 表",
                  code == 200 and len(fixed_after_rb) == TABLE_SIZE
                  and hdr.get("x-table-view") == "fixed"
                  and fixed_after_rb == expected_final
                  and fixed_rb_sha == artifacts.get("after_extra_fix_sha256"),
                  f"len={len(fixed_after_rb)} sha={fixed_rb_sha}")
        for b, p in ((1000, payload["BAD-B"]), (3000, payload["FIX-D"])):
            _c, _h, bj = http_json(args.base_url, "GET", f"/api/blocks/{b}?view=fixed")
            rep.check(f"回退后 block {b} fixed 读回仍为补正值",
                      _c == 200 and bj.get("data_hex") == p.hex(),
                      f"tag={bj.get('header',{}).get('tag')}")
        code, hdr, cur_after_rb, _ = http_get_raw(
            args.base_url, "/api/table/download?view=current", timeout=300)
        rep.check("回退后 current 视图跟随 legacy（长度 64MiB+16KiB）",
                  code == 200 and len(cur_after_rb) == TABLE_SIZE + 4 * BLOCK
                  and hdr.get("x-table-view") == "legacy",
                  f"len={len(cur_after_rb)} view={hdr.get('x-table-view')}")
        disk_checkpoint("5-final")
        del fixed_after_rb, cur_after_rb

    except Exception as exc:  # noqa: BLE001
        fatal = f"{type(exc).__name__}: {exc}"
        import traceback
        traceback.print_exc()
        rep.check("演练主流程无异常", False, fatal)
    finally:
        watcher.stop()

    # ---- 状态监视汇总 -------------------------------------------------- #
    print("\n[Watcher] 全程状态查询监视汇总")
    samples = watcher.samples
    bad_samples = [s for s in samples if s.get("error") or s.get("http") != 200 or not s.get("ok")]
    pids = sorted({s.get("pid") for s in samples if s.get("pid")})
    watch_ok = (len(samples) > 20 and not bad_samples and initial_pid is not None
                and pids == [initial_pid])
    rep.check("切换/回退全程状态查询均成功（无失败轮询）", watch_ok,
              f"samples={len(samples)} bad={len(bad_samples)} "
              f"bad_detail={bad_samples[:3]}")
    rep.check("服务 PID 全程不变", pids == [initial_pid],
              f"observed_pids={pids} initial={initial_pid}")

    # ---- 磁盘峰值 ------------------------------------------------------ #
    alloc_points = []
    for p in disk_samples:
        a = (p.get("local") or {}).get("allocated_bytes") or p.get("api_allocated_bytes") or 0
        alloc_points.append({"checkpoint": p["checkpoint"], "allocated_bytes": a,
                            "allocated_mib": round(a / 1048576, 3),
                            "source": (p.get("local") or {}).get("source") or "api-status"})
    peak = max((p["allocated_bytes"] for p in alloc_points), default=0)
    disk_report = {
        "budget_bytes": BUDGET,
        "budget_mib": 65,
        "peak_allocated_bytes": peak,
        "peak_allocated_mib": round(peak / 1048576, 3),
        "headroom_bytes": BUDGET - peak,
        "within_budget": peak <= BUDGET,
        "checkpoints": alloc_points,
        "note": "数据目录物理组成：一份 64MiB table.bin（旧模式追加至 +16KiB）"
                "+ overlay/blocks 下 4 个 4KiB 更正块 + journal/state；"
                "补正 64MiB 表为块覆盖逻辑拼装，无第二份全表拷贝。",
    }
    (evidence / "disk-peak.json").write_text(
        json.dumps(disk_report, ensure_ascii=False, indent=2), encoding="utf-8")
    rep.check("修复期间数据卷新增实占峰值 ≤ 65 MiB（含并存补正表逻辑视图）",
              peak <= BUDGET and peak > 0,
              f"peak={peak} B = {peak/1048576:.3f} MiB, headroom={BUDGET-peak} B")

    # ---- 结果落盘 / 汇总 ---------------------------------------------- #
    result = {
        "started_at": started,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "base_url": args.base_url,
        "initial_service_pid": initial_pid,
        "watcher_samples": len(samples),
        "watcher_bad_samples": len(bad_samples),
        "watcher_sample_detail": samples,
        "transition_stress": stress_stats,
        "observed_pids": pids,
        "fatal": fatal,
        "summary": {"total": len(rep.checks), "passed": rep.passed, "failed": rep.failed},
        "disk": disk_report,
        "artifacts": artifacts,
        "checks": rep.checks,
    }
    (evidence / "drill-result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "=" * 78)
    print(f"演练结果：{rep.passed}/{len(rep.checks)} 通过，{rep.failed} 失败"
          + (f"；致命错误：{fatal}" if fatal else ""))
    print(f"磁盘实占峰值：{peak/1048576:.3f} MiB（预算 65 MiB）")
    print(f"结果文件：{evidence / 'drill-result.json'}")
    print(f"磁盘报告：{evidence / 'disk-peak.json'}")
    print("=" * 78)
    return 0 if rep.failed == 0 and fatal is None and disk_report["within_budget"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
