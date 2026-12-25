## Summary

<!-- Describe what changed and why. Keep PRs focused on one logical change. -->

## Related issue / plan

<!-- e.g. Fixes #123, or N/A -->

## Change type

- [ ] `feat`: new capability
- [ ] `fix`: bug fix
- [ ] `refactor`: behavior-preserving restructure
- [ ] `test`: tests or fixtures only
- [ ] `docs`: documentation only
- [ ] `perf` / `ci` / `build` / `style` / `chore` / `revert`
- [ ] Breaking change (`!` in title and/or `BREAKING CHANGE:` note below)

## Verification

Check only commands actually run (or note why a check does not apply):

- [ ] `uv run pytest -m 'not live and not local_evidence'` (or targeted test files for minor edits)
- [ ] `uv run ruff check .` and `uv run ruff format --check .`
- [ ] `uv run ruff check --isolated --select C901 --config 'lint.mccabe.max-complexity=25' ...` (when touching files in the CI Workflow complexity step)
- [ ] `uv run python -m compileall -q src tests` and `uv run morrow --help`
- [ ] `pnpm --dir gui typecheck`, `pnpm --dir gui test`, `pnpm --dir gui build` (when `gui/` changes)
- [ ] `git diff --check`
- [ ] Public docs link check via `evals/computer_use/verify_public_evidence.py` (when moving/renaming docs)

## Checklist

- [ ] Both `README.md` and `README.zh-CN.md` updated if public behavior changed
- [ ] No secrets, credentials, private data, or unintended local files included
- [ ] Pre-release policy respected (no legacy aliases/fallbacks/unreleased migrations added)
- [ ] No pinned RealTask commit SHAs rewritten or removed
- [ ] PR title follows Conventional Commits (`<type>[scope][!]: <description>`)
