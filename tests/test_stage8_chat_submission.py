"""Real Session writer admission and structured interaction contracts."""

import pytest
from pydantic import ValidationError

from morrow.application.interactions import InteractionService
from morrow.core.interactions import InteractionRequest
from test_stage8_core_api import ServerFixture


@pytest.mark.parametrize(
    "extra",
    [
        {"settings": {"temperature": 1}},
        {"attachments": [{"attachment_id": "a"}]},
        {"intent": "explicit_workflow"},
        {"intent": "steer"},
        {"target_agent_run_id": "arun_other"},
        {"secret_field": "never echoed"},
    ],
)
def test_unsupported_or_invalid_input_rejected(extra):
    with pytest.raises(ValidationError):
        InteractionRequest(client_message_id="client.1", text="hello", **extra)


async def test_external_first_key_uses_original_turn_writer(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:

        async def journey():
            products = fixture.host.context.products
            key = "client.first"
            first = await products.orchestrator.dispatch("hello", client_message_id=key)
            assert any(e.type == "turn.completed" for e in first.events)
            sid = products.session.session_id
            journal = products.api.journal
            receipt = journal.get_receipt(fixture.workspace_id, sid, key)
            assert receipt.turn_id
            assert journal.get_turn(fixture.workspace_id, receipt.turn_id).client_message_id == key
            before = journal.load_records(fixture.workspace_id, sid)
            async for _ in InteractionService.stream(
                products.orchestrator, InteractionRequest(text="hello", client_message_id=key)
            ):
                pass
            assert journal.load_records(fixture.workspace_id, sid) == before
            assert len(journal.list_session_turns(fixture.workspace_id, sid)) == 1

        await fixture.host.execute_preparation(journey)
    finally:
        fixture.close()


async def new_session(fixture, key="cmd_create"):
    root = f"/v1/workspaces/{fixture.workspace_id}/sessions"
    result = await fixture.client.post(root, {"command_id": key})
    assert result.status == 200, result.body
    sid = result.json()["result"]["session"]["session_id"]
    return sid, root + "/" + sid


async def drain(fixture, sid):
    async def wait():
        import asyncio

        task = fixture.host.context.chat.drivers.get(sid)
        if task:
            await asyncio.shield(task)

    await fixture.host.execute_preparation(wait)


async def test_admission_error_distinguishes_preflight_rejection_from_key_conflict(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        sid, path = await new_session(fixture, "cmd_chat_session_draft_test")
        body = {"client_message_id": "client.original", "text": "first question"}
        rejected = await fixture.client.post(
            path + "/interactions",
            {**body, "settings": {"model": {"provider_id": "missing", "model_id": "missing"}}},
        )
        assert rejected.json()["error"]["admission"] == "rejected"
        missing = await fixture.client.get(path + "/interactions/client.original")
        assert missing.status == 404
        assert "admission" not in missing.json()["error"]

        accepted = await fixture.client.post(path + "/interactions", body)
        assert accepted.status == 202
        conflict = await fixture.client.post(path + "/interactions", {**body, "text": "different"})
        assert conflict.status == 409
        assert "admission" not in conflict.json()["error"]
        await drain(fixture, sid)
    finally:
        fixture.close()


async def test_abandoning_unadmitted_id_fences_late_delivery_but_preserves_winning_receipt(
    tmp_path,
):
    fixture = ServerFixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        interactions = path + "/interactions"
        first = {"client_message_id": "client.first", "text": "old request"}
        malformed = await fixture.client.post(interactions, {**first, "intent": "unsupported"})
        assert malformed.status == 400
        assert malformed.json()["error"]["admission"] == "rejected"
        first_url = interactions + "/client.first"
        assert (await fixture.client.get(first_url)).status == 404
        assert (await fixture.client.post(first_url + "/discard", {})).json() == {"receipt": None}
        assert (await fixture.client.post(interactions, first)).status == 409
        assert (await fixture.client.get(first_url)).status == 404

        second = {"client_message_id": "client.second", "text": "edited request"}
        accepted = await fixture.client.post(interactions, second)
        receipt = accepted.json()["receipt"]
        assert accepted.status == 202
        winner = await fixture.client.post(interactions + "/client.second/discard", {})
        assert winner.json()["receipt"]["interaction_id"] == receipt["interaction_id"]
        await drain(fixture, sid)
        assert (
            await fixture.on_core(
                lambda: len(
                    fixture.host.context.journal.list_session_turns(fixture.workspace_id, sid)
                )
            )
            == 1
        )
    finally:
        fixture.close()


async def test_durable_api_two_rounds_and_idempotent_replay(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        body = {"client_message_id": "client.1", "text": "first question"}
        sent = await fixture.client.post(path + "/interactions", body)
        assert sent.status == 202, sent.body
        assert sent.json()["receipt"]["status"] == "queued"
        await drain(fixture, sid)
        receipt = (await fixture.client.get(path + "/interactions/client.1")).json()["receipt"]
        assert receipt["status"] == "settled", receipt
        assert receipt["turn_id"] and receipt["agent_run_id"] and receipt["user_record_id"]
        replay = (await fixture.client.post(path + "/interactions", body)).json()["receipt"]
        assert replay["interaction_id"] == receipt["interaction_id"]
        assert replay["disposition"] == "replay"
        assert (
            await fixture.client.post(path + "/interactions", {**body, "text": "other"})
        ).status == 409
        assert (
            await fixture.client.post(
                path + "/interactions", {"client_message_id": "client.2", "text": "follow question"}
            )
        ).status == 202
        await drain(fixture, sid)

        def verify():
            journal = fixture.host.context.journal
            records = journal.load_records(fixture.workspace_id, sid)
            users = [r.payload["content"] for r in records if r.payload.get("role") == "user"]
            assert users == ["first question", "follow question"]
            assert len(journal.list_session_turns(fixture.workspace_id, sid)) == 2
            requests = [request for p in fixture.bank.providers for request in p.stream_calls]
            assert len(requests) == 2
            assert "first question" in str(requests[-1])

        await fixture.on_core(verify)
    finally:
        fixture.close()


async def test_queued_admission_has_no_turn_and_preserves_bound_model(tmp_path):
    import asyncio

    from morrow.core.models import ModelRef

    fixture = ServerFixture(tmp_path)
    gate = fixture.host.context.supervisor.execution_lock
    try:
        sid, path = await new_session(fixture)

        async def hold():
            entered = asyncio.Event()
            release = asyncio.Event()

            async def run():
                async with gate:
                    entered.set()
                    await release.wait()

            task = asyncio.create_task(run())
            await entered.wait()
            return release, task

        release, holder = await fixture.host.execute_preparation(hold)
        body = {"client_message_id": "queued.1", "text": "bound question"}
        a, b = await asyncio.gather(
            fixture.client.post(path + "/interactions", body),
            fixture.client.post(path + "/interactions", body),
        )
        assert a.status == b.status == 202
        assert a.json()["receipt"]["interaction_id"] == b.json()["receipt"]["interaction_id"]
        assert a.json()["receipt"]["turn_id"] is None

        def change_default():
            assert not fixture.host.context.journal.load_records(fixture.workspace_id, sid)
            current = fixture.app.global_store.load()
            fixture.app.global_store.update(
                lambda config: config.model_copy(
                    update={"active_model": ModelRef(provider_id="fake-provider", model_id="m2")}
                ),
                expected_revision=current.revision,
            )
            release.set()

        await fixture.on_core(change_default)
        await drain(fixture, sid)
        receipt = (await fixture.client.get(path + "/interactions/queued.1")).json()["receipt"]
        assert receipt["status"] == "settled"
        run = await fixture.on_core(
            lambda: fixture.host.context.journal.get_agent_run(
                fixture.workspace_id, receipt["agent_run_id"]
            )
        )
        assert run.snapshot.model.model_id == "m1"
    finally:
        if "release" in locals():
            await fixture.on_core(release.set)
        fixture.close()


async def test_withdraw_while_driver_waits_skips_head_without_pausing(tmp_path):
    import asyncio

    from test_stage7_serial_scheduler import wait_for

    fixture = ServerFixture(tmp_path)
    gate = fixture.host.context.chat.execution_lock
    sid, path = await new_session(fixture)
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()

    async def block():
        release = asyncio.Event()

        async def hold():
            async with gate:
                loop.call_soon_threadsafe(entered.set)
                await release.wait()

        return release, asyncio.create_task(hold())

    release, holder = await fixture.host.execute_preparation(block)
    try:
        await entered.wait()
        for key in ("first", "second"):
            response = await fixture.client.post(
                path + "/interactions", {"client_message_id": key, "text": key}
            )
            assert response.status == 202
        await fixture.host.execute_preparation(
            lambda: wait_for(lambda: bool(gate.coordinator.waiting))
        )
        withdrawn = await fixture.client.post(
            path + "/interactions/first/withdraw",
            {"command_id": "cmd_withdraw", "expected_revision": 1},
        )
        assert withdrawn.status == 200
        assert not (await fixture.client.get(path + "/timeline")).json()["items"]
        await fixture.on_core(release.set)
        await drain(fixture, sid)
        first = (await fixture.client.get(path + "/interactions/first")).json()["receipt"]
        assert first["status"] == "withdrawn" and first["turn_id"] is None
        assert not (await fixture.client.get(path + "/queue")).json()["paused"]
        items = (await fixture.client.get(path + "/timeline")).json()["items"]
        assert [i["content"] for i in items if i["kind"] == "user_message"] == ["second"]
    finally:
        await fixture.on_core(release.set)
        fixture.close()
