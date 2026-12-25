# Repository context M0 acceptance corpus

Frozen on 2026-11-14 (Asia/Shanghai), against main `fe2d32a2`.
This directory contains acceptance **inputs and expected results**, not an implementation of
scoped rules, an index, a Provider runner, or a report that those capabilities already work.
The full contract is [CONTRACT.md](CONTRACT.md).

| File | Purpose |
| --- | --- |
| `repository.json` | Exact UTF-8 bodies for 41 workspace files, two outside sentinels and five relative symlinks |
| `development.json` | D01–D12: development tasks and golden sources, target bindings, positions and checkpoints |
| `holdout.json` | H01–H12: separate task identities, package/component paths and goldens, reserved for acceptance |
| `performance.json` | Deterministic 10,000-source-file generator specification and measurement protocol |
| `freeze.json` | SHA-256 of each input file and each workspace body; partition policy |
| `../repository_context.py` | Test-only materializer, typed scenario reader and freeze verification |

Each partition has two scenarios in each of six strata: selection, boundary, runtime,
provenance, retrieval and continuity. A scenario may exercise several related variants;
variants are not counted as additional tasks. All 16 mandatory rows of the execution plan
are represented. M0 validates the data; M1–M7 validate product behavior against these inputs.

The ordinary reader `scenarios()` returns development only. `include_holdout=True` is required
to read the other partition. M0's integrity tests inspect both partitions for byte identity,
balance, valid scopes and real locations; they do not run a candidate against holdout answers.
The author necessarily knows the synthetic corpus: this is a reserved regression partition,
not a claim of blind evaluation or independent real-world effectiveness. Do not use H cases
for implementation tuning. If a holdout failure is used for debugging, retain that result,
retire/version the affected holdout and freeze a fresh partition before a fresh effectiveness claim.
The 12+12 synthetic specifications do not themselves authorize the 72 real-model trials.

`expected_rules` is the complete, unconstrained target-chain golden for the scenario's base
fixture. It is not a claim that all those bodies fit a deliberately reduced budget or appear
in every intermediate request. `bindings` records each rule's logical applicability;
`checkpoints` overrides the base at specific one-based action boundaries, and `invariants`
specifies the remaining obligations. `setup` describes pre-task fixture changes; `actions`
are a protocol specification to be driven through the real application in later stages,
not a second simulated AgentLoop. `candidate_rules`/`rules_for_next_request` are distinct from
admitted `rules`. Rule/body mutations create variants from a fresh base, not cumulative edits.

Locations use one-based lines and exact source-line text. Definition queries identify path
and symbol together, so the two `calculate` definitions are distinct. Reference goldens add
`target_path` and `reference_kind` (call/import/reexport). Related-test results name the test
definition or test statement, not a coverage guarantee. Each partition has six definition
queries across Python, TS, TSX and JS, four related-test queries, and nine reference positions
for two disambiguated definition targets. Score query groups separately: never pool multiple
queries into one Hit@5 success. At this small size the >=95% definition and >=90% test targets
both require every query in a partition to pass; do not round thresholds down.

Materialization is under pytest's temporary directory; the outside sentinels are siblings
created for the test and contain no user data. No recursive copy of the actual repository,
project import/execution, network access or model calls is needed.

```bash
uv run pytest -q tests/test_repository_context_baseline.py tests/test_repository_context_fixtures.py
```

The original M0 baseline characterized v1 gaps: recovery mixed old evidence with new bodies,
count/total budgets were deferred, and a root rule file symlink could escape. M1 replaces the
budget and external-symlink characterizations with correct-behavior regressions. M2 also
replaces changed-body recovery drift with verified new evidence and a previous-reference link.
A passing defect characterization is
**not** successful future-feature acceptance; do not retain an expectation of a defect as a
permanent compatibility requirement. M1's development tests run static parts of D01–D03 plus
boundary/variant tests; the separately invoked `tests/accept_repository_context_m1.py` reserves
the static M1 portions of H01–H05 for final acceptance, not normal development runs.
`tests/accept_repository_context_m2.py` explicitly checks M2 portions of H01/H02/H04/H05/H12,
including captured Provider request bodies against their rule hashes. It does not accept the
future M3 full-source/GUI or M4 verified-compaction-evidence checkpoints.

Do not regenerate `freeze.json` to hide a failed check. Before candidate development a corpus
correction requires a reviewed new corpus version and a recorded reason, with the old seal
retained in Git. `read_frozen()` only verifies; it never reseals.
