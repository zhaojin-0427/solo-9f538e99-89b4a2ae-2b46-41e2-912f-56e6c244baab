"""gunicorn / WSGI 入口：``gunicorn -k gthread -w 1 --threads 16 calib.wsgi:app``。

单 worker + 多线程：模式状态在进程内与 state.json 中一致，``/api/status``
报告的 PID 在切换/回退期间保持不变；慢下载占用独立线程，不阻塞状态查询。
"""
from .app import create_app

app = create_app()
