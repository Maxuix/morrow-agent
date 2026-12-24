"""Host command classification, redaction, and bounded result projection."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shlex
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from morrow.adapters.local.process import HostProcessAdapter, ProcessAdapterError
from morrow.adapters.local.shell import PinnedShell, pinned_shell_of
from morrow.core.artifacts import ARTIFACT_MAX_BYTES
from morrow.core.capabilities import (
    OperationIntent,
    OperationKind,
    ToolRunContext,
)
from morrow.core.command_observation import CommandObservation, ObservedFile
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.core.local_tools import (
    CommandRequest,
    CommandResult,
    CommandStatus,
    TrackedCommandView,
    TrackedLifecycle,
)
from morrow.core.models import ToolEffect, utc_now
from morrow.core.runtime_policy import (
    FOREGROUND_COMMAND_MAX_SECONDS,
    FOREGROUND_COMMAND_MIN_SECONDS,
)
from morrow.core.validation import (
    VALIDATION_FLAGS,
    VALIDATION_FORWARDED_FLAGS,
    VALIDATION_OPTION_PREFIXES,
    match_validator_action,
)
from morrow.runtime.truncation import (
    PI_DEFAULT_MAX_BYTES,
    PI_DEFAULT_MAX_LINES,
    truncate_tail,
)
from morrow.services.command_observation import scan
from morrow.services.files import LocalFileError, WorkspaceFileService
from morrow.services.tracked_process import TrackedProcessError, TrackedProcessRegistry

MAX_COMMAND_OUTPUT_BYTES = 8 * 1024
MAX_COMMAND_RESULT_BYTES = 16 * 1024
MAX_COMMAND_PREVIEW_CHARS = 180
_SHELL_INTERPRETERS = frozenset({"sh", "bash", "zsh", "ksh", "dash", "fish"})
_MAX_SHELL_CHARS = 16 * 1024
_MAX_ARGV_ENTRY_CHARS = 4096
_NOT_STARTED = "命令未启动，进程没有执行"


class ProcessServiceError(RuntimeError):
    """Stable local process-service failure."""

    def __init__(self, code: str, message: str, *, fingerprint: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.fingerprint = fingerprint


@dataclass(frozen=True)
class CommandPlan:
    request: CommandRequest
    cwd: Path
    cwd_relative: str
    argv: tuple[str, ...] | None
    shell: str | None
    command_class: str
    validation_kind: str | None = None
    validation_scope: str | None = None
    read_only_observation: bool = False


@dataclass(frozen=True)
class PreparedBash:
    """One bash tool call after admission.

    Foreground and start carry a command plan. Poll and stop carry only the
    execution id and read positions; they never contain a command.
    """

    action: Literal["foreground", "start", "poll", "stop"]
    plan: CommandPlan | None = None
    lifecycle: TrackedLifecycle = TrackedLifecycle.TASK
    execution_id: str | None = None
    output_offset: int = 0
    stderr_offset: int = 0


@dataclass(frozen=True)
class BashExecution:
    """Tool-facing result. Tracked calls do not invent a finished-command fact."""

    payload: CommandResult | TrackedCommandView
    facts: tuple = ()
    artifact: bytes | None = None


class SecretRedactor:
    """Redact only exact credentials owned by Morrow."""

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        unique = sorted({value for value in secrets if len(value) >= 4}, key=len, reverse=True)
        self._exact = tuple(unique)
        self.secret_bytes = tuple(value.encode("utf-8") for value in unique)
        self.max_secret_length = max((len(value) for value in self.secret_bytes), default=0)

    def redact(self, raw: bytes) -> tuple[str, tuple[str, ...], int]:
        invalid_utf8 = False
        text = raw.decode("utf-8", errors="replace")
        if "\ufffd" in text:
            invalid_utf8 = True
        count = 0
        flags: list[str] = []
        for secret in self._exact:
            occurrences = text.count(secret)
            if occurrences:
                count += occurrences
                flags.append("exact_secret")
                text = text.replace(secret, "<redacted>")
        if invalid_utf8:
            flags.append("invalid_utf8")
        return text, tuple(dict.fromkeys(flags)), count

    def release_cut(self, text: str, hold_chars: int) -> int:
        """Largest cut at or before ``len(text) - hold_chars`` with no secret straddling it.

        Exact matching can only redact a whole secret, so a cut that leaves a
        secret head in the releasable prefix would leak that fragment.  Move the
        cut back before the start of any straddling secret; the extra held text
        is still released (and redacted) once the whole secret has arrived.
        """

        cut = len(text) - hold_chars
        while cut > 0:
            adjusted = False
            for secret in self._exact:
                for width in range(min(len(secret) - 1, cut), 0, -1):
                    if text[cut - width : cut] == secret[:width]:
                        cut -= width
                        adjusted = True
                        break
                if adjusted:
                    break
            if not adjusted:
                return cut
        return cut


_STREAM_HOLD_CHARS = 64


class ProcessExecutionService:
    """Prepare and execute an explicitly requested, approval-gated Host command."""

    def _stream_hold_chars(self) -> int:
        """Hold back at least one whole longest secret so split secrets stay hidden."""

        return max(_STREAM_HOLD_CHARS, self.redactor.max_secret_length)

    def _incremental_redacted_listener(self, listener):
        """Wrap a realtime output sink with exact-secret redaction (P4.3).

        A bounded tail is held back so secrets split across chunks stay
        hidden; on stream end the remainder is redacted and released.
        """
        hold_chars = self._stream_hold_chars()
        hold = {"stdout": "", "stderr": ""}

        def emit(stream_name: str, text: str) -> None:
            if text == "":
                # End-of-stream signal: flush the bounded held remainder.
                if hold[stream_name]:
                    redacted, _, _ = self.redactor.redact(
                        hold[stream_name].encode("utf-8", errors="replace")
                    )
                    hold[stream_name] = ""
                    if redacted:
                        listener(stream_name, redacted)
                return
            pending = hold[stream_name] + text
            if len(pending) <= hold_chars:
                hold[stream_name] = pending
                return
            cut = self.redactor.release_cut(pending, hold_chars)
            if cut <= 0:
                hold[stream_name] = pending
                return
            releasable = pending[:cut]
            hold[stream_name] = pending[cut:]
            redacted, _, _ = self.redactor.redact(releasable.encode("utf-8", errors="replace"))
            if redacted:
                listener(stream_name, redacted)

        return emit

    def __init__(
        self,
        files: WorkspaceFileService,
        *,
        adapter: HostProcessAdapter | None = None,
        secrets: tuple[str, ...] = (),
        environment: Mapping[str, str] | None = None,
        requires_host: bool = True,
        requires_sandbox: bool = False,
        foreground_timeout_seconds: float = FOREGROUND_COMMAND_MAX_SECONDS,
        tracked: TrackedProcessRegistry | None = None,
    ) -> None:
        self.files = files
        self.adapter = adapter or HostProcessAdapter()
        self.shell: PinnedShell = pinned_shell_of(self.adapter)
        self.redactor = SecretRedactor(secrets)
        self.environment = dict(environment or os.environ)
        self.requires_host = requires_host
        self.requires_sandbox = requires_sandbox
        if (
            isinstance(foreground_timeout_seconds, bool)
            or not isinstance(foreground_timeout_seconds, (int, float))
            or not math.isfinite(foreground_timeout_seconds)
            or not 0 < foreground_timeout_seconds <= FOREGROUND_COMMAND_MAX_SECONDS
        ):
            raise ValueError("foreground command timeout is outside the code ceiling")
        self.foreground_timeout_seconds = float(foreground_timeout_seconds)
        self.tracked = tracked if tracked is not None else TrackedProcessRegistry()
        self._bash: dict[tuple[str, str], PreparedBash] = {}

    def preflight(self, request: CommandRequest) -> CommandPlan:
        if request.timeout_seconds > self.foreground_timeout_seconds:
            raise ProcessServiceError(
                "invalid_timeout",
                foreground_timeout_message(self.foreground_timeout_seconds),
            )
        try:
            resolved = self.files.preflight_directory(request.cwd)
        except LocalFileError as exc:
            raise ProcessServiceError(exc.code, exc.message) from exc
        if request.shell is not None:
            command_class, tokens, shell_script = self._admit_shell(request)
        else:
            command_class, tokens, shell_script = self._admit_argv(request)
        validation_kind, validation_scope = _recognized_validation(
            tokens,
            files=self.files,
            cwd_relative=resolved.relative_path,
            shell=request.shell is not None,
            shell_script=shell_script,
            shell_source=request.shell,
        )
        return CommandPlan(
            request=request,
            cwd=resolved.target,
            cwd_relative=resolved.relative_path,
            argv=request.argv,
            shell=request.shell,
            command_class=command_class,
            validation_kind=validation_kind,
            validation_scope=validation_scope,
            read_only_observation=(
                type(self.adapter) is HostProcessAdapter
                and _read_only_observation(
                    tokens,
                    cwd=resolved.target,
                    path=self._minimal_environment().get("PATH"),
                    shell_source=request.shell,
                    shell=self.shell,
                )
            ),
        )

    def _admit_argv(self, request: CommandRequest) -> tuple[str, tuple[str, ...], str | None]:
        """Accept argv when the command name is non-empty. Later args may be empty."""

        argv = request.argv or ()
        if not argv or not argv[0]:
            raise _invalid_command(request, "命令名不能为空")
        if any("\x00" in value or len(value) > _MAX_ARGV_ENTRY_CHARS for value in argv):
            raise _invalid_command(request, "命令参数超出边界")
        shell_script = _shell_script(argv)
        return (
            _command_class(argv[0], shell=shell_script is not None),
            argv,
            shell_script,
        )

    def _admit_shell(self, request: CommandRequest) -> tuple[str, tuple[str, ...], str | None]:
        """Admit a shell script after boundary checks, without parsing it as argv.

        Tokenization failure and shell metacharacters stay on the process
        permission path as ``shell`` or ``unknown``. They are not rejected, and
        they are not recognized as a validator.
        """

        source = request.shell or ""
        if "\x00" in source or len(source) > _MAX_SHELL_CHARS or not source.strip():
            raise _invalid_command(request, "命令为空或超出边界")
        if not self.shell.available:
            raise _invalid_command(request, "当前环境没有可用的 shell")
        command_class, words = _classify_shell(source)
        if words is None:
            return command_class, (), None
        return command_class, words, None

    def cache_bash(self, run_id: str, call_id: str, prepared: PreparedBash) -> None:
        self._bash[(run_id, call_id)] = prepared

    def cached_bash(self, run_id: str, call_id: str) -> PreparedBash | None:
        return self._bash.get((run_id, call_id))

    def discard_bash(self, run_id: str, call_id: str) -> None:
        self._bash.pop((run_id, call_id), None)

    def approval_command(self, plan: CommandPlan) -> str:
        """Render one terminal-only bounded command preview with credential redaction."""

        rendered = shlex.join(plan.argv) if plan.argv is not None else plan.shell or ""
        redacted, _, _ = self.redactor.redact(rendered.encode("utf-8", errors="replace"))
        single_line = redacted.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
        if len(single_line) > MAX_COMMAND_PREVIEW_CHARS:
            return single_line[: MAX_COMMAND_PREVIEW_CHARS - 1] + "…"
        return single_line

    def intent(self, plan: CommandPlan) -> OperationIntent:
        return OperationIntent(
            kind=OperationKind.PROCESS,
            effect=ToolEffect.NONE,
            relative_paths=(plan.cwd_relative,),
            command_class=plan.command_class,
            requires_host=self.requires_host,
            requires_sandbox=self.requires_sandbox,
            preview_summary=self._preview_summary(plan),
        )

    def _preview_summary(self, plan: CommandPlan) -> tuple[str, ...]:
        lines = [
            "原生沙箱进程（临时快照）" if self.requires_sandbox else "非沙箱宿主进程",
            f"命令类别：{plan.command_class}",
        ]
        if plan.shell is not None and self.shell.path:
            version = self.shell.version or self.shell.family
            lines.append(f"Shell：{self.shell.path} {version}")
        lines.extend(
            (
                f"工作目录：{plan.cwd_relative}",
                f"超时上限：{plan.request.timeout_seconds:g} 秒",
                (
                    "真实工作空间不会以可写方式暴露；命令修改仅保留在临时快照"
                    if self.requires_sandbox
                    else "命令以当前用户权限运行"
                ),
            )
        )
        return tuple(lines)

    async def execute(
        self,
        plan: CommandPlan,
        *,
        result_limit: int,
        run: ToolRunContext,
        call_id: str,
        tool_name: str,
        ordinal: int,
        approval_verdict,
        truncation_max_bytes: int | None = None,
        truncation_max_lines: int | None = None,
    ) -> tuple[CommandResult, object]:
        result, fact, _ = await self.execute_with_artifact(
            plan,
            result_limit=result_limit,
            run=run,
            call_id=call_id,
            tool_name=tool_name,
            ordinal=ordinal,
            approval_verdict=approval_verdict,
            truncation_max_bytes=truncation_max_bytes,
            truncation_max_lines=truncation_max_lines,
        )
        return result, fact

    async def execute_with_artifact(
        self,
        plan: CommandPlan,
        *,
        result_limit: int,
        run: ToolRunContext,
        call_id: str,
        tool_name: str,
        ordinal: int,
        approval_verdict,
        truncation_max_bytes: int | None = None,
        truncation_max_lines: int | None = None,
        output_listener=None,
    ) -> tuple[CommandResult, object, bytes]:
        environment = self._minimal_environment()
        pi_truncation = truncation_max_bytes is not None or truncation_max_lines is not None
        if truncation_max_bytes is not None and (
            isinstance(truncation_max_bytes, bool)
            or not isinstance(truncation_max_bytes, int)
            or not 1 <= truncation_max_bytes <= PI_DEFAULT_MAX_BYTES
        ):
            raise ProcessServiceError("invalid_limit", "命令输出字节限制超出边界")
        if truncation_max_lines is not None and (
            isinstance(truncation_max_lines, bool)
            or not isinstance(truncation_max_lines, int)
            or not 1 <= truncation_max_lines <= PI_DEFAULT_MAX_LINES
        ):
            raise ProcessServiceError("invalid_limit", "命令输出行数限制超出边界")
        max_bytes = PI_DEFAULT_MAX_BYTES if truncation_max_bytes is None else truncation_max_bytes
        max_lines = PI_DEFAULT_MAX_LINES if truncation_max_lines is None else truncation_max_lines
        output_limit = min(
            max_bytes if pi_truncation else MAX_COMMAND_OUTPUT_BYTES, max(1, result_limit)
        )
        paths = plan.request.observe_paths
        started_at = utc_now()
        before = (
            await asyncio.to_thread(
                scan,
                self.files,
                paths,
                secrets=self.redactor.secret_bytes,
                sandbox=self.requires_sandbox,
            )
            if paths
            else ()
        )
        try:
            if hasattr(self.adapter, "run_identity"):
                self.adapter.run_identity = (run.run_id, call_id)
            output = await self.adapter.run(
                argv=plan.argv,
                shell=plan.shell,
                cwd=plan.cwd,
                timeout_seconds=plan.request.timeout_seconds,
                environment=environment,
                output_limit=output_limit,
                redaction_overlap=self.redactor.max_secret_length,
                output_listener=(
                    self._incremental_redacted_listener(output_listener)
                    if output_listener is not None
                    else None
                ),
            )
        except ProcessAdapterError as exc:
            raise ProcessServiceError(exc.code, exc.message) from exc
        after = (
            await asyncio.to_thread(
                scan,
                self.files,
                paths,
                secrets=self.redactor.secret_bytes,
                sandbox=self.requires_sandbox,
            )
            if paths
            else ()
        )
        observation = (
            CommandObservation(
                started_at=started_at,
                finished_at=utc_now(),
                files=tuple(
                    ObservedFile(path=p, before=a, after=b)
                    for p, a, b in zip(paths, before, after, strict=True)
                ),
            )
            if paths
            else None
        )
        stdout, stdout_flags, stdout_redactions = self.redactor.redact(output.stdout_tail)
        stderr, stderr_flags, stderr_redactions = self.redactor.redact(output.stderr_tail)
        sandbox_change_set = getattr(self.adapter, "last_change_set", None)
        if sandbox_change_set is not None:
            run.retain_change_set(sandbox_change_set.change_set_id, sandbox_change_set)
        if pi_truncation:
            stdout_truncation = truncate_tail(stdout, max_lines=max_lines, max_bytes=output_limit)
            stderr_truncation = truncate_tail(stderr, max_lines=max_lines, max_bytes=output_limit)
            stdout = stdout_truncation.content
            stderr = stderr_truncation.content
        else:
            stdout = _tail_text(stdout, output_limit)
            stderr = _tail_text(stderr, output_limit)
        flags = tuple(dict.fromkeys((*stdout_flags, *stderr_flags)))
        redaction_count = stdout_redactions + stderr_redactions
        result = CommandResult(
            status=output.status,
            exit_code=output.returncode if output.status is CommandStatus.EXITED else None,
            signal=-output.returncode if output.status is CommandStatus.SIGNALED else None,
            stdout=stdout,
            stderr=stderr,
            stdout_original_bytes=output.stdout_original_bytes,
            stdout_original_lines=output.stdout_original_lines,
            stderr_original_bytes=output.stderr_original_bytes,
            stderr_original_lines=output.stderr_original_lines,
            stdout_truncated=output.stdout_truncated
            or (pi_truncation and stdout_truncation.truncated),
            stderr_truncated=output.stderr_truncated
            or (pi_truncation and stderr_truncation.truncated),
            output_truncated=(
                output.stdout_truncated
                or output.stderr_truncated
                or (pi_truncation and stdout_truncation.truncated)
                or (pi_truncation and stderr_truncation.truncated)
            ),
            duration_ms=output.duration_ms,
            command_class=plan.command_class,
            cwd=plan.cwd_relative,
            redaction_flags=flags,
            redaction_count=redaction_count,
            sandbox_change_set_id=(
                sandbox_change_set.change_set_id if sandbox_change_set is not None else None
            ),
            sandbox_changed_paths=(
                sandbox_change_set.changed_paths if sandbox_change_set is not None else ()
            ),
            sandbox_changes_truncated=(
                sandbox_change_set.truncated if sandbox_change_set is not None else False
            ),
        )
        result = self._fit_result(result, result_limit)
        from morrow.core.capabilities import CommandToolFact

        fact = CommandToolFact(
            observation=observation,
            call_id=call_id,
            tool_name=tool_name,
            ordinal=ordinal,
            relative_paths=(plan.cwd_relative,),
            approval_verdict=approval_verdict,
            command_class=plan.command_class,
            status=result.status.value,
            exit_code=result.exit_code,
            signal=result.signal,
            duration_ms=result.duration_ms,
            output_truncated=result.output_truncated,
            redaction_flags=result.redaction_flags,
            redaction_count=result.redaction_count,
            read_only_observation=(
                plan.read_only_observation
                and result.status is CommandStatus.EXITED
                and before == after
                and sandbox_change_set is None
            ),
        )
        return result, fact, self._command_artifact(output)

    def _command_artifact(self, output) -> bytes:
        """Render a bounded, redacted command stream for the Artifact store."""

        stdout_raw = getattr(output, "stdout_full", None)
        stderr_raw = getattr(output, "stderr_full", None)
        stdout_raw = output.stdout_tail if stdout_raw is None else stdout_raw
        stderr_raw = output.stderr_tail if stderr_raw is None else stderr_raw
        stdout, _, _ = self.redactor.redact(stdout_raw)
        stderr, _, _ = self.redactor.redact(stderr_raw)
        retention_truncated = bool(getattr(output, "full_output_truncated", False))
        prefix = (
            "[morrow command output; Artifact retention is bounded and truncated]\n"
            if retention_truncated
            else ""
        )
        content = f"{prefix}[stdout]\n{stdout}\n[stderr]\n{stderr}"
        encoded = content.encode("utf-8")
        if len(encoded) <= ARTIFACT_MAX_BYTES:
            return encoded
        return encoded[:ARTIFACT_MAX_BYTES].decode("utf-8", errors="ignore").encode("utf-8")

    @staticmethod
    def validation_fact(
        plan: CommandPlan,
        result: CommandResult,
        *,
        call_id: str,
        tool_name: str,
        ordinal: int,
        approval_verdict,
    ):
        """Project a recognized process result into separate validation evidence."""

        if plan.validation_kind is None or plan.validation_scope is None:
            return None
        if result.status is CommandStatus.EXITED:
            status = "passed" if result.exit_code == 0 else "failed"
            evidence = "exit_zero" if status == "passed" else "exit_nonzero"
        elif result.status is CommandStatus.TIMED_OUT:
            status, evidence = "timeout", "timeout"
        elif result.status is CommandStatus.CANCELLED:
            status, evidence = "cancelled", "cancelled"
        else:
            status, evidence = "failed", "signaled"
        from morrow.core.capabilities import ValidationFact

        return ValidationFact(
            call_id=call_id,
            tool_name=tool_name,
            ordinal=ordinal,
            relative_paths=(plan.validation_scope,),
            approval_verdict=approval_verdict,
            validator_kind=plan.validation_kind,
            scope=plan.validation_scope,
            status=status,
            exit_code=result.exit_code,
            evidence_summary=evidence,
        )

    def release_owned(self, *, session_id: str, task_id: str, reason: str) -> tuple[str, ...]:
        """Stop this task's processes. Acceptance services survive ``accept``."""

        try:
            return self.tracked.release(session_id=session_id, task_id=task_id, reason=reason)
        except TrackedProcessError as exc:
            raise ProcessServiceError(exc.code, exc.message) from exc

    def _minimal_environment(self) -> dict[str, str]:
        allowed = {"PATH", "LANG", "LC_ALL", "TMPDIR", "SystemRoot", "ComSpec"}
        return {
            key: value
            for key, value in self.environment.items()
            if key in allowed and isinstance(value, str) and "\x00" not in value
        }

    @staticmethod
    def _fit_result(result: CommandResult, result_limit: int) -> CommandResult:
        if _json_size(result) <= result_limit:
            return result
        stdout_lines = result.stdout.splitlines(keepends=True)
        stderr_lines = result.stderr.splitlines(keepends=True)
        stdout_truncated = result.stdout_truncated
        stderr_truncated = result.stderr_truncated
        while _json_size(result) > result_limit:
            if stdout_lines:
                stdout_lines.pop(0)
                stdout_truncated = True
            elif stderr_lines:
                stderr_lines.pop(0)
                stderr_truncated = True
            else:
                break
            result = result.model_copy(
                update={
                    "stdout": "".join(stdout_lines),
                    "stderr": "".join(stderr_lines),
                    "stdout_truncated": stdout_truncated,
                    "stderr_truncated": stderr_truncated,
                    "output_truncated": stdout_truncated or stderr_truncated,
                }
            )
        if _json_size(result) > result_limit:
            raise ProcessServiceError("output_budget", "进程结果无法放入当前预算")
        return result


def foreground_timeout_message(maximum: float) -> str:
    """State the active foreground range. Callers reject values outside it."""

    return (
        f"前台超时必须在 {FOREGROUND_COMMAND_MIN_SECONDS:g}–{maximum:g} 秒之间。"
        f"当前有效上限是 {maximum:g} 秒。超出上限的请求会被拒绝，不会被改小。"
    )


def command_fingerprint(request: CommandRequest) -> str:
    """Stable identity of one command. The command text itself is not retained."""

    payload = canonical_json_bytes(
        {
            "argv": list(request.argv) if request.argv is not None else None,
            "shell": request.shell,
        }
    )
    return sha256_digest(payload)


def _invalid_command(request: CommandRequest, reason: str) -> ProcessServiceError:
    return ProcessServiceError(
        "invalid_command",
        f"{_NOT_STARTED}。{reason}",
        fingerprint=command_fingerprint(request),
    )


def _classify_shell(source: str) -> tuple[str, tuple[str, ...] | None]:
    """Return ``(command_class, words)`` for approval. Never raises on syntax.

    Words are returned only for a flat command whose first word is non-empty,
    so validator recognition cannot treat a heredoc body or a failed split as
    ``pytest``. Shell metacharacters stay ``shell``; a split that does not
    succeed stays ``unknown``.
    """

    try:
        words = tuple(shlex.split(source, posix=True))
    except ValueError:
        return "unknown", None
    if not words or not words[0] or _SHELL_CONTROL.search(source) is not None or "<<" in source:
        return "shell", None
    return "shell", words


def _command_class(executable: str, *, shell: bool) -> str:
    if shell:
        return "shell"
    name = Path(executable).name.casefold()
    if name in {"python", "python3", "python3.12", "python3.13", "node", "ruby", "perl"}:
        return "interpreter"
    if name in {"pytest", "ruff", "mypy", "uv", "npm", "pnpm", "yarn", "make", "cmake"}:
        return "project_command"
    if name == "git":
        return "git"
    if name in {"curl", "wget", "ssh", "scp", "ftp", "nc", "netcat"}:
        return "network"
    return "opaque"


_SHELL_CONTROL = re.compile(r"[;&|<>$`(){}\[\]\n\r]")
_OBSERVATION_SHELL_EXPANSION = re.compile(r"[*?~\\!]")
_SYSTEM_COMMAND_DIRS = frozenset({Path("/bin"), Path("/usr/bin")})
# Restrict evidence to standard utilities and options with no delegates.
_OBSERVATION_OPTIONS = {
    "pwd": frozenset({"-L", "-P"}),
    "ls": frozenset(),
    "cat": frozenset({"-n", "-b", "-s"}),
    "wc": frozenset({"-c", "-l", "-m", "-w"}),
    "stat": frozenset(),
    "head": frozenset(),
    "tail": frozenset(),
}
_OBSERVATION_LS_FLAGS = frozenset("1alhdFtrS")


def _read_only_observation(tokens, *, cwd, path, shell_source, shell):
    if not tokens:
        return False
    executable, *arguments = tokens
    name = Path(executable).name
    options = _OBSERVATION_OPTIONS.get(name)
    if options is None:
        return False
    if shell_source is not None and (
        Path(shell.path).parent not in _SYSTEM_COMMAND_DIRS
        or _OBSERVATION_SHELL_EXPANSION.search(shell_source)
    ):
        return False
    # Shell preflight already rejected control syntax and substitutions.
    # For pwd the pinned shell builtin cannot resolve to a workspace program.
    if name == "pwd":
        if any(arg not in options for arg in arguments):
            return False
        if shell_source is not None and executable == "pwd":
            return True
    if not _observation_arguments(name, arguments, options):
        return False
    if "/" in executable:
        candidate = Path(executable)
    else:
        # Relative PATH entries resolve in the child's actual working directory.
        search = os.pathsep.join(
            str(cwd / part) for part in (path if path is not None else os.defpath).split(os.pathsep)
        )
        found = shutil.which(executable, path=search)
        if found is None:
            return False
        candidate = Path(found)
    if candidate.parent not in _SYSTEM_COMMAND_DIRS:
        return False
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    return resolved.parent in _SYSTEM_COMMAND_DIRS and resolved.name == name


def _observation_arguments(name, arguments, options):
    # Avoid git here: repository configuration can install external diff
    # helpers or fsmonitor, and status can refresh the index. Workspace
    # searches can use the built-in grep tool without trusting a PATH binary.
    if name in {"head", "tail"} and arguments:
        first = arguments[0]
        if first in {"-n", "-c"}:
            if len(arguments) < 2 or re.fullmatch(r"[0-9]{1,8}", arguments[1]) is None:
                return False
            arguments = arguments[2:]
        elif re.fullmatch(r"-(?:n|c)?[0-9]{1,8}", first):
            arguments = arguments[1:]
    elif name == "stat" and sys.platform == "darwin" and arguments[:1] == ["-f"]:
        if len(arguments) < 3 or arguments[1] not in {"%z", "%m", "%Sp"}:
            return False
        arguments = arguments[2:]

    for value in arguments:
        if value == "--":
            return True
        if not value.startswith("-") or value in options or value == "-":
            continue
        if name == "ls" and set(value[1:]) <= _OBSERVATION_LS_FLAGS:
            continue
        return False
    return True


_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_PYTHON_NAMES = frozenset({"python", "python3", "python3.12", "python3.13"})
# Only presentation overrides with known values are transparent to evidence.
# Other variables can select help, collection, plugins or different executables.
_VALIDATION_ENVIRONMENT = {
    "NO_COLOR": frozenset({"", "1"}),
    "FORCE_COLOR": frozenset({"0", "1"}),
    "CLICOLOR": frozenset({"0", "1"}),
}


def _recognized_validation(
    tokens: tuple[str, ...],
    *,
    files: WorkspaceFileService,
    cwd_relative: str,
    shell: bool,
    shell_script: str | None,
    shell_source: str | None = None,
) -> tuple[str | None, str | None]:
    """Recognize only a single, bounded validator invocation.

    The parser is intentionally conservative.  It never evaluates shell syntax,
    expands variables, follows wrappers, or treats a generic successful command
    as validation evidence.
    """

    if shell_script is not None:
        return None, None
    if shell:
        if shell_source is not None and _SHELL_CONTROL.search(shell_source):
            return None, None
        raw = " ".join(tokens)
        if _SHELL_CONTROL.search(raw) or not tokens:
            return None, None
        if Path(tokens[0]).name.casefold() in _SHELL_INTERPRETERS:
            return None, None
    command_tokens = tokens
    while shell and command_tokens and _ENV_ASSIGNMENT.fullmatch(command_tokens[0]):
        name, value = command_tokens[0].split("=", 1)
        if value not in _VALIDATION_ENVIRONMENT.get(name, ()):
            return None, None
        command_tokens = command_tokens[1:]
    normalized = _unwrap_validation_tokens(command_tokens)
    if normalized is None:
        return None, None
    kind, operands, option_family = normalized
    operands = _safe_validation_options(operands, option_family)
    if operands is None:
        return None, None
    scopes: list[str] = []
    for operand in operands:
        scope = _validation_scope(operand, files=files, cwd_relative=cwd_relative)
        if scope is None:
            return None, None
        scopes.append(scope)
    # A validator may name several paths, but the completion contract records one
    # normalized scope.  Multiple disjoint operands are ambiguous and fail closed.
    if len(set(scopes)) > 1:
        return None, None
    return kind, scopes[0] if scopes else cwd_relative


def _unwrap_validation_tokens(
    tokens: tuple[str, ...],
) -> tuple[str, list[str], str] | None:
    if not tokens:
        return None
    index = 0
    executable = _validator_executable(tokens[index], allow_current_python=True)
    if executable is None:
        return None
    if executable == "uv":
        if len(tokens) < 3 or tokens[1] != "run":
            return None
        index = 2
        # Only the plain `uv run <validator>` form is trusted.  Flags can
        # redirect environments or hide the actual executable.
        if tokens[index].startswith("-"):
            return None
        executable = _validator_executable(tokens[index], allow_current_python=True)
        if executable is None:
            return None
    if executable in _PYTHON_NAMES:
        if len(tokens) <= index + 2 or tokens[index + 1 : index + 2] != ("-m",):
            return None
        module = tokens[index + 2]
        index += 3
        return match_validator_action(module, tokens[index:])
    return match_validator_action(executable, tokens[index + 1 :])


def _validator_executable(token: str, *, allow_current_python: bool) -> str | None:
    """Return a trusted validator executable name without basename matching."""

    if "/" not in token and "\\" not in token:
        return token.casefold()
    if not allow_current_python or not Path(token).is_absolute():
        return None
    try:
        if Path(token).resolve(strict=True) != Path(sys.executable).resolve(strict=True):
            return None
    except OSError:
        return None
    return "python"


def _safe_validation_options(operands: list[str], option_family: str) -> list[str] | None:
    allowed = VALIDATION_FLAGS.get(option_family, frozenset())
    paths: list[str] = []
    after_separator = False
    for token in operands:
        if after_separator:
            forwarded = VALIDATION_FORWARDED_FLAGS.get(option_family)
            if forwarded is None:
                paths.append(token)
            elif token.startswith("-"):
                if token not in forwarded:
                    return None
            else:
                paths.append(token)
            continue
        if token == "--":
            after_separator = True
            continue
        if not token.startswith("-"):
            paths.append(token)
            continue
        if token in allowed:
            continue
        if any(
            token.startswith(prefix) for prefix in VALIDATION_OPTION_PREFIXES.get(option_family, ())
        ):
            continue
        return None
    return paths


def _validation_scope(
    operand: str,
    *,
    files: WorkspaceFileService,
    cwd_relative: str,
) -> str | None:
    if not operand or operand.startswith("-"):
        return None
    candidate = Path(operand)
    if candidate.is_absolute():
        try:
            relative = candidate.relative_to(files.resolver.root).as_posix()
        except ValueError:
            return None
    else:
        if "\\" in operand or any(part in {"", ".", ".."} for part in operand.split("/")):
            if operand != ".":
                return None
        relative = (Path(cwd_relative) / candidate).as_posix()
    try:
        relative = files.resolver.validate_relative_path(relative)
        resolved = files.resolver.resolve_existing(relative)
    except LocalFileError:
        return None
    if resolved.is_symlink:
        return None
    return relative


def _shell_script(tokens: tuple[str, ...]) -> str | None:
    executable = Path(tokens[0]).name.casefold()
    if executable not in _SHELL_INTERPRETERS:
        return None
    for index, token in enumerate(tokens[1:-1], start=1):
        if token == "-c":
            return tokens[index + 1]
    return None


def _tail_text(value: str, max_bytes: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    return encoded[-max_bytes:].decode("utf-8", errors="ignore")


def _json_size(value: CommandResult) -> int:
    return len(json.dumps(value.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")))
