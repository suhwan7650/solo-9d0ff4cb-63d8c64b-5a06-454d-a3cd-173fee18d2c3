# weight-patrol — 共享权重匿名(COW)页巡检 API

多个推理进程以 `MAP_PRIVATE` 映射同一份模型权重文件时，干净页由内核按文件页
共享、几乎不额外占内存；一旦某进程改写权重页，该页触发 **copy-on-write**
变成该进程私有的**匿名页**，这就是"改写权重多占的内存"。本服务直接读取
Linux `/proc/<pid>/smaps` 的真实内存映射，按进程列出权重映射中的匿名页字节数
并给出合计；为保证报告里所有数字对应**同一采样时点**，采用有界双轮一致性
采样，改写/重启期间在时限内拿不到一致结果时报告 **待核(pending)**。

## 口径

| 指标 | procfs 来源 | 含义 |
| --- | --- | --- |
| `anonymous_bytes` | 权重 VMA 的 `Anonymous` kB | 私有改写产生的 COW 匿名页字节（主口径） |
| `anon_huge_bytes` | `AnonHugePages` kB | 其中透明巨页部分（Anonymous 的子集） |
| `rss_bytes` / `pss_bytes` | `Rss` / `Pss` kB | 权重映射常驻 / 按比例分摊占用 |
| `swap_bytes` | `Swap` kB | 被换出的私有页（补充口径） |
| `weight_mapped_bytes` | VMA 地址范围 | 权重映射总大小（含未改写的共享干净页） |

- 权重命中以 **(设备号, inode)** 为准，文件被删除后仍被映射（路径带
  `(deleted)`）也能识别；无法 stat 时回退到路径名匹配。
- 只统计**私有映射**（权限位含 `p`）的 VMA；`MAP_SHARED`（`s`）不产生
  进程私有 COW，不纳入。
- 纯匿名 VMA（堆、栈等，inode=0 且无路径）不计入权重占用。

## 一致性采样

单次遍历 `/proc` 不具备原子性。`inspect()` 在 `WP_DEADLINE_MS`（默认 1500ms）
时限内反复执行两轮紧凑快照，对每个命中 VMA 的地址/权限/inode 及
`Anonymous/Rss/Pss/Swap` 做 SHA-256 指纹：

- 两轮指纹一致且无进程读取异常 → `status="ok"`，报告数字均来自同一时点；
- 进程在读取中消失（重启）→ 记瞬时原因并重试；
- 到达时限仍不一致 → `status="pending"`，附 `note` 与 `last_mismatch`，
  返回最后一轮瞬时值仅供参考，**不得作为核对结论**。

## 预热对照（启动推理进程前值不值得先预热权重）

`warmup.py` + `POST /bench/warmup-compare` 用**内容相同的两份演练文件**
做一轮对照，两个组各自独立、互不影响：

| 组 | 开场条件（均实测确认） | 动作 | 计量 |
| --- | --- | --- | --- |
| 冷组 `cold` | `mincore` 实测 **0 页驻留** | 启动**新进程**，`mmap` 后逐页读完整份文件 | 耗时、主缺页数 |
| 暖组 `warm` | 预热进程读入后 `mincore` 实测**全部页驻留** | 再启动一个同样的新进程做同样的逐页读取 | 耗时、主缺页数；**预热耗时单列** |

实现口径（每一条都为保证数字可核对）：

1. **主缺页用 mmap 计量**。缓冲 `read()` 的 I/O 走内核 readahead，缺页记在
   内核侧，进程 `ru_majflt` 恒为 0；`mmap` 逐页触碰的缺页直接记在读取进程
   名下。读取映射带 `MADV_RANDOM` 关闭预读，做到一页一缺页，冷态
   `majflt` 恰为文件页数、全驻留为 0（本环境实测成立）。
2. **冷态驱逐**：每文件 `POSIX_FADV_DONTNEED`（无需特权）；容器有
   `CAP_SYS_ADMIN` 且以 root 运行时追加系统级 `drop_caches` 兜底，不可用
   时如实降级（`drop_caches_ok=false` + `drop_caches_note`），不影响
   fadvise 路径的有效性。
3. **驻留核对**：`mincore(2)` 逐页查询，建核对映射本身不填页。
4. **新进程**：读取/预热都在 `fork` 出的子进程里完成，父进程不持有该文件
   映射；`wait4` 回收的 `rusage` 只含子进程自身缺页，也避开解释器冷启动把
   权重之外的缺页混入。
5. **待核规则**：冷态（0 页驻留）或全驻留任一条件无法实测确认，对应组
   `status="pending"` 并给出原因，整轮 `status="pending"`、`conclusion=null`
   ，**不给冷热对比结论**；各组原始测量值仍返回、仅供参考。典型场景：
   演练目录在 tmpfs/shmem 上，`POSIX_FADV_DONTNEED` 无法驱逐 shmem 页 →
   冷组待核。可用 `GET /bench/capabilities` 预判。
6. **隔离与排队**：每轮在 `WP_BENCH_DIR` 下建唯一 `run-*` 目录、生成两份
   同内容（SHA-256 一致、inode 不同）的演练文件，结束即清理；模块级锁让
   并发请求排队（响应里的 `queued_ms` 为排队时长），各轮只碰自己的文件。

响应关键字段：`status`(ok/pending)、`groups.cold|warm.status`、
`resident_pages_before`、`condition_verified`、`read_elapsed_ms`、
`major_faults`、`warmup_elapsed_ms`、`conclusion`(仅 ok 时给出
`saved_ms`/`speedup_x`)、`pending_reasons`。

## 目录

```
weight_patrol/
  config.py      环境变量配置
  procfs.py      smaps 解析、权重匹配、有界一致性采样（核心）
  worker.py      三类样例推理进程：reader / rewriter / restarted
  supervisor.py  容器内进程主管，自动重新拉起被重启的样例进程
  warmup.py      冷态 vs 预热全驻留逐页读取对照（值班问题，核心）
  api.py         FastAPI 路由
tests/           单元测试(假 /proc 夹具) + 真实 procfs 集成测试 + API 测试
scripts/         本地启停、演示、自测脚本
Dockerfile, docker-compose.yml
```

## 用 Docker Compose 启动（推荐）

```bash
docker compose up --build -d
docker compose ps
bash scripts/demo.sh            # 完整 API 演示
docker compose logs -f workers  # 观察样例进程与重启
```

compose 中 `api` 通过 `pid: "container:wp-workers"` 与样例进程共享 PID 命名空间，
权重文件放在共享卷 `wp-data`，三个进程映射同一 inode；冷热对照演练目录
`/data/bench` 也在该磁盘卷上（tmpfs 无法冷态驱逐）。`api` 带 `CAP_SYS_ADMIN`
仅用于系统级 `drop_caches` 兜底，不给也能靠每文件 fadvise 完成冷态。

## 无 Docker 时本地运行

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
scripts/run_local.sh start      # 拉起 supervisor(3 个样例进程) + uvicorn
scripts/run_local.sh demo       # 端到端演示
scripts/run_local.sh stop
```

## API

| 方法/路径 | 说明 |
| --- | --- |
| `GET /health` | 存活检查 |
| `GET /inspect` | 主接口：同一点的逐进程匿名页字节与合计 |
| `GET /inspect?deadline_ms=200&include_vmas=true` | 临时时限 / 逐 VMA 明细 |
| `GET /processes/{pid}/vmas` | 单进程权重 VMA 明细 |
| `POST /control/churn/on` `/off` | 打开/关闭持续改写（制造不一致窗口） |
| `POST /control/rewrite-step` | 推进单页 COW |
| `POST /control/restart` | 终止并由 supervisor 重新拉起 restarted 进程 |
| `GET /bench/capabilities` | 对照实验前置能力：文件系统类型、可否冷态驱逐、drop_caches |
| `POST /bench/warmup-compare` | 冷态 vs 预热全驻留逐页读取对照（并发请求排队） |
| `POST /bench/warmup-compare?size_mb=32&drop_caches=false` | 自定义演练大小 / 关闭系统级 drop_caches |

响应关键字段：`status`(ok/pending)、`sampled_at_iso`、`attempts`、
`window_ms`、`totals.anonymous_bytes`、`processes[].anonymous_bytes`。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `WP_WEIGHT_PATHS` | `/data/weights/model.bin` | 权重路径，逗号分隔，支持 glob |
| `WP_DEADLINE_MS` | `1500` | 一致性采样最长时限 |
| `WP_PROC_ROOT` | `/proc` | procfs 根（测试指向夹具） |
| `WP_EXCLUDE_SELF` | `1` | 排除巡检 API 自身进程 |
| `WP_PID_DIR` | `/tmp/weight-patrol` | 样例进程 pidfile/状态目录 |
| `WP_BENCH_DIR` | `/data/bench` | 冷热对照演练目录（须在可回写磁盘文件系统；tmpfs 上冷组待核） |
| `WP_BENCH_DEFAULT_MB` | `64` | 对照实验演练文件默认大小（MiB），请求参数 `size_mb` 可覆盖 |

## 自测

```bash
scripts/selftest.sh             # 34 个用例：解析/匹配/一致性/API/真实 COW/冷热对照/待核
```

真实 procfs 集成测试会实际 `mmap` 权重并改写，断言内核 `Anonymous` 记账：
reader=0、rewriter=改写量、restarted=全量、合计为三者之和，并验证抖动期
pending、停止后恢复 ok。

冷热对照测试在真实磁盘文件系统上断言：冷组 `mincore` 0 页驻留、
`majflt` 恰为文件页数、暖组全驻留且 `majflt=0`、预热耗时单列；并在
tmpfs（`/dev/shm`）上断言冷组待核、整轮无对比结论；另覆盖并发排队与
每轮演练目录的独立清理。
