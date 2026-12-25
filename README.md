<p align="center">
  <img src="assets/readme/morrow.svg" width="100%" alt="Morrow — a local coding agent with a shared runtime for terminal chat and the web workbench">
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>

# Morrow · 承序

**A local coding agent that keeps your conversations, task progress, and delivered files connected.**

Morrow helps you explore a repository, edit code, run project commands, and continue work across sessions. Start in the terminal or use the local Web GUI. For tasks that need several steps, compose agents in a versioned Workflow, inspect the plan, and control execution from the same workbench.

The current package version is **0.1.0**. Morrow is under active development; the interface and most detailed guides are currently in Chinese. This README describes the implemented product, with platform and execution limits below.

This development build requires operational database schema **v58**. Earlier stores are rejected without migration. Keep the old data root intact. To start an interactive session with a fresh data root, run `uv run morrow --state-root "$HOME/.morrow-v58"`. You can resume sessions created with this schema.

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#what-you-can-do">Features</a> ·
  <a href="#workflows">Workflows</a> ·
  <a href="#permissions-and-execution-boundaries">Permissions</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#documentation">Documentation</a>
</p>

![Morrow Chat showing a completed task, links to delivered files, and a Markdown report in the read-only file panel](assets/readme/chat-delivery.png)

*Web GUI captured on 2026-09-21 using an isolated workspace and a scripted Provider. The run writes and registers a Markdown report, a TSX component, and an HTML page.*

## What you can do

| Capability | What it gives you |
| --- | --- |
| **Work on a local repository** | Read files, browse directories, search code, apply precise edits, create files, and run commands with bounded output. |
| **Continue a conversation** | Persist sessions and tasks, resume after restart, fork conversation history, and compact context without deleting the original log. |
| **Use terminal or browser** | CLI, JSONL headless execution, and a local Chat workbench share application services and permission checks. |
| **Make execution visible** | Inspect task and node state, tool activity, model usage, approvals, recovery reports, and delivered artifacts. |
| **Compose multiple agents** | Edit a Workflow graph, publish immutable versions, preview task plans, pause, adjust future steps, and continue. |
| **Keep real deliverables** | Workflow nodes explicitly register files; the service validates and snapshots them so historical results retain their original bytes. |
| **Manage reusable context** | Maintain project profiles, scoped preferences, project knowledge, and reviewable learning proposals. |
| **Extend deliberately** | Manage Provider/Model configurations, versioned Skills, and MCP server catalogs with explicit activation and risk checks. |

Morrow is designed for developers working on local projects and for people studying how an agent runtime handles durable execution, tools, recovery, and orchestration. The model is supplied by your configured Provider; local state storage does not mean inference runs locally.

## Quick start

### 1. Install from source

Requirements:

- **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/).
- **Git** to clone the repository.
- For the Web GUI build: **Node.js 24 (24.15+)** and [**pnpm 11.5.1**](https://pnpm.io/installation), the version pinned in [gui/package.json](gui/package.json). CLI-only use does not require the frontend build toolchain.
- A compatible model endpoint and its credential to run model-backed tasks.

```bash
git clone https://github.com/Maxuix/morrow-agent.git
cd morrow-agent
uv sync
uv run morrow --help
```

Run the following `uv run` commands from this checkout. Replace `/absolute/path/to/project` with an existing project directory. To work on the Morrow checkout itself, use `.`.

### 2. Configure a Provider

The built-in preset is Volcengine:

```bash
uv run morrow provider add --preset volcengine
uv run morrow model current
```

The CLI requests your API key without echoing it. Adding this preset performs a real connection test before saving a usable configuration. The preset currently selects `volcengine/glm-5.3-flash` at `https://ark.cn-beijing.volces.com/api/plan/v3`; your account must have access to that endpoint and model. See [Providers and models](#providers-and-models) for a custom endpoint.

### 3. Start terminal chat

```bash
uv run morrow --dir /absolute/path/to/project
```

Confirm the workspace when prompted, then try:

```text
Explain how this repository starts up. Cite the relevant files and functions.
```

For an implementation task:

```text
Find the cause of the failing parser test, make a minimal fix, run the relevant
tests, and summarize the changes and any remaining limitations.
```

These are example prompts, not recorded model outputs. Model requests use your Provider account. The default `manual` preset directly executes ordinary workspace tools and Host commands; read the [permission table](#permissions-and-execution-boundaries) before running tasks that can change files or execute code.

### 4. Open the Web GUI

```bash
pnpm --dir gui install --frozen-lockfile
pnpm --dir gui build
uv run morrow gui --dir /absolute/path/to/project
```

The command starts a foreground Core process on loopback and opens your browser. The GUI can also start before a Provider is configured: add your Provider and default model in its settings. Press `Ctrl+C` in the server terminal to shut down the Core.

An installed wheel containing the prebuilt GUI needs neither Node.js nor a separate frontend server. Source checkouts must build those assets first.

## Everyday use

### Sessions and task control

```bash
# Find an existing session in this workspace.
uv run morrow session list --dir /absolute/path/to/project --limit 50 --json

# Continue it after restarting Morrow.
uv run morrow --dir /absolute/path/to/project --session-id SESSION_ID

# Inspect its tasks and the workspace's artifacts.
uv run morrow task list SESSION_ID --dir /absolute/path/to/project --json
uv run morrow artifact list --dir /absolute/path/to/project --json

# Relink an existing workspace after moving its folder on disk (requires no active Core/CLI writer lock).
uv run morrow workspace relink WORKSPACE_ID --dir /new/path/to/project
```

Replace uppercase identifiers such as `SESSION_ID` or `WORKSPACE_ID` with values returned by Morrow. Paginated JSON listings return `items` and `next_cursor`. `workspace relink` previews the resolved root before confirmation and preserves existing session history.

| In terminal chat | Action |
| --- | --- |
| `/help` | Show stop/key shortcuts first and common commands by task; use `/help all` for full syntax or `/help <command>` for one command. |
| `/workspace` | Inspect, edit, or reset the current workspace profile. |
| `/status` | Inspect workspace, short session/task IDs, persistence, recovery, permission preset, and runtime state. |
| `/preferences` | Inspect or manage scoped preferences. |
| `/compact [note]` | Compact completed idle session context with optional instructions. |
| `/task` | Inspect or act on the current foreground task (no extra target ID argument). |
| `/accept` | Accept the current foreground task result (equivalent to `/task accept`). |
| `/task new` | Start a new task within the session. |
| `/recovery` | Inspect recovery evidence and required decisions. |
| `/new` | Switch to a new session, retaining persisted history. |
| `/exit` | Leave the REPL and retain persisted history. |

During execution, `Enter` submits steering for the next safe boundary; `Alt+Enter` queues a follow-up for normal completion. Already admitted tool batches finish their boundary before steering takes effect. Local control commands entered while running (such as `/exit`, `/new`, `/accept`, `/stop`) are held for idle confirmation instead of being sent to the model or mutating tasks; `Ctrl+C` cancels the active run when running, clears the current line when idle, and aborts during approval.

A final answer leaves a task awaiting acceptance. A normal follow-up continues the same task; accepting a result and creating a new task are explicit actions.

### Inspect request context

The GUI's Context inspector lets you choose a run and model request, then inspect its saved rules,
file ranges, knowledge, Skills, preferences, and summary references. Current file hashes are checked
separately; changed files and older requests without source metadata remain explicit.

```bash
# Preview current directory rules without executing a model or recording a request.
uv run morrow context explain --dir /absolute/path/to/project --path src/example.py

# Inspect the latest saved request in a session, or select an exact request.
uv run morrow context inspect --dir /absolute/path/to/project --session SESSION_ID
uv run morrow context inspect --dir /absolute/path/to/project --request MODEL_REQUEST_ID
```

These commands return JSON. Search excerpts identify the returned snippet, with its full file
version left unrecorded. Shell/MCP access can have unknown file coverage. Model summaries remain
unverified; the manifest does not store complete prompts or historical file bodies.

Compaction also retains original user-message references, rule references, execution results,
and observed file versions as separate program evidence. The inspector distinguishes historical
test results from current file-version checks. Changed files require verification again; ordinary
command exit zero and unversioned results do not establish a current-version test pass. Coverage
outside the explicitly observed files remains unverified.
Help, listing, and unrecognized forwarded modes of `npm/pnpm/yarn test` remain ordinary command
results. Only known execution flags and literal file scopes produce validation evidence; a
`passed` string in output alone does not establish a test pass.

Code exploration includes three read-only tools: `code_symbols`, `code_references`, and
`code_related_tests`, covering Python, JavaScript, TypeScript and TSX. Definitions return bounded
signatures with raw file hashes and one-based Unicode code-point locations. Default references and test
associations are syntactic or heuristic candidates; they do not establish semantic resolution,
coverage, or passing tests. Read the source before editing. Missing parsers and syntax errors
produce explicit fallback diagnostics; `grep`, `find`, and `read` remain available.

The index is built lazily, with a disposable cache outside the operational store. Ordinary chat
does not build it. An optional local map requires an explicit path and a token estimate budget
(2,000 by default, 4,000 maximum); no whole-repository map is injected automatically. Saved request
sources identify the query and only the returned snippets, rather than every scanned file.
An oversized (over 64 KiB), unreadable, or non-UTF-8 ignore file stops the directory scan with
a diagnostic identifying the file. Fix the rules before retrying; explicit single-file queries
retain their documented override of ignore rules.

Queries scan one file at a time and retain only the requested best results. Unrelated references
no longer exhaust a repository-wide retained-index budget. Scan, per-file parsing, cache and
output limits still apply: check `index_complete`, `truncated`, and diagnostics, then narrow the
path or use the original search tools. Syntactic definitions in `client.ts` and `WorkflowPanel.tsx` are supported; per-file reference limits remain
explicit. Offline engineering acceptance includes local LSP tests; real-model task success,
supplier token usage, latency and cost effects remain unmeasured.

An optional local LSP backend can label `code_references` results as `resolved`, with the backend
version and source-snapshot digest. It is disabled until you configure an independently installed
toolchain outside the workspace. With Node.js 20+ available, install the pinned tools and set the
environment variable before starting Morrow:

```bash
export MORROW_CODE_LSP_ROOT="$HOME/.local/share/morrow/code-lsp"
npm install --prefix "$MORROW_CODE_LSP_ROOT" --ignore-scripts --save-exact \
  pyright@1.1.414 typescript-language-server@5.1.3 typescript@5.9.3
uv run morrow --dir /absolute/path/to/project
```

Restart an already running Core to change its environment. Queries never install dependencies.
The backend uses bounded source copies, pinned TypeScript, disabled automatic type acquisition
and no project plugins. Only checked locations from the copy can map back to request sources.
The installed servers are trusted host processes, not an OS sandbox. Direct JSON aliases are
supported; JSONC, config inheritance, project references and external config paths fall back with
an explicit reason. Python and TS/TSX references are validated; dynamic behavior and complete
reference coverage remain outside the guarantee. Missing servers, unsupported capabilities,
timeouts, cancellation and crashes retain M5 candidates with `semantic_status=unavailable`.

### Headless JSONL

First register the workspace through terminal chat or the GUI. Then run one prompt without interactive input:

```bash
uv run morrow run \
  --workspace /absolute/path/to/project \
  --prompt "Summarize the module layout and identify the test entry points."
```

`run` accepts ordinary prompts and explicit nested filesystem paths (such as `/tmp/a.py ...`); local slash commands (such as `/accept` or `/task new`) and ambiguous single-segment `/name` inputs are rejected with exit code 2 before session assembly—rewrite them as an explanatory sentence or use the interactive REPL / explicit CLI subcommand. `run` emits versioned JSONL records (`schema_version: 2`, with `stop_reason` and `invocation_outcome` on `run.completed`) and supports `--resume-session-id SESSION_ID`. When a run cannot be confirmed (`unconfirmed`), fails or cancels after turn submission (`post_turn_error`, `post_turn_cancelled`), or is rejected before startup (`start_rejected`, with empty stdout), `stderr` prints a sanitized `headless_outcome=<category>` status matching exit code 2; exit code 0 is returned only when both events and observation confirm `stop` without degradation or pending approval. Tools that require approval are denied when no interactive approval channel is available. This does not turn ordinary Host commands into sandboxed commands.

### Connect to an existing Core

```bash
uv run morrow attach --list
uv run morrow attach --workspace-id WORKSPACE_ID --session-id SESSION_ID
uv run morrow attach --open-gui
```

Use `attach` when a GUI/Core process owns the workspace writer. Plain `attach` lists sessions.
Use `--session-id` to target an existing session or `--new-session` to create one; pass `--create-command-id` when creating a session so an uncertain create response can be replayed safely instead of blindly repeating `--new-session` (keep `--command-id` strictly for subsequent management actions, and inspect with `--list` if the creation ID was lost).
`--message` returns an immediate receipt after printing `workspace_id`, `session_id`, `client_message_id`, and a read-only `--action receipt` command to `stderr`; retry uncertain message delivery with the same `--session-id`, `--client-message-id`, text, and `--workflow-reference`.
Use `--action receipt --session-id SESSION_ID --client-message-id ID` or `--action reply --session-id SESSION_ID --client-message-id ID` for read-only non-interactive inspection (matching `/receipt` and `/reply`), and pass `--json` for structured JSON output on non-interactive commands.
`/help` shows the concise attach command subset, `/help all` shows full syntax and scopes, and `/help <command>` inspects a single command; `/exit`, `Ctrl+C`, and EOF at an idle prompt disconnect the client with exit code 0 (without stopping Core work), while an unconfirmed write exits non-zero. The connect banner concisely identifies the target workspace/session and the `/exit` vs `/stop` distinction; use `/stop` at the prompt for the active ordinary run, where stop output distinguishes requested vs confirmed termination.
At a paused queue, lost connection or expired receipt wait, attach returns to the prompt.
The default wait is 30 seconds and can be set with `--wait-seconds` (interactive prompt polling only; `--message` always returns an immediate receipt). Only while actively waiting for a reply (when terminal input is blocked and `/help` or `/stop` cannot be read there) does attach print the client-only `Ctrl+C` note and the copyable cross-terminal stop command to `stderr`. Use `/reply CLIENT_MESSAGE_ID`
to retrieve the original reply or `/receipt CLIENT_MESSAGE_ID` to check its status. In a separate terminal, use the full stop command printed by attach to target the same Core and workspace.
`--open-gui` opens the discovered Core URL. Start Core with `morrow gui` to serve the Web assets.
`uv run morrow serve --dir /absolute/path/to/project` serves only the API for an already registered workspace.

Use `--workflow-reference DEFINITION@REVISION` to attach a published revision to a chat message.
If only Workflow runs can be stopped, `/stop` lists their IDs and row versions. Use
`/stop RUN_ID ROW_VERSION` to stop a specific Workflow. In a separate terminal,
use `--action workflow-stop --workflow-run-id RUN_ID --expected-revision ROW_VERSION` with the same session and Core options.
`morrow session list` shows user sessions by default. Add `--include-execution` to inspect Workflow execution sessions.
Workflow control, patch, replan and definition mutations use the target Core when available.
Offline writes acquire the workspace writer lock. `workflow run` holds that lock for foreground execution.
`workflow replan list` and `workflow patch validate` can read offline without writing business records.
For an uncertain patch save, patch apply or replan decision, retry the same request with its printed `--command-id`.
Online cancellation returns a durable acknowledgement. Check the run details for its settled status.

## The Web workbench

The browser interface brings daily coding and operational controls together:

- **Chat and navigation:** multiple workspaces and sessions, pre-confirmation workspace root previews (open, create, relink, remove while retaining files and history), search by title or session ID, archived-only filtering (`仅看已归档`), pinning, **在列表中定位** (locate the active session across collapsed groups, filters, or long pages), archiving (including cancelling a foreground task first), verified turn-boundary conversation forks with parent provenance links, and per-session drafts.
- **Inputs:** text, source files, PNG/JPEG/WebP images, PDF, drag and drop, pasted images, and `@` references to workspace files. Image input depends on model capability.
- **Execution:** model and permission settings, inline approvals, queued input, steering, task plans, pause/continue/stop, and node-specific guidance.
- **Results:** readable answers and file links that open the right-hand panel. Markdown renders with GFM; source uses CodeMirror highlighting, line numbers, and search. This read-only panel offers separate downloads for the current file and the delivered snapshot. HTML displays as source; it is not executed there.
- **Management:** project profiles, preferences, knowledge, learning review, Skills, MCP, Agent definitions, diagnostics, and backup/cleanup tools.

Open permissions or the model in the composer to compare options. Press Esc to close the list without selecting anything. Both local execution modes allow commands to access resources outside the project. For a project default, go to **Settings → Provider and models → Common**. Project changes save immediately for later runs. Resuming an interrupted task keeps its original settings. In the workflow editor, choose **Save policy** to apply policy edits.

Open **More → Draft management** in the sidebar to resume or clear a draft in this tab. Resuming restores the text and any explicit first-turn model and permission choices. If message admission is unknown, reconcile and retry the original message, or abandon it if it was not admitted. This does not withdraw a message Core already accepted.

When a Skill binding or Draft change has an unconfirmed result, use **Retry original operation** (`重试原操作`) to confirm the original submission before making another Skill or Draft change. Uncertain workspace, fork, or cancel-and-archive submissions can also be reconciled and retried safely (retrying only the remaining archive step if task cancellation already succeeded) without creating duplicate sessions. Preference batches show explicit rejection reasons separately and retain your input.

Attachments are bounded: up to **8 files per message**, **8 MiB per file**, **20 pages per PDF**, **16 million pixels per image**, and **32,768 extracted text characters**. Scanned PDF pages require an image-capable model.

In new and existing Web GUI chats, type `/` or click **+** to open the tool catalog (`/tools`), skills (`/skills`), MCP services (`/mcp`), or workflow templates (`/workflows`). Use `/use-workflow` to select a published workflow. Disabled commands show why they are unavailable.

## Workflows

Ordinary chat uses the single-agent loop directly. Workflows are an explicit way to combine steps when a task benefits from separate exploration, implementation, and review.

Choose **使用已发布工作流** in the composer to select a released revision, including before the first message. The selection stays with that conversation's draft. Operation cards appear under the message that prompted them, with older cards available in history. The selected version travels with your next message as a reference. Confirm a proposed start or control action on its card. Set `MORROW_MAIN_CHAT_WORKFLOW_TOOLS=0` to disable Workflow tools for new chat turns.

### Plan a task from Chat

Enter this in the Web GUI:

```text
/workflow Inspect the configuration loader, implement the requested validation,
and review the change with targeted tests.
```

Review the generated graph, adjust the steps and permissions, and explicitly start it. General, Explore, and Review presets are available to task planning. Planning or editing a graph does not run its business steps.
You can cancel generation and submit a new request. When a plan needs permission to write files, review the writing steps and confirm that version before starting.

If the first planning response is lost, check and open the original plan or abandon it if Core did not admit it. Use a new `/workflow <goal>` to revise an admitted but unstarted draft in that conversation, or submit a new goal once the original request is confirmed unadmitted.

The originating chat shows tool approval requests from isolated workflow nodes. When a result is ready, accept it with **接受结果** or `/accept`. Select the task first if several results are ready. **退回修正** reopens the result task. For an independent workflow, enter correction instructions separately. Confirmation reruns the entire workflow on the original task with a fresh budget and may write files again. Your chat draft stays intact.

The Artifacts, Terminal Output, and Changes tabs open the newest task with recorded evidence by default. Selecting a task or run applies that scope across all three tabs.

### Review and undo file changes

Open **查看变更** on a task result to review historical diffs and preview an undo by file or by selected hunks. A hunk preview can preserve later edits when the changes can be separated unambiguously. Supported sandbox promotions can also restore deleted, moved, or renamed text files. Shell-only changes have no automatic undo.

Foreground commands can declare `observe_paths` for bounded before/after metadata. The review panel links command output and validation evidence, separates staged/unstaged Git diffs, and exports reviewed historical patches without changing the index. Observations do not enable command undo.

The terminal uses the same Core through `morrow changes --help`.

### Maintain a reusable definition

![Morrow Workflow editor with a three-step graph, explicit input and output bindings, validation feedback, and a separate publish action](assets/readme/workflow-editor.png)

*Workflow editor captured on 2026-09-12. The example includes a validation warning for an unused result.*

Two built-in Workflow definitions provide starting points: **Direct** and **Explore Implement Verify**. Open a template to review it, then create a new draft to edit. Open the run plan review to inspect past changes or edit future steps of a paused run.

```bash
uv run morrow agent list --dir /absolute/path/to/project
uv run morrow workflow list --dir /absolute/path/to/project
uv run morrow workflow runs --dir /absolute/path/to/project
uv run morrow workflow --help
```

The lifecycle is **edit → validate → publish an immutable revision → explicitly start a run**. Published versions stay fixed; create a new draft/version to change them.

If several Cores match, put `--core-workspace-id CORE_WORKSPACE_ID` before the `agent` or `workflow` subcommand (for example, `morrow workflow --core-workspace-id CORE_WORKSPACE_ID publish …`). When retrying an uncertain Core write, pass the original `--command-id`. The CLI prints an automatically generated ID to stderr before submission. `workflow run` and `workflow rerun` write command IDs, publication progress, and run IDs to stderr while writing a single parseable JSON result object to stdout.

Core-backed `workflow pause`, `resume`, and `cancel` acknowledge durable acceptance. Offline `resume` and `cancel` drive the run to a settlement or recovery boundary and return a nonzero exit status when settlement fails. Control receipts go to stderr. An explicit Core selection routes supported reads to that Core and marks the read format as `core-v1` on stderr. For a Core node read, pass `workflow node show NODE_ID --run-id RUN_ID`.

- Execution is serial by default. Explicit concurrency only applies to independent nodes that the runtime can prove are read-only; writes and process tools remain serial.
- Pause waits for safe execution boundaries. Future-step edits create a continuation while preserving completed history and valid outputs.
- Continuing an eligible interrupted run preserves committed tool results and the remaining request budget, including for Direct and parallel nodes. Rerunning creates a new run. Unknown side effects require recovery reconciliation before continuation.
- Nodes with the `read` tool can register workspace files for delivery. The service checks each file, including HTML dependencies, against the node's frozen permissions and snapshots the bytes for historical results.
- Request caps and deadlines are optional user guardrails. Built-in defaults do not impose a total request count or overall duration limit; individual tool, context, and output limits still apply.

## Desktop configuration (experimental)

Desktop execution is disabled by default. Basic SDK integration is available on macOS arm64
after explicit enablement, host permissions and local window authorization.
Install the pinned optional SDK separately; ordinary coding tasks do not need it:

```bash
uv sync --locked --extra computer-use
```

On macOS arm64 the extra pins `cua-driver==0.30.4+morrow.3`, built from the exact official
0.30.4 source with the [tracked functional patch](vendor/cua-driver-functional/README.md).
The [SDK release](https://github.com/Maxuix/morrow-agent/releases/tag/cua-driver-morrow-v0.30.4.3)
includes source, build provenance and checksums; local compilation is optional.
Morrow uses the direct Python SDK. Authorized text, key and
hotkey actions use the same path for ordinary and password fields. Screen labels and SDK-readable values are returned without content classification,
redaction or screenshot masking. The LLM judges content and action safety from user intent
and context. SDK/OS-unavailable values remain unavailable.
The official SDK has passed controlled macOS arm64 capture, Unicode input and an
ordinary AgentLoop with approved input and real before/after Provider images.
A synthetic password-field input also took effect; the SDK reported `unknown`
because hidden contents could not be verified. Morrow preserves that status and
never retries automatically. Other platforms remain unavailable.
macOS Accessibility and Screen Recording permission
must apply to the actual responsible host; a positive permission probe does not prove
window capture works. Verify window capture on that host before relying on it.

The exact selected model needs OpenAI function-tool support. Hybrid mode also requires
image input and explicit permission to share the selected window; semantic mode uses AX
without images. Choose the window you intend to share. Valid screenshots are independent
of AX tree completeness; decoding, geometry, ownership and image budgets still apply.
Double-click and physical right-click require a fresh published image and use physical gestures.
The functional SDK supports background left double-click on an observed native element,
foreground coordinate wheel input, and token scroll on a real AX scroll container.
Background coordinate double-click and right double-click remain unsupported.
Only enabled is exposed for attribute verification. An exact element-reference predicate
reads the original retained object before refreshing the observation; if that object becomes
unavailable, verification stays unavailable. Official 0.30.4 retains its existing bounded
refusals for these unsupported variants.

Default per-run budgets are 100 operations, 600 seconds and 64 MiB of observation bytes;
each call defaults to 15 seconds and image long edges to 1920 pixels. Configuration can
lower the run/image limits; the per-call deadline can be set between 1 and 60 seconds.
Inspect shared global settings and the current global model with `uv run morrow computer status`.
Use the reported revision to change settings explicitly:

```bash
uv run morrow computer configure --enable --mode hybrid --expected-revision REVISION
uv run morrow computer configure --disable --expected-revision REVISION
```

In an interactive `full-access-manual` session, use `/computer` (or `/computer select`)
to read local window candidates and choose numbered windows, delivery, action permission,
and image sharing. `/computer status` shows the pending scope, local native-call state, and
unknown desktop effects from the current run; `/computer clear` removes the pending selection.
Stopping or revoking denies subsequent actions. Already dispatched effects cannot be undone;
while native calls are still settling, the desktop lease remains held. Refresh the GUI grant
view or use `/computer status` to read the latest state. Unknown actions must not be retried
automatically.

Headless execution never prompts for approval. If an action needs confirmation, it is not
dispatched: the durable tool reply reports `needs_approval`, and `morrow run` emits a
`run.completed` record with `stop_reason: "needs_approval"` and exits with code 2. Reissue the
request in an interactive session with an explicit new window selection and action approval.
The selection expires after about 30 seconds and applies to one new ordinary chat run.
It creates no grant until that run is prepared. A pending `/grant` for Host commands and a
desktop selection are mutually exclusive. Expired selections must be cleared or selected again.
The GUI offers the same choices under the composer's permission control. Candidate reads are
explicit local actions; window selection IDs are not reusable across processes or restarts.
Use `morrow grant list` or `morrow grant show <grant-id> --summary` to inspect a run's
frozen desktop scope; `morrow grant revoke <grant-id> --expected-row-version <revision>`
uses the same durable revoke service as the GUI. Desktop action approval shows the safe
window label, action, targeting method and frozen delivery without displaying input text.
Approval is per action; it cannot add Shell Host permissions or expand the selected windows.
Native desktop use remains unavailable until the recorded native acceptance gates pass.

`--json` returns the same settings/status fields as the GUI. Run `computer configure --help`
for bounded operation, time, image-byte and image-size budgets. Changes apply to future runs;
enabling configuration does not grant device access. The GUI's permission menu also exposes
these settings and the current session model's limitations. Each desktop run still needs
Full Access Manual and its own local target selection; existing runs require stop or revoke.

## Permissions and execution boundaries

Workspace-scoped file tools and operating-system process isolation are separate mechanisms.

| Preset | Project command execution | Approval behavior and limits |
| --- | --- | --- |
| `manual` — default | Directly on the Host | Ordinary workspace file tools and project commands execute directly. Configuration changes and governed extensions retain their own approval rules. |
| `auto-safe` | Directly on the Host | Ordinary workspace tools and project commands execute directly; other capabilities follow their policies. This preset does not provide OS isolation. |
| `auto-sandboxed` | Native sandbox in a temporary workspace snapshot | Currently supported on macOS. Network is denied by default; process changes do not directly modify the real workspace. Every promotion requires individual approval. Session grants do not cover promotions. |
| `full-access-manual` | Unconfined Host capability | Requires an explicit, run-scoped grant; each opaque Host command still requires approval. Expired or revoked grants cannot authorize new execution. |

```bash
uv run morrow --dir /absolute/path/to/project --permission-mode auto-sandboxed
```

Structured file tools reject workspace escape, external symlinks, and unsupported file types. `edit` and `write` capture file identity internally and recheck for conflicts before publishing changes; mixed line endings are rejected rather than silently rewritten.

**Host commands run with the current user's privileges.** They can access resources outside the workspace and may use the network. The names `manual` and `auto-safe` do not imply per-command confirmation or a sandbox. File names such as `.env` are not automatically hidden from workspace reads; place only intended project material in the selected workspace.

Auto Sandboxed fails closed when its backend is unavailable; it does not silently fall back to Host execution. Linux native sandbox support is not yet declared, and this repository does not establish full Windows compatibility. Full Access Auto is not supported.

## Providers and models

Morrow uses an **OpenAI-compatible adapter** and an explicit local model catalog. Compatibility depends on the endpoint's actual protocol and capabilities; function calling is needed for coding tools, and image/reasoning support is model-specific.

```bash
uv run morrow provider list
uv run morrow provider presets
uv run morrow model list
uv run morrow model current
```

For a custom endpoint, replace the example URL and model ID with values from your Provider:

```bash
uv run morrow provider add --name my-provider \
  --adapter openai-compatible \
  --base-url https://your-provider.example/v1
uv run morrow model add my-provider your-model-id
uv run morrow model use my-provider/your-model-id
uv run morrow provider test my-provider
```

`provider test` sends a real request to the global active model when it belongs to this provider, otherwise to its first configured model. The result identifies the tested model. Web discovery and `model sync PROVIDER_ID` only add missing models and preserve existing mappings. After manual removal, select a replacement in affected workspaces and sessions. Switching to a model incompatible with the global reasoning effort fails unless you explicitly reset it with `model use PROVIDER/MODEL --reset-generation`. Morrow does not silently switch Providers or models to recover a failed request.

Credentials default to the local plaintext file `<state_root>/credentials.json` (`~/.morrow/credentials.json` by default, POSIX mode `0600`, locked via `<state_root>/locks/credentials.lock`, updated with atomic replacement) or an explicit environment variable. To opt into the OS keyring instead, set top-level `credential_store: keyring` in `<state_root>/config.yaml` or pass `MORROW_CREDENTIAL_STORE=keyring` (the `keyring` package is imported only when selected and accessed). Each application instance uses one persistent backend with no automatic fallback or migration. The environment variable naming convention is `MORROW_<PROVIDER_ID>_API_KEY`, uppercasing the ID and replacing `-` with `_`; for the built-in preset it is `MORROW_VOLCENGINE_API_KEY`. Environment credentials take precedence for new calls and are never written into persistent storage. Persistent configuration stores only backend selection and opaque credential references, not keys.

The entire UTF-8 encoded credentials file is limited to 4 MiB. If an update would exceed the limit, Morrow rejects it and keeps the existing file intact.

```bash
uv run morrow provider configure volcengine
uv run morrow provider configure volcengine --replace-credential
```

Unset an active environment override before replacing a stored credential. Recovery validates the run's frozen configuration rather than silently adopting new settings. A new run requires and records `credential_source` (`environment`, `file`, or `keyring`); `environment` leaves `credential_ref` empty, while `file` and `keyring` require one. Recovery reads only that frozen source and fails closed on missing sources, mismatched backends (zero reads on either backend), or missing entries. Removing or rotating a Provider configuration keeps published credentials available for historical runs; revoke credentials explicitly in their credential system.

## Project context, learning, and extensions

### Project instructions and preferences

Morrow loads instructions along the ancestor chain from the workspace root to explicit task and structured tool paths. Each directory selects the first readable UTF-8 file in this order: **`AGENTS.override.md` → `AGENTS.md` → `CLAUDE.md`**. Rules keep their directory scope; sibling directories do not override one another. If a structured write needs rules the model has not seen, the call returns `context_refresh_required` without executing, and the model must propose a new call after the refresh. Unavailable or oversized rules produce explicit diagnostics. These instructions guide the model; they cannot grant local tool permissions.
JSON and fenced examples are excluded from prose target inference; dates, MIME types, and business
identifiers do not expand scope merely because they contain slashes. Use inline code or a `./`
path for a new extensionless file. Structured file-tool preflight supplies uncertain targets.

Request observations retain rule references and context revisions without storing rule bodies or rewriting the run's admission snapshot. Recovery revalidates current rules against that lineage. Shell and MCP tools with undeclared paths have unknown coverage; Morrow does not infer their complete file access from command text. The Context inspector exposes saved file, knowledge, and Skill sources for each request.

Workspace Profiles describe the project. Preferences can be scoped to a session, workspace, or globally. Explicit configuration changes show the target and proposed changes before confirmation. Ordinary questions or temporary response instructions are not direct writes to persistent preferences.

### Reviewable learning

The default learning mode is `review-only`. Post-turn preference review and task-outcome learning can propose reusable preferences or project knowledge. Review candidates in the Inbox before applying them; accepting a task result is a separate operation. Use `off` to disable review.

```bash
uv run morrow learning status --workspace-id WORKSPACE_ID
uv run morrow learning inbox --workspace-id WORKSPACE_ID
uv run morrow learning set-mode off --workspace-id WORKSPACE_ID
uv run morrow memory selection list --workspace-id WORKSPACE_ID
```

Review uses model requests and can consume Provider usage. Project knowledge is versioned, and each AgentRun freezes its memory selection. In-process review workers do not constitute an independent background daemon.

### Skills and MCP

- **Skills:** validate and install packages, manage bindings, pin or roll back versions, inspect usage, and review generated drafts. Accepting a draft publishes a version; activation and permissions remain separate. Declared Skill scripts require a supported native sandbox.
- **MCP:** configure a server, explicitly refresh its catalog, inspect risks, and enable it. Changed configurations remain disabled until reviewed. stdio subprocesses receive only explicitly declared environment entries; credentials are resolved at the execution boundary. Approval evidence is tied to the exact run, server, configuration, catalog, and tool.

```bash
uv run morrow skill --help
uv run morrow mcp --help
uv run morrow manage --help
```


## State, configuration, and recovery

Morrow stores application state under **`~/.morrow`** by default, separately from the project it edits.

| Data | Storage and ownership |
| --- | --- |
| Sessions, tasks, turns, execution evidence, Workflow records | SQLite operational store; chat history has a single Session-owned writer. |
| Configuration, profiles, preferences, definitions | Validated YAML with revisions and controlled writes. |
| Artifacts and registered deliverables | Managed bytes, metadata, and references with explicit retention. |
| Provider/MCP credentials | CredentialStore or declared environment references, excluded from backup bundles. |

Runtime defaults are bundled in [runtime-policy.toml](src/morrow/resources/runtime-policy.toml). Supported fields can be overridden in `~/.morrow/config.yaml`, for example:

```yaml
runtime_policy:
  agent_run:
    tool_timeout_seconds: 180
  long_horizon:
    reserve_tokens: 20000
```

Overrides load at process startup. Invalid fields or values reject the configuration instead of partially applying it. Runtime-policy settings cannot relax permission or credential boundaries.

```bash
uv run morrow recovery show SESSION_ID --dir /absolute/path/to/project
uv run morrow state doctor --workspace-id WORKSPACE_ID
uv run morrow state cleanup --workspace-id WORKSPACE_ID
# Apply only with the digest returned by preview (scope: entire data root):
uv run morrow state cleanup --workspace-id WORKSPACE_ID --apply --preview-digest DIGEST
uv run morrow state verify-backup /path/to/backup.bundle
# Optional managed scope (layout check only; does not open that root's database):
uv run morrow state verify-backup /path/to/state/backups/operational/backup.bundle --state-root /path/to/state
uv run morrow state --help
```

`doctor` is read-only and exits with code `0` only for healthy state, otherwise `2`. `cleanup` operates across the entire data root (all workspaces) and previews by default, returning `preview_digest`; `--apply` requires `--preview-digest DIGEST` and quarantines eligible unmanaged bytes rather than destroying them (bare `--apply` prints a fresh preview and exits `2` without moving files). `state verify-backup` verifies an explicit complete `.bundle` directory read-only without reading host config, credentials, `~/.morrow`, or opening any host database (supporting absolute and cwd-relative paths); passing `--state-root` restricts verification to that root's `backups/operational` layout without opening its database. Backup verification and restore use complete bundles, and restore writes into a new isolated target (explicitly pass a real parent directory without symlink ancestors—for example resolved `/private/tmp/...` on macOS—and preserve executable bits when extracting backup ZIPs that contain executable Skills). Credentials must be configured separately.

**Conversation recovery does not roll back project files.** Forking a conversation preserves history but does not reset your Git checkout. Unknown tool outcomes are reconciled from durable evidence, never assumed successful or automatically replayed.

## Architecture

```mermaid
flowchart TD
    CLI[Terminal / headless] --> APP[Application services]
    GUI[React Web GUI] --> API[Local Core API]
    ATTACH[CLI attach] --> API
    API --> APP
    APP --> LOOP[AgentLoop.run_task]
    APP --> WF[Workflow Scheduler]
    WF --> LOOP
    LOOP --> TOOLS[ToolExecutor + capability services]
    LOOP --> MODEL[Provider adapter]
    LOOP --> LOG[Session-owned ConversationLog]
    APP --> STATE[SQLite / YAML / Artifact services]
    LOG --> STATE
    TOOLS --> OS[Filesystem / Host / native sandbox / MCP]
```

Ordinary chat and Workflow leaves use the same agent loop. The scheduler coordinates the graph; it does not implement another model/tool loop. CLI and GUI call application services instead of writing business state independently. Run admission freezes the relevant model, tools, permissions, and context selections; recovery checks those persisted facts.

```text
src/morrow/
├── core/           # Domain models, contracts, ports, and rules
├── runtime/        # Agent loop, tool cycles, Session, ConversationLog
├── application/    # Tasks, workflows, recovery, context, learning, extensions
├── services/       # Workspace, file, search, mutation, process, sandbox capabilities
├── adapters/       # Provider SDK, SQLite, YAML, credentials, filesystem, MCP
├── interfaces/     # CLI, REPL, headless, attach
├── server/         # Core API, workspace registry, execution supervision
└── resources/      # Packaged runtime defaults
gui/                # React 19 + TypeScript + Vite; pnpm-managed
scripts/            # Release/build tooling
vendor/             # SDK functional patch, provenance, and third-party notices
```

The backend uses Python, Pydantic v2, Typer, Starlette/Uvicorn, and SQLite. The frontend uses React, TypeScript, React Flow, CodeMirror 6, and GFM Markdown rendering.

## Development and verification

CI uses Node 24 and pnpm 11.5.1. After a release build, use the paths and SHA-256 values in `dist/release-manifest.json` to select the matching wheel and sdist. Older builds may remain in `dist/`.

```bash
uv sync
pnpm --dir gui install --frozen-lockfile

# Backend: clean/CI offline tests skip local-only historical originals.
uv run pytest -m 'not live and not local_evidence'
# Full local offline check (requires gitignored historical originals and Mini Eval fixtures).
uv run pytest -m 'not live'
uv run ruff format --check .
uv run ruff check .
uv run python -m compileall -q src tests
uv run morrow --help

# Frontend: types, behavior, and production bundle budget.
pnpm --dir gui typecheck
pnpm --dir gui test
pnpm --dir gui build

git diff --check
```

Use fake SDK chunks and scripted Providers for deterministic tests. Live Provider/MCP tests require explicit authorization and compatible credentials; an offline test pass does not establish live-model quality or cross-platform sandbox support.


### Build a distributable package

Run the release script from a source checkout with GUI sources. The source distribution includes
the runtime source and a prebuilt GUI. To rebuild a wheel from the extracted archive,
run `uv build --wheel`. Rebuilding the frontend or running repository tests requires the checkout.

```bash
uv run python scripts/build_release.py
```

The release script installs frontend dependencies from the lockfile, builds the GUI with its size gate, then runs `uv build`. It checks both archive inventories before copying the new outputs to `dist/`: runtime sources, policy and GUI assets must be present; local state, development dependencies and test/evaluation helpers must be absent. The sdist uses an explicit runtime source whitelist and carries the prebuilt GUI; development tests and frontend sources remain in the repository. Use `--offline` only when all required build dependencies are cached. A bare `uv build` also requires the prebuilt GUI assets in `src/morrow/gui_static/`.

## Troubleshooting

| Symptom | Next step |
| --- | --- |
| GUI reports missing assets | Run `pnpm --dir gui install --frozen-lockfile` and `pnpm --dir gui build`. |
| Workspace is already owned by a writer | Use `morrow attach`, manage/relink it in the running Web GUI, or shut down the Core that owns it before running offline CLI commands such as `morrow workspace relink`. |
| Headless execution rejects a new path | Open and register that directory through the interactive CLI or GUI first. |
| CredentialStore unavailable or permissions rejected | In default `file` mode, verify `<state_root>/credentials.json` is a single-link regular file owned by you with POSIX mode `0600` (and keep state roots outside workspaces, or move overlapping paths). In explicit `keyring` mode, unlock or configure the OS keyring and check `MORROW_CREDENTIAL_STORE` or any Provider environment override. |
| A model cannot use tools or images | Check the adapter and exact model capabilities; endpoint compatibility alone is insufficient. |
| Auto Sandboxed cannot start | Check native backend support. Current support is macOS; unsupported environments fail closed. |
| A recovered task cannot continue | Read its recovery report and reconcile unknown side effects before resuming. |
| A Skill binding or Draft change has an unconfirmed result | Click **Retry original operation** to confirm the original submission before making another change. |
| A Workflow is unpublished or stale | Validate and publish a new revision, or refresh the current source/head before retrying. |

Use `uv run morrow <command> --help` for the current parameter contract.

## Current scope

Implemented: local coding tools, durable sessions and recovery, reviewable learning, Skills/MCP, Provider/Model management, versioned Workflows, and the Chat workbench with planning and execution controls.

Not currently delivered: an independent background daemon, scheduled automation, remote or multi-user Core hosting, automatic workspace/code rollback, Linux native sandbox support, and Full Access Auto. Real-provider behavior depends on your endpoint and has separate validation requirements.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the Git workflow, Conventional Commits, local validation, and release tagging.

For bug reports or feature requests, use the templates under `.github/ISSUE_TEMPLATE/` and remove credentials or private project data. Open pull requests with the [PR template](.github/pull_request_template.md), keep changes focused, run the relevant checks, and update both READMEs when public behavior changes.

## License

This repository does not currently include a `LICENSE` file or declared package license. No open-source license is asserted by this README; licensing terms remain to be specified by the maintainer.
