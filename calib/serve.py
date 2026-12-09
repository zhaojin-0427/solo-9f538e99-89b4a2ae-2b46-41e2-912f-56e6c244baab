"""本机直接启动入口（Werkzeug 多线程服务器，单进程，PID 稳定）。

用法：
    CALIB_DATA_DIR=./data CALIB_ALLOW_RESET=1 python3 -m calib.serve
"""
from .app import create_app
from .config import HOST, PORT

app = create_app()

if __name__ == "__main__":
    print(f"[calib] data dir: {app.extensions['calib_store'].data_dir}")
    print(f"[calib] listening on http://{HOST}:{PORT} (threaded, no reloader)")
    app.run(host=HOST, port=PORT, threaded=True, use_reloader=False)
