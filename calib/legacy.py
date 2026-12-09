"""旧模式（legacy）写入路径 —— 本次定位并保留的缺陷实现。

故障现象（演练中可稳定复现）
----------------------------
测量台按块号提交 4 KiB 更正块，块号 ``block`` 的正确落点是
``block * 4096``。旧版服务的写入函数却以 **O_APPEND** 打开整张表：

    fd = os.open(table_path, O_WRONLY | O_CREAT | O_APPEND, 0o644)
    os.write(fd, payload)

O_APPEND 保证每次 write 都在“当前 EOF”处落盘，于是：

1. 接口回执仍报成功 —— ``os.write`` 写满 4096 字节，函数返回 ``ok=True``；
2. 目标块原系数不变 —— 例如 block=1000 的偏移 4,096,000 处从未被写；
3. 文件变长 —— 每笔更正让表文件增加 4096 字节，三笔错写后
   ``table.bin`` 从 64 MiB 变为 64 MiB + 3*4 KiB；
4. 三笔载荷按提交顺序堆在文件尾部的 4 KiB 槽位里，且载荷自带块头
   （magic/block_id/tag/CRC），读回即可把“错写记录”重新映射回目标块。

strace 判据（见 evidence/strace-legacy.log 的关键行）
------------------------------------------------------
``openat(AT_FDCWD, ".../data/table.bin", O_WRONLY|O_CREAT|O_APPEND, 0644) = 3``
随后只有 ``write(3, <4096 字节块头...>, 4096) = 4096``，
**没有** 任何以 ``block*4096`` 为参数的 ``lseek`` / ``pwrite64``；
``fstat`` 显示 ``st_size`` 每次增加 4096。

修复模式（见 :mod:`calib.store`）不再触碰原表前缀，而是把每笔已确认更正
存入块覆盖层（同块以最大 seq 为准 = 最后一笔已确认），下载时按块拼装
64 MiB 逻辑表，长度恒为 64 MiB。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .config import BLOCK_SIZE


def legacy_write_block(
    table_path: str | Path,
    block: int,
    payload: bytes,
    block_size: int = BLOCK_SIZE,
) -> dict[str, Any]:
    """旧模式的“按块更正”：接收块号，但实际把载荷追加到 EOF。

    这是刻意保留的历史缺陷代码，Flask 路由在 ``mode == "legacy"`` 时调用它，
    演练脚本的 strace 复现也直接调用本函数，保证“被 strace 的代码”和
    “线上路由的代码”是同一份。
    """
    if not isinstance(block, int) or block < 0:
        raise ValueError(f"invalid block number: {block!r}")
    if len(payload) != block_size:
        raise ValueError(
            f"correction block must be exactly {block_size} bytes, got {len(payload)}"
        )

    path = Path(table_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    size_before = path.stat().st_size if path.exists() else 0

    # ↓↓↓ 缺陷所在：O_APPEND 使 block 偏移完全失效 ↓↓↓
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        view = memoryview(payload)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(f"short write on legacy table: {n}")
            written += n
        os.fsync(fd)
    finally:
        os.close(fd)
    # ↑↑↑ 缺陷结束 ↑↑↑

    size_after = path.stat().st_size
    return {
        "ok": True,  # 旧模式：字节写满即报成功（回执与真实语义不符）
        "mode": "legacy",
        "bug": "block-offset-ignored-O_APPEND",
        "block": block,
        "block_size": block_size,
        "payload_bytes": len(payload),
        "requested_offset": block * block_size,
        "appended_offset": size_before,  # 真实落点 = 追加前 EOF
        "table_size_before": size_before,
        "table_size_after": size_after,
        "bytes_grew": size_after - size_before,
        "placement": "eof-append",
        "note": "legacy path appends the 4 KiB payload at EOF; block number is ignored",
    }
