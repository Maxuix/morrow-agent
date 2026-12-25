<p align="center">
  <img src="assets/readme/morrow.svg" width="100%" alt="Morrow 承序：终端与网页工作台共用运行时的本地编程 Agent">
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

# Morrow · 承序

**把对话、任务进度和交付文件连接起来的本地编程 Agent。**

Morrow 帮助你理解仓库、修改代码、运行项目命令，并在不同会话之间继续工作。你可以从终端开始，也可以使用本地 Web GUI。对于需要多个步骤的任务，可以通过版本化 Workflow 组合 Agent，在同一个工作台中查看计划、控制执行并检查结果。

当前包版本为 **0.1.0**，项目仍在持续开发中，界面与详细指南目前主要使用中文。本页介绍已经实现的能力，平台支持和执行边界见下文。

当前开发版只使用 **v58** 运行数据库。旧库会被拒绝，不会自动升级。请保留原数据目录。首次使用本版时，可运行 `uv run morrow --state-root "$HOME/.morrow-v58"` 在新目录中启动交互会话。后续可从该目录恢复本版会话。

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#主要能力">主要能力</a> ·
  <a href="#workflow-工作流">工作流</a> ·
  <a href="#权限与执行边界">权限</a> ·
  <a href="#架构">架构</a> ·
  <a href="#文档导航">文档</a>
</p>

![Morrow 对话工作台：已完成任务、交付文件链接，以及右侧只读面板中的 Markdown 报告](assets/readme/chat-delivery.png)

*2026-09-21 在隔离工作区用 scripted Provider 采集的 Web GUI。示例写入并登记了 Markdown 报告、TSX 组件和 HTML 页面。*

## 主要能力

| 能力 | 你能做什么 |
| --- | --- |
| **操作本地仓库** | 读取文件、浏览目录、搜索源码、精确编辑、创建文件，执行命令并获取有界输出。 |
| **持续推进任务** | 持久化会话与任务，重启后继续，从历史分叉对话，并在保留原始记录的同时压缩上下文。 |
| **终端与浏览器共用服务** | CLI、JSONL headless 执行和本地 Chat 工作台使用同一组应用服务与权限检查。 |
| **观察执行过程** | 查看任务和节点状态、工具活动、模型用量、审批、恢复报告与交付产物。 |
| **组合多个 Agent** | 编辑 Workflow 图，发布不可变版本，预览任务计划，暂停、调整未来步骤并继续。 |
| **保留真实交付文件** | Workflow 节点显式登记文件，由服务端校验并保存快照，历史结果保留原始字节。 |
| **管理可复用上下文** | 维护项目 Profile、不同作用域的偏好、项目知识，以及等待审查的学习候选。 |
| **受控扩展能力** | 管理 Provider/Model、版本化 Skill 和 MCP 工具目录，通过明确启用与风险检查接入。 |

Morrow 面向长期在本地项目中工作的开发者，也适合研究 Agent 持久执行、工具调用、恢复和编排机制。模型由你配置的 Provider 提供；状态保存在本地，不意味着推理也在本地完成。

## 快速开始

### 1. 从源码安装

环境要求：

- **Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/)。
- 用于克隆仓库的 **Git**。
- 构建 Web GUI 时需要 **Node.js 24 (24.15+)** 和 [**pnpm 11.5.1**](https://pnpm.io/installation)，后者固定在 [gui/package.json](gui/package.json)。仅使用 CLI 不需要前端构建工具链。
- 执行模型任务时，需要兼容的模型端点与凭据。

```bash
git clone https://github.com/Maxuix/morrow-agent.git
cd morrow-agent
uv sync
uv run morrow --help
```

下文的 `uv run` 命令均在本仓库目录执行。把 `/absolute/path/to/project` 替换为已存在的项目目录；若希望操作 Morrow 自身，使用 `.` 即可。

### 2. 配置 Provider

当前内置火山引擎 Volcengine 预设：

```bash
uv run morrow provider add --preset volcengine
uv run morrow model current
```

按提示输入 API Key，终端不会回显。添加预设会先执行真实连接测试，成功后保存可用配置。当前预设为 `volcengine/glm-5.3-flash`，端点是 `https://ark.cn-beijing.volces.com/api/plan/v3`；你的账号需要具备该端点与模型的使用权限。自定义端点见[模型与 Provider](#模型与-provider)。

### 3. 启动终端对话

```bash
uv run morrow --dir /absolute/path/to/project
```

首次使用时按提示确认工作区，然后可以输入：

```text
解释这个仓库的启动流程，指出相关文件和函数。
```

需要实际修改时，可以描述明确的开发任务：

```text
定位解析器测试失败的原因，做最小修复，运行相关测试，
最后说明修改内容、验证结果和仍未解决的问题。
```

以上是使用示例，不是实测模型输出。模型请求使用你配置的 Provider 账号。默认 `manual` 模式会直接执行普通工作区工具与 Host 命令；执行可能修改文件或运行代码的任务前，请先了解[权限表](#权限与执行边界)。

### 4. 打开 Web GUI

```bash
pnpm --dir gui install --frozen-lockfile
pnpm --dir gui build
uv run morrow gui --dir /absolute/path/to/project
```

命令在 loopback 地址启动前台 Core 进程并打开浏览器。尚未配置 Provider 时也可以启动 GUI，在设置中添加 Provider 并选择默认模型。在服务端终端按 `Ctrl+C` 可关闭 Core。

安装包含预构建 GUI 的 wheel 后，不需要 Node.js 或独立前端开发服务器；从源码运行时，需要先构建这些资源。

## 日常使用

### 会话与任务控制

```bash
# 查找这个工作区中已有的会话。
uv run morrow session list --dir /absolute/path/to/project --limit 50 --json

# 重启后继续该会话。
uv run morrow --dir /absolute/path/to/project --session-id SESSION_ID

# 查看会话任务与工作区产物。
uv run morrow task list SESSION_ID --dir /absolute/path/to/project --json
uv run morrow artifact list --dir /absolute/path/to/project --json

# 目录移动后重新关联已有工作区（需先关闭占用该工作区的 Core 或其他 CLI 写锁）。
uv run morrow workspace relink WORKSPACE_ID --dir /new/path/to/project
```

将 `SESSION_ID`、`WORKSPACE_ID` 等大写占位符替换为 Morrow 返回的实际 ID。分页 JSON 列表包含 `items` 和 `next_cursor`。`workspace relink` 会在确认前预览解析后的根目录，重连后保留原有会话历史。

| 终端对话命令 | 作用 |
| --- | --- |
| `/help` | 置顶显示停止与按键说明及按任务分组的常用命令；`/help all` 看全部语法，`/help <命令>` 查单条详情。 |
| `/workspace` | 查看、编辑或重置当前工作区 Profile。 |
| `/status` | 查看工作区、会话与任务短号、保存与恢复状态、权限预设及运行状态。 |
| `/preferences` | 查看或管理不同作用域的偏好。 |
| `/compact [说明]` | 对空闲会话执行上下文压缩并保留程序证据。 |
| `/task` | 查看或操作当前前台任务（只作用于前台任务，不接受其他任务 ID）。 |
| `/accept` | 接受当前前台任务结果（等价于 `/task accept`）。 |
| `/task new` | 在当前会话中开始新任务。 |
| `/recovery` | 查看恢复证据与待处理决策。 |
| `/new` | 切换到新会话，保留已持久化历史。 |
| `/exit` | 退出 REPL，保留已持久化历史。 |

执行期间，`Enter` 发送 steering，在下一个安全边界生效；`Alt+Enter` 排队追加后续输入，正常完成后执行。已经接纳的工具批次会先完成其执行边界，再处理 steering。运行中输入 `/exit`、`/new`、`/accept`、`/stop` 等本地控制词会提示当前模式并保留到下一提示供确认，不会自动送入模型或直接改写任务；`Ctrl+C` 在运行中取消当前任务，在空闲输入时清空当前行，在审批确认中拒绝并中断当前回合。

最终回答会让任务进入待接受状态。普通追问继续同一任务；接受结果和创建新任务是独立的明确操作。

### 查看请求上下文

GUI 的上下文 Inspector 可选择运行与模型请求，查看该请求保存的规则、文件范围、知识、Skill、
偏好和摘要引用。当前文件的 hash 校验单独展示；文件变化或旧历史未记录来源时会明确说明。

```bash
# 只读预览当前目录规则，不运行模型或记录请求。
uv run morrow context explain --dir /absolute/path/to/project --path src/example.py

# 查看会话最新请求，或按请求 ID 查看历史记录。
uv run morrow context inspect --dir /absolute/path/to/project --session SESSION_ID
uv run morrow context inspect --dir /absolute/path/to/project --request MODEL_REQUEST_ID
```

命令返回 JSON。搜索只标识实际返回的有界片段，完整文件版本可能未记录；Shell/MCP 文件覆盖
可能未知。模型摘要未经事实验证，来源清单不保存完整 Prompt 或历史文件正文。

压缩还会单独保留程序提取的用户消息引用、规则引用、执行结果和已观察文件版本。Inspector
将历史测试结果与当前文件版本校验分列展示；文件变化后需要重验。普通命令 exit 0 或缺少
文件版本的结果不能作为当前版本测试通过的依据，已观察文件之外的覆盖仍未验证。
`npm/pnpm/yarn test` 的帮助、列表和未识别的转发模式只记为普通命令结果；
转发参数仅对已知运行选项与字面文件范围生成验证证据，不会因为输出包含 `passed` 就推断测试通过。

代码探索提供三个只读工具：`code_symbols`、`code_references`、`code_related_tests`，覆盖
Python、JavaScript、TypeScript 和 TSX。定义返回有界签名、原始文件 hash 与从 1 开始的
Unicode 码点坐标。默认引用和测试关联仅是语法或启发式候选，不代表语义解析、测试覆盖或通过，
编辑前仍需读取源码。缺少解析器或语法错误会明确降级，原有 `grep`、`find`、`read` 仍可使用。

索引按需创建，可丢弃缓存独立于业务数据库，普通聊天不会启动整仓索引。可选局部 map
需要显式路径和 token 估算预算，默认 2,000、上限 4,000，不会自动注入全仓 map。
请求来源只记录查询与实际返回的片段，不会把所有扫描文件标为已纳入。
忽略规则文件超过64 KiB、无法读取或不是UTF-8时，目录扫描停止并返回带文件路径的降级诊断，
请先修复规则文件。显式单文件查询仍可覆盖忽略规则。

查询逐文件扫描，仅保留所需的最佳候选，无关引用不会再耗尽整仓累积索引预算。扫描、单文件
解析、缓存及输出仍有上限，请检查 `index_complete`、`truncated` 与诊断，再缩小路径或使用
原有搜索工具。`client.ts`、`WorkflowPanel.tsx` 已支持语法级定义结果；单文件引用上限仍会明确提示。
离线工程验收包含本地 LSP；真实模型的任务成功率、供应商 token、延迟及费用效果仍未测量。

可选本地 LSP 后端可将 `code_references` 结果标为 `resolved`，同时记录后端版本和源码快照
摘要。默认关闭，需要在工作区外独立安装固定工具链；准备好 Node.js 20+ 后，在启动 Morrow 前设置：

```bash
export MORROW_CODE_LSP_ROOT="$HOME/.local/share/morrow/code-lsp"
npm install --prefix "$MORROW_CODE_LSP_ROOT" --ignore-scripts --save-exact \
  pyright@1.1.414 typescript-language-server@5.1.3 typescript@5.9.3
uv run morrow --dir /absolute/path/to/project
```

已运行的 Core 需要重启才能读取新的环境变量，查询不会自动安装依赖。后端向服务器提供有界
源码副本，固定 TypeScript，关闭自动类型下载和项目插件，只接纳可回映并核对版本的位置。
这些已安装服务器是受信任的主机进程，不是 OS 沙箱。支持直接 JSON 别名配置；JSONC、继承、
project references 或外部配置路径会明确回退。当前验证覆盖 Python 与 TS/TSX，不保证动态行为
或引用完整性；缺依赖、不支持能力、超时、取消、崩溃时，保留 M5 候选并标明 `semantic_status=unavailable`。

### Headless JSONL

先通过终端对话或 GUI 注册工作区，再以非交互方式执行一个提示：

```bash
uv run morrow run \
  --workspace /absolute/path/to/project \
  --prompt "总结模块结构，并指出测试入口。"
```

`run` 只接受普通描述与明确的多段路径（例如 `/tmp/a.py ...`）；`/accept`、`/task new` 等本地命令及 `/foo` 等单段歧义输入会在会话组装前以退出码 2 拒绝（请改写为说明句，或改用交互终端及显式子命令）。`run` 输出带版本的 JSONL 记录（`schema_version: 2`，`run.completed` 包含 `stop_reason` 和 `invocation_outcome`），支持 `--resume-session-id SESSION_ID`。当运行无法确认（`unconfirmed`）、Turn 提交后失败或取消（`post_turn_error`、`post_turn_cancelled`）或启动阶段被拒绝（`start_rejected`，此时 stdout 无 JSONL）时，`stderr` 会输出脱敏且稳定的 `headless_outcome=<类别>` 并返回退出码 2；仅当事件与观测均确认 `stop` 且无降级或待审批时返回退出码 0。没有交互审批通道时，需要审批的工具会被拒绝；这不会让普通 Host 命令自动获得沙箱隔离。

### 连接已有 Core

```bash
uv run morrow attach --list
uv run morrow attach --workspace-id WORKSPACE_ID --session-id SESSION_ID
uv run morrow attach --open-gui
```

GUI/Core 持有工作区写入权时，用 `attach` 接入。不带参数时列出会话，可用 `--session-id`
选择已有会话，或用 `--new-session` 新建会话；创建会话时可传入 `--create-command-id` 以便在创建响应丢失时按同一创建号安全重放，切勿在丢失创建号后盲目重跑 `--new-session`（创建号遗失时先用 `--list` 核对；`--command-id` 仅用于后续管理动作）。
`--message` 仅返回接纳回执，并在发送前向 `stderr` 打印 `workspace_id`、`session_id`、`client_message_id` 与只读 `--action receipt` 核对命令；消息响应丢失时请固定原 `--session-id`、`--client-message-id`、正文与 `--workflow-reference` 重试。
非交互场景可使用 `--action receipt --session-id SESSION_ID --client-message-id ID` 或 `--action reply --session-id SESSION_ID --client-message-id ID`（复用与 `/receipt`、`/reply` 相同的只读逻辑），非交互命令还可显式加上 `--json` 获取结构化输出。
`/help` 提供简洁的 attach 命令列表，`/help all` 展示完整参数与作用范围，`/help <命令>` 可查询单条详情；在无未确认写入时 `/exit`、`Ctrl+C` 或空输入 EOF 会以退出码 0 正常断开客户端（不会关闭或停止 Core）；存在未确认写入时不会吞掉错误。
连接首屏简洁标注目标工作区与会话及 `/exit`、`/stop` 区别；在提示符下用 `/stop` 停止活动的普通运行，结果会明确区分“已请求”与“已确认”停止。队列暂停、连接中断或回执等待超时时，
客户端返回提示符。默认等待 30 秒，可通过 `--wait-seconds` 调整（仅作用于交互轮询，`--message` 始终立即返回回执）。仅在等待回复阻塞期间，attach 会提示本终端暂不受理 `/help` 或 `/stop`，并向 `stderr` 打印仅断开客户端的 `Ctrl+C` 说明与可复制的跨终端停止命令。用 `/reply CLIENT_MESSAGE_ID` 读取原回复，
或用 `/receipt CLIENT_MESSAGE_ID` 核对状态。在另一终端可用 attach 打印的完整停止命令定位同一 Core 和工作区。`--open-gui` 打开已发现的 Core 地址，提供 Web 静态资源需用 `morrow gui` 启动。
对于已注册工作区，`uv run morrow serve --dir /absolute/path/to/project` 只提供 API。

`--workflow-reference DEFINITION@REVISION` 将指定已发布修订附到聊天输入。
仅有可停止的工作流时，`/stop` 列出运行 ID 与行版本。交互中可用
`/stop RUN_ID ROW_VERSION` 停止指定工作流。另一终端可用
`--action workflow-stop --workflow-run-id RUN_ID --expected-revision ROW_VERSION`，并带上相同的 Core 与会话参数。
`morrow session list` 默认显示用户会话，`--include-execution` 会包含 Workflow 执行会话。
工作流控制、补丁、重规划和定义写入优先使用目标 Core。离线写入须先取得工作区写锁，
`workflow run` 在整个前台执行期间持锁。`workflow replan list` 与 `workflow patch validate`
可离线读取且不写业务记录。补丁保存、应用或重规划决策的结果不确定时，用显示的
`--command-id` 重试同一请求。
Workflow 的暂停、继续、取消、重跑和放弃优先通过运行中的 Core；离线控制需要取得工作区写入锁。
在线取消返回持久化的受理回执，可在运行详情查看结算后的状态。

## Web 工作台

浏览器界面把日常编码与运行管理放在一起：

- **对话与导航：** 多工作区与多会话、打开/新建/重连/移除工作区的确认前根目录预览（重连与移除均保留磁盘文件与会话历史）、按标题或会话 ID 搜索、「仅看已归档」筛选、置顶、跨折叠组/筛选/长分页的「在列表中定位」、归档（支持先取消可取消的前台任务再归档）、基于已校验闭合轮次边界的历史分叉与原对话来源跳转，以及按会话保存的草稿。
- **输入：** 文本、源码、PNG/JPEG/WebP 图片、PDF、拖放、粘贴图片和 `@` 工作区文件引用。图片输入取决于模型能力。
- **执行：** 模型与权限设置、内联审批、输入排队、steering、任务计划、暂停/继续/停止，以及针对具体节点的指导。
- **结果：** 可阅读的答案与文件链接，点击后在右侧打开。Markdown 支持 GFM；源码使用 CodeMirror 高亮、行号和搜索。当前文件与历史交付件均只读展示，可分别下载磁盘当前文件与交付快照；HTML 显示源码，不在面板内执行。
- **管理：** 项目 Profile、偏好、知识、学习审查、Skill、MCP、Agent 定义、诊断、备份与清理。

点击输入栏的权限或模型可直接比较选项，按 Esc 可取消选择。两种本机模式下，命令都能访问项目外资源。要修改项目默认值，请打开「设置 → Provider 与模型 → 常用」。项目设置即时保存，对后续运行生效。继续中断任务时仍沿用原任务设置。工作流策略则需要点击「保存策略」才生效。

通过侧栏「更多选项 → 草稿管理」可继续编辑或清理本标签页的草稿，正文及显式选择的首轮模型、权限一同恢复。发送结果未知时，可核对并重试原消息，或放弃尚未接纳的消息；已接纳的消息不会被这个动作撤回。

Skill 绑定或 Draft 变更结果未确认时，点击“重试原操作”确认原提交结果，再进行新的 Skill 或 Draft 变更。工作区管理、历史分叉或“取消任务并归档”遇到响应未知时，也可按原操作核对并安全重试（若任务已取消成功而归档失败，仅单步续办归档），不会重复创建子会话。
批量偏好被明确拒绝时，界面显示拒绝原因并保留输入。

附件有明确上限：**每条消息最多 8 个文件**、**单文件 8 MiB**、**PDF 最多 20 页**、**图片最多 1600 万像素**、**提取文本最多 32,768 字符**。扫描 PDF 页面需要支持图片的模型。

在 Web GUI 的新建和已有对话中，输入 `/` 或点击 **+** 可打开工具目录（`/tools`）、技能（`/skills`）、MCP 服务（`/mcp`）和工作流模板（`/workflows`）。用 `/use-workflow` 选择已发布的工作流。不可用的命令会显示原因。

## Workflow 工作流

普通聊天直接使用单 Agent 循环。任务需要分别探索、实现和审查时，可以显式使用 Workflow 组合步骤。

输入框的「使用已发布工作流」可在首条消息前选择发布版本。选择随会话草稿保留。操作卡显示在发起消息下方，可加载更早的卡片。选中版本随下一条消息作为引用发送，开始或控制提案需在操作卡上确认。设置 `MORROW_MAIN_CHAT_WORKFLOW_TOOLS=0` 可关闭新聊天回合的工作流工具。

### 在 Chat 中规划当前任务

在 Web GUI 中输入：

```text
/workflow 检查配置加载器，实现需要的校验逻辑，
并通过定向测试审查修改结果。
```

查看生成的任务图，调整步骤与权限，再明确开始执行。任务规划提供 General、Explore、Review 预设。生成或编辑任务图不会执行业务节点。
生成中可以取消，再提交新请求。需要修改文件的步骤可在审阅时确认当前草稿版本的写入权限，再开始执行。

首条规划回包丢失时，可「核对并打开原计划」或「核对并放弃未接纳计划」。已接纳但尚未执行的计划，可在同一会话发送新的 `/workflow <目标>` 修订；确认未接纳后可直接提交新的目标。

在发起对话中可以批准或拒绝隔离节点的工具请求。结果待验收后，使用 **接受结果** 或 `/accept`。有多项结果时先选择任务。
**退回修正** 会重开结果任务。独立工作流的修正说明单独填写，确认后沿原任务使用新预算完整重跑，可能再次写入文件。普通聊天草稿保持不变。

产物、终端输出和变更默认打开最近有记录证据的任务。手选任务或运行后，三个标签使用同一范围。

### 审阅与撤销文件变更

在任务结果的“查看变更”可审阅历史 Diff、按文件或按块预览撤销，也可恢复刚才撤销的内容。
能唯一定位且不重叠的后续编辑会保留。受控沙箱提升中的文本删除、移动和重命名也可预览恢复；Shell 直接写入没有自动撤销。
前台命令可用 `observe_paths` 声明有限文件范围，查看前后摘要、遗漏和关联的命令/测试证据。
面板支持只读暂存/未暂存 Git 差异，以及已审阅历史补丁导出；不改变暂存区，不提供任意命令撤销。


通过已有 Core 使用 `morrow changes --help` 查看终端子命令。

### 维护可复用定义

![Morrow 工作流编辑器：三步任务图、显式输入输出绑定、检查反馈，以及独立的发布操作](assets/readme/workflow-editor.png)

*工作流编辑器截图采集于 2026-09-12。示例包含一项“结果未使用”的校验提醒。*

内置 **Direct** 与 **Explore Implement Verify** 两个 Workflow 起点。查看模板后可创建新草稿并编辑。在运行计划审阅中可以查看历史调整，或编辑已暂停运行的后续步骤。

```bash
uv run morrow agent list --dir /absolute/path/to/project
uv run morrow workflow list --dir /absolute/path/to/project
uv run morrow workflow runs --dir /absolute/path/to/project
uv run morrow workflow --help
```

生命周期为 **编辑 → 校验 → 发布不可变修订 → 明确开始运行**。已发布版本保持不变；修改时创建新草稿或新版本。

多个 Core 都能访问目标工作区时，把 `--core-workspace-id CORE_WORKSPACE_ID` 放在 `agent` 或 `workflow` 的具体子命令之前，例如 `morrow workflow --core-workspace-id CORE_WORKSPACE_ID publish …`。Core 写入结果不确定时，沿用原来的 `--command-id` 重试。CLI 会在提交前把自动生成的 ID 写到 stderr。`workflow run` 与 `workflow rerun` 会把命令 ID、发布进度和运行 ID 提示写到 stderr，stdout 仅输出一个可直接解析的 JSON 结果对象。

通过 Core 执行 `workflow pause`、`resume` 和 `cancel` 时，成功表示控制已持久接收。离线 `resume` 和 `cancel` 会驱动运行到结算或恢复边界，结算失败返回非零退出码。控制回执写到 stderr。显式指定 Core 时，支持的读命令查询该 Core，并在 stderr 标记 `core-v1`。远程节点详情使用 `workflow node show NODE_ID --run-id RUN_ID`。

- 默认串行。显式提高并发后，也仅允许运行时能够证明独立且只读的节点并行；写入和进程工具仍串行执行。
- 暂停等待安全执行边界。调整未来步骤会创建 continuation，保留已完成历史与有效输出。
- Direct 和并行节点均可在符合条件时继续中断的运行，保留已提交工具结果及剩余请求额度。重跑会创建新运行。未知副作用必须先完成恢复对账。
- 持有 `read` 工具的节点可以登记工作区交付文件。服务端按节点冻结权限检查每个文件，包括 HTML 静态依赖，并保存字节快照供历史结果使用。
- 请求次数和截止时间是可选的用户限制。内置默认值不设总请求次数或总时长上限；单工具、上下文与输出的各自限制仍生效。

## 桌面配置（实验性）

桌面执行默认关闭。macOS arm64 可在显式启用、取得宿主系统权限并授权本地窗口后
使用基础 SDK 集成。可选 SDK 单独安装；普通编码任务不需要它：

```bash
uv sync --locked --extra computer-use
```

macOS arm64 固定使用 `cua-driver==0.30.4+morrow.3`，由官方 0.30.4 的精确源码加上
[已跟踪的功能补丁](vendor/cua-driver-functional/README.md)构建。
[SDK 发布包](https://github.com/Maxuix/morrow-agent/releases/tag/cua-driver-morrow-v0.30.4.3)
包含源码、构建来源与校验和；本地编译是可选步骤。
Morrow 直接调用 Python SDK。经授权的文本、按键与快捷键在普通字段和密码字段中
共用输入路径。屏幕标签及 SDK 可读取的值不经过内容分类、脱敏或截图遮罩；
LLM 根据用户意图和上下文判断内容与操作安全。SDK/OS 未提供的值仍不可读。
官方 SDK 已通过受控 macOS arm64 截图、Unicode 输入，以及带审批输入和真实
操作前后 Provider 图像的普通 AgentLoop 验证。合成密码字段输入也实际生效；
由于隐藏内容无法核验，SDK 返回 `unknown`。Morrow 保留该状态，不自动重试。
其他平台暂不开放原生执行。macOS 辅助功能与屏幕录制权限必须授予实际负责的宿主；
权限探针成功不代表窗口截图成功。请在目标宿主上确认窗口截图与控制可正常工作。

所选精确模型需要支持 OpenAI function tools。Hybrid 模式还需要图片输入能力及
明确的所选窗口图像分享许可；semantic 模式使用 AX，不发送图片。请选择打算分享的窗口。
有效截图不依赖 AX 树完整性；解码、几何、所有权及图像预算约束仍生效。
双击与物理右键需要新鲜已发布图像，并使用物理手势。功能 SDK 支持对已观察原生元素
进行后台左键双击、前台坐标滚轮输入，以及对真实 AX 滚动容器进行 token 滚动。
后台坐标双击和右键双击仍不支持。属性核验当前只公开 `enabled`。
精确元素引用谓词在刷新观察之前读取原先保留的对象；该对象不可用时，核验仍保持不可用。
官方 0.30.4 对这些不支持的变体保留原有的有界拒绝。

默认每次运行预算为 100 次操作、600 秒及 64 MiB 观察字节；单次调用默认 15 秒，
图像长边默认 1920 像素。配置可降低运行和图像上限；单次调用期限可设为 1–60 秒。
`uv run morrow computer status` 查看共享全局配置、宿主状态及当前全局模型能力。
使用状态中返回的修订号明确修改配置：

```bash
uv run morrow computer configure --enable --mode hybrid --expected-revision REVISION
uv run morrow computer configure --disable --expected-revision REVISION
```

在交互式 `full-access-manual` 会话中，使用 `/computer`（或 `/computer select`）
读取本地窗口候选，按编号选择窗口、投递方式、操作权限及图像分享。
`/computer status` 显示待使用范围、本地原生调用状态及当前运行中的未知桌面效果；
`/computer clear` 清除待使用选择。停止或撤销会拒绝后续操作，已经投递的效果无法撤销；
原生调用尚未结束时，桌面 lease 仍保持占用。刷新 GUI 授权视图或使用 `/computer status`
读取最新状态。未知操作不得自动重试。

Headless 执行不会询问审批。操作需要确认时不会投递：持久工具回复返回 `needs_approval`，
`morrow run` 输出带 `stop_reason: "needs_approval"` 的 `run.completed` 记录，并以退出码 2
结束。请在交互会话中重新发起请求，明确选择新窗口并批准操作。
选择约 30 秒后过期，仅适用于一次新的普通聊天运行；准备该运行之前不会创建 grant。
待使用的 Host 命令 `/grant` 与桌面选择互斥。过期选择需要清除或重新选择。
GUI 在输入框权限控件中提供相同选项。候选读取是显式本地动作；窗口选择 ID 不可跨进程
或重启复用。使用 `morrow grant list` 或 `morrow grant show <grant-id> --summary`
检查运行冻结的桌面范围；`morrow grant revoke <grant-id> --expected-row-version <revision>`
与 GUI 使用同一持久撤销服务。桌面操作审批显示安全窗口标签、动作、定位方式和冻结的
投递方式，不显示输入文本。审批逐次进行，不能增加 Shell Host 权限或扩大所选窗口范围。
原生桌面使用仍需通过已记录的原生验收门禁。

`--json` 返回与 GUI 相同的配置/状态字段；`computer configure --help` 列出操作次数、
运行/调用期限、图像字节与尺寸预算。更改对未来运行生效，启用开关不会创建设备授权。
GUI 权限菜单也提供这些配置及当前会话精确模型的限制。每个桌面运行仍需
Full Access Manual 与独立本地目标选择；现有运行请使用停止或撤销。

## 权限与执行边界

工作区文件工具的路径约束与操作系统进程隔离是两种不同机制。

| 预设 | 项目命令在哪里执行 | 审批与边界 |
| --- | --- | --- |
| `manual`，默认 | 直接在 Host 执行 | 普通工作区文件工具与项目命令直接执行；配置修改和受治理扩展保留各自的审批规则。 |
| `auto-safe` | 直接在 Host 执行 | 普通工作区工具与项目命令直接执行，其他能力按各自策略处理；不提供 OS 隔离。 |
| `auto-sandboxed` | 原生沙箱中的临时工作区快照 | 当前支持 macOS；默认断网，进程改动不直接写入真实工作区；每次推广沙箱改动都须单独审批，不能沿用会话免批授权。 |
| `full-access-manual` | 未隔离的 Host 能力 | 需要显式授予绑定本次运行的 Grant；每次 opaque Host 命令仍需审批；过期或撤销后不能授权新执行。 |

```bash
uv run morrow --dir /absolute/path/to/project --permission-mode auto-sandboxed
```

结构化文件工具拒绝工作区逃逸、外部符号链接及不支持的文件类型。`edit` 和 `write` 在内部冻结文件身份，发布改动前再次检查冲突；遇到混合换行会明确拒绝，不会静默重写。

**Host 命令以当前用户权限运行。** 它们可能访问工作区外资源，也可能访问网络。`manual` 和 `auto-safe` 的名称不意味着逐条命令确认或沙箱隔离。工作区读取不会自动隐藏 `.env` 等文件，应只将希望交给 Agent 处理的项目材料放入所选工作区。

Auto Sandboxed 在后端不可用时会拒绝执行，不会静默回退到 Host。Linux 原生沙箱尚未声明支持，仓库也未建立完整的 Windows 兼容性结论。Full Access Auto 不支持。

## 模型与 Provider

Morrow 使用 **OpenAI-compatible Adapter** 和显式本地模型目录。实际兼容性取决于端点协议与能力；编码工具需要 function calling，图片和思考能力取决于具体模型。

```bash
uv run morrow provider list
uv run morrow provider presets
uv run morrow model list
uv run morrow model current
```

使用自定义端点时，将示例地址与模型 ID 替换为供应商提供的值：

```bash
uv run morrow provider add --name my-provider \
  --adapter openai-compatible \
  --base-url https://your-provider.example/v1
uv run morrow model add my-provider your-model-id
uv run morrow model use my-provider/your-model-id
uv run morrow provider test my-provider
```

`provider test` 会向该服务的全局活动模型发起真实请求。若活动模型不属于该服务，则测试该服务目录中的首个模型。结果会标明实测模型。Web 发现和 `model sync PROVIDER_ID` 都只补充缺失模型，保留现有映射。手动移除服务或模型后，引用它的项目和会话须重新选择。全局思考参数与目标模型冲突时，切换会被拒绝。确认重置时可用 `model use PROVIDER/MODEL --reset-generation`。请求失败不会触发静默切换 Provider 或模型。

凭据默认保存在本地明文文件 `<state_root>/credentials.json`（默认 `~/.morrow/credentials.json`，POSIX 权限 `0600`，独立进程锁 `<state_root>/locks/credentials.lock`，同目录原子替换），也可由显式环境变量提供。如需改用系统凭据库，请在 `<state_root>/config.yaml` 顶层显式配置 `credential_store: keyring`，或设置进程环境变量 `MORROW_CREDENTIAL_STORE=keyring`（第三方 `keyring` 包仅在显式选择并实际访问时导入）。每个应用实例只装配一个持久化后端，不做自动回退、迁移或双写。环境变量格式为 `MORROW_<PROVIDER_ID>_API_KEY`，ID 转为大写并把 `-` 替换为 `_`；内置预设对应 `MORROW_VOLCENGINE_API_KEY`。新调用中环境变量凭据优先且禁止被写入持久化后端。持久化配置只保存后端选择与不透明凭据引用，不保存密钥。

整个凭据文件按 UTF-8 编码后的大小计算，上限为 4 MiB。若更新后会超限，Morrow 将拒绝写入并保留原文件。

```bash
uv run morrow provider configure volcengine
uv run morrow provider configure volcengine --replace-credential
```

替换已存储凭据前，需先取消正在生效的环境变量覆盖。恢复验证运行冻结的配置，不会静默套用后来修改的设置。新运行必填并冻结 `credential_source`（`environment`、`file` 或 `keyring`）：`environment` 的 `credential_ref` 必须为空，`file` 与 `keyring` 必须带引用。恢复只读取冻结的同一来源；来源缺失、矛盾或与当前后端不一致时直接停止（两个后端均零读取），不会回退或采用后来设置的环境变量。移除或轮换 Provider 配置会保留历史运行所需的已发布凭据，需要撤销时请在凭据系统显式处理。

## 项目上下文、学习与扩展

### 项目指令与偏好

Morrow 沿工作区根目录到显式任务和结构化工具目标的祖先链加载规则，每层按
**`AGENTS.override.md` → `AGENTS.md` → `CLAUDE.md`** 选择第一个可读的 UTF-8 文件。
兄弟目录保留各自作用域；写入需要的新规则若尚未进入模型请求，会返回
`context_refresh_required`，模型看到刷新结果后重新提案。这些内容用于指导模型，不能授予本地工具权限。
JSON、代码围栏等字面量不用于推断文件目标；日期、MIME和业务标识不会仅因包含斜杠而扩张范围。
新建无扩展名文件可用行内代码或 `./` 路径明确引用；其他不确定目标由结构化文件工具预检补齐。

请求观察保留规则引用与上下文修订，规则正文和运行的准入快照各自保留原有存储边界。
恢复沿这条记录链重新校验当前规则。未声明路径的 Shell 和 MCP 工具覆盖范围未知，Morrow 无法从
命令文本推断其完整的文件访问范围。GUI 的上下文查看器显示
每次请求保存的文件、知识和 Skill 来源。

Workspace Profile 描述项目，Preferences 支持本次会话、当前工作区与全局作用域。显式配置操作会展示修改目标和内容，确认后写入。普通问题或临时回复要求不会直接成为持久偏好的写入。

### 可审查学习

默认学习模式为 `review-only`。回合后的偏好审阅和任务结果学习可提出可复用的偏好或项目知识，在 Inbox 审查后再应用。接受任务结果与接受学习候选是两个动作；可使用 `off` 关闭审阅。

```bash
uv run morrow learning status --workspace-id WORKSPACE_ID
uv run morrow learning inbox --workspace-id WORKSPACE_ID
uv run morrow learning set-mode off --workspace-id WORKSPACE_ID
uv run morrow memory selection list --workspace-id WORKSPACE_ID
```

审阅会调用模型，可能消耗 Provider 用量。项目知识保存版本，每个 AgentRun 冻结自己的 Memory Selection。进程内审阅 Worker 不等于独立后台 daemon。

### Skills 与 MCP

- **Skills：** 校验和安装包，管理绑定，固定或回退版本，查看使用记录，审查生成草稿。接受草稿只发布版本，启用与授权仍是独立动作。声明的 Skill 脚本需要可用的原生沙箱。
- **MCP：** 配置 Server，显式刷新 Catalog，检查风险后启用。配置变更后保持禁用，等待重新审查。stdio 子进程只获得明确声明的环境项；凭据在执行边界解析。审批证据绑定精确的运行、Server、配置、Catalog 与工具。

```bash
uv run morrow skill --help
uv run morrow mcp --help
uv run morrow manage --help
```


## 状态、配置与恢复

Morrow 默认将应用状态保存在 **`~/.morrow`**，与正在编辑的项目目录分开。

| 数据 | 存储与所有权 |
| --- | --- |
| 会话、任务、回合、执行证据、Workflow 记录 | SQLite Operational Store；聊天记录只有 Session-owned writer 一个写入入口。 |
| 配置、Profile、Preferences、定义 | 带校验和 revision 的 YAML，通过受控写入更新。 |
| Artifact 与登记交付件 | 受管字节、元数据与引用，支持明确的保留策略。 |
| Provider/MCP 凭据 | CredentialStore 或声明的环境引用，不进入备份包。 |

运行默认值随包保存在 [runtime-policy.toml](src/morrow/resources/runtime-policy.toml)。可在 `~/.morrow/config.yaml` 中覆盖允许调整的字段，例如：

```yaml
runtime_policy:
  agent_run:
    tool_timeout_seconds: 180
  long_horizon:
    reserve_tokens: 20000
```

覆盖在进程启动时加载。字段或值不合法会拒绝整个配置，不会部分生效；运行策略不能放宽权限或凭据边界。

```bash
uv run morrow recovery show SESSION_ID --dir /absolute/path/to/project
uv run morrow state doctor --workspace-id WORKSPACE_ID
uv run morrow state cleanup --workspace-id WORKSPACE_ID
# 确认执行必须携带预览返回的摘要（范围为整个数据根全部工作区）：
uv run morrow state cleanup --workspace-id WORKSPACE_ID --apply --preview-digest DIGEST
uv run morrow state verify-backup /path/to/backup.bundle
# 可选受管范围（仅核对布局，不打开该数据根数据库）：
uv run morrow state verify-backup /path/to/state/backups/operational/backup.bundle --state-root /path/to/state
uv run morrow state --help
```

`doctor` 只读检查状态，健康时退出码为 `0`，其他情况为 `2`。`cleanup` 作用于整个数据根（全部工作区）且默认预览并返回 `preview_digest`；`--apply` 必须配合 `--preview-digest DIGEST` 将符合条件的非托管字节移入隔离区，不直接销毁（裸 `--apply` 仅输出新预览并以退出码 `2` 拒绝移动）。`state verify-backup` 默认只读校验用户显式传入的完整 `.bundle` 目录（支持绝对路径或相对当前目录路径），不读取宿主配置、凭据、`~/.morrow` 或打开任何宿主数据库；传入 `--state-root` 时仅按该数据根的 `backups/operational` 布局限制路径范围（同样不打开其数据库），错根明确拒绝且不降级为独立校验。备份验证与恢复使用完整 bundle，restore 只写入新的隔离目标（须显式选择不含软链祖先的真实父目录，如 macOS 上解析后的 `/private/tmp/...`；若备份 ZIP 含可执行 Skill，解压时须保留 Unix 执行权限并在恢复前先校验）；凭据需要另行配置。

**恢复对话不会回退项目文件。** 从历史分叉保留对话来源，不会重置 Git 工作区。未知工具结果按持久证据对账，不会被假定为成功或自动重放。

## 架构

```mermaid
flowchart TD
    CLI[终端 / headless] --> APP[应用服务]
    GUI[React Web GUI] --> API[本地 Core API]
    ATTACH[CLI attach] --> API
    API --> APP
    APP --> LOOP[AgentLoop.run_task]
    APP --> WF[Workflow Scheduler]
    WF --> LOOP
    LOOP --> TOOLS[ToolExecutor + 能力服务]
    LOOP --> MODEL[Provider Adapter]
    LOOP --> LOG[Session-owned ConversationLog]
    APP --> STATE[SQLite / YAML / Artifact 服务]
    LOG --> STATE
    TOOLS --> OS[文件系统 / Host / 原生沙箱 / MCP]
```

普通聊天与 Workflow 叶子使用同一个 Agent Loop。Scheduler 组织任务图，不另写一套模型与工具循环。CLI 和 GUI 调用应用服务，不各自写入业务状态。运行接纳时冻结相关模型、工具、权限与上下文选择，恢复时校验持久化事实。

```text
src/morrow/
├── core/           # 领域模型、合同、端口与规则
├── runtime/        # Agent Loop、工具周期、Session、ConversationLog
├── application/    # 任务、编排、恢复、上下文、学习与扩展
├── services/       # 工作区、文件、搜索、变更、进程与沙箱能力
├── adapters/       # Provider SDK、SQLite、YAML、凭据、文件系统、MCP
├── interfaces/     # CLI、REPL、headless、attach
├── server/         # Core API、工作区注册表与执行监督
└── resources/      # 随包运行策略
gui/                # React 19 + TypeScript + Vite，使用 pnpm
scripts/            # 发布与构建工具
vendor/             # 有来源记录的 SDK 补丁与第三方声明
```

后端使用 Python、Pydantic v2、Typer、Starlette/Uvicorn 与 SQLite；前端使用 React、TypeScript、React Flow、CodeMirror 6 与 GFM Markdown 渲染。

## 开发与验证

CI 使用 Node 24 和 pnpm 11.5.1。发布构建后按 `dist/release-manifest.json` 里的路径和 SHA-256 选取同批 wheel 与 sdist。`dist/` 中可能保留旧包。

```bash
uv sync
pnpm --dir gui install --frozen-lockfile

# 干净检出与 CI 离线门禁会排除仅在本地留存的历史原件检查。
uv run pytest -m 'not live and not local_evidence'
# 完整本地离线检查（需要被忽略的历史原件和 Mini Eval 夹具）。
uv run pytest -m 'not live'
uv run ruff format --check .
uv run ruff check .
uv run python -m compileall -q src tests
uv run morrow --help

# 前端类型、行为与生产包体积检查。
pnpm --dir gui typecheck
pnpm --dir gui test
pnpm --dir gui build

git diff --check
```

确定性测试使用模拟 SDK 分片和脚本化 Provider。真实 Provider/MCP 测试需明确授权及匹配的凭据。离线通过不能证明真实模型质量或跨平台沙箱支持。


### 构建分发包

发布脚本需要含 `gui/` 的源码检出。解包 sdist 后可用 `uv build --wheel`
使用打包时的 GUI 资产构建 wheel。重新构建前端或运行仓库测试需要源码检出。

```bash
uv run python scripts/build_release.py
```

脚本按 lockfile 安装前端依赖，构建 GUI 并检查体积门禁，然后执行 `uv build`。通过 sdist/wheel 成员校验后，新产物才写入 `dist/`：必须包含运行源码、策略及 GUI，不能夹带本地状态、开发依赖、测试替身或评测语料。sdist 使用独立运行源码白名单并携带预构建 GUI；开发测试和前端源码保留在仓库。仅在构建依赖缓存齐全时使用 `--offline`。单独运行 `uv build` 也要求 `src/morrow/gui_static/` 中已存在预构建 GUI。

## 常见问题

| 现象 | 处理方式 |
| --- | --- |
| GUI 提示找不到资源 | 先运行 `pnpm --dir gui install --frozen-lockfile` 和 `pnpm --dir gui build`。 |
| 工作区已有 writer 占用 | 使用 `morrow attach`，在运行中的 Web GUI 管理/重连，或关闭持有写入权的 Core 后再执行 `morrow workspace relink` 等离线写入命令。 |
| Headless 拒绝新目录 | 先通过交互 CLI 或 GUI 打开并注册该目录。 |
| CredentialStore 不可用或权限被拒绝 | 默认 `file` 模式下，确认 `<state_root>/credentials.json` 为本人拥有的单链接普通文件且 POSIX 权限为 `0600`（建议将状态目录放在工作区之外）。显式 `keyring` 模式下，请解锁或配置系统凭据后端，并检查 `MORROW_CREDENTIAL_STORE` 与 Provider 环境变量覆盖。 |
| 模型不能调用工具或接收图片 | 检查 Adapter 与精确模型能力，端点协议兼容不等于全部能力可用。 |
| Auto Sandboxed 无法启动 | 检查原生后端支持；当前支持 macOS，不支持的环境会拒绝执行。 |
| 恢复后的任务不能继续 | 查看恢复报告，先对账未知副作用，再继续。 |
| Skill 绑定或 Draft 变更结果未确认 | 点击“重试原操作”确认原提交结果，再进行新的变更。 |
| Workflow 尚未发布或版本陈旧 | 校验并发布新修订，或重新读取当前 Source/Head 后重试。 |

当前参数以 `uv run morrow <command> --help` 为准。

## 当前范围

已实现：本地编码工具、持久化会话与恢复、可审查学习、Skills/MCP、Provider/Model 管理、版本化 Workflow，以及具备任务规划和执行控制的 Chat 工作台。

尚未交付：独立后台 daemon、定时自动化、远程或多用户 Core 托管、工作区/代码自动回滚、Linux 原生沙箱，以及 Full Access Auto。真实 Provider 表现取决于所选端点，需要单独验证。

## 参与贡献

Git 工作流、Conventional Commits、本地验证与发布标签详见 [CONTRIBUTING.md](CONTRIBUTING.md)（英文）。

反馈缺陷或提出需求时，请使用 `.github/ISSUE_TEMPLATE/` 下的模板并移除凭据和私人项目数据。
提交 PR 请填写 [PR 模板](.github/pull_request_template.md)，保持改动聚焦并执行相关验证；公共行为变化时同步更新中英文 README。

## 许可证

仓库目前没有 `LICENSE` 文件，包元数据也未声明许可证。本 README 不代为指定开源协议，授权条款仍需由维护者确定。
