"""Build durable prepared intents from a validated Assistant ToolCycle."""

from __future__ import annotations

import inspect
import json
from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from morrow.core.capabilities import PolicyVerdict, ProcessIsolation, ToolCallContext
from morrow.core.computer_use import COMPUTER_TOOL_NAMES
from morrow.core.domain import TextSafetyProfile, canonical_json_bytes, sha256_digest
from morrow.core.execution import (
    ConfigMutationEvidence,
    DurableToolExecution,
    EffectClass,
    FileMutationEvidence,
    MissingCompletionPolicy,
    PreparedIntent,
    ToolExecutionState,
    ToolRecoveryDeclaration,
    require_tool_call_arguments_budget,
)
from morrow.core.models import AssistantMessage, FunctionToolCall
from morrow.core.permissions import UNCONFINED_HOST_WARNING, IsolationLabel
from morrow.core.ports import IdSource
from morrow.runtime.policy import ToolApproval
from morrow.runtime.session import Session
from morrow.runtime.tool_arguments import ToolArgumentsValidationError
from morrow.runtime.tools import (
    ToolErrorCode,
    ToolExecutionError,
    ToolExecutor,
    _sanitize_approval_preview,
)
from morrow.services.files import LocalFileError, MutationPlan


class PreparedIntentError(ValueError):
    """A model tool intent could not be represented by the durable contract."""


def file_evidence_from_plan(plan: MutationPlan) -> tuple[FileMutationEvidence, ...]:
    """Convert an in-memory plan to ordered, body-free recovery evidence."""

    before = plan.before.revision.sha256 if plan.before is not None else None
    if plan.operation.value == "delete":
        return (
            FileMutationEvidence(
                relative_path=plan.relative_path,
                operation=plan.operation.value,
                existed_before=True,
                before_sha256=before,
                expected_kind="absent",
                parent_exists=plan.target.parent.exists(),
                parent_is_directory=plan.target.parent.is_dir(),
                policy_version="files-v1",
                conflict_input_digest=sha256_digest(before or "absent"),
                changed_lines=plan.changed_lines,
                changed_bytes=plan.changed_bytes,
                preview_truncated=plan.diff_truncated,
                status=plan.status.value,
                staging_relative_path=plan.staging_relative_path,
            ),
        )
    if plan.destination_target is not None and plan.destination_relative_path is not None:
        source_size = plan.before.revision.size if plan.before is not None else None
        destination = plan.destination_target
        return (
            FileMutationEvidence(
                relative_path=plan.relative_path,
                operation=plan.operation.value,
                existed_before=True,
                before_sha256=before,
                expected_kind="absent",
                parent_exists=plan.target.parent.exists(),
                parent_is_directory=plan.target.parent.is_dir(),
                policy_version="files-v1",
                conflict_input_digest=sha256_digest(before or "absent"),
                status=plan.status.value,
                staging_relative_path=plan.staging_relative_path,
            ),
            FileMutationEvidence(
                relative_path=plan.destination_relative_path,
                operation=plan.operation.value,
                existed_before=False,
                expected_after_sha256=before,
                expected_size=source_size,
                expected_kind="file",
                parent_exists=destination.parent.exists(),
                parent_is_directory=destination.parent.is_dir(),
                policy_version="files-v1",
                conflict_input_digest=sha256_digest(f"{plan.relative_path}:{before or 'absent'}"),
                status=plan.status.value,
            ),
        )
    parent = plan.target.parent
    return (
        FileMutationEvidence(
            relative_path=plan.relative_path,
            operation=plan.operation.value,
            existed_before=plan.before is not None,
            before_sha256=before,
            expected_after_sha256=sha256_digest(plan.desired_raw),
            expected_size=len(plan.desired_raw),
            expected_kind="file",
            parent_exists=parent.exists(),
            parent_is_directory=parent.is_dir(),
            policy_version="files-v1",
            conflict_input_digest=sha256_digest(before or "absent"),
            changed_lines=plan.changed_lines,
            changed_bytes=plan.changed_bytes,
            preview_truncated=plan.diff_truncated,
            status=plan.status.value,
        ),
    )


def config_evidence_from_arguments(
    arguments: Any, session: Session
) -> ConfigMutationEvidence | None:
    scope = getattr(arguments, "scope", None)
    target = getattr(arguments, "target", None)
    operation = getattr(arguments, "operation", None)
    if scope is None or target is None or operation is None:
        return None
    if str(target) == "profile":
        kind = "workspace_profile"
        revision = session.profile_revision
    elif str(scope) == "global":
        kind = "global_config"
        revision = 0
    else:
        kind = "workspace_preferences"
        revision = session.preferences_revision
    requested = {
        "path": getattr(arguments, "path", None),
        "operation": str(operation),
        "target": str(target),
    }
    return ConfigMutationEvidence(
        document_kind=kind,
        source_revision=revision,
        operation=str(operation),
        expected_fields_digest=sha256_digest(canonical_json_bytes(requested)),
    )


def _abandon_incomplete_preflight(
    policy_verdict: PolicyVerdict | None,
    *,
    approval_required: bool = False,
) -> tuple[tuple[str, ...], bool, PolicyVerdict | None]:
    """Do not request approval or run a handler after a failed prepare preflight."""

    if approval_required or policy_verdict is PolicyVerdict.REQUIRE_APPROVAL:
        return (), False, PolicyVerdict.DENY
    return (), False, policy_verdict


def _fallback_declaration(name: str) -> ToolRecoveryDeclaration:
    """Give an unrecognized call a conservative, evidence-carrying declaration."""

    return ToolRecoveryDeclaration(
        tool_name=name,
        effect_class=EffectClass.UNCONFINED_EXTERNAL_EFFECT,
        missing_handler_completed=MissingCompletionPolicy.OUTCOME_UNKNOWN,
    )


def _arguments_digest(raw: str) -> str:
    require_tool_call_arguments_budget(raw)
    try:
        parsed = json.loads(raw)
        return sha256_digest(canonical_json_bytes(parsed))
    except (TypeError, ValueError):
        return sha256_digest(raw)


def prepare_cycle_executions(
    message: AssistantMessage,
    *,
    session: Session,
    tool_executor: ToolExecutor | None,
    run_context,
    id_source: IdSource,
    workspace_id: str,
    task_run_id: str,
    turn_id: str,
    agent_run_id: str,
    mutation=None,
    isolation: ProcessIsolation = ProcessIsolation.HOST,
    permission_snapshot_id: str | None = None,
    grant_id: str | None = None,
    isolation_label: IsolationLabel | None = None,
    grant_evidence_by_tool: Mapping[str, tuple[str | None, IsolationLabel | None]] | None = None,
) -> tuple[DurableToolExecution, ...]:
    permission_digest = sha256_digest(
        canonical_json_bytes(session.permission_profile.model_dump(mode="json"))
    )
    executions: list[DurableToolExecution] = []
    total = len(message.tool_calls)
    for ordinal, call in enumerate(message.tool_calls, start=1):
        call_grant_id, call_isolation = (
            grant_evidence_by_tool.get(call.name, (None, None))
            if grant_evidence_by_tool is not None
            else (grant_id, isolation_label)
        )
        try:
            intent = _prepare_one(
                call,
                ordinal=ordinal,
                total=total,
                session=session,
                tool_executor=tool_executor,
                run_context=run_context,
                permission_digest=permission_digest,
                mutation=mutation,
                isolation=isolation,
                grant_id=call_grant_id,
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise PreparedIntentError(
                "tool intent cannot be represented by the durable contract"
            ) from exc
        elevated = call_grant_id is not None and (
            (
                call.name in {"run_command", "bash"}
                and call_isolation is IsolationLabel.UNCONFINED_HOST
                and intent.effect_class is EffectClass.UNCONFINED_EXTERNAL_EFFECT
                and intent.requires_approval
            )
            or (
                call.name in COMPUTER_TOOL_NAMES
                and call_isolation is IsolationLabel.COMPUTER_USE_HOST
            )
        )
        state = (
            ToolExecutionState.AWAITING_APPROVAL
            if intent.requires_approval
            else ToolExecutionState.PREPARED
        )
        executions.append(
            DurableToolExecution(
                text_safety_profile=intent.text_safety_profile,
                tool_execution_id=id_source.new_id("tex"),
                workspace_id=workspace_id,
                session_id=session.session_id,
                task_run_id=task_run_id,
                turn_id=turn_id,
                agent_run_id=agent_run_id,
                call_id=call.id,
                ordinal=ordinal,
                tool_name=call.name,
                intent=intent,
                state=state,
                permission_snapshot_id=permission_snapshot_id,
                grant_id=call_grant_id if elevated else None,
                isolation=call_isolation if elevated else None,
            )
        )
    return tuple(executions)


def _prepare_one(
    call: FunctionToolCall,
    *,
    ordinal: int,
    total: int,
    session: Session,
    tool_executor: ToolExecutor | None,
    run_context,
    permission_digest: str,
    mutation,
    isolation: ProcessIsolation,
    grant_id: str | None,
) -> PreparedIntent:
    registered = tool_executor.tool_set.tools.get(call.name) if tool_executor is not None else None
    declaration = (
        registered.recovery_declaration
        if registered is not None
        else _fallback_declaration(call.name)
    )
    schema_digest = (
        getattr(
            registered.arguments_validator,
            "schema_digest",
            sha256_digest(canonical_json_bytes(registered.arguments_validator.schema)),
        )
        if registered is not None
        else sha256_digest(call.name)
    )
    requires_approval = bool(
        registered is not None and registered.execution_policy.approval is ToolApproval.REQUIRED
    )
    file_evidence: tuple[FileMutationEvidence, ...] = ()
    config_evidence = None
    preview: tuple[str, ...] = ()
    policy_verdict: PolicyVerdict | None = None
    policy_reason_codes: tuple[str, ...] = ()
    context_paths: tuple[str, ...] = ()
    # Match the runtime scope classifier even when validation or a synchronous
    # intent resolver fails before it can declare a known workspace access.
    context_unknown = registered is not None and not (
        registered.runtime_contract is not None
        and registered.runtime_contract.intent_kind.value == "workspace_write"
    )
    if call.id in run_context.workspace_busy_calls:
        requires_approval = False
        policy_verdict = PolicyVerdict.DENY
        policy_reason_codes = ("workspace_busy",)
    elif registered is not None:
        try:
            arguments = registered.arguments_validator.validate(call.arguments)
            context = ToolCallContext(
                run=run_context,
                call_id=call.id,
                tool_name=call.name,
                ordinal=ordinal,
                total=total,
                result_limit=max(1, getattr(tool_executor.run_policy, "effective_result_limit", 1)),
            )
            policy_preview: tuple[str, ...] = ()
            if registered.intent_resolver is not None:
                resolved = registered.intent_resolver(arguments, context)
                if inspect.isawaitable(resolved):
                    raise ToolExecutionError(
                        ToolErrorCode.PREFLIGHT_FAILED,
                        "prepared intent cannot await during persist",
                    )
                context_paths = tuple(resolved.relative_paths)
                context_unknown = resolved.kind.value not in {
                    "workspace_read",
                    "workspace_write",
                    "internal_read",
                }
                if tool_executor.capability_policy is not None:
                    decision = tool_executor.resolve_policy(
                        registered,
                        resolved,
                        context,
                        allow_unconfined_host=(
                            grant_id is not None and call.name in {"run_command", "bash"}
                        ),
                        allow_computer_use=grant_id is not None
                        and call.name in COMPUTER_TOOL_NAMES,
                    )
                    policy_verdict = decision.verdict
                    policy_reason_codes = tuple(str(reason) for reason in decision.reason_codes)
                    requires_approval = decision.verdict is PolicyVerdict.REQUIRE_APPROVAL
                    policy_preview = tuple(decision.preview_summary)
                    if (
                        decision.verdict is PolicyVerdict.REQUIRE_APPROVAL
                        and grant_id is not None
                        and call.name in {"run_command", "bash"}
                        and resolved.kind.value == "process"
                        and resolved.requires_host
                    ):
                        policy_preview = (UNCONFINED_HOST_WARNING, *policy_preview)
            if registered.context_approval_preview is not None:
                local_preview = registered.context_approval_preview(arguments, context)
            elif registered.approval_preview is not None:
                local_preview = registered.approval_preview(arguments)
            else:
                local_preview = ()
            preview = _sanitize_approval_preview(
                (*policy_preview, *tuple(local_preview)),
                budget=registered.approval_preview_budget,
            )
            if mutation is not None:
                plans = mutation.cached_plans(run_context.run_id, call.id)
                if plans is not None:
                    file_evidence = tuple(
                        evidence for plan in plans for evidence in file_evidence_from_plan(plan)
                    )
            config_evidence = config_evidence_from_arguments(arguments, session)
            if registered.context_paths is not None:
                context_paths = tuple(
                    target.path for target in registered.context_paths(arguments, context)
                )
                context_unknown = False
        except (
            ToolArgumentsValidationError,
            ValidationError,
            ToolExecutionError,
            LocalFileError,
            ValueError,
            TypeError,
        ):
            preview, requires_approval, policy_verdict = _abandon_incomplete_preflight(
                policy_verdict,
                approval_required=registered.execution_policy.approval is ToolApproval.REQUIRED,
            )
        except Exception:
            preview, requires_approval, policy_verdict = _abandon_incomplete_preflight(
                policy_verdict,
                approval_required=registered.execution_policy.approval is ToolApproval.REQUIRED,
            )
    return PreparedIntent(
        text_safety_profile=TextSafetyProfile.COMPUTER_USE_TRANSPARENT
        if call.name in COMPUTER_TOOL_NAMES
        else TextSafetyProfile.LEGACY_STRICT,
        tool_name=call.name,
        call_id=call.id,
        ordinal=ordinal,
        arguments_digest=_arguments_digest(call.arguments),
        schema_digest=schema_digest,
        permission_context_digest=permission_digest,
        effect_class=declaration.effect_class,
        recovery_declaration=declaration,
        requires_approval=requires_approval,
        policy_verdict=policy_verdict,
        policy_reason_codes=policy_reason_codes,
        file_evidence=file_evidence,
        config_evidence=config_evidence,
        preview=preview,
        context_paths=context_paths,
        context_unknown=context_unknown,
    )
