# RealTask-v1 案例资格

`cases.json` 是 E2 的冻结案例目录。30 道 holdout 案例按缺陷修复、多文件功能、工程操作、上下文延续、交付与验证分成 12 / 6 / 4 / 4 / 4。另有 5 道独立开发案例，每类一道。开发和留出按问题家族与来源提交拆分。

案例均从 Morrow 本仓库的历史问题和交付记录改写。编码题由完整 Git 提交重放。工程操作和交付题采用缩减的本地文件夹具，夹具中的行、路径和状态可为合成数据。留出指运行协议中的用途，目录本身可供维护者审阅。

在仓库根目录运行以下命令，目标需为用户主目录下的新目录。

```bash
uv run --offline python -m evals.project_metrics.qualify .scratch/realtask-qualification
```

可用 `--case RT-27` 重验单题。当前编码验收器在 macOS Seatbelt 下运行。资格记录绑定目录字节、单题契约、初始夹具、验收器和隐藏测试、依赖锁、实际 Python 和系统环境、参考补丁或答案。验收器使用隔离副本、冻结的 pytest 测试 ID 及每个 ID 的 setup/call/teardown 结果。子进程 stdout 仅为诊断。原始结果、验收命令、pytest 日志及每题证书保存在目标目录，控制样本和临时副本可从目录及 Git 重建。

`qualification.json` 记录已验与排除的题。后续 runner 应以当前目录、锁和环境重新计算绑定，再调用 `Qualification.admit`。案例文件与参考材料均由编排器保管。候选工作区只接收公开指令和初始夹具，评测证据放在用户主目录内且位于候选工作区、工具链可读目录之外。用于判分的最终交付物需在运行终态后从静止工作区导出。延续题在同一 Session 的首轮终态注入冻结后续消息。

pytest 资格适用于评估普通错误实现、范围违规与常见绕过，候选 Python 和测试在同一解释器执行。正式运行由 E5 Runner 复验绑定、驱动 Session，并封存最终交付物。

[阶段验收](../../../docs/acceptance/task-metrics-baseline-e2-2026-11-07.md)

## 产品模型费用

从 [费率快照](../prices/openai-gpt-5.4-mini-2026-11-08.json) 加载 `PriceSnapshot`，再将 E3 的根任务账目传给 `evals.project_metrics.pricing.price_task(ledger, snapshot)`。结果保留每次请求的互斥计费桶、精确金额或未知原因，以及原账目和价格快照的摘要。`TaskPrice.estimate` 可作为 RealTask 试次的产品模型估价，campaign 的 variant 须绑定同一 `price_snapshot_sha256` 与 `valuation_id`。

估价适用条件包括冻结日期窗口、直连标准文本通道、确切模型快照、实际服务层和最终用量。修改快照会生成新估值身份，可以用原账目离线复算。服务商报告费用和对账费用保持各自来源。版本样例的日期窗口是本地使用约束，正式 Pilot 在 E7 核实账户和服务层。

[E4 验收](../../../docs/acceptance/task-metrics-baseline-e4-2026-11-08.md)


## E5 Runner

从仓库根目录运行 `uv run --offline python -m evals.project_metrics.run --help`。使用 E2 产出的 `qualification.json`。运行目录必须在用户主目录内、所有 Git 检出之外。工具链、案例材料、脚本和其他试次与候选工作区隔离。当前支持目录中使用 CLI 执行路径和 Session 的案例，启用经过 E2 验证的 macOS Seatbelt。

`freeze` 固定选题、重复次数、种子、顺序、预算和七组比较身份。默认选定 split 下的全部题，`--suite coding` 将范围限定为缺陷修复和多文件功能，`--case` 可进一步缩小范围。诊断可声明两个 `--variant`，每个案例和重复位置组成一个区组，区组顺序由种子打乱，区组内交替先后。

脚本 JSON 的第一层为 variant，第二层为案例 ID，每题是一组按请求顺序发出的回复。回复可包含 `text`、`tools` 和 `usage`。工具项包含 `name` 与 `arguments`。计量夹具提供 `input`、`output`、`cached` 三个整数。省略 `usage` 可注入缺失的最终用量。脚本和选题严格对应，脚本内容保持在私有输入文件里。

```bash
install -d -m 700 "$HOME/.morrow-evals"
uv run --offline python -m evals.project_metrics.run freeze "$HOME/.morrow-evals/offline" \
  --id offline --kind diagnostic --split development --case DEV-05 \
  --qualification .scratch/realtask-qualification/qualification.json \
  --script .scratch/offline-script.json \
  --campaign-tokens 16000000 --campaign-usd 13 --max-output-tokens 4096
uv run --offline python -m evals.project_metrics.run execute "$HOME/.morrow-evals/offline" \
  --qualification .scratch/realtask-qualification/qualification.json \
  --script .scratch/offline-script.json
uv run --offline python -m evals.project_metrics.run audit "$HOME/.morrow-evals/offline" \
  --require-complete
```

`preflight` 以当前源码、环境和资格复算身份。`audit` 可只读检查缺项、预算和交付摘要。带 `--require-complete` 时，缺项或证据不足返回 1，证据不合法返回 2。`resume` 需要与原执行相同的输入。已封存结果直接复用。worker 丢失时保留已知请求和完整预留，后续接纳停止。`reverify --trial <trial_id>` 仅用于已封存的验收器错误，追加同一产物的判定，原结果文件保持原样。

使用 `--kind pilot` 或 `--kind baseline` 并省略 `--script` 可冻结真实运行计划。计划列出请求上限、根任务时限、每题和全选题的最大预留、费率有效期及实际执行的授权要求。真实计划经 `prepare-pilot` / `prepare-baseline` 派生可执行清单，仍需匹配的显式授权参数。脚本估价是合成用量复算。正式分母只来自其自身冻结计划。TB2 的 Harbor reward 和历史评测保留独立口径。

[E5 验收](../../../docs/acceptance/task-metrics-baseline-e5-2026-11-08.md)

## E6 报告与比较

报告输入为 `campaign.json`、试次封存结果、原请求账目及复验记录。报表输出目录需为输入 campaign 之外的新目录。生成的 `report.json`、`report.md` 和 `trials.csv` 共享同一份指标投影。

```bash
uv run --offline python -m evals.project_metrics.report render \
  "$HOME/.morrow-evals/offline" "$HOME/.morrow-evals/offline-report"
uv run --offline python -m evals.project_metrics.report render \
  "$HOME/.morrow-evals/offline" "$HOME/.morrow-evals/offline-revalued" \
  --price "$HOME/.morrow-evals/alternative-rate-card.json"
```

完成曲线在固定截止点以全部冻结试次为分母。结束耗时与成功耗时分别给出 p50/p95 和覆盖。费用以冻结产品模型费率和 Decimal 复算，分别保留估计、服务商报告和其他费用范围。每成功有效成本包含失败尝试费用。重估绑定原报告与新费率摘要，使用原请求发生日期校验费率适用条件。对已有验收器错误的同产物复验，原判定、复验判定和封存摘要并列保留。

版本比较在候选接纳前冻结两份 manifest 和对应 variant。用 `--allow-subject-change` 声明唯一的版本处理变量。A/A 用相同的被测源码和两个独立冻结区组。命令生成比较 Markdown、JSON 和每配对 CSV。

```bash
uv run --offline python -m evals.project_metrics.report freeze-compare \
  "$HOME/.morrow-evals/reference" "$HOME/.morrow-evals/candidate" \
  "$HOME/.morrow-evals/comparison-plan.json" \
  --reference-variant morrow --candidate-variant morrow --allow-subject-change
uv run --offline python -m evals.project_metrics.report compare \
  "$HOME/.morrow-evals/reference" "$HOME/.morrow-evals/candidate" \
  "$HOME/.morrow-evals/comparison-report" --plan "$HOME/.morrow-evals/comparison-plan.json"
```

比较按案例 ID 重采样，同一案例的全部重复配对留在同一簇。固定种子 20261108，2,000 次重采样，中央 95% 区间，至少 5 个有贡献的案例簇。质量区间下界达到 -5 个百分点后，评估双方成功的同题根任务耗时比和全部尝试的每成功有效费用比。两个比值的区间上界须各不超过 1.10。严重范围违规独立阻断。通过返回 0，不可比、退化或证据不足返回 1 并保存报告，输入或证据校验失败返回 2。诊断和 Pilot 保留各自类型，正式基线还需 E8 的 A/A 稳定性审核。

2026-11-13 比较策略更新为 `quality-first-v2`。A/B 沿用上述非劣界限；A/A 要求质量区间位于 [-5, +5] 个百分点、耗时及费用比值区间均位于 [1/1.10, 1.10]。明显变快或变便宜也属于同配置漂移。两侧用量、费用、时间和结果须完整；重复根任务或跨区组复用请求不能通过。旧 v1 计划可读，但不能用于新门禁，需要新建比较计划。

## 收集失败的版本化归因

`candidate-collection-v2` 记录结构化异常类型及候选文件栈位置。只有全部收集错误都涉及修改范围内的候选文件，且重新运行的冻结 base 负控制和 reference 正控制符合预期，才判为 `candidate_collection_failure`。插件/环境/控制样本故障仍是 `grader_error`。新规则改变 grader 摘要，未来批次必须重新生成资格证书。

历史产物可用下列离线命令生成独立复审，原成绩不覆盖：

```bash
uv run --offline python -m evals.project_metrics.review_collection RT-14 \
  "$HOME/.morrow-evals/old-trial/submission" "$HOME/.morrow-evals/new-review" \
  --expected-artifact-sha256 <原封存产物摘要>
```

## E9 登记、候选门禁和人工运行

基线登记绑定完整 holdout 清单、选定 variant 及离线报告摘要。`empirical_aa` 需要通过新版独立 A/A 比较。用户接受代码审查替代时，显式使用 `--accept-code-review`，登记为 `code_review`，持续披露实测稳定性未完成。它不会把缺失的试次或费用变为完整，也不接受部分主区组。

```bash
uv run --offline python -m evals.project_metrics.regression register \
  "$HOME/.morrow-evals/reference" "$HOME/.morrow-evals/baseline.json" \
  --id reviewed-reference --variant morrow \
  --accept-code-review "$HOME/.morrow-evals/aa-code-review.md"
# 实测稳定性登记改用 --stability <独立区组> --stability-plan <预声明计划>

# candidate 必须已冻结、尚无任何接纳记录。唯一允许的处理变量是 subject。
uv run --offline python -m evals.project_metrics.regression prepare \
  "$HOME/.morrow-evals/baseline.json" "$HOME/.morrow-evals/reference" \
  "$HOME/.morrow-evals/candidate" "$HOME/.morrow-evals/candidate-gate.json" \
  --candidate-variant morrow
uv run --offline python -m evals.project_metrics.regression gate \
  "$HOME/.morrow-evals/baseline.json" "$HOME/.morrow-evals/reference" \
  "$HOME/.morrow-evals/candidate" "$HOME/.morrow-evals/candidate-report" \
  --plan "$HOME/.morrow-evals/candidate-gate.json"
```

gate 输出 JSON/CSV/Markdown。通过返回 0，退化/不可比/证据不足返回 1，证据无效返回 2；基线接纳方法和限制随报告保留。见 [回归报告模板](regression-report-template.md)。

`prepare-baseline` 只从已审阅的 `real-plan` 派生 30 题、holdout、all suite、每题 3 次的 `live-baseline`；选题、顺序、预算、价格、源码、harness 和环境不变。执行或恢复必须使用 `--authorize-live-baseline`，Pilot 授权参数不能授权基线。凭据传递和未知暴露守卫复用 E7。下面的命令有真实费用，需在用户明确授权该冻结计划后执行：

```bash
uv run --offline python -m evals.project_metrics.run prepare-baseline \
  "$HOME/.morrow-evals/baseline-live" --id baseline-live \
  --approved-plan "$HOME/.morrow-evals/approved-baseline-plan" \
  --qualification "$HOME/.morrow-evals/current-qualification/qualification.json"
uv run --offline python -m evals.project_metrics.run execute \
  "$HOME/.morrow-evals/baseline-live" --authorize-live-baseline \
  --qualification "$HOME/.morrow-evals/current-qualification/qualification.json"
```

原生运行入口目前支持冻结的直连 OpenAI 文本价格通道。历史 Grok 网关批次的原始格式及临时适配继续留在仓库外，不能直接当作原生 campaign 导入，也不能套用直连费率。

`.github/workflows/task-metrics-offline.yml` 在 PR/本地 main push 上只运行离线合同门禁。收费流程只允许 `workflow_dispatch`，默认不授权，运行于专用 macOS ARM64 自托管评测机；须输入冻结清单 SHA-256 并显式勾选授权。工作流文件本次仅本地验证，未 push、未部署、未触发。任务产物 API/GUI 已提供根任务的报告费用覆盖及范围，只读查询不触发模型。

旧四指标可用 `python -m evals.project_metrics.report legacy <campaign>` 只读查看。TB2 的 collector 输出独立的 Harbor 指标投影，详见 [E6 验收](../../../docs/acceptance/task-metrics-baseline-e6-2026-11-08.md)。

## E7 授权 Pilot

`prepare-pilot` 从已授权的 E5 五题计划派生执行清单。它绑定原计划摘要，复验案例、顺序、估值、源码和环境。执行范围为 DEV-01 至 DEV-05 各一次，沿用批准的预算。执行目录与旧计划分开。

```bash
uv run --offline python -m evals.project_metrics.run prepare-pilot \
  "$HOME/.morrow-evals/e7-openai-pilot" --id e7-openai-pilot \
  --approved-plan "$HOME/.morrow-evals/e5-pilot-final" \
  --qualification .scratch/realtask-e2-certified/qualification.json
uv run --offline python -m evals.project_metrics.run execute \
  "$HOME/.morrow-evals/e7-openai-pilot" --authorize-live-pilot \
  --qualification .scratch/realtask-e2-certified/qualification.json
```

执行时从 `OPENAI_API_KEY`、`MORROW_OPENAI_API_KEY` 或权限为 `0600` 的 `~/.morrow-evals/openai.env` 读取 OpenAI 直连凭据。文件使用其中一个环境变量名作为键。凭据通过独立管道进入 worker，接纳试次前用只读模型元数据请求核对账户访问。真实试次使用冻结的 Chat Completions 模型、标准服务层和输出上限。请求的实际模型、服务层和最终用量与根任务账目一致后结算。未知暴露保留预留并停止接纳。

未接纳过试次时可在凭据就绪后使用同一执行命令。已有接纳记录时使用 `resume`。对同一产物追加 verifier 结果使用 `reverify`。

### 正式门禁的证据范围

登记、独立 A/A 和候选发布门禁均核对批准目录的 30 道留出题、案例摘要及每题 3 次试次。
子集仍可用 compare 命令诊断。正式门禁以该固定留出集为范围，对案例区组重采样用于观察
结论对案例构成的敏感性。重采样区间为零宽度时，相关指标显示 evidence_insufficient。
这些结果只支持该留出集的发布判断，未估计开放任务总体的非劣效性。
