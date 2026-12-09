"""Flask 路由：校准页、更正提交、整表下载、块读回、模式切换/回退、演练管理。"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    render_template,
    request,
)

from . import legacy, tablefmt, verify
from .config import ALLOW_RESET, BLOCK_SIZE, TABLE_BLOCKS, TABLE_SIZE
from .store import Store
from .verify import VerifyLengthError, snapshot_version_chain, verify_stream

bp = Blueprint("calib", __name__)


def store() -> Store:
    return current_app.extensions["calib_store"]


def error(message: str, status: int = 400, **extra: Any):
    payload = {"ok": False, "error": message}
    payload.update(extra)
    return jsonify(payload), status


# ---------------------------------------------------------------------- #
# 页面与健康检查
# ---------------------------------------------------------------------- #
@bp.get("/")
def index():
    return render_template("index.html")


@bp.get("/api/healthz")
def healthz():
    return jsonify({"ok": True, "pid": os.getpid(), "service": "calib-page"})


@bp.get("/api/status")
def status():
    st = store().status()
    st["reset_allowed"] = ALLOW_RESET
    st["pid"] = os.getpid()
    return jsonify(st)


@bp.get("/api/info")
def info():
    return jsonify({
        "ok": True,
        "block_size": BLOCK_SIZE,
        "table_blocks": TABLE_BLOCKS,
        "table_bytes": TABLE_SIZE,
        "modes": {
            "legacy": "旧模式：回执成功但块号被忽略，4KiB 载荷追加到表尾，文件变长",
            "fixed": "修复模式：4KiB 更正写入块覆盖层，同块最后一笔生效，下载恒为 64MiB",
        },
        "endpoints": [
            "POST /api/mode {mode: legacy|fixed}",
            "POST /api/switch {mode: fixed}",
            "POST /api/rollback",
            "POST /api/corrections (json data_hex / octet-stream / multipart)",
            "POST /api/repair/recover-legacy",
            "GET  /api/table/download?view=current|original|fixed|legacy",
            "GET  /api/table/meta?view=...",
            "POST /api/table/verify  (上传恰好 64 MiB 整表，返回最早匹配版本的回执序号；原表=0；无匹配=match:false)",
            "GET  /api/table/versions (已确认版本链：回执序号 0..当前 seq)",
            "GET  /api/blocks/<block>?view=...",
            "GET  /api/journal?limit=50",
            "POST /api/admin/reset {confirm:true} (CALIB_ALLOW_RESET=1)",
        ],
    })


# ---------------------------------------------------------------------- #
# 模式切换 / 回退（进程内状态 + 原子落盘，不重启、PID 不变）
# ---------------------------------------------------------------------- #
def _mode_from_request() -> str | None:
    if request.is_json:
        body = request.get_json(silent=True) or {}
        mode = body.get("mode") or body.get("to")
        if mode:
            return str(mode).strip().lower()
    if request.form:
        mode = request.form.get("mode") or request.form.get("to")
        if mode:
            return str(mode).strip().lower()
    mode = request.args.get("mode") or request.args.get("to")
    return mode.strip().lower() if mode else None


@bp.post("/api/mode")
def set_mode():
    mode = _mode_from_request()
    if mode not in ("legacy", "fixed"):
        return error("body must be {\"mode\": \"legacy\"|\"fixed\"}")
    result = store().set_mode(mode)
    result["reset_allowed"] = ALLOW_RESET
    result["pid"] = os.getpid()
    return jsonify({"ok": True, **result})


@bp.post("/api/switch")
def switch_mode():
    """切换：默认切到修复模式（启用修复），也可显式指定 mode。"""
    mode = _mode_from_request() or "fixed"
    if mode not in ("legacy", "fixed"):
        return error("invalid target mode")
    result = store().set_mode(mode)
    result["reset_allowed"] = ALLOW_RESET
    result["pid"] = os.getpid()
    return jsonify({"ok": True, "action": "switch", **result})


@bp.post("/api/repair/enable")
def repair_enable():
    result = store().set_mode("fixed")
    result["reset_allowed"] = ALLOW_RESET
    result["pid"] = os.getpid()
    return jsonify({"ok": True, "action": "enable-repair", **result})


@bp.post("/api/rollback")
def rollback():
    """回退：回到旧模式缺陷写入路径（覆盖层与补正表保留，仍可下载）。"""
    result = store().set_mode("legacy")
    result["reset_allowed"] = ALLOW_RESET
    result["pid"] = os.getpid()
    return jsonify({"ok": True, "action": "rollback", **result})


# ---------------------------------------------------------------------- #
# 提交 4 KiB 更正块
# ---------------------------------------------------------------------- #
def _decode_payload(body: dict[str, Any]) -> bytes | None:
    if body.get("data_hex"):
        try:
            return bytes.fromhex(str(body["data_hex"]).strip())
        except (ValueError, binascii.Error):
            raise ValueError("data_hex is not valid hex")
    if body.get("data_b64") or body.get("data_base64"):
        raw = body.get("data_b64") or body.get("data_base64")
        try:
            return base64.b64decode(str(raw), validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("data_b64 is not valid base64")
    if body.get("seed") is not None:
        block = body.get("block")
        tag = str(body.get("tag") or f"SEED-{block}")
        seq = int(body.get("seq", 0) or 0)
        return tablefmt.make_block(int(block), tag=tag, seq=seq)
    return None


@bp.post("/api/corrections")
def submit_correction():
    st = store()
    block: int | None = None
    payload: bytes | None = None

    ctype = (request.content_type or "").lower()
    try:
        if "application/json" in ctype:
            body = request.get_json(force=True, silent=True)
            if not isinstance(body, dict):
                return error("JSON body must be an object")
            block = body.get("block")
            payload = _decode_payload(body)
            if payload is None:
                return error("JSON 需要 data_hex / data_b64 / seed 之一")
        elif "multipart/form-data" in ctype:
            block = request.form.get("block", request.args.get("block"))
            up = request.files.get("file")
            if up is not None:
                payload = up.read()
            elif request.form.get("data_hex"):
                payload = bytes.fromhex(request.form["data_hex"].strip())
            else:
                return error("multipart 需要 file(4096B) 或 data_hex")
        else:
            # application/octet-stream：原始 4 KiB  body，块号走 query/header
            block = request.args.get("block") or request.headers.get("X-Block")
            payload = request.get_data(cache=False)
    except ValueError as exc:
        return error(str(exc))

    try:
        block = int(block)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return error("block 必须是 0..16383 的整数")
    if not (0 <= block < TABLE_BLOCKS):
        return error(f"block 越界：{block}（允许 0..{TABLE_BLOCKS - 1}）")
    if payload is None or len(payload) != BLOCK_SIZE:
        got = 0 if payload is None else len(payload)
        return error(f"更正块必须恰好 {BLOCK_SIZE} 字节，实际 {got}")

    if st.mode == "legacy":
        # 旧模式：调用真实缺陷路径；回执 success 但落点是 EOF 追加
        receipt = legacy.legacy_write_block(st.table_path, block, payload)
        st.note_legacy_write()
        receipt["legacy_count"] = st.status()["corrections"]["legacy_write_count"]
        receipt["pid"] = os.getpid()
        return jsonify(receipt), 200

    rec = st.commit_correction(block, payload, source="api")
    return jsonify({
        "ok": True,
        "mode": "fixed",
        "pid": os.getpid(),
        "block": block,
        "receipt": rec,
        "logical_offset": block * BLOCK_SIZE,
        "logical_table_bytes": TABLE_SIZE,
        "last_confirmed_wins": True,
    }), 200


# ---------------------------------------------------------------------- #
# 旧尾部错写恢复
# ---------------------------------------------------------------------- #
@bp.post("/api/repair/recover-legacy")
def recover_legacy():
    try:
        result = store().recover_legacy_tail()
    except FileNotFoundError:
        return error("table.bin 不存在，请先初始化样表", 409)
    result["pid"] = os.getpid()
    return jsonify(result)


# ---------------------------------------------------------------------- #
# 读回 / 下载 / 元数据 / 日志
# ---------------------------------------------------------------------- #
@bp.get("/api/blocks/<int:block>")
def get_block(block: int):
    view = request.args.get("view", "current")
    try:
        data, meta = store().read_block(block, view)
    except ValueError as exc:
        return error(str(exc))
    info = tablefmt.parse_block(data)
    # parse_block 的 magic 字段是 bytes，JSON 前转为 hex 字符串
    header = {k: (v.hex() if isinstance(v, bytes) else v) for k, v in info.items()}
    return jsonify({
        "ok": True,
        "block": block,
        "view": meta["view"],
        "source": meta["source"],
        "commit_seq": meta.get("commit_seq"),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "header": header,
        "data_hex": data.hex(),
    })


@bp.get("/api/table/download")
def download_table():
    view = request.args.get("view", "current")
    try:
        resolved, length = store().resolve_view(view)
    except ValueError as exc:
        return error(str(exc))
    generator = store().stream_view(resolved)
    filename = f"calib-table-{resolved}-{length}.bin"
    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(length),
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Table-View": resolved,
        "X-Table-Block-Size": str(BLOCK_SIZE),
        "X-Table-Nominal-Bytes": str(TABLE_SIZE),
        "Cache-Control": "no-store",
    }
    # 不用 direct_passthrough：我们要让生成器逐块产出，以支持客户端中途暂停的背压
    return Response(generator, headers=headers)


@bp.get("/api/table/meta")
def table_meta():
    view = request.args.get("view", "current")
    try:
        sha, length = store().hash_view(view)
        resolved, _ = store().resolve_view(view)
    except ValueError as exc:
        return error(str(exc))
    st = store().status()
    return jsonify({
        "ok": True,
        "view": resolved,
        "length": length,
        "sha256": sha,
        "overridden_blocks": st["corrections"]["overridden_blocks"],
    })


# ---------------------------------------------------------------------- #
# 整表核验：上传无版本号的 64 MiB 带回表，匹配最早已确认版本的回执序号
# ---------------------------------------------------------------------- #
@bp.get("/api/table/versions")
def table_versions():
    """列出服务当前已确认的版本链（回执序号 0 = 原表，其后每笔更正一版）。"""
    try:
        chain = snapshot_version_chain(store())
    except Exception as exc:  # noqa: BLE001 - 诊断接口失败应返回 JSON 500
        return error(f"读取版本链失败：{exc}", 500)
    versions = [verify.version_brief(chain["records"], seq)
                for seq in chain["versions"]]
    return jsonify({
        "ok": True,
        "table_bytes": TABLE_SIZE,
        "block_size": BLOCK_SIZE,
        "watermark_seq": chain["watermark_seq"],
        "count": len(versions),
        "versions": versions,
    })


@bp.post("/api/table/verify")
@bp.post("/api/verify")
@bp.post("/api/table/version-check")
def verify_table():
    """核验上传的整表。

    支持两种上传编码（均为流式、不缓冲整表）：

    * ``application/octet-stream``（页面与脚本默认）：请求体即 64 MiB 整表；
    * ``multipart/form-data``：文件字段 ``file``（或 ``table``/``upload``）。

    候选版本链在读取请求体**之前**快照：只认服务开始接收上传时已确认的
    版本；上传期间新确认的更正不影响本次结果，但不会被阻塞。
    """
    st = store()

    # 关键时序点：此刻固化版本水位（“服务开始接收上传时已确认的版本”）。
    # 必须在访问 request.stream / request.files 之前完成。
    try:
        chain = snapshot_version_chain(st)
    except Exception as exc:  # noqa: BLE001
        return error(f"读取已确认版本链失败：{exc}", 500)

    ctype = (request.content_type or "").lower()
    filename = unquote(request.headers.get("X-Filename", "") or "")

    if "multipart/form-data" in ctype:
        up = (
            request.files.get("file")
            or request.files.get("table")
            or request.files.get("upload")
        )
        if up is None:
            return error(
                "multipart 上传缺少文件字段 file：请上传恰好 64 MiB "
                f"（{TABLE_SIZE} 字节）的整表 .bin"
            )
        stream = up.stream
        filename = up.filename or filename
    else:
        # 原始二进制体：直接流式读取，严禁 request.get_data()（会缓存整表）。
        declared = request.content_length
        if declared is not None and declared != TABLE_SIZE:
            return error(
                f"整表长度不符：必须恰好 {TABLE_SIZE} 字节（64 MiB），"
                f"请求声明长度为 {declared} 字节"
                f"（{declared / 1048576:.3f} MiB）",
                400,
                code="length_mismatch",
                expected_bytes=TABLE_SIZE,
                received_bytes=declared,
            )
        stream = request.stream

    try:
        result = verify_stream(st, stream, chain)
    except VerifyLengthError as exc:
        return error(
            f"整表长度不符：必须恰好 {exc.expected} 字节（64 MiB），"
            f"实际收到 {exc.received} 字节",
            400,
            code="length_mismatch",
            expected_bytes=exc.expected,
            received_bytes=exc.received,
        )
    except OSError as exc:
        return error(f"核验过程中读取校准存储失败：{exc}", 500)

    result["pid"] = os.getpid()
    if filename:
        result["upload_filename"] = filename
    return jsonify(result), 200


@bp.get("/api/journal")
def journal():
    limit = min(int(request.args.get("limit", "50")), 500)
    path: Path = store().journal_path
    records: list[dict[str, Any]] = []
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
        for line in lines[-limit:]:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return jsonify({"ok": True, "count": len(records), "records": records})


# ---------------------------------------------------------------------- #
# 演练重置（仅 CALIB_ALLOW_RESET=1）
# ---------------------------------------------------------------------- #
@bp.post("/api/admin/reset")
def admin_reset():
    if not ALLOW_RESET:
        return error("reset disabled: set CALIB_ALLOW_RESET=1", 403)
    body = request.get_json(silent=True)
    confirmed = (isinstance(body, dict) and body.get("confirm") is True) or \
        request.args.get("confirm") == "1"
    if not confirmed:
        return error('reset 需要 {"confirm": true}')
    st = store().reset()
    st["reset_allowed"] = ALLOW_RESET
    st["pid"] = os.getpid()
    return jsonify({"ok": True, "action": "reset", "status": st})
