"""Discover interrupted work, classify it, and apply user recovery decisions."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from morrow.core.application import ApplicationErrorCode
from morrow.core.capabilities import ProcessIsolation
from morrow.core.domain import SessionHealth
from morrow.core.execution import (
    EffectClass,
    MissingCompletionPolicy,
    RecoveryClassification,
    ToolExecutionDisposition,
    ToolExecutionState,
    ToolRecoveryDeclaration,
    UnknownToolDeclarationError,
    tool_declaration,
    transition_execution,
)
from morrow.core.journal import RecoveryJournalPort
from morrow.core.models import FinishReason, ToolVisualRef, utc_now
from morrow.core.ports import IdSource
from morrow.core.recovery import (
    RECOVERY_ITEM_ID_PREFIX,
    RECOVERY_REPORT_ID_PREFIX,
    FileObservation,
    RecoveryDecisionError,
    RecoveryEvidence,
    RecoveryItem,
    RecoveryReceipt,
    RecoveryReport,
    RecoveryReportStatus,
    RecoveryResolution,
    allowed_resolutions,
    apply_item_resolution,
    apply_report_resume,
    classify_execution,
    decision_digest,
    observe_config,
    observe_file,
)
from morrow.runtime.conversation import ConversationAppend, ConversationLog
from morrow.runtime.durable_log import DurableConversationWriter, durable_call_id
from morrow.runtime.tools import ToolErrorCode, tool_error_envelope

RECOVERY_LOST_RESULT = "恢复关闭：原始工具结果未能提交"


def recovery_tool_envelope(message: str = RECOVERY_LOST_RESULT) -> str:
    return tool_error_envelope(ToolErrorCode.INTERNAL, message)


def recovery_envelopes_for(
    log: ConversationLog, call_ids: tuple[str, ...] | None = None
) -> tuple[tuple[str, str], ...]:
    content = recovery_tool_envelope()
    unresolved = log.unresolved_call_ids
    durable_call_ids = {durable_call_id(call_id) for call_id in call_ids or ()}
    selected = (
        unresolved
        if call_ids is None
        else tuple(
            call_id for call_id in unresolved if durable_call_id(call_id) in durable_call_ids
        )
    )
    return tuple((call_id, content) for call_id in selected)


def _isolation_for(effect: EffectClass) -> ProcessIsolation | None:
    if effect is EffectClass.UNCONFINED_EXTERNAL_EFFECT:
        return ProcessIsolation.HOST
    if effect is EffectClass.PROCESS_EFFECT_NON_DURABLE:
        return ProcessIsolation.NATIVE_SANDBOX
    return None


def declaration_for_execution(execution) -> ToolRecoveryDeclaration:
    frozen = getattr(execution.intent, "recovery_declaration", None)
    if frozen is not None:
        return frozen
    isolation = _isolation_for(execution.intent.effect_class)
    try:
        return tool_declaration(execution.tool_name, process_isolation=isolation)
    except UnknownToolDeclarationError:
        return ToolRecoveryDeclaration(
            tool_name=execution.tool_name,
            effect_class=EffectClass.UNCONFINED_EXTERNAL_EFFECT,
            missing_handler_completed=MissingCompletionPolicy.OUTCOME_UNKNOWN,
        )


def observations_for(execution, *, workspace_root: Path | None) -> tuple[FileObservation, ...]:
    declaration = declaration_for_execution(execution)
    if declaration.missing_handler_completed is not MissingCompletionPolicy.REQUIRES_RECONCILIATION:
        return ()
    observed: list[FileObservation] = []
    if workspace_root is not None:
        for evidence in execution.intent.file_evidence:
            observed.append(observe_file(evidence, root=workspace_root))
    config = execution.intent.config_evidence
    if config is not None:
        observed.append(
            observe_config(
                source_revision=config.source_revision,
                expected_revision=config.expected_revision,
                actual_revision=config.actual_revision,
            )
        )
    return tuple(observed)


def _force_item_close(item: RecoveryItem, preferred: RecoveryResolution) -> RecoveryItem:
    if item.resolution is not None:
        return item
    choice = preferred if preferred in item.allowed_resolutions else RecoveryResolution.ACKNOWLEDGE
    if choice not in item.allowed_resolutions:
        choice = item.allowed_resolutions[0]
    return apply_item_resolution(item, choice)


def item_from_execution(execution, *, report_id: str, item_id: str, workspace_root: Path | None):
    declaration = declaration_for_execution(execution)
    observed = observations_for(execution, workspace_root=workspace_root)
    classification = classify_execution(
        state=execution.state,
        declaration=declaration,
        observations=observed,
        disposition=execution.disposition,
    )
    observation = observed[0] if len(observed) == 1 else None
    summary = (
        f"{execution.tool_name} 处于 {execution.state.value}",
        f"恢复分类：{classification.value}",
    )
    if observation is not None:
        summary = (*summary, f"观察：{observation.value}")
    elif observed:
        summary = (*summary, "观察：" + ", ".join(item.value for item in observed))
    relative_paths: list[str] = []
    for evidence in execution.intent.file_evidence:
        if evidence.relative_path not in relative_paths:
            relative_paths.append(evidence.relative_path)
        if (
            evidence.staging_relative_path is not None
            and evidence.staging_relative_path not in relative_paths
        ):
            relative_paths.append(evidence.staging_relative_path)
    return RecoveryItem(
        item_id=item_id,
        report_id=report_id,
        tool_execution_id=execution.tool_execution_id,
        tool_name=execution.tool_name,
        classification=classification,
        allowed_resolutions=allowed_resolutions(classification, declaration),
        evidence=RecoveryEvidence(
            execution_state=execution.state,
            effect_class=execution.intent.effect_class,
            observation=observation,
            observations=observed,
            relative_paths=tuple(relative_paths),
            summary=summary,
        ),
        blocking=(
            execution.state is not ToolExecutionState.CLOSED
            or execution.disposition is ToolExecutionDisposition.UNKNOWN
        ),
    )


def next_actionable_item_id(
    journal: RecoveryJournalPort,
    workspace_id: str,
    report: RecoveryReport,
    log: ConversationLog | None,
) -> str | None:
    """Return the first open item that can be submitted without violating call order."""
    open_items = [item for item in report.items if item.resolution is None]
    if not open_items:
        return None
    unresolved = [durable_call_id(cid) for cid in (log.unresolved_call_ids if log else ())]
    if not unresolved:
        return open_items[0].item_id
    head = unresolved[0]
    later = set(unresolved[1:])
    fallback: str | None = None
    for item in open_items:
        execution = journal.get_execution(workspace_id, item.tool_execution_id)
        if execution is None:
            if fallback is None:
                fallback = item.item_id
            continue
        call_id = durable_call_id(execution.call_id)
        if call_id == head:
            return item.item_id
        if call_id not in later and fallback is None:
            fallback = item.item_id
    return fallback or open_items[0].item_id


class RecoveryService:
    def __init__(
        self,
        journal: RecoveryJournalPort,
        *,
        workspace_id: str,
        id_source: IdSource,
        workspace_root: Path | None = None,
    ) -> None:
        self.journal = journal
        self.workspace_id = workspace_id
        self.id_source = id_source
        self.workspace_root = workspace_root

    def _visuals_for_recovery(
        self, report, log, *, journal: RecoveryJournalPort | None = None
    ) -> dict[str, tuple[ToolVisualRef, ...]]:
        reader = journal or self.journal
        by_durable_call = {}
        for item in report.items:
            execution = reader.get_execution(self.workspace_id, item.tool_execution_id)
            if (
                execution is not None
                and execution.session_id == report.session_id
                and execution.state
                in {ToolExecutionState.HANDLER_COMPLETED, ToolExecutionState.CLOSED}
                and execution.result_envelope is not None
            ):
                by_durable_call[execution.call_id] = execution.result_envelope.visual_refs
        return {
            call_id: by_durable_call[durable_call_id(call_id)]
            for call_id in log.unresolved_call_ids
            if durable_call_id(call_id) in by_durable_call
        }

    def inspect_candidates(
        self,
        session_id: str,
        *,
        journal: RecoveryJournalPort | None = None,
    ) -> tuple[RecoveryReport | None, tuple]:
        """Inspect open/quarantined reports and un-reported candidates without writing."""
        reader = journal or self.journal
        existing = reader.get_open_report(self.workspace_id, session_id)
        if existing is not None:
            return existing, ()
        session = reader.get_session(self.workspace_id, session_id)
        candidates = reader.list_session_executions(self.workspace_id, session_id)
        has_closed_unknown = any(
            item.state is ToolExecutionState.CLOSED
            and item.disposition is ToolExecutionDisposition.UNKNOWN
            for item in candidates
        )
        prior_reports = (
            reader.list_recovery_reports(self.workspace_id, session_id)
            if (
                (session is not None and session.health is SessionHealth.QUARANTINED)
                or has_closed_unknown
                or candidates
            )
            else ()
        )
        quarantined = next(
            (
                prior
                for prior in reversed(prior_reports)
                if prior.status is RecoveryReportStatus.QUARANTINED
            ),
            None,
        )
        if session is not None and session.health is SessionHealth.QUARANTINED:
            return quarantined, ()
        if quarantined is not None:
            return quarantined, ()
        acknowledged = set()
        if has_closed_unknown:
            acknowledged = {
                item.tool_execution_id
                for prior in prior_reports
                for item in prior.items
                if item.resolution in {RecoveryResolution.ACKNOWLEDGE, RecoveryResolution.ABORT}
            }
        executions = tuple(
            item
            for item in candidates
            if item.state is not ToolExecutionState.CLOSED
            or (
                item.disposition is ToolExecutionDisposition.UNKNOWN
                and item.tool_execution_id not in acknowledged
            )
        )
        return None, executions

    def discover(self, session_id: str, log: ConversationLog) -> RecoveryReport | None:
        existing_or_quarantined, executions = self.inspect_candidates(session_id)
        if existing_or_quarantined is not None:
            return existing_or_quarantined
        if not executions:
            return None
        report_id = self.id_source.new_id(RECOVERY_REPORT_ID_PREFIX)
        items = tuple(
            item_from_execution(
                execution,
                report_id=report_id,
                item_id=self.id_source.new_id(RECOVERY_ITEM_ID_PREFIX),
                workspace_root=self.workspace_root,
            )
            for execution in executions
        )
        report = RecoveryReport(
            report_id=report_id,
            workspace_id=self.workspace_id,
            session_id=session_id,
            turn_id=executions[0].turn_id,
            agent_run_id=executions[0].agent_run_id,
            items=items,
        )
        return self.journal.put_report(self.workspace_id, report)

    def decide(
        self,
        report: RecoveryReport,
        *,
        command_id: str,
        resolution: RecoveryResolution,
        item_id: str | None,
        log: ConversationLog,
        now: datetime | None = None,
        journal: RecoveryJournalPort | None = None,
    ) -> tuple[RecoveryReport, RecoveryReceipt, ConversationAppend | None]:
        reader = journal or self.journal
        digest = decision_digest(report_id=report.report_id, item_id=item_id, resolution=resolution)
        existing = reader.get_recovery_receipt(self.workspace_id, report.session_id, command_id)
        if existing is not None:
            kind = "replay" if existing.request_digest == digest else "conflict"
            return report, existing.model_copy(update={"kind": kind}), None
        stamp = now or utc_now()
        planned = None
        if resolution is RecoveryResolution.RESUME:
            updated = apply_report_resume(report, now=stamp)
        elif item_id is None and resolution is RecoveryResolution.ABORT:
            items = tuple(
                _force_item_close(item, RecoveryResolution.ABORT) for item in report.items
            )
            updated = report.model_copy(
                update={
                    "items": items,
                    "status": RecoveryReportStatus.RESOLVED,
                    "resolved_at": stamp,
                }
            )
            planned = log.plan_recovery_close(
                recovery_envelopes_for(log),
                FinishReason.CANCELLED,
                visual_refs_by_call=self._visuals_for_recovery(report, log, journal=reader),
            )
        elif item_id is None and resolution is RecoveryResolution.QUARANTINE:
            updated = report.model_copy(update={"status": RecoveryReportStatus.QUARANTINED})
        else:
            if item_id is None:
                raise RecoveryDecisionError("item resolution requires an item_id")
            target = next((item for item in report.items if item.item_id == item_id), None)
            if target is None:
                raise RecoveryDecisionError("recovery item is missing")
            execution = None
            if resolution in {RecoveryResolution.ACKNOWLEDGE, RecoveryResolution.ABORT}:
                execution = reader.get_execution(self.workspace_id, target.tool_execution_id)
                unresolved = [durable_call_id(cid) for cid in log.unresolved_call_ids]
                if (
                    execution is not None
                    and unresolved
                    and durable_call_id(execution.call_id) in set(unresolved[1:])
                ):
                    raise RecoveryDecisionError(
                        "must resolve the earlier pending tool call first; refresh recovery status",
                        application_code=ApplicationErrorCode.CONFLICT,
                    )
            replaced = apply_item_resolution(target, resolution)
            items = tuple(replaced if item.item_id == item_id else item for item in report.items)
            if resolution is RecoveryResolution.QUARANTINE:
                status = RecoveryReportStatus.QUARANTINED
            elif resolution is RecoveryResolution.ABORT:
                status = (
                    RecoveryReportStatus.RESOLVED
                    if not any(item.blocking and item.resolution is None for item in items)
                    else report.status
                )
            else:
                status = report.status
            updates = {"items": items, "status": status}
            if status is RecoveryReportStatus.RESOLVED:
                updates["resolved_at"] = stamp
            updated = report.model_copy(update=updates)
            if resolution in {RecoveryResolution.ACKNOWLEDGE, RecoveryResolution.ABORT}:
                call_ids = (execution.call_id,) if execution is not None else ()
                envelopes = recovery_envelopes_for(log, call_ids)
                reason = (
                    FinishReason.CANCELLED
                    if resolution is RecoveryResolution.ABORT
                    and status is RecoveryReportStatus.RESOLVED
                    else None
                )
                if envelopes or reason is not None:
                    planned = log.plan_recovery_close(
                        envelopes,
                        reason,
                        visual_refs_by_call=self._visuals_for_recovery(report, log, journal=reader),
                    )
        receipt = RecoveryReceipt(
            session_id=report.session_id,
            command_id=command_id,
            request_digest=digest,
            report_id=report.report_id,
            item_id=item_id,
            resolution=resolution,
        )
        return updated, receipt, planned

    def commit_decision(
        self,
        report: RecoveryReport,
        receipt: RecoveryReceipt,
        *,
        planned: ConversationAppend | None,
        log: ConversationLog,
        writer: DurableConversationWriter | None,
        close_all: bool,
        apply_log_projection: bool = True,
        expected_report: RecoveryReport | None = None,
        finalize: Callable[[RecoveryJournalPort, RecoveryReport], None] | None = None,
    ) -> RecoveryReport:
        def work(txn: RecoveryJournalPort) -> RecoveryReport:
            saved = txn.save_report(self.workspace_id, report, expected_report=expected_report)
            txn.put_recovery_receipt(self.workspace_id, receipt)
            if receipt.resolution in {
                RecoveryResolution.ACKNOWLEDGE,
                RecoveryResolution.ABORT,
            }:
                disposition = (
                    ToolExecutionDisposition.CANCELLED
                    if receipt.resolution is RecoveryResolution.ABORT
                    else ToolExecutionDisposition.INTERRUPTED
                )
                for item in report.items:
                    if not close_all and item.item_id != receipt.item_id:
                        continue
                    execution = txn.get_execution(self.workspace_id, item.tool_execution_id)
                    if execution is None or execution.state is ToolExecutionState.CLOSED:
                        continue
                    effect_disposition = (
                        ToolExecutionDisposition.UNKNOWN
                        if item.classification is RecoveryClassification.OUTCOME_UNKNOWN
                        or execution.disposition is ToolExecutionDisposition.UNKNOWN
                        else disposition
                    )
                    _persist_closed_execution(txn, self.workspace_id, execution, effect_disposition)
            if planned is not None:
                if writer is None:
                    raise RecoveryDecisionError("recovery conversation writer is missing")
                writer.persist_with_records(planned)
            if finalize is not None:
                finalize(txn, saved)
            return saved

        saved = self.journal.transact(work)
        if planned is not None and apply_log_projection:
            log.apply_committed(planned)
        return saved


def _persist_closed_execution(
    journal: RecoveryJournalPort,
    workspace_id: str,
    execution,
    disposition: ToolExecutionDisposition,
) -> None:
    current = execution
    if current.state is ToolExecutionState.EXECUTING:
        mid = transition_execution(
            current,
            ToolExecutionState.HANDLER_COMPLETED,
            expected_row_version=current.row_version,
            disposition=disposition,
        )
        current = journal.save_execution(
            workspace_id, mid, expected_row_version=execution.row_version
        )
    if current.state is not ToolExecutionState.CLOSED:
        closed = transition_execution(
            current,
            ToolExecutionState.CLOSED,
            expected_row_version=current.row_version,
            disposition=disposition,
        )
        journal.save_execution(workspace_id, closed, expected_row_version=current.row_version)
