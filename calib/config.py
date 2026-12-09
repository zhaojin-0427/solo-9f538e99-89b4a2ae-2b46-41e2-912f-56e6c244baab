"""运行配置。所有常量都可由环境变量覆盖，容器与本机使用同一份代码。"""
from __future__ import annotations

import os
from pathlib import Path

#: 单个校准更正块固定 4 KiB（测量台按块号提交）
BLOCK_SIZE: int = int(os.environ.get("CALIB_BLOCK_SIZE", "4096"))

#: 64 MiB 样表 = 16384 个 4 KiB 块
TABLE_BLOCKS: int = int(os.environ.get("CALIB_TABLE_BLOCKS", "16384"))
TABLE_SIZE: int = BLOCK_SIZE * TABLE_BLOCKS  # 67_108_864 == 64 MiB

#: 交付的磁盘预算上限（修复期间数据卷新增实占峰值）
DISK_BUDGET_BYTES: int = int(os.environ.get("CALIB_DISK_BUDGET_BYTES", str(65 * 1024 * 1024)))

#: 数据目录：table.bin（原始 64 MiB 表，旧模式追加会使其变长）、
#: overlay/blocks（修复模式的 4 KiB 更正块）、journal.jsonl、state.json
DATA_DIR: Path = Path(
    os.environ.get("CALIB_DATA_DIR", str(Path.cwd() / "data"))
).resolve()

#: 启动 / 重置后的默认模式。演练叙事从旧模式开始，再切换到修复模式。
INITIAL_MODE: str = os.environ.get("CALIB_INITIAL_MODE", "legacy").strip().lower()
if INITIAL_MODE not in ("legacy", "fixed"):
    INITIAL_MODE = "legacy"

#: 是否允许 POST /api/admin/reset（演练/实验环境开启；生产可关闭）
ALLOW_RESET: bool = os.environ.get("CALIB_ALLOW_RESET", "0") == "1"

HOST: str = os.environ.get("CALIB_HOST", "0.0.0.0")
PORT: int = int(os.environ.get("CALIB_PORT", "8080"))

#: 下载在客户端暂停时，服务端流式发送的读块大小
STREAM_CHUNK: int = 1 << 20  # 1 MiB
