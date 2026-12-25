# Contributing to Morrow

Thank you for contributing to Morrow. This document is the single source of truth for Git workflow,
commit conventions, validation gates, and release tagging.

For repository-specific coding agent guardrails, see [AGENTS.md](AGENTS.md). For architecture and
documentation navigation, see [docs/README.md](docs/README.md).

## Pre-release compatibility policy

Morrow has not reached its first official release (`0.1.0`). Design for the current version only —
no legacy aliases, fallback readers, dual writes, or unreleased migrations. See
[Hard invariants](AGENTS.md#hard-invariants) for the full rule.

## Repository model

Morrow uses a **single unified `main` branch**:

- `main` on `origin` holds the complete source tree, tests, CI workflows, evaluation contracts,
  documentation, and full Git history.
- Slim user-facing distributions (runtime sdist whitelist and wheel with prebuilt GUI) are produced
  by [scripts/build_release.py](scripts/build_release.py) and published via GitHub Releases—never
  by stripping `main` into a divergent tree.
- Do not rewrite, squash away, or drop historical commits pinned by
  [evals/project_metrics/realtask/cases.json](evals/project_metrics/realtask/cases.json)
  (`base_commit` / `reference_commit`). CI checks these SHAs with `fetch-depth: 0`.

> **Transition note:** An earlier stripped release snapshot (`8fb29463`) still sits on
> `origin/main` while local `main` holds the full development history. Until the maintainer
> reconciles `origin/main`, do not rebase onto, merge, or pull `origin/main` blindly.

> **Maintainer note:** Once `main` is unified on `origin`, configure a GitHub Ruleset (or
> branch protection) on `main` requiring pull requests, green status checks from
> [project-offline.yml](.github/workflows/project-offline.yml) and
> [task-metrics-offline.yml](.github/workflows/task-metrics-offline.yml), linear history, and no
> force-pushes or branch deletion.

## Branches and worktrees

For external contributions, parallel work, or non-trivial changes, create a short-lived branch from
the latest `main`. For tiny solo local edits (such as a typo fix or small doc sync), committing
directly on local `main` after checking the diff is fine.

| Prefix | When to use |
| --- | --- |
| `feat/<name>` | New user-facing or runtime capability |
| `fix/<name>` | Bug fix |
| `refactor/<name>` | Behavior-preserving restructuring |
| `docs/<name>` | Documentation only |
| `test/<name>` | Tests or fixtures only |
| `chore/<name>` | Maintenance, CI, build, or release prep |

Other standard prefixes (for example, `perf/`, `ci/`, `build/`, or `hotfix/`) are also fine when
clearer.

Guidelines:

- Use lowercase kebab-case for `<name>` (for example, `feat/credential-keyring`).
- Keep branches short-lived and scoped to one logical change. Stack branches only when intentional
  and clearly noted in the PR description.
- If using `git worktree`, keep at most one worktree per active branch and place it outside the
  repository root.
- Do not leave detached dirty worktrees behind.

### Syncing and cleanup

- Never run `git push --force` on `main` or any published tag.
- After rebasing your own unshared topic branch, use `git push --force-with-lease`.
- After a branch is merged into `main`, verify no unmerged commits remain, then clean up:

  ```bash
  git fetch --prune
  git branch -d <branch>
  git worktree remove <worktree-path>   # only when clean; never force-remove dirty worktrees
  git worktree prune
  ```

## Pull requests and merging

### Default: GitHub PR flow

1. Push your topic branch and open a pull request against `main` using the
   [PR template](.github/pull_request_template.md).
2. Ensure required CI checks pass:
   - [Project offline gates](.github/workflows/project-offline.yml) (macOS offline suite, GUI
     checks, release-member build, and Linux Debian SQLite 3.40 compatibility smoke).
   - [Task metrics offline contracts](.github/workflows/task-metrics-offline.yml).
3. Merge via **Squash and merge** by default so `main` stays linear and clean (ensure the PR title
   follows Conventional Commits below).
4. Use **Rebase and merge** only when the PR intentionally contains clean, independently revertible
   atomic commits. Avoid unplanned merge commits.

### Local integration fallback

When iterating strictly offline without opening a PR yet (for example, local maintainer or coding
agent work without push authorization):

1. Rebase the topic branch onto the latest verified `main` (`git rebase main`).
2. Run the required local validation commands.
3. Merge with `git merge --ff-only <branch>`.
4. Push to `origin` only when explicitly authorized.

## Commit conventions

Follow [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/):

```text
<type>[optional scope][!]: <description>

[optional body]

[optional footer(s)]
```

Allowed types: `feat`, `fix`, `refactor`, `test`, `docs`, `perf`, `ci`, `build`, `style`, `chore`,
`revert`.

- Mark breaking changes with `!` (for example, `feat(storage)!: switch operational store to v58`)
  and/or a `BREAKING CHANGE:` footer.
- Use `chore(release): ...` for release preparation rather than ad-hoc `release:` or `merge(...):`
  prefixes.
- Keep commits small, coherent, and recoverable. Do not commit a known broken state as completed
  work.
- `wip:` commits are permitted only as temporary checkpoints on unpushed local branches; clean them
  up via `git rebase -i` or PR Squash merge before landing on `main`.

### Staging and safety hygiene

- Do not run `git add -A` or `git add .` blindly; inspect `git status` and `git diff --staged` so
  untracked local notes, plans, or private files are never committed.
- Never commit secrets, API keys, credentials, or private project data.
- Never bypass Git hooks with `--no-verify`.
- Never amend or rebase commits that have already been pushed to a shared branch.

## Local validation

Install dependencies first:

```bash
uv sync
pnpm --dir gui install --frozen-lockfile
```

Run the checks relevant to your changes (all checks below are offline by default):

```bash
# Backend (clean checkout / CI gate excludes gitignored local_evidence checks)
uv run pytest -m 'not live and not local_evidence'
# Full local offline suite (only when gitignored local inputs are seeded)
uv run pytest -m 'not live'

uv run ruff check .
uv run ruff format --check .
uv run python -m compileall -q src tests
uv run morrow --help

# Web GUI (types, tests, production build + bundle-size gate)
pnpm --dir gui typecheck
pnpm --dir gui test
pnpm --dir gui build

git diff --check
```

When documentation links or published files move, validate links from a clean `git archive` export:

```bash
export_dir=$(mktemp -d)
git archive HEAD | tar -x -C "$export_dir"
uv run python evals/computer_use/verify_public_evidence.py "$export_dir"
rm -rf "$export_dir"
```

Do not claim a check passed unless you ran it. Use fake SDK chunks or scripted Providers for tests;
do not assert timing with wall-clock sleeps. Live/real-provider checks require explicit
authorization and compatible credentials.

When public behavior changes, update both [README.md](README.md) and
[README.zh-CN.md](README.zh-CN.md).

## Tagging and releases

- **Product release tags:** use annotated [SemVer](https://semver.org/) tags matching
  `pyproject.toml`:

  ```bash
  git tag -a v0.1.0 -m "Release v0.1.0"
  ```

  Before `1.0.0`, use `0.MINOR.PATCH`. Never move, overwrite, or delete a published release tag.
- **Release artifacts:** build with `uv run python scripts/build_release.py`, verify the matching wheel
  and sdist paths and SHA-256 checksums in `dist/release-manifest.json`, and attach them to the
  GitHub Release for the tag.
- **Non-release tags:** keep separate namespaces so they are never confused with product releases:
  - Patched vendor SDK builds: `cua-driver-morrow-v<version>`
  - Historical snapshots: `archive/<topic>-YYYY-MM-DD`

## Reporting issues

Use the issue templates under `.github/ISSUE_TEMPLATE/`. For bug reports, include the revision,
Python and Node/pnpm versions, OS, permission mode, minimal reproduction steps, and expected versus
actual behavior. Strip credentials and private project data before posting.
