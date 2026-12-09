# 测量台校准页：4 KiB 块更正 · 64 MiB 整表下载 · 旧模式缺陷与修复演练

测量台按**块号**提交 4 KiB 校准更正，仪器下载整张 64 MiB（16384 × 4096 B）二进制表。
本仓库用 **Flask** 实现 Linux 校准页，完整保留并复现“旧模式回执成功、原系数没变、
文件却变长”的缺陷，给出块覆盖（copy-on-write overlay）修复、下载版本钉住、
运行时切换/回退（PID 不变），并附带 64 MiB 确定性样表生成器与纯标准库
Python 端到端演练脚本。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 校准页: http://127.0.0.1:8080
# 健康检查: curl http://127.0.0.1:8080/api/healthz
```

首次启动时，容器在命名卷 `calib-data`（挂载到 `/data`）中用与本仓库相同的
确定性格式生成 64 MiB 样表（SHA-256 见 `evidence/sample-sha256.txt`，
值为 `3c40be9a8dc982f3f52e9743955dec68a0b61e4abac3b98974fba875a09cf752`）。

另开一个终端跑完整演练（宿主机只需 Python 3，无需安装任何依赖）：

```bash
bash tools/run_drill.sh
# 等价于:
python3 drill/drill.py --base-url http://127.0.0.1:8080 --reset
```

演练结果写入 `evidence/drill-result.json`、`evidence/disk-peak.json`，
控制台全文可 `tee evidence/drill-transcript.txt`。

> 宿主机端口可用 `CALIB_HOST_PORT=18080 docker compose up --build` 覆盖。

## 本机直跑（无 Docker 时）

```bash
python3 -m pip install --user Flask==3.0.3 gunicorn==27.0.1   # 或 pip install -r requirements.txt
CALIB_DATA_DIR="$PWD/data" CALIB_ALLOW_RESET=1 CALIB_INITIAL_MODE=legacy \
  python3 -m gunicorn -k gthread -w 1 --threads 16 \
  -b 127.0.0.1:8080 --timeout 300 calib.wsgi:app
# 或单进程开发服务器:
CALIB_DATA_DIR="$PWD/data" CALIB_ALLOW_RESET=1 python3 -m calib.serve
python3 drill/drill.py --base-url http://127.0.0.1:8080 --reset --data-dir "$PWD/data"
```

## 故障定位复现（strace + 读回字节）

```bash
# 需要 strace（Debian: apt-get install -y strace；本机无 root 时见 REPORT 附录）
STRACE=$(command -v strace) bash tools/strace_repro.sh
```

产物：

- `evidence/strace-legacy.log`（完整系统调用追踪）与
  `evidence/strace-legacy-key-lines.txt`（关键行摘录）；
- `evidence/readback-before-fix.txt` / `.json`（读回定位报告）；
- `evidence/legacy-writer-receipts.json`（三笔回执）。

关键判据（真实 strace 行）：

```
openat(..., "/workspace/data/table.bin", O_WRONLY|O_CREAT|O_APPEND, 0644) = 3
write(3, "CALBLK01\350\3\0\0\1...BAD-A...", 4096) = 4096
... newfstatat(... table.bin, {st_size=67112960 ...})   # 64MiB + 4096
```

三次写入均为 `O_APPEND` 追加、`write` 4096，open 与 write 之间没有任何
以 `block*4096` 为参数的 `lseek/pwrite64`；块头里的 block_id 依次是
1000（`\350\3\0\0`）、1000、2000（`\320\7\0\0`），标签 BAD-A/BAD-B/BAD-C。
读回显示 block 1000/2000 前缀字节与样表逐字节相同，三笔载荷位于
偏移 `67108864 / 67112960 / 67117056` 的尾部 4 KiB 槽位。

## 架构与语义

```
data/（= Docker 命名卷 calib-data）
├── table.bin                 # 唯一的 64 MiB 物理表（确定性样表）
│                             #  旧模式 O_APPEND 会在尾部追加 4KiB 错写块（+12KiB/+16KiB）
├── base.sha256
├── state.json                # mode / seq / legacy_count（原子替换）
├── .store.lock               # fcntl 跨进程串行化
└── overlay/
    ├── journal.jsonl         # 只增更正审计日志（含尾部恢复来源/槽位）
    └── blocks/000001-b1000.bin ...   # 每笔已确认更正的不可变 4KiB 载荷
```

三种下载视图（`GET /api/table/download?view=`）：

| view | 字节来源 | 长度 | 语义 |
|---|---|---|---|
| `original` | `table.bin` 前 64 MiB 前缀 | 67 108 864 | 永不改变的原始表；修复前发起、暂停在半路的旧下载最终交付它 |
| `fixed` | 原表按块读取 + overlay 替换 | 67 108 864 | 补正表；同块以 journal 最大 seq 为准（**最后一笔已确认**） |
| `legacy`/`raw` | `table.bin` 全文件 | 64 MiB + 追加 | 旧模式仪器下载到的真实（变长）文件 |
| `current` | 跟随当前模式：fixed→fixed，legacy→legacy | 视模式 | 页面默认下载 |

下载生成器在请求开始时快照覆盖映射；`original` 更是直接绑定永不改写的
64 MiB 前缀。因此“旧下载停在半途 → 启用修复/恢复/新更正 → 新下载取补正表
（同块最后一笔）→ 放行旧下载仍得完整原表”由存储模型本身保证。

模式切换/回退是进程内状态 + `state.json` 原子落盘，**不重启进程**；
Compose 固定 `gunicorn -w 1 --threads 16`，故 `/api/status.pid`
在切换/回退期间恒定，慢下载只占用一个线程，不阻塞状态查询。

## HTTP API 摘要

| 方法与路径 | 说明 |
|---|---|
| `GET /` | 中文校准页（状态轮询、模式切换/回退、提交块、下载、块读回、日志） |
| `GET /api/healthz` | 存活探针（Compose healthcheck 使用） |
| `GET /api/status` | 模式、PID、表长、计数、覆盖块、数据目录实占/卷空间 |
| `POST /api/mode` | `{"mode":"legacy"\|"fixed"}` 切换/回退 |
| `POST /api/switch` / `/api/repair/enable` / `/api/rollback` | 语义别名 |
| `POST /api/corrections` | 提交 4 KiB 块：JSON `{block,data_hex}` 或 `{block,seed,tag}`；`application/octet-stream?block=n`；`multipart` 文件 |
| `POST /api/repair/recover-legacy` | 扫描 `table.bin` 尾部 4 KiB 槽（magic+CRC+块号校验），按序恢复为 fixed 更正 |
| `GET /api/blocks/<n>?view=` | 单块读回：块头解析 + SHA-256 + 完整 Hex |
| `GET /api/table/download?view=` | 流式整表下载（带 Content-Length / X-Table-View） |
| `GET /api/table/meta?view=` | 视图长度与 SHA-256 |
| `GET /api/journal?limit=50` | 更正日志 |
| `POST /api/admin/reset` | `{"confirm":true}` 重建样表、清覆盖层（需 `CALIB_ALLOW_RESET=1`） |

curl 示例：

```bash
# 旧模式三笔错写（两笔同块 1000）
python3 - <<'PY'
import sys; sys.path.insert(0,'.')
from calib import tablefmt
for block,tag,seq in [(1000,"BAD-A",1),(1000,"BAD-B",2),(2000,"BAD-C",3)]:
    open(f"/tmp/{tag}.hex","w").write(tablefmt.make_block(block,tag,seq).hex())
PY
curl -s -X POST localhost:8080/api/mode -H 'Content-Type: application/json' -d '{"mode":"legacy"}'
curl -s -X POST localhost:8080/api/corrections -H 'Content-Type: application/json' \
  -d "{\"block\":1000,\"data_hex\":\"$(cat /tmp/BAD-A.hex)\"}"
# 切换修复 + 恢复尾部错写
curl -s -X POST localhost:8080/api/mode -H 'Content-Type: application/json' -d '{"mode":"fixed"}'
curl -s -X POST localhost:8080/api/repair/recover-legacy
# 下载补正表并核验块
curl -o fixed.bin "localhost:8080/api/table/download?view=fixed"
```

## 目录

```
calib/            Flask 应用（config/tablefmt/legacy/store/app/views/templates）
tools/            make_sample.py、readback_check.py、legacy_writer_cli.py、
                  strace_repro.sh、measure_disk.py、run_drill.sh
drill/drill.py    端到端演练（44 项断言，纯标准库）
evidence/         真实运行证据：strace 日志/摘录、读回报告、drill-result.json、
                  disk-peak.json、compose 渲染配置、演练转录
Dockerfile        python:3.11-slim + Flask/gunicorn + strace/curl
docker-compose.yml 校准页服务 + calib-data 命名卷 + evidence 绑定挂载 + healthcheck
REPORT.md         交付报告：已实现功能、实测结果、磁盘峰值、待补项
```

## 磁盘预算设计

修复期间数据卷新增实占峰值实测 **64.047 MiB**（文件 `st_blocks` 口径，
含目录的 `du` 口径 64.059 MiB），低于 65 MiB（68 157 440 B）预算。
关键是**不为“新表”复制第二份 64 MiB**：补正表是 `table.bin` + 少量
4 KiB 覆盖块的逻辑拼装；全部物理新增仅为 64 MiB 原表、最多 4 个
4 KiB 更正块、journal/state 与旧模式追加的 16 KiB 尾部。详见
`REPORT.md` 与 `evidence/disk-peak.json`。
