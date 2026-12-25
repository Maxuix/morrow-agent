"""Validation telemetry and model-owned turn completion regressions."""

from __future__ import annotations

import json
import sys

import pytest
from pydantic import BaseModel, ConfigDict

from fixtures.testing import ScriptedModelProvider, make_context_builder, make_run_policy
from morrow.core.capabilities import (
    ChangeToolFact,
    CommandToolFact,
    PolicyVerdict,
    ToolHandlerOutcome,
    ToolRunContext,
    ValidationFact,
)
from morrow.core.local_tools import CommandRequest, CommandResult, CommandStatus
from morrow.core.models import (
    AssistantMessage,
    FunctionToolCall,
    ModelEvent,
    ModelFinishReason,
    ModelRef,
)
from morrow.runtime.agent import AgentLoop
from morrow.runtime.completion_check import check_completion, has_acceptance_cues
from morrow.runtime.session import Session
from morrow.runtime.tools import ToolExecutor, ToolRegistry, make_tool
from morrow.services.files import WorkspaceFileService, WorkspacePathResolver
from morrow.services.process import ProcessExecutionService


def _command(*, ordinal: int = 1, status: str = "exited", exit_code: int | None = 0):
    return CommandToolFact(
        call_id=f"call-{ordinal}",
        tool_name="run_command",
        ordinal=ordinal,
        approval_verdict=PolicyVerdict.ALLOW,
        command_class="project_command",
        status=status,
        exit_code=exit_code,
        duration_ms=1,
    )


def _validation(
    *,
    ordinal: int = 1,
    validator_kind: str = "pytest",
    scope: str = ".",
    status: str = "passed",
):
    return ValidationFact(
        call_id=f"call-{ordinal}",
        tool_name="run_command",
        ordinal=ordinal,
        approval_verdict=PolicyVerdict.ALLOW,
        relative_paths=(scope,),
        validator_kind=validator_kind,
        scope=scope,
        status=status,
        exit_code=0 if status == "passed" else 1,
        evidence_summary=status,
    )


def _change(*, ordinal: int = 1, path: str = "out/report.json"):
    return ChangeToolFact(
        call_id=f"change-{ordinal}",
        tool_name="write_file",
        ordinal=ordinal,
        approval_verdict=PolicyVerdict.ALLOW,
        relative_paths=(path,),
        operation="write",
        status="succeeded",
        changed_lines=1,
        changed_bytes=12,
    )


def test_command_success_is_not_a_validation_fact_or_validation_outcome():
    run = ToolRunContext(run_id="run-1", session_id="session-1")
    run.record((_command(),))

    assert not run.validation_facts
    assert run.metrics("stop").validation_outcome == "not_run"


def test_latest_scoped_validation_fact_replaces_only_its_own_requirement():
    run = ToolRunContext(run_id="run-1", session_id="session-1")
    run.record(
        (
            _validation(ordinal=1, scope="tests"),
            _command(ordinal=2),
            _validation(ordinal=3, scope="tests", status="failed"),
            _validation(ordinal=4, scope="src"),
        )
    )

    assert {(fact.validator_kind, fact.scope): fact.status for fact in run.validation_facts} == {
        ("pytest", "tests"): "failed",
        ("pytest", "src"): "passed",
    }
    assert run.metrics("stop").validation_outcome == "failed"


def test_validation_after_file_change_is_required_for_final_version():
    run = ToolRunContext(run_id="run-1", session_id="session-1")
    run.record((_validation(), _change(ordinal=2)))

    check = check_completion(run)
    assert check.validation_outcome == "not_run"
    assert "后续变更" in check.issues[0]
    assert run.metrics("stop").validation_outcome == "not_run"
    assert run.metrics("stop").goal_verification == "unverified"

    run.record((_validation(ordinal=3),))
    assert check_completion(run).validation_outcome == "passed"
    assert run.metrics("stop").validation_outcome == "passed"


def test_opaque_command_after_validation_invalidates_but_another_validator_does_not():
    run = ToolRunContext(run_id="run-1", session_id="session-1")
    run.record(
        (
            _validation(ordinal=1, scope="tests"),
            _command(ordinal=2),
            _validation(ordinal=2, scope="src"),
        )
    )
    assert run.metrics("stop").validation_outcome == "passed"

    run.record((_command(ordinal=3),))
    assert run.metrics("stop").validation_outcome == "not_run"
    assert "不透明命令" in check_completion(run).issues[0]


def test_public_delivery_cues_are_distinct_from_a_plain_explanation():
    assert has_acceptance_cues("写入 out/report.json，延迟用毫秒表示，保持服务运行")
    assert not has_acceptance_cues("解释这段算法的思路")


def test_validator_recognition_is_strict_and_shell_control_flow_fails_closed(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "src").mkdir()
    process = ProcessExecutionService(WorkspaceFileService(WorkspacePathResolver(tmp_path)))

    pytest_plan = process.preflight(CommandRequest(argv=(sys.executable, "-m", "pytest", "tests")))
    simple_shell_plan = process.preflight(CommandRequest(shell="pytest tests"))
    opaque_plan = process.preflight(CommandRequest(argv=("ls", "tests")))
    shell_plan = process.preflight(CommandRequest(shell="pytest tests && echo done"))
    mypy_plan = process.preflight(CommandRequest(argv=("mypy", "--strict", "src")))
    cargo_plan = process.preflight(CommandRequest(argv=("cargo", "test", "-q")))
    npm_plan = process.preflight(CommandRequest(argv=("npm", "test", "--", "--runInBand")))
    unittest_plan = process.preflight(CommandRequest(argv=(sys.executable, "-m", "unittest", "-v")))
    unittest_discovery_plan = process.preflight(
        CommandRequest(shell="PYTHONPATH=src python3 -m unittest discover -s tests -v")
    )

    assert (pytest_plan.validation_kind, pytest_plan.validation_scope) == ("pytest", "tests")
    assert (simple_shell_plan.validation_kind, simple_shell_plan.validation_scope) == (
        "pytest",
        "tests",
    )
    assert opaque_plan.validation_kind is None
    assert shell_plan.validation_kind is None
    assert (mypy_plan.validation_kind, mypy_plan.validation_scope) == ("mypy", "src")
    assert (cargo_plan.validation_kind, cargo_plan.validation_scope) == ("cargo_test", ".")
    assert (npm_plan.validation_kind, npm_plan.validation_scope) == ("npm_test", ".")
    assert (unittest_plan.validation_kind, unittest_plan.validation_scope) == ("unittest", ".")
    assert (
        unittest_discovery_plan.validation_kind,
        unittest_discovery_plan.validation_scope,
    ) == (None, None)


@pytest.mark.parametrize(
    "argv",
    (("./pytest", "tests"), ("/tmp/pytest", "tests"), ("./python", "-m", "pytest", "tests")),
)
def test_path_qualified_validator_names_fail_closed(tmp_path, argv):
    (tmp_path / "tests").mkdir()
    process = ProcessExecutionService(WorkspaceFileService(WorkspacePathResolver(tmp_path)))

    plan = process.preflight(CommandRequest(argv=argv))

    assert plan.validation_kind is None
    assert plan.validation_scope is None


def test_recognized_process_result_projects_only_a_validation_fact(tmp_path):
    (tmp_path / "tests").mkdir()
    process = ProcessExecutionService(WorkspaceFileService(WorkspacePathResolver(tmp_path)))
    result = CommandResult(
        status=CommandStatus.EXITED,
        exit_code=0,
        stdout="",
        stderr="",
        stdout_original_bytes=0,
        stdout_original_lines=0,
        stderr_original_bytes=0,
        stderr_original_lines=0,
        duration_ms=1,
        command_class="project_command",
        cwd=".",
    )
    recognized = process.preflight(CommandRequest(argv=("pytest", "tests")))
    opaque = process.preflight(CommandRequest(argv=("ls", "tests")))

    fact = process.validation_fact(
        recognized,
        result,
        call_id="call-1",
        tool_name="run_command",
        ordinal=1,
        approval_verdict=PolicyVerdict.ALLOW,
    )

    assert isinstance(fact, ValidationFact)
    assert (fact.validator_kind, fact.scope) == ("pytest", "tests")
    assert (
        process.validation_fact(
            opaque,
            result,
            call_id="call-2",
            tool_name="run_command",
            ordinal=2,
            approval_verdict=PolicyVerdict.ALLOW,
        )
        is None
    )


class _NoArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


@pytest.mark.asyncio
async def test_delivery_review_uses_public_path_and_unit_before_final_commit():
    async def handler(arguments: _NoArguments):
        del arguments
        return ToolHandlerOutcome(
            payload={"written": True}, facts=(_change(path="out/wrong.json"),)
        )

    registry = ToolRegistry()
    registry.register(
        make_tool(
            name="write_file",
            description="Scripted file write.",
            arguments_model=_NoArguments,
            handler=handler,
        )
    )
    provider = ScriptedModelProvider(
        (
            AssistantMessage(
                tool_calls=(FunctionToolCall(id="write-1", name="write_file", arguments="{}"),)
            ),
            AssistantMessage(content="Saved to a different path; latency is 50 seconds."),
            AssistantMessage(content="Saved to out/report.json; latency is 50 ms."),
        )
    )
    session = Session(session_id="session-1")
    loop = AgentLoop(
        provider,
        ModelRef(provider_id="demo", model_id="model"),
        make_context_builder(),
        tool_executor=ToolExecutor(registry.snapshot(), make_run_policy()),
    )

    events = [
        event
        async for event in loop.run_task(
            session, "写入 out/report.json，延迟用 ms 表示，并保持服务运行"
        )
    ]

    assert events[-1].payload["finish_reason"] == "stop"
    assert len(provider.stream_calls) == 3
    assert "out/report.json" in provider.stream_calls[2][-1].content
    assert "out/wrong.json" in provider.stream_calls[2][-1].content
    assert "50 seconds" in provider.stream_calls[2][-1].content
    assert "服务" in provider.stream_calls[2][-1].content
    assert session.log.messages_view()[-1].content == "Saved to out/report.json; latency is 50 ms."


@pytest.mark.asyncio
async def test_failed_validation_telemetry_does_not_reject_model_stop():
    async def handler(arguments: _NoArguments):
        del arguments
        return ToolHandlerOutcome(
            payload={"observed": True},
            facts=(_validation(status="failed"),),
        )

    registry = ToolRegistry()
    registry.register(
        make_tool(
            name="record_failed_validation",
            description="Record one scripted failed validation fact.",
            arguments_model=_NoArguments,
            handler=handler,
        )
    )
    provider = ScriptedModelProvider(
        (
            AssistantMessage(
                tool_calls=(
                    FunctionToolCall(
                        id="check-1",
                        name="record_failed_validation",
                        arguments=json.dumps({}),
                    ),
                )
            ),
            AssistantMessage(content="I am done despite the failed check."),
            AssistantMessage(content="The check failed; I could not verify completion."),
        )
    )
    loop = AgentLoop(
        provider,
        ModelRef(provider_id="demo", model_id="model"),
        make_context_builder(),
        tool_executor=ToolExecutor(registry.snapshot(), make_run_policy()),
    )
    session = Session(session_id="session-1")

    events = [event async for event in loop.run_task(session, "finish when you decide")]

    assert events[-1].type == "turn.completed"
    assert events[-1].payload["finish_reason"] == "stop"
    assert len(provider.stream_calls) == 3
    assert "最近一次验证为 failed" in provider.stream_calls[2][-1].content
    assert session.log.messages_view()[-1].content == (
        "The check failed; I could not verify completion."
    )
    assert session.latest_metrics is not None
    assert session.latest_metrics.validation_outcome == "failed"
    assert session.latest_metrics.execution_finished
    assert session.latest_metrics.goal_verification == "unverified"


@pytest.mark.asyncio
async def test_persistent_validation_failure_gets_at_most_two_reviews():
    async def handler(arguments: _NoArguments):
        del arguments
        return ToolHandlerOutcome(payload={"checked": True}, facts=(_validation(status="failed"),))

    registry = ToolRegistry()
    registry.register(
        make_tool(
            name="check",
            description="Scripted failing check.",
            arguments_model=_NoArguments,
            handler=handler,
        )
    )

    def call(call_id: str) -> AssistantMessage:
        return AssistantMessage(
            tool_calls=(FunctionToolCall(id=call_id, name="check", arguments="{}"),)
        )

    provider = ScriptedModelProvider(
        (
            call("check-1"),
            AssistantMessage(content="done too early"),
            call("check-2"),
            AssistantMessage(content="still done too early"),
            AssistantMessage(content="The check still fails; completion is unverified."),
        )
    )
    session = Session(session_id="session-1")
    loop = AgentLoop(
        provider,
        ModelRef(provider_id="demo", model_id="model"),
        make_context_builder(),
        tool_executor=ToolExecutor(registry.snapshot(), make_run_policy()),
    )

    events = [event async for event in loop.run_task(session, "修复失败的测试")]

    assert events[-1].payload["finish_reason"] == "stop"
    assert len(provider.stream_calls) == 5
    assert session.log.messages_view()[-1].content.endswith("unverified.")


@pytest.mark.asyncio
async def test_model_stop_is_not_preceded_by_an_intent_request_or_output_gate():
    provider = ScriptedModelProvider((AssistantMessage(content="Useful final answer."),))
    session = Session(session_id="session-1")
    loop = AgentLoop(
        provider,
        ModelRef(provider_id="demo", model_id="model"),
        make_context_builder(),
    )

    events = [event async for event in loop.run_task(session, "modify a file, or explain why not")]

    assert len(provider.stream_calls) == 1
    assert provider.complete_calls == []
    assert session.log.messages_view()[-1].content == "Useful final answer."
    assert events[-1].payload["finish_reason"] == "stop"


@pytest.mark.parametrize("manager", ["npm", "pnpm", "yarn"])
@pytest.mark.parametrize(
    "argument",
    [
        "--help",
        "-h",
        "--listTests",
        "--collect-only",
        "--dry-run",
        "--mergeReports=old",
        "--standalone",
        "--run=false",
        "--watch",
        "--unknown-mode",
        "--",
    ],
)
def test_forwarded_non_execution_or_unknown_mode_is_not_validation(tmp_path, manager, argument):
    process = ProcessExecutionService(WorkspaceFileService(WorkspacePathResolver(tmp_path)))
    for request in [
        CommandRequest(argv=(manager, "test", "--", argument)),
        CommandRequest(shell=f"{manager} test -- {argument}"),
    ]:
        plan = process.preflight(request)
        assert plan.validation_kind is None and plan.validation_scope is None


@pytest.mark.parametrize("manager", ["npm", "pnpm", "yarn"])
@pytest.mark.parametrize(
    "options",
    [
        (),
        ("--", "--runInBand"),
        ("--", "--run"),
        ("--", "--ci"),
        ("--", "--watch=false"),
        ("--", "--run", "tests"),
    ],
)
def test_normal_package_test_execution_still_produces_validation(tmp_path, manager, options):
    (tmp_path / "tests").mkdir()
    process = ProcessExecutionService(WorkspaceFileService(WorkspacePathResolver(tmp_path)))
    plan = process.preflight(CommandRequest(argv=(manager, "test", *options)))
    assert plan.validation_kind == manager + "_test"
    assert plan.validation_scope == ("tests" if "tests" in options else ".")


@pytest.mark.parametrize(
    "prefix, recognized",
    [
        ("", True),
        ("NO_COLOR=1 ", True),
        ("FORCE_COLOR=0 NO_COLOR=1 ", True),
        ("PYTEST_ADDOPTS=--collect-only ", False),
        ("PYTEST_ADDOPTS=--help ", False),
        ("PYTEST_ADDOPTS=-q ", False),
        ("npm_config_usage=true ", False),
        ("NPM_CONFIG_USAGE=true ", False),
        ("UNKNOWN_MODE=true ", False),
        ("CI=true ", False),
        ("PYTHONPATH=src ", False),
        ("PATH=local ", False),
        ("NO_COLOR=1 UNKNOWN_MODE=x ", False),
        ("FORCE_COLOR=invalid ", False),
    ],
)
@pytest.mark.parametrize(
    "command", ["python -m pytest tests", "npm test", "pnpm test", "yarn test"]
)
def test_validation_environment_overrides_fail_closed(tmp_path, prefix, recognized, command):
    (tmp_path / "tests").mkdir()
    process = ProcessExecutionService(WorkspaceFileService(WorkspacePathResolver(tmp_path)))
    plan = process.preflight(CommandRequest(shell=prefix + command))
    assert (plan.validation_kind is not None) is recognized
    assert plan.request.shell == prefix + command


def test_argv_assignment_spelling_is_an_executable_not_shell_environment(tmp_path):
    process = ProcessExecutionService(WorkspaceFileService(WorkspacePathResolver(tmp_path)))
    plan = process.preflight(CommandRequest(argv=("NO_COLOR=1", "pytest")))
    assert plan.validation_kind is None


def test_process_proves_only_known_observation_commands(tmp_path):
    service = ProcessExecutionService(
        WorkspaceFileService(WorkspacePathResolver(tmp_path)),
        environment={"PATH": ".:/usr/bin:/bin"},
    )
    for command in ("pwd", "/bin/ls -l cache.py"):
        assert service.preflight(CommandRequest(shell=command)).read_only_observation
    for command in (
        "pwd > report.txt",
        "pwd && pwd",
        "ls *.py",
        "pytest --collect-only",
        "git log",
        "git status",
        "./ls cache.py",
        "sh -c ls",
    ):
        assert not service.preflight(CommandRequest(shell=command)).read_only_observation
    shadow = tmp_path / "ls"
    shadow.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    shadow.chmod(0o700)
    assert not service.preflight(CommandRequest(shell="ls cache.py")).read_only_observation
    # An absolute system executable can still be proven when PATH is shadowed.
    assert service.preflight(CommandRequest(argv=("/bin/ls", "cache.py"))).read_only_observation


def test_observation_does_not_invalidate_validation_but_old_unknown_fact_does():
    run = ToolRunContext(run_id="review", session_id="session")
    observation = _command(ordinal=2).model_copy(update={"read_only_observation": True})
    run.record((_validation(), observation))
    assert check_completion(run).validation_outcome == "passed"
    assert run.metrics("stop").validation_outcome == "passed"

    old_data = _command(ordinal=3).model_dump(exclude={"read_only_observation"})
    run.record((CommandToolFact.model_validate(old_data),))
    assert check_completion(run).validation_outcome == "not_run"
    assert run.metrics("stop").validation_outcome == "not_run"


@pytest.mark.parametrize(
    "command,visible,timeout,expected_reviews",
    [
        ("ls -l cache.py", True, None, 0),
        ("pwd", False, None, 0),
        ("pwd && pwd", True, None, 1),
        ("pwd && pwd", False, None, 1),
        ("printf changed > cache.py", True, None, 1),
        ("printf changed > cache.py", True, 10, 0),
    ],
)
async def test_foreground_command_completion_evidence_in_actual_loop(
    tmp_path, command, visible, timeout, expected_reviews
):
    from morrow.application.bash_tool import make_bash_tool
    from morrow.core.capabilities import PermissionProfile, WorkspaceCapability
    from morrow.runtime.capabilities import CapabilityPolicy

    path = tmp_path / "cache.py"
    path.write_text("original\n")
    process = ProcessExecutionService(
        WorkspaceFileService(WorkspacePathResolver(tmp_path)),
        environment={"PATH": "/usr/bin:/bin"},
    )
    registry = ToolRegistry()
    registry.register(make_bash_tool(process))
    provider = ScriptedModelProvider(
        (
            AssistantMessage(
                tool_calls=(
                    FunctionToolCall(
                        id="probe", name="bash", arguments=json.dumps({"command": command})
                    ),
                )
            ),
            AssistantMessage(content="已检查 cache.py。")
            if visible
            else ModelEvent(
                kind="completed",
                finish_reason=ModelFinishReason.STOP,
                message=AssistantMessage(content="已检查 cache.py。"),
            ),
            AssistantMessage(content="Reviewed cache.py."),
        )
    )
    executor = ToolExecutor(
        registry.snapshot(),
        make_run_policy(),
        capability_policy=CapabilityPolicy(
            PermissionProfile(), WorkspaceCapability(workspace_id="workspace", root=tmp_path)
        ),
    )
    session = Session(session_id="session")
    loop = AgentLoop(
        provider,
        ModelRef(provider_id="demo", model_id="model"),
        make_context_builder(),
        tool_executor=executor,
    )
    events = [
        event
        async for event in loop.run_task(
            session, "Check what happened to cache.py.", run_timeout_seconds=timeout
        )
    ]
    assert events[-1].payload["finish_reason"] == "stop"
    assert len(provider.stream_calls) == 2 + expected_reviews
    statuses = [event.payload.get("status") for event in events if event.type == "status.changed"]
    assert statuses.count("completion_review") == expected_reviews
    assert statuses.count("response_reset") == (expected_reviews if visible else 0)
    assert path.read_text() == ("changed" if command.startswith("printf") else "original\n")
    assert any(message.role == "tool" for message in provider.stream_calls[1])
