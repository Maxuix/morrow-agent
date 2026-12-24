"""Collect original anchors and execution metadata; model prose is never evidence."""

from __future__ import annotations

from itertools import islice
from types import SimpleNamespace

from morrow.core.compaction_evidence import (
    CompactionEvidence,
    ConstraintRef,
    EvidenceHistoryRef,
    FileActivityRef,
    FileVersionRef,
    HistoricalExecutionRef,
    PendingRef,
    UserGoalRef,
    VerifiedFactRef,
)
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.core.execution import EffectClass

_HISTORY_KINDS = ("goals", "constraints", "facts", "executions")
_READ_EFFECTS = {
    EffectClass.PURE,
    EffectClass.BOUNDED_READ,
    EffectClass.DURABLE_STATE_READ,
    EffectClass.BOUNDED_EXTERNAL_READ,
}

_TEST_KINDS = {
    "pytest",
    "unittest",
    "npm_test",
    "pnpm_test",
    "yarn_test",
    "cargo_test",
    "make_test",
}


def command_reference(execution, command, ordinal):
    validation = command.validation
    if (
        validation
        and validation.status == "passed"
        and (command.status != "exited" or command.exit_code != 0)
    ):
        validation = None
    observation = command.observation
    stable = bool(observation) and all(
        item.before.kind == item.after.kind == "file" and item.before == item.after
        for item in observation.files
    )
    files = (
        tuple(
            FileVersionRef(path=item.path, sha256=item.after.sha256) for item in observation.files
        )
        if stable and not (validation and validation.historical)
        else ()
    )
    kind = "command_result"
    if validation:
        kind = "test_result" if validation.kind in _TEST_KINDS and files else "validation_result"
    return VerifiedFactRef(
        execution_id=execution.tool_execution_id,
        ordinal=ordinal,
        result_digest=sha256_digest(canonical_json_bytes(command.model_dump(mode="json"))),
        kind=kind,
        status=validation.status if validation else command.status,
        exit_code=command.exit_code,
        validator_kind=validation.kind if validation else None,
        scope=validation.scope if validation else None,
        files=files,
        coverage="observed_files_only" if files else "unversioned",
        artifact_ids=tuple(ref.artifact_id for ref in execution.artifact_refs[:16]),
    )


def file_references(execution):
    if not execution.result_envelope or not execution.result_envelope.ok:
        return ()
    result = []
    metadata = execution.result_envelope.context_result
    for source in metadata.sources if metadata else ():
        if (
            source.kind
            in {
                "file_read",
                "grep_snippet",
                "code_symbol",
                "code_reference",
                "related_test",
                "repo_map",
            }
            and source.path is not None
        ):
            result.append(
                FileActivityRef(
                    execution_id=execution.tool_execution_id,
                    operation="grep" if source.kind == "grep_snippet" else "read",
                    path=source.path,
                    sha256=source.content_sha256,
                    hash_domain=source.hash_domain
                    if source.hash_domain in {"raw_file", "excerpt"}
                    else "unknown",
                )
            )
    if execution.disposition.value == "succeeded":
        for item in execution.facts.files if execution.facts else ():
            digest = item.actual_after_sha256 or item.expected_after_sha256
            result.append(
                FileActivityRef(
                    execution_id=execution.tool_execution_id,
                    operation="modify",
                    path=item.relative_path,
                    sha256=digest,
                    hash_domain="raw_file" if digest else "unknown",
                )
            )
    return tuple(result)


def _unique(values, key):
    return tuple({key(value): value for value in values}.values())


def _committed_positions(records, end):
    positions = {}
    assistant = None
    for record in records:
        if record.conversation_position > end:
            break
        role = record.payload.get("role")
        if role == "assistant" and record.kind == "message":
            assistant = record.record_id
        if assistant is not None and role == "tool":
            positions.setdefault(
                (assistant, record.payload.get("tool_call_id")), record.conversation_position
            )
    return positions


def _pending_validations(executions, records, *, positions=None):
    """Current validation state; historical facts remain immutable."""
    if positions is None:
        end = max((record.conversation_position for record in records), default=0)
        positions = _committed_positions(records, end)
    latest = {}
    for execution in sorted(
        executions,
        key=lambda item: (positions[item.assistant_record_id, item.call_id], item.ordinal),
    ):
        for ordinal, command in enumerate(execution.facts.commands if execution.facts else ()):
            validation = command.validation
            if validation is None or validation.historical:
                continue
            fact = command_reference(execution, command, ordinal)
            # Inconsistent exit metadata must not turn a failed validation into
            # a passing result, even if the validation payload says passed.
            if fact.validator_kind is None:
                continue
            key = (
                execution.task_run_id,
                execution.tool_name,
                execution.intent.arguments_digest,
                ordinal,
                command.cwd,
                validation.kind,
                validation.scope,
                tuple(sorted(item.path for item in fact.files)),
            )
            latest[key] = (execution, ordinal, validation.status)
    return tuple(
        PendingRef(
            reference_id=execution.tool_execution_id,
            kind="validation",
            status=status,
            ordinal=ordinal,
        )
        for execution, ordinal, status in latest.values()
        if status != "passed"
    )


def _collect_source(
    session, through_sequence, *, journal=None, workspace_id=None, cursor=None, records=None
):
    goals, constraints, facts, pending, files, unknown = [], [], [], [], [], []
    historical = []
    committed = []
    source_omissions = 0
    constraints_closed = False
    if journal is None:
        for record in session.log.snapshot().records:
            message = getattr(record, "message", None)
            if (
                record.sequence <= through_sequence
                and message is not None
                and message.role == "user"
            ):
                goals.append(
                    UserGoalRef(
                        position=record.sequence,
                        content_sha256=sha256_digest(message.content.encode()),
                    )
                )
    else:
        if records is None:
            records = journal.load_effective_records(workspace_id, session.session_id)
        positions = _committed_positions(records, through_sequence)
        turns = set()
        for record in records:
            if record.conversation_position <= through_sequence:
                turns.add(record.payload.get("turn_id"))
            if (
                record.conversation_position <= through_sequence
                and record.kind == "message"
                and record.payload.get("role") == "user"
            ):
                goals.append(
                    UserGoalRef(
                        record_id=record.record_id,
                        position=record.conversation_position,
                        content_sha256=sha256_digest(record.payload["content"].encode()),
                    )
                )
        task_ids = set()
        for run in journal.list_session_agent_runs(workspace_id, session.session_id):
            visible = []
            for execution in journal.list_executions(workspace_id, agent_run_id=run.agent_run_id):
                if (execution.assistant_record_id, execution.call_id) not in positions:
                    continue
                visible.append(execution)
                committed.append(execution)
                task_ids.add(execution.task_run_id)
                facts.extend(
                    command_reference(execution, command, index)
                    for index, command in enumerate(
                        execution.facts.commands if execution.facts else ()
                    )
                )
                files.extend(file_references(execution))
                metadata = (
                    execution.result_envelope.context_result if execution.result_envelope else None
                )
                if metadata is not None:
                    source_omissions += metadata.omitted_count
                if execution.intent.context_unknown:
                    unknown.append(execution.tool_execution_id)
                if execution.disposition.value in {"failed", "unknown", "interrupted", "cancelled"}:
                    if (
                        execution.intent.effect_class in _READ_EFFECTS
                        or execution.executing_at is None
                    ):
                        historical.append(
                            HistoricalExecutionRef(
                                execution_id=execution.tool_execution_id,
                                tool_name=execution.tool_name,
                                status=execution.disposition.value,
                            )
                        )
                    else:
                        pending.append(
                            PendingRef(
                                reference_id=execution.tool_execution_id,
                                kind="execution",
                                status=execution.disposition.value,
                            )
                        )
            if visible or run.turn_id in turns:
                turn = journal.get_turn(workspace_id, run.turn_id)
                if turn is not None:
                    task_ids.add(turn.task_run_id)
                requests = journal.list_model_requests(workspace_id, run.agent_run_id)
                if (
                    constraints_closed
                    and run.agent_run_id != cursor.agent_run_id
                    and any(row.context_manifest for row in requests)
                ):
                    raise ValueError("compaction history cursor precedes a covered run")
                for latest in requests:
                    if constraints_closed or latest.context_manifest is None:
                        continue
                    constraints.append(
                        ConstraintRef(
                            model_request_id=latest.model_request_id,
                            agent_run_id=run.agent_run_id,
                            revision_digest=latest.context_manifest.revision.digest,
                            rule_refs=tuple(
                                ref.digest
                                for ref in latest.prompt_evidence.project_instruction_sources
                            ),
                        )
                    )
                    if cursor is not None and latest.model_request_id == cursor.model_request_id:
                        constraints_closed = True
        pending.extend(_pending_validations(committed, records, positions=positions))
        runtime = session.durable_runtime
        if runtime and runtime.current_task_run_id:
            task_ids.add(runtime.current_task_run_id)
        for task_id in sorted(task_ids):
            task = journal.get_task_run(workspace_id, task_id)
            if task is not None and task.status.value not in {"accepted", "cancelled", "abandoned"}:
                pending.append(
                    PendingRef(
                        reference_id=task_id,
                        kind="task",
                        status=task.status.value,
                        row_version=task.row_version,
                    )
                )
    constraints = _unique(constraints, lambda item: item.model_request_id)
    files = _unique(files, lambda item: (item.execution_id, item.operation, item.path, item.sha256))
    unknown = tuple(dict.fromkeys(unknown))
    values = dict(
        session_id=session.session_id,
        through_sequence=through_sequence,
        goals=tuple(goals),
        constraints=constraints,
        facts=tuple(facts),
        pending=tuple(pending),
    )
    return values, files, unknown, source_omissions, tuple(historical), committed


def _history_ref(values, historical=()):
    critical = {
        name: [item.model_dump(mode="json") for item in values[name]]
        for name in ("goals", "constraints", "facts")
    }
    if historical:
        critical["executions"] = [item.model_dump(mode="json") for item in historical]
    return EvidenceHistoryRef(
        executions_count=len(historical),
        goals_count=len(values["goals"]),
        constraints_count=len(values["constraints"]),
        facts_count=len(values["facts"]),
        content_sha256=sha256_digest(canonical_json_bytes(critical)),
        last_constraint=values["constraints"][-1] if values["constraints"] else None,
    )


def collect_evidence(session, through_sequence, *, journal=None, workspace_id=None):
    previous = (
        getattr(session.compaction_entries[-1], "evidence", None)
        if session.compaction_entries
        else None
    )
    if previous is not None and journal is not None:
        validate_saved_evidence(previous, journal, workspace_id)
    values, files, unknown, source_omissions, historical, _ = _collect_source(
        session, through_sequence, journal=journal, workspace_id=workspace_id
    )
    if previous is not None and (
        any(goal not in values["goals"] for goal in previous.goals)
        or any(fact not in values["facts"] for fact in previous.facts)
    ):
        raise ValueError("original compaction evidence is unavailable or changed")
    bodies = {
        record.sequence: getattr(record, "message", None)
        for record in session.log.snapshot().records
    }
    goal_bytes = sum(len(bodies[goal.position].content.encode()) for goal in values["goals"])
    try:
        CompactionEvidence(**values)
        if historical or (journal is not None and goal_bytes > 8 * 1024):
            raise ValueError("inline user evidence exceeds its projection budget")
    except ValueError:
        if journal is None:
            raise
        # Full immutable evidence remains in its original authorities. The
        # bounded projection carries a hash/count/cursor and explicit pages,
        # never an unmarked truncation or model-generated replacement.
        full = values
        values = {
            **values,
            "schema_version": 2,
            "history": _history_ref(full, historical),
            "goals": (),
            "constraints": (),
            "facts": (),
        }
        CompactionEvidence(**values)  # unresolved state must still fit in full
        content_bytes = 0
        for name in ("goals", "constraints", "facts"):
            kept = []
            for item in reversed(full[name]):
                size = len(bodies[item.position].content.encode()) if name == "goals" else 0
                if content_bytes + size > 8 * 1024:
                    break
                if len(kept) >= 8:
                    break
                candidate = {**values, name: tuple(reversed([*kept, item]))}
                try:
                    CompactionEvidence(**candidate)
                except ValueError:
                    break
                kept.append(item)
                content_bytes += size
                values = candidate
    kept_files, kept_unknown = [], []
    omitted_files, omitted_unknown = source_omissions, 0
    for item in files:
        try:
            CompactionEvidence(**values, files=tuple([*kept_files, item]))
        except ValueError:
            omitted_files += 1
        else:
            kept_files.append(item)
    for identifier in unknown:
        try:
            CompactionEvidence(
                **values,
                files=tuple(kept_files),
                unknown_execution_ids=tuple([*kept_unknown, identifier]),
            )
        except ValueError:
            omitted_unknown += 1
        else:
            kept_unknown.append(identifier)
    return CompactionEvidence(
        **values,
        files=tuple(kept_files),
        unknown_execution_ids=tuple(kept_unknown),
        omitted_file_count=omitted_files,
        omitted_unknown_count=omitted_unknown,
    )


def evidence_view(evidence, workspace_root=None):
    from morrow.application.context_provenance import ContextProvenanceQueries

    values = [
        dict(
            kind="file_read",
            source_id=item.path,
            path=item.path,
            reason="structured_read",
            hash_domain="raw_file",
            content_sha256=item.sha256,
        )
        for fact in evidence.facts
        for item in fact.files
    ]
    groups = ContextProvenanceQueries(workspace_root)._views(values)
    checked = next(group["sources"] for group in groups if group["key"] == "files")
    statuses = {(item["path"], item["content_sha256"]): item["current_status"] for item in checked}
    facts = []
    for fact in evidence.facts:
        file_states = [statuses[(item.path, item.sha256)] for item in fact.files]
        state = (
            "unversioned"
            if not file_states
            else "stale"
            if "stale" in file_states
            else "matches_observed_files"
            if all(item == "matches" for item in file_states)
            else "unavailable"
        )
        facts.append(
            {
                **fact.model_dump(mode="json"),
                "current_status": state,
                "outside_observed_files": "unverified",
            }
        )
    return {**evidence.model_dump(mode="json"), "facts": facts, "evidence_digest": evidence.digest}


def evidence_history_page(evidence, journal, workspace_id, page=0):
    """Read a bounded page from the original authorities, after integrity validation."""
    if not isinstance(page, int) or isinstance(page, bool) or not 0 <= page <= 100000:
        raise ValueError("invalid evidence page")
    values, records = _validated_evidence(evidence, journal, workspace_id, history_page=True)
    total = sum(len(values[name]) for name in _HISTORY_KINDS)
    rows = ((name, item) for name in _HISTORY_KINDS for item in values[name])
    selected = tuple(islice(rows, page * 8, (page + 1) * 8))
    goal_ids = {item.record_id for kind, item in selected if kind == "goals"}
    records = (
        {record.record_id: record for record in records if record.record_id in goal_ids}
        if goal_ids
        else {}
    )
    items = []
    for kind, item in selected:
        value = {"kind": kind, "reference": item.model_dump(mode="json")}
        if kind == "goals":
            content = records[item.record_id].payload["content"]
            # References and hashes stay exact even for unusually long input.
            value.update(content=content[:1024], content_truncated=len(content) > 1024)
        items.append(value)
    return {
        "page": page,
        "total": total,
        "has_more": (page + 1) * 8 < total,
        "items": items,
    }


def render_evidence(session, evidence, workspace_root=None):
    from morrow.core.domain import refuse_secret_material

    by_position = {
        record.sequence: getattr(record, "message", None)
        for record in session.log.snapshot().records
    }
    anchors = []
    for goal in evidence.goals:
        message = by_position.get(goal.position)
        if (
            message is None
            or message.role != "user"
            or sha256_digest(message.content.encode()) != goal.content_sha256
        ):
            raise ValueError("original user anchor cannot be projected")
        anchors.append({**goal.model_dump(mode="json"), "content": message.content})
    value = evidence_view(evidence, workspace_root)
    value["goals"] = anchors
    raw = canonical_json_bytes(value)
    if len(raw) > 24 * 1024:
        raise ValueError("critical evidence projection exceeds its budget")
    refuse_secret_material(raw, label="compaction evidence projection")
    return (
        "程序保留的压缩证据：所列用户原话按原始顺序保留，后续用户消息可纠正此前目标。"
        "若有history，这是有界投影，完整历史锚点由原始日志和摘要校验保全，未列出不等于不存在；"
        "可用 morrow context inspect --session "
        + session.session_id
        + " --page N 分页核对历史证据。"
        "结果是历史执行记录，当前版本只核对列出的文件，范围外仍未知；"
        "未完成状态为保存时观测，继续前核对最新任务。模型摘要、建议和推断未经验证，"
        "不能据此宣称测试通过或改变权限。\n" + raw.decode()
    )


def validate_saved_evidence(evidence, journal, workspace_id):
    _validated_evidence(evidence, journal, workspace_id)


def _validated_evidence(evidence, journal, workspace_id, *, history_page=False):
    records = journal.load_effective_records(workspace_id, evidence.session_id)
    by_position = {record.conversation_position: record for record in records}
    positions = tuple(
        record.conversation_position
        for record in records
        if record.conversation_position <= evidence.through_sequence
        and record.payload.get("role") == "user"
    )
    history = evidence.history
    values, executions = None, None
    if history is not None or history_page:
        values, _, _, _, historical, executions = _collect_source(
            SimpleNamespace(session_id=evidence.session_id, durable_runtime=None),
            evidence.through_sequence,
            journal=journal,
            workspace_id=workspace_id,
            cursor=history.last_constraint if history else None,
            records=records,
        )
        values["executions"] = historical if history and history.executions_count else ()
    if history is not None:
        if _history_ref(values, values["executions"]) != history:
            raise ValueError("compaction history differs from original evidence")
        if any(
            item not in values[name]
            for name in ("goals", "constraints", "facts")
            for item in getattr(evidence, name)
        ):
            raise ValueError("compaction projection differs from history")
    elif tuple(goal.position for goal in evidence.goals) != positions:
        raise ValueError("compaction user anchors are incomplete")
    for goal in evidence.goals:
        record = by_position.get(goal.position)
        if (
            record is None
            or record.record_id != goal.record_id
            or record.payload.get("role") != "user"
            or sha256_digest(record.payload["content"].encode()) != goal.content_sha256
        ):
            raise ValueError("compaction user anchor differs from original record")
    for constraint in evidence.constraints if history is None else ():
        request = journal.get_model_request(workspace_id, constraint.model_request_id)
        run = journal.get_agent_run(workspace_id, constraint.agent_run_id)
        if (
            request is None
            or run is None
            or run.session_id != evidence.session_id
            or request.agent_run_id != constraint.agent_run_id
            or request.context_manifest is None
            or request.context_manifest.revision.digest != constraint.revision_digest
            or tuple(ref.digest for ref in request.prompt_evidence.project_instruction_sources)
            != constraint.rule_refs
        ):
            raise ValueError("compaction constraint differs from request evidence")
    if executions is None:
        committed = _committed_positions(records, evidence.through_sequence)
        executions = [
            execution
            for run in journal.list_session_agent_runs(workspace_id, evidence.session_id)
            for execution in journal.list_executions(workspace_id, agent_run_id=run.agent_run_id)
            if (execution.assistant_record_id, execution.call_id) in committed
        ]
    by_id = {execution.tool_execution_id: execution for execution in executions}
    for fact in evidence.facts if history is None else ():
        execution = by_id.get(fact.execution_id)
        if (
            execution is None
            or not execution.facts
            or len(execution.facts.commands) <= fact.ordinal
            or command_reference(execution, execution.facts.commands[fact.ordinal], fact.ordinal)
            != fact
        ):
            raise ValueError("compaction result differs from execution evidence")
    for item in evidence.files:
        execution = by_id.get(item.execution_id)
        if execution is None or item not in file_references(execution):
            raise ValueError("compaction file activity differs from execution evidence")
    expected = {
        (execution.tool_execution_id, index)
        for execution in executions
        for index, _ in enumerate(execution.facts.commands if execution.facts else ())
    }
    if evidence.history is None and expected != {
        (fact.execution_id, fact.ordinal) for fact in evidence.facts
    }:
        raise ValueError("compaction execution evidence is incomplete")
    for item in evidence.pending:
        if item.kind == "task":
            from morrow.core.domain import TaskRunStatus

            TaskRunStatus(item.status)
            task = journal.get_task_run(workspace_id, item.reference_id)
            if (
                task is None
                or task.session_id != evidence.session_id
                or item.row_version is None
                or task.row_version < item.row_version
                or (task.row_version == item.row_version and task.status.value != item.status)
            ):
                raise ValueError("compaction task state reference is inconsistent")
        elif item.kind == "validation":
            execution = by_id.get(item.reference_id)
            commands = execution.facts.commands if execution is not None and execution.facts else ()
            if (
                item.ordinal is None
                or item.ordinal >= len(commands)
                or commands[item.ordinal].validation is None
                or commands[item.ordinal].validation.status != item.status
            ):
                raise ValueError("compaction pending validation reference is inconsistent")
        else:
            execution = by_id.get(item.reference_id)
            if execution is None or execution.disposition.value != item.status:
                raise ValueError("compaction pending execution reference is inconsistent")
    unknown = {
        execution.tool_execution_id for execution in executions if execution.intent.context_unknown
    }
    if not set(evidence.unknown_execution_ids) <= unknown or len(
        evidence.unknown_execution_ids
    ) + evidence.omitted_unknown_count != len(unknown):
        raise ValueError("compaction unknown access evidence is inconsistent")
    return values, records
