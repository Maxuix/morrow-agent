"""Explicit input targeting across two interrupted workflow siblings."""

import asyncio

import pytest

from morrow.core.workflows.definitions import WorkflowEdge
from test_stage7_serial_scheduler import BUDGET, chain_node, pair_source
from test_stage8_chat_submission import new_session
from test_stage8_core_api import ServerFixture, publish_pipeline, wait_for_run
from test_workflow_chat_operations import send, tool_call


@pytest.mark.parametrize("target_node_id", ["alpha", "gamma"])
@pytest.mark.parametrize("another_pause", [False, True])
async def test_targeted_resume_delivers_exact_text_to_only_one_parallel_node(
    tmp_path, target_node_id, another_pause
):
    fx = ServerFixture(tmp_path)
    outer = asyncio.get_running_loop()
    entered = asyncio.Event()
    parked_count = 0

    def independent(ref):
        source = pair_source(
            ref,
            binding=False,
            budget=BUDGET.model_copy(update={"max_concurrency": 2}),
        )
        return source.model_copy(
            update={
                "nodes": (*source.nodes, chain_node(ref, "join", "Summarize findings")),
                "edges": tuple(
                    WorkflowEdge(from_node_id=node.node_id, to_node_id="join")
                    for node in source.nodes
                ),
            }
        )

    try:
        revision = await publish_pipeline(fx, make_source=independent)
        sid, path = await new_session(fx)
        original = await send(fx, sid, path, "task", "Audit the checklist. Read-only.")
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [original["user_record_id"]],
                    },
                ),
                ["Review this run"],
            ]
        )
        await send(fx, sid, path, "select", "Use that workflow")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]

        def park_both(index):
            nonlocal parked_count
            provider = fx.bank.providers[index - 1]
            stream = provider.stream

            async def parked(*args, **kwargs):
                nonlocal parked_count
                parked_count += 1
                if parked_count == 2:
                    outer.call_soon_threadsafe(entered.set)
                await asyncio.Event().wait()
                async for event in stream(*args, **kwargs):
                    yield event

            provider.stream = parked

        await fx.on_core(lambda: setattr(fx.bank, "on_create", park_both))
        confirm = await fx.client.post(
            path + "/workflow-operations/" + proposal["command_id"],
            {"choice": "confirm", "expected_revision": proposal["revision"]},
        )
        assert confirm.status == 200, confirm.body
        identity = confirm.json()["operation"]["result_run_id"]
        await asyncio.wait_for(entered.wait(), 5)
        await fx.on_core(lambda: setattr(fx.bank, "on_create", None))
        run = await wait_for_run(fx.client, identity, "running")
        pause = await fx.client.post(
            path + "/workflow-operations",
            {
                "action": "pause",
                "workflow_run_id": identity,
                "expected_row_version": run["run"]["row_version"],
            },
        )
        assert pause.status == 200, pause.body
        paused = await wait_for_run(fx.client, identity, "paused")
        if another_pause:

            def pause_before_siblings_are_readmitted():
                transitions = fx.host.context.runtime.transitions
                transitions.request_resume(identity, command_id="cmd_resume_first")
                transitions.request_pause(identity, command_id="cmd_pause_again")
                assert transitions.complete_drain(identity).status.value == "paused"

            await fx.on_core(pause_before_siblings_are_readmitted)
            paused = await wait_for_run(fx.client, identity, "paused")
        raw = "把输出改成 JSON"
        correction = await send(fx, sid, path, "correction", raw)

        def select_target():
            journal = fx.host.context.journal
            nodes = journal.workflows.list_nodes(fx.workspace_id, identity)
            target = next(node for node in nodes if node.node_id == target_node_id)
            return target.node_run_id, journal.workflows.segments_for_node(
                fx.workspace_id, target.node_run_id
            )[-1].segment_id

        node_id, segment_id = await fx.on_core(select_target)
        body = {
            "action": "resume_with_input",
            "workflow_run_id": identity,
            "expected_row_version": paused["run"]["row_version"],
            "node_run_id": node_id,
            "segment_id": segment_id,
            "source_record_id": correction["user_record_id"],
        }
        resume = await fx.client.post(path + "/workflow-operations", body)
        assert resume.status == 200, resume.body
        await wait_for_run(fx.client, identity, "completed")
        replay = await fx.client.post(path + "/workflow-operations", body)
        assert replay.status == 200 and replay.json() == resume.json(), replay.body

        def verify():
            c = fx.host.context
            for node in c.journal.workflows.list_nodes(fx.workspace_id, identity):
                if node.node_id == "join":
                    continue
                records = c.journal.load_records(fx.workspace_id, node.conversation_session_id)
                texts = [
                    rec.payload.get("content")
                    for rec in records
                    if rec.payload.get("role") == "user"
                ]
                assert texts.count(raw) == int(node.node_id == target_node_id)
                assert texts.count("继续") == int(node.node_id != target_node_id)

        await fx.on_core(verify)
        applied = next(
            item
            for item in (await fx.client.get(path + "/workflow-operations")).json()["operations"]
            if item["action"] == "resume_with_input"
        )
        assert applied["input_delivery"] == "consumed"
    finally:
        fx.close()


@pytest.mark.parametrize(
    "queued_successor,control",
    [(False, None), (True, None), (False, "pause"), (False, "cancel")],
)
async def test_open_node_recovers_from_frozen_provider_without_a_model_catalog(
    tmp_path, queued_successor, control
):
    import sqlite3
    from contextlib import closing

    from test_chat_execution_projection import install_stream_gate
    from test_workflow_chat_operations import workflow_source

    fx = ServerFixture(tmp_path)
    release = None
    try:
        revision = await publish_pipeline(
            fx, make_source=pair_source if queued_successor else workflow_source
        )
        sid, path = await new_session(fx)
        original = await send(fx, sid, path, "task", "Audit the checklist. Read-only.")
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [original["user_record_id"]],
                    },
                ),
                ["Review this run"],
            ]
        )
        await send(fx, sid, path, "start", "Use that workflow")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        install, parked, release = install_stream_gate(fx, expected=1)
        await fx.on_core(install)
        accepted = await fx.client.post(
            path + "/workflow-operations/" + proposal["command_id"],
            {"choice": "confirm", "expected_revision": proposal["revision"]},
        )
        run_id = accepted.json()["operation"]["result_run_id"]
        await parked()

        def open_leaf():
            journal = fx.host.context.journal
            return any(
                node.conversation_session_id
                and journal.has_open_turn_submission(fx.workspace_id, node.conversation_session_id)
                for node in journal.workflows.list_nodes(fx.workspace_id, run_id)
            )

        assert await fx.on_core(open_leaf)
        database = fx.state_root / "store" / "operational.sqlite"
        crash_image = tmp_path / "crash.sqlite"
        # Preserve committed state at the parked request, before graceful
        # shutdown closes its Turn. The reopened image is the crash evidence.
        with (
            closing(sqlite3.connect(database)) as source,
            closing(sqlite3.connect(crash_image)) as snapshot,
        ):
            source.backup(snapshot)
        release()
        fx.host.stop()
        crash_image.replace(database)
        config = fx.app.global_store.load()
        fx.app.global_store.update(
            lambda value: value.model_copy(update={"active_model": None, "providers": {}}),
            expected_revision=config.revision,
        )
        entered = asyncio.Event()
        woke = asyncio.Event()
        if control is not None:

            def park_frozen_provider(_):
                provider = fx.bank.providers[-1]

                async def park(*_args, **_kwargs):
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        woke.set()
                    yield  # Makes this the same async-generator interface as stream().

                provider.stream = park

            fx.bank.on_create = park_frozen_provider

        fx.host.start()
        if control is not None:

            async def wait_for_signal(signal):
                await asyncio.wait_for(signal.wait(), timeout=5)

            await fx.host.execute_preparation(lambda: wait_for_signal(entered))
            run_path = f"/v1/workflow-runs/{run_id}"
            payload = {"command_id": "cmd_control_open_leaf"}
            request_count = sum(len(provider.stream_calls) for provider in fx.bank.providers)
            response = await fx.client.post(f"{run_path}/{control}", payload)
            assert response.status == 200, response.body
            await fx.host.execute_preparation(lambda: wait_for_signal(woke))
            settled = await wait_for_run(
                fx.client, run_id, "paused" if control == "pause" else "cancelled"
            )
            repeated = await fx.client.post(f"{run_path}/{control}", payload)
            assert repeated.json()["receipt"]["disposition"] == "replay"
            assert settled["run"]["workflow_run_id"] == run_id
            assert (
                sum(len(provider.stream_calls) for provider in fx.bank.providers) == request_count
            )
            return
        if queued_successor:

            async def wait_driver():
                await fx.host.context.supervisor.wait_driver(run_id)

            await fx.host.execute_preparation(wait_driver)
            view = (await fx.client.get(path + "/snapshot")).json()["execution"]
            assert view["state"] == "waiting_for_provider"
            run = (await fx.client.get("/v1/workflow-runs/" + run_id)).json()["view"]
            assert {item["node"]["status"] for item in run["nodes"]} == {"completed", "queued"}

            restored = fx.app.global_store.load()
            app_model = config.value.active_model.model_copy(update={"model_id": "m2"})

            def configure():
                fx.app.global_store.update(
                    lambda value: config.value.model_copy(update={"active_model": app_model}),
                    expected_revision=restored.revision,
                )
                fx.host.context.workflow_drivers.reconcile(run_id)
                assert fx.host.context.management.active_model == app_model

            await fx.host.execute_command(configure)
        await wait_for_run(fx.client, run_id, "completed")
    finally:
        if release is not None:
            release()
        fx.close()


@pytest.mark.parametrize("catalog", ["empty", "cannot_construct", "usable"])
async def test_crash_recovers_open_parallel_sibling_without_admitting_other_segments(
    tmp_path, catalog
):
    import sqlite3
    from contextlib import closing

    from morrow.core.agent_runs import AgentDefinitionRef, ProviderCapabilities
    from test_chat_execution_projection import fanout_source, install_stream_gate
    from test_stage7_serial_scheduler import OTHER, agent_source

    fx = ServerFixture(tmp_path)

    def mixed_models(ref):
        management = fx.host.context.management
        management.create_agent_source(
            agent_source(definition_id="alternate", model_selection=OTHER),
            expected_source_revision=management.agent_sources.load(fx.workspace_id).revision,
        )
        version = management.publish_agent(
            "alternate", expected_head_revision=0, command_id="cmd_second_model"
        )
        alternate = AgentDefinitionRef(
            definition_id=version.source.definition_id,
            version_id=version.version_id,
            content_hash=version.content_hash,
        )
        source = fanout_source(ref)
        return source.model_copy(
            update={
                "nodes": tuple(
                    node
                    if node.node_id == "reader_1"
                    else node.model_copy(update={"agent_definition_ref": alternate})
                    for node in source.nodes
                )
            }
        )

    try:
        revision = await publish_pipeline(fx, make_source=mixed_models)
        sid, path = await new_session(fx)
        original = await send(fx, sid, path, "task", "Audit the checklist. Read-only.")
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [original["user_record_id"]],
                    },
                ),
                ["Review both readers."],
            ]
        )
        await send(fx, sid, path, "start", "Use the published workflow")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        install, parked, release = install_stream_gate(fx, expected=2)
        await fx.on_core(install)
        accepted = await fx.client.post(
            path + "/workflow-operations/" + proposal["command_id"],
            {"choice": "confirm", "expected_revision": proposal["revision"]},
        )
        assert accepted.status == 200, accepted.body
        run_id = accepted.json()["operation"]["result_run_id"]
        assert await fx.host.execute_preparation(parked)

        async def join_driver():
            await fx.host.context.supervisor.wait_driver(run_id)

        await fx.host.execute_command(
            lambda: fx.host.context.runtime.transitions.request_pause(
                run_id, command_id="cmd_mixed_pause", reason="user_interrupt"
            )
        )
        await fx.host.execute_preparation(join_driver)
        await wait_for_run(fx.client, run_id, "paused")
        await fx.on_core(release)

        install, parked, release = install_stream_gate(fx, expected=1)

        def admit_one_continuation():
            context = fx.host.context
            scheduler = context.runtime.scheduler
            drive = scheduler._drive_node

            async def park_first(run, revision, definition, node, cap, **options):
                if definition.node_id == "reader_0":
                    await asyncio.Event().wait()
                return await drive(run, revision, definition, node, cap, **options)

            scheduler._drive_node = park_first
            install()
            context.runtime.transitions.request_resume(run_id, command_id="cmd_mixed_resume")
            assert context.workflow_drivers.reconcile(run_id)

        await fx.host.execute_command(admit_one_continuation)
        assert await fx.host.execute_preparation(parked)

        def facts():
            journal = fx.host.context.journal
            return {
                node.node_id: (
                    node.status.value,
                    node.agent_run_id,
                    tuple(
                        item.status
                        for item in journal.workflows.segments_for_node(
                            fx.workspace_id, node.node_run_id
                        )
                    ),
                    bool(
                        node.conversation_session_id
                        and journal.has_open_turn_submission(
                            fx.workspace_id, node.conversation_session_id
                        )
                    ),
                )
                for node in journal.workflows.list_nodes(fx.workspace_id, run_id)
            }

        before = await fx.on_core(facts)
        assert before["reader_0"][2:] == (("interrupted",), False)
        assert before["reader_1"][2:] == (("interrupted", "active"), True)
        database = fx.state_root / "store" / "operational.sqlite"
        crash_image = tmp_path / "mixed-crash.sqlite"
        with (
            closing(sqlite3.connect(database)) as source,
            closing(sqlite3.connect(crash_image)) as snapshot,
        ):
            source.backup(snapshot)

        fx.host.stop()
        crash_image.replace(database)
        fx.bank.on_create = None
        config = fx.app.global_store.load()
        if catalog == "empty":
            updates = {"active_model": None, "providers": {}}
        elif catalog == "cannot_construct":

            def unavailable(*_):
                raise ValueError("Current Provider cannot be constructed")

            fx.app.registry.register(
                "catalog-adapter",
                unavailable,
                capabilities=ProviderCapabilities(
                    tool_protocol="openai_function", multiple_tool_calls=True
                ),
            )
            updates = {
                "providers": {
                    key: provider.model_copy(update={"adapter": "catalog-adapter"})
                    for key, provider in config.value.providers.items()
                },
            }
        else:
            updates = {
                "active_model": config.value.active_model.model_copy(update={"model_id": "m2"})
            }
        fx.app.global_store.update(
            lambda value: value.model_copy(update=updates), expected_revision=config.revision
        )

        def calls():
            return sum(len(provider.stream_calls) for provider in fx.bank.providers)

        calls_before = calls()
        fx.host.start()
        await fx.host.execute_preparation(join_driver)
        settled = await fx.on_core(facts)
        assert settled["reader_1"][0:2] == ("completed", before["reader_1"][1])
        assert settled["reader_1"][2] == ("interrupted", "completed")

        if catalog != "usable":
            assert settled["reader_0"] == before["reader_0"]
            assert settled["summary"] == before["summary"]
            assert calls() - calls_before == 1
            view = (await fx.client.get(path + "/snapshot")).json()["execution"]
            assert view["state"] == "waiting_for_provider"
            for _ in range(2):
                assert not await fx.host.execute_command(
                    lambda: fx.host.context.workflow_drivers.reconcile(run_id)
                )
            again = await fx.on_core(facts)
            assert again == settled
            assert calls() - calls_before == 1

            def restore():
                updated = fx.app.global_store.load()
                fx.app.global_store.update(
                    lambda _: config.value, expected_revision=updated.revision
                )
                assert fx.host.context.workflow_drivers.reconcile(run_id)
                assert not fx.host.context.workflow_drivers.reconcile(run_id)

            await fx.host.execute_command(restore)
        else:

            def verify_complete_wiring():
                context = fx.host.context
                coordinator = context.runtime.replan
                assert coordinator.planning is context.chat.planning
                assert coordinator.changes is context.chat.changes
                assert coordinator._on_applied is not None

            await fx.on_core(verify_complete_wiring)

        await wait_for_run(fx.client, run_id, "completed")
        after = await fx.on_core(facts)
        assert after["reader_0"][2] == ("interrupted", "completed")
        assert after["reader_1"] == settled["reader_1"]
        assert after["summary"][2] == ("completed",)
        assert calls() - calls_before == 3

        def segment_models():
            journal = fx.host.context.journal
            return {
                node.node_id: tuple(
                    journal.get_agent_run(
                        fx.workspace_id, item.agent_run_id
                    ).snapshot.provider_runtime.model.model_id
                    for item in journal.workflows.segments_for_node(
                        fx.workspace_id, node.node_run_id
                    )
                )
                for node in journal.workflows.list_nodes(fx.workspace_id, run_id)
            }

        assert await fx.on_core(segment_models) == {
            "reader_0": ("m2", "m2"),
            "reader_1": ("m1", "m1"),
            "summary": ("m2",),
        }
    finally:
        fx.close()


@pytest.mark.parametrize("catalog", ["empty", "cannot_construct", "usable"])
async def test_queued_workflow_controls_after_restart(tmp_path, catalog):
    from morrow.core.agent_runs import ProviderCapabilities
    from test_stage8_core_api import create_session_and_task, start_run

    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(fx)
        session_id, task_id, task_version = await create_session_and_task(fx.client)
        await fx.on_core(
            lambda: setattr(fx.host.context.workflow_drivers, "reconcile", lambda *_: False)
        )
        started = await start_run(
            fx.client, revision.workflow_revision_id, session_id, task_id, task_version
        )
        assert started.status == 200, started.body
        run_id = started.json()["result"]["run"]["workflow_run_id"]
        path = f"/v1/workflow-runs/{run_id}"
        # Pause queued work before a usable catalog can resume it on startup.
        if catalog == "usable":
            assert (
                await fx.client.post(path + "/pause", {"command_id": "cmd_pause"})
            ).status == 200
        fx.host.stop()

        config = fx.app.global_store.load()
        if catalog == "empty":
            updates = {"active_model": None, "providers": {}}
        elif catalog == "cannot_construct":

            def fail(*_):
                raise ValueError("Provider unavailable")

            fx.app.registry.register("failed-adapter", fail, capabilities=ProviderCapabilities())
            updates = {
                "providers": {
                    key: value.model_copy(update={"adapter": "failed-adapter"})
                    for key, value in config.value.providers.items()
                }
            }
        else:
            updates = {}
        if updates:
            fx.app.global_store.update(
                lambda value: value.model_copy(update=updates), expected_revision=config.revision
            )
        fx.host.start()

        assert (await fx.client.get(path)).status == 200
        tools = await fx.client.get("/v1/catalog/tools")
        assert tools.status == 200 and "read" in {tool["name"] for tool in tools.json()["tools"]}
        for endpoint in ("/v1/workflow-drafts", "/v1/orchestration-policies"):
            result = await fx.client.get(endpoint)
            assert result.status == 200, result.body
        eligibility = await fx.client.get(path + "/recovery-eligibility")
        pause = await fx.client.post(path + "/pause", {"command_id": "cmd_pause"})
        replay = await fx.client.post(path + "/pause", {"command_id": "cmd_pause"})
        cancel = await fx.client.post(path + "/cancel", {"command_id": "cmd_cancel"})
        assert [response.status for response in (eligibility, pause, replay, cancel)] == [
            404,
            200,
            200,
            200,
        ]
        assert replay.json()["receipt"]["disposition"] == "replay"
        finished = await wait_for_run(fx.client, run_id, "cancelled")
        assert all(item["node"]["agent_run_id"] is None for item in finished["nodes"])
        assert sum(len(provider.stream_calls) for provider in fx.bank.providers) == 0
    finally:
        fx.close()


async def test_restart_settles_committed_leaf_reply_without_credentials(tmp_path, monkeypatch):
    from morrow.core.faults import FaultPoint, InjectedFault
    from morrow.core.models import FinishReason
    from morrow.runtime.durable_log import restore_conversation_log
    from morrow.runtime.session import Session
    from test_workflow_chat_operations import workflow_source

    fx = ServerFixture(tmp_path)
    finish_turn = Session.finish_turn
    interrupted = False

    def stop_after_final(session, reason, **kwargs):
        nonlocal interrupted
        if (
            not interrupted
            and reason is FinishReason.STOP
            and session.durable_runtime.workflow_leaf is not None
        ):
            interrupted = True
            raise InjectedFault(FaultPoint.TURN_BEFORE_TERMINAL_COMMIT)
        return finish_turn(session, reason, **kwargs)

    monkeypatch.setattr(Session, "finish_turn", stop_after_final)
    try:
        revision = await publish_pipeline(fx, make_source=workflow_source)
        sid, path = await new_session(fx)
        original = await send(fx, sid, path, "task", "Audit the checklist. Read-only.")
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [original["user_record_id"]],
                    },
                ),
                ["Review the run"],
            ]
        )
        await send(fx, sid, path, "start", "Use that workflow")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        fx.bank.scripts.append(["committed leaf reply"])
        accepted = await fx.client.post(
            path + "/workflow-operations/" + proposal["command_id"],
            {"choice": "confirm", "expected_revision": proposal["revision"]},
        )
        assert accepted.status == 200, accepted.body
        run_id = accepted.json()["operation"]["result_run_id"]

        async def join_driver():
            await fx.host.context.supervisor.wait_driver(run_id)

        def facts():
            journal = fx.host.context.journal
            (node,) = journal.workflows.list_nodes(fx.workspace_id, run_id)
            log = restore_conversation_log(journal, fx.workspace_id, node.conversation_session_id)
            (turn,) = log.snapshot().public_turns()
            assert turn.final_assistant.message.content == "committed leaf reply"
            return node.node_run_id, node.agent_run_id, turn.is_closed

        await fx.host.execute_preparation(join_driver)
        assert interrupted
        before = await fx.on_core(facts)
        assert not before[-1]
        fx.host.stop()
        fx.app.credentials.delete("provider:fake-provider:test")
        provider_count = len(fx.bank.providers)
        request_count = sum(len(provider.stream_calls) for provider in fx.bank.providers)
        fx.host.start()
        await fx.host.execute_preparation(join_driver)
        assert await fx.on_core(facts) == (*before[:-1], True)
        await wait_for_run(fx.client, run_id, "completed")

        def verify_terminal_metrics():
            journal = fx.host.context.journal
            metrics = journal.get_agent_run_terminal_metrics(fx.workspace_id, before[1])
            assert metrics is not None
            assert metrics.finish_reason is FinishReason.STOP
            assert metrics.model_attempts == 1

        await fx.on_core(verify_terminal_metrics)
        assert len(fx.bank.providers) == provider_count
        assert sum(len(provider.stream_calls) for provider in fx.bank.providers) == request_count
    finally:
        fx.close()
