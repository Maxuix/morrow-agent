"""Stage 8 Subplan 3: Core API and local server contract tests.

A scripted in-process verification client (tests/fixtures/core_api_client.py)
exercises the full contract over raw ASGI: snapshot, ordered durable event
pull, WebSocket cursor hints, forced disconnect/reconnect, gap resync, command
idempotency under retry, CLI–API parity for the same WorkflowRun, Core restart
recovery observed through the API, and the approval round-trip. All Providers
are scripted; synchronization uses conditions, never wall-clock sleeps.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from fixtures.core_api_client import CoreApiVerificationClient
from fixtures.credentials import MemoryCredentialStore
from morrow.bootstrap import build_application
from morrow.core.agent_runs import AgentDefinitionRef, ProviderCapabilities
from morrow.core.capabilities import PermissionPreset, PermissionProfile
from morrow.core.models import (
    AssistantMessage,
    CredentialRef,
    FunctionToolCall,
    ProviderConfig,
    ProviderModelConfig,
    ToolApprovalRequest,
    ToolEffect,
)
from morrow.core.workflows.definitions import WorkflowBudget
from morrow.interfaces import serve_cli
from morrow.interfaces.cli import app as cli_app
from morrow.server.app import create_asgi_app
from morrow.server.approvals import ServerApprovalPort
from morrow.server.composition import make_context_builder
from morrow.server.host import ApprovalWaiters, CommandBackpressureError, CoreHost
from test_stage7_serial_scheduler import (
    MODEL,
    ScriptBank,
    agent_source,
    pair_source,
    wait_for,
)

SERVE_TOKEN = "test-session-token"
ONE_REQUEST_BUDGET = WorkflowBudget(
    max_agent_generation_requests=1,
    default_node_max_agent_generation_requests=1,
    admission_timeout_seconds=300,
    max_concurrency=1,
)

# update_configuration carries static ToolApproval.REQUIRED, so the run
# deterministically parks at the approval gate under the manual profile.
WRITE_CALL_SCRIPT = [
    AssistantMessage(
        tool_calls=(
            FunctionToolCall(
                id="call_config",
                name="update_configuration",
                arguments=json.dumps(
                    {
                        "scope": "workspace",
                        "target": "profile",
                        "operation": "set",
                        "path": "summary",
                        "value": "updated by the workflow",
                    }
                ),
            ),
        )
    ),
    ["configuration finished"],
]


class ServerFixture:
    """The real serve composition: Core Host thread + ASGI app + client."""

    def __init__(
        self, tmp_path, scripts=(), *, queue_size: int = 128, on_create=None, workflow_mode=None
    ) -> None:
        self.workspace_dir = tmp_path / "workspace"
        self.workspace_dir.mkdir(exist_ok=True)
        self.state_root = tmp_path / "state-root"
        self.app = build_application(
            state_root=self.state_root, credentials=MemoryCredentialStore()
        )
        # Server composition is lazy; each actual model call consumes one scripted provider.
        self.bank = ScriptBank(list(scripts), on_create=on_create)
        self.app.registry.register(
            "fake-adapter",
            self.bank,
            capabilities=ProviderCapabilities(
                tool_protocol="openai_function", multiple_tool_calls=True
            ),
        )
        credential_ref = CredentialRef(ref="provider:fake-provider:test", version=3)
        self.app.credentials.set(credential_ref.ref, "topsecret-value")
        config = self.app.global_store.load()
        self.app.global_store.update(
            lambda value: value.model_copy(
                update={
                    "providers": {
                        "fake-provider": ProviderConfig(
                            adapter="fake-adapter",
                            base_url="https://api.example.test/v1",
                            credential_ref=credential_ref,
                            models={
                                "m1": ProviderModelConfig(api_model_id="api-m1"),
                                "m2": ProviderModelConfig(api_model_id="api-m2"),
                            },
                        )
                    },
                    "active_model": MODEL,
                }
            ),
            expected_revision=config.revision,
        )
        resolution = self.app.workspace_service.resolve(self.workspace_dir)
        self.identity = (
            self.app.workspace_service.confirm(resolution)
            if resolution.status == "candidate"
            else resolution.identity
        )
        self.workspace_id = self.identity.workspace_id
        # The configuration tool's preflight requires an existing Profile.
        self.app.workspace_state_service.onboard(
            self.workspace_id, display_name="Test Workspace", summary="core api tests"
        )
        build = make_context_builder(
            self.app, self.identity, permission_profile=PermissionProfile()
        )

        def build_context():
            context = build()
            if workflow_mode is not None:
                context.chat.workflow_tools_mode = lambda: workflow_mode
            return context

        self.host = CoreHost(build_context, command_queue_size=queue_size)
        self.host.start()
        self.client = CoreApiVerificationClient(
            create_asgi_app(self.host, auth_token=SERVE_TOKEN, ws_ping_seconds=7200),
            token=SERVE_TOKEN,
        )

    async def on_core(self, fn):
        """Run a fixture helper on the Core thread (its store owner)."""

        return await self.host.execute_query(fn)

    def close(self) -> None:
        self.host.stop()


@pytest.fixture
def fx(tmp_path):
    fixture = ServerFixture(tmp_path)
    yield fixture
    fixture.close()


def write_pair_source(ref, **kwargs):
    """Two-node chain whose nodes permit the write tool end to end."""

    source = pair_source(ref, **kwargs)
    nodes = tuple(node.model_copy(update={"access_mode": "write"}) for node in source.nodes)
    return source.model_copy(update={"nodes": nodes})


async def publish_pipeline(fx, *, agent=None, make_source=pair_source, **kwargs):
    def work():
        management = fx.host.context.management
        management.create_agent_source(agent or agent_source(), expected_source_revision=0)
        version = management.publish_agent(
            "helper", expected_head_revision=0, command_id="cmd_pub_agent"
        )
        ref = AgentDefinitionRef(
            definition_id=version.source.definition_id,
            version_id=version.version_id,
            content_hash=version.content_hash,
        )
        management.create_workflow_source(make_source(ref, **kwargs), expected_source_revision=0)
        publication = management.publish_workflow(
            "pipeline", expected_head_revision=0, command_id="cmd_pub_wf"
        )
        return publication.revision

    return await fx.host.execute_query(work)


async def create_session_and_task(client):
    session = await client.post("/v1/sessions", {})
    assert session.status == 200, session.body
    session_id = session.json()["result"]["session"]["session_id"]
    task = await client.post("/v1/tasks", {"session_id": session_id})
    assert task.status == 200, task.body
    created = task.json()["result"]["task"]
    return session_id, created["task_run_id"], created["row_version"]


async def start_run(client, revision_id, session_id, task_id, task_version, **extra):
    body = {
        "workflow_definition_id": "pipeline",
        "workflow_revision_id": revision_id,
        "session_id": session_id,
        "root_task_run_id": task_id,
        "expected_root_row_version": task_version,
        "objective": "Audit password validation and authorization tests",
        **extra,
    }
    return await client.post("/v1/workflow-runs", body)


async def wait_for_run(client, run_id, *statuses):
    for _ in range(4000):
        await asyncio.sleep(0)
        response = await client.get(f"/v1/workflow-runs/{run_id}")
        assert response.status == 200, response.body
        view = response.json()["view"]
        if view["run"]["status"] in statuses:
            return view
    raise AssertionError(f"run {run_id} never reached {statuses}")


# Meta, snapshot and event stream -----------------------------------------------


async def test_meta_snapshot_and_event_pull(fx):
    meta = await fx.client.get("/v1/meta")
    assert meta.status == 200
    body = meta.json()
    assert body["protocol_version"] == 1
    assert body["workspace_id"] == fx.workspace_id
    assert body["latest_cursor"] == 0

    snapshot = await fx.client.take_snapshot()
    assert snapshot["cursor"] == 0
    assert snapshot["workflow_runs"] == []
    assert snapshot["pending_approvals"] == []

    session_id, task_id, _version = await create_session_and_task(fx.client)
    page = await fx.client.get("/v1/events?after=0&limit=100")
    assert page.status == 200
    events = page.json()["events"]
    assert [event["event_type"] for event in events] == ["session.created", "task.created"]
    assert [event["cursor"] for event in events] == [1, 2]
    assert page.json()["latest_cursor"] == 2

    snapshot = await fx.client.take_snapshot()
    assert snapshot["cursor"] == 2


async def test_websocket_hints_disconnect_reconnect_and_gap_resync(fx):
    await fx.client.take_snapshot()
    ws = fx.client.websocket()
    await ws.accept()
    assert await fx.client.expect_cursor_hint(ws) == 0

    # Live hint: a command notifies the subscriber, the pull carries the fact.
    await create_session_and_task(fx.client)
    hinted = await fx.client.expect_cursor_hint(ws)
    assert hinted > fx.client.last_cursor
    fresh = await fx.client.pull_events()
    assert [event["event_type"] for event in fresh] == ["session.created", "task.created"]

    # Forced disconnect: hints are lost while offline, never the durable facts.
    await ws.close()
    await create_session_and_task(fx.client)

    ws2 = fx.client.websocket()
    await ws2.accept()
    hello = await ws2.receive_json()
    assert hello["type"] == "hello"
    assert hello["latest_cursor"] > fx.client.last_cursor
    gap = await fx.client.pull_events()
    assert [event["event_type"] for event in gap] == ["session.created", "task.created"]

    # Duplicate pull replays are deduplicated by the client contract.
    assert await fx.client.pull_events() == []
    cursors = [event["cursor"] for event in fx.client.applied]
    assert cursors == sorted(cursors)
    await ws2.close()


async def test_stale_snapshot_triggers_resync(fx):
    stale = await fx.client.take_snapshot()
    await create_session_and_task(fx.client)
    meta = await fx.client.get("/v1/meta")
    assert meta.json()["latest_cursor"] > stale["cursor"]
    fresh = await fx.client.resync()
    assert fresh["cursor"] == meta.json()["latest_cursor"]


async def test_event_hints_publish_only_after_outer_transaction_commit(fx):
    def exercise():
        context = fx.host.context
        published = []
        original_publish = context.hub.publish
        context.hub.publish = published.append
        before = context.journal.latest_application_event_cursor(fx.workspace_id)

        def roll_back(_txn):
            context.emitter.emit(
                "workflow_run.status_changed",
                "workflow_run",
                "wrun_rolled_back",
                {"status": "running", "row_version": 1},
            )
            assert published == []
            raise RuntimeError("roll back outer transaction")

        try:
            with pytest.raises(RuntimeError, match="roll back outer"):
                context.journal.transact(roll_back)
            assert context.journal.latest_application_event_cursor(fx.workspace_id) == before
            assert published == []

            def commit(_txn):
                event = context.emitter.emit(
                    "workflow_run.status_changed",
                    "workflow_run",
                    "wrun_committed",
                    {"status": "running", "row_version": 1},
                )
                assert published == []
                return event

            event = context.journal.transact(commit)
            return event.cursor, published
        finally:
            context.hub.publish = original_publish

    cursor, published = await fx.on_core(exercise)
    assert published == [cursor]


async def test_reference_client_drains_every_event_page(fx):
    def emit_pages():
        for index in range(205):
            fx.host.context.emitter.emit(
                "workflow_run.status_changed",
                "workflow_run",
                f"wrun_page_{index}",
                {"status": "running", "row_version": 1},
            )

    await fx.on_core(emit_pages)
    events = await fx.client.pull_events()
    assert len(events) == 205
    assert [event["cursor"] for event in events] == list(range(1, 206))
    assert fx.client.last_cursor == 205


async def test_approval_waiter_precedes_redaction_safe_requested_event(fx):
    async def exercise():
        waiters = ApprovalWaiters()
        port = ServerApprovalPort(waiters, fx.host.context.emitter)
        request = ToolApprovalRequest(
            call_id="call_preview",
            effect=ToolEffect.PERSISTENT_WRITE,
            preview=("update password policy documentation",),
            reason_codes=("mutation_approval_required",),
            approval_id="appr_preview",
        )
        pending = asyncio.create_task(port.request(request))
        await asyncio.sleep(0)
        assert waiters.waiting("appr_preview")
        assert waiters.claim("appr_preview")
        assert waiters.deliver_claimed("appr_preview", approved=True)
        decision = await pending
        return decision, waiters.waiting("appr_preview")

    decision, still_waiting = await fx.host.execute_command(exercise)
    assert decision.approved is True
    assert still_waiting is False
    events = (await fx.client.get("/v1/events?after=0")).json()["events"]
    requested = next(event for event in events if event["event_type"] == "approval.requested")
    assert requested["payload"]["preview_line_count"] == 1
    assert "preview" not in requested["payload"]


async def test_approval_emission_failure_cleans_registered_waiter(fx):
    class FailingEmitter:
        @staticmethod
        def emit(*_args, **_kwargs):
            raise ValueError("event rejected")

    async def exercise():
        waiters = ApprovalWaiters()
        port = ServerApprovalPort(waiters, FailingEmitter())
        request = ToolApprovalRequest(
            call_id="call_failure",
            effect=ToolEffect.PERSISTENT_WRITE,
            approval_id="appr_failure",
        )
        with pytest.raises(ValueError, match="event rejected"):
            await port.request(request)
        return waiters.waiting("appr_failure")

    assert await fx.host.execute_command(exercise) is False


# Command idempotency ------------------------------------------------------------


async def test_session_command_idempotency_and_conflict(fx):
    first = await fx.client.post("/v1/sessions", {"command_id": "cmd_sess_1"})
    assert first.status == 200
    assert first.json()["receipt"]["disposition"] == "accepted"
    session_id = first.json()["result"]["session"]["session_id"]

    retry = await fx.client.post("/v1/sessions", {"command_id": "cmd_sess_1"})
    assert retry.status == 200
    assert retry.json()["receipt"]["disposition"] == "replay"
    assert retry.json()["result"]["session"]["session_id"] == session_id

    conflict = await fx.client.post(
        "/v1/sessions", {"command_id": "cmd_sess_1", "session_id": "ses_other"}
    )
    assert conflict.status == 409

    sessions = await fx.client.get("/v1/sessions")
    ids = [item["session_id"] for item in sessions.json()["sessions"]]
    assert session_id in ids and len(ids) == len(set(ids))


# Workflow driving, events and CLI parity ----------------------------------------


async def test_workflow_run_happy_path_events_and_cli_parity(fx):
    revision = await publish_pipeline(fx)
    session_id, task_id, task_version = await create_session_and_task(fx.client)
    started = await start_run(
        fx.client, revision.workflow_revision_id, session_id, task_id, task_version
    )
    assert started.status == 200, started.body
    run_id = started.json()["result"]["run"]["workflow_run_id"]
    assert started.json()["result"]["driving"] is True

    view = await wait_for_run(fx.client, run_id, "completed")
    assert view["run"]["result_status"] == "succeeded"
    assert {node["node"]["status"] for node in view["nodes"]} == {"completed"}
    assert view["usage_availability"] in {"available", "unavailable"}
    agent_run_id = view["nodes"][0]["node"]["agent_run_id"]
    observation = await fx.client.get(f"/v1/agent-runs/{agent_run_id}")
    assert observation.status == 200, observation.body
    assert observation.json()["observation"]["agent_run_id"] == agent_run_id

    event_types = [
        event["event_type"]
        for event in (await fx.client.get("/v1/events?after=0")).json()["events"]
    ]
    assert "workflow_run.created" in event_types
    assert "workflow_node.status_changed" in event_types
    assert event_types[-1] == "workflow_run.status_changed"

    # CLI and API read the same WorkflowRun state.
    completed = await fx.client.get(f"/v1/workflow-runs/{run_id}")
    api_run = completed.json()["view"]["run"]
    cli = CliRunner().invoke(
        cli_app,
        [
            "workflow",
            "status",
            run_id,
            "--workspace-id",
            fx.workspace_id,
            "--dir",
            str(fx.workspace_dir),
            "--state-root",
            str(fx.state_root),
        ],
    )
    assert cli.exit_code == 0, cli.output
    cli_run = json.loads(cli.output)["run"]
    assert cli_run["status"] == api_run["status"] == "completed"
    assert cli_run["result_status"] == api_run["result_status"] == "succeeded"
    assert cli_run["row_version"] == api_run["row_version"]


@pytest.mark.parametrize("user_interrupt", [True, False])
async def test_pause_resume_and_drain_through_the_api(fx, user_interrupt):
    from morrow.core.agent_definitions import ToolRequirement

    agent = agent_source(
        access_mode_ceiling="write",
        tool_requirements=(ToolRequirement(name="update_configuration", requirement="required"),),
    )
    revision = await publish_pipeline(fx, agent=agent, make_source=write_pair_source)
    fx.bank.scripts.extend([WRITE_CALL_SCRIPT, ["phase three"]])
    session_id, task_id, task_version = await create_session_and_task(fx.client)
    started = await start_run(
        fx.client, revision.workflow_revision_id, session_id, task_id, task_version
    )
    run_id = started.json()["result"]["run"]["workflow_run_id"]

    # Gamma waits on the write approval; the run stays running.
    async def approval_pending():
        for _ in range(4000):
            await asyncio.sleep(0)
            view = (await fx.client.get(f"/v1/workflow-runs/{run_id}")).json()["view"]
            if any(node["approval_pending"] for node in view["nodes"]):
                return view
        raise AssertionError("approval never became pending")

    await approval_pending()
    approvals = await fx.client.get("/v1/approvals")
    pending = approvals.json()["approvals"]
    assert len(pending) == 1
    assert pending[0]["tool_name"] == "update_configuration"
    directory = await fx.client.get(f"/v1/workspaces/{fx.workspace_id}/sessions?archived=false")
    listing = {row["session_id"]: row for row in directory.json()["sessions"]}
    assert listing[session_id]["execution_status"] == "awaiting_approval"
    # The approval surface carries bounded previews, never full tool arguments.
    assert "arguments" not in pending[0]
    assert "intent" not in pending[0]
    assert len(pending[0]["preview"]) <= 16

    if user_interrupt:
        # Pause while the approval is in flight: draining, not blocked.
        pause_body = {"command_id": "cmd_pause_drain_1"}
        paused = await fx.client.post(f"/v1/workflow-runs/{run_id}/pause", pause_body)
        assert paused.status == 200, paused.body
        assert paused.json()["result"]["run"]["status"] == "draining"
        assert paused.json()["result"]["run"]["pause_requested"] is True

        # Pause replay is a no-op with the same Command ID.
        replayed = await fx.client.post(f"/v1/workflow-runs/{run_id}/pause", pause_body)
        assert replayed.status == 200
        assert replayed.json()["receipt"]["disposition"] == "replay"

    else:
        boundary = await fx.on_core(
            lambda: fx.host.context.runtime.transitions.request_pause(
                run_id, reason="node_boundary"
            )
        )
        assert boundary.status.value == "draining"
        # Conflicting commands queued against the same live waiter have one winner.
        first_resolution, conflicting_resolution = await asyncio.gather(
            fx.client.post(
                f"/v1/approvals/{pending[0]['approval_id']}/resolve",
                {"decision": "allow_once", "command_id": "cmd_live_approval_1"},
            ),
            fx.client.post(
                f"/v1/approvals/{pending[0]['approval_id']}/resolve",
                {"decision": "allow_once", "command_id": "cmd_live_approval_2"},
            ),
        )
        assert sorted((first_resolution.status, conflicting_resolution.status)) == [200, 409]
        resolved = first_resolution if first_resolution.status == 200 else conflicting_resolution
        assert resolved.json()["result"]["delivery"] == "live"
        assert resolved.json()["result"]["approval"]["resolution"] == "approved"
        accepted_command_id = resolved.json()["receipt"]["command_id"]
        replayed_resolution = await fx.client.post(
            f"/v1/approvals/{pending[0]['approval_id']}/resolve",
            {"decision": "allow_once", "command_id": accepted_command_id},
        )
        assert replayed_resolution.status == 200
        assert replayed_resolution.json()["receipt"]["disposition"] == "replay"
    view = await wait_for_run(fx.client, run_id, "paused")
    assert view["run"]["pause_requested"] is True
    gamma = next(node for node in view["nodes"] if node["node"]["node_id"] == "gamma")
    alpha = next(node for node in view["nodes"] if node["node"]["node_id"] == "alpha")

    def check_approval():
        journal = fx.host.context.journal
        saved = journal.get_approval(fx.workspace_id, pending[0]["approval_id"])
        execution = journal.get_execution(fx.workspace_id, saved.tool_execution_id)
        if user_interrupt:
            assert saved.resolution.value == "pending" and saved.consumed_at is None
            assert execution.disposition.value == "cancelled"
        else:
            assert saved.consumed_at is not None
            assert execution.disposition.value == "succeeded"

    await fx.on_core(check_approval)
    if user_interrupt:
        assert (await fx.client.get("/v1/approvals")).json()["approvals"] == []
        stale = await fx.client.post(
            f"/v1/approvals/{pending[0]['approval_id']}/resolve", {"decision": "allow_once"}
        )
        assert stale.status == 409, stale.body

    assert gamma["node"]["status"] == ("running" if user_interrupt else "completed")
    assert alpha["node"]["status"] == "queued"

    resumed = await fx.client.post(
        f"/v1/workflow-runs/{run_id}/resume", {"command_id": "cmd_resume_api"}
    )
    assert resumed.status == 200, resumed.body
    assert resumed.json()["result"]["driving"] is True
    view = await wait_for_run(fx.client, run_id, "completed")
    assert view["run"]["result_status"] == "succeeded"
    view = await fx.client.get(f"/v1/workflow-runs/{run_id}")
    gamma = next(
        node for node in view.json()["view"]["nodes"] if node["node"]["node_id"] == "gamma"
    )
    assert gamma["node"]["status"] == "completed"

    statuses = [
        (event["event_type"], event["payload"].get("status"))
        for event in (await fx.client.get("/v1/events?after=0")).json()["events"]
        if event["aggregate_id"] == run_id
    ]
    assert ("workflow_run.status_changed", "draining") in statuses
    assert ("workflow_run.status_changed", "paused") in statuses
    assert ("workflow_run.status_changed", "completed") in statuses


async def test_approval_denial_and_dormant_resolution_reject_double_resolve(fx):
    from morrow.core.agent_definitions import ToolRequirement

    agent = agent_source(
        access_mode_ceiling="write",
        tool_requirements=(ToolRequirement(name="update_configuration", requirement="required"),),
    )
    revision = await publish_pipeline(fx, agent=agent, make_source=write_pair_source)
    fx.bank.scripts.extend([WRITE_CALL_SCRIPT, ["phase three"]])
    session_id, task_id, task_version = await create_session_and_task(fx.client)
    started = await start_run(
        fx.client, revision.workflow_revision_id, session_id, task_id, task_version
    )
    assert started.status == 200, started.body

    async def first_pending():
        for _ in range(4000):
            await asyncio.sleep(0)
            approvals = (await fx.client.get("/v1/approvals")).json()["approvals"]
            if approvals:
                return approvals[0]
        raise AssertionError("approval never became pending")

    pending = await first_pending()
    denied = await fx.client.post(
        f"/v1/approvals/{pending['approval_id']}/resolve", {"decision": "deny"}
    )
    assert denied.status == 200
    again = await fx.client.post(
        f"/v1/approvals/{pending['approval_id']}/resolve", {"decision": "allow_once"}
    )
    assert again.status == 409


# Rerun idempotency ---------------------------------------------------------------


async def test_rerun_retry_never_double_applies(fx):
    revision = await publish_pipeline(fx, budget=ONE_REQUEST_BUDGET)
    session_id, task_id, task_version = await create_session_and_task(fx.client)
    started = await start_run(
        fx.client, revision.workflow_revision_id, session_id, task_id, task_version
    )
    run_id = started.json()["result"]["run"]["workflow_run_id"]
    await wait_for_run(fx.client, run_id, "failed")

    # The failed root must be explicitly resumed before a rerun starts.
    resumed = await fx.client.post(f"/v1/tasks/{task_id}/resume", {})
    assert resumed.status == 200, resumed.body

    rerun = await fx.client.post(
        f"/v1/workflow-runs/{run_id}/rerun", {"full": True, "command_id": "cmd_rerun_1"}
    )
    assert rerun.status == 200, rerun.body
    child_id = rerun.json()["result"]["child"]["workflow_run_id"]
    assert rerun.json()["result"]["child"]["run_relation"] == "rerun"
    assert rerun.json()["result"]["child"]["lineage_budget_root_run_id"] == child_id

    retry = await fx.client.post(
        f"/v1/workflow-runs/{run_id}/rerun", {"full": True, "command_id": "cmd_rerun_1"}
    )
    assert retry.status == 200, retry.body
    assert retry.json()["receipt"]["disposition"] == "replay"
    assert retry.json()["result"]["child"]["workflow_run_id"] == child_id

    runs = (await fx.client.get("/v1/workflow-runs")).json()["workflow_runs"]
    assert len(runs) == 2
    # The rerun shares the revision's one-request budget, so it fails the same
    # way — the point here is idempotent creation, not a budget override.
    failed_child = await wait_for_run(fx.client, child_id, "failed")
    assert failed_child["terminal_outcome"] is not None


# Core restart recovery ---------------------------------------------------------


async def test_core_restart_recovers_through_the_api(fx, tmp_path):
    revision = await publish_pipeline(fx)
    session_id, task_id, task_version = await create_session_and_task(fx.client)

    from morrow.application.workflows.start import StartWorkflowCommand
    from morrow.core.workflows.contracts import TaskContract

    async def start_without_driver():
        return await fx.on_core(
            lambda: fx.host.context.management.start_foreground(
                StartWorkflowCommand(
                    workflow_definition_id="pipeline",
                    workflow_revision_id=revision.workflow_revision_id,
                    session_id=session_id,
                    root_task_run_id=task_id,
                    expected_root_row_version=task_version,
                    contract=TaskContract(objective="Audit recovery after restart"),
                    command_id="cmd_restart_start",
                )
            )
        )

    started = await start_without_driver()
    run_id = started.run.workflow_run_id
    fx.close()

    # A fresh Core Host over the same state observes and resumes the run.
    restarted = ServerFixture(tmp_path)
    try:
        view = await wait_for_run(restarted.client, run_id, "completed")
        assert view["run"]["result_status"] == "succeeded"
        assert not await restarted.on_core(
            lambda: restarted.host.context.workflow_drivers.reconcile(run_id)
        )
        after = (await restarted.client.get("/v1/events?after=0")).json()["events"]
        kinds = [event["event_type"] for event in after]
        assert kinds[:2] == ["session.created", "task.created"]
        assert "workflow_run.created" not in kinds
        assert "workflow_node.status_changed" in kinds
        assert "workflow_run.status_changed" in kinds
        assert [event["cursor"] for event in after] == list(range(1, len(after) + 1))
    finally:
        restarted.close()


class _ApprovalRegistrationBarrier:
    """Test-side barrier notified when the target workflow run registers a live waiter."""

    def __init__(self, context, loop: asyncio.AbstractEventLoop) -> None:
        self._context = context
        self._loop = loop
        self._target_run_id: str | None = None
        self._seen: list[str] = []
        self._event = asyncio.Event()
        self._approval_id: str | None = None
        self._original = context.approval_waiters.begin

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(self._context.approval_waiters, "begin", self._begin)

    def _matches(self, approval_id: str) -> bool:
        if self._target_run_id is None:
            return False
        approval = self._context.journal.get_approval(self._context.workspace_id, approval_id)
        if approval is None:
            return False
        execution = self._context.journal.get_execution(
            self._context.workspace_id, approval.tool_execution_id
        )
        if execution is None or execution.agent_run_id is None:
            return False
        segments = self._context.journal.workflows.segments_for_run(
            self._context.workspace_id, self._target_run_id
        )
        return any(
            segment.agent_run_id == execution.agent_run_id
            for items in segments.values()
            for segment in items
        )

    def _notify_if_matching(self, approval_id: str) -> None:
        if self._approval_id is None and self._matches(approval_id):
            self._approval_id = approval_id
            self._loop.call_soon_threadsafe(self._event.set)

    def _begin(self, approval_id: str) -> asyncio.Future:
        # Preserve synchronous signature and original Future owned by Core loop.
        future = self._original(approval_id)
        self._seen.append(approval_id)
        self._notify_if_matching(approval_id)
        return future

    async def set_target(self, fx, run_id: str) -> None:
        def bind() -> None:
            self._target_run_id = run_id
            for approval_id in list(self._seen):
                self._notify_if_matching(approval_id)

        await fx.on_core(bind)

    async def wait(self, fx, *, timeout: float = 5.0) -> str:
        await asyncio.wait_for(self._event.wait(), timeout=timeout)
        approval_id = self._approval_id
        assert approval_id is not None
        live = await fx.on_core(lambda: self._context.approval_waiters.waiting(approval_id))
        assert live is True
        return approval_id


async def test_approval_registration_barrier_rejects_unrelated_and_unregistered_waiters(
    fx, monkeypatch
):
    from morrow.core.agent_definitions import ToolRequirement

    agent = agent_source(
        access_mode_ceiling="write",
        tool_requirements=(ToolRequirement(name="update_configuration", requirement="required"),),
    )
    revision = await publish_pipeline(fx, agent=agent, make_source=write_pair_source)
    fx.bank.scripts.extend([WRITE_CALL_SCRIPT])
    session_id, task_id, version = await create_session_and_task(fx.client)
    context = fx.host.context
    barrier = _ApprovalRegistrationBarrier(context, asyncio.get_running_loop())
    barrier.install(monkeypatch)
    await barrier.set_target(fx, "run_nonexistent_target")

    started = await start_run(
        fx.client, revision.workflow_revision_id, session_id, task_id, version
    )
    run_id = started.json()["result"]["run"]["workflow_run_id"]
    with pytest.raises(TimeoutError):
        await barrier.wait(fx, timeout=0.2)
    await barrier.set_target(fx, run_id)
    matched = await barrier.wait(fx, timeout=5.0)
    assert matched
    await fx.client.post(
        f"/v1/workflow-runs/{run_id}/cancel", {"command_id": "cmd_barrier_cleanup"}
    )
    await wait_for_run(fx.client, run_id, "cancelled")


async def test_workflow_cancel_settles_without_blocking_other_session_commands(fx, monkeypatch):
    from morrow.core.agent_definitions import ToolRequirement

    agent = agent_source(
        access_mode_ceiling="write",
        tool_requirements=(ToolRequirement(name="update_configuration", requirement="required"),),
    )
    revision = await publish_pipeline(fx, agent=agent, make_source=write_pair_source)
    fx.bank.scripts.extend([WRITE_CALL_SCRIPT])
    session_id, task_id, version = await create_session_and_task(fx.client)
    context = fx.host.context
    loop = asyncio.get_running_loop()
    barrier = _ApprovalRegistrationBarrier(context, loop)
    barrier.install(monkeypatch)
    trace: list[str] = []

    started = await start_run(
        fx.client, revision.workflow_revision_id, session_id, task_id, version
    )
    run_id = started.json()["result"]["run"]["workflow_run_id"]
    trace.append("start_returned")
    await barrier.set_target(fx, run_id)
    approval_id = await barrier.wait(fx, timeout=5.0)
    assert approval_id
    trace.append("approval_registered")
    generated = len(fx.bank.providers)
    fx.app.credentials.delete("provider:fake-provider:test")

    supervisor = context.supervisor
    held = asyncio.Event()
    release = await fx.on_core(asyncio.Event)
    original = supervisor.cancel_driver
    attempts = []

    async def delayed_cancel(target):
        attempts.append(target)
        loop.call_soon_threadsafe(held.set)
        await release.wait()
        await original(target)

    monkeypatch.setattr(supervisor, "cancel_driver", delayed_cancel)
    body = {"command_id": "cmd_nonblocking_cancel"}
    path = f"/v1/workflow-runs/{run_id}/cancel"
    accepted = asyncio.create_task(fx.client.post(path, body))
    trace.append("cancel_requested")
    try:
        await asyncio.wait_for(held.wait(), timeout=5)
        second_session = await asyncio.wait_for(
            fx.client.post("/v1/sessions", {"command_id": "cmd_other_while_cancelling"}),
            timeout=5,
        )
        assert second_session.status == 200
        trace.append("other_session_200")
        result = await accepted
        assert result.status == 200
        assert result.json()["result"]["run"]["pending_terminal_intent"] == "user_cancel"
        replay = await fx.client.post(path, body)
        assert replay.json()["receipt"]["disposition"] == "replay"
        assert await fx.on_core(lambda: attempts.copy()) == [run_id]
    finally:
        await fx.on_core(release.set)
        await accepted
    await wait_for_run(fx.client, run_id, "cancelled")
    trace.append("cancel_settled")
    assert trace == [
        "start_returned",
        "approval_registered",
        "cancel_requested",
        "other_session_200",
        "cancel_settled",
    ]
    assert len(fx.bank.providers) == generated


@pytest.mark.parametrize("boundary", ["draining", "completed", "cancelled"])
async def test_workflow_settles_committed_boundary_without_provider(fx, monkeypatch, boundary):
    from morrow.application.workflows.start import StartWorkflowCommand
    from morrow.core.workflows.contracts import TaskContract
    from morrow.core.workflows.runs import WorkflowStatus

    revision = await publish_pipeline(fx)
    session_id, task_id, version = await create_session_and_task(fx.client)
    context = fx.host.context

    def start():
        return context.management.start_foreground(
            StartWorkflowCommand(
                workflow_definition_id="pipeline",
                workflow_revision_id=revision.workflow_revision_id,
                session_id=session_id,
                root_task_run_id=task_id,
                expected_root_row_version=version,
                contract=TaskContract(objective="Settle the durable boundary"),
                command_id="cmd_settle_without_provider",
            )
        ).run.workflow_run_id

    run_id = await fx.on_core(start)
    if boundary == "completed":

        async def drive():
            scheduler = context.runtime.scheduler
            with monkeypatch.context() as patch:
                patch.setattr(scheduler.finalizer, "finalize_success", lambda _: None)
                assert (await scheduler.run(run_id)).status is WorkflowStatus.RUNNING

        await fx.host.execute_preparation(drive)
        assert all(
            node.status is WorkflowStatus.COMPLETED
            for node in await fx.on_core(
                lambda: context.journal.workflows.list_nodes(context.workspace_id, run_id)
            )
        )
    elif boundary == "draining":

        def save_drain_boundary():
            run = context.runtime.transitions.mark_run_running(run_id)
            context.journal.workflows.save_run(
                run.model_copy(
                    update={
                        "status": WorkflowStatus.DRAINING,
                        "pause_requested": True,
                        "row_version": run.row_version + 1,
                    }
                ),
                expected_row_version=run.row_version,
            )

        await fx.on_core(save_drain_boundary)
    else:

        def save_cancel_intent():
            context.runtime.transitions.mark_run_running(run_id)
            value, _ = context.workflow_controls.command(
                "cancel", run_id, command_id="cmd_cancel_before_restart"
            )
            assert value.pending_terminal_intent == "user_cancel"

        await fx.on_core(save_cancel_intent)

    generated = len(fx.bank.providers)
    fx.close()
    fx.app.credentials.delete("provider:fake-provider:test")
    cold = CoreHost(
        make_context_builder(fx.app, fx.identity, permission_profile=PermissionProfile())
    )
    try:
        cold.start()
        client = CoreApiVerificationClient(
            create_asgi_app(cold, auth_token=SERVE_TOKEN), token=SERVE_TOKEN
        )
        expected = "paused" if boundary == "draining" else boundary
        view = await wait_for_run(client, run_id, expected)
        expected_node = "queued" if boundary == "draining" else boundary
        assert all(node["node"]["status"] == expected_node for node in view["nodes"])
        assert len(fx.bank.providers) == generated
    finally:
        cold.stop()


async def test_core_shutdown_stops_driver_without_user_cancellation(tmp_path):
    from morrow.core.agent_definitions import ToolRequirement

    fx = ServerFixture(tmp_path)
    restarted = None
    try:
        agent = agent_source(
            access_mode_ceiling="write",
            tool_requirements=(
                ToolRequirement(name="update_configuration", requirement="required"),
            ),
        )
        revision = await publish_pipeline(fx, agent=agent, make_source=write_pair_source)
        fx.bank.scripts.extend([WRITE_CALL_SCRIPT])
        session_id, task_id, task_version = await create_session_and_task(fx.client)
        started = await start_run(
            fx.client, revision.workflow_revision_id, session_id, task_id, task_version
        )
        run_id = started.json()["result"]["run"]["workflow_run_id"]

        for _ in range(4000):
            await asyncio.sleep(0)
            view = (await fx.client.get(f"/v1/workflow-runs/{run_id}")).json()["view"]
            if any(node["approval_pending"] for node in view["nodes"]):
                break
        else:
            raise AssertionError("workflow approval never became pending")

        fx.close()
        restarted = CoreHost(
            make_context_builder(fx.app, fx.identity, permission_profile=PermissionProfile())
        )
        restarted.start()

        def durable_status():
            context = restarted.context
            run = context.runtime.transitions.get_run(run_id)
            nodes = context.journal.workflows.list_nodes(fx.workspace_id, run_id)
            root = context.journal.get_task_run(fx.workspace_id, task_id)
            return run, nodes, root

        run, nodes, root = await restarted.execute_query(durable_status)
        assert run.status.value == "running"
        assert any(node.status.value == "running" for node in nodes)
        assert run.pending_terminal_intent is None
        assert root.status.value != "cancelled"
    finally:
        if restarted is not None:
            restarted.stop()
        fx.close()


def test_core_host_build_failure_is_not_masked_by_stop():
    def fail_build():
        raise ValueError("composition failed")

    host = CoreHost(fail_build)
    with pytest.raises(ValueError, match="composition failed"):
        host.start()
    host.stop()


# Command bus backpressure --------------------------------------------------------


async def test_command_bus_backpressure_is_explicit(tmp_path):
    fx = ServerFixture(tmp_path, queue_size=1)
    try:
        gate = None

        async def blocking():
            nonlocal gate
            gate = asyncio.Event()
            await gate.wait()
            return "done"

        first = asyncio.create_task(fx.host.execute_command(blocking))
        await wait_for(lambda: gate is not None)
        second = asyncio.create_task(fx.host.execute_command(lambda: "second"))
        await wait_for(lambda: fx.host.queued_commands == 1)

        with pytest.raises(CommandBackpressureError):
            await fx.host.execute_command(lambda: "third")
        response = await fx.client.post("/v1/workflow-runs/wrun_missing/pause", {})
        assert response.status == 503
        assert response.json()["error"]["code"] == "busy"

        await fx.on_core(lambda: gate.set())
        assert await first == "done"
        assert await second == "second"
    finally:
        fx.close()


# Patch validate/save/apply through the API -------------------------------------


async def test_patch_validate_save_apply_and_replay(tmp_path):
    cell = {}

    def pause_at_alpha(count):
        # gamma is provider 1; pausing at alpha's preparation leaves gamma completed.
        if count == 2:
            cell["fx"].host.context.runtime.transitions.request_pause(cell["run_id"])

    fx = ServerFixture(tmp_path, on_create=pause_at_alpha)
    try:
        cell["fx"] = fx
        fx.bank.scripts.extend([["phase one"], ["unused"], ["phase three continued"]])
        revision = await publish_pipeline(fx, agent=agent_source(access_mode_ceiling="write"))
        session_id, task_id, task_version = await create_session_and_task(fx.client)
        started = await start_run(
            fx.client,
            revision.workflow_revision_id,
            session_id,
            task_id,
            task_version,
            objective="Run pipeline",
        )
        run_id = started.json()["result"]["run"]["workflow_run_id"]
        cell["run_id"] = run_id
        parent = await wait_for_run(fx.client, run_id, "paused")

        definition = (await fx.client.get("/v1/catalog/workflow-definitions/pipeline")).json()[
            "workflow_definition"
        ]
        source = definition["source"]
        for node in source["nodes"]:
            if node["node_id"] == "alpha":
                node["task_contract"]["objective"] = "Conclude from inherited evidence"
                node["access_mode"] = "write"
        patch = {
            "workflow_patch_id": "wpatch_api_one",
            "workspace_id": fx.workspace_id,
            "parent_run_id": run_id,
            "base_workflow_revision_id": revision.workflow_revision_id,
            "expected_parent_row_version": parent["run"]["row_version"],
            "source": source,
            "requested_by": "cmd_patch_api",
        }
        validated = await fx.client.post("/v1/patches/validate", {"patch": patch})
        assert validated.status == 200, validated.body
        assert validated.json()["result"]["valid"] is True
        assert validated.json()["result"]["execution_node_ids"] == ["alpha"]
        assert "gamma" in validated.json()["result"]["past_node_ids"]

        profiles = fx.app.project_store
        original = profiles.load_profile(fx.workspace_id)
        limited = original.value.profile.model_copy(update={"constraints": ["Read-only workspace"]})
        changed = profiles.write_profile(
            fx.workspace_id, limited, expected_revision=original.revision
        )
        assert changed.status.value == "ok"
        rejected = await fx.client.post(
            "/v1/patches/apply", {"patch": patch, "command_id": "cmd_apply_readonly"}
        )
        assert rejected.status == 409 and b"Read-only task" in rejected.body
        assert (
            profiles.write_profile(
                fx.workspace_id, original.value.profile, expected_revision=changed.revision
            ).status.value
            == "ok"
        )

        saved = await fx.client.post(
            "/v1/patches/save", {"patch": patch, "command_id": "cmd_patch_save_1"}
        )
        assert saved.status == 200, saved.body

        def inject_receipt_failure():
            journal = fx.host.context.journal
            original = journal.put_application_command_receipt_in_txn

            def fail_receipt(*_args, **_kwargs):
                raise RuntimeError("injected receipt failure")

            journal.put_application_command_receipt_in_txn = fail_receipt
            return original

        original_receipt_writer = await fx.on_core(inject_receipt_failure)
        with pytest.raises(RuntimeError, match="injected receipt failure"):
            await fx.client.post(
                "/v1/patches/apply", {"patch": patch, "command_id": "cmd_patch_apply_1"}
            )

        def restore_and_inspect():
            context = fx.host.context
            context.journal.put_application_command_receipt_in_txn = original_receipt_writer
            current = context.runtime.transitions.get_run(run_id)
            receipt = context.journal.get_application_command_receipt(
                fx.workspace_id, "cmd_patch_apply_1"
            )
            runs = context.runtime.queries.list_runs(limit=50, after=None)
            return current, receipt, runs

        rolled_back_parent, missing_receipt, runs_after_failure = await fx.on_core(
            restore_and_inspect
        )
        assert rolled_back_parent.status.value == "paused"
        assert missing_receipt is None
        assert len(runs_after_failure) == 1

        applied = await fx.client.post(
            "/v1/patches/apply", {"patch": patch, "command_id": "cmd_patch_apply_1"}
        )
        assert applied.status == 200, applied.body
        result = applied.json()["result"]
        assert result["parent_run"]["status"] == "superseded"
        child = result["child_run"]
        assert child["run_relation"] == "continuation"
        assert child["parent_run_id"] == run_id
        assert result["driving"] is True

        # Apply retry with the same Command ID replays; no second child.
        replay = await fx.client.post(
            "/v1/patches/apply", {"patch": patch, "command_id": "cmd_patch_apply_1"}
        )
        assert replay.status == 200, replay.body
        assert replay.json()["receipt"]["disposition"] == "replay"
        assert replay.json()["result"]["child_run"]["workflow_run_id"] == child["workflow_run_id"]
        runs = (await fx.client.get("/v1/workflow-runs")).json()["workflow_runs"]
        assert len(runs) == 2

        child_view = await wait_for_run(fx.client, child["workflow_run_id"], "completed")
        assert child_view["run"]["result_status"] == "succeeded"
        assert [node["node"]["node_id"] for node in child_view["nodes"]] == ["alpha"]
        inherited = [
            (item["source_node_id"], item["output_slot"])
            for item in child_view["inherited_artifacts"]
        ]
        assert inherited == [("gamma", "result")]
        outputs = {
            (item["node_id"], item["output_slot"]): item["inherited"]
            for item in child_view["effective_outputs"]
        }
        assert outputs[("gamma", "result")] is True
        assert outputs[("alpha", "result")] is False

        statuses = [
            (event["aggregate_id"], event["payload"].get("status"))
            for event in (await fx.client.get("/v1/events?after=0")).json()["events"]
            if event["event_type"] == "workflow_run.status_changed"
        ]
        assert (run_id, "superseded") in statuses
        parent_nodes = (await fx.client.get(f"/v1/workflow-runs/{run_id}")).json()["view"]["nodes"]
        cancelled_node_ids = {
            item["node"]["node_run_id"]
            for item in parent_nodes
            if item["node"]["status"] == "cancelled"
        }
        node_events = [
            event
            for event in (await fx.client.get("/v1/events?after=0")).json()["events"]
            if event["event_type"] == "workflow_node.status_changed"
            and event["payload"].get("status") == "cancelled"
        ]
        assert cancelled_node_ids <= {event["aggregate_id"] for event in node_events}
    finally:
        fx.close()


# Catalog surface ----------------------------------------------------------------


async def test_catalog_surfaces(fx):
    await publish_pipeline(fx)
    agents = await fx.client.get("/v1/catalog/agent-definitions")
    assert agents.status == 200
    ids = [item["definition_id"] for item in agents.json()["agent_definitions"]]
    assert "helper" in ids

    definitions = await fx.client.get("/v1/catalog/workflow-definitions")
    assert any(
        item["workflow_definition_id"] == "pipeline"
        for item in definitions.json()["workflow_definitions"]
    )
    revisions = await fx.client.get("/v1/catalog/workflow-revisions?definition_id=pipeline")
    assert len(revisions.json()["workflow_revisions"]) == 1

    models = await fx.client.get("/v1/catalog/providers")
    assert models.json()["active_model"] == {"provider_id": "fake-provider", "model_id": "m1"}

    skills = await fx.client.get("/v1/catalog/skills")
    assert skills.status == 200

    tools = await fx.client.get("/v1/catalog/tools")
    names = [item["name"] for item in tools.json()["tools"]]
    actual_names = await fx.on_core(
        lambda: [
            definition.function.name
            for definition in fx.host.context.products.orchestrator.runtime.loop.tool_executor.definitions
        ]
    )
    assert names == actual_names
    assert {
        "read",
        "ls",
        "find",
        "grep",
        "edit",
        "write",
        "bash",
        "update_configuration",
        "manage_preferences",
        "run_skill_script",
    } <= set(names)

    contracts = await fx.client.get("/v1/catalog/artifact-contracts")
    kinds = [item["kind"] for item in contracts.json()["contracts"]]
    assert "TaskContract" in kinds and "ReviewReport" in kinds
    assert "test_report" in contracts.json()["artifact_kinds"]

    missing = await fx.client.get("/v1/catalog/agent-definitions/nope")
    assert missing.status == 404


# CLI smoke ------------------------------------------------------------------------


def test_serve_always_stops_core_after_serving(monkeypatch, tmp_path):
    events = []
    application = SimpleNamespace(data_root=object())
    identity = SimpleNamespace(workspace_id="ws_lock")

    class FakeHost:
        def __init__(self, _build):
            pass

        def start(self):
            events.append("start")

        def stop(self):
            events.append("stop")

    class FakeSocket:
        def setsockopt(self, *_args):
            pass

        def bind(self, _address):
            pass

        def listen(self, _backlog):
            pass

        def getsockname(self):
            return ("127.0.0.1", 43123)

        def close(self):
            pass

    class FakeServer:
        def __init__(self, _config):
            pass

        async def serve(self, *, sockets):
            assert len(sockets) == 1

    def fake_run(coroutine):
        events.append("serve")
        coroutine.close()

    from contextlib import nullcontext

    import uvicorn

    from morrow.server import app, composition, host

    monkeypatch.setattr(serve_cli, "build_cli_application", lambda **_kwargs: application)
    monkeypatch.setattr(serve_cli, "_identity", lambda *_args: identity)
    monkeypatch.setattr(composition, "make_context_builder", lambda *_args, **_kwargs: object())
    application.data_root = SimpleNamespace(root=tmp_path)
    monkeypatch.setattr(serve_cli, "publish_connection", lambda *_args: nullcontext())
    monkeypatch.setattr(host, "CoreHost", FakeHost)
    monkeypatch.setattr(app, "create_asgi_app", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(serve_cli.socket, "socket", lambda *_args: FakeSocket())
    monkeypatch.setattr(uvicorn, "Config", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(serve_cli.asyncio, "run", fake_run)

    serve_cli.serve(
        port=0,
        bind="127.0.0.1",
        workspace_id=None,
        directory=tmp_path,
        state_root=tmp_path / "state",
        permission_mode=PermissionPreset.MANUAL,
    )

    assert events == ["start", "serve", "stop"]


def test_serve_help_smoke():
    result = CliRunner().invoke(cli_app, ["serve", "--help"])
    assert result.exit_code == 0
    assert "--port" in result.output


@pytest.mark.parametrize("pause", [False, True])
async def test_workspace_tool_rechecks_gate_after_manual_approval(tmp_path, pause):
    from fixtures.parallel_gates import AsyncGate
    from test_stage8_chat_permissions import pending_approval
    from test_stage8_chat_submission import drain, new_session

    script = [
        AssistantMessage(
            tool_calls=(
                FunctionToolCall(
                    id="call_write",
                    name="bash",
                    arguments=json.dumps({"command": "printf draft > draft.txt"}),
                ),
            )
        ),
        ["Will retry the write."],
    ]
    fx = ServerFixture(tmp_path)
    gate = AsyncGate()
    try:
        sid, path = await new_session(fx)
        settings = await fx.client.post(
            path + "/settings",
            {"expected_revision": 0, "settings": {"permission": "full-access-manual"}},
        )
        assert settings.status == 200, settings.body
        fx.bank.on_create = lambda _: setattr(fx.bank.providers[-1], "responses", script)
        response = await fx.client.post(
            path + "/interactions",
            {
                "client_message_id": "write.draft",
                "text": "Write draft.txt",
                "allow_unconfined_host": True,
            },
        )
        assert response.status == 202, response.body
        approval = await pending_approval(fx)

        async def hold_workflow_gate():
            async def workflow():
                async with fx.host.context.supervisor.execution_lock:
                    await gate.wait()

            task = asyncio.create_task(workflow())
            try:
                await wait_for(gate.entered.is_set)
            except BaseException:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            return task

        holder = await fx.host.execute_preparation(hold_workflow_gate)
        approved = await fx.client.post(
            f"/v1/approvals/{approval['approval_id']}/resolve", {"decision": "allow_once"}
        )
        assert approved.status == 200, approved.body
        assert approved.json()["result"]["executed"] is False

        async def verify_wait():
            context = fx.host.context
            await wait_for(lambda: bool(context.supervisor.execution_lock.coordinator.waiting))
            journal = context.journal
            saved = journal.get_approval(fx.workspace_id, approval["approval_id"])
            execution = journal.get_execution(fx.workspace_id, saved.tool_execution_id)
            assert saved.resolution.value == "approved"
            assert saved.consumed_at is None
            assert execution.state.value == "awaiting_approval"

        await fx.host.execute_preparation(verify_wait)
        assert not (fx.workspace_dir / "draft.txt").exists()

        if pause:
            paused = await fx.client.post(
                path + "/pause", {"command_id": "cmd_pause_write", "session_id": sid}
            )
            assert paused.status == 200, paused.body

            async def verify_interrupted():
                context = fx.host.context
                await wait_for(lambda: sid not in context.chat.drivers)
                lock = context.supervisor.execution_lock
                assert not lock.coordinator.waiting
                assert len(lock.coordinator.active) == 1 and not holder.done()
                saved = context.journal.get_approval(fx.workspace_id, approval["approval_id"])
                assert saved.resolution.value == "approved" and saved.consumed_at is None
                execution = context.journal.get_execution(fx.workspace_id, saved.tool_execution_id)
                assert execution.disposition.value == "cancelled"
                metrics = context.journal.get_agent_run_terminal_metrics(
                    fx.workspace_id, execution.agent_run_id
                )
                assert metrics.stop_code.value == "user_pause"

            await fx.host.execute_preparation(verify_interrupted)

        async def release():
            gate.release()
            await holder
            lock = fx.host.context.supervisor.execution_lock
            if pause:
                assert not lock.coordinator.active and not lock.coordinator.waiting
                assert not lock.holders
                async with lock:
                    assert lock.locked()

        await fx.host.execute_preparation(release)
        await drain(fx, sid)
        if pause:
            assert not (fx.workspace_dir / "draft.txt").exists()
        else:
            assert (fx.workspace_dir / "draft.txt").read_text() == "draft"
            await fx.on_core(lambda: _check_consumed(fx, approval["approval_id"]))
    finally:
        fx.close()


def _check_consumed(fx, approval_id):
    journal = fx.host.context.journal
    approved = journal.get_approval(fx.workspace_id, approval_id)
    execution = journal.get_execution(fx.workspace_id, approved.tool_execution_id)
    assert approved.consumed_at is not None
    assert execution.disposition.value == "succeeded"


@pytest.mark.parametrize("operation", ["patch", "approve", "reject"])
async def test_cli_uses_core_for_patch_and_replan_under_workspace_lock(
    tmp_path, monkeypatch, operation
):
    from morrow.interfaces.core_client import (
        CoreClient,
        CoreConnectionError,
        CoreNotRunningError,
        CoreRequestUncertainError,
    )
    from test_stage8_global_replan import corrected

    cell = {}

    def pause_at_alpha(count):
        if count == 2:
            fx.host.context.runtime.transitions.request_pause(cell["run_id"])

    fx = ServerFixture(tmp_path, on_create=pause_at_alpha)
    try:
        revision = await publish_pipeline(fx)
        session, task, version = await create_session_and_task(fx.client)
        response = await start_run(fx.client, revision.workflow_revision_id, session, task, version)
        run_id = response.json()["result"]["run"]["workflow_run_id"]
        cell["run_id"] = run_id
        parent = (await wait_for_run(fx.client, run_id, "paused"))["run"]
        source = corrected(revision)
        path = tmp_path / "future.json"
        path.write_text(source.model_dump_json())
        patch_args = [
            run_id,
            "--base-revision",
            revision.workflow_revision_id,
            "--expected-parent-version",
            str(parent["row_version"]),
            "--file",
            str(path),
            "--patch-id",
            "wpatch_cli",
            "--requested-by",
            "fixture",
        ]
        loop = asyncio.get_running_loop()
        calls = []
        online = True
        lost_suffix = "patches/apply" if operation == "patch" else "/decide"
        lost = False

        class Client:
            workspace_id = "ws_another_core"
            workspace_scoped_workflows = True

            def request(self, method, url, body=None):
                nonlocal lost
                assert url.startswith(f"/v1/workspaces/{fx.workspace_id}/")
                calls.append((method, url, body))
                result = asyncio.run_coroutine_threadsafe(
                    fx.client.request(method, url, body=body), loop
                ).result(timeout=8)
                if result.status >= 400:
                    raise CoreConnectionError(f"HTTP {result.status}")
                if url.endswith(lost_suffix) and not lost:
                    lost = True
                    raise CoreRequestUncertainError("response lost after Core committed")
                return result.json()

        def discover(*_):
            if not online:
                raise CoreNotRunningError("Offline fixture")
            return Client()

        monkeypatch.setattr(CoreClient, "discover", discover)
        scope_args = ["--workspace-id", fx.workspace_id, "--state-root", str(fx.state_root)]

        async def cli(*args):
            return await asyncio.to_thread(
                CliRunner().invoke,
                cli_app,
                [
                    "workflow",
                    *args,
                    *scope_args,
                ],
            )

        def rows():
            journal = fx.host.context.journal
            return tuple(
                journal._backend.read_one(statement, ())[0]
                for statement in (
                    "SELECT COUNT(*) FROM sessions",
                    "SELECT COUNT(*) FROM command_receipts",
                    "SELECT COUNT(*) FROM workflow_revisions",
                )
            )

        baseline = await fx.on_core(rows)
        listed = await cli("replan", "list", run_id)
        assert listed.exit_code == 0 and json.loads(listed.stdout) == []
        validated = await cli("patch", "validate", *patch_args)
        assert validated.exit_code == 0, validated.output
        assert json.loads(validated.stdout)["execution_node_ids"] == ["alpha"]
        assert await fx.on_core(rows) == baseline

        # When no Core is discoverable, the same lease still admits only reads.
        online = False
        inspected = await cli("patch", "validate", *patch_args)
        assert inspected.exit_code == 0, inspected.output
        denied = await cli("patch", "save", *patch_args, "--command-id", "cmd_denied")
        assert denied.exit_code == 2 and "正在被另一个 Morrow 会话使用" in denied.output
        assert await fx.on_core(rows) == baseline
        online = True

        if operation == "patch":
            saved = await cli("patch", "save", *patch_args, "--command-id", "cmd_cli_save")
            assert saved.exit_code == 0, saved.output
            assert (
                json.loads(saved.stdout)["revision"]["parent_workflow_revision_id"]
                == revision.workflow_revision_id
            )
            args = ("patch", "apply", *patch_args, "--command-id", "cmd_cli_apply")
        else:
            proposal = await fx.on_core(
                lambda: fx.host.context.runtime.replan.propose(run_id, source)
            )
            assert proposal.status == "pending"
            before = (await fx.client.get(f"/v1/workflow-runs/{run_id}")).json()["view"]
            assert before["pending_replan_count"] == 1
            processed = await cli("replan", "process", run_id)
            assert processed.exit_code == 0, processed.output
            assert (
                json.loads(processed.stdout)[0]["proposal"]["proposal_id"] == proposal.proposal_id
            )
            args = (
                "replan",
                "decide",
                proposal.proposal_id,
                "--" + operation,
                "--expected-row-version",
                "1",
                "--command-id",
                "cmd_cli_decide",
            )

        if operation == "reject":
            # Both reading the proposal and rejecting it are management-only.
            fx.host.stop()
            original = fx.app.global_store.load()
            fx.app.global_store.update(
                lambda value: value.model_copy(update={"active_model": None, "providers": {}}),
                expected_revision=original.revision,
            )
            fx.host.start()
        result = await cli(*args)
        assert result.exit_code == 0, result.output
        value = json.loads(result.stdout)
        assert lost and calls[-1] == calls[-2]
        if operation == "patch":
            child = value["child"]["workflow_run_id"]
            stale_args = list(args)
            stale_args[stale_args.index("--expected-parent-version") + 1] = str(
                parent["row_version"] + 1
            )
            assert (await cli(*stale_args)).exit_code == 2
            saved_again = await cli("patch", "save", *patch_args, "--command-id", "cmd_cli_save")
            assert saved_again.exit_code == 0, saved_again.output
        else:
            child = value["proposal"]["child_run_id"]
            assert value["proposal"]["status"] == (
                "applied" if operation == "approve" else "rejected"
            )
            after = (await fx.client.get(f"/v1/workflow-runs/{run_id}")).json()["view"]
            assert after["pending_replan_count"] == 0
            changed = [
                "--reject" if arg == "--approve" else "--approve" if arg == "--reject" else arg
                for arg in args
            ]
            assert (await cli(*changed)).exit_code == 2
        if operation == "reject":
            fx.host.stop()
            empty = fx.app.global_store.load()
            fx.app.global_store.update(lambda _: original.value, expected_revision=empty.revision)
            fx.host.start()
        if child:
            await wait_for_run(fx.client, child, "completed")
        assert len((await fx.client.get("/v1/workflow-runs")).json()["workflow_runs"]) == (
            2 if child else 1
        )

        fx.host.stop()
        config = fx.app.global_store.load()
        fx.app.global_store.update(
            lambda value: value.model_copy(update={"active_model": None, "providers": {}}),
            expected_revision=config.revision,
        )
        fx.host.start()
        if operation != "patch":
            baseline = await fx.on_core(rows)
            reread = await cli("replan", "list", run_id)
            assert reread.exit_code == 0, reread.output
            assert json.loads(reread.stdout)[0]["proposal"]["status"] == value["proposal"]["status"]
            online = False
            offline = await cli("replan", "list", run_id)
            assert offline.exit_code == 0 and json.loads(offline.stdout) == json.loads(
                reread.stdout
            )
            online = True
            assert await fx.on_core(rows) == baseline
        updated = fx.app.global_store.load()
        fx.app.global_store.update(lambda _: config.value, expected_revision=updated.revision)
        replay = await cli(*args)
        assert replay.exit_code == 0, replay.output
        assert len((await fx.client.get("/v1/workflow-runs")).json()["workflow_runs"]) == (
            2 if child else 1
        )
    finally:
        fx.close()


async def test_asgi_routes_have_no_duplicate_handlers_and_enforce_workspace_scope(tmp_path):
    from collections import defaultdict

    from morrow.application.workflows.start import StartWorkflowCommand
    from morrow.core.workflows.contracts import TaskContract
    from morrow.core.workflows.runs import WorkflowStatus

    fx = ServerFixture(tmp_path)
    try:
        by_key = defaultdict(list)
        for route in fx.client.app.app.routes:
            methods = sorted(getattr(route, "methods", None) or ["WEBSOCKET"])
            for method in methods:
                by_key[(route.path, method)].append(route.endpoint)

        duplicates = {
            key: len(endpoints) for key, endpoints in by_key.items() if len(endpoints) > 1
        }
        assert duplicates == {}

        for action in ("pause", "resume", "cancel", "rerun", "abandon"):
            path = f"/v1/workspaces/{{workspace_id}}/workflow-runs/{{run_id}}/{action}"
            assert len(by_key[(path, "POST")]) == 1
        assert len(by_key[("/v1/workspaces/{workspace_id}/sessions", "GET")]) == 1
        assert len(by_key[("/v1/workspaces/{workspace_id}/sessions", "POST")]) == 1
        assert len(by_key[("/v1/workspaces/{workspace_id}/sessions/{session_id}", "GET")]) == 1
        assert (
            len(by_key[("/v1/workspaces/{workspace_id}/sessions/{session_id}/tasks", "GET")]) == 1
        )

        ws_a = fx.workspace_id
        second_dir = tmp_path / "workspace-b"
        second_dir.mkdir()
        ws_b_identity = fx.app.workspace_service.confirm(
            fx.app.workspace_service.resolve(second_dir)
        )
        ws_b = ws_b_identity.workspace_id
        fx.app.workspace_state_service.onboard(
            ws_b, display_name="Second Workspace", summary="scope isolation"
        )

        def open_empty_workspace():
            fx.host.context.workspaces.get(ws_b)

        await fx.on_core(open_empty_workspace)

        async def let_startup_reconcile_run():
            await asyncio.sleep(0)

        await fx.host.execute_preparation(let_startup_reconcile_run)

        def setup_runs():
            def seed(workspace_id, tag):
                context = fx.host.context.workspaces.get(workspace_id)
                management = context.management
                management.create_agent_source(agent_source(), expected_source_revision=0)
                version = management.publish_agent(
                    "helper", expected_head_revision=0, command_id=f"cmd_pub_agent_{tag}"
                )
                ref = AgentDefinitionRef(
                    definition_id=version.source.definition_id,
                    version_id=version.version_id,
                    content_hash=version.content_hash,
                )
                management.create_workflow_source(
                    pair_source(ref, budget=ONE_REQUEST_BUDGET), expected_source_revision=0
                )
                publication = management.publish_workflow(
                    "pipeline", expected_head_revision=0, command_id=f"cmd_pub_wf_{tag}"
                )
                session = context.api.create_session(command_id=f"cmd_sess_{tag}").value
                task = context.api.task_new(session.session_id, command_id=f"cmd_task_{tag}").value
                started = management.start_foreground(
                    StartWorkflowCommand(
                        workflow_definition_id="pipeline",
                        workflow_revision_id=publication.revision.workflow_revision_id,
                        session_id=session.session_id,
                        root_task_run_id=task.task_run_id,
                        expected_root_row_version=task.row_version,
                        contract=TaskContract(objective=f"Scope check {tag}"),
                        command_id=f"cmd_start_{tag}",
                    )
                )
                return (
                    session.session_id,
                    task.task_run_id,
                    started.run.workflow_run_id,
                    publication.revision.workflow_revision_id,
                )

            return seed(ws_a, "a"), seed(ws_b, "b")

        (sid_a, _task_a, run_a, _rev_a), (sid_b, task_b, run_b, rev_b) = await fx.on_core(
            setup_runs
        )

        # Workspace-scoped Session GET uses the specialized handler in target scope.
        got_a = await fx.client.get(f"/v1/workspaces/{ws_a}/sessions/{sid_a}")
        assert got_a.status == 200, got_a.body
        assert got_a.json()["session"]["session_id"] == sid_a
        assert "driving" in got_a.json()
        assert "metadata" in got_a.json()["session"]

        got_b = await fx.client.get(f"/v1/workspaces/{ws_b}/sessions/{sid_b}")
        assert got_b.status == 200, got_b.body
        assert got_b.json()["session"]["session_id"] == sid_b
        assert "driving" in got_b.json()
        assert "metadata" in got_b.json()["session"]

        # Cross-workspace Session GET and unknown workspace scope reject as before.
        assert (await fx.client.get(f"/v1/workspaces/{ws_b}/sessions/{sid_a}")).status == 404
        unknown_session = await fx.client.get(f"/v1/workspaces/ws_unknown/sessions/{sid_a}")
        assert unknown_session.status == 403
        assert unknown_session.json()["error"]["code"] == "cross_workspace"

        default_run = await fx.client.get(f"/v1/workflow-runs/{run_a}")
        scoped_run = await fx.client.get(f"/v1/workspaces/{ws_a}/workflow-runs/{run_a}")
        assert default_run.status == scoped_run.status == 200
        assert default_run.json() == scoped_run.json()
        assert (await fx.client.get(f"/v1/workflow-runs/{run_b}")).status == 404

        # Workspace-scoped run controls apply to ws_b without disturbing ws_a.
        paused_b = await fx.client.post(
            f"/v1/workspaces/{ws_b}/workflow-runs/{run_b}/pause",
            {"command_id": "cmd_pause_b"},
        )
        assert paused_b.status == 200, paused_b.body
        assert paused_b.json()["result"]["run"]["pause_requested"] is True
        assert paused_b.json()["result"]["run"]["status"] in {"draining", "paused"}
        assert (
            await fx.on_core(
                lambda: (
                    fx.host.context.workspaces.get(ws_a)
                    .journal.workflows.get_run(ws_a, run_a)
                    .status
                )
            )
            is WorkflowStatus.QUEUED
        )

        resumed_b = await fx.client.post(
            f"/v1/workspaces/{ws_b}/workflow-runs/{run_b}/resume",
            {"command_id": "cmd_resume_b", "drive": False},
        )
        assert resumed_b.status == 200, resumed_b.body
        assert resumed_b.json()["result"]["run"]["pause_requested"] is False
        assert resumed_b.json()["result"]["run"]["status"] == "running"

        cancelled_b = await fx.client.post(
            f"/v1/workspaces/{ws_b}/workflow-runs/{run_b}/cancel",
            {"command_id": "cmd_cancel_b"},
        )
        assert cancelled_b.status == 200, cancelled_b.body
        view_cancelled_b = await fx.client.get(f"/v1/workspaces/{ws_b}/workflow-runs/{run_b}")
        assert view_cancelled_b.status == 200, view_cancelled_b.body
        assert view_cancelled_b.json()["view"]["run"]["status"] == "cancelled"

        # Rerun and abandon in ws_b also route to ws_b.
        task_b_rerun = (
            await fx.client.post(f"/v1/workspaces/{ws_b}/tasks", {"session_id": sid_b})
        ).json()["result"]["task"]
        started_fail_b = await fx.client.post(
            f"/v1/workspaces/{ws_b}/workflow-runs",
            {
                "workflow_definition_id": "pipeline",
                "workflow_revision_id": rev_b,
                "session_id": sid_b,
                "root_task_run_id": task_b_rerun["task_run_id"],
                "expected_root_row_version": task_b_rerun["row_version"],
                "objective": "Trigger budget failure for rerun route check",
                "command_id": "cmd_start_fail_b",
            },
        )
        assert started_fail_b.status == 200, started_fail_b.body
        failed_run_b = started_fail_b.json()["result"]["run"]["workflow_run_id"]
        for _ in range(4000):
            await asyncio.sleep(0)
            view_fail_b = (
                await fx.client.get(f"/v1/workspaces/{ws_b}/workflow-runs/{failed_run_b}")
            ).json()["view"]
            if view_fail_b["run"]["status"] == "failed":
                break
        assert view_fail_b["run"]["status"] == "failed"

        resumed_task_b = await fx.client.post(
            f"/v1/workspaces/{ws_b}/tasks/{task_b_rerun['task_run_id']}/resume",
            {"command_id": "cmd_resume_task_b"},
        )
        assert resumed_task_b.status == 200, resumed_task_b.body

        rerun_b = await fx.client.post(
            f"/v1/workspaces/{ws_b}/workflow-runs/{failed_run_b}/rerun",
            {"full": True, "command_id": "cmd_rerun_b"},
        )
        assert rerun_b.status == 200, rerun_b.body
        child_b = rerun_b.json()["result"]["child"]["workflow_run_id"]
        # Wait on workspace B's scoped GET for child_b to settle.
        for _ in range(4000):
            await asyncio.sleep(0)
            view_b = (await fx.client.get(f"/v1/workspaces/{ws_b}/workflow-runs/{child_b}")).json()[
                "view"
            ]
            if view_b["run"]["status"] in {"completed", "failed", "blocked", "cancelled"}:
                break
        assert view_b["run"]["status"] == "failed"

        def create_blocked_run_in_b():
            context = fx.host.context.workspaces.get(ws_b)
            task2 = context.api.task_new(sid_b, command_id="cmd_task_b2").value
            started2 = context.management.start_foreground(
                StartWorkflowCommand(
                    workflow_definition_id="pipeline",
                    workflow_revision_id=rev_b,
                    session_id=sid_b,
                    root_task_run_id=task2.task_run_id,
                    expected_root_row_version=task2.row_version,
                    contract=TaskContract(objective="Abandon scope check"),
                    command_id="cmd_start_b2",
                )
            )
            context.runtime.transitions.mark_run_running(started2.run.workflow_run_id)
            blocked = context.runtime.transitions.block_run(started2.run.workflow_run_id)
            return blocked.workflow_run_id, blocked.row_version

        blocked_run_b, blocked_version_b = await fx.on_core(create_blocked_run_in_b)
        abandoned_b = await fx.client.post(
            f"/v1/workspaces/{ws_b}/workflow-runs/{blocked_run_b}/abandon",
            {"command_id": "cmd_abandon_b", "expected_row_version": blocked_version_b},
        )
        assert abandoned_b.status == 200, abandoned_b.body
        assert abandoned_b.json()["result"]["run"]["status"] == "cancelled"

        # Cross-workspace run controls reject foreign runs and unknown workspaces.
        assert (
            await fx.client.post(
                f"/v1/workspaces/{ws_b}/workflow-runs/{run_a}/pause",
                {"command_id": "cmd_cross_pause"},
            )
        ).status == 404
        unknown_run = await fx.client.post(
            f"/v1/workspaces/ws_unknown/workflow-runs/{run_a}/pause",
            {"command_id": "cmd_unknown_ws_pause"},
        )
        assert unknown_run.status == 403
        assert unknown_run.json()["error"]["code"] == "cross_workspace"
    finally:
        fx.close()
