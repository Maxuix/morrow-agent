"""Run-local project scopes, request revisions and edit-before-refresh coordination."""

from __future__ import annotations

import inspect
import os
import re
from pathlib import Path, PurePosixPath

from morrow.application.project_instructions import (
    ProjectInstructionError,
    render_project_instruction_block,
)
from morrow.core.capabilities import OperationKind, ToolCallContext
from morrow.core.context_manifest import (
    ContextManifest,
    ContextRevision,
    RuleManifestSource,
    ScopedContextState,
    ScopedTarget,
    snapshot_prompt_evidence,
)
from morrow.core.context_sources import ToolContextRecord
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.core.project_context import InstructionTarget
from morrow.runtime.tools import ToolErrorCode, ToolExecutionError
from morrow.services.files import LocalFileError

_TOKENS = re.compile(
    r"`([^`\n]+)`|\"([^\"\n]+)\"|'([^'\n]+)'|([^\s`'\"<>(){}\[\],，。；：:!?！？]+)"
)
_DYNAMIC_ROUTE = re.compile(r"\[(?:\[(?:\.\.\.)?[\w-]+\]|(?:\.\.\.)?[\w-]+)\]/")
_STRUCTURED_VALUE = re.compile(r"(?:-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null)\s*[,\]}]")
_SUFFIXES = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".md",
    ".toml",
    ".json",
    ".yaml",
    ".yml",
    ".txt",
    ".rs",
    ".go",
    ".c",
    ".cpp",
    ".h",
    ".java",
}


def _path_prose(text: str) -> str:
    """Exclude fenced examples and structured literals from prose path discovery.

    One linear pass, without executing or recursively decoding project/user data.
    Explicit structured tool targets are collected separately before editing.
    """
    lines, fence = [], None
    for line in text.splitlines(keepends=True):
        marker = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if fence is not None:
            if (
                marker
                and not line[: marker.start()].strip()
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
            ):
                fence = None
            lines.append(" " * len(line))
        elif marker and not (marker[1][0] == "`" and "`" in line[marker.end() :]):
            fence = marker[1]
            lines.append(line[: marker.start()] + " " * (len(line) - marker.start()))
        else:
            lines.append(line)
    prose = "".join(lines)
    result, stack, quote, escaped = [], [], None, False
    literal_start = None
    for index, char in enumerate(prose):
        if stack:
            result.append(" ")
            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
            elif char in "\"'":
                quote = char
            elif char in "[{":
                stack.append(char)
            elif char in "]}" and stack[-1] == ("[" if char == "]" else "{"):
                stack.pop()
            continue
        if char in "[{":
            # Whitespace belongs to this opener, so lookahead remains linear
            # without a fixed window or a language-dependent prefix boundary.
            start = index + 1
            while start < len(prose) and prose[start].isspace():
                start += 1
            next_char = prose[start : start + 1]
            route = char == "[" and (
                (index > 0 and prose[index - 1] in "/[") or _DYNAMIC_ROUTE.match(prose, index)
            )
            starts_value = next_char and (
                next_char in "\"'[{]}" or _STRUCTURED_VALUE.match(prose, start)
            )
            if not route and starts_value:
                stack.append(char)
                literal_start = index
                result.append(" ")
                continue
        result.append(char)
    if stack and literal_start is not None:
        # A stray prose bracket must not hide every later paragraph. Only
        # complete structured literals have enough evidence to mask paths.
        result[literal_start:] = prose[literal_start:]
    return "".join(result)


def explicit_targets(resolver, text: str) -> tuple[InstructionTarget, ...]:
    """Prose supplies candidates only; lexical and physical workspace checks still apply."""
    if not resolver.live_allowed():
        return ()
    selected = {}
    for match in _TOKENS.finditer(_path_prose(text)):
        quoted = next((value for value in match.groups()[:3] if value is not None), None)
        value = (quoted if quoted is not None else match.group(4).rstrip(".")).rstrip("/")
        if not value or "://" in value:
            continue
        try:
            candidate = Path(value).expanduser()
            candidate = candidate if candidate.is_absolute() else resolver.root / candidate
            value = Path(os.path.abspath(candidate)).relative_to(resolver.root).as_posix()
            target = InstructionTarget(path=value)
        except (ValueError, OSError, RuntimeError):
            continue
        try:
            existing = resolver.paths.resolve_existing(value)
        except (LocalFileError, RuntimeError):
            existing = None
        if existing is None and PurePosixPath(value).suffix not in _SUFFIXES:
            # Bare slash-delimited data (dates, MIME types, business IDs) is
            # weak evidence. Inline code or ./ spelling is explicit enough for
            # new extensionless paths; tools remain the authority for writes.
            if re.fullmatch(r"\d{1,4}(?:/\d{1,4}){1,2}", value) or not (
                "/" in value and (match.group(1) is not None or match.group(0).startswith("./"))
            ):
                continue
        if existing is None:
            try:
                resolver.paths.resolve_mutation(value)
            except (LocalFileError, RuntimeError):
                continue
        selected[value] = target
        if len(selected) > 128:
            # Natural language is only a hint. Discard an ambiguous oversized
            # set instead of refusing chat or arbitrarily choosing 128 paths.
            return ()
    return tuple(selected[path] for path in sorted(selected))


def initial_state(session, assembler, run_id: str) -> ScopedContextState | None:
    baseline = session.run_context_projection
    projection = (
        baseline.prompt_projection if baseline is not None else session.pending_prompt_projection
    )
    if projection is None or projection.evidence.project_instruction_resolver_version is None:
        return None
    anchor = (
        snapshot_prompt_evidence(baseline.snapshot) if baseline is not None else projection.evidence
    )
    restored = baseline.context_manifest if baseline is not None else None
    targets = (
        restored.revision.targets
        if restored is not None
        else tuple(
            ScopedTarget(path=target.path, kind=target.kind, origin="explicit", ordinal=index)
            for index, target in enumerate(projection.project_instruction_targets)
        )
    )
    targets = tuple(
        _active_targets(targets, projection.project_instruction_targets, "recovery").values()
    )
    if not targets:
        targets = (ScopedTarget(path=".", kind="directory", origin="explicit", ordinal=0),)
    if len(targets) > 128:
        raise ProjectInstructionError("scope_budget_exceeded")
    seed = revision_values(
        run_id,
        anchor,
        projection,
        targets,
        unknown=baseline.project_unknown_access_count if baseline is not None else 0,
        parent_digest=restored.revision.digest
        if restored is not None and restored.agent_run_id != run_id
        else restored.revision.parent_run_digest
        if restored is not None
        else None,
    )
    revision = ContextRevision.create(number=1, previous_digest=None, reason="initial", **seed)
    return ScopedContextState(
        agent_run_id=run_id,
        admission_evidence=anchor,
        projection=projection,
        revision=revision,
        last_admitted=restored.revision
        if restored is not None and restored.agent_run_id == run_id
        else None,
        advertised_evidence=None,
        force_resume=restored is not None,
        scope_error=baseline.project_scope_error if baseline is not None else False,
    )


def revision_values(run_id, anchor, projection, targets, *, unknown, parent_digest=None):
    notes = projection.project_instruction_diagnostics
    blocking = [note for note in notes if not note.scope_complete]
    optional = [note for note in notes if note.scope_complete]
    if len(blocking) > 128:
        raise ProjectInstructionError("scope_budget_exceeded")
    diagnostics = tuple((blocking + optional)[:128])
    return dict(
        agent_run_id=run_id,
        parent_run_digest=parent_digest,
        admission_digest=sha256_digest(canonical_json_bytes(anchor.model_dump(mode="json"))),
        selection_digest=projection.evidence.project_instruction_selection_digest,
        targets=tuple(targets),
        bindings=projection.project_instruction_bindings,
        diagnostics=diagnostics,
        omitted_diagnostic_count=max(0, len(notes) - len(diagnostics)),
        coverage="partial" if blocking else "unknown" if unknown else "complete",
        unknown_access_count=unknown,
    )


def _active_targets(previous, additions, origin):
    """Keep the current access set and a bounded recent working set.

    Targets describe the active request, not an ever-growing history. Every
    structured mutation declares its paths again and still goes through
    check_write, including when a previously retired rule becomes active.
    A single oversized batch is rejected without changing the prior revision.
    """
    required = {
        target.path: ScopedTarget(
            path=target.path,
            kind=target.kind,
            origin=target.origin if isinstance(target, ScopedTarget) else origin,
            ordinal=0,
        )
        for target in additions
    }
    if len(required) > 128:
        raise ProjectInstructionError("scope_budget_exceeded")
    retained = [target for target in previous if target.path not in required]
    capacity = 128 - len(required)
    retained = retained[-capacity:] if capacity else []
    values = [*retained, *required.values()]
    return {
        target.path: target.model_copy(update={"ordinal": i}) for i, target in enumerate(values)
    }


def refresh(
    session, assembler, run_id, *, additions=(), origin="tool", unknown=False, extra_input=""
):
    state = session.project_context
    if state is None or state.agent_run_id != run_id:
        state = initial_state(session, assembler, run_id)
        session.project_context = state
    if state is None:
        return None
    if state.scope_error:
        raise ProjectInstructionError("scope_budget_exceeded")
    targets = {target.path: target for target in state.revision.targets}
    supplied = list(additions)
    targets = _active_targets(tuple(targets.values()), supplied, origin)
    inferred = explicit_targets(assembler.resolver, extra_input)
    if inferred and len({target.path for target in (*supplied, *inferred)}) <= 128:
        targets = _active_targets(tuple(targets.values()), (*supplied, *inferred), origin)
    projection = assembler.revise(state.projection.evidence, paths=tuple(targets.values()))
    unknown_count = state.revision.unknown_access_count + int(unknown)
    values = revision_values(
        run_id,
        state.admission_evidence,
        projection,
        tuple(targets.values()),
        unknown=unknown_count,
        parent_digest=state.revision.parent_run_digest,
    )
    current = state.revision.model_dump(
        mode="python", exclude={"number", "digest", "previous_digest", "reason"}
    )
    proposed = ContextRevision.create(
        number=state.revision.number,
        previous_digest=state.revision.previous_digest,
        reason=state.revision.reason,
        **values,
    )
    changed = (
        proposed.model_dump(
            mode="python", exclude={"number", "digest", "previous_digest", "reason"}
        )
        != current
    )
    if changed or state.force_resume:
        prior = state.last_admitted
        before = {ref.path: ref for ref in state.projection.evidence.project_instruction_sources}
        after = {ref.path: ref for ref in projection.evidence.project_instruction_sources}
        reason = (
            "resume"
            if state.force_resume
            else "source_deleted"
            if before.keys() - after.keys()
            else "source_added"
            if after.keys() - before.keys()
            else "source_changed"
            if before != after
            else "path_activation"
        )
        state.revision = ContextRevision.create(
            number=prior.number + 1 if prior else 1,
            previous_digest=prior.digest if prior else None,
            reason=reason if prior or state.force_resume else "initial",
            **values,
        )
    state.projection = projection
    return state


def _applicable(evidence, path):
    return tuple(
        ref
        for ref in evidence.project_instruction_sources
        if ref.scope == "." or path == ref.scope or path.startswith(ref.scope + "/")
    )


def check_write(state, targets):
    paths = {target.path for target in targets}
    failed = [
        note
        for note in state.projection.project_instruction_diagnostics
        if not note.scope_complete and (not note.targets or paths.intersection(note.targets))
    ]
    if failed:
        details = "; ".join(f"{note.path or note.scope}: {note.code}" for note in failed[:4])
        return (
            ToolErrorCode.CONTEXT_UNAVAILABLE,
            "项目规则无法完整加载，工具未执行（executed=false）：" + details,
        )
    old = state.advertised_evidence
    if old is None or any(
        _applicable(old, path) != _applicable(state.projection.evidence, path) for path in paths
    ):
        return (
            ToolErrorCode.CONTEXT_REFRESH_REQUIRED,
            "项目规则已刷新，工具未执行（executed=false）；请阅读新规则后重新提出操作。",
        )
    return None


def inspect_accesses(executor, calls, run_context, result_limit):
    accesses = {}
    errors = {}
    for ordinal, call in enumerate(calls, 1):
        registered = executor.tool_set.tools.get(call.name)
        if registered is None:
            continue
        expected = registered.runtime_contract
        writes = expected is not None and expected.intent_kind is OperationKind.WORKSPACE_WRITE
        context = ToolCallContext(
            run=run_context,
            call_id=call.id,
            tool_name=call.name,
            ordinal=ordinal,
            total=len(calls),
            result_limit=result_limit,
        )
        try:
            arguments = registered.arguments_validator.validate(call.arguments)
            if registered.context_paths is not None:
                targets = registered.context_paths(arguments, context)
                accesses[call.id] = (targets, writes, False)
                continue
            intent = (
                registered.intent_resolver(arguments, context)
                if registered.intent_resolver
                else None
            )
            if inspect.isawaitable(intent):
                if inspect.iscoroutine(intent):
                    intent.close()
                intent = None
            writes = writes or (intent is not None and intent.kind is OperationKind.WORKSPACE_WRITE)
            unknown = intent is None or intent.kind not in {
                OperationKind.WORKSPACE_READ,
                OperationKind.WORKSPACE_WRITE,
                OperationKind.INTERNAL_READ,
            }
            targets = (
                tuple(InstructionTarget(path=path) for path in intent.relative_paths)
                if intent is not None
                else ()
            )
            if writes and not targets:
                raise ValueError("structured write has no declared paths")
            accesses[call.id] = (targets, writes, unknown)
        except Exception:
            if writes:
                errors[call.id] = (
                    ToolErrorCode.PREFLIGHT_FAILED,
                    "结构化写入的路径预检失败，工具未执行（executed=false）。",
                )
            accesses[call.id] = ((), writes, not writes)
    return accesses, errors


def preflight_batch(
    session, assembler, run_id, executor, calls, run_context, result_limit, *, record_access=True
):
    accesses, errors = inspect_accesses(executor, calls, run_context, result_limit)
    try:
        state = refresh(
            session,
            assembler,
            run_id,
            additions=tuple(
                ScopedTarget(path=target.path, kind=target.kind, origin="directory_hint", ordinal=0)
                if unknown
                else target
                for targets, _, unknown in accesses.values()
                for target in targets
            ),
            unknown=sum(int(unknown) for _, _, unknown in accesses.values())
            if record_access
            else 0,
        )
        if state is None:
            return errors
        blocked = {}
        for call_id, (targets, writes, _) in accesses.items():
            if writes and call_id not in errors and (failure := check_write(state, targets)):
                blocked[call_id] = failure
        # A batch with a blocked mutation never executes other mutations from that old proposal.
        if blocked:
            failure = next(iter(blocked.values()))
            errors.update(
                {
                    call_id: blocked.get(call_id, failure)
                    for call_id, (_, writes, _) in accesses.items()
                    if writes
                }
            )
    except (ValueError, ProjectInstructionError):
        # Admission failure belongs to this batch. It must not poison later
        # requests, and no handler with an unadmitted access set may run.
        errors.update(
            {
                call_id: (
                    ToolErrorCode.CONTEXT_UNAVAILABLE,
                    "项目规则或范围超过上下文预算，工具未执行（executed=false）。",
                )
                for call_id in accesses
            }
        )

    def before_handler(context):
        targets, writes, _ = accesses.get(context.call_id, ((), False, False))
        if not writes:
            return
        try:
            active = refresh(session, assembler, run_id)
            failure = check_write(active, targets) if active is not None else None
        except (ValueError, ProjectInstructionError):
            failure = (
                ToolErrorCode.CONTEXT_UNAVAILABLE,
                "项目规则无法完整加载，工具未执行（executed=false）。",
            )
        if failure is not None:
            raise ToolExecutionError(*failure)

    run_context.before_handler = before_handler
    return errors


def observe_result(session, assembler, run_id, registered, outcome, execution_id=None):
    if registered is None or not outcome.ok:
        return
    metadata = outcome.context_result
    if metadata is None:
        return
    if metadata.result_sha256 is not None:
        from morrow.runtime.durable_log import durable_call_id

        record = ToolContextRecord(
            call_id=outcome.call_id,
            result_sha256=metadata.result_sha256,
            evidence_ref=execution_id or durable_call_id(outcome.call_id),
            sources=metadata.sources,
            omitted_count=metadata.omitted_count,
        )
        records = (*session.tool_context_records, record)
        session.omitted_tool_context_records += sum(
            max(1, len(item.sources)) + item.omitted_count for item in records[:-256]
        )
        session.tool_context_records = records[-256:]
    if metadata.unavailable:
        session.project_context.scope_error = True
        return
    if registered.context_result_paths is None:
        return
    try:
        targets = metadata.targets
        if targets:
            refresh(session, assembler, run_id, additions=targets, origin="snippet")
    except ValueError:
        session.project_context.scope_error = True


def manifest_for(session, messages, *, estimated_tokens, estimator, context=None):
    state = session.project_context
    if state is None:
        return None
    bodies = [message.content for message in messages if message.role == "system"]
    for source in state.projection.project_instructions:
        rendered = render_project_instruction_block(
            (source,), bindings=state.projection.project_instruction_bindings
        )
        if rendered not in bodies:
            raise ProjectInstructionError("request_rule_projection_missing")
    manifest = ContextManifest(
        schema_version=2,
        coverage_scope="request",
        agent_run_id=state.agent_run_id,
        revision=state.revision,
        sources=tuple(
            RuleManifestSource(reference_digest=ref.digest)
            for ref in state.projection.evidence.project_instruction_sources
        ),
        estimated_context_tokens=estimated_tokens,
        estimator=estimator or "pi_estimator",
        compaction_boundary=session.compaction_boundary_sequence,
        omitted_count=state.revision.omitted_diagnostic_count,
    )
    from morrow.application.request_provenance import request_sources

    candidates, omitted = request_sources(session, messages, context)
    for source in candidates:
        try:
            manifest = ContextManifest.model_validate(
                {
                    **manifest.model_dump(mode="python"),
                    "sources": (*manifest.sources, source),
                    "omitted_count": manifest.omitted_count + omitted,
                }
            )
        except ValueError:
            omitted += source.count
        else:
            omitted = 0
    if omitted:
        manifest = ContextManifest.model_validate(
            {
                **manifest.model_dump(mode="python"),
                "omitted_count": manifest.omitted_count + omitted,
            }
        )
    return manifest


def mark_admitted(session):
    state = session.project_context
    if state is not None:
        state.last_admitted = state.revision
        state.advertised_evidence = state.projection.evidence
        state.force_resume = False
