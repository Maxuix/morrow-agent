"""Runtime for the one-shot CLI command and its versioned JSONL output."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

import typer

from morrow.adapters.local.sandbox import default_sandbox_backend
from morrow.application.command_catalog import validate_headless_prompt
from morrow.application.orchestrator import DispatchResult
from morrow.bootstrap import (
    bind_offline_workflow_tools,
    build_application,
    build_session_application,
)
from morrow.core.application import ApplicationError
from morrow.core.capabilities import PermissionPreset, PermissionProfile
from morrow.core.credentials import CredentialAccessError
from morrow.core.models import AgentEvent, GenerationOptions
from morrow.core.store import StorageError
from morrow.interfaces.headless_diagnostics import HeadlessDiagnostics
from morrow.services.workspace import WorkspaceError, WorkspaceWriterLock


class HeadlessApprovalPort:
    """Fail-closed approval adapter for the non-interactive one-shot command."""

    def __init__(self) -> None:
        self.needs_approval = False

    async def request(self, _request) -> None:
        self.needs_approval = True
        return None


def _headless_dump(value):
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(key): _headless_dump(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_headless_dump(item) for item in value]
    return value


def _headless_echo(kind: str, **payload) -> None:
    record = {"schema_version": 2, "kind": kind, **payload}
    typer.echo(
        json.dumps(
            record,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    )


@dataclass(frozen=True)
class _HeadlessStreamResult:
    terminal_event: AgentEvent | None = None
    dispatch: DispatchResult | None = None
    started_turn_id: str | None = None
    started_session_id: str | None = None
    failed: bool = False
    cancelled: bool = False


@dataclass(frozen=True)
class _HeadlessOutcome:
    outcome: str
    stop_reason: str | None
    exit_code: int


_HEADLESS_STDERR_DESCRIPTIONS: dict[str, str] = {
    "unconfirmed": (
        "run completion is unconfirmed by matching observation and terminal metrics; "
        "check recorded run state before retrying"
    ),
    "post_turn_error": (
        "turn was submitted or completed before post-turn dispatch or finalization failed; "
        "check recorded results before retrying"
    ),
    "post_turn_cancelled": (
        "turn was submitted or completed before cancellation; check recorded results before retrying"
    ),
    "cancelled": "headless run was cancelled before turn completion",
    "error": "headless run ended before a normal stop",
    "failed": "headless run ended without a stop finish reason",
}


def _emit_headless_outcome_stderr(outcome: str, detail: str | None = None) -> None:
    message = detail or _HEADLESS_STDERR_DESCRIPTIONS.get(outcome)
    if message:
        typer.echo(f"headless_outcome={outcome}: {message}", err=True)
    else:
        typer.echo(f"headless_outcome={outcome}", err=True)


def _resolve_headless_outcome(
    *,
    terminal_event: AgentEvent | None,
    started_turn_id: str | None,
    finish_reason: object,
    metrics: dict | None,
    observation_failed: bool,
    unconfirmed_run: bool,
    dispatch_degraded: bool,
    stream_failed: bool,
    cancelled: bool,
    needs_approval: bool,
) -> _HeadlessOutcome:
    stop_reason = None
    if isinstance(metrics, dict):
        stop_reason = _safe_stop_reason(metrics.get("stop_code")) or _safe_stop_reason(
            metrics.get("finish_reason")
        )
    if stop_reason is None and terminal_event is not None:
        stop_reason = _safe_stop_reason(
            terminal_event.payload.get("stop_code")
        ) or _safe_stop_reason(finish_reason)
    if stop_reason is None and (stream_failed or cancelled):
        stop_reason = "cancelled" if cancelled else "error"
    if terminal_event is not None:
        if cancelled:
            stop_reason = "post_turn_cancelled"
        elif stream_failed:
            stop_reason = "post_turn_error"
    if needs_approval and not stream_failed and not cancelled:
        stop_reason = "needs_approval"

    if needs_approval and not stream_failed and not cancelled:
        outcome = "needs_approval"
    elif terminal_event is not None:
        if cancelled:
            outcome = "post_turn_cancelled"
        elif stream_failed or dispatch_degraded:
            outcome = "post_turn_error"
        elif observation_failed or unconfirmed_run or metrics is None:
            outcome = "unconfirmed"
        elif finish_reason != metrics.get("finish_reason"):
            outcome = "unconfirmed"
        elif finish_reason == "stop" and metrics.get("finish_reason") == "stop":
            outcome = "succeeded"
        else:
            outcome = "failed"
    else:
        if cancelled:
            outcome = "post_turn_cancelled" if started_turn_id is not None else "cancelled"
        elif stream_failed or dispatch_degraded:
            outcome = "post_turn_error" if started_turn_id is not None else "error"
        else:
            outcome = "unconfirmed"

    return _HeadlessOutcome(
        outcome=outcome,
        stop_reason=stop_reason,
        exit_code=0 if outcome == "succeeded" else 2,
    )


def _safe_stop_reason(value) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    if any(character.isspace() for character in value):
        return None
    if not value.replace("_", "").isalnum():
        return None
    return value


async def _headless_stream(
    session_app,
    prompt: str,
    *,
    reasoning_effort: str | None = None,
    run_timeout_seconds: float | None = None,
    diagnostics: HeadlessDiagnostics | None = None,
) -> _HeadlessStreamResult:
    if run_timeout_seconds is not None:
        session_app.orchestrator.run_timeout_seconds = run_timeout_seconds
    if reasoning_effort is not None:
        prepare_options = session_app.orchestrator.prepare_options

        def prepare_with_reasoning(key):
            options = dict(prepare_options(key)) if prepare_options is not None else {}
            generation = GenerationOptions.model_validate(options.get("generation") or {})
            options["generation"] = GenerationOptions.model_validate(
                {**generation.model_dump(), "reasoning_effort": reasoning_effort}
            )
            return options

        session_app.orchestrator.prepare_options = prepare_with_reasoning
    terminal_event = None
    dispatch = None
    started_turn_id = None
    started_session_id = None
    try:
        async for item in session_app.orchestrator.stream(prompt, interpret_commands=False):
            if isinstance(item, AgentEvent):
                _headless_echo(
                    "agent_event",
                    event=_headless_dump(item),
                )
                if diagnostics is not None:
                    try:
                        diagnostics.record_event(item)
                    except Exception as exc:
                        typer.echo(f"headless diagnostics stopped: {type(exc).__name__}", err=True)
                        diagnostics = None
                if item.type == "turn.started":
                    started_turn_id = item.turn_id
                    started_session_id = item.session_id
                if item.type == "turn.completed":
                    terminal_event = item
            elif isinstance(item, DispatchResult):
                dispatch = item
    except asyncio.CancelledError:
        if diagnostics is not None:
            try:
                diagnostics.snapshot()
            except Exception:
                pass
        return _HeadlessStreamResult(
            terminal_event=terminal_event,
            dispatch=dispatch,
            started_turn_id=started_turn_id,
            started_session_id=started_session_id,
            failed=terminal_event is None,
            cancelled=True,
        )
    except Exception as exc:
        if diagnostics is not None:
            try:
                diagnostics.record_error(exc, "headless_stream")
                diagnostics.snapshot()
            except Exception:
                pass
        return _HeadlessStreamResult(
            terminal_event=terminal_event,
            dispatch=dispatch,
            started_turn_id=started_turn_id,
            started_session_id=started_session_id,
            # A committed Turn can still be followed by failed dispatch or
            # outcome finalization. Its metrics remain valid, but the headless
            # invocation must not report success for the whole operation.
            failed=True,
            cancelled=False,
        )
    return _HeadlessStreamResult(
        terminal_event=terminal_event,
        dispatch=dispatch,
        started_turn_id=started_turn_id,
        started_session_id=started_session_id,
    )


def _headless_ids(session_app, terminal_event):
    if terminal_event is None:
        # Slash commands, preflight failures and stream failures do not admit a
        # new AgentRun. Never attribute their terminal record to a previous one.
        return None, None, None, None
    session = getattr(session_app, "session", None)
    persistence = getattr(session_app, "persistence", None)
    committer = getattr(session, "committer", None)
    session_id = getattr(session, "session_id", None)
    agent_run_id = getattr(persistence, "current_agent_run_id", None) or getattr(
        committer, "current_agent_run_id", None
    )
    task_run_id = getattr(persistence, "current_task_run_id", None) or getattr(
        committer, "current_task_run_id", None
    )
    turn_id = getattr(persistence, "current_turn_id", None) or getattr(
        committer, "current_turn_id", None
    )
    if terminal_event is not None:
        session_id = session_id or terminal_event.session_id
        turn_id = turn_id or terminal_event.turn_id
    return session_id, task_run_id, agent_run_id, turn_id


def _headless_terminal_record(
    session_app,
    terminal_event,
    dispatch: DispatchResult | None,
    *,
    stream_failed: bool = False,
    cancelled: bool = False,
    started_turn_id: str | None = None,
    started_session_id: str | None = None,
    needs_approval: bool = False,
) -> bool:
    # A stream that never started a turn must not inherit the previous run.
    if terminal_event is None and started_turn_id is None:
        session_id = task_run_id = agent_run_id = turn_id = None
    elif terminal_event is not None:
        session_id, task_run_id, agent_run_id, turn_id = _headless_ids(session_app, terminal_event)
    else:
        session_id = started_session_id
        turn_id = started_turn_id
        task_run_id = None
        persistence = getattr(session_app, "persistence", None)
        committer = getattr(getattr(session_app, "session", None), "committer", None)
        candidate = getattr(persistence, "current_agent_run_id", None) or getattr(
            committer, "current_agent_run_id", None
        )
        agent_run_id = candidate if isinstance(candidate, str) else None
    observation = None
    observation_failed = False
    api = getattr(session_app, "api", None)
    if agent_run_id is not None and api is not None:
        getter = getattr(api, "get_agent_run_observation", None)
        if callable(getter):
            try:
                observation = getter(agent_run_id)
            except Exception:
                observation_failed = True
                observation = None
    observation_payload = _headless_dump(observation) or {}
    expected_turn_id = started_turn_id or (terminal_event.turn_id if terminal_event else None)
    expected_session_id = started_session_id or (
        terminal_event.session_id if terminal_event else None
    )
    unconfirmed_run = expected_turn_id is not None and (
        observation_payload.get("turn_id") != expected_turn_id
        or observation_payload.get("session_id") != expected_session_id
        or observation_payload.get("agent_run_id") != agent_run_id
    )
    if unconfirmed_run:
        # A stale or unavailable observation cannot confirm an AgentRun ID.
        observation_payload = {}
        agent_run_id = None
        task_run_id = None
        session_id = expected_session_id
        turn_id = expected_turn_id
    elif observation_payload:
        session_id = observation_payload.get("session_id", session_id)
        task_run_id = observation_payload.get("task_run_id", task_run_id)
        agent_run_id = observation_payload.get("agent_run_id", agent_run_id)
        turn_id = observation_payload.get("turn_id", turn_id)
    metrics = observation_payload.get("terminal_metrics")
    if not isinstance(metrics, dict):
        metrics = None
    requests = observation_payload.get("requests")
    if isinstance(requests, list):
        request_count = len(requests)
    elif isinstance(metrics, dict) and isinstance(metrics.get("model_attempts"), int):
        request_count = metrics.get("model_attempts")
    else:
        request_count = None
    finish_reason = terminal_event.payload.get("finish_reason") if terminal_event else None
    dispatch_degraded = bool(getattr(dispatch, "degraded", False))
    decision = _resolve_headless_outcome(
        terminal_event=terminal_event,
        started_turn_id=started_turn_id,
        finish_reason=finish_reason,
        metrics=metrics,
        observation_failed=observation_failed,
        unconfirmed_run=unconfirmed_run,
        dispatch_degraded=dispatch_degraded,
        stream_failed=stream_failed,
        cancelled=cancelled,
        needs_approval=needs_approval,
    )
    fingerprint = None
    if agent_run_id is not None and api is not None and not unconfirmed_run:
        getter = getattr(api, "get_agent_run_fingerprint", None)
        if callable(getter):
            try:
                fingerprint = getter(agent_run_id)
            except Exception:
                pass
    if decision.outcome not in {"succeeded", "needs_approval"}:
        _emit_headless_outcome_stderr(decision.outcome)
    _headless_echo(
        "run.completed",
        agent_run_id=agent_run_id,
        session_id=session_id,
        task_run_id=task_run_id,
        turn_id=turn_id,
        metrics=metrics,
        request_count=request_count,
        stop_reason=decision.stop_reason,
        fingerprint=fingerprint,
        invocation_outcome=decision.outcome,
    )
    return decision.exit_code == 0


def run(
    *,
    prompt: str,
    workspace: Path,
    state_root: Path | None,
    permission_mode: PermissionPreset,
    resume_session_id: str | None,
    reasoning_effort: str | None,
    run_timeout_seconds: float | None,
    diagnostic_log: Path | None,
) -> None:
    if (prompt_error := validate_headless_prompt(prompt)) is not None:
        _emit_headless_outcome_stderr("start_rejected", prompt_error)
        raise typer.Exit(code=2)
    if permission_mode is PermissionPreset.AUTO_SANDBOXED:
        capability = default_sandbox_backend().probe()
        if not capability.supported:
            _emit_headless_outcome_stderr(
                "start_rejected",
                f"Auto Sandboxed 不可用（{capability.reason}）；不会回退到 Host 执行。",
            )
            raise typer.Exit(code=2)

    try:
        application = build_application(state_root=state_root)
        resolution = application.workspace_service.resolve(workspace)
        if resolution.status != "existing" or resolution.identity is None:
            _emit_headless_outcome_stderr(
                "start_rejected",
                "headless run requires an already registered workspace; interactive confirmation is disabled",
            )
            raise typer.Exit(code=2)
        identity = resolution.identity
        expectation = (
            application.workspace_service.capture_identity_expectation(
                identity, input_path=workspace
            )
            if hasattr(application.workspace_service, "capture_identity_expectation")
            else None
        )
        with WorkspaceWriterLock(application.data_root, identity.workspace_id):
            if expectation is not None:
                identity = application.workspace_service.verify_locked_identity(expectation)
            approval_port = HeadlessApprovalPort()
            session_app = build_session_application(
                app=application,
                identity=identity,
                approval_port=approval_port,
                permission_profile=PermissionProfile.from_preset(permission_mode),
                resume_session_id=resume_session_id,
                headless=True,
            )
            if resume_session_id is not None:
                bind_offline_workflow_tools(session_app, application, identity)
            try:
                diagnostics = (
                    HeadlessDiagnostics(diagnostic_log, session_app) if diagnostic_log else None
                )
            except OSError as exc:
                typer.echo(f"headless diagnostics unavailable: {type(exc).__name__}", err=True)
                diagnostics = None
            try:
                streamed = asyncio.run(
                    _headless_stream(
                        session_app,
                        prompt,
                        reasoning_effort=reasoning_effort,
                        run_timeout_seconds=run_timeout_seconds,
                        diagnostics=diagnostics,
                    )
                )
            except KeyboardInterrupt:
                streamed = _HeadlessStreamResult(failed=True, cancelled=True)
            except Exception as exc:
                if diagnostics is not None:
                    try:
                        diagnostics.record_error(exc, "headless_runner")
                    except Exception:
                        pass
                streamed = _HeadlessStreamResult(failed=True)
            if (streamed.failed or streamed.cancelled) and diagnostics is not None:
                try:
                    diagnostics.record_headless_failure("stream_incomplete")
                except OSError:
                    pass
            try:
                success = _headless_terminal_record(
                    session_app,
                    streamed.terminal_event,
                    streamed.dispatch,
                    stream_failed=streamed.failed,
                    cancelled=streamed.cancelled,
                    started_turn_id=streamed.started_turn_id,
                    started_session_id=streamed.started_session_id,
                    needs_approval=approval_port.needs_approval,
                )
            except Exception as exc:
                if diagnostics is not None:
                    try:
                        diagnostics.record_error(exc, "headless_terminal")
                        diagnostics.record_headless_failure("terminal_observation_unavailable")
                    except Exception:
                        pass
                _emit_headless_outcome_stderr(
                    "unconfirmed", "headless run observation is unavailable"
                )
                success = False
            finally:
                if diagnostics is not None:
                    try:
                        diagnostics.close()
                    except Exception:
                        pass
    except typer.Exit:
        raise
    except (CredentialAccessError, StorageError, WorkspaceError, ApplicationError, ValueError):
        _emit_headless_outcome_stderr("start_rejected", "headless run could not start safely")
        raise typer.Exit(code=2) from None
    except Exception:
        _emit_headless_outcome_stderr("start_rejected", "headless run could not start safely")
        raise typer.Exit(code=2) from None
    raise typer.Exit(code=0 if success else 2)
