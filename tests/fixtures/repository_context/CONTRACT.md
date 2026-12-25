# Repository context contract v1 — frozen by M0

Date: 2026-11-14 (Asia/Shanghai). Baseline: `fe2d32a2e38cbef1bcf6348a7eae0ed82ecace07`.
This is the implementation/acceptance contract for M1–M7, not the current runtime API.
Proposed type and diagnostic names below are reserved by this specification; M0 adds no
production types, schema migration, tools, dependencies or model requests.

## 1. Ownership and scope

Application owns task scope and projection selection. Session-owned ConversationLog remains
the only chat-history writer. AgentLoop.run_task remains the ordinary execution path; the
ToolExecutor/ToolCycle path retains permission, approval, cancellation and recovery ownership.
Rules, Memory, Skills, retrieved data and summaries grant no authority. Stage 9 remains closed.

Scope identity is `(workspace identity, run identity, logical relative target path, kind)`.
Kind is existing file, directory, new file, or unknown; origin is explicit validated user
path or trusted structured tool/OperationIntent; record discovery ordinal. Free prose is
only a candidate until validated. Do not change process cwd or infer trustworthy paths from
arbitrary tool output. A new file uses its safe parent chain; rename includes both endpoints;
patch includes every affected path. No enumerating all descendant rules for a repository-wide
find/grep. Only bounded returned code snippets activate their scopes.

## 2. Rule selection and boundary

For each target, walk from authorized workspace root to the target's parent (or the directory
itself for a directory target). At each directory choose the first loadable candidate in
`AGENTS.override.md`, `AGENTS.md`, `CLAUDE.md` order. Empty UTF-8 content is loadable and stops
fallback. Preserve v1 strict UTF-8/control-text checking and NFC normalization. Invalid,
unreadable, nonregular or oversized candidates produce a diagnostic and permit fallback;
no candidates means no rule, not an error. Candidates present but all unusable leave that
scope incomplete. A valid fallback completes that scope but retains skip diagnostics.

Use WorkspacePathResolver's path validation/component walk, not bare Path.resolve or a new
containment algorithm. Ordinary final file symlinks may read only inside the workspace;
directory symlinks, loops, escaping links and mutation-through-symlink remain rejected by
the existing file policy. Rule-file reads receive the same confinement. When content is
aliased within the workspace, compute applicability from the logical accessed path; record
the canonical source identity as well. Do not add the canonical file's unrelated ancestor
rules. Distinct files with equal bytes remain distinct sources; aliases may share a body
cache but must retain every logical `(path, scope, target)` binding and digest reference.

Explicit target ancestors are checked even if gitignored; gitignore only prunes broad
scans/indexing. Existing protected-path and workspace policies still apply. No shell,
imports, Markdown includes or arbitrary configuration execution in the rule loader.

Render unique logical sources by `(scope depth, relative path)`; root depth is zero. This
matches core.prompt's existing evidence ordering, including across sibling branches.
Common ancestors occur once with all target bindings. Deeper rules refine only their own
scope. Report same-directory precedence deterministically; overlapping Markdown is labelled
"semantic conflicts not audited". Never claim to resolve arbitrary prose contradictions.

Hard limits: 32 logical references, 16,384 raw bytes per candidate before decode and 16,384
NFC UTF-8 bytes per accepted body, 65,536 normalized bytes total. Retaining multiple logical
bindings must not bypass those limits even when bodies share a cache. Enforce at Resolver
selection; do not depend solely on PromptProfileEvidence/PromptAssembler rejecting overflow.
Optional retrieval yields budget first. Rules are never silently truncated. A partial result
names all affected target scopes; reads may proceed with partial coverage, while related
structured writes remain unexecuted. Retry only on actual new context; deterministic missing
or overflowing context terminates with the specific diagnostic instead of an infinite loop.
Test zero/custom limits, exact limits and limit+1. Byte budgets and final model-token/request
budgets remain separate. The rule soft target is ~4k estimated tokens; optional map 2k/4k max.

Reserved diagnostic vocabulary: `outside_workspace`, `invalid_path`, `symlink_not_allowed`
reuse existing file errors; selection adds `candidate_unreadable`, `candidate_not_regular`,
`candidate_invalid_utf8`, `candidate_control_text`, `candidate_too_large`,
`candidate_lower_priority`, `source_count_exceeded`, `total_bytes_exceeded`.
Every diagnostic includes relative path, scope, affected targets and whether a valid fallback
completed the scope. Never persist raw exception tracebacks or unavailable external content.

## 3. Requests, revisions and edit-before-refresh

Resolver v2 is explicit for new scoped runs. `resolve_for_paths` yields ordered bodies/refs,
selection digest, target bindings and structured diagnostics. Continue canonical existing
metadata and selection SHA-256 algorithms for source refs; do not redefine v1 digests.
`source_id` remains the basename and `(path, scope)` distinguishes nested occurrences.
The rule's `content_sha256` hashes NFC UTF-8 body bytes, exactly as v1; it is not the raw-disk
code-file hash. Historical display re-reads with the recorded normalization/version before
comparing. Code locations hash raw file bytes. Hash domain is explicit, not guessed.

ContextRevision is per run, starting at 1. Record previous revision digest, ordered selection
digest, bindings/coverage and reason (`initial`, `path_activation`, `source_changed`,
`source_deleted`, `source_added`, `resume`). Its digest hashes canonical JSON of those fields,
excluding its own digest, request ID and wall-clock time. Request IDs reference the revision;
an unchanged prompt selection can be reused by multiple requests. Changed active source
versions or applicability/coverage create a new revision; no global/session permanent
loaded-path set may substitute for it. Revalidate active chains before each Provider request.
Memory/Skill frozen selection does not change with scope. AdmissionSnapshot is immutable.

Batch preflight collects every trustworthy read/write target before any mutation handler.
If a proposed write needs new/changed rules that the proposing model request did not see,
return `context_refresh_required` with executed=false, close all calls under the existing
tool protocol and project the rules into the next Provider request. Do not auto-replay that
write. A newly generated call may execute only if the relevant scopes are complete/current.
This is not approval. Additional requests consume normal budgets. Cancellation, exhaustion
and crash do not permit replay of unknown side effects. Parallel reads deduplicate within
the run; no leakage across Sessions, AgentRuns or Workflow leaves.

Coverage is complete only for declared supported structured paths, partial for known failed
scopes, unknown for shell/MCP undeclared accesses. Structured cwd is a hint; even a known cwd
does not make arbitrary shell path coverage complete. Unknown entries are never included in
the denominator for the promised 100% structured edit coverage; report their count separately.

## 4. Storage decision and single source of truth

M0 inspected ModelRequestObservation, SqliteObservabilityJournal._REQUEST_COLUMNS, schema
52's agent_run_model_requests and compaction codec. Existing JSON columns cover specialized
prompt profile, outcome, usage and timing facts, not arbitrary actual ContextPack sources.
No equivalent manifest extension exists. Keep the proposed nullable `context_manifest_json`
on the existing request row; do not create another request/context-history table.

Rules' canonical refs remain solely in `prompt_evidence_json`. Manifest rule entries refer
to that request's source-ref digest and add inclusion status/reason/target bindings rather
than store a second independently editable ref/body. Validate selection digest and all ref
links against prompt evidence at admission. Other source metadata lives in the manifest.
No full prompt, rule bodies or unprocessed tool output is persisted here.

Sequencing refinement from this audit: M2 needs durable revision lineage for correct resume,
so introduce the minimal nullable manifest column/model in M2 alongside request evidence.
M3 expands it to all final ContextPack sources and exposes it. This avoids a temporary
lineage field in frozen admission/prompt evidence and a later second migration/copy. One
authoritative manifest per request; M0 makes no schema change or speculative version bump.
Use Pydantic to validate JSON; new state/kind columns, if needed, are plain TEXT with no
enum IN CHECK/validation triggers. Doctor remains the read-only legality audit.

Manifest v1 minimally contains schema_version, request/run identity, ContextRevision,
selection_digest, sources[], estimated occupancy+estimator, compaction boundary, coverage,
omitted_count. Sources distinguish rule refs, file line ranges, bounded grep snippets,
syntactic signatures, frozen Knowledge revision, Skill version and checkpoint/evidence IDs.
Dedup key is identity+version+range+semantic kind. States are discovered, included, omitted,
summarized, stale, unavailable. Only final admitted ContextPack can establish included.
Being found, indexed, previously read or on disk is insufficient. Range uses one-based
inclusive lines; shell output may have no trustworthy range. A compacted file may be
summarized and cannot claim original full text. Inspector/CLI consume the same saved facts.

Freeze bounded manifest defaults before M2: at most 256 entries, canonical JSON <=64 KiB,
<=512 chars per relative path, <=512 chars per readable reason, nonnegative omitted_count.
Exceeding optional entries records omissions/counts, not unbounded arrays. Failing to retain
mandatory rule refs/coverage prevents admitting a write-capable request with a false complete
manifest. These are metadata limits, not a new provider billing/token estimate.

## 5. Legacy and recovery

Read old no-project-evidence, resolver v1, and missing-manifest requests as legacy/not_recorded.
Do not infer historical sources from current files or rewrite old digests. Preserve strict
fresh admission and profile/provenance/hash validation. Resume scans current active chains
and creates new lineage explicitly linked to prior evidence; do not pair new bodies with old
refs and do not fix drift by removing verify_projection. Historical bodies are not stored:
display current body only if the version/hash matches, else historical_body_unavailable.

Compaction pi_compaction/v2 and its summary digest keep their exact old decoding path.
M4 evidence uses a distinct versioned codec/method; adding defaults must not change v2 hash
recomputation. The model's summary is not verified evidence. Application derives user IDs,
tool/result/artifact IDs, tested file hashes, active rule refs, pending items and unknown
shell accesses. A generic command exit 0 is not a test result. Three compactions and restart
retain original anchors rather than recursively summarizing only the previous prose.
Changed tested files mark facts stale; historical successful results remain intact.

## 6. Golden corpus, scoring and performance protocol

M0 reserves the three M5 read-only tool names below; none is registered yet. Each uses the
existing tool authorization/output-budget path, default limit 20 with maximum 100. Paths
are workspace-relative and validated by the existing resolver. The public location format
uses one-based inclusive lines and, when present, one-based Unicode code-point columns;
an LSP adapter converts zero-based UTF-16 positions rather than passing them through.

| Tool | Required input | Optional input | Required result facts |
| --- | --- | --- | --- |
| `code_symbols` | query | path, kind, limit | definition/signature, location, raw file hash, parser/query version |
| `code_references` | path and either symbol or position | limit | candidate locations, target identity, engine, precision, complete, truncated/unresolved counts |
| `code_related_tests` | path | symbol, limit | candidate test location, file hash, ranked match reason |

Symbol names alone are not globally unique; reference queries need the defining file/position.
The default backend's precision is syntactic/heuristic. M6 may return resolved only with a
configured compatible semantic backend, and still reports its completeness limitations.
Candidate test priority is explicit mapping > import/reference > conventional naming > lexical;
neither reading config as data nor indexing can import/execute the analyzed project. Missing
parsers or semantic servers preserve existing find/grep/read as a usable fallback.

`freeze.json` seals 24 tasks: 12 development, 12 reserved holdout, stratified 2x6 per split.
The corpus schema and action-boundary semantics are in README.md. Tests validate input
integrity and baseline gaps only; no M1–M6 behavior is accepted in M0. Future stages implement
adapters that exercise real services/Scripted Providers and compare captured outputs; do not
build a second selection/indexing engine as the golden oracle. Query coordinates and file
hashes must be checked against the current materialized bytes.

Contract selection/edit visibility/provenance/continuity targets are 100% over supported
cases, with partial/unknown explicitly listed. Definitions use per-query Hit@5 >=95%; related
tests >=90%; each partition currently has 6 and 4 queries respectively, so all must pass.
Optional M6 precision >=95% and report recall/unresolved counts against nine reference
locations per partition, grouped by target_path and call/import/reexport relation. LSP
declaration exclusion is explicit and cannot silently change the denominator. Missing LSP
is unavailable, not zero references. Syntactic/heuristic results never count as resolved.
Do not claim real-task success, lower tokens or lower cost from this synthetic corpus.

Hardware baseline: Apple M4, arm64, 16 GiB RAM, macOS; M0 interpreter Python 3.13.0.
Record OS/build and tool versions with every performance result; production minimum remains
Python 3.12. Fixed performance.json creates exactly 2,500 each Python/JS/TS/TSX source files
in deterministic language/index order. Generation is outside timing. No model/network calls.
Query sequence has 20 fixed positions, 10 warmups, 100 measured queries, per-language and
aggregate nearest-rank p95 (ceil(0.95*n)); hot target <200ms. Single-file changes alternate
same-length bodies at the fixed Python path for 100 update+validated-query samples, p95
<300ms. Invalidate before each measured update; stale same-mtime/size is a correctness case.
Cold indexing: five fresh processes, report every duration, total files/bytes, median and
peak RSS (Darwin ru_maxrss bytes, baseline and delta). Do not call this cold disk-cache I/O;
no OS cache dropping. Ordinary first request must remain able to use existing lexical tools
without waiting for indexing. No unit test uses sleeps or asserts latency. M0 validates
generation/queries and freezes targets, but measures no query engine that does not yet exist.

At M7 separately report extra model turns, input/output tokens, elapsed latency and currency
cost availability, without substituting estimator values for supplier usage. Any 72-trial
real-model comparison requires explicit current-task authorization and compatible credentials.
