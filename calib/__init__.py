"""校准页服务包。

模块划分:
- config:   运行参数（全部可用环境变量覆盖，便于 Docker Compose）
- tablefmt: 64 MiB 校准表的 4 KiB 块二进制格式、确定性样表生成与解析
- legacy:   旧模式缺陷写入路径（O_APPEND 追加，块号被忽略）—— 故障复现对象
- store:    表文件 + 4 KiB 块覆盖层 + 只增日志 + 状态/磁盘计量
- app:      Flask 应用工厂与全部路由
- wsgi:     gunicorn 入口 ``calib.wsgi:app``
- serve:    本机直跑入口 ``python -m calib.serve``（Werkzeug 多线程）
"""

__version__ = "1.0.0"
