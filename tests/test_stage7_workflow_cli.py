"""Focused command-shape and write-free validation proofs for the Stage 7 CLI."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import OperationalStore
from morrow.bootstrap import build_application
from morrow.core.agent_definitions import AgentDefinitionSource
from morrow.core.agent_runs import AgentDefinitionRef
from morrow.core.models import ModelRef, ProviderConfig, ProviderModelConfig
from morrow.core.store import StoreOpenMode
from morrow.core.workflows.contracts import NodeOutputRef, OutputContract, TaskContract
from morrow.core.workflows.definitions import (
    AgentNodeSource,
    WorkflowBudget,
    WorkflowDefinitionSource,
    WorkflowEdge,
)
from morrow.core.workflows.runs import WorkflowStatus
from morrow.interfaces.cli import app


@pytest.mark.asyncio
async def test_core_publication_replays_the_same_agent_version(tmp_path):
    from test_stage8_core_api import ServerFixture

    fx = ServerFixture(tmp_path)
    try:
        body = {"command_id": "cmd_repeat_publish", "expected_head_revision": 0, "enabled": True}
        path = "/v1/agent-definitions/builtin_direct/publish"
        first = await fx.client.post(path, body)
        replay = await fx.client.post(path, body)
        changed = await fx.client.post(path, {**body, "enabled": False})
        assert first.status == replay.status == 200, (first.body, replay.body)
        assert first.json()["result"]["version"] == replay.json()["result"]["version"]
        assert replay.json()["receipt"]["disposition"] == "replay"
        assert changed.status == 409, changed.body
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_cli_replays_publication_and_revokes_through_the_selected_core(tmp_path, monkeypatch):
    from morrow.interfaces import workflow_cli
    from morrow.interfaces.core_client import CoreConnectionError, CoreRequestUncertainError
    from test_stage8_core_api import ServerFixture

    fx = ServerFixture(tmp_path)
    loop = asyncio.get_running_loop()
    seen = []
    lost = False

    class Client:
        workspace_id = fx.workspace_id

        def request(self, method, path, body=None):
            nonlocal lost
            response = asyncio.run_coroutine_threadsafe(
                fx.client.request(method, path, body=body), loop
            ).result(timeout=8)
            if response.status >= 400:
                raise CoreConnectionError(f"Core returned HTTP {response.status}")
            seen.append(response.json())
            if not lost:
                lost = True
                raise CoreRequestUncertainError("response lost after publication")
            return response.json()

    def discover(_root, selected_core, target):
        assert selected_core == target == fx.workspace_id
        return Client()

    def refuse_local(*_args, **_kwargs):
        pytest.fail("Online definition commands must not open the local store")

    monkeypatch.setattr(workflow_cli.CoreClient, "discover", discover)
    monkeypatch.setattr(workflow_cli, "OperationalStore", refuse_local)
    monkeypatch.setattr(workflow_cli, "build_cli_application", lambda **_: fx.app)

    async def cli(kind, *args):
        return await asyncio.to_thread(
            CliRunner().invoke,
            app,
            [
                kind,
                "--core-workspace-id",
                fx.workspace_id,
                *args,
                "--workspace-id",
                fx.workspace_id,
                "--state-root",
                str(fx.state_root),
            ],
        )

    try:
        published = await cli(
            "agent",
            "publish",
            "builtin_direct",
            "--expected-head-revision",
            "0",
            "--command-id",
            "cmd_cli_publish_agent",
        )
        assert published.exit_code == 0, published.output
        version = json.loads(published.stdout)
        assert version == seen[0]["details"]
        assert seen[1]["receipt"]["disposition"] == "replay"

        args = (
            "publish",
            "builtin_direct_workflow",
            "--expected-head-revision",
            "0",
            "--command-id",
            "cmd_cli_publish_workflow",
        )
        first = await cli("workflow", *args)
        repeated = await cli("workflow", *args)
        assert first.exit_code == repeated.exit_code == 0, (first.output, repeated.output)
        publication, replay = json.loads(first.stdout), json.loads(repeated.stdout)
        assert publication["created"] and not replay["created"]
        assert {**publication, "created": False} == replay
        revision_id = publication["revision"]["workflow_revision_id"]
        revoked = await cli(
            "workflow",
            "revoke",
            revision_id,
            "--reason",
            "Fixture revision retired",
            "--command-id",
            "cmd_cli_revoke_workflow",
        )
        assert revoked.exit_code == 0, revoked.output
        assert json.loads(revoked.stdout)["workflow_revision_id"] == revision_id
    finally:
        fx.close()


def configured_workspace(tmp_path):
    state_root = tmp_path / "state"
    project = tmp_path / "project"
    project.mkdir()
    application = build_application(state_root=state_root)
    identity = application.workspace_service.confirm(application.workspace_service.resolve(project))
    loaded = application.global_store.load()
    application.global_store.update(
        lambda value: value.model_copy(
            update={
                "providers": {
                    "fake": ProviderConfig(
                        adapter="openai-compatible",
                        base_url="https://example.test/v1",
                        models={"m1": ProviderModelConfig(api_model_id="m1")},
                    )
                },
                "active_model": ModelRef(provider_id="fake", model_id="m1"),
            }
        ),
        expected_revision=loaded.revision,
    )
    OperationalStore(state_root).initialize().close()
    return state_root, project, identity


def test_agent_and_workflow_help_expose_the_complete_stage7_surface():
    runner = CliRunner()
    agent = runner.invoke(app, ["agent", "--help"])
    workflow = runner.invoke(app, ["workflow", "--help"])
    assert agent.exit_code == workflow.exit_code == 0
    for command in (
        "list",
        "show",
        "create",
        "edit",
        "validate",
        "publish",
        "enable",
        "disable",
        "revoke",
    ):
        assert command in agent.output
        assert command in workflow.output
    assert "clone" in workflow.output
    for command in ("run", "runs", "status", "pause", "resume", "abandon", "node"):
        assert command in workflow.output


def test_agent_cli_create_and_repeated_validate_do_not_publish(tmp_path):
    state_root, project, identity = configured_workspace(tmp_path)
    source = AgentDefinitionSource(
        definition_id="helper",
        name="Helper",
        role_prompt="Inspect authorization behavior.",
        model_selection=ModelRef(provider_id="fake", model_id="m1"),
    )
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(source.model_dump(mode="json")), encoding="utf-8")
    runner = CliRunner()
    common = ["--dir", str(project), "--state-root", str(state_root)]
    created = runner.invoke(
        app,
        ["agent", "create", "--file", str(path), "--expected-revision", "0", *common],
    )
    assert created.exit_code == 0, created.output
    first = runner.invoke(app, ["agent", "validate", "helper", *common])
    second = runner.invoke(app, ["agent", "validate", "helper", *common])
    assert first.exit_code == second.exit_code == 0
    with OperationalStore(state_root).open(StoreOpenMode.READ_ONLY) as handle:
        journal = SqliteOperationalJournal(handle)
        assert journal.agent_definitions.list_versions(identity.workspace_id) == ()


def test_agent_cli_builtin_is_visible_but_unpublished(tmp_path):
    state_root, project, _identity = configured_workspace(tmp_path)
    result = CliRunner().invoke(
        app,
        [
            "agent",
            "list",
            "--dir",
            str(project),
            "--state-root",
            str(state_root),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    direct = next(item for item in payload if item["definition_id"] == "builtin_direct")
    assert direct["head"] is None
    assert direct["desired_ahead_of_published"] is True

    workflows = CliRunner().invoke(
        app,
        [
            "workflow",
            "list",
            "--dir",
            str(project),
            "--state-root",
            str(state_root),
        ],
    )
    assert workflows.exit_code == 0, workflows.output
    listed = json.loads(workflows.output)
    assert {item["workflow_definition_id"] for item in listed} == {
        "builtin_direct_workflow",
        "builtin_explore_implement_verify",
    }
    assert all(item["head"] is None for item in listed)


def test_workflow_cli_permission_mode_does_not_change_generic_transfer_contract(
    tmp_path, monkeypatch
):
    state_root, project, _identity = configured_workspace(tmp_path)
    monkeypatch.setattr(
        "morrow.adapters.local.sandbox.default_sandbox_backend",
        lambda: SimpleNamespace(probe=lambda: SimpleNamespace(supported=True, reason="available")),
    )
    common = ["--dir", str(project), "--state-root", str(state_root)]
    host = CliRunner().invoke(app, ["workflow", "list", *common])
    sandboxed = CliRunner().invoke(
        app,
        ["workflow", "--permission-mode", "auto-sandboxed", "list", *common],
    )
    assert host.exit_code == sandboxed.exit_code == 0

    def coder_contract(result):
        values = json.loads(result.output)
        template = next(
            item
            for item in values
            if item["workflow_definition_id"] == "builtin_explore_implement_verify"
        )
        coder = next(item for item in template["source"]["nodes"] if item["node_id"] == "coder")
        return coder["output_contracts"][0]["kind"]

    assert coder_contract(host) == "TextResult"
    assert coder_contract(sandboxed) == "TextResult"

    template = next(
        item
        for item in json.loads(sandboxed.output)
        if item["workflow_definition_id"] == "builtin_explore_implement_verify"
    )
    assert template["source"]["default_budget"] == {
        "admission_timeout_seconds": None,
        "default_node_max_agent_generation_requests": None,
        "max_agent_generation_requests": None,
        "max_concurrency": 1,
    }


def test_workflow_clone_creates_an_editable_user_source(tmp_path):
    state_root, project, _identity = configured_workspace(tmp_path)
    common = ["--dir", str(project), "--state-root", str(state_root)]
    result = CliRunner().invoke(
        app,
        [
            "workflow",
            "clone",
            "builtin_explore_implement_verify",
            "custom_delivery_flow",
            "--name",
            "Custom delivery flow",
            "--expected-revision",
            "0",
            *common,
        ],
    )

    assert result.exit_code == 0, result.output
    assert result.stderr.startswith("command_id: cmd_")
    payload = json.loads(result.stdout)
    assert payload["source_revision"] == 1
    assert payload["source"]["workflow_definition_id"] == "custom_delivery_flow"
    assert payload["source"]["origin"] == "user"
    assert payload["source"]["name"] == "Custom delivery flow"
    assert all(
        output["kind"] == "TextResult"
        for node in payload["source"]["nodes"]
        for output in node["output_contracts"]
    )

    shown = CliRunner().invoke(app, ["workflow", "show", "custom_delivery_flow", *common])
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.output)["origin"] == "user"


def test_workflow_run_revision_and_ensure_published_are_unambiguous(tmp_path):
    state_root, project, _identity = configured_workspace(tmp_path)
    common = [
        "workflow",
        "run",
        "pipeline",
        "--session",
        "ses_missing",
        "--root-task",
        "task_missing",
        "--expected-task-version",
        "1",
        "--task",
        "inspect",
        "--dir",
        str(project),
        "--state-root",
        str(state_root),
    ]
    runner = CliRunner()
    missing = runner.invoke(app, common)
    ambiguous = runner.invoke(
        app,
        [
            *common,
            "--revision",
            "wrev_old",
            "--ensure-published",
            "--expected-head-revision",
            "0",
        ],
    )
    assert missing.exit_code == ambiguous.exit_code == 2
    assert "requires an exact --revision" in missing.output
    assert "omit --revision" in ambiguous.output


def test_workflow_validate_serializes_nonempty_diagnostics(tmp_path):
    state_root, project, _identity = configured_workspace(tmp_path)
    source = WorkflowDefinitionSource(
        workflow_definition_id="invalid_pipeline",
        name="Invalid pipeline",
        default_budget=WorkflowBudget(
            max_agent_generation_requests=3,
            default_node_max_agent_generation_requests=3,
            admission_timeout_seconds=30,
            max_concurrency=1,
        ),
        nodes=(
            AgentNodeSource(
                node_id="worker",
                agent_definition_ref=AgentDefinitionRef(
                    definition_id="missing",
                    version_id="adev_missing",
                    content_hash="a" * 64,
                ),
                task_contract=TaskContract(objective="Inspect"),
                output_contracts=(OutputContract(slot="result"),),
                access_mode="read",
            ),
        ),
        required_outputs=(NodeOutputRef(node_id="worker", output_slot="result"),),
    )
    path = tmp_path / "workflow.yaml"
    path.write_text(yaml.safe_dump(source.model_dump(mode="json")), encoding="utf-8")
    common = ["--dir", str(project), "--state-root", str(state_root)]
    runner = CliRunner()

    created = runner.invoke(
        app,
        ["workflow", "create", "--file", str(path), "--expected-revision", "0", *common],
    )
    validated = runner.invoke(app, ["workflow", "validate", "invalid_pipeline", *common])

    assert created.exit_code == 0, created.output
    assert validated.exit_code == 0, validated.output
    payload = json.loads(validated.output)
    assert payload["candidate"] is None
    assert payload["diagnostics"][0]["severity"] == "error"
    assert payload["diagnostics"][0]["code"] == "agent_version_unresolved"


def test_workflow_publish_with_warning_reports_success_after_commit(tmp_path):
    state_root, project, _identity = configured_workspace(tmp_path)
    runner = CliRunner()
    common = ["--dir", str(project), "--state-root", str(state_root)]
    agent = AgentDefinitionSource(
        definition_id="worker",
        name="Worker",
        role_prompt="Inspect the requested files.",
        model_selection=ModelRef(provider_id="fake", model_id="m1"),
    )
    agent_path = tmp_path / "agent.yaml"
    agent_path.write_text(yaml.safe_dump(agent.model_dump(mode="json")), encoding="utf-8")
    created_agent = runner.invoke(
        app,
        ["agent", "create", "--file", str(agent_path), "--expected-revision", "0", *common],
    )
    published_agent = runner.invoke(
        app,
        [
            "agent",
            "publish",
            "worker",
            "--expected-head-revision",
            "0",
            "--command-id",
            "cmd_agent",
            *common,
        ],
    )
    assert created_agent.exit_code == published_agent.exit_code == 0
    version = json.loads(published_agent.output)
    ref = AgentDefinitionRef(
        definition_id="worker",
        version_id=version["version_id"],
        content_hash=version["content_hash"],
    )
    workflow = WorkflowDefinitionSource(
        workflow_definition_id="warning_pipeline",
        name="Warning pipeline",
        default_budget=WorkflowBudget(
            max_agent_generation_requests=6,
            default_node_max_agent_generation_requests=3,
            admission_timeout_seconds=30,
            max_concurrency=1,
        ),
        nodes=(
            AgentNodeSource(
                node_id="unconsumed",
                agent_definition_ref=ref,
                task_contract=TaskContract(objective="Inspect"),
                output_contracts=(OutputContract(slot="notes"),),
                access_mode="read",
            ),
            AgentNodeSource(
                node_id="final",
                agent_definition_ref=ref,
                task_contract=TaskContract(objective="Summarize"),
                output_contracts=(OutputContract(slot="result"),),
                access_mode="read",
            ),
        ),
        edges=(WorkflowEdge(from_node_id="unconsumed", to_node_id="final"),),
        required_outputs=(NodeOutputRef(node_id="final", output_slot="result"),),
    )
    workflow_path = tmp_path / "workflow-warning.yaml"
    workflow_path.write_text(yaml.safe_dump(workflow.model_dump(mode="json")), encoding="utf-8")
    created_workflow = runner.invoke(
        app,
        [
            "workflow",
            "create",
            "--file",
            str(workflow_path),
            "--expected-revision",
            "0",
            *common,
        ],
    )
    published_workflow = runner.invoke(
        app,
        [
            "workflow",
            "publish",
            "warning_pipeline",
            "--expected-head-revision",
            "0",
            "--command-id",
            "cmd_workflow",
            *common,
        ],
    )

    assert created_workflow.exit_code == 0, created_workflow.output
    assert published_workflow.exit_code == 0, published_workflow.output
    payload = json.loads(published_workflow.output)
    assert payload["created"] is True
    assert payload["diagnostics"][0]["severity"] == "warning"
    assert payload["diagnostics"][0]["code"] == "unconsumed_outputs"
    shown = runner.invoke(app, ["workflow", "show", "warning_pipeline", *common])
    assert (
        json.loads(shown.output)["head"]["workflow_revision_id"]
        == payload["revision"]["workflow_revision_id"]
    )


@dataclass(frozen=True)
class _FakeStartedRun:
    workflow_run_id: str = "wrun_visible"


@dataclass(frozen=True)
class _FakeStartResult:
    run: _FakeStartedRun = _FakeStartedRun()


@dataclass(frozen=True)
class _FakeTerminalRun:
    status: WorkflowStatus


@dataclass(frozen=True)
class _FakeForegroundResult:
    workflow_revision_id: str
    published: bool
    run: _FakeTerminalRun


@pytest.mark.parametrize(
    ("status", "expected_exit"),
    [
        (WorkflowStatus.COMPLETED, 0),
        (WorkflowStatus.FAILED, 1),
        (WorkflowStatus.CANCELLED, 1),
        (WorkflowStatus.BLOCKED, 1),
    ],
)
def test_workflow_run_prints_durable_id_early_and_maps_terminal_exit(
    tmp_path, monkeypatch, status, expected_exit
):
    import sys

    state_root, project, _ = configured_workspace(tmp_path)
    seen_before_drive = []

    class Management:
        def requires_client_message(self, *_args, **_kwargs):
            return False

        def start_foreground(self, _command):
            return _FakeStartResult()

        async def drive_foreground(self, _started):
            # Durable run identity must already be visible on stderr before waiting on the driver.
            seen_before_drive.append(sys.stderr.buffer.getvalue().decode("utf-8"))
            return _FakeForegroundResult(
                workflow_revision_id="wrev_exact",
                published=False,
                run=_FakeTerminalRun(status=status),
            )

    products = SimpleNamespace(
        workflow_management=Management(),
        persistence=SimpleNamespace(store_session=SimpleNamespace(close=lambda: None)),
    )
    monkeypatch.setattr(
        "morrow.interfaces.workflow_cli._session_management", lambda *_args: products
    )
    result = CliRunner().invoke(
        app,
        [
            "workflow",
            "run",
            "pipeline",
            "--revision",
            "wrev_exact",
            "--session",
            "ses_one",
            "--root-task",
            "task_one",
            "--expected-task-version",
            "1",
            "--task",
            "inspect",
            "--command-id",
            "cmd_one",
            "--dir",
            str(project),
            "--state-root",
            str(state_root),
        ],
    )

    assert result.exit_code == expected_exit, result.output
    assert seen_before_drive == ["command_id: cmd_one\nworkflow_run_id: wrun_visible\n"]
    assert result.stderr.splitlines() == [
        "command_id: cmd_one",
        "workflow_run_id: wrun_visible",
    ]
    payload = json.loads(result.stdout)
    assert payload == {
        "published": False,
        "run": {"status": status.value},
        "workflow_revision_id": "wrev_exact",
    }


def test_workflow_run_ensure_published_and_rerun_keep_stdout_parseable_json(tmp_path, monkeypatch):
    from morrow.interfaces.core_client import CoreClient, CoreNotRunningError

    state_root, project, identity = configured_workspace(tmp_path)
    common = ["--dir", str(project), "--state-root", str(state_root)]

    class IdSource:
        def __init__(self):
            self.n = 0

        def new_id(self, prefix):
            self.n += 1
            return f"{prefix}_auto_{self.n}"

    class Management:
        def publish_workflow(self, definition_id, *, expected_head_revision, command_id):
            assert definition_id == "pipeline"
            assert expected_head_revision == 0
            assert command_id.startswith("cmd_auto_")
            return SimpleNamespace(
                created=True,
                revision=SimpleNamespace(workflow_revision_id="wrev_published"),
            )

        def requires_client_message(self, *_args, **_kwargs):
            return True

        def start_foreground(self, command):
            assert command.command_id.startswith("cmd_auto_")
            assert command.client_message_id.startswith("msg_auto_")
            return _FakeStartResult()

        async def drive_foreground(self, _started):
            return _FakeForegroundResult(
                workflow_revision_id="wrev_published",
                published=False,
                run=_FakeTerminalRun(status=WorkflowStatus.COMPLETED),
            )

        def rerun(self, workflow_run_id, *, full, command_id):
            assert workflow_run_id == "wrun_parent"
            assert full is True
            assert command_id == "cmd_rerun_offline"

            @dataclass(frozen=True)
            class _RerunChild:
                workflow_run_id: str
                run_relation: str

            @dataclass(frozen=True)
            class _RerunResult:
                child: _RerunChild
                full: bool

            return _RerunResult(
                child=_RerunChild(workflow_run_id="wrun_child_offline", run_relation="rerun"),
                full=full,
            )

    products = SimpleNamespace(
        workflow_management=Management(),
        persistence=SimpleNamespace(
            id_source=IdSource(),
            store_session=SimpleNamespace(close=lambda: None),
        ),
    )
    monkeypatch.setattr(
        "morrow.interfaces.workflow_cli._session_management", lambda *_args, **_kwargs: products
    )

    # 1. workflow run --ensure-published with auto command_id & client_message_id.
    run_res = CliRunner().invoke(
        app,
        [
            "workflow",
            "run",
            "pipeline",
            "--ensure-published",
            "--expected-head-revision",
            "0",
            "--session",
            "ses_one",
            "--root-task",
            "task_one",
            "--expected-task-version",
            "1",
            "--task",
            "inspect",
            *common,
        ],
    )
    assert run_res.exit_code == 0, run_res.output
    assert run_res.stderr.splitlines() == [
        "command_id: cmd_auto_1",
        "publish_command_id: cmd_auto_2",
        "published_revision: wrev_published",
        "client_message_id: msg_auto_3",
        "workflow_run_id: wrun_visible",
    ]
    assert json.loads(run_res.stdout) == {
        "published": True,
        "run": {"status": "completed"},
        "workflow_revision_id": "wrev_published",
    }

    # 2. Offline workflow rerun.
    from contextlib import contextmanager

    @contextmanager
    def fake_runtime(*_args, **_kwargs):
        yield products

    def no_core(*_args):
        raise CoreNotRunningError("offline fixture")

    monkeypatch.setattr(CoreClient, "discover", no_core)
    monkeypatch.setattr("morrow.interfaces.workflow_cli._runtime_for_run", fake_runtime)
    offline_rerun = CliRunner().invoke(
        app,
        [
            "workflow",
            "rerun",
            "wrun_parent",
            "--full",
            "--command-id",
            "cmd_rerun_offline",
            *common,
        ],
    )
    assert offline_rerun.exit_code == 0, offline_rerun.output
    assert offline_rerun.stderr.splitlines() == [
        "command_id: cmd_rerun_offline",
        "new_budget_root: wrun_child_offline",
    ]
    assert json.loads(offline_rerun.stdout) == {
        "child": {"run_relation": "rerun", "workflow_run_id": "wrun_child_offline"},
        "full": True,
    }

    # 3. Online workflow rerun via Core.
    calls = []

    class FakeCoreClient:
        workspace_id = identity.workspace_id
        workspace_scoped_workflows = True

        def request(self, method, path, body=None):
            calls.append((method, path, body))
            return {
                "result": {
                    "child": {"workflow_run_id": "wrun_child_online", "run_relation": "rerun"},
                    "full": False,
                }
            }

    monkeypatch.setattr(CoreClient, "discover", lambda *_: FakeCoreClient())
    online_rerun = CliRunner().invoke(
        app,
        ["workflow", "rerun", "wrun_parent", *common],
    )
    assert online_rerun.exit_code == 0, online_rerun.output
    stderr_lines = online_rerun.stderr.splitlines()
    assert len(stderr_lines) == 2
    assert stderr_lines[0].startswith("command_id: cmd_")
    assert stderr_lines[1] == "new_budget_root: wrun_child_online"
    cmd_id = stderr_lines[0].split(": ", 1)[1]
    assert calls == [
        ("POST", "/v1/workflow-runs/wrun_parent/rerun", {"command_id": cmd_id, "full": False})
    ]
    assert json.loads(online_rerun.stdout) == {
        "child": {"run_relation": "rerun", "workflow_run_id": "wrun_child_online"},
        "full": False,
    }


def test_workflow_pause_cli_reports_truthful_state(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from datetime import UTC, datetime, timedelta

    from morrow.core.workflows.contracts import ArtifactBinding
    from morrow.core.workflows.runs import WorkflowRun

    project = tmp_path / "project"
    project.mkdir()
    stamp = datetime(2026, 9, 1, tzinfo=UTC)
    paused_run = WorkflowRun(
        workflow_run_id="wrun_paused",
        workspace_id="ws_one",
        workflow_revision_id="wrev_one",
        root_task_run_id="task_root",
        budget_snapshot=WorkflowBudget(
            max_agent_generation_requests=10,
            default_node_max_agent_generation_requests=3,
            admission_timeout_seconds=300,
            max_concurrency=1,
        ),
        status="paused",
        pause_requested=True,
        started_at=stamp,
        admission_deadline_at=stamp + timedelta(seconds=300),
        input_artifacts=(
            ArtifactBinding(name="task", artifact_id="art_one", contract={"kind": "TaskContract"}),
        ),
    )

    class Journal:
        def transact(self, work):
            return work(self)

        def get_application_command_receipt(self, workspace, command):
            return None

        def put_application_command_receipt_in_txn(self, workspace, receipt):
            assert workspace == receipt.workspace_id == "ws_one"
            assert receipt.operation == "workflow_pause"
            assert receipt.result_id == "wrun_paused"
            return receipt

        @property
        def workflows(self):
            return self

        def get_run(self, workspace, run_id):
            assert workspace == "ws_one" and run_id == paused_run.workflow_run_id
            return paused_run

    class Transitions:
        journal = Journal()
        workspace_id = "ws_one"

        def request_pause(self, workflow_run_id, *, command_id):
            assert command_id.startswith("cmd_")
            assert workflow_run_id == "wrun_paused"
            return paused_run

    @contextmanager
    def control(**_kwargs):
        yield Transitions()

    from morrow.bootstrap import build_application

    state_root = tmp_path / "state"
    application = build_application(state_root=state_root)
    application.workspace_service.confirm(application.workspace_service.resolve(project))
    monkeypatch.setattr("morrow.interfaces.workflow_cli._control_service", control)
    result = CliRunner().invoke(
        app,
        [
            "workflow",
            "pause",
            "wrun_paused",
            "--dir",
            str(project),
            "--state-root",
            str(state_root),
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    ack = json.loads(result.stderr.splitlines()[-1])
    assert ack["stage"] == "accepted"
    assert ack["command_receipt"]["operation"] == "workflow_pause"
    assert payload["status"] == "paused"
    assert payload["pause_requested"] is True


def test_workflow_control_routes_to_core_or_requires_the_offline_writer(tmp_path, monkeypatch):
    from morrow.bootstrap import build_application
    from morrow.interfaces.core_client import CoreClient, CoreNotRunningError
    from morrow.services.workspace import WorkspaceWriterLock

    directory = tmp_path / "workspace"
    directory.mkdir()
    state = tmp_path / "state"
    application = build_application(state_root=state)
    identity = application.workspace_service.confirm(
        application.workspace_service.resolve(directory)
    )
    calls = []

    class Client:
        workspace_id = "ws_other"
        workspace_scoped_workflows = True

        def request(self, method, path, body=None):
            calls.append((method, path, body))
            return {"result": {"run": {"status": "paused"}}}

    def unavailable(*_):
        raise CoreNotRunningError("fixture offline")

    arguments = [
        "workflow",
        "pause",
        "wrun_target",
        "--command-id",
        "cmd_fixture",
        "--dir",
        str(directory),
        "--state-root",
        str(state),
    ]
    with WorkspaceWriterLock(application.data_root, identity.workspace_id):
        monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())
        online = CliRunner().invoke(app, arguments)
        assert online.exit_code == 0, online.output
        assert calls == [
            (
                "POST",
                f"/v1/workspaces/{identity.workspace_id}/workflow-runs/wrun_target/pause",
                {"command_id": "cmd_fixture"},
            )
        ]
        monkeypatch.setattr(Client, "workspace_scoped_workflows", False)
        foreign = CliRunner().invoke(app, arguments)
        assert foreign.exit_code == 2, foreign.output
        assert "正在被另一个 Morrow 会话使用" in foreign.output
        assert len(calls) == 1
        monkeypatch.setattr(CoreClient, "discover", unavailable)
        offline = CliRunner().invoke(app, arguments)
        assert offline.exit_code == 2, offline.output
        assert "正在被另一个 Morrow 会话使用" in offline.output


def test_offline_cli_and_core_share_definition_tool_catalog_without_credentials(
    tmp_path, monkeypatch
):
    from morrow.bootstrap import build_session_application
    from morrow.core.agent_definitions import ToolRequirement
    from morrow.interfaces import workflow_cli

    state_root, project, identity = configured_workspace(tmp_path)
    runner = CliRunner()
    common = ["--dir", str(project), "--state-root", str(state_root)]

    # Offline definition management must succeed with zero Provider credentials.
    class RefusingCredentials:
        source = "file"

        def get(self, *_args, **_kwargs):
            raise AssertionError(
                "offline definition validation/publication must not read credentials"
            )

        def get_secret(self, *_args, **_kwargs):
            raise AssertionError(
                "offline definition validation/publication must not read credentials"
            )

    monkeypatch.setattr(
        workflow_cli,
        "build_cli_application",
        lambda **kwargs: build_application(**kwargs, credentials=RefusingCredentials()),
    )

    def _core_management():
        application = build_application(state_root=state_root, credentials=RefusingCredentials())
        products = build_session_application(
            application, identity, workflow_only=True, persist_session=False
        )
        return products

    def _write_yaml(name, model):
        path = tmp_path / name
        path.write_text(yaml.safe_dump(model.model_dump(mode="json")), encoding="utf-8")
        return path

    def _dump_validation(result):
        return json.loads(
            json.dumps(
                workflow_cli._jsonable(result), ensure_ascii=False, sort_keys=True, allow_nan=False
            )
        )

    # 1. Required code_symbols (read): offline CLI and Core must match identically.
    code_agent = AgentDefinitionSource(
        definition_id="code_reader",
        name="Code Reader",
        role_prompt="Inspect symbols.",
        model_selection=ModelRef(provider_id="fake", model_id="m1"),
        access_mode_ceiling="read",
        tool_requirements=(ToolRequirement(name="code_symbols", requirement="required"),),
    )
    agent_path = _write_yaml("code-agent.yaml", code_agent)
    assert (
        runner.invoke(
            app, ["agent", "create", "--file", str(agent_path), "--expected-revision", "0", *common]
        ).exit_code
        == 0
    )
    cli_agent_val = runner.invoke(app, ["agent", "validate", "code_reader", *common])
    assert cli_agent_val.exit_code == 0, cli_agent_val.output
    cli_agent_pub = runner.invoke(
        app,
        [
            "agent",
            "publish",
            "code_reader",
            "--expected-head-revision",
            "0",
            "--command-id",
            "cmd_pub_code_agent",
            *common,
        ],
    )
    assert cli_agent_pub.exit_code == 0, cli_agent_pub.output
    cli_agent_replay = runner.invoke(
        app,
        [
            "agent",
            "publish",
            "code_reader",
            "--expected-head-revision",
            "0",
            "--command-id",
            "cmd_pub_code_agent",
            *common,
        ],
    )
    assert cli_agent_replay.exit_code == 0, cli_agent_replay.output
    version = json.loads(cli_agent_pub.stdout)
    assert json.loads(cli_agent_replay.stdout) == version

    ref = AgentDefinitionRef(
        definition_id="code_reader",
        version_id=version["version_id"],
        content_hash=version["content_hash"],
    )
    code_workflow = WorkflowDefinitionSource(
        workflow_definition_id="code_flow",
        name="Code flow",
        default_budget=WorkflowBudget(max_concurrency=1),
        nodes=(
            AgentNodeSource(
                node_id="inspect",
                agent_definition_ref=ref,
                task_contract=TaskContract(objective="Inspect symbols"),
                output_contracts=(OutputContract(slot="result"),),
                access_mode="read",
            ),
        ),
        required_outputs=(NodeOutputRef(node_id="inspect", output_slot="result"),),
    )
    wf_path = _write_yaml("code-workflow.yaml", code_workflow)
    assert (
        runner.invoke(
            app, ["workflow", "create", "--file", str(wf_path), "--expected-revision", "0", *common]
        ).exit_code
        == 0
    )
    cli_wf_val = runner.invoke(app, ["workflow", "validate", "code_flow", *common])
    assert cli_wf_val.exit_code == 0, cli_wf_val.output
    cli_wf_json = json.loads(cli_wf_val.stdout)

    products = _core_management()
    try:
        core_agent_val = _dump_validation(
            products.workflow_management.validate_agent("code_reader")
        )
        core_wf_val = _dump_validation(products.workflow_management.validate_workflow("code_flow"))
        assert json.loads(cli_agent_val.stdout) == core_agent_val
        assert cli_wf_json == core_wf_val
        assert cli_wf_json["candidate"] is not None
        assert cli_wf_json["diagnostics"] == []
        assert cli_wf_json["candidate"]["nodes"][0]["resolved_tool_requirements"] == [
            {"name": "code_symbols", "requirement": "required"}
        ]
    finally:
        products.persistence.store_session.close()

    # Workflow publish + idempotent replay offline.
    pub_args = [
        "workflow",
        "publish",
        "code_flow",
        "--expected-head-revision",
        "0",
        "--command-id",
        "cmd_pub_code_flow",
        *common,
    ]
    pub_first = runner.invoke(app, pub_args)
    pub_replay = runner.invoke(app, pub_args)
    assert pub_first.exit_code == pub_replay.exit_code == 0, (pub_first.output, pub_replay.output)
    first_json, replay_json = json.loads(pub_first.stdout), json.loads(pub_replay.stdout)
    assert first_json["created"] is True
    assert replay_json["created"] is False
    assert first_json["revision"] == replay_json["revision"]

    # 2. Optional capability disabled (promote_sandbox_changes under manual mode) and unknown tool.
    for agent_rev, (definition_id, tool_name) in enumerate(
        (
            ("sandbox_required", "promote_sandbox_changes"),
            ("unknown_required", "nonexistent_tool"),
        ),
        start=1,
    ):
        agent_src = AgentDefinitionSource(
            definition_id=definition_id,
            name=definition_id,
            role_prompt="Test capability checks.",
            model_selection=ModelRef(provider_id="fake", model_id="m1"),
            access_mode_ceiling="write",
            tool_requirements=(ToolRequirement(name=tool_name, requirement="required"),),
        )
        p = _write_yaml(f"{definition_id}.yaml", agent_src)
        created_bad = runner.invoke(
            app,
            ["agent", "create", "--file", str(p), "--expected-revision", str(agent_rev), *common],
        )
        assert created_bad.exit_code == 0, created_bad.output
        cli_bad = runner.invoke(app, ["agent", "validate", definition_id, *common])
        assert cli_bad.exit_code == 2
        products = _core_management()
        try:
            with pytest.raises(ValueError, match="absent or denied"):
                products.workflow_management.validate_agent(definition_id)
        finally:
            products.persistence.store_session.close()

    # 3. Read-only node requesting a write tool -> both CLI and Core report required_tool_denied.
    writer_agent = AgentDefinitionSource(
        definition_id="writer_agent",
        name="Writer",
        role_prompt="Edit files.",
        model_selection=ModelRef(provider_id="fake", model_id="m1"),
        access_mode_ceiling="write",
        tool_requirements=(ToolRequirement(name="edit", requirement="required"),),
    )
    writer_path = _write_yaml("writer-agent.yaml", writer_agent)
    created_writer = runner.invoke(
        app,
        ["agent", "create", "--file", str(writer_path), "--expected-revision", "3", *common],
    )
    assert created_writer.exit_code == 0, created_writer.output
    writer_pub = runner.invoke(
        app,
        [
            "agent",
            "publish",
            "writer_agent",
            "--expected-head-revision",
            "0",
            "--command-id",
            "cmd_pub_writer",
            *common,
        ],
    )
    assert writer_pub.exit_code == 0, writer_pub.output
    writer_ver = json.loads(writer_pub.stdout)
    writer_ref = AgentDefinitionRef(
        definition_id="writer_agent",
        version_id=writer_ver["version_id"],
        content_hash=writer_ver["content_hash"],
    )
    ro_write_wf = WorkflowDefinitionSource(
        workflow_definition_id="ro_requests_write",
        name="Read-only node requesting write",
        default_budget=WorkflowBudget(max_concurrency=1),
        nodes=(
            AgentNodeSource(
                node_id="readonly_step",
                agent_definition_ref=writer_ref,
                task_contract=TaskContract(objective="Read only"),
                output_contracts=(OutputContract(slot="result"),),
                access_mode="read",
            ),
        ),
        required_outputs=(NodeOutputRef(node_id="readonly_step", output_slot="result"),),
    )
    ro_path = _write_yaml("ro-write-wf.yaml", ro_write_wf)
    created_ro = runner.invoke(
        app,
        ["workflow", "create", "--file", str(ro_path), "--expected-revision", "1", *common],
    )
    assert created_ro.exit_code == 0, created_ro.output
    cli_ro_val = runner.invoke(app, ["workflow", "validate", "ro_requests_write", *common])
    assert cli_ro_val.exit_code == 0, cli_ro_val.output
    cli_ro_json = json.loads(cli_ro_val.stdout)
    products = _core_management()
    try:
        core_ro_json = _dump_validation(
            products.workflow_management.validate_workflow("ro_requests_write")
        )
        assert cli_ro_json == core_ro_json
        assert cli_ro_json["candidate"] is None
        assert [d["code"] for d in cli_ro_json["diagnostics"]] == ["required_tool_denied"]
    finally:
        products.persistence.store_session.close()

    # 4. Exact catalog equality between offline CLI and Core under both Host and Native Sandbox.
    from morrow.core.capabilities import PermissionPreset, PermissionProfile

    monkeypatch.setattr(
        "morrow.adapters.local.sandbox.default_sandbox_backend",
        lambda: SimpleNamespace(probe=lambda: SimpleNamespace(supported=True, reason="available")),
    )
    monkeypatch.setattr(
        "morrow.bootstrap.default_sandbox_backend",
        lambda: SimpleNamespace(probe=lambda: SimpleNamespace(supported=True, reason="available")),
    )
    for preset in (PermissionPreset.MANUAL, PermissionPreset.AUTO_SANDBOXED):
        profile = PermissionProfile.from_preset(preset)
        token = workflow_cli._CLI_PERMISSION_PROFILE.set(profile)
        try:
            with workflow_cli._definition_services(
                write=False,
                workspace_id=identity.workspace_id,
                directory=project,
                state_root=state_root,
            ) as ctx:
                cli_catalog = ctx[3].workflow_publication.catalog
        finally:
            workflow_cli._CLI_PERMISSION_PROFILE.reset(token)
        application = build_application(state_root=state_root, credentials=RefusingCredentials())
        products = build_session_application(
            application,
            identity,
            permission_profile=profile,
            workflow_only=True,
            persist_session=False,
        )
        try:
            core_catalog = products.workflow_management.workflow_publication.catalog
            assert cli_catalog == core_catalog
            assert ("promote_sandbox_changes" in cli_catalog.allowed_tools) is (
                preset is PermissionPreset.AUTO_SANDBOXED
            )
        finally:
            products.persistence.store_session.close()

    # With native sandbox enabled, promote_sandbox_changes validates cleanly offline too.
    sandbox_ok = runner.invoke(
        app,
        [
            "agent",
            "--permission-mode",
            "auto-sandboxed",
            "validate",
            "sandbox_required",
            *common,
        ],
    )
    assert sandbox_ok.exit_code == 0, sandbox_ok.output


def test_explicit_core_read_target_and_unsupported_read(tmp_path, monkeypatch):
    from morrow.interfaces.core_client import CoreClient

    state, project, workspace = configured_workspace(tmp_path)
    seen = []

    class Client:
        workspace_id = "ws_selected_core"
        workspace_scoped_workflows = True

        def request(self, method, path, body=None):
            seen.append((method, path, body))
            return {"view": {"run": {"workflow_run_id": "wrun_one", "status": "paused"}}}

    def discover(_root, selected, target):
        assert selected == "ws_selected_core"
        assert target == workspace.workspace_id
        return Client()

    monkeypatch.setattr(CoreClient, "discover", discover)
    runner = CliRunner()
    opts = ["--dir", str(project), "--state-root", str(state)]
    base = ["workflow", "--core-workspace-id", "ws_selected_core"]
    result = runner.invoke(app, [*base, "status", "wrun_one", *opts])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["run"]["status"] == "paused"
    assert "workflow_output_format=core-v1" in result.stderr
    assert seen == [
        ("GET", f"/v1/workspaces/{workspace.workspace_id}/workflow-runs/wrun_one", None)
    ]
    result = runner.invoke(app, [*base, "consistency", *opts])
    assert result.exit_code == 2
    assert "no Core endpoint" in result.stderr
    for kind in ("agent", "workflow"):
        result = runner.invoke(
            app, [kind, "--core-workspace-id", "ws_selected_core", "validate", "fixture", *opts]
        )
        assert result.exit_code == 2
        assert f"{kind.capitalize()} validate has no Core endpoint" in result.stderr
    assert len(seen) == 1


def test_abandon_cli_prints_run_in_online_and_offline_modes(monkeypatch):
    from morrow.interfaces import workflow_cli

    @dataclass
    class CancelledRun:
        workflow_run_id: str = "wrun_target"
        status: WorkflowStatus = WorkflowStatus.CANCELLED

    run = {"workflow_run_id": "wrun_target", "status": WorkflowStatus.CANCELLED}
    receipt = {"command_id": "cmd_abandon", "disposition": "accepted"}
    arguments = [
        "workflow",
        "abandon",
        "wrun_target",
        "--expected-row-version",
        "4",
        "--command-id",
        "cmd_abandon",
    ]

    @contextmanager
    def online(*args, **kwargs):
        def submit(*, expected_row_version):
            assert expected_row_version == 4
            workflow_cli._report_control(receipt, "settled")
            return {"run": run, "cancel_settled": True}

        yield submit, "cmd_abandon"

    @contextmanager
    def offline(*args, **kwargs):
        yield None, "cmd_abandon"

    @contextmanager
    def service(**kwargs):
        def recorded(*_):
            return receipt if accepted else None

        def abandon(*args, **kwargs):
            nonlocal accepted
            accepted = True
            return CancelledRun()

        accepted = False
        yield SimpleNamespace(
            transitions=SimpleNamespace(
                journal=SimpleNamespace(get_application_command_receipt=recorded),
                workspace_id="ws_one",
            ),
            abandon=abandon,
        )

    monkeypatch.setattr(workflow_cli, "_abandon_service", service)
    runner = CliRunner()
    monkeypatch.setattr(workflow_cli, "_workflow_control_target", online)
    remote = runner.invoke(app, arguments)
    monkeypatch.setattr(workflow_cli, "_workflow_control_target", offline)
    local = runner.invoke(app, arguments)
    assert remote.exit_code == local.exit_code == 0, (remote.output, local.output)
    assert json.loads(remote.stdout) == json.loads(local.stdout) == run
    assert json.loads(remote.stderr) == json.loads(local.stderr)


@pytest.mark.parametrize("command", [("plan",), ("policy", "set")])
def test_workflow_cli_does_not_swallow_unexpected_runtime_error(tmp_path, monkeypatch, command):
    from morrow.interfaces import workflow_cli

    path = tmp_path / "request.json"
    path.write_text("{}")

    def fault(*_):
        raise RuntimeError("unexpected internal failure")

    monkeypatch.setattr(workflow_cli, "_source", fault)
    options = ["--expected-revision", "0"] if command[0] == "policy" else []
    with pytest.raises(RuntimeError, match="unexpected internal failure"):
        CliRunner().invoke(app, ["workflow", *command, str(path), *options], catch_exceptions=False)
