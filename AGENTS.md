# Morrow

Local workspace-scoped coding agent: Python 3.12+ / `uv` / Pydantic v2 backend in `src/morrow/`,
Vite + React + TS GUI in `gui/`, backend tests in `tests/`.

Source of truth: **user request > current code & executed checks > docs**. When docs disagree with
code, fix the drift in the same change. Beyond the rules below, choose exploration, decomposition,
parallelism, and test scope yourself.

## Hard invariants

- **Pre-1.0, current version only.** Breaking changes are expected. Replace obsolete paths and
  update callers, tests, fixtures, and docs together; do not add legacy aliases, fallback readers,
  dual writes, or unreleased-version migrations. Reject unsupported data clearly and leave it
  intact (preserve recovery, backups, and safety checks for the current version).
- **Ownership.** Session-owned `ConversationLog` is the only chat-history writer. Ordinary chat
  runs on `AgentLoop.run_task()` (`run_turn()` only delegates). The remaining ownership rules
  (side-effect intents, immutable versions, permissions, credentials) are in
  [ARCHITECTURE.md](docs/ARCHITECTURE.md#必须维护的所有权).
- **Operational-store DDL.** Keep state/kind columns plain `TEXT` (no `IN (...)` CHECK constraints,
  validation triggers, or speculative tables); validate enums in Pydantic/Journal, store payloads
  in `*_json`, and keep Doctor as the read-only audit.
- **Secrets & hygiene.** Never write credentials, raw SDK objects, or unhandled tracebacks into
  YAML, logs, events, model context, or terminal output.
- **Roadmap boundary.** Do not enable Stage 9 background automation or later stages without
  explicit user direction.
- **External cost.** Offline is the default (`pyproject.toml` adds `-m 'not live'`). Do not run
  `live` / real-Provider tests or paid benchmarks without explicit user request, scope, and
  compatible credentials.

## Verification

Iterate with targeted checks. Before reporting done, run the rows matching what you touched and
state what ran and what did not; never claim an unrun check passed.

| Touched | Run |
| --- | --- |
| Python | `uv run pytest -q <targets>` · `uv run ruff check .` · `uv run ruff format --check .` |
| Shared contracts or broad backend | CI gate `uv run pytest -q -m 'not live and not local_evidence'` · `uv run python -m compileall -q src tests` · `uv run morrow --help` |
| Files in the CI "Workflow complexity" step | That step's `ruff check --select C901` command ([project-offline.yml](.github/workflows/project-offline.yml)) |
| `gui/` | `pnpm --dir gui typecheck && pnpm --dir gui test && pnpm --dir gui build` (bundle-budget gate) |
| Docs links or published file moves | `verify_public_evidence.py` on a `git archive` export ([CONTRIBUTING.md](CONTRIBUTING.md#local-validation)) |
| Always | `git diff --check` |

Tests use scripted Providers / fake SDK chunks; do not assert timing with wall-clock sleeps.
`local_evidence` tests need gitignored local inputs ([details](docs/README.md#验证入口)).

## Git guardrails

Workflow, PR/CI gates, Conventional Commits, and release tags: [CONTRIBUTING.md](CONTRIBUTING.md).

- Local commits for verified, scoped changes are allowed (Conventional Commits; do not commit a
  known broken state). Push only with explicit user approval for the current task (never infer
  from remote/prior push).
- `origin/main` is a stale stripped snapshot that diverges from local `main`; never pull, rebase
  onto, or merge it until the maintainer reconciles it (CONTRIBUTING transition note).
- Stage selectively (`git status` / `git diff --staged`); never blind `git add -A` or `git add .`.
- Never `--no-verify`, force-push `main` or published tags, rewrite pushed shared history, or
  rewrite/drop commits pinned by `evals/project_metrics/realtask/cases.json`.
- Before removing a branch or worktree, confirm no unmerged commits remain (`git branch -d`;
  never force-remove a dirty worktree).

## When you change…

| Change | Also |
| --- | --- |
| Ownership, interfaces, or contracts | Update [ARCHITECTURE.md](docs/ARCHITECTURE.md) and the matching `docs/architecture/` topic or module page |
| Stage status or release boundary | Update [ROADMAP.md](docs/ROADMAP.md) |
| Operational-store schema | Follow [state.md](docs/architecture/state.md#operational-store) |
| Public CLI / GUI / behavior | Update both [README.md](README.md) and [README.zh-CN.md](README.zh-CN.md) |
| New file under `docs/` (outside `docs/architecture/`), `scripts/`, `evals/`, or a nested `AGENTS*.md` | Ignored by default: check `git check-ignore -v <path>` and add a `.gitignore` allowlist entry if it should be published |
| Packaging / release artifacts | `uv run python scripts/build_release.py`; select files via `dist/release-manifest.json` ([CONTRIBUTING.md](CONTRIBUTING.md#tagging-and-releases)) |

## Where to look

- Architecture and ownership: [ARCHITECTURE.md](docs/ARCHITECTURE.md); feature → code → tests:
  [module map](docs/architecture/modules/README.md); full index: [docs/README.md](docs/README.md).
- Accepted residual risks and product scope: [MAINTENANCE.md](docs/MAINTENANCE.md) ·
  [ROADMAP.md](docs/ROADMAP.md).

## Local plans

`.agent/` is gitignored local state. Use `.agent/PLAN.md` only when a multi-session plan is active
or requested (one file: goal/scope, checklist, decisions, verification); archive it under
`.agent/archive/` when done. Do not touch `.agent/` for Q&A, reviews, or ad-hoc edits. Harness
customizations (skills, rules) belong in `.agents/` (locally excluded), not `.agent/`.
