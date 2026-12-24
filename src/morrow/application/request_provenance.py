"""Select metadata against the final request, never against live source contents."""

from __future__ import annotations

import json

from morrow.core.context_sources import ContextSource, tool_result_digest
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.core.workflow_operations import WORKFLOW_INDEX_PREFIX
from morrow.runtime.durable_log import durable_call_id


def _digest(value):
    return sha256_digest(value.encode())


def request_sources(session, messages, context):
    system = [message.content for message in messages if message.role == "system"]
    sources = [
        ContextSource(
            kind="workflow_index",
            source_id=session.session_id,
            state="included",
            reason="visible_workflow_runs",
            content_sha256=_digest(block),
            hash_domain="rendered_context",
            byte_count=len(block.encode()),
        )
        for block in system
        if block.startswith(WORKFLOW_INDEX_PREFIX)
    ]
    omitted = session.omitted_tool_context_records
    baseline = session.run_context_projection
    if baseline is not None:
        omitted += baseline.omitted_tool_context_records
    projection = (
        session.project_context.projection
        if session.project_context
        else (baseline.prompt_projection if baseline else session.pending_prompt_projection)
    )
    if projection is not None:
        evidence = projection.evidence
        sources.append(
            ContextSource(
                kind="prompt_profile",
                source_id=evidence.profile_id,
                version=evidence.profile_version,
                content_sha256=evidence.profile_digest,
                hash_domain="metadata",
                state="included",
                reason="verified_prompt_profile",
            )
        )
        if projection.role_prompt:
            included = "以下是可选角色工作指导：\n" + projection.role_prompt in system
            sources.append(
                ContextSource(
                    kind="role",
                    source_id="role_prompt",
                    state="included" if included else "omitted",
                    reason="frozen_role" if included else "outside_request",
                    content_sha256=evidence.role_prompt_digest,
                    hash_domain="rendered_context",
                    byte_count=len(projection.role_prompt.encode()),
                )
            )
        for note in projection.project_instruction_diagnostics:
            sources.append(
                ContextSource(
                    kind="instruction_candidate",
                    source_id=sha256_digest(canonical_json_bytes(note.model_dump(mode="json"))),
                    path=note.path,
                    scope=note.scope,
                    state="omitted" if note.scope_complete else "unavailable",
                    reason=note.code,
                )
            )
    if baseline is not None:
        snapshot = baseline.snapshot
        if snapshot.profile is not None:
            block = "以下是用户状态上下文：\n" + json.dumps(
                {"profile": snapshot.profile.model_dump(exclude_none=True)}, ensure_ascii=False
            )
            sources.append(
                ContextSource(
                    kind="profile",
                    source_id="workspace_profile",
                    state="included" if block in system else "omitted",
                    reason="frozen_profile" if block in system else "outside_request",
                    content_sha256=_digest(block),
                    hash_domain="rendered_context",
                    byte_count=len(block.encode()),
                )
            )
        preferences_included = bool(baseline.preference_block) and any(
            message.endswith("\n" + baseline.preference_block) for message in system
        )
        for preference in snapshot.frozen_preferences:
            sources.append(
                ContextSource(
                    kind="preference",
                    scope=preference.scope,
                    source_id=preference.preference_id,
                    version=str(preference.revision),
                    state="included" if preferences_included else "omitted",
                    reason="frozen_preference" if preferences_included else "outside_request",
                    content_sha256=sha256_digest(
                        canonical_json_bytes(preference.model_dump(mode="json"))
                    ),
                    hash_domain="metadata",
                )
            )
        omitted += snapshot.preference_omitted_count
        knowledge_included = bool(baseline.memory_block) and any(
            message.endswith("\n" + baseline.memory_block) for message in system
        )
        for item in baseline.selected_knowledge:
            sources.append(
                ContextSource(
                    kind="knowledge",
                    scope="workspace",
                    source_id=item.head.knowledge_id,
                    version=item.revision.knowledge_revision_id,
                    content_sha256=item.rendered_content_digest,
                    hash_domain="rendered_context",
                    byte_count=len(item.rendered_content.encode()),
                    state="included" if knowledge_included else "omitted",
                    reason="frozen_knowledge" if knowledge_included else "outside_request",
                    evidence_refs=(baseline.memory_selection.selection_id,),
                )
            )
        if baseline.memory_selection is not None:
            count = baseline.memory_selection.omitted_count
            if count:
                sources.append(
                    ContextSource(
                        kind="knowledge",
                        source_id=baseline.memory_selection.selection_id,
                        state="omitted",
                        reason="selection_budget_or_eligibility",
                        count=count,
                    )
                )
                omitted += count
    skills = (
        baseline.skill_context
        if baseline is not None and baseline.skill_context is not None
        else session.skill_context_projection
    )
    if skills is not None:
        included = skills.block in system if skills.block else False
        for item in skills.entries:
            sources.append(
                ContextSource(
                    kind="skill",
                    scope=item.scope,
                    source_id=item.skill_id,
                    version=item.version_id,
                    content_sha256=item.context_digest,
                    hash_domain="rendered_context",
                    byte_count=len(item.content.encode()),
                    evidence_refs=(item.context_id, item.selection_id),
                    state="included" if included else "omitted",
                    reason="frozen_skill" if included else "outside_request",
                )
            )
        omitted += skills.omitted_count

    from morrow.application.context import ContextBuilder

    summaries = ContextBuilder._compaction_messages(session)
    summary_present = bool(summaries) and any(
        message.role == "user" and message.content == summaries[0].content for message in messages
    )
    if summaries:
        entry = session.compaction_entries[-1] if session.compaction_entries else None
        sources.append(
            ContextSource(
                kind="compaction_summary",
                source_id=entry.entry_id if entry else "session_compaction",
                version=entry.summary_digest if entry else None,
                content_sha256=_digest(summaries[0].content),
                hash_domain="rendered_context",
                byte_count=len(summaries[0].content.encode()),
                state="included" if summary_present else "omitted",
                reason="model_summary_unverified" if summary_present else "outside_request",
            )
        )
    if session.compaction_entries:
        entry = session.compaction_entries[-1]
        if hasattr(entry, "evidence"):
            rendered = next(
                (
                    message.content
                    for message in messages
                    if message.role == "user" and message.content.startswith("程序保留的压缩证据：")
                ),
                None,
            )
            sources.append(
                ContextSource(
                    kind="compaction_evidence",
                    source_id=entry.entry_id,
                    version=entry.evidence_digest,
                    state="included" if rendered else "omitted",
                    reason="application_derived_evidence" if rendered else "outside_request",
                    content_sha256=_digest(rendered) if rendered else None,
                    hash_domain="rendered_context" if rendered else "unknown",
                    byte_count=len(rendered.encode()) if rendered else None,
                    evidence_refs=tuple(fact.execution_id for fact in entry.evidence.facts[:32]),
                )
            )
    if context is not None and context.checkpoint_id:
        checkpoint_message = next(
            (message for message in system if message.startswith("确定性上下文检查点（")), None
        )
        sources.append(
            ContextSource(
                kind="checkpoint",
                source_id=context.checkpoint_id,
                state="included" if checkpoint_message else "omitted",
                reason="existing_checkpoint" if checkpoint_message else "outside_request",
                content_sha256=_digest(checkpoint_message) if checkpoint_message else None,
                hash_domain="rendered_context" if checkpoint_message else "unknown",
            )
        )

    records = (
        *((baseline.tool_context_records) if baseline else ()),
        *session.tool_context_records,
    )
    final_tools = [message for message in messages if message.role == "tool"]
    included_records = set()
    redacted_ids = set()
    for message in final_tools:
        digest = tool_result_digest(message.content)
        matching = [
            record
            for record in records
            if record.call_id == message.tool_call_id and record.result_sha256 == digest
        ]
        if matching:
            for record in matching:
                included_records.add((record.call_id, record.result_sha256, record.evidence_ref))
                omitted += record.omitted_count
                sources.extend(
                    source.model_copy(
                        update={"state": "included", "evidence_refs": (record.evidence_ref,)}
                    )
                    for source in record.sources
                )
        if not matching or not any(record.sources for record in matching):
            redacted = False
            try:
                redacted = json.loads(message.content) == {"redacted": True}
            except (TypeError, ValueError):
                pass
            if redacted:
                redacted_ids.add(message.tool_call_id)
            sources.append(
                ContextSource(
                    kind="tool_output",
                    source_id=durable_call_id(message.tool_call_id),
                    state="unavailable" if redacted else "included",
                    reason="historical_tool_body_unavailable"
                    if redacted
                    else "file_coverage_unknown_or_no_file_body",
                    content_sha256=None if redacted else _digest(message.content),
                    hash_domain="unknown" if redacted else "rendered_context",
                    extent="unknown",
                    byte_count=None if redacted else len(message.content.encode()),
                )
            )
    summarized_paths = set(session.compaction_summary.files_read) if summary_present else set()
    if summary_present and session.compaction_entries:
        summarized_paths.update(session.compaction_entries[-1].read_files)
    for record in records:
        if (record.call_id, record.result_sha256, record.evidence_ref) in included_records:
            continue
        for source in record.sources:
            state, reason = "omitted", "outside_current_request"
            if record.call_id in redacted_ids:
                state, reason = "unavailable", "historical_tool_body_unavailable"
            elif source.path is not None and source.path in summarized_paths:
                state, reason = "summarized", "summary_reference_only_unverified"
            sources.append(
                source.model_copy(
                    update={
                        "state": state,
                        "reason": reason,
                        "evidence_refs": (record.evidence_ref,),
                    }
                )
            )

    deduplicated = {}
    for source in sources:
        key = source.identity()
        previous = deduplicated.get(key)
        if previous is not None:
            references = tuple(dict.fromkeys((*previous.evidence_refs, *source.evidence_refs)))
            omitted += max(0, len(references) - 32)
            source = previous.model_copy(update={"evidence_refs": references[:32]})
        deduplicated[key] = source
    return tuple(deduplicated.values()), omitted
