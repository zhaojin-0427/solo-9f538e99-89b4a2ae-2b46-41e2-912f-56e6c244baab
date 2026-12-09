# 测量台校准页：4 KiB 块更正 · 64 MiB 整表下载 · 旧模式缺陷与修复演练

测量台按**块号**提交 4 KiB 校准更正，仪器下载整张 64 MiB（16384 × 4096 B）二进制表。
本仓库用 **Flask** 实现 Linux 校准页，完整保留并复现“旧模式回执成功、原系数没变、
文件却变长”的缺陷，给出块覆盖（copy-on-write overlay）修复、下载版本钉住、
运行时切换/回退（PID 不变），并附带 64 MiB 确定性样表生成器与纯标准库
Python 端到端演练脚本。

**返检核验**：校准页新增「🧾 整表核验」入口——仪器返检只带回一份无版本号的
64 MiB 整表时，上传后服务端按已确认版本链逐字节匹配，显示**最早相同版本的回执
序号**（原始表记为 `0`）；各块即使都曾出现、只要从未同时生效则显示**无匹配**；
长度不符直接报错。核验为流式分块比对，服务进程 RSS 峰值较空闲增量实测
约 4–5 MiB（预算 32 MiB）；版本链持久化在数据卷，重启后同一旧表仍查到同一序号。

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
    ├── journal.jsonl         # 只增更正审计日志（含尾部恢复来源/槽位）；核验版本链的事实来源
    └── blocks/000001-b1000.bin ...   # 每笔已确认更正的不可变 4KiB 载荷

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
| `POST /api/table/verify` | **整表核验**：上传恰好 64 MiB 带回表（`application/octet-stream` 原始体，或 `multipart` 字段 `file`），返回最早逐字节相同版本的回执序号（原表 `receipt_seq=0`）；从未同时生效 `match:false`；长度不符 HTTP 400 `code=length_mismatch`。别名 `POST /api/verify`、`POST /api/table/version-check` |
| `GET /api/table/versions` | 已确认版本链：回执序号 `0`（原表）..当前 seq，含块号/标签/来源/SHA-256 |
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

## 整表核验：无版本号返检表找回回执序号

仪器返检时只带回一份二进制校准表、没有版本号。校准员把这份**与下载格式相同的
64 MiB 整表**传到校准页「🧾 整表核验」卡片（或直接调 API），服务端回答它
“是否完整生效过、对应哪一笔回执”。

### 版本链语义

- 回执序号 **`0`** 永远对应原始表：`table.bin` 前 64 MiB 确定性样表
  （SHA-256 `3c40be9a…cf752`，永不改写）。
- `overlay/journal.jsonl` 中每一笔 `kind=correction` 的已确认更正有全局递增
  `seq`，即该笔更正回执的序号（与 `POST /api/corrections` 返回的
  `receipt.seq` 一致；尾部错写恢复也按恢复顺序入账）。
- 按 seq 重放全部更正（同块取最大 seq = 最后一笔已确认），每一笔更正之后的
  逻辑整表就是一个**版本**：版本 `v` = 原表 + 所有 `seq ≤ v` 的覆盖。
- 核验从 `0` 开始按序找第一个与上传表**逐字节相同**的版本，返回其
  `receipt_seq`（可能有多个同字节版本，`matched_seqs` 列出全部，取最早）。
- **无匹配**：上传表与快照内所有版本都不同。典型情形是各块载荷都曾出现，
  但历史上从未有一个版本让这些块处于该组合（例如块 1000 先有 BAD-A、后被
  BAD-B 覆盖，块 2000 的 BAD-C 在其后才确认——`{BAD-A@1000 + BAD-C@2000}`
  这张表从未同时生效）。比对的是累计版本快照，不是“每块最新载荷”的拼装。
- 旧模式 `O_APPEND` 追加在表尾的 4 KiB 错写槽**不是** 64 MiB 版本
  （legacy 下载变长 > 64 MiB，且未进入覆盖 journal），不参与核验候选。

### 时序、并发与持久化

- 候选版本链在视图处理的**最开始、读取请求体之前**快照（短持存储事务锁读
  journal 前缀与 `store.seq` 水位，响应字段 `snapshot_seq` 即该水位）。
  因此核验只认**服务开始接收上传时已确认**的版本；64 MiB 慢上传期间新确认的
  更正照常落账（核验不持存储长锁、不阻塞更正接口，实测并发更正往返约 0.02 s），
  但 seq 高于快照水位，不影响本次结果；下一次核验即包含新版本。
- 版本链事实全部在数据卷（journal + 不可变块载荷 + 原表前缀）。服务/容器
  重启后 Store 重放 journal，同一张旧表仍返回同一回执序号（已用重启前后
  `0..5` 全向量回归验证）。

### 长度与内存

- 上传体必须恰好 `67 108 864` 字节：`Content-Length` 不符立即 400；
  分块流式读取途中发现短/长也抛 `length_mismatch`（HTTP 400，带
  `expected_bytes`/`received_bytes`）。页面在选择文件时也会先做本地长度提示。
- 核验引擎（`calib/verify.py`）按 4 KiB 块流式读取上传体，每个表块只与
  各候选版本在该块的“期望字节组”比较（同一生效来源合并为一组，每组一次
  4 KiB `memcmp`），不落地第二份整表、不把 64 MiB 读进内存；multipart 大文件
  由 Werkzeug 自动 spool 到临时盘。实测 gunicorn 单 worker 核验全程
  RSS 峰值较空闲增加 **约 4–5 MiB**（10 ms 采样，预算 32 MiB）。

### 调用示例

```bash
# 页面路径：POST 原始二进制（页面“开始核验”按钮即此路径，流式）
curl -s -X POST http://127.0.0.1:8080/api/table/verify \
  -H 'Content-Type: application/octet-stream' \
  --data-binary @instrument-table-64mib.bin | python3 -m json.tool
# => {"ok": true, "match": true, "receipt_seq": 4, "matched_seqs": [4],
#     "snapshot_seq": 4, "upload_sha256": "0add4b0b…", ...}
# 原表上传 => receipt_seq = 0；从未同时生效的组合 => match=false, receipt_seq=null

# 也支持 multipart（字段名 file）
curl -s -X POST http://127.0.0.1:8080/api/table/verify \
  -F 'file=@instrument-table-64mib.bin;type=application/octet-stream'

# 查看当前版本链
curl -s http://127.0.0.1:8080/api/table/versions

# 一键验收（纯标准库；--data-dir 指向服务同一数据卷可重放构造全部版本向量，
# 并自动构造“从未同时生效”组合、长度用例与 RSS 增量检查）
python3 tools/verify_check.py --base-url http://127.0.0.1:8080 \
  --data-dir "$PWD/data"
```

## 目录

```
calib/            Flask 应用（config/tablefmt/legacy/store/verify/app/views/templates）
                  verify.py = 整表核验引擎（版本链快照 + 4KiB 分块流式逐版本匹配，内存有界）
tools/            make_sample.py、readback_check.py、verify_check.py（核验验收）、
                  legacy_writer_cli.py、strace_repro.sh、measure_disk.py、run_drill.sh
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
