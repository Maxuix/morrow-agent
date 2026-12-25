# Workflow routing evaluation

Run the current single-sided `workflow-c-scripted-v1` matrix from the repository root.

```bash
uv run python evals/workflow-routing/current.py --scripted-output /tmp/morrow-current-v1.jsonl
uv run python evals/workflow-routing/current.py --score /tmp/morrow-current-v1.jsonl
```

The first command requires a new output path. Each case uses an isolated temporary workspace,
the real Core, ASGI and SQLite, and a scripted Provider. The JSONL contains a manifest and
one result per attempted case. Either command exits nonzero when the matrix is blocked.
The summary reports correct cases over evaluable cases, coverage and correct cases over
judged cases. Missing and review outcomes remain in the evaluable denominator. Neither
command needs a Provider credential. Results describe protocol and scoring behavior under
scripted inputs. Provider token usage is unavailable in this mode.

[The frozen mapping](current-v1.json) references each original case ID. The hash-locked
[holdout](holdout.json) supplies the original utterances, histories and setup. The current
entry is ordinary or tagged `/interactions`. Published starts, draft starts and run
control produce pending cards. Draft authoring changes draft state directly and must
leave execution unchanged. The harness's explicit confirmation applies only when seeding
pre-existing runs. The trial itself leaves real drivers enabled and observes state before
confirmation. Clarification review recognizes only the exact scripted answers and records
their observed class and target without writing answer text. The additional
[write-intent cases](write-intent.json) run as separate integration tests.

## Current scoring calibration

The scorer counts a chat route as correct only when the observed answer matches the declared
`reply` or `clarify` action and no workflow action occurred. Target coverage is based on
evaluable cases with a declared non-null target, including missing or unjudged results.
Only matching target evidence earns target credit. A duplicate case blocks the report and loses
route and target credit. Its observed errors and effects still contribute to the per-row counts.

Replaying the original B11 scripted JSONL from `b2aa217e` yields the following comparison.

| Metric | Original B11 scorer | Calibrated scorer |
| --- | ---: | ---: |
| Passed / evaluable | 43/43 | 43/43 |
| First route correct | 43/43 | 43/43 |
| Correct target / target cases | 26/26 | 17/17 |
| Clarifications | 9 | 9 |

The old denominator included eight clarifications and `draft-01`, all without a declared target.
It could also omit
`edit-03` if the recorded answer was a reply. The calibrated denominator includes `edit-03`
regardless of the answer and stays at 17 on the frozen matrix. Use the same scorer for comparisons
of target accuracy.

Rescoring ignores blank lines and checks all six file digests in the manifest. The holdout and
mapping must match the current frozen fixtures. For script digests that differ from the checkout,
verification uses the manifest's source commit, so that Git history must be available locally.
Malformed evidence exits with a usage error. Valid evidence with a blocked result still produces
a score report and exits with status 1.

Historical paired results retain the existing replay command and scoring semantics.

```bash
uv run python evals/workflow-routing/run.py --score /path/to/historical.jsonl
```

The historical harness still guards its paired execution entry on current Core.
