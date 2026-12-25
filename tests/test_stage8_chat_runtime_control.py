"""Real Core scripted provider barriers for queue and explicit Stop behavior."""

import asyncio

import pytest

from test_stage8_chat_submission import drain, new_session
from test_stage8_core_api import ServerFixture


async def held_fixture(tmp_path):
    fixture = ServerFixture(tmp_path)
    started = asyncio.Event()
    loop = asyncio.get_running_loop()
    cell = {}

    def hook(count):
        if count == 2:
            provider = fixture.bank.providers[-1]
            original = provider.stream

            async def held(*args, **kwargs):
                cell["gate"] = asyncio.Event()
                loop.call_soon_threadsafe(started.set)
                await cell["gate"].wait()
                async for event in original(*args, **kwargs):
                    yield event

            provider.stream = held

    fixture.bank.on_create = hook
    sid, path = await new_session(fixture)
    first = await fixture.client.post(
        path + "/interactions", {"client_message_id": "first", "text": "first question"}
    )
    assert first.status == 202
    await asyncio.wait_for(started.wait(), 5)
    receipt = (await fixture.client.get(path + "/interactions/first")).json()["receipt"]
    return fixture, sid, path, cell, receipt["agent_run_id"]


async def test_follow_up_steering_withdraw_and_other_session_queue(tmp_path):
    fixture, sid, path, cell, run_id = await held_fixture(tmp_path)
    try:
        for key, intent in [("later", "follow_up"), ("remove", "follow_up"), ("correct", "steer")]:
            response = await fixture.client.post(
                path + "/interactions",
                {
                    "client_message_id": key,
                    "text": key,
                    "intent": intent,
                    "target_agent_run_id": run_id,
                },
            )
            assert response.status == 202, response.body
        withdrawn = await fixture.client.post(
            path + "/interactions/remove/withdraw",
            {"command_id": "cmd_withdraw", "expected_revision": 1},
        )
        assert withdrawn.status == 200, withdrawn.body
        assert (
            await fixture.client.post(
                path + "/interactions/remove/withdraw",
                {"command_id": "cmd_withdraw", "expected_revision": 1},
            )
        ).status == 200
        sid_b, path_b = await new_session(fixture, "cmd_b")
        assert (
            await fixture.client.post(
                path_b + "/interactions", {"client_message_id": "b", "text": "other session"}
            )
        ).status == 202
        assert (await fixture.client.get(path_b + "/interactions/b")).json()["receipt"][
            "turn_id"
        ] is None
        await fixture.on_core(lambda: cell["gate"].set())
        await drain(fixture, sid)
        await drain(fixture, sid_b)

        def verify():
            journal = fixture.host.context.journal
            texts = [
                r.payload["content"]
                for r in journal.load_records(fixture.workspace_id, sid)
                if r.payload.get("role") == "user"
            ]
            assert texts == ["first question", "correct", "later"]
            assert len(journal.list_session_turns(fixture.workspace_id, sid_b)) == 1

        await fixture.on_core(verify)
        items = (await fixture.client.get(path + "/timeline")).json()["items"]
        messages = [i for i in items if i["kind"] in {"user_message", "control_input"}]
        assert [i["content"] for i in messages] == ["first question", "correct", "later"]
        assert messages[1]["kind"] == "control_input"
        for item in messages:
            source = item["source"]
            receipt = (
                await fixture.client.get(path + "/interactions/" + source["client_message_id"])
            ).json()["receipt"]
            assert source["turn_id"] and source["turn_id"] == receipt["turn_id"]
        assert next(
            i for i, row in enumerate(items) if row["kind"] == "assistant_message"
        ) < items.index(messages[-1])
        assert (await fixture.client.get(path + "/interactions/remove")).json()["receipt"][
            "status"
        ] == "withdrawn"
        assert (
            await fixture.client.post(
                path + "/interactions",
                {
                    "client_message_id": "stale",
                    "text": "late steer",
                    "intent": "steer",
                    "target_agent_run_id": run_id,
                },
            )
        ).status == 409
    finally:
        fixture.close()


async def test_stop_during_model_wait_pauses_queue_and_has_explicit_continue(tmp_path):
    fixture, sid, path, cell, run_id = await held_fixture(tmp_path)
    try:
        assert (
            await fixture.client.post(
                path + "/interactions",
                {
                    "client_message_id": "later",
                    "text": "later",
                    "intent": "follow_up",
                    "target_agent_run_id": run_id,
                },
            )
        ).status == 202
        queue = (await fixture.client.get(path + "/queue")).json()
        request = {
            "command_id": "cmd_stop",
            "action": "stop",
            "target_agent_run_id": run_id,
            "expected_revision": queue["revision"],
        }
        response = await fixture.client.post(path + "/control", request)
        assert response.status == 200, response.body
        await drain(fixture, sid)
        assert (await fixture.client.post(path + "/control", request)).status == 200
        receipt = (await fixture.client.get(path + "/interactions/first")).json()["receipt"]
        assert receipt["run_status"] == "cancelled"
        assert (await fixture.client.get(path + "/interactions/later")).json()["receipt"][
            "turn_id"
        ] is None
        queue = (await fixture.client.get(path + "/queue")).json()
        assert queue["paused"]
        response = await fixture.client.post(
            path + "/control",
            {
                "command_id": "cmd_continue",
                "action": "continue_queue",
                "expected_revision": queue["revision"],
            },
        )
        assert response.status == 200, response.body
        await drain(fixture, sid)
        assert (await fixture.client.get(path + "/interactions/later")).json()["receipt"][
            "status"
        ] == "settled"
    finally:
        fixture.close()


async def test_chat_approval_can_resolve_or_stop_while_driver_waits(tmp_path):
    from test_stage8_core_api import WRITE_CALL_SCRIPT

    fixture = ServerFixture(tmp_path)
    try:
        for stop in (False, True):
            sid, path = await new_session(fixture, f"cmd_approval_{stop}")
            await fixture.on_core(
                lambda: fixture.bank.scripts.extend([[["composition"]], WRITE_CALL_SCRIPT])
            )
            assert (
                await fixture.client.post(
                    path + "/interactions",
                    {"client_message_id": "approval", "text": "update configuration"},
                )
            ).status == 202
            pending = []
            for _ in range(4000):
                pending = (await fixture.client.get("/v1/approvals")).json()["approvals"]
                if pending:
                    break
                await asyncio.sleep(0)
            assert len(pending) == 1
            receipt = (await fixture.client.get(path + "/interactions/approval")).json()["receipt"]
            directory = path.rsplit("/", 1)[0]
            (directory_item,) = (await fixture.client.get(directory + "?search=" + sid)).json()[
                "sessions"
            ]
            assert directory_item["execution_status"] == "awaiting_approval"
            if stop:
                queue = (await fixture.client.get(path + "/queue")).json()
                response = await fixture.client.post(
                    path + "/control",
                    {
                        "command_id": "cmd_stop_approval",
                        "action": "stop",
                        "target_agent_run_id": receipt["agent_run_id"],
                        "expected_revision": queue["revision"],
                    },
                )
                assert response.status == 200
            else:
                response = await fixture.client.post(
                    "/v1/approvals/" + pending[0]["approval_id"] + "/resolve",
                    {"command_id": "cmd_accept_approval", "decision": "allow_once"},
                )
                assert response.status == 200, response.body
            await drain(fixture, sid)
            result = (await fixture.client.get(path + "/interactions/approval")).json()["receipt"]
            assert result["run_status"] == ("cancelled" if stop else "stop")
            assert (
                await fixture.on_core(lambda: len(fixture.host.context.approval_waiters._waiters))
                == 0
            )
    finally:
        fixture.close()


@pytest.mark.parametrize("changed_defaults", [False, True])
async def test_core_restart_preserves_input_and_resumes_original_turn(
    tmp_path, monkeypatch, changed_defaults
):
    from fixtures.core_api_client import CoreApiVerificationClient
    from morrow.application.agent_runs.preparation import tool_schema_digest
    from morrow.server.app import create_asgi_app
    from morrow.server.composition import make_context_builder
    from morrow.server.host import CoreHost
    from test_stage8_core_api import SERVE_TOKEN

    fixture, sid, path, _, run_id = await held_fixture(tmp_path)
    frozen = await fixture.on_core(
        lambda: fixture.host.context.journal.get_agent_run(fixture.workspace_id, run_id).snapshot
    )
    assert frozen.main_chat_toolset_version == "workflow-c"
    before = (await fixture.client.get(path + "/snapshot")).json()
    original = (await fixture.client.get(path + "/interactions/first")).json()["receipt"]
    fixture.close()
    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "0" if changed_defaults else "3")
    fixture.bank.on_create = None
    fixture.host = CoreHost(make_context_builder(fixture.app, fixture.identity))
    fixture.host.start()
    fixture.client = CoreApiVerificationClient(
        create_asgi_app(fixture.host, auth_token=SERVE_TOKEN), token=SERVE_TOKEN
    )
    try:
        after = (await fixture.client.get(path + "/snapshot")).json()
        assert after["stream_epoch"] != before["stream_epoch"]
        assert after["queue"]["paused"]
        receipt = (await fixture.client.get(path + "/interactions/first")).json()["receipt"]
        assert receipt["turn_id"] == original["turn_id"]
        assert receipt["run_status"] == "needs_recovery"
        assert not await fixture.on_core(lambda: fixture.host.context.chat.drivers)
        status = await fixture.client.get(path + "/recovery/status")
        assert status.status == 200, status.body
        status_body = status.json()
        assert status_body["display_state"] == "resumable"
        assert status_body["owner"] == "chat"
        assert status_body["opaque_target_kind"] == "agent_run"
        assert status_body["opaque_target"] == run_id
        response = await fixture.client.post(
            path + "/recovery", {"command_id": "cmd_discover", "action": "discover"}
        )
        assert response.status == 200, response.body
        assert response.json()["reports"] == []
        assert response.json()["pending_resume"]
        admissions = []

        def observe_resume():
            from morrow.core.capabilities import PermissionPreset, PermissionProfile

            context = fixture.host.context
            if changed_defaults:
                context.chat.permission_profile = PermissionProfile.from_preset(
                    PermissionPreset.AUTO_SANDBOXED
                )
            orchestrator = context.chat.runtimes[sid].orchestrator
            original_resume = orchestrator.resume_recovery

            async def observed():
                admissions.extend(a.confined for a in context.workspaces.coordinator.active)
                async for event in original_resume():
                    yield event

            orchestrator.resume_recovery = observed

        await fixture.on_core(observe_resume)
        response = await fixture.client.post(
            path + "/recovery",
            {
                "command_id": "cmd_recovery_resume",
                "action": "resume",
                "target_agent_run_id": run_id,
            },
        )
        assert response.status == 200, response.body
        await drain(fixture, sid)
        assert admissions == [False]  # The consumed Run keeps its original host capability.
        final = (await fixture.client.get(path + "/interactions/first")).json()["receipt"]
        assert final["turn_id"] == original["turn_id"]
        assert final["user_record_id"] == original["user_record_id"]
        assert final["run_status"] == "stop", final
        assert final["agent_run_id"] == run_id
        assert {tool_schema_digest(tools) for tools in fixture.bank.providers[-1].stream_tools} == {
            frozen.tool_schema_digest
        }

        def verify():
            journal = fixture.host.context.journal
            assert len(journal.list_session_turns(fixture.workspace_id, sid)) == 1
            assert (
                len(
                    [
                        r
                        for r in journal.load_records(fixture.workspace_id, sid)
                        if r.payload.get("role") == "user"
                    ]
                )
                == 1
            )

        await fixture.on_core(verify)
    finally:
        fixture.close()


@pytest.mark.parametrize("management", [False, True])
async def test_unknown_tool_effect_requires_recovery_decision(tmp_path, management):
    from morrow.core.faults import FaultPoint, OnceFaultInjector
    from test_stage8_core_api import WRITE_CALL_SCRIPT

    fixture = ServerFixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        await fixture.on_core(
            lambda: fixture.bank.scripts.extend([[["composition"]], WRITE_CALL_SCRIPT])
        )
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "effect", "text": "perform update"}
        )
        pending = []
        for _ in range(4000):
            pending = (await fixture.client.get("/v1/approvals")).json()["approvals"]
            if pending:
                break
            await asyncio.sleep(0)
        assert pending

        def inject():
            products = fixture.host.context.chat.runtimes[sid]
            products.persistence.faults = OnceFaultInjector(FaultPoint.HANDLER_AFTER_RETURN)

        await fixture.on_core(inject)
        await fixture.client.post(
            "/v1/approvals/" + pending[0]["approval_id"] + "/resolve",
            {"command_id": "cmd_approve_fault", "decision": "allow_once"},
        )
        await drain(fixture, sid)
        response = await fixture.client.post(
            path + "/recovery", {"command_id": "cmd_discover_fault", "action": "discover"}
        )
        assert response.status == 200, response.body
        report = response.json()["reports"][-1]
        assert any(item["classification"] == "outcome_unknown" for item in report["items"])
        assert all(
            "retry" not in item["allowed_resolutions"]
            for item in report["items"]
            if item["classification"] == "outcome_unknown"
        )
        status = await fixture.client.get(path + "/recovery/status")
        assert status.status == 200, status.body
        status_body = status.json()
        assert status_body["display_state"] == "unknown_side_effect"
        assert status_body["owner"] == "chat"
        assert status_body["decision_required"]
        assert status_body["checks"]
        resume = await fixture.client.post(
            path + "/recovery",
            {
                "command_id": "cmd_unsafe_resume",
                "action": "resolve",
                "report_id": report["report_id"],
                "resolution": "resume",
            },
        )
        assert resume.status in {400, 409}
        abort = await fixture.client.post(
            "/v1/recovery-management" if management else path + "/recovery",
            {
                "command_id": "cmd_abort_fault",
                **({"session_id": sid, "confirmed": True} if management else {"action": "resolve"}),
                "report_id": report["report_id"],
                "resolution": "abort",
            },
        )
        assert abort.status == 200, abort.body
        assert abort.json()["report"]["status"] == "resolved"
        assert (
            len(
                await fixture.on_core(
                    lambda: fixture.host.context.journal.list_session_turns(
                        fixture.workspace_id, sid
                    )
                )
            )
            == 1
        )
    finally:
        fixture.close()


async def test_quarantine_cannot_be_cleared_by_rediscovery_or_ordinary_resolution(tmp_path):
    from morrow.core.domain import SessionHealth
    from morrow.core.faults import FaultPoint, OnceFaultInjector
    from test_stage8_core_api import WRITE_CALL_SCRIPT

    fixture = ServerFixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        await fixture.on_core(
            lambda: fixture.bank.scripts.extend([[["composition"]], WRITE_CALL_SCRIPT])
        )
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "effect", "text": "perform update"}
        )
        pending = []
        for _ in range(4000):
            pending = (await fixture.client.get("/v1/approvals")).json()["approvals"]
            if pending:
                break
            await asyncio.sleep(0)
        assert pending

        def inject():
            products = fixture.host.context.chat.runtimes[sid]
            products.persistence.faults = OnceFaultInjector(FaultPoint.HANDLER_AFTER_RETURN)

        await fixture.on_core(inject)
        await fixture.client.post(
            "/v1/approvals/" + pending[0]["approval_id"] + "/resolve",
            {"command_id": "cmd_approve_fault", "decision": "allow_once"},
        )
        await drain(fixture, sid)

        discovered = await fixture.client.post(
            path + "/recovery", {"command_id": "cmd_discover_1", "action": "discover"}
        )
        assert discovered.status == 200, discovered.body
        report = discovered.json()["reports"][-1]
        report_id = report["report_id"]

        quarantine_body = {
            "command_id": "cmd_quarantine_1",
            "action": "resolve",
            "report_id": report_id,
            "resolution": "quarantine",
        }
        quarantined = await fixture.client.post(path + "/recovery", quarantine_body)
        assert quarantined.status == 200, quarantined.body
        assert quarantined.json()["report"]["status"] == "quarantined"

        replayed = await fixture.client.post(path + "/recovery", quarantine_body)
        assert replayed.status == 200, replayed.body
        assert replayed.json()["disposition"] == "replay"

        conflicting = await fixture.client.post(
            path + "/recovery", {**quarantine_body, "resolution": "abort"}
        )
        assert conflicting.status == 409, conflicting.body

        rediscovered = await fixture.client.post(
            path + "/recovery", {"command_id": "cmd_discover_2", "action": "discover"}
        )
        assert rediscovered.status == 200, rediscovered.body
        reports = rediscovered.json()["reports"]
        assert len(reports) == 1
        assert reports[0]["report_id"] == report_id
        assert reports[0]["status"] == "quarantined"

        idempotent_new_cmd = await fixture.client.post(
            path + "/recovery",
            {**quarantine_body, "command_id": "cmd_quarantine_2"},
        )
        assert idempotent_new_cmd.status == 200, idempotent_new_cmd.body
        assert idempotent_new_cmd.json()["report"]["status"] == "quarantined"

        status = (await fixture.client.get(path + "/recovery/status")).json()
        assert status["display_state"] == "quarantined"
        assert (
            await fixture.on_core(
                lambda: fixture.host.context.journal.get_session(fixture.workspace_id, sid).health
            )
            is SessionHealth.QUARANTINED
        )

        # Simulate a legacy database that already contains both quarantined health and an open report.
        def seed_legacy_open():
            from morrow.core.recovery import RecoveryReport, RecoveryReportStatus

            j = fixture.host.context.journal
            j.put_report(
                fixture.workspace_id,
                RecoveryReport(
                    report_id="rrp_legacy_open",
                    workspace_id=fixture.workspace_id,
                    session_id=sid,
                    turn_id=report["turn_id"],
                    agent_run_id=report["agent_run_id"],
                    status=RecoveryReportStatus.OPEN,
                ),
            )

        await fixture.on_core(seed_legacy_open)
        for idx, resolution in enumerate(("abort", "resume")):
            blocked = await fixture.client.post(
                path + "/recovery",
                {
                    "command_id": f"cmd_blocked_{idx}",
                    "action": "resolve",
                    "report_id": "rrp_legacy_open",
                    "resolution": resolution,
                },
            )
            assert blocked.status == 409, blocked.body
        assert (
            await fixture.on_core(
                lambda: fixture.host.context.journal.get_session(fixture.workspace_id, sid).health
            )
            is SessionHealth.QUARANTINED
        )
        assert (
            await fixture.on_core(
                lambda: len(
                    fixture.host.context.journal.list_session_agent_runs(fixture.workspace_id, sid)
                )
            )
            == 1
        )
        assert (
            await fixture.on_core(
                lambda: len(
                    fixture.host.context.journal.list_recovery_reports(fixture.workspace_id, sid)
                )
            )
            == 2
        )
        assert (await fixture.client.get(path + "/recovery/status")).json()[
            "display_state"
        ] == "quarantined"
    finally:
        fixture.close()

    # Reopen twice and confirm quarantine persists with zero new reports or runs.
    for _ in range(2):
        reopened = ServerFixture(tmp_path)
        try:
            assert (await reopened.client.get(path + "/recovery/status")).json()[
                "display_state"
            ] == "quarantined"
            again = await reopened.client.post(
                path + "/recovery", {"command_id": "cmd_reopen_disc", "action": "discover"}
            )
            assert again.status == 200
            assert (
                await reopened.on_core(
                    lambda fx=reopened: len(
                        fx.host.context.journal.list_recovery_reports(fx.workspace_id, sid)
                    )
                )
                == 2
            )
            assert (
                await reopened.on_core(
                    lambda fx=reopened: (
                        fx.host.context.journal.get_session(fx.workspace_id, sid).health
                    )
                )
                is SessionHealth.QUARANTINED
            )
            assert (
                await reopened.on_core(
                    lambda fx=reopened: len(
                        fx.host.context.journal.list_session_agent_runs(fx.workspace_id, sid)
                    )
                )
                == 1
            )
        finally:
            reopened.close()


async def test_abort_after_unknown_tool_effect_never_suggests_resume(tmp_path):
    from morrow.core.faults import FaultPoint, OnceFaultInjector
    from test_stage8_core_api import WRITE_CALL_SCRIPT

    fixture = ServerFixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        await fixture.on_core(
            lambda: fixture.bank.scripts.extend([[["composition"]], WRITE_CALL_SCRIPT])
        )
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "effect", "text": "perform update"}
        )
        pending = []
        for _ in range(4000):
            pending = (await fixture.client.get("/v1/approvals")).json()["approvals"]
            if pending:
                break
            await asyncio.sleep(0)
        assert pending

        def inject():
            products = fixture.host.context.chat.runtimes[sid]
            products.persistence.faults = OnceFaultInjector(FaultPoint.HANDLER_AFTER_RETURN)

        await fixture.on_core(inject)
        await fixture.client.post(
            "/v1/approvals/" + pending[0]["approval_id"] + "/resolve",
            {"command_id": "cmd_approve_abort", "decision": "allow_once"},
        )
        await drain(fixture, sid)
        discovered = await fixture.client.post(
            path + "/recovery", {"command_id": "cmd_discover_abort", "action": "discover"}
        )
        report = discovered.json()["reports"][-1]
        aborted = await fixture.client.post(
            path + "/recovery",
            {
                "command_id": "cmd_abort_only",
                "action": "resolve",
                "report_id": report["report_id"],
                "resolution": "abort",
            },
        )
        assert aborted.status == 200, aborted.body
        status = (await fixture.client.get(path + "/recovery/status")).json()
        assert status["display_state"] == "idle", status
        assert "resume" not in status["allowed_actions"]
        unsafe_resume = await fixture.client.post(
            path + "/recovery",
            {
                "command_id": "cmd_resume_after_abort",
                "action": "resume",
                "target_agent_run_id": report["agent_run_id"],
            },
        )
        assert unsafe_resume.status == 409, unsafe_resume.body
    finally:
        fixture.close()

    reopened = ServerFixture(tmp_path)
    try:
        status = (await reopened.client.get(path + "/recovery/status")).json()
        assert status["display_state"] == "idle", status
        assert "resume" not in status["allowed_actions"]
    finally:
        reopened.close()


async def test_pause_requires_active_chat_but_replay_survives_suspend(tmp_path):
    fixture, sid, path, cell, run_id = await held_fixture(tmp_path)
    try:
        body = {"session_id": sid, "command_id": "cmd_pause_active"}
        assert (await fixture.client.post(path + "/pause", body)).status == 200
        await drain(fixture, sid)
        replay = await fixture.client.post(path + "/pause", body)
        assert replay.json()["lifecycle"] == "suspended"
        other, idle = await new_session(fixture, "cmd_idle")
        late = await fixture.client.post(
            idle + "/pause", {"session_id": other, "command_id": "cmd_late"}
        )
        assert late.status == 409
        assert (await fixture.client.get(idle + "/snapshot")).json()["execution"]["state"] == "idle"
    finally:
        fixture.close()


@pytest.mark.parametrize("withdraw", [False, True])
async def test_restart_finds_original_run_behind_newer_follow_up(tmp_path, withdraw):
    fixture, sid, path, _, run_id = await held_fixture(tmp_path)
    try:
        response = await fixture.client.post(
            path + "/interactions",
            {
                "client_message_id": "later",
                "intent": "follow_up",
                "text": "later",
                "target_agent_run_id": run_id,
            },
        )
        assert response.status == 202
        if withdraw:
            response = await fixture.client.post(
                path + "/interactions/later/withdraw",
                {"command_id": "cmd_withdraw", "expected_revision": 1},
            )
            assert response.status == 200
        original = (await fixture.client.get(path + "/interactions/first")).json()["receipt"]
    finally:
        fixture.close()

    fixture = ServerFixture(tmp_path)
    try:

        async def snapshot():
            return (await fixture.client.get(path + "/snapshot")).json()

        async def proceed(key, queue):
            return await fixture.client.post(
                path + "/control",
                {
                    "command_id": key,
                    "action": "continue_queue",
                    "expected_revision": queue["revision"],
                },
            )

        status = (await fixture.client.get(path + "/recovery/status")).json()
        assert status["display_state"] == "resumable" and status["opaque_target"] == run_id
        before = await snapshot()
        assert before["execution"]["state"] == "needs_recovery"
        assert "resume" not in before["execution"]["allowed_actions"]
        assert (await proceed("cmd_too_early", before["queue"])).status == 409
        assert (await snapshot())["queue"] == before["queue"]
        resumed = await fixture.client.post(
            path + "/recovery",
            {"command_id": "cmd_resume", "action": "resume", "target_agent_run_id": run_id},
        )
        assert resumed.status == 200, resumed.body
        await drain(fixture, sid)
        first = (await fixture.client.get(path + "/interactions/first")).json()["receipt"]
        assert first["run_status"] == "stop"
        for key in ("turn_id", "agent_run_id", "user_record_id"):
            assert first[key] == original[key]
        queue = (await snapshot())["queue"]
        assert queue["paused"] and len(queue["items"]) == int(not withdraw)
        assert (await proceed("cmd_later", queue)).status == 200
        await drain(fixture, sid)
        later = (await fixture.client.get(path + "/interactions/later")).json()["receipt"]
        assert later["status"] == ("withdrawn" if withdraw else "settled")
        if not withdraw:
            assert later["run_status"] == "stop"
        final = await snapshot()
        assert not final["queue"]["paused"] and not final["queue"]["items"]
        assert [
            i["content"]
            for i in final["timeline"]["items"]
            if i["kind"] in ("user_message", "assistant_message")
        ] == ["first question", "done"] + ([] if withdraw else ["later", "done"])
    finally:
        fixture.close()


@pytest.mark.parametrize("intent", ["follow_up", "steer"])
@pytest.mark.parametrize("failure", ["credential", "endpoint", "sandbox"])
async def test_next_input_owns_preflight_failure(tmp_path, intent, failure):
    fx, sid, path, cell, run = await held_fixture(tmp_path)

    async def receipt(key):
        return (await fx.client.get(path + "/interactions/" + key)).json()["receipt"]

    try:
        settings = {}
        if failure == "sandbox":
            await fx.on_core(
                lambda: setattr(fx.host.context.chat.settings, "sandbox_probe", lambda: True)
            )
            settings = {"permission": "auto-sandboxed"}
        assert (
            await fx.client.post(
                path + "/interactions",
                dict(
                    client_message_id="next",
                    text="next",
                    intent=intent,
                    target_agent_run_id=run,
                    settings=settings,
                ),
            )
        ).status == 202
        svc = fx.app.provider_service
        config = svc.provider("fake-provider")
        ref = config.credential_ref.ref
        saved = fx.app.credentials.get(ref)
        if failure == "credential":
            fx.app.credentials.delete(ref)
        elif failure == "endpoint":
            await fx.on_core(
                lambda: svc.configure_saved("fake-provider", base_url="https://changed.test")
            )
        else:
            await fx.on_core(
                lambda: setattr(fx.host.context.chat.settings, "sandbox_probe", lambda: False)
            )
        await fx.on_core(cell["gate"].set)
        await drain(fx, sid)
        a, b = await receipt("first"), await receipt("next")
        assert a["status"] == "settled" and a["run_status"] == (
            "stop" if intent == "follow_up" else "steered"
        )
        assert b["status"] == "blocked" and b["reason"] == "settings_unavailable"
        assert b["turn_id"] is b["user_record_id"] is b["agent_run_id"] is None
        assert (
            await fx.client.post(
                path + "/interactions/next/withdraw",
                dict(command_id="cmd_withdraw_next", expected_revision=b["revision"]),
            )
        ).status == 200
        if failure == "credential":
            fx.app.credentials.set(ref, saved)
        elif failure == "endpoint":
            await fx.on_core(lambda: svc.configure_saved("fake-provider", base_url=config.base_url))
        else:
            await fx.on_core(
                lambda: setattr(fx.host.context.chat.settings, "sandbox_probe", lambda: True)
            )

        queue = (await fx.client.get(path + "/queue")).json()
        assert (
            await fx.client.post(
                path + "/control",
                dict(
                    command_id="cmd_recover_queue",
                    action="continue_queue",
                    expected_revision=queue["revision"],
                ),
            )
        ).status == 200
        await drain(fx, sid)
        assert (await receipt("first"))["status"] == "settled"
        assert (
            await fx.client.post(path + "/interactions", dict(client_message_id="new", text="new"))
        ).status == 202
        await drain(fx, sid)
        assert (await receipt("new"))["run_status"] == "stop"
        assert await fx.on_core(
            lambda: [
                r.payload["content"]
                for r in fx.host.context.journal.load_records(fx.workspace_id, sid)
                if r.payload.get("role") == "user"
            ]
        ) == ["first question", "new"]
    finally:
        fx.close()
