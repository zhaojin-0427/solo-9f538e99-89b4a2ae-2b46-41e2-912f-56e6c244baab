# 校准页交付报告：块号更正、整表下载、旧模式缺陷定位与修复演练

- 交付日期：2026-12-09
- 工作目录：`/workspace`（git 基线提交 `ef7cc0c` 为空树归档，本次全部为新增文件）
- 结论：**任务要求的功能全部实现，端到端演练在本机实跑两轮、各 44/44 断言通过**；
  缺陷已用真实 `strace` 与读回字节定位；规定的“半途暂停下载 → 切换修复 →
  新下载取补正表（同块最后一笔）→ 放行旧下载交付完整原表 → 再更正一块 →
  切换/回退状态查询与 PID → 回退后复现旧故障且补正表仍可下载”情节全部复现。
- 唯一环境性缺口：本沙箱**没有 Docker 守护进程、无 root、且禁止 unprivileged user namespace**，
  无法在此机实际执行 `docker compose up`；Compose 编排已用官方 Compose v2.29.7
  插件 `config` 校验通过，且容器启动所用的同一条 gunicorn 命令已在本机实跑并通过全演练
  （详见第 7、9 节与“待补项”）。

---

## 1. 已实现功能

| 需求 | 实现 |
|---|---|
| Flask Linux 校准页 | `calib/` 包 + `calib/templates/index.html` 单页中文界面（状态 2s 轮询、模式切换/回退按钮、4 KiB 块提交（特征块/Hex/文件上传）、四种视图下载与哈希校验、块读回、日志） |
| 提交 4 KiB 更正块 | `POST /api/corrections`：JSON `data_hex`/`data_b64`/`seed`、`application/octet-stream?block=`、`multipart` 文件；严格校验块号 0–16383 与长度 4096 |
| 下载整张二进制表 | `GET /api/table/download?view=original\|fixed\|legacy\|current`，流式 1 MiB 分块、带 `Content-Length`/`X-Table-View`，支持客户端中途暂停的 TCP 背压 |
| 切换 | `POST /api/mode {"mode":"fixed"}`、`POST /api/switch`、`POST /api/repair/enable`：legacy→fixed（启用修复），运行时生效、不重启 |
| 回退 | `POST /api/rollback` 或 `POST /api/mode {"mode":"legacy"}`：回到旧缺陷写入路径；覆盖层与补正表保留，`view=fixed` 仍可下载 |
| 旧模式故障保留与复现 | `calib/legacy.py` 的 `legacy_write_block()` 原样保留 `O_WRONLY\|O_CREAT\|O_APPEND` 追加缺陷；legacy 模式路由与 strace CLI 共用同一函数 |
| strace + 读回定位 | `tools/strace_repro.sh`（真实 strace 6.1）、`tools/readback_check.py`；证据在 `evidence/strace-*.log`、`evidence/readback-before-fix.*` |
| 64 MiB 样表 | `calib/tablefmt.py` 确定性块格式（magic/块号/序号/标签/CRC32 + SHAKE 体）+ `tools/make_sample.py`；16384×4096 = 67 108 864 B，SHA-256 `3c40be9a…f752` |
| Python 演练脚本 | `drill/drill.py`（纯标准库，44 项断言），完整覆盖任务书情节并产出 JSON 证据 |
| 磁盘峰值报告 | 演练每个检查点采样 `st_blocks*512` 实占，写 `evidence/disk-peak.json`；`tools/measure_disk.py` 可独立复核 |
| Docker Compose 启动 | `Dockerfile`（python:3.11-slim + Flask 3.0.3 + gunicorn 27.0.1 + strace/curl + healthcheck）、`docker-compose.yml`（服务、`calib-data` 命名卷、`./evidence` 挂载、端口/重置开关） |
| 服务 PID 不变 | Compose 固定 `gunicorn -w 1 --threads 16`；状态接口返回进程 PID；演练全程监视（主跑 25 轮询 + 12 次切换期间 234 次高频轮询，PID 恒为 506） |

## 2. 故障是如何被定位的（strace + 读回字节）

复现命令（本机用解包的 strace 6.1 + 本地 libunwind，无需 root；Docker 镜像内已 apt 安装 strace）：

```bash
STRACE=/workspace/.toolchain/bin/strace bash tools/strace_repro.sh
```

`evidence/strace-legacy-key-lines.txt` 关键行（完整 730 行见 `evidence/strace-legacy.log`）：

```
newfstatat(... "/workspace/data/table.bin", {st_size=67108864 ...})          # 写前 64 MiB
openat(AT_FDCWD, "/workspace/data/table.bin", O_WRONLY|O_CREAT|O_APPEND|O_CLOEXEC, 0644) = 3
write(3, "CALBLK01\350\3\0\0\1\0\0\0\1...BAD-A...", 4096) = 4096              # \350\3\0\0 = 块号 1000
fsync(3) = 0
newfstatat(... table.bin, {st_size=67112960 ...})                             # +4096
openat(... O_APPEND ...) = 3
write(3, "CALBLK01\350\3\0\0\1...\2...BAD-B...", 4096) = 4096                 # 同一块 1000 第二笔
newfstatat(... table.bin, {st_size=67117056 ...})
openat(... O_APPEND ...) = 3
write(3, "CALBLK01\320\7\0\0\1...\3...BAD-C...", 4096) = 4096                 # \320\7\0\0 = 块号 2000
newfstatat(... table.bin, {st_size=67121152 ...})                             # 64MiB + 12KiB
```

判据：

1. 三次打开都带 **`O_APPEND`**，三次 `write` 都写满 4096 并 `fsync`，所以**回执 `ok:true`**；
2. open 与 write 之间**没有**以 `block*4096`（1000→4 096 000、2000→8 192 000）为参数的
   `lseek`/`pwrite64` —— 块号被完全忽略，载荷落在写前 EOF
   （回执字段 `appended_offset` 分别为 67 108 864 / 67 112 960 / 67 117 056）；
3. `fstat` 显示文件每次 +4096，三笔后长度 **67 121 152 = 64 MiB + 3×4 KiB**；
4. 读回（`evidence/readback-before-fix.txt`）：block 1000/2000/3000/4000 在前缀中的字节
   与确定性样表 `unchanged_vs_sample=True`（例如 block 1000 SHA-256
   `453362a8…e4e1d`）；三个尾部 4 KiB 槽位经块头 magic+CRC 校验，分别是
   `BAD-A@block1000`（sha `89585a84…`）、`BAD-B@block1000`（sha `ee4c964d…`）、
   `BAD-C@block2000`（sha `23d18658…`）。

对**正在运行的 Flask 服务**也做了同样捕获：用
`strace -f … python3 -m calib.serve` 在 8081 端口跑完整演练，
完整日志 `evidence/strace-live-server.log`（14.9 MB），摘录
`evidence/strace-live-key-lines.txt`。其中 HTTP 工作线程（TID 629/630/632）
的三次旧模式写入与上面逐字同构；回退后第 4 笔（TID 806）为
`RB-BAD`、块号字节 `\240\17\0\0`=4000、seq=5，表长 67 121 152→67 125 248；
同一 trace 还记录了修复模式把恢复载荷写入
`overlay/blocks/000001-b1000.bin.tmp`（`O_WRONLY|O_CREAT|O_TRUNC`）
→ `os.replace` 改名，以及下载线程 `O_RDONLY` 读取覆盖块拼装补正表的过程。

## 3. 修复设计（为什么能同时满足暂停下载、最后一笔、长度不变、回退后仍可下载）

- **单一物理 64 MiB 原表 + 块覆盖层**：修复模式从不就地改写 `table.bin` 前缀；
  每笔确认更正写为不可变 `overlay/blocks/<seq>-b<block>.bin`（4096 B，
  temp+fsync+rename）并追加 `overlay/journal.jsonl`。启动/重放 journal 重建索引，
  同块后到的记录覆盖先到者 ⇒ **最后一笔已确认生效**。
- **尾部错写恢复** `POST /api/repair/recover-legacy`：扫描 `table.bin` 中
  `[64MiB, EOF)` 的 4 KiB 槽，逐槽做 magic + CRC32 + 块号范围校验，按槽位顺序入账；
  演练中三槽恢复为 commit seq 1/2/3，block 1000 最终取第二槽 **BAD-B**，
  block 2000 取 **BAD-C**；已恢复的 `tail_offset` 不重复入账。
- **下载视图与请求级钉住**：`original` 只读 `table.bin` 前 64 MiB（旧模式追加不影响前缀）；
  `fixed` 在请求开始快照覆盖映射、按块用覆盖载荷替换原表块，输出恒为 64 MiB；
  `legacy` 输出含追加尾部的真实文件。客户端暂停读取时，服务端生成器因 TCP 背压
  阻塞在各自线程，不持有全局锁、不影响其他请求。
- **切换/回退无重启**：模式存内存并原子写 `state.json`（tmp+replace+fsync 目录），
  提交用 `threading.RLock` + `fcntl.flock` 串行；Compose 单 worker 多线程保证
  PID 与模式视图一致。回退只切换写入路径与 `current` 默认视图，**不删除覆盖层**，
  所以 `view=fixed` 补正表始终可下载。

## 4. 演练脚本与实测结果（主跑：gunicorn，即 Docker CMD 同款）

启动方式（与 `Dockerfile` CMD 完全相同的 WSGI 入口与参数，仅绑定 127.0.0.1）：

```bash
CALIB_DATA_DIR=/workspace/data CALIB_ALLOW_RESET=1 CALIB_INITIAL_MODE=legacy \
  python3 -m gunicorn -k gthread -w 1 --threads 16 -b 127.0.0.1:8080 \
  --timeout 300 --graceful-timeout 30 calib.wsgi:app
# master PID 505 / worker(应用) PID 506
python3 drill/drill.py --base-url http://127.0.0.1:8080 --reset \
  --data-dir /workspace/data --evidence-dir /workspace/evidence
```

结果（`evidence/drill-result.json`，全文转录 `evidence/drill-transcript.txt`）：

```
演练结果：44/44 通过，0 失败        进程退出码 0
服务 PID：506，全程 observed_pids=[506]
常驻状态监视：25 次轮询，0 失败
12 次连续切换/回退并发期间：FastStatusPoller 234 次高频查询，0 失败，PID 全部=506
磁盘实占峰值：64.047 MiB（预算 65 MiB）
```

规定情节的关键实测值：

| 情节 | 实测 |
|---|---|
| 三笔错写回执成功 | HTTP 200 `ok:true mode:legacy`；`table_size` 67 108 864→67 112 960→67 117 056→67 121 152；`bytes_grew` 均 4096；`placement=eof-append` |
| 两笔同块 | block 1000 的 BAD-A(seq1)、BAD-B(seq2) 分别落在尾部 slot0/slot1；恢复后 block 1000 = **BAD-B**（SHA `ee4c964d…`，commit seq=2） |
| 目标块原系数没变 | `/api/blocks/1000?view=original` 与 `sample_block(1000)` Hex 完全一致；整表前 64 MiB SHA `3c40be9a…` |
| 整表下载停在半途 | `PausedDownload` 读到 **33 554 432 B（正好 32 MiB）** 后挂起，连接保持、`Content-Length=67108864`、`X-Table-View=original` |
| 暂停中切换修复 | `POST /api/mode fixed` 200，`pid=506` 不变；切换后连续 10 次状态查询全成功 |
| 暂停中恢复三笔 | `recovered_count=3`，序列 `[(0,1000,BAD-A,1),(1,1000,BAD-B,2),(2,2000,BAD-C,3)]`，`invalid_slots=[]` |
| 暂停中新下载 | `view=current`→fixed，长度 67 108 864，SHA `f3afd305…8b20`；与“样表 + {1000:BAD-B,2000:BAD-C}”逐字节相等；全表仅 block 1000/2000 两个块与样表不同 |
| 放行旧下载 | 读完 67 108 864 B，SHA `3c40be9a…f752`，**与确定性样表、与宿主机 `data/table.bin` 前 64 MiB 物理前缀三者一致** |
| 修复后再更正一块 | block 3000 提交 FIX-D（fixed commit seq=4）；新下载 SHA `0add4b0b…177a9`，长度仍 64 MiB；与上一份补正表相比差异块恰为 `[1000,2000,3000]`（block 3000 读到 FIX-D）；`/api/table/meta` 哈希一致 |
| 回退 | `POST /api/rollback` 200 `action=rollback new_mode=legacy pid=506`；回退后 20 次连续状态查询 + 12 次切换压测全部成功 |
| 回退后复现旧故障 | block 4000 提交 RB-BAD：回执成功，`table_size_before=67121152 after=67125248`，`appended_offset=67121152`（第 4 个尾部槽）；block 4000 前缀仍为 ORIGINAL（SHA `e6ae174c…1245`）；legacy 下载末槽等于 RB-BAD（SHA `ca95a74f…9d2e`） |
| 回退后补正表仍可下载 | `view=fixed` 下载 67 108 864 B，SHA 仍为 `0add4b0b…177a9`（含 B/C/D）；block 1000=BAD-B、block 3000=FIX-D；`view=current` 则跟随 legacy 给出 64MiB+16KiB |
| 校准页本身 | `GET /` 200，21 029 字节，含标题与全部关键控件/接口引用 |

**第二轮实跑（strace 包裹真实服务）**：在 8081 端口用
`strace -f … python3 -m calib.serve` + 独立数据目录再跑同一脚本，
`evidence/live-run/drill-result.json` 同样 **44/44 通过、退出码 0**，
服务 PID 596 全程不变；该轮的系统调用证据即第 2 节的 live trace。
两轮结果哈希完全可复现（确定性样表与载荷构造）。

## 5. 修复期间卷上新增数据实占峰值（≤ 65 MiB）

口径：对 `CALIB_DATA_DIR`（Compose 中即命名卷 `calib-data` 的 `/data`）
递归统计每个文件的 `st.st_blocks*512`（内核实际分配的 512 B 块数），
在演练 6 个检查点采样（`evidence/disk-peak.json`）：

| 检查点 | 实占字节 | MiB |
|---|---:|---:|
| 0 重置后（全新 64 MiB 样表 + 状态文件） | 67 121 152 | 64.012 |
| 1 三笔错写后（table +12 KiB 尾部） | 67 133 440 | 64.023 |
| 2 尾部恢复后（+3×4 KiB overlay 块 + journal） | 67 149 824 | 64.039 |
| 3 再更正 block3000 后（+1×4 KiB overlay） | 67 153 920 | 64.043 |
| 4 回退后第 4 笔错写后（table +16 KiB 尾部） | 67 158 016 | **64.047（峰值）** |
| 5 最终（回退后下载补正表验证） | 67 158 016 | **64.047** |

- 预算：65 MiB = 68 157 440 B；峰值余量 **999 424 B（约 0.95 MiB）**，判定 `within_budget=true`。
- 独立复核 `python3 tools/measure_disk.py --data-dir data`（`evidence/disk-final.json`）：
  文件实占 64.047 MiB、逻辑表观 64.033 MiB；`du -B1` 含目录块的最宽口径为
  67 170 304 B = **64.059 MiB**，仍低于 65 MiB（余量约 0.94 MiB）。
- “含并存的新表”的解释：演练期间**三张逻辑表视图同时可用**——原始表
  `original`（64 MiB）、补正表 `fixed`（64 MiB）、旧模式变长文件 `legacy`
  （64 MiB+16 KiB）。修复没有把补正表落成第二份 64 MiB 文件（那样峰值将
  ≈128 MiB，必然超预算），而是用“一份物理 64 MiB 表 + 4 个 4 KiB 覆盖块 +
  只增日志”做块级 COW 拼装；旧下载钉住的原始前缀与新下载的补正视图因此
  零拷贝并存。检查点数值中的少量额外字节来自 ext4 按 4 KiB 块分配的
  `st_blocks` 取整与 state/journal/base.sha 等小文件。
- 说明：本报告数字来自本机 `/workspace/data` 的实跑；Compose 部署时数据目录是
  全新命名卷 `/data`，服务端 `/api/status.disk` 会上报同一口径，演练脚本在
  未传 `--data-dir` 时自动采用该上报值（容器内运行无需宿主机路径）。

## 6. 交付物核对（交付前已执行）

- `python3 -m py_compile calib/*.py tools/*.py drill/drill.py`：通过；
- `bash -n tools/strace_repro.sh tools/run_drill.sh`：通过；
- `docker compose -f docker-compose.yml config -q`（官方 compose v2.29.7 插件）：
  **COMPOSE CONFIG VALID**；渲染结果存 `evidence/compose-config.rendered.yaml`
  （端口 8080→8080、`CALIB_DATA_DIR=/data`、卷 `calib-data:/data`、
  `./evidence:/app/evidence`、healthcheck 均正确）；
- Flask 应用工厂冒烟：16 条路由全部注册；`GET /` 与全部 API 实测 200；
- 两轮完整演练退出码均为 0，`evidence/drill-result.json` 中
  `summary={total:44,passed:44,failed:0}`；
- gunicorn 运行日志 `evidence/server-gunicorn.log` 中无 Traceback/ERROR/500；
- 工作区新增文件清单（`git status --short` 中均为未跟踪新文件；`.toolchain/`、
  `data/`、`__pycache__/`、15 MB 完整 live trace 等已由 `.gitignore` 排除或属本地产物）：

```
Dockerfile  docker-compose.yml  requirements.txt  README.md  REPORT.md
.dockerignore  .gitignore
calib/__init__.py config.py tablefmt.py legacy.py store.py
calib/app.py wsgi.py serve.py views.py
calib/templates/index.html
tools/make_sample.py readback_check.py legacy_writer_cli.py
tools/strace_repro.sh measure_disk.py run_drill.sh
drill/drill.py
evidence/（strace 日志/摘录、读回报告、drill-result.json、disk-peak.json、
          live-run/ 第二轮结果、compose 渲染配置、样表校验和、演练转录）
data/table.bin（实跑生成的 64 MiB 样表/演练后状态，gitignore）
```

## 7. Docker Compose 启动方式（交付给有 Docker 的环境）

```bash
cd /workspace
docker compose up --build          # 后台加 -d；首次构建安装 Flask/gunicorn/strace
# 页面 http://127.0.0.1:8080 ；健康: curl http://127.0.0.1:8080/api/healthz
bash tools/run_drill.sh            # 宿主机跑 44 项演练（自动等待就绪，证据写入 evidence/）
# 或在容器内复现 strace 定位（用 /tmp 临时表，不触碰命名卷 /data）：
docker compose exec calib sh -c \
  'STRACE=strace CALIB_TABLE=/tmp/strace-table.bin EVIDENCE_DIR=/app/evidence/container-strace bash /app/tools/strace_repro.sh'
docker compose logs -f calib
docker compose down               # 保留命名卷；加 -v 可清除 calib-data
```

镜像内已安装 `strace`/`curl`；healthcheck 用 Python 标准库探活；
`CALIB_ALLOW_RESET=1` 为演练便利默认开启（生产设 `0` 即可关闭重置接口）。

**本沙箱的实际情况（如实说明）**：环境初始无 docker/docker-compose/podman/dockerd、
无 `/var/run/docker.sock`、当前用户 `node` 无 sudo，且 `unshare -Urn` 返回
Operation not permitted（无法做 rootless Docker）。因此 `docker compose up`
在本机未能执行；作为替代，我：(a) 下载官方 `docker-compose-linux-x86_64`
v2.29.7 对编排做了 `config` 校验；(b) 用与 Dockerfile CMD **逐参数相同**的
gunicorn gthread 命令在本机启动服务并跑通两轮演练；(c) 用解包的 strace 6.1
完成了任务要求的系统调用定位。待在带 Docker 的环境执行第 7 节命令做一次
容器内终验（预期演练同样 44/44，磁盘口径由 `/api/status` 上报）。

## 8. 已实测 vs 未实测

- 已实测：缺陷复现（CLI 代码路径 + 运行中 Flask 服务路径双份 strace）、
  读回字节、32 MiB 暂停/放行的连接时序、切换/恢复/新下载/旧下载哈希闭环、
  再更正长度不变与单块差异、回退复现、回退后补正表可下载、并发状态查询与
  PID 恒定、磁盘峰值计量、Compose 配置校验、Python/Shell 语法编译。
- 未实测：真实 Docker 守护进程下的镜像构建与 `compose up`（环境缺运行时，见上）；
  浏览器内点击 UI（页面 HTML/JS 已随服务返回且关键函数/控件经脚本断言，
  但未跑无头浏览器）；多 worker/多副本部署（当前设计与 Compose 固定单 worker）。

## 9. 待补项 / 建议

1. **在 Docker 主机执行 `docker compose up --build` + `bash tools/run_drill.sh`**
   完成容器内终验，并把容器内 `evidence/drill-result.json` 归档；这是唯一未在
   本沙箱闭环的环节，原因是环境无容器运行时而非编排问题。
2. 若需多 gunicorn worker：把模式改为每次请求按 `state.json` 的 mtime 重载
   （或用 Redis/文件锁广播），否则模式切换只在命中的 worker 生效；当前
   Compose 已用 `-w 1 --threads 16` 规避，慢下载不阻塞状态查询。
3. 生产化：关闭 `CALIB_ALLOW_RESET`、加鉴权与 HTTPS、给下载加 Range/断点
   （当前已支持服务端流式与客户端暂停，未实现 HTTP Range）、为 journal 加轮转。
4. 可选：把 15 MB 的 `evidence/strace-live-server.log` 压缩归档或仅保留
   `strace-live-key-lines.txt`（完整日志已被 `.gitignore` 排除，不影响仓库）。
5. 本次未执行 `git commit`（用户未要求）；全部交付物在 `/workspace` 工作区，
   如需我可以按仓库约定提交（提交信息将附带 Co-Authored-By 行）。

---

## 10. 增量交付：返检整表核验（无版本号 → 最早回执序号）

需求：仪器返检只带回一份无版本号的 64 MiB 二进制校准表；在校准页加入口上传
“现有下载格式”的整表，显示与它逐字节相同的**最早一版**对应的回执序号（原表记
`0`）；各块即使都曾出现、只要从未同时生效就显示无匹配；只认服务开始接收上传时
已确认的版本，上传期间新更正仍可确认；长度不符须报错；核验期间服务进程峰值
RSS 较空闲最多增加 32 MiB；页面可经 Docker Compose 启动；重启后旧表仍查到同一
序号。

### 10.1 实现

- 新增 `calib/verify.py`：
  - `snapshot_version_chain(store)`：在读取请求体之前短持存储事务锁，固化
    `store.seq` 水位与 journal 中 `kind=correction` 的有序记录，构造版本序号
    序列 `[0, seq1, …, seqW]` 与每个块的更正载荷链。
  - `verify_stream(...)`：上传体按 4 KiB 块流式读取（不缓冲整表、不落地上传
    副本）；逐块把候选版本按“该块生效来源”分组（原表组 / 每笔同块更正组），
    每组一次 4 KiB 比较并剪枝失配版本；末尾校验恰好 16384 块且无尾随字节。
    返回最早存活版本的 `receipt_seq`、全部同字节 `matched_seqs`、快照水位、
    上传 SHA-256、版本摘要与中文结论；无匹配返回 `match:false`。
  - `VerifyLengthError` 覆盖短/长两种长度不符。
- `calib/views.py`：新增 `POST /api/table/verify`（别名 `/api/verify`、
  `/api/table/version-check`），支持 `application/octet-stream` 原始体（页面
  默认，`Content-Length` 不符预检 400）与 `multipart/form-data`（字段
  `file`/`table`/`upload`，Werkzeug 对 >500 KiB 文件自动 spool 到临时盘）；
  新增 `GET /api/table/versions` 版本链；`/api/info` 端点清单同步。
- `calib/templates/index.html`：新增「🧾 整表核验 · 找回回执序号」全宽卡片
  （真实 `<form action="/api/table/verify" method="post"
  enctype="multipart/form-data">`，文件输入 `name="file"`），前端先做 64 MiB
  长度提示，再以流式 `fetch` 上传，结果区大字展示 `#序号`（原表标注“记为 0”）
  或“无匹配”，并展示 SHA/快照水位/候选版本/同字节版本/耗时与完整 JSON；
  页面加载即拉取版本链。
- 新增 `tools/verify_check.py`：纯标准库验收工具（重放数据卷构造全部版本向量、
  自动构造“从未同时生效”跨版本组合、长度用例、同主机 RSS 增量采样）。
- `README.md` 增补语义、API、时序/并发/持久化/内存设计与调用示例。
- 未新增第三方依赖；`Dockerfile`/`docker-compose.yml` 无需改动（新模块在
  `calib/` 与 `tools/` 内，随 `COPY` 进入镜像；compose `config` 渲染校验通过）。

### 10.2 实测结果（本沙箱，Python 3.11 + Flask 3.0.3 + Werkzeug 3.1.9 + gunicorn 27）

- 对归档原卷 `data/`（journal seq 1–4：BAD-A/B 同块 1000、BAD-C@2000、
  FIX-D@3000；table.bin 尾部另有未恢复的 RB-BAD 槽）直接起服务：
  原表→`0`；seq1/2/3/4 累积表→分别 `1/2/3/4`；`{BAD-A@1000 + BAD-C@2000}`
  这张从未同时生效的组合→`match:false`；服务端下载 `fixed` 再核验→`4`、
  下载 `original`→`0`；核验全程只读，`data/` 状态未被修改。
- 重启服务（同一数据卷，历史追加到 seq5 后再重启）：`0..5` 全部旧表仍返回
  同一回执序号，幻影组合仍无匹配。
- 并发时序（7.8 s 慢速上传 seq4 表，1 MiB/120 ms 分块）：上传途中并发提交
  block 5000 更正，0.02 s 确认 seq=5、未被核验阻塞；慢核验响应
  `receipt_seq=4, snapshot_seq=4`（快照钉在接收开始，排除上传期间新更正）；
  之后同一张 seq4 表再核验→`4`（`snapshot_seq=5`），新 seq5 表→`5`。
- 长度：100 B、`64MiB+1`、chunked 短体均 HTTP 400 `code=length_mismatch`
  （带 expected/received）。
- RSS：10 ms 采样服务 worker `/proc/<pid>/status`，多轮核验（含慢速上传与
  全部向量）峰值增量 **5.13 MiB**；`tools/verify_check.py` 自测两轮分别
  **3.92 / 4.24 MiB**，均远低于 32 MiB 预算。
- 回归：原 `drill/drill.py` 全量 **44/44 通过**（含磁盘峰值 64.047 MiB ≤
  65 MiB、PID 恒定、暂停下载、模式切换等；为此把页内两个模式按钮的内联调用
  对齐为演练断言的 `setMode('fixed')`/`setMode('legacy')` 精确串，`setMode`
  本就兼容无 event 参数）。
- 新工具 `tools/verify_check.py` 对两份数据卷均 **9/9 通过**；页面内联 JS
  经 Node + 桩 DOM/mock fetch 的 17 项运行时断言全部通过（匹配 seq4/seq0/
  无匹配/服务端长度错误/客户端长度拦截/请求编码与渲染）；全部 Python 文件
  `py_compile` 通过；`docker-compose config` 退出 0。
- 未闭环项与基线一致：本沙箱无 Docker 守护进程（无 `/var/run/docker.sock`、
  无 `docker` CLI），未实际 `docker compose up --build`；编排配置已用随仓库
  的 Compose v2.29.7 二进制校验渲染。
