"""Focused S7P-01 tests for the non-interactive JSONL entrypoint."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from fixtures.testing import ScriptedModelProvider
from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import OperationalStore
from morrow.application.commands import CommandService
from morrow.application.orchestrator import DispatchResult
from morrow.bootstrap import build_application
from morrow.core.domain import TaskRunStatus
from morrow.core.models import (
    AgentEvent,
    AssistantMessage,
    FunctionToolCall,
    ModelEvent,
    ModelRef,
    WorkspaceIdentity,
    WorkspaceResolution,
)
from morrow.core.store import StoreOpenMode
from morrow.interfaces import headless_cli as cli_module
from morrow.interfaces.cli import app
from morrow.services.workspace import DataRoot


@pytest.mark.parametrize("needs_approval", [False, True])
def test_run_emits_only_versioned_jsonl_and_terminal_safe_record(
    monkeypatch, tmp_path, needs_approval
):
    workspace = tmp_path / "project"
    workspace.mkdir()
    state_root = tmp_path / "state"
    emitted = []
    approval = {}

    class FakeOrchestrator:
        async def stream(self, prompt, *, interpret_commands: bool = True):
            assert interpret_commands is False
            emitted.append(prompt)
            if needs_approval:
                assert await approval["port"].request(object()) is None
            yield AgentEvent(
                type="turn.started",
                event_id="evt_1",
                session_id="ses_1",
                turn_id="turn_1",
                sequence=1,
            )
            yield AgentEvent(
                type="turn.completed",
                event_id="evt_2",
                session_id="ses_1",
                turn_id="turn_1",
                sequence=2,
                payload={"finish_reason": "stop", "text": "done"},
            )
            yield DispatchResult()

    class FakeApi:
        def get_agent_run_fingerprint(self, agent_run_id):
            assert agent_run_id == "arun_1"
            return {"tool_schema_digest": "a" * 64, "role_prompt_digest": "b" * 64}

        def get_agent_run_observation(self, agent_run_id):
            assert agent_run_id == "arun_1"
            return SimpleNamespace(
                model_dump=lambda mode="json": {
                    "agent_run_id": agent_run_id,
                    "session_id": "ses_1",
                    "task_run_id": "task_1",
                    "turn_id": "turn_1",
                    "terminal_metrics": {
                        "finish_reason": "stop",
                        "usage": {"availability": "unavailable"},
                    },
                }
            )

    fake_session_app = SimpleNamespace(
        orchestrator=FakeOrchestrator(),
        session=SimpleNamespace(
            session_id="ses_1",
            committer=SimpleNamespace(current_task_run_id="task_1", current_agent_run_id="arun_1"),
        ),
        persistence=SimpleNamespace(current_task_run_id="task_1", current_agent_run_id="arun_1"),
        api=FakeApi(),
    )

    class FakeWorkspaceService:
        def resolve(self, path):
            return WorkspaceResolution(
                status="existing",
                identity=WorkspaceIdentity(
                    workspace_id="ws_1", path=str(path), display_name="project"
                ),
            )

    fake_application = SimpleNamespace(
        data_root=DataRoot(state_root),
        workspace_service=FakeWorkspaceService(),
    )
    monkeypatch.setattr(cli_module, "build_application", lambda **_: fake_application)

    def build_session(**kwargs):
        assert kwargs["approval_port"].__class__.__name__ == "HeadlessApprovalPort"
        assert kwargs["headless"] is True
        approval["port"] = kwargs["approval_port"]
        return fake_session_app

    monkeypatch.setattr(cli_module, "build_session_application", build_session)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--workspace",
            str(workspace),
            "--prompt",
            "say hello",
            "--state-root",
            str(state_root),
            "--run-timeout-seconds",
            "120",
        ],
    )

    assert result.exit_code == (2 if needs_approval else 0), result.output
    assert emitted == ["say hello"]
    assert fake_session_app.orchestrator.run_timeout_seconds == 120
    records = [json.loads(line) for line in result.output.splitlines()]
    assert [record["kind"] for record in records] == ["agent_event", "agent_event", "run.completed"]
    assert all(record["schema_version"] == 2 for record in records)
    assert records[-1]["stop_reason"] == ("needs_approval" if needs_approval else "stop")
    assert records[-1]["agent_run_id"] == "arun_1"
    assert records[-1]["metrics"]["usage"]["availability"] == "unavailable"
    assert records[-1]["fingerprint"] == {
        "tool_schema_digest": "a" * 64,
        "role_prompt_digest": "b" * 64,
    }
    assert "Traceback" not in result.output


def test_headless_dispatch_does_not_reuse_an_existing_agent_run_id(capsys):
    class ExplodingApi:
        def get_agent_run_observation(self, _agent_run_id):
            raise AssertionError("dispatch-only input must not query the previous AgentRun")

    session_app = SimpleNamespace(
        session=SimpleNamespace(
            session_id="ses_old",
            committer=SimpleNamespace(
                current_task_run_id="task_old", current_agent_run_id="arun_old"
            ),
        ),
        persistence=SimpleNamespace(
            current_task_run_id="task_old", current_agent_run_id="arun_old"
        ),
        api=ExplodingApi(),
    )

    assert not cli_module._headless_terminal_record(
        session_app, None, DispatchResult(lines=["status"])
    )
    record = json.loads(capsys.readouterr().out)
    assert record["kind"] == "run.completed"
    assert record["agent_run_id"] is None
    assert record["session_id"] is None
    assert record["task_run_id"] is None
    assert record["turn_id"] is None
    assert record["metrics"] is None


async def test_headless_reasoning_override_preserves_prepared_options():
    selected = []

    class FakeOrchestrator:
        def prepare_options(self, _key):
            return {
                "model": "bound-model",
                "generation": {"reasoning_effort": "low"},
                "settings_sources": {"source": "bound"},
                "permission_preset": "manual",
            }

        async def stream(self, _prompt, *, interpret_commands: bool = True):
            assert interpret_commands is False
            selected.append(self.prepare_options("message"))
            if False:
                yield None

    await cli_module._headless_stream(
        SimpleNamespace(orchestrator=FakeOrchestrator()), "prompt", reasoning_effort="high"
    )
    options = selected[0]
    assert options["model"] == "bound-model"
    assert options["permission_preset"] == "manual"
    assert options["settings_sources"] == {"source": "bound"}
    assert options["generation"].reasoning_effort == "high"


def test_run_uses_the_real_session_builder_with_a_scripted_provider(monkeypatch, tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    state_root = tmp_path / "state"
    real_application = build_application(state_root=state_root)
    resolution = real_application.workspace_service.resolve(workspace)
    identity = real_application.workspace_service.confirm(resolution)
    provider = ScriptedModelProvider(["done"])
    diagnostic_log = tmp_path / "diagnostics.jsonl"
    real_application.provider_service.build_active = lambda: (
        provider,
        ModelRef(provider_id="scripted", model_id="test-model"),
        None,
    )
    monkeypatch.setattr(cli_module, "build_application", lambda **_: real_application)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "say hello",
            "--workspace",
            str(workspace),
            "--state-root",
            str(state_root),
            "--diagnostic-log",
            str(diagnostic_log),
        ],
    )

    assert result.exit_code == 0, result.output
    records = [json.loads(line) for line in result.output.splitlines()]
    # turn.started, awaiting_model, model_responding, text.delta, turn.completed.
    assert [record["kind"] for record in records] == [
        "agent_event",
        "agent_event",
        "agent_event",
        "agent_event",
        "agent_event",
        "run.completed",
    ]
    terminal = records[-1]
    assert terminal["session_id"].startswith("ses_")
    assert terminal["task_run_id"].startswith("task_")
    assert terminal["agent_run_id"].startswith("arun_")
    assert terminal["turn_id"].startswith("turn_")
    assert terminal["metrics"]["finish_reason"] == "stop"
    assert identity.workspace_id
    assert "Traceback" not in result.output
    diagnostics = [json.loads(line) for line in diagnostic_log.read_text().splitlines()]
    requests = [row for row in diagnostics if row["kind"] == "model.request"]
    assert [row["state"] for row in requests] == ["admitted", "completed"]
    assert "done" not in diagnostic_log.read_text()


def test_run_requires_explicit_prompt_and_workspace_without_reading_stdin(tmp_path):
    result = CliRunner().invoke(
        app, ["run", "--state-root", str(tmp_path / "state")], input="unexpected\n"
    )
    assert result.exit_code != 0
    assert "prompt" in result.output.casefold() or "workspace" in result.output.casefold()
    assert "unexpected" not in result.output


def _seed_ready_task_a(monkeypatch, tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir(exist_ok=True)
    state_root = tmp_path / "state"
    application = build_application(state_root=state_root)
    resolution = application.workspace_service.resolve(workspace)
    identity = application.workspace_service.confirm(resolution)
    seed_provider = ScriptedModelProvider(["initial answer"])
    application.provider_service.build_active = lambda: (
        seed_provider,
        ModelRef(provider_id="scripted", model_id="test-model"),
        None,
    )
    monkeypatch.setattr(cli_module, "build_application", lambda **_: application)
    first = CliRunner().invoke(
        app,
        [
            "run",
            "seed task A",
            "--workspace",
            str(workspace),
            "--state-root",
            str(state_root),
        ],
    )
    assert first.exit_code == 0, first.output
    records = [json.loads(line) for line in first.stdout.splitlines()]
    terminal = records[-1]
    session_id = terminal["session_id"]
    task_id = terminal["task_run_id"]
    with OperationalStore(state_root).open(StoreOpenMode.READ_ONLY) as handle:
        journal = SqliteOperationalJournal(handle)
        task_a = journal.get_task_run(identity.workspace_id, task_id)
        assert task_a is not None
        assert task_a.status is TaskRunStatus.READY_FOR_ACCEPTANCE
        assert task_a.row_version == 2
        assert len(journal.list_task_outcomes(identity.workspace_id, task_id)) == 1
        assert len(journal.list_session_turns(identity.workspace_id, session_id)) == 1
        assert journal.count_learning_reviews(identity.workspace_id) == 0
    return workspace, state_root, identity, session_id, task_id


def _run_args(workspace, state_root, prompt, *, as_option: bool, session_id: str | None = None):
    args = [
        "run",
        "--workspace",
        str(workspace),
        "--state-root",
        str(state_root),
    ]
    if session_id is not None:
        args.extend(["--resume-session-id", session_id])
    if as_option:
        args.extend(["--prompt", prompt])
    else:
        args.append(prompt)
    return args


@pytest.mark.parametrize("as_option", [False, True])
@pytest.mark.parametrize(
    "prompt",
    [
        "/accept",
        " /task new",
        "/compact 请总结",
        "/status",
        "/new",
        "/exit",
        "/help",
        "/stop",
    ],
)
def test_headless_rejects_known_commands_before_session_assembly_without_side_effects(
    monkeypatch, tmp_path, as_option, prompt
):
    workspace, state_root, identity, session_id, task_id = _seed_ready_task_a(monkeypatch, tmp_path)
    provider = ScriptedModelProvider(["must not run"])
    application = build_application(state_root=state_root)
    application.provider_service.build_active = lambda: (
        provider,
        ModelRef(provider_id="scripted", model_id="test-model"),
        None,
    )
    monkeypatch.setattr(cli_module, "build_application", lambda **_: application)
    monkeypatch.setattr(
        cli_module,
        "build_session_application",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("rejected slash command must not assemble session")
        ),
    )

    result = CliRunner().invoke(
        app,
        _run_args(workspace, state_root, prompt, as_option=as_option, session_id=session_id),
    )

    assert result.exit_code == 2
    assert result.stdout == ""
    assert "does not execute local command" in result.stderr
    assert "morrow" in result.stderr
    assert "--literal-prompt" not in result.stderr
    assert provider.stream_calls == []
    with OperationalStore(state_root).open(StoreOpenMode.READ_ONLY) as handle:
        journal = SqliteOperationalJournal(handle)
        task_a = journal.get_task_run(identity.workspace_id, task_id)
        assert task_a is not None
        assert task_a.status is TaskRunStatus.READY_FOR_ACCEPTANCE
        assert task_a.row_version == 2
        assert len(journal.list_task_outcomes(identity.workspace_id, task_id)) == 1
        assert len(journal.list_session_turns(identity.workspace_id, session_id)) == 1
        assert journal.count_learning_reviews(identity.workspace_id) == 0


@pytest.mark.parametrize("as_option", [False, True])
@pytest.mark.parametrize("prompt", ["/foo", " /bar baz", "/"])
def test_headless_rejects_ambiguous_single_segment_slash_input_with_rewrite_hint(
    monkeypatch, tmp_path, as_option, prompt
):
    workspace, state_root, identity, session_id, task_id = _seed_ready_task_a(monkeypatch, tmp_path)
    provider = ScriptedModelProvider(["must not run"])
    application = build_application(state_root=state_root)
    application.provider_service.build_active = lambda: (
        provider,
        ModelRef(provider_id="scripted", model_id="test-model"),
        None,
    )
    monkeypatch.setattr(cli_module, "build_application", lambda **_: application)
    monkeypatch.setattr(
        cli_module,
        "build_session_application",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("ambiguous slash input must not assemble session")
        ),
    )

    result = CliRunner().invoke(
        app,
        _run_args(workspace, state_root, prompt, as_option=as_option, session_id=session_id),
    )

    assert result.exit_code == 2
    assert result.stdout == ""
    assert "single-segment" in result.stderr
    assert "rewrite" in result.stderr
    assert "--literal-prompt" not in result.stderr
    assert provider.stream_calls == []
    with OperationalStore(state_root).open(StoreOpenMode.READ_ONLY) as handle:
        journal = SqliteOperationalJournal(handle)
        task_a = journal.get_task_run(identity.workspace_id, task_id)
        assert task_a is not None
        assert task_a.status is TaskRunStatus.READY_FOR_ACCEPTANCE
        assert task_a.row_version == 2
        assert len(journal.list_task_outcomes(identity.workspace_id, task_id)) == 1
        assert len(journal.list_session_turns(identity.workspace_id, session_id)) == 1
        assert journal.count_learning_reviews(identity.workspace_id) == 0


@pytest.mark.parametrize("as_option", [False, True])
@pytest.mark.parametrize(
    "prompt",
    [
        "普通描述",
        "/tmp/a.py 解释一下",
        " /tmp/a.py 解释一下",
        "/Users/demo/project/main.py",
        "/status/file",
    ],
)
def test_headless_runs_ordinary_and_clear_path_prompts_verbatim_without_command_calls(
    monkeypatch, tmp_path, as_option, prompt
):
    workspace, state_root, _identity, session_id, _task_id = _seed_ready_task_a(
        monkeypatch, tmp_path
    )
    provider = ScriptedModelProvider(["explained"])
    application = build_application(state_root=state_root)
    application.provider_service.build_active = lambda: (
        provider,
        ModelRef(provider_id="scripted", model_id="test-model"),
        None,
    )
    monkeypatch.setattr(cli_module, "build_application", lambda **_: application)

    command_calls = []

    def forbidden_execute(self, raw):
        command_calls.append(raw)
        raise AssertionError(f"headless must never call CommandService.execute({raw!r})")

    monkeypatch.setattr(CommandService, "execute", forbidden_execute)

    result = CliRunner().invoke(
        app,
        _run_args(workspace, state_root, prompt, as_option=as_option, session_id=session_id),
    )

    assert result.exit_code == 0, result.output
    assert command_calls == []
    assert len(provider.stream_calls) == 1
    assert provider.stream_calls[0][-1].content == prompt
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert records[-1]["kind"] == "run.completed"
    assert records[-1]["stop_reason"] == "stop"


def test_headless_validation_matrix_keeps_conflicting_empty_and_unregistered_refusals(tmp_path):
    workspace = tmp_path / "unregistered"
    workspace.mkdir()
    state_root = tmp_path / "state"

    conflict = CliRunner().invoke(
        app,
        [
            "run",
            "pos",
            "--prompt",
            "opt",
            "--workspace",
            str(workspace),
            "--state-root",
            str(state_root),
        ],
    )
    assert conflict.exit_code == 2
    assert conflict.stdout == ""

    empty = CliRunner().invoke(
        app,
        ["run", "--prompt", "   ", "--workspace", str(workspace), "--state-root", str(state_root)],
    )
    assert empty.exit_code == 2
    assert empty.stdout == ""

    unregistered = CliRunner().invoke(
        app,
        [
            "run",
            "ordinary prompt",
            "--workspace",
            str(workspace),
            "--state-root",
            str(state_root),
        ],
        input="y\n",
    )
    assert unregistered.exit_code == 2
    assert unregistered.stdout == ""
    assert "already registered workspace" in unregistered.stderr


def test_headless_real_session_approval_refusal_reports_needs_approval(monkeypatch, tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    state_root = tmp_path / "state"
    application = build_application(state_root=state_root)
    identity = application.workspace_service.confirm(
        application.workspace_service.resolve(workspace)
    )
    provider = ScriptedModelProvider(
        [
            AssistantMessage(
                content="updating profile",
                tool_calls=(
                    FunctionToolCall(
                        id="call_cfg",
                        name="update_configuration",
                        arguments=(
                            '{"scope":"workspace","target":"profile",'
                            '"operation":"set","path":"name","value":"Blocked"}'
                        ),
                    ),
                ),
            ),
            "finished after denial",
        ]
    )
    application.provider_service.build_active = lambda: (
        provider,
        ModelRef(provider_id="scripted", model_id="test-model"),
        None,
    )
    monkeypatch.setattr(cli_module, "build_application", lambda **_: application)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "update workspace name",
            "--workspace",
            str(workspace),
            "--state-root",
            str(state_root),
        ],
    )

    assert result.exit_code == 2
    loaded = application.project_store.load_profile(identity.workspace_id)
    assert loaded.value is None or loaded.value.profile.name != "Blocked"
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert records[-1]["kind"] == "run.completed"
    assert records[-1]["stop_reason"] == "needs_approval"


def test_headless_real_session_timeout_fails_without_wall_clock_sleep(monkeypatch, tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    state_root = tmp_path / "state"
    application = build_application(state_root=state_root)
    application.workspace_service.confirm(application.workspace_service.resolve(workspace))

    fake_clock = {"now": 100.0}
    monkeypatch.setattr("time.monotonic", lambda: fake_clock["now"])

    class SlowContinuousProvider:
        async def stream(self, _model, _messages, _tools=(), **_kwargs):
            while True:
                fake_clock["now"] += 15.0
                yield ModelEvent(kind="activity", activity="reasoning")

    application.provider_service.build_active = lambda: (
        SlowContinuousProvider(),
        ModelRef(provider_id="scripted", model_id="test-model"),
        None,
    )
    monkeypatch.setattr(cli_module, "build_application", lambda **_: application)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "long task",
            "--workspace",
            str(workspace),
            "--state-root",
            str(state_root),
            "--run-timeout-seconds",
            "10",
        ],
    )

    assert result.exit_code == 2
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert records[-1]["kind"] == "run.completed"
    assert records[-1]["stop_reason"] in {"run_timeout", "provider_timeout"}


def test_headless_resumed_failure_before_turn_start_never_backfills_terminal_ids(
    monkeypatch, tmp_path
):
    workspace, state_root, _identity, session_id, _task_id = _seed_ready_task_a(
        monkeypatch, tmp_path
    )
    application = build_application(state_root=state_root)
    application.provider_service.build_active = lambda: (
        ScriptedModelProvider(["unused"]),
        ModelRef(provider_id="scripted", model_id="test-model"),
        None,
    )
    monkeypatch.setattr(cli_module, "build_application", lambda **_: application)

    real_build_session = cli_module.build_session_application

    def build_failing_session(**kwargs):
        session_app = real_build_session(**kwargs)

        def fail_before_admission(_client_message_id):
            raise RuntimeError("pre-turn admission failure")

        session_app.orchestrator.pre_admission_check = fail_before_admission
        return session_app

    monkeypatch.setattr(cli_module, "build_session_application", build_failing_session)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "follow up",
            "--workspace",
            str(workspace),
            "--state-root",
            str(state_root),
            "--resume-session-id",
            session_id,
        ],
    )

    assert result.exit_code == 2
    records = [json.loads(line) for line in result.stdout.splitlines()]
    terminal = records[-1]
    assert terminal["kind"] == "run.completed"
    assert terminal["session_id"] is None
    assert terminal["task_run_id"] is None
    assert terminal["agent_run_id"] is None
    assert terminal["turn_id"] is None
    assert terminal["metrics"] is None


@pytest.mark.parametrize(
    (
        "case",
        "finish_reason",
        "observation",
        "obs_raises",
        "degraded",
        "stream_failed",
        "cancelled",
        "needs_approval",
        "expected_exit",
        "expected_outcome",
        "expected_stop_reason",
        "expect_agent_run_cleared",
    ),
    [
        (
            "succeeded",
            "stop",
            {
                "agent_run_id": "arun_new",
                "session_id": "ses_1",
                "task_run_id": "task_1",
                "turn_id": "turn_1",
                "terminal_metrics": {"finish_reason": "stop"},
            },
            False,
            False,
            False,
            False,
            False,
            0,
            "succeeded",
            "stop",
            False,
        ),
        (
            "missing_observation",
            "stop",
            None,
            False,
            False,
            False,
            False,
            False,
            2,
            "unconfirmed",
            "stop",
            True,
        ),
        (
            "observation_error",
            "stop",
            None,
            True,
            False,
            False,
            False,
            False,
            2,
            "unconfirmed",
            "stop",
            True,
        ),
        (
            "id_mismatch",
            "stop",
            {
                "agent_run_id": "arun_new",
                "session_id": "ses_1",
                "task_run_id": "task_old",
                "turn_id": "turn_old",
                "terminal_metrics": {"finish_reason": "stop"},
            },
            False,
            False,
            False,
            False,
            False,
            2,
            "unconfirmed",
            "stop",
            True,
        ),
        (
            "missing_metrics",
            "stop",
            {
                "agent_run_id": "arun_new",
                "session_id": "ses_1",
                "task_run_id": "task_1",
                "turn_id": "turn_1",
                "terminal_metrics": None,
            },
            False,
            False,
            False,
            False,
            False,
            2,
            "unconfirmed",
            "stop",
            False,
        ),
        (
            "degraded_dispatch",
            "stop",
            {
                "agent_run_id": "arun_new",
                "session_id": "ses_1",
                "task_run_id": "task_1",
                "turn_id": "turn_1",
                "terminal_metrics": {"finish_reason": "stop"},
            },
            False,
            True,
            False,
            False,
            False,
            2,
            "post_turn_error",
            "stop",
            False,
        ),
        (
            "post_turn_cancelled",
            "stop",
            {
                "agent_run_id": "arun_new",
                "session_id": "ses_1",
                "task_run_id": "task_1",
                "turn_id": "turn_1",
                "terminal_metrics": {"finish_reason": "stop"},
            },
            False,
            False,
            False,
            True,
            False,
            2,
            "post_turn_cancelled",
            "post_turn_cancelled",
            False,
        ),
        (
            "needs_approval",
            "stop",
            {
                "agent_run_id": "arun_new",
                "session_id": "ses_1",
                "task_run_id": "task_1",
                "turn_id": "turn_1",
                "terminal_metrics": {"finish_reason": "stop"},
            },
            False,
            False,
            False,
            False,
            True,
            2,
            "needs_approval",
            "needs_approval",
            False,
        ),
    ],
)
def test_headless_m03_05_terminal_decision_matrix_aligns_exit_and_machine_status(
    monkeypatch,
    tmp_path,
    case,
    finish_reason,
    observation,
    obs_raises,
    degraded,
    stream_failed,
    cancelled,
    needs_approval,
    expected_exit,
    expected_outcome,
    expected_stop_reason,
    expect_agent_run_cleared,
):
    workspace = tmp_path / "project"
    workspace.mkdir()
    state_root = tmp_path / "state"
    approval_holder = {}

    class FakeOrchestrator:
        async def stream(self, _prompt, *, interpret_commands: bool = True):
            assert interpret_commands is False
            if needs_approval:
                await approval_holder["port"].request(object())
            yield AgentEvent(
                type="turn.started",
                event_id="evt_1",
                session_id="ses_1",
                turn_id="turn_1",
                sequence=1,
            )
            yield AgentEvent(
                type="turn.completed",
                event_id="evt_2",
                session_id="ses_1",
                turn_id="turn_1",
                sequence=2,
                payload={"finish_reason": finish_reason},
            )
            yield DispatchResult(degraded=degraded)
            if cancelled:
                import asyncio

                raise asyncio.CancelledError
            if stream_failed:
                raise RuntimeError("sk-secret-raw-failure")

    class FakeApi:
        def get_agent_run_observation(self, _agent_run_id):
            if obs_raises:
                raise RuntimeError("sk-secret-observation-failure")
            if observation is None:
                return None
            return SimpleNamespace(model_dump=lambda mode="json": observation)

        def get_agent_run_fingerprint(self, _agent_run_id):
            return None

    fake_session_app = SimpleNamespace(
        orchestrator=FakeOrchestrator(),
        session=SimpleNamespace(
            session_id="ses_1",
            committer=SimpleNamespace(
                current_task_run_id="task_1", current_agent_run_id="arun_new"
            ),
        ),
        persistence=SimpleNamespace(current_task_run_id="task_1", current_agent_run_id="arun_new"),
        api=FakeApi(),
    )
    fake_application = SimpleNamespace(
        data_root=DataRoot(state_root),
        workspace_service=SimpleNamespace(
            resolve=lambda path: WorkspaceResolution(
                status="existing",
                identity=WorkspaceIdentity(workspace_id="ws_1", path=str(path), display_name="p"),
            )
        ),
    )
    monkeypatch.setattr(cli_module, "build_application", lambda **_: fake_application)
    monkeypatch.setattr(
        cli_module,
        "build_session_application",
        lambda **kwargs: (
            approval_holder.update({"port": kwargs["approval_port"]}) or fake_session_app
        ),
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--workspace",
            str(workspace),
            "--prompt",
            "check",
            "--state-root",
            str(state_root),
        ],
    )
    assert result.exit_code == expected_exit, (case, result.output)
    stdout_records = [json.loads(line) for line in result.stdout.splitlines()]
    assert [r["kind"] for r in stdout_records] == ["agent_event", "agent_event", "run.completed"]
    assert all(r["schema_version"] == 2 for r in stdout_records)
    terminal = stdout_records[-1]
    assert terminal["invocation_outcome"] == expected_outcome
    assert terminal["stop_reason"] == expected_stop_reason
    if expect_agent_run_cleared:
        assert terminal["agent_run_id"] is None
        assert terminal["task_run_id"] is None
    if expected_outcome in {"unconfirmed", "post_turn_error", "post_turn_cancelled"}:
        assert f"headless_outcome={expected_outcome}" in result.stderr
    elif expected_outcome in {"succeeded", "needs_approval"}:
        assert result.stderr == ""


def test_headless_m03_05_unwritable_diagnostics_and_start_rejected_never_leak(
    monkeypatch, tmp_path
):
    workspace = tmp_path / "project"
    workspace.mkdir()
    state_root = tmp_path / "state"
    application = build_application(state_root=state_root)
    application.workspace_service.confirm(application.workspace_service.resolve(workspace))
    application.provider_service.build_active = lambda: (
        ScriptedModelProvider(["done"]),
        ModelRef(provider_id="scripted", model_id="test-model"),
        None,
    )
    monkeypatch.setattr(cli_module, "build_application", lambda **_: application)

    # Diagnostic path beneath an existing regular file cannot be created.
    blocking_file = tmp_path / "not_a_dir"
    blocking_file.write_text("occupied")
    unwritable_log = blocking_file / "diag.jsonl"
    result = CliRunner().invoke(
        app,
        [
            "run",
            "say hello",
            "--workspace",
            str(workspace),
            "--state-root",
            str(state_root),
            "--diagnostic-log",
            str(unwritable_log),
        ],
    )
    assert result.exit_code == 0, result.output
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert records[-1]["kind"] == "run.completed"
    assert records[-1]["stop_reason"] == "stop"
    assert "headless diagnostics unavailable:" in result.stderr
    assert "Traceback" not in result.output

    # Startup rejection emits sanitized start_rejected on stderr and empty stdout.
    monkeypatch.setattr(
        cli_module,
        "build_session_application",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("sk-secret-startup-token")),
    )
    rejected = CliRunner().invoke(
        app,
        ["run", "say hello", "--workspace", str(workspace), "--state-root", str(state_root)],
    )
    assert rejected.exit_code == 2
    assert rejected.stdout == ""
    assert "headless_outcome=start_rejected" in rejected.stderr
    assert "sk-secret-startup-token" not in rejected.stderr
    assert "Traceback" not in rejected.output
