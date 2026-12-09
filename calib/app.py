"""Flask 应用工厂。"""
from __future__ import annotations

import logging
from pathlib import Path

from flask import Flask

from .config import DATA_DIR
from .store import Store
from .views import bp


def create_app(data_dir: str | Path | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
        static_folder=str(Path(__file__).resolve().parent / "static"),
    )
    app.json.ensure_ascii = False
    app.json.sort_keys = False  # 回执字段保持写入顺序，便于演练/人工阅读

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # 单一 Store 实例（gunicorn 以 -w 1 --threads N 运行，线程共享）
    app.extensions["calib_store"] = Store(data_dir or DATA_DIR)
    app.register_blueprint(bp)

    return app
