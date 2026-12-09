#!/usr/bin/env python3
"""整表核验验收脚本（纯标准库）。

对正在运行的校准页服务验证 ``POST /api/table/verify`` 的完整语义：

1. 原始 64 MiB 样表必须匹配回执序号 ``0``（原表记为 0）；
2. 若提供 ``--data-dir``（服务端 ``CALIB_DATA_DIR`` 同一卷），按 journal
   重放构造每个已确认版本的 64 MiB 整表，逐版上传，必须返回该版回执序号，
   且“最早匹配”成立；
3. 构造“各块都出现过、但从未同时生效”的跨版本组合表，必须返回无匹配；
4. 长度不符（100 B / 64 MiB+1）必须 HTTP 400 且 ``code=length_mismatch``；
5. 同主机时采样服务进程 RSS，核验期间峰值增量须 ≤ 32 MiB（可用
   ``--rss-budget-mib`` 调整；传 ``--no-rss`` 关闭）。

示例：
    python3 tools/verify_check.py --base-url http://127.0.0.1:8080
    python3 tools/verify_check.py --base-url http://127.0.0.1:8091 \
        --data-dir /tmp/verify-work/data-copy
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from calib import tablefmt  # noqa: E402
from calib.config import BLOCK_SIZE, TABLE_BLOCKS, TABLE_SIZE  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")
    return bool(cond)


def wait_ready(base: str, timeout: int = 90) -> None:
    for _ in range(timeout):
        try:
            with urllib.request.urlopen(base + "/api/healthz", timeout=3) as r:
                if r.status == 200:
                    return
        except OSError:
            time.sleep(1)
    raise SystemExit(f"服务未就绪：{base}/api/healthz")


def post_verify(base: str, table: bytes, timeout: int = 180):
    req = urllib.request.Request(
        base + "/api/table/verify", data=table,
        headers={"Content-Type": "application/octet-stream"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except json.JSONDecodeError:
            return e.code, {"error": "non-json error body"}


def get_json(base: str, path: str):
    with urllib.request.urlopen(base + path, timeout=30) as r:
        return r.status, json.loads(r.read().decode())


def load_records(data_dir: Path) -> list[dict]:
    jp = data_dir / "overlay" / "journal.jsonl"
    if not jp.exists():
        return []
    recs = []
    for line in jp.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("kind") == "correction":
            recs.append(rec)
    recs.sort(key=lambda r: int(r["seq"]))
    return recs


def build_version_table(data_dir: Path, records: list[dict], upto: int) -> bytes:
    """重放 seq<=upto 的更正（同块最后一笔为准），拼装 64 MiB 逻辑表。"""
    overrides: dict[int, bytes] = {}
    for rec in records:
        if int(rec["seq"]) > upto:
            break
        rel = rec.get("file") or f"overlay/blocks/{int(rec['seq']):06d}-b{int(rec['block'])}.bin"
        overrides[int(rec["block"])] = (data_dir / rel).read_bytes()
    return b"".join(
        overrides.get(b, tablefmt.sample_block(b)) for b in range(TABLE_BLOCKS)
    )


def build_phantom(data_dir: Path, records: list[dict]) -> bytes | None:
    """构造从未在任一版本同时生效的组合：

    取一个被更正过至少两次的块的**第一笔**载荷 P1（它只在 [s1, s2) 版本生效），
    再取另一个块在 s2 之后才生效的载荷 P2；整表从原表出发只替换这两块。
    该组合在版本链中不存在（P1 生效时 P2 所属更正尚未确认；P2 生效时
    第一块已是第二笔载荷）。
    """
    by_block: dict[int, list[dict]] = {}
    for rec in records:
        by_block.setdefault(int(rec["block"]), []).append(rec)
    repeated = None
    for block, recs in by_block.items():
        if len(recs) >= 2:
            p1 = (data_dir / recs[0]["file"]).read_bytes()
            p2_same = (data_dir / recs[1]["file"]).read_bytes()
            if p1 != p2_same:
                repeated = (block, recs[0], int(recs[1]["seq"]), p1)
                break
    if repeated is None:
        return None
    b1, first_rec, s2, p1 = repeated
    for b2, recs2 in by_block.items():
        if b2 == b1:
            continue
        late = [r for r in recs2 if int(r["seq"]) > s2]
        if not late:
            continue
        rec2 = late[-1]
        p2 = (data_dir / rec2["file"]).read_bytes()
        table = bytearray(b"".join(
            tablefmt.sample_block(b) for b in range(TABLE_BLOCKS)))
        table[b1 * BLOCK_SIZE:(b1 + 1) * BLOCK_SIZE] = p1
        table[b2 * BLOCK_SIZE:(b2 + 1) * BLOCK_SIZE] = p2
        print(f"  构造跨版本组合：block {b1} 取 seq={first_rec['seq']} 的早期载荷 "
              f"+ block {b2} 取 seq={rec2['seq']} 的晚期载荷（无任一版本同时生效）")
        return bytes(table)
    return None


class RssMonitor(threading.Thread):
    def __init__(self, pid: int, interval: float = 0.02):
        super().__init__(daemon=True)
        self.pid = pid
        self.interval = interval
        self.peak = 0
        self.baseline = 0
        self.stop_evt = threading.Event()

    def run(self) -> None:
        while not self.stop_evt.is_set():
            try:
                for line in (Path(f"/proc/{self.pid}/status").read_text().splitlines()):
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1]) * 1024
                        self.peak = max(self.peak, rss)
                        break
            except OSError:
                pass
            time.sleep(self.interval)

    def stop(self) -> None:
        self.stop_evt.set()
        self.join(timeout=2)


def raw_post_verify(base: str, body: bytes, timeout: int = 120):
    """原始 socket POST；服务端对长度不符会先回 400 并可能关闭连接，
    因此发送途中的 BrokenPipe 要吞掉，仍读取已排队的响应。"""
    import socket
    from urllib.parse import urlparse
    u = urlparse(base)
    sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
    try:
        head = (
            f"POST /api/table/verify HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\n"
            "Content-Type: application/octet-stream\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        ).encode()
        sock.sendall(head)
        try:
            for off in range(0, len(body), 1 << 20):
                sock.sendall(memoryview(body)[off:off + (1 << 20)])
        except OSError:
            pass  # 服务端已判定长度错误并关闭：响应仍可读取
        chunks = []
        while True:
            try:
                chunk = sock.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        sock.close()
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    status_line, _sep, text = raw.partition("\r\n\r\n")
    try:
        status = int(status_line.splitlines()[0].split()[1])
    except (IndexError, ValueError):
        status = 0
    try:
        resp = json.loads(text)
    except json.JSONDecodeError:
        resp = {"error": f"non-json response: {text[:200]}"}
    return status, resp


def main() -> int:
    ap = argparse.ArgumentParser(description="整表核验接口验收（纯标准库）")
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--data-dir", default=os.environ.get("CALIB_DATA_DIR_FOR_VERIFY") or None,
                    help="服务端数据卷目录（用于本地重放构造各版本表）")
    ap.add_argument("--rss-budget-mib", type=float, default=32.0)
    ap.add_argument("--no-rss", action="store_true")
    args = ap.parse_args()

    wait_ready(args.base_url)
    sc, status = get_json(args.base_url, "/api/status")
    pid = status.get("pid") or status.get("service_pid")
    print(f"服务 {args.base_url} pid={pid} mode={status.get('mode')} "
          f"seq={status.get('corrections', {}).get('committed_seq')}")

    monitor: RssMonitor | None = None
    if not args.no_rss and pid and Path(f"/proc/{pid}").exists():
        monitor = RssMonitor(int(pid))
        monitor.baseline = int(status.get("rss_bytes") or 0) or 0
        monitor.start()
        time.sleep(0.5)
        # 用一次 /proc 读数作为空闲基线
        try:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    monitor.baseline = int(line.split()[1]) * 1024
                    break
        except OSError:
            pass

    try:
        # 1) 原始表 -> 0
        original = b"".join(tablefmt.sample_block(b) for b in range(TABLE_BLOCKS))
        code, resp = post_verify(args.base_url, original)
        check("原始 64 MiB 表匹配回执序号 0",
              code == 200 and resp.get("match") is True and resp.get("receipt_seq") == 0,
              f"http={code} receipt_seq={resp.get('receipt_seq')}")

        # 2) 版本链逐版
        data_dir = Path(args.data_dir) if args.data_dir else None
        records = load_records(data_dir) if data_dir else []
        if data_dir and records:
            seqs = [int(r["seq"]) for r in records]
            for seq in seqs:
                table = build_version_table(data_dir, records, seq)
                code, resp = post_verify(args.base_url, table)
                check(f"版本 seq={seq} 上传匹配最早回执序号 {seq}",
                      code == 200 and resp.get("match") is True
                      and resp.get("receipt_seq") == seq
                      and seq in (resp.get("matched_seqs") or []),
                      f"http={code} got={resp.get('receipt_seq')} "
                      f"snapshot={resp.get('snapshot_seq')}")

            # 3) 跨版本“从未同时生效”组合 -> 无匹配
            phantom = build_phantom(data_dir, records)
            if phantom is not None:
                code, resp = post_verify(args.base_url, phantom)
                check("跨版本组合表（各块曾出现但从未同时生效）判无匹配",
                      code == 200 and resp.get("match") is False
                      and resp.get("receipt_seq") is None,
                      f"http={code} match={resp.get('match')}")
            else:
                print("[SKIP] 历史不足（需要同一块至少两笔不同更正 + 另一块更晚更正），"
                      "跳过跨版本组合构造")
        else:
            # 无数据目录：下载当前 fixed 表，应匹配当前水位
            import http.client
            from urllib.parse import urlparse
            u = urlparse(args.base_url)
            conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=180)
            conn.request("GET", "/api/table/download?view=fixed")
            r = conn.getresponse()
            fixed = r.read()
            conn.close()
            code, resp = post_verify(args.base_url, fixed)
            watermark = status.get("corrections", {}).get("committed_seq")
            check("下载的当前 fixed 整表匹配当前回执序号",
                  r.status == 200 and len(fixed) == TABLE_SIZE
                  and resp.get("match") is True and resp.get("receipt_seq") == watermark,
                  f"len={len(fixed)} http={code} got={resp.get('receipt_seq')} watermark={watermark}")

        # 4) 长度不符（用原始 socket，兼容服务端提前 400 关连接）
        code, resp = raw_post_verify(args.base_url, b"x" * 100)
        check("100 字节短表报错 400 length_mismatch",
              code == 400 and resp.get("code") == "length_mismatch"
              and resp.get("expected_bytes") == TABLE_SIZE,
              f"http={code} resp={str(resp)[:120]}")
        code, resp = raw_post_verify(args.base_url, b"x" * (TABLE_SIZE + 1))
        check("64MiB+1 长表报错（Content-Length 预检）",
              code == 400 and resp.get("code") == "length_mismatch",
              f"http={code} received={resp.get('received_bytes')}")
    finally:
        if monitor is not None:
            monitor.stop()

    if monitor is not None and monitor.baseline:
        delta = monitor.peak - monitor.baseline
        budget = int(args.rss_budget_mib * 1024 * 1024)
        print(f"\nRSS：空闲基线 {monitor.baseline/1048576:.2f} MiB -> "
              f"核验峰值采样 {monitor.peak/1048576:.2f} MiB，"
              f"增量 {delta/1048576:.2f} MiB（预算 {args.rss_budget_mib:.0f} MiB）")
        check(f"核验期间 RSS 峰值增量 ≤ {args.rss_budget_mib:.0f} MiB",
              delta <= budget, f"delta={delta} B")

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n==== {len(CHECKS)-len(failed)}/{len(CHECKS)} 项通过 ====")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
