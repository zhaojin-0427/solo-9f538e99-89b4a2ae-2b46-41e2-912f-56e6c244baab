# 校准页镜像：Debian 12 + Python 3.11，与本机实测环境一致
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CALIB_DATA_DIR=/data \
    CALIB_HOST=0.0.0.0 \
    CALIB_PORT=8080 \
    CALIB_ALLOW_RESET=1 \
    CALIB_INITIAL_MODE=legacy

# strace 用于在容器内对服务进程做系统调用定位；curl 便于运维下载/核验
RUN apt-get update \
    && apt-get install -y --no-install-recommends strace curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN python -m pip install --upgrade pip \
    && pip install -r /app/requirements.txt

COPY calib /app/calib
COPY tools /app/tools
COPY drill /app/drill

RUN mkdir -p /data /app/evidence
VOLUME ["/data"]

EXPOSE 8080

HEALTHCHECK --interval=5s --timeout=5s --start-period=15s --retries=12 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8080/api/healthz',timeout=3); sys.exit(0 if r.status==200 else 1)"

# 单 worker + 多线程：
#  - 模式状态在同一进程内一致，/api/status 的 PID 在切换/回退期间不变；
#  - 被暂停的慢下载占用一个线程，不阻塞状态查询与新下载。
CMD ["gunicorn", "-k", "gthread", "-w", "1", "--threads", "16", \
     "-b", "0.0.0.0:8080", "--timeout", "300", "--graceful-timeout", "30", \
     "calib.wsgi:app"]
