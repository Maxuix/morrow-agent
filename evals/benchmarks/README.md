# Morrow Benchmark Harness

Terminal-Bench 2.0 由 `run_tb2.py` 通过 Harbor 官方 harness 和 verifier 执行。
从仓库根目录运行 `uv run python evals/benchmarks/run_tb2.py --help` 查看参数。
选用用户已授权的 `--tasks`、`--pilot`（25 题）或 `--full`（89 题）范围，
并单独记录实际题目、版本、分母和用量。需要资产时使用 `scripts/prepare_assets.sh`
准备与待测源码匹配的 wheel 和容器依赖。

[v2 协议规格](config/v2/protocol.json)是冻结的完整评测设计。其 3 → 12 → 89 题是该协议的
历史执行方案，仅在本次明确采用该完整方案时适用。 [原实施方案](../../docs/acceptance/portable/views/docs/research/benchmark-v2-implementation-plan-2026-09-27.md)

SWE-bench Lite 保留旧 runner，官方评分接入仍有已知缺口。发布 TB2 子集结果时标明实际范围。

## 目录

```
config/
  pilot-tasks.txt      # TB2 pilot 25 任务（按难度/类别分层抽样）
  env.template         # 运行环境变量模板（复制为 .env 填写）
harness/
  budget.py            # TokenBudget 预算账本（admission/finalize/refused）
  morrow_harbor_agent.py  # Harbor installed-agent：容器内安装并运行 Morrow
  bench_setup.py       # 容器内一次性引导（workspace/provider/model，不落密钥）
  swe_lite_runner.py   # SWE-bench Lite 逐实例 runner（官方镜像内运行 Morrow）
run_tb2.py             # TB2 驱动：pilot(25) / full(89) / 子集
run_swebench_lite.py   # SWE-bench Lite 驱动：patch 生成 + 官方评分
collect_metrics.py     # 指标聚合（分辨率/分层/p50p95/token/成本/失败分类）
scripts/prepare_assets.sh  # 离线资产包构建（wheel + python-build + wheelhouse）
vendor/                # harbor / terminal-bench-2 / swebench / swebench-lite（gitignored）
assets/                # 离线安装资产（gitignored）
runs/                  # 运行产物（job 结果、patch、预算账本，gitignored）
results/               # 指标报告（gitignored）
```

## 工作原理

**TB2**：`run_tb2.py` 调官方 Harbor CLI（`harbor run -p vendor/terminal-bench-2`），
agent 为自定义 installed-agent `harness.morrow_harbor_agent:MorrowAgent`：
setup 阶段把离线资产（python-build-standalone 3.12 + Morrow wheel + x86_64 wheelhouse）
上传进任务容器并完成安装；run 阶段使用任务声明的 workdir（若未声明则读取容器
`pwd`）执行 `morrow run`。`uv` / `uvx` 只进入 agent 进程的 PATH，不修改容器
全局工具链。运行中将脱敏诊断持续写入 Harbor agent 日志目录，并在结束或取消时
尽力回收原始 JSONL；有 `run.completed` 时解析终端指标，缺失时从已落盘的请求诊断
汇总已知用量并标明未知请求，不把未知量记作零。脱敏诊断还生成 ATIF `trajectory.json`。
任务成败只由每个任务自带的官方 verifier（`tests/` + task.toml）判定，harness 不做任何自定义解释。

**SWE-bench Lite**：`run_swebench_lite.py` 逐实例启动官方实例镜像
（`ghcr.io/swe-bench/{repo}:{version}`，可用 `MORROW_BENCH_SWE_IMAGE_TEMPLATE` 换镜像站），
在同一容器内离线安装 Morrow、以 `problem_statement` 为 prompt 运行，
取 `git diff` 为 model patch。旧实现输出 predictions CSV，但本地固定版本的官方
`swebench.harness.run_evaluation` 仅接受 JSON/JSONL；安装路径、镜像解析、patch 完整性
和运行隔离也需按新版方案修正后，才能进行官方评分。

**密钥处理**：provider 以 `secret=None` 创建，运行时通过 per-exec 环境变量
`MORROW_<PROVIDER>_API_KEY` 解析。TB2 adapter 使用环境传递；SWE 旧 runner 的
`docker exec -e KEY=value` 仍把值放入 argv，须按新版方案修正后再运行。
容器内 headless Linux 无 Keychain，环境凭据路径绕开了 keyring 限制。

## 离线检查与结果边界

`--dry-run` 只读取账本并核对任务，`--full` 还核对冻结的 89 个任务及目录摘要。
正式运行先在一个账本锁内接纳整批任务。资产构建先构建 GUI，再生成源码、wheel 和依赖资产绑定清单，
运行预检拒绝过期 wheel。需要独立验证容器链路时，可用
`bash evals/benchmarks/scripts/container_contracts.sh` 和 `scripts/g1_harbor_fake.py` 的 G1 fixture。
这些 fixture 使用脚本 Provider，不写模型预算账本。

收集结果时将 `--tb2-jobs` 指向单个 job。任务、reward 和关键指纹全部匹配时，报告方能标为
`fixed_version_full`。费用和 usage 缺失保持为覆盖缺口。已执行的部分结果保留其原 job 和分母。

## 预算方案（默认 300M token 接纳额度）

每个任务 admission 先占用 reservation。完整用量在任务结束后按 Morrow
`run.completed.usage.total_tokens` 结算；部分或未知用量保留至少 reservation，
并单列已知实耗与未知覆盖数。所有驱动经进程锁共享 `runs/budget-ledger.json`。

预算接纳按本次实际选题和预留执行。v2 协议及早期试次的分配见[历史报告](../../docs/archive/harness-technical-analysis-2026-09-24.md)与上方冻结协议。

若实测单任务均值显著高于预留，应缩小每批 `--limit` 并观察账本
`used/remaining` 以及 `unknown_exposure_count`；余额不足下一次 reservation 时停止接纳。

## 收集的指标（collect_metrics.py 输出 results/metrics.json）

- TB2：Resolution Rate；按 difficulty/category 通过率；p50/p95 任务耗时；
  Input/Output/Total tokens（含每任务 p50/p95）；tool_calls/tool_rounds/
  model_attempts（模型请求）/retry_count/上下文压缩（dropped+cleared cycles）；
  单任务成本、单成功任务成本；失败分类（模型失败/工具失败/超时/环境失败/预算耗尽，
  来自 exception_info + stop_code）。缺少终态时的已知 token 下界与未知请求数
  单列为 `partial_usage`，不混入完整终态 token 总数。
- SWE-bench Lite：% Resolved（官方 report）；按 repo 通过率；p50/p95 完成时间；
  tokens 总量与单实例分布；patch 统计（patched/empty/error）；官方 results.json 原文引用。

## 断点续跑与持久化（中断后无需全量重跑）

| 层 | 持久化位置 | 中断后续跑行为 |
|---|---|---|
| 预算账本 | `runs/budget-ledger.json`（进程锁与原子写入） | 每次新运行使用独立 run ID；完整 usage 按实耗结算，未知或部分 usage 保留至少 reservation，并在汇总单列已知实耗和未知覆盖数 |
| TB2 任务 | `runs/jobs/<effort>/<job>-<run-id>/trials/*/result.json` | 默认新建运行；`--resume-run-id <id>` 仅在指纹完全相同时续跑，Harbor 跳过已有 result.json 的 trial |
| TB2 过程日志 | 固定 Harbor 版本的 trial `agent/` 下的 `morrow-diagnostics.jsonl`、`trajectory.json`、尽力回收的 `morrow-run.jsonl` 以及终态或部分指标 JSON；收集器也兼容旧 `agent/logs/` 布局 | 脱敏诊断随运行逐条刷盘；`_finalize_from_job_logs` 只补正仍处于 admitted 状态的条目 |
| SWE-bench 实例 | `runs/swebench-lite/instances-shard<N>.jsonl`（append）+ `workspaces/*__patch.diff` + `*__morrow-run.jsonl` | 默认跳过 jsonl 中已记录的实例（`--rerun` 可强制重跑）；predictions CSV 每次从磁盘上的 patch 文件重建，已完成的实例不会丢 patch |
| 容器残留 | docker | SWE runner 每次启动实例前 `docker rm -f` 同名残留容器，驱动被杀不会卡死续跑 |

两个注意点：

1. TB2 新运行自动生成 run ID，并在 `runs/manifests/<id>.json` 冻结源码、dirty patch、wheel、锁文件、Harbor 及补丁、任务内容与非密配置。每个 trial 的 `agent/morrow-fingerprint.json` 另记实际 prompt 摘要、容器 Python/libc/架构、有效超时和已完成 AgentRun 的冻结 schema/prompt 摘要。使用 `--resume-run-id` 才复用旧预算键；改动配置时开启新运行。
2. 若驱动进程被 SIGKILL，按原 run ID 续跑；SWE 侧最后一个实例无 jsonl 记录时会以新 run ID 重跑并单独计费。已有账本 reservation 会保留未知用量，不能当作真实 token 硬上限。

`collect_metrics.py --tb2-jobs` 应指向**单个固定配置 job**，才可解释为该版本的分数；默认扫全部 jobs 的输出只表示混合 campaign。诊断子集单独保存，不能与全量分混用。预算账本仅控制任务接纳；请求可能超出预留量，严格硬预算需要在模型请求接纳处实现额外上限。

## 已知限制（CN 网络环境）

- TB2 官方 verifier 会自行从 `astral.sh`、GitHub 和 Python 包索引下载测试运行时；
  Morrow 的离线资产不供 verifier 使用。驱动会把宿主机的 `HTTPS_PROXY` / `HTTP_PROXY`
  只传给 Harbor verifier。宿主机代理若监听 `localhost` / `127.0.0.1` / `::1`，
  驱动会在宿主机启动临时 TCP 转发，再将容器可达的 `host.docker.internal` 地址传给 verifier；
  直接把容器连接交给本机代理曾出现 TLS 隧道中断。可用
  `MORROW_BENCH_VERIFIER_PROXY_URL=http://<容器可达主机>:<端口>`
  覆盖自动检测；代理 URL 不得含凭据。该配置进入运行指纹，变更后须开新 run。
  Linux Docker 若不提供 `host.docker.internal`，应使用容器可达的非 loopback 代理地址显式覆盖。
  启动模型评测前先从临时容器确认代理能访问上述下载源；verifier 下载超时没有
  官方 reward，不能作为模型失败计分。
- docker.io / ghcr.io 直连受限：docker hub 走 `docker.m.daocloud.io` 已可用；
  ghcr 的 SWE-bench 镜像需配 `MORROW_BENCH_SWE_IMAGE_TEMPLATE` 指向可达镜像站，
  或用 `swebench.image_builder` 按官方 spec 本地构建（base 镜像走 daocloud 代理）。
- TB2 任务镜像（docker hub `alexgshaw/*`）走 daocloud 拉取；个别任务
  `allow_internet=false` 时仍需单独确认 agent 能到达模型 API。本次 verifier 代理配置
  只作用于 verifier，不改变 agent 的网络策略。
- 首次 `harbor run` 会为 25 个 pilot 任务拉取镜像（每个 0.5–3 GB），请预留磁盘。

## 验证记录（2026-09-24）

- `prepare_assets.sh` 重建当前源码 wheel 和 58 个依赖 wheel；
  `cryptography-50.0.1` 使用 `manylinux_2_28_x86_64`。
- 两个本地 Debian 11 / glibc 2.31 QEMU 任务镜像内，无网络安装链路通过：
  python-build-standalone → venv → wheelhouse 装 Morrow → `morrow --help`。
- Harbor 适配器 7 项离线回归通过，涵盖超时取消日志回收、非零退出分类、
  PATH 隔离、workdir 继承和 reasoning effort 传递；资产准备的成功与失败事务测试通过。
- Morrow 全量离线测试 2490 通过、2 项 live 未运行。
- 本次修复未运行模型评测任务；SWE-bench 实例镜像仍需独立验证。
