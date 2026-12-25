"""Subplan 8 release-acceptance tests: freeze, upgrade, and T01–T25 gaps."""

import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from fixtures.core_api_client import CoreApiVerificationClient
from fixtures.credentials import MemoryCredentialStore
from fixtures.testing import ScriptedModelProvider
from morrow.adapters.state.operational import OperationalStore
from morrow.application.backup import OperationalBackupService
from morrow.bootstrap import build_application
from morrow.core.agent_runs import ProviderCapabilities
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.capabilities import PermissionProfile
from morrow.core.workflow_operations import WorkflowDraftArguments
from morrow.core.workflows.planning import PlanWorkflowRequest
from morrow.server.app import create_asgi_app
from morrow.server.composition import make_context_builder
from morrow.server.host import CoreHost
from test_stage7_serial_scheduler import ScriptBank
from test_stage8_attachment_api import uploaded
from test_stage8_chat_submission import new_session
from test_stage8_core_api import SERVE_TOKEN, ServerFixture
from test_workflow_plan_admission import _planned
from test_workflow_task_planning import request, spec

FROZEN_TASK_WORKFLOW = {
    "schema": 1,
    "planning": True,
    "start": True,
    "control": True,
    "pause": True,
    "change": True,
    "apply_change": True,
    "resume": True,
    "repair": True,
}


@pytest.mark.asyncio
async def test_capabilities_advertise_frozen_task_workflow_shape(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        caps = (await fx.client.get("/v1/capabilities")).json()
        assert caps["protocol_version"] == 1
        assert caps["interaction_protocol_version"] == 1
        assert caps["task_workflow"] == FROZEN_TASK_WORKFLOW
        assert caps["features"]["explicit_workflow"]["available"] is True
        assert caps["features"]["agent_presets"]["available"] is True
        assert caps["features"]["agent_quick_save"]["available"] is True
    finally:
        fx.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("history_count", [49, 50, 51, 100])
async def test_start_is_refused_while_generation_is_in_flight(tmp_path, monkeypatch, history_count):
    fx, sid, root, view = await _planned(tmp_path, "work")
    try:
        execution = view["execution"]
        assert "start" in view["allowed_actions"]
        ctx = fx.host.context
        planning = ctx.chat.planning
        repo = planning.repo
        ws = fx.workspace_id
        active_id = "wop_zz_inflight"
        id_source = ctx.application.id_source
        new_id = id_source.new_id
        monkeypatch.setattr(
            id_source, "new_id", lambda prefix: active_id if prefix == "wop" else new_id(prefix)
        )
        template = await fx.on_core(lambda: repo.operations(ws, sid)[0])

        def seed_history(first, last):
            for index in range(first, last):
                outcome = (
                    {
                        "status": "failed",
                        "error_code": "needs_recovery",
                        "result_draft_id": None,
                        "result_draft_version": None,
                    }
                    if index == 1
                    else {}
                )
                repo.save_operation(
                    template.model_copy(
                        update={
                            "planning_operation_id": f"wop_000_{100 - index:03d}",
                            "command_id": f"cmd_history_{index}",
                            "base_draft_id": execution["draft_id"],
                            "base_draft_version": execution["draft_version"],
                            "operation": "validate",
                            "accepted_request_json": None,
                            "row_version": 1,
                            **outcome,
                        }
                    )
                )

        def begin_revise():
            return planning.begin(
                PlanWorkflowRequest.model_validate(
                    request(
                        sid,
                        command_id="cmd_revise_inflight",
                        operation="revise",
                        base_draft_version=execution["draft_version"],
                    )
                )
            )

        before_count = min(history_count, 50)
        await fx.host.execute_command(lambda: seed_history(1, before_count))
        await fx.host.execute_command(begin_revise)
        await fx.host.execute_command(lambda: seed_history(before_count, history_count))
        blocked = (await fx.client.get(root + "/task-plan")).json()
        assert "start" not in blocked["allowed_actions"]
        assert "start" not in blocked["control"]["allowed_intents"]
        assert not blocked["control"]["start_available"]
        assert not blocked["execution"]["allowed"]
        assert blocked["generation"]["planning_operation_id"] == active_id
        if history_count == 100:
            assert all(item["planning_operation_id"] != active_id for item in blocked["operations"])
        run_body = {
            "command_id": "cmd_start_during_generate",
            "session_id": sid,
            "draft_id": execution["draft_id"],
            "draft_version": execution["draft_version"],
            "execution_digest": execution["digest"],
            "action_source": "button",
            "interaction_id": "message1",
        }
        start_path = root + "/task-plan/start"
        started = await fx.client.post(start_path, run_body)
        assert started.status == 503, started.body
        assert started.json()["error"]["code"] == "busy"
        assert "generation" in started.json()["error"]["message"].lower()
        live = await fx.on_core(lambda: ctx.chat.execution.build(sid))
        assert (live["state"], live["planning_operation_id"]) == ("running", active_id)

        args = WorkflowDraftArguments(
            action="revise",
            draft_id=execution["draft_id"],
            expected_version=execution["draft_version"],
            spec=spec("work"),
        )
        with pytest.raises(ApplicationError) as error:
            await fx.host.execute_command(
                lambda: ctx.chat.workflow_operations.drafts.propose(
                    sid, {"interaction_id": "fixture_edit"}, args
                )
            )
        assert error.value.code is ApplicationErrorCode.BUSY

        pause = await fx.client.post(
            root + f"/task-plan/operations/{active_id}/pause",
            {
                "command_id": "cmd_suspend_generation",
                "session_id": sid,
                "planning_operation_id": active_id,
            },
        )
        assert pause.status == 404, pause.body
        assert (await fx.client.get(root + "/task-plan")).json()["generation"][
            "status"
        ] == "running"
        assert (await fx.client.post(start_path, run_body)).status == 503

        other_sid, other_root = await new_session(fx, "cmd_other_generation")
        other = await fx.on_core(lambda: ctx.chat.execution.build(other_sid))
        assert other["planning_operation_id"] is None
        assert (await fx.client.get(other_root + "/task-plan")).json()["generation"] is None

        ids = [item["planning_operation_id"] for item in blocked["operations"]]
        cursor = blocked["operations_before"]
        while cursor is not None:
            older = await fx.client.get(root + f"/task-plan/operations?before={cursor}")
            assert older.status == 200, older.body
            page = older.json()
            ids[:0] = [item["planning_operation_id"] for item in page["operations"]]
            cursor = page["next_cursor"]
        expected = [template.planning_operation_id]
        expected.extend(f"wop_000_{100 - i:03d}" for i in range(1, before_count))
        expected.append(active_id)
        expected.extend(f"wop_000_{100 - i:03d}" for i in range(before_count, history_count))
        assert ids == expected

        cancelled = await fx.client.post(root + f"/task-plan/operations/{active_id}", {})
        assert cancelled.status == 200, cancelled.body
        recovered_view = (await fx.client.get(root + "/task-plan")).json()
        assert recovered_view["generation_recovery_id"] == "wop_000_099"
        recovery = (await fx.client.get(root + "/recovery/status")).json()
        assert (recovery["display_state"], recovery["opaque_target"]) == (
            "unsupported",
            "wop_000_099",
        )

        def facts():
            return ctx.journal._backend.read_one("SELECT count(*) FROM workflow_runs", ())[0]

        assert await fx.on_core(facts) == 0
    finally:
        fx.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "revise", "repair"])
async def test_successful_planning_clears_session_recovery_across_bindings(tmp_path, operation):
    fx, sid, path, view = await _planned(tmp_path, "work")
    try:
        ws = fx.workspace_id
        repo = fx.host.context.chat.planning.repo
        binding_id = view["binding"]["planning_binding_id"]

        def seed():
            template = repo.operations(ws, sid)[0]
            binding = repo.get_binding(ws, binding_id)
            second = binding.model_copy(
                update={
                    "planning_binding_id": "wplan_recovery_second",
                    "current_draft_id": None,
                    "status": "closed",
                    "row_version": 1,
                }
            )
            repo.save_binding(second)

            def save(key, *, on, kind, status, error_code=None, diagnostics=()):
                success = status == "succeeded"
                baseline = on == binding_id
                repo.save_operation(
                    template.model_copy(
                        update={
                            "planning_operation_id": "wop_recovery_" + key,
                            "planning_binding_id": on,
                            "command_id": "cmd_recovery_" + key,
                            "status": status,
                            "operation": kind,
                            "diagnostics": diagnostics,
                            "error_code": error_code,
                            "base_draft_id": template.result_draft_id if baseline else None,
                            "base_draft_version": template.result_draft_version if baseline else 0,
                            "result_draft_id": template.result_draft_id if success else None,
                            "result_draft_version": template.result_draft_version
                            if success
                            else None,
                            "accepted_request_json": None,
                            "row_version": 1,
                        }
                    )
                )

            save(
                "historical",
                on=second.planning_binding_id,
                kind="generate",
                status="failed",
                error_code="needs_recovery",
                diagnostics=("planning_interrupted: retry with a new command",),
            )
            for status in ("failed", "cancelled"):
                save(status, on=binding_id, kind="generate", status=status)
            save("validate", on=binding_id, kind="validate", status="succeeded")
            return lambda: save("success", on=binding_id, kind=operation, status="succeeded")

        finish = await fx.on_core(seed)
        before = (await fx.client.get(path + "/recovery/status")).json()
        assert before["opaque_target"] == "wop_recovery_historical"
        assert before["display_state"] == "unsupported"
        await fx.on_core(finish)
        after = (await fx.client.get(path + "/recovery/status")).json()
        assert after["display_state"] != "unsupported"
        assert (await fx.client.get(path + "/task-plan")).json()["generation_recovery_id"] is None
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_start_rechecks_generation_after_preflight(tmp_path, monkeypatch):
    fx, sid, root, view = await _planned(tmp_path, "work")
    try:
        ctx = fx.host.context
        admission = ctx.chat.admission
        preview = admission.preview
        execution = view["execution"]

        def preview_with_race(*args, **kwargs):
            accepted = preview(*args, **kwargs)
            if not ctx.journal.transaction_is_active():
                ctx.chat.planning.begin(
                    PlanWorkflowRequest.model_validate(
                        request(
                            sid,
                            command_id="cmd_revision_race",
                            operation="revise",
                            base_draft_version=execution["draft_version"],
                        )
                    )
                )
            return accepted

        monkeypatch.setattr(admission, "preview", preview_with_race)
        started = await fx.client.post(
            root + "/task-plan/start",
            {
                "command_id": "cmd_start_race",
                "session_id": sid,
                "draft_id": execution["draft_id"],
                "draft_version": execution["draft_version"],
                "execution_digest": execution["digest"],
                "action_source": "button",
                "interaction_id": "message1",
            },
        )
        assert started.status == 503 and started.json()["error"]["code"] == "busy", started.body
        count = await fx.on_core(
            lambda: ctx.journal._backend.read_one("SELECT count(*) FROM workflow_runs", ())[0]
        )
        assert count == 0
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_planning_summary_ignores_history_size_and_reuses_durable_card(tmp_path, monkeypatch):
    fx, sid, root, initial = await _planned(tmp_path, "work")
    try:
        ctx = fx.host.context
        svc = ctx.chat.planning
        repo = svc.repo
        template = await fx.on_core(lambda: repo.operations(fx.workspace_id, sid)[0])
        trace = ctx.journal._backend.session._connection.set_trace_callback
        publication = svc.drafts.management.workflow_publication
        validate = publication.validate
        compiles = 0

        def count_compilation(*args, **kwargs):
            nonlocal compiles
            compiles += 1
            return validate(*args, **kwargs)

        monkeypatch.setattr(publication, "validate", count_compilation)
        draft_id = initial["execution"]["draft_id"]
        version = initial["execution"]["draft_version"]
        for _ in range(2):
            timeline = (await fx.client.get(root + "/snapshot")).json()["timeline"]
            (card,) = [item["planning"] for item in timeline["items"] if "planning" in item]
            assert card["draft_id"] == draft_id and card["draft_version"] == version
            assert card["status"] == "succeeded" and card["objective"]
        counts = []
        for history_size in (1, 5, 20, 100):

            def seed(history_size=history_size):
                existing = len(repo.operations(fx.workspace_id, sid, limit=100))
                for index in range(existing, history_size):
                    repo.save_operation(
                        template.model_copy(
                            update={
                                "planning_operation_id": f"wop_review_history_{index:03}",
                                "command_id": f"cmd_review_history_{index}",
                                "operation": "validate",
                                "base_draft_id": draft_id,
                                "base_draft_version": version,
                                "accepted_request_json": None,
                                "row_version": 1,
                            }
                        )
                    )

            await fx.host.execute_command(seed)
            statements = []
            await fx.on_core(lambda collect=statements.append: trace(collect))
            try:
                response = await fx.client.get(root + "/task-plan/summary")
            finally:
                await fx.on_core(lambda: trace(None))
            assert response.status == 200, response.body
            assert response.json()["draft_id"] == draft_id
            counts.append(
                (sum(sql.upper().startswith("SELECT ") for sql in statements), len(response.body))
            )

        assert compiles == 0
        assert len({reads for reads, _ in counts}) == 1 and max(size for _, size in counts) < 1024
        print(f"planning summary SELECTs and bytes: {counts}")
        detail = (await fx.client.get(root + "/task-plan?view=workbench")).json()
        assert detail["summary_revision"] == response.json()["revision"]
        assert len(detail["operations"]) == 1
        assert "usage" not in detail["operations"][0]
        assert detail["execution"]["allowed"] is True and compiles == 1

    finally:
        fx.close()


@pytest.mark.asyncio
async def test_image_attachment_fails_before_planning_provider_call(tmp_path):
    fx = ServerFixture(tmp_path, scripts=[[[json.dumps(spec("work"))]]])
    try:
        sid, root = await new_session(fx)
        output = io.BytesIO()
        Image.new("RGB", (8, 8), "red").save(output, format="PNG")
        row, _path = await uploaded(fx, sid, output.getvalue(), mime="image/png", key="img.1")
        providers_before = len(fx.bank.providers)
        result = await fx.client.post(
            root + "/task-plan",
            request(sid, attachments=[row["reference"]]),
        )
        assert result.status == 400, result.body
        assert result.json()["error"]["code"] == "invalid"
        assert "image" in result.json()["error"]["message"].lower()
        assert len(fx.bank.providers) == providers_before
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_task_plan_rejects_cross_workspace_and_cross_session(tmp_path):
    fx, sid, root, _view = await _planned(tmp_path, "work")
    try:
        other, _other_root = await new_session(fx, "cmd_other")
        foreign = await fx.client.post(
            root.replace(fx.workspace_id, "ws_other") + "/task-plan",
            request(sid, command_id="cmd_foreign_ws"),
        )
        assert foreign.status == 403, foreign.body
        mismatch = await fx.client.post(
            root + "/task-plan",
            request(other, command_id="cmd_session_mismatch"),
        )
        assert mismatch.status == 404, mismatch.body
        start = await fx.client.post(
            root + "/task-plan/start",
            {
                "command_id": "cmd_foreign_start",
                "session_id": other,
                "draft_id": "wdraft_missing",
                "draft_version": 1,
                "execution_digest": "e" * 64,
                "action_source": "button",
                "interaction_id": "message1",
            },
        )
        assert start.status == 404, start.body
    finally:
        fx.close()


class AlwaysPlanBank:
    """Recovered sessions on an upgraded store consume Providers before the test journey."""

    def __init__(self, payload: str) -> None:
        self.payload = payload
        self.providers: list[ScriptedModelProvider] = []
        self.scripts: list = []

    def __call__(self, config, credential) -> ScriptedModelProvider:
        provider = ScriptedModelProvider([[self.payload]])
        self.providers.append(provider)
        return provider


def open_upgraded_host(state, tmp_path, scripts=(), bank=None, workspace_id="ws_1"):
    project = tmp_path / "project"
    project.mkdir(parents=True, exist_ok=True)
    app = build_application(state_root=state, credentials=MemoryCredentialStore())
    identity = app.workspace_service.relink(workspace_id, project)
    bank = bank or ScriptBank([["session composition"]] + list(scripts))
    app.registry.register(
        "fake-adapter",
        bank,
        capabilities=ProviderCapabilities(
            tool_protocol="openai_function", multiple_tool_calls=True
        ),
    )
    app.credentials.set("provider:fake-provider:test", "synthetic-fixture")
    host = CoreHost(make_context_builder(app, identity, permission_profile=PermissionProfile()))
    host.start()
    client = CoreApiVerificationClient(
        create_asgi_app(host, auth_token=SERVE_TOKEN, ws_ping_seconds=7200),
        token=SERVE_TOKEN,
    )
    fx = SimpleNamespace(
        app=app,
        host=host,
        client=client,
        workspace_id=identity.workspace_id,
        bank=bank,
        identity=identity,
    )
    fx.close = lambda: host.stop()
    fx.on_core = host.execute_query
    return fx


def _backup_restore(state_root, tmp_path, name):
    store = OperationalStore(state_root)
    backup = OperationalBackupService(store)
    created = backup.create(name)
    bundle = store.layout.backups_dir / created.bundle_name
    verified = backup.verify(bundle)
    assert verified.ok, verified.issues
    restored = tmp_path / f"restored-{name}"
    report = backup.restore(bundle, restored)
    assert report.restored, report.issues
    return restored


@pytest.mark.asyncio
async def test_backup_restore_keeps_drafts_and_does_not_auto_start(tmp_path, monkeypatch):
    from morrow.application.workflows.task_planning import TaskPlanningService
    from test_stage8_attachments import upload

    fx = ServerFixture(tmp_path, scripts=[[[json.dumps(spec("work"))]]])
    try:
        sid, root = await new_session(fx)

        async def prepare():
            return await upload(
                fx.host.context.chat.attachments,
                b"Planning notes must survive backup and restore.",
                sid=sid,
            )

        row = await fx.host.execute_preparation(prepare)
        planned = await fx.client.post(
            root + "/task-plan",
            request(sid, attachments=[row["reference"]]),
        )
        assert planned.status == 200 and planned.json()["status"] == "succeeded", planned.body
        sid2, _root2 = await new_session(fx, "cmd_inflight")

        def begin_inflight():
            return fx.host.context.chat.planning.begin(
                PlanWorkflowRequest.model_validate(request(sid2, command_id="cmd_inflight_plan"))
            )

        inflight = await fx.host.execute_command(begin_inflight)
        assert inflight.operation.status in {"running", "queued"}

        def snapshot():
            journal = fx.host.context.journal
            backend = journal._backend
            view = fx.host.context.chat.admission.view(sid)
            return {
                "runs": backend.read_one("SELECT count(*) FROM workflow_runs", ())[0],
                "draft_id": view["draft"].draft.draft_id,
                "draft_version": view["draft"].draft.row_version,
                "operation_id": inflight.operation.planning_operation_id,
                "workspace_id": fx.workspace_id,
            }

        before = await fx.on_core(snapshot)
        assert before["runs"] == 0
        workspace_id = before["workspace_id"]
        state_root = fx.state_root
    finally:

        async def lose_process(_):
            pass

        with monkeypatch.context() as crashed:
            crashed.setattr(TaskPlanningService, "shutdown", lose_process)
            fx.close()

    restored = _backup_restore(state_root, tmp_path, "task-plan-matrix")
    fx2 = open_upgraded_host(
        restored,
        tmp_path / "restored-host",
        bank=AlwaysPlanBank(json.dumps(spec("work"))),
        workspace_id=workspace_id,
    )
    try:
        view = (
            await fx2.client.get(f"/v1/workspaces/{workspace_id}/sessions/{sid}/task-plan")
        ).json()
        assert view["draft"]["draft"]["draft_id"] == before["draft_id"]
        assert view["draft"]["draft"]["row_version"] == before["draft_version"]
        assert "start" in view["allowed_actions"]

        def after():
            journal = fx2.host.context.journal
            backend = journal._backend
            operation = journal.workflows.planning.operation(
                workspace_id, sid2, before["operation_id"]
            )
            return {
                "runs": backend.read_one("SELECT count(*) FROM workflow_runs", ())[0],
                "operation_status": operation.status,
                "operation_error": operation.error_code,
                "plan_refs": backend.read_one(
                    "SELECT COALESCE(SUM(json_array_length(artifact_ids_json)), 0) "
                    "FROM workflow_planning_bindings",
                    (),
                )[0],
            }

        restored_facts = await fx2.on_core(after)
        assert restored_facts["runs"] == 0
        assert restored_facts["operation_status"] == "failed"
        assert restored_facts["operation_error"] == "needs_recovery"
        assert restored_facts["plan_refs"] >= 1
    finally:
        fx2.close()
    fx3 = open_upgraded_host(
        restored,
        tmp_path / "restored-host-2",
        bank=AlwaysPlanBank(json.dumps(spec("work"))),
        workspace_id=workspace_id,
    )
    try:

        def again():
            return fx3.host.context.journal._backend.read_one(
                "SELECT count(*) FROM workflow_runs", ()
            )[0]

        assert await fx3.on_core(again) == 0
    finally:
        fx3.close()


PLANNING_TASK_SET = (
    "功能说明与文档产出",
    "纯调研与证据收集",
    "单模块缺陷定位与修复",
    "跨模块重构与回归验证",
    "需要独立 Review 交付的任务",
    "使用自定义 Agent 的比较类任务",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("index,objective", list(enumerate(PLANNING_TASK_SET)))
async def test_scripted_plans_cover_the_release_task_set_without_business_runs(
    tmp_path, index, objective
):
    graph = (
        spec("research", "build", "audit")
        if "Review" in objective or "调研" in objective
        else spec("work")
    )
    fx = ServerFixture(tmp_path, scripts=[[[json.dumps(graph)]]])
    try:
        sid, root = await new_session(fx)
        planned = await fx.client.post(
            root + "/task-plan",
            request(sid, task={"objective": objective}, command_id=f"cmd_plan_{index}"),
        )
        assert planned.status == 200 and planned.json()["status"] == "succeeded", planned.body
        view = (await fx.client.get(root + "/task-plan")).json()
        nodes = view["draft"]["draft"]["source"]["nodes"]
        assert 1 <= len(nodes) <= 16
        assert view["draft"]["draft"]["source"]["required_outputs"]
        if any(node["node_id"] == "audit" for node in nodes):
            assert any(
                node.get("responsibility") == "review" or "audit" in node["node_id"]
                for node in nodes
            )

        def facts():
            backend = fx.host.context.journal._backend
            return {
                "runs": backend.read_one("SELECT count(*) FROM workflow_runs", ())[0],
                "planning": backend.read_one("SELECT count(*) FROM workflow_planning_requests", ())[
                    0
                ],
            }

        counts = await fx.on_core(facts)
        assert counts["runs"] == 0
        assert counts["planning"] == 1
        assert len(fx.bank.providers[-1].stream_calls) == 1
        assert objective in fx.bank.providers[-1].stream_calls[0][1].content
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_adding_a_node_changes_execution_digest_and_keeps_frozen_model(tmp_path):
    fx, sid, root, view = await _planned(tmp_path, "work")
    try:
        execution = view["execution"]
        stale_digest = execution["digest"]
        added = await fx.client.post(
            root + "/task-plan/nodes",
            {
                "command_id": "cmd_add_node",
                "binding_id": view["binding"]["planning_binding_id"],
                "expected_version": execution["draft_version"],
                "action": "add",
                "node": {
                    "node_id": "docs",
                    "title": "docs",
                    "task": "Write the README",
                    "agent": "preset:general",
                    "responsibility": "implementation",
                    "depends_on": ["work"],
                    "completion": ["README exists"],
                },
            },
        )
        assert added.status == 200, added.body
        updated = (await fx.client.get(root + "/task-plan")).json()
        assert updated["execution"]["digest"] != stale_digest
        stale = await fx.client.post(
            root + "/task-plan/start",
            {
                "command_id": "cmd_stale_after_add",
                "session_id": sid,
                "draft_id": execution["draft_id"],
                "draft_version": execution["draft_version"],
                "execution_digest": stale_digest,
                "action_source": "button",
                "interaction_id": "message1",
            },
        )
        assert stale.status == 409, stale.body
        started = await fx.client.post(
            root + "/task-plan/start",
            {
                "command_id": "cmd_start_after_add",
                "session_id": sid,
                "draft_id": updated["execution"]["draft_id"],
                "draft_version": updated["execution"]["draft_version"],
                "execution_digest": updated["execution"]["digest"],
                "action_source": "button",
                "interaction_id": "message1",
            },
        )
        assert started.status == 200, started.body
        frozen = updated["execution"]["frozen_selections"]
        assert frozen and frozen[0]["resolved_model"] == {
            "provider_id": "fake-provider",
            "model_id": "m1",
        }
    finally:
        fx.close()
