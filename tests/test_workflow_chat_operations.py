"""Real /interactions, explicit confirmations and the isolated scheduler."""

import asyncio
import json

import pytest

from fixtures.workflow_chat import send as send
from fixtures.workflow_chat import tool_call as tool_call
from morrow.adapters.state.operational import OperationalStore
from morrow.application.doctor import OperationalDoctor
from morrow.core.agent_definitions import ToolRequirement
from morrow.core.models import AssistantMessage, FunctionToolCall
from test_stage7_isolated_workflow_slice import workflow_source
from test_stage8_chat_submission import new_session
from test_stage8_core_api import (
    WRITE_CALL_SCRIPT,
    ServerFixture,
    agent_source,
    publish_pipeline,
    wait_for_run,
    write_pair_source,
)


@pytest.fixture(autouse=True)
def current_workflow_tools(monkeypatch):
    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")


async def test_workflow_binding_distinguishes_invalid_input_from_internal_failure():
    from types import SimpleNamespace

    from morrow.application.workflows.tool_binding import extend_workflow_tools
    from morrow.core.application import ApplicationError, ApplicationErrorCode
    from morrow.core.execution import StaleRowVersionError
    from morrow.core.models import ProviderToolSupport, RunPolicy
    from morrow.core.store import StorageError, StorageErrorCode
    from morrow.runtime.tools import ToolErrorCode, ToolExecutionError, ToolExecutor, ToolRegistry

    support = ProviderToolSupport(tool_protocol="openai_function", multiple_tool_calls=True)
    executor = ToolExecutor(ToolRegistry().snapshot(), RunPolicy(provider_tool_support=support))
    context = SimpleNamespace(run=SimpleNamespace(session_id="ses_test"))

    async def invoke(error):
        def inspect(*args, **kwargs):
            raise error

        extended = extend_workflow_tools(executor, lambda: SimpleNamespace(inspect=inspect))
        handler = extended.tool_set.tools["workflow_inspect"].context_handler
        return await handler(None, context)

    for error in (
        ApplicationError(ApplicationErrorCode.INVALID, "Invalid request"),
        StaleRowVersionError("stale"),
    ):
        with pytest.raises(ToolExecutionError) as rejected:
            await invoke(error)
        assert rejected.value.code is ToolErrorCode.INVALID_ARGUMENTS

    for error in (
        ApplicationError(ApplicationErrorCode.NEEDS_RECOVERY, "Needs recovery"),
        StorageError(StorageErrorCode.UNAVAILABLE, "Store unavailable"),
    ):
        with pytest.raises(type(error)) as failure:
            await invoke(error)
        assert failure.value is error


async def isolated_approval_snapshot(fx):
    from morrow.core.agent_definitions import ToolRequirement
    from test_stage8_chat_permissions import pending_approval

    revision = await publish_pipeline(
        fx,
        agent=agent_source(
            access_mode_ceiling="write",
            tool_requirements=(
                ToolRequirement(name="update_configuration", requirement="required"),
            ),
        ),
        make_source=write_pair_source,
    )
    sid, path = await new_session(fx)
    source = await send(fx, sid, path, "goal", "Update the workspace profile summary.")
    fx.bank.scripts.append(
        [
            tool_call(
                "workflow_start",
                selection={
                    "workflow_revision_id": revision.workflow_revision_id,
                    "source_record_ids": [source["user_record_id"]],
                },
            ),
            ["Review the update."],
        ]
    )
    await send(fx, sid, path, "start", "Use that workflow.")
    (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
    assert proposal["access_mode"] == "write"
    fx.bank.scripts.extend([WRITE_CALL_SCRIPT, ["Other node finished."]])
    started = await fx.client.post(
        path + "/workflow-operations/" + proposal["command_id"],
        {"choice": "confirm", "expected_revision": proposal["revision"]},
    )
    assert started.status == 200, started.body
    approval = await pending_approval(fx)
    snapshot = (await fx.client.get("/v1/snapshot")).json()
    chat = (await fx.client.get(path + "/snapshot")).json()
    return path, sid, approval, snapshot, chat


@pytest.mark.parametrize("mode, approved", [(None, True), ("3", False)])
async def test_isolated_workflow_approval_projects_to_origin(tmp_path, monkeypatch, mode, approved):
    if mode is None:
        monkeypatch.delenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS")
    else:
        monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", mode)
    fx = ServerFixture(tmp_path)
    try:
        path, sid, approval, snapshot, chat = await isolated_approval_snapshot(fx)
        (run,) = snapshot["workflow_runs"]
        assert run["workflow_run_id"] == approval["workflow_run_id"]
        assert run["origin_session_id"] == approval["origin_session_id"] == sid
        assert run["root_session_id"] != sid
        assert approval["session_id"] not in {sid, run["root_session_id"]}
        assert approval in snapshot["pending_approvals"]
        directory = path.rsplit("/", 1)[0]
        result = (await fx.client.get(directory + "?search=" + sid)).json()
        (origin,) = result["sessions"]
        assert origin["session_id"] == sid
        assert origin["execution_status"] == "awaiting_approval"
        all_sessions = (await fx.client.get(directory + "?include_execution=true")).json()
        by_id = {item["session_id"]: item for item in all_sessions["sessions"]}
        for owner in (run["root_session_id"], approval["session_id"]):
            assert by_id[owner]["execution_status"] == "awaiting_approval"
        assert chat["session"]["current_task_run_id"] != run["root_task_run_id"]
        details = (await fx.client.get(f"/v1/workflow-runs/{run['workflow_run_id']}")).json()[
            "view"
        ]
        assert details["run"]["origin_session_id"] == sid
        resolved = await fx.client.post(
            f"/v1/approvals/{approval['approval_id']}/resolve",
            {"decision": "allow_once" if approved else "deny"},
        )
        assert resolved.status == 200, resolved.body
        settled = resolved.json()["result"]["approval"]
        assert settled["session_id"] == approval["session_id"]
        assert settled["origin_session_id"] == sid
        assert settled["resolution"] == ("approved" if approved else "denied")
        await wait_for_run(fx.client, run["workflow_run_id"], "completed")
        assert (await fx.client.get("/v1/approvals")).json()["approvals"] == []
        snapshot = (await fx.client.get(path + "/snapshot")).json()
        (target,) = [
            row
            for row in snapshot["acceptance_tasks"]
            if row["task"]["task_run_id"] == run["root_task_run_id"]
        ]
        assert target["workflow_run_id"] == run["workflow_run_id"]
        unrelated, unrelated_path = await new_session(fx, "cmd_unrelated")
        assert unrelated != sid
        assert (await fx.client.get(unrelated_path + "/snapshot")).json()["acceptance_tasks"] == []
        task = target["task"]
        operation = "accept" if approved else "resume"
        endpoint = f"/v1/tasks/{task['task_run_id']}/{operation}"
        body = {"expected_row_version": task["row_version"], "command_id": "cmd_acceptance_target"}
        assert (await fx.client.post(endpoint, {**body, "expected_row_version": 1})).status == 409
        result = await fx.client.post(endpoint, body)
        assert result.status == 200, result.body
        refreshed = (await fx.client.get(path + "/snapshot")).json()
        assert refreshed["sequence"] > snapshot["sequence"]
        assert all(
            row["task"]["task_run_id"] != task["task_run_id"]
            for row in refreshed["acceptance_tasks"]
        )
        assert (await fx.client.post(endpoint, body)).json()["receipt"]["disposition"] == "replay"
        assert result.json()["result"]["task"]["status"] == ("accepted" if approved else "open")
        if not approved:
            (returned,) = refreshed["returned_workflow_tasks"]
            assert returned["task"]["task_run_id"] == task["task_run_id"]
            assert returned["workflow_run_id"] == run["workflow_run_id"]
            fx.host.stop()
            fx.host.start()
            reloaded = (await fx.client.get(path + "/snapshot")).json()
            assert reloaded["returned_workflow_tasks"] == [returned]
            cancel = f"/v1/tasks/{task['task_run_id']}/cancel"
            cancel_body = {
                "expected_row_version": returned["task"]["row_version"],
                "command_id": "cmd_close_returned",
            }
            response = await fx.client.post(cancel, cancel_body)
            assert response.status == 200, response.body
            assert response.json()["result"]["task"]["status"] == "cancelled"
            assert (await fx.client.post(cancel, cancel_body)).json()["receipt"][
                "disposition"
            ] == "replay"
            assert not (await fx.client.get(path + "/snapshot")).json()["returned_workflow_tasks"]

        if approved:
            view = (
                await fx.client.get(path + f"/task-artifacts?task_run_id={task['task_run_id']}")
            ).json()
            accepted = next(row for row in view["outcomes"] if row["trigger"] == "acceptance")
            assert any(
                ref["kind"] == "workflow_run" and ref["reference_id"] == run["workflow_run_id"]
                for ref in accepted["evidence_refs"]
            )
    finally:
        fx.close()


async def test_two_turn_start_with_explicit_replay_and_execution_ownership(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(
            fx,
            make_source=workflow_source,
            agent=agent_source(
                tool_requirements=(ToolRequirement(name="read", requirement="required"),)
            ),
        )
        sid, path = await new_session(fx)
        objective = "核对迁移清单，只读，输出差异"
        source = await send(fx, sid, path, "goal", objective)
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [source["user_record_id"]],
                    },
                ),
                ["Review the pending workflow"],
            ]
        )
        await send(fx, sid, path, "start", "就用刚才选的两步工作流")

        operations = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        assert len(operations) == 1, [provider.stream_calls for provider in fx.bank.providers]
        proposal = operations[0]
        assert proposal["state"] == "pending"
        assert proposal["task"]["objective"] == objective
        assert proposal["access_mode"] == "read"
        assert not await fx.on_core(
            lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
        )
        await send(fx, sid, path, "question", "What will this do?")
        (fx.workspace_dir / "findings.txt").write_text("verified findings\n")
        fx.bank.scripts.append(
            [
                tool_call(
                    "submit_node_result", deliverables={"result": [{"path": "findings.txt"}]}
                ),
                ["The full leaf answer."],
            ]
        )
        endpoint = path + "/workflow-operations/" + proposal["command_id"]
        decision = {"choice": "confirm", "expected_revision": proposal["revision"]}
        first, duplicate = await asyncio.gather(
            fx.client.post(endpoint, decision), fx.client.post(endpoint, decision)
        )
        assert first.status == duplicate.status == 200, (first.body, duplicate.body)
        result = first.json()["operation"]
        assert result == duplicate.json()["operation"], (first.body, duplicate.body)
        assert result["state"] == "applied", first.body
        run_id = result["result_run_id"]
        projected = await fx.client.post(endpoint + "?include_run=1", decision)
        assert projected.json()["operation"]["run"]["workflow_run_id"] == run_id
        assert (await fx.client.post(endpoint, {**decision, "choice": "reject"})).status == 409

        async def wait():
            await fx.host.context.supervisor.wait_driver(run_id)

        await fx.host.execute_preparation(wait)

        def verify():
            c = fx.host.context
            (run,) = c.journal.workflows.list_runs(fx.workspace_id)
            root = c.journal.get_task_run(fx.workspace_id, run.root_task_run_id)
            assert run.origin_session_id == sid
            assert root.session_id != sid
            node = c.journal.workflows.list_nodes(fx.workspace_id, run_id)[0]
            node_turns = c.journal.load_records(fx.workspace_id, node.conversation_session_id)
            assert any(objective in row.payload.get("content", "") for row in node_turns)
            assert (
                c.journal.get_session(fx.workspace_id, sid).current_task_run_id != root.task_run_id
            )
            assert c.journal.workflows.execution_origin(fx.workspace_id, root.session_id) == sid
            assert c.journal._read_one("SELECT 1 FROM approvals LIMIT 1", ()) is None
            snapshot = c.journal.get_agent_run(fx.workspace_id, source["agent_run_id"]).snapshot
            assert snapshot.main_chat_toolset_version == "workflow-c"
            return root.session_id

        execution_sid = await fx.on_core(verify)
        plan = (await fx.client.get(path + "/task-plan")).json()
        assert plan["run"] is None
        assert plan["control"]["repair_available"] is False
        sessions = path.rsplit("/", 1)[0]
        visible = (await fx.client.get(sessions)).json()["sessions"]
        assert execution_sid not in {row["session_id"] for row in visible}
        all_sessions = (await fx.client.get(sessions + "?include_execution=true")).json()[
            "sessions"
        ]
        assert execution_sid in {row["session_id"] for row in all_sessions}
        redirected = await fx.client.post(
            sessions + f"/{execution_sid}/interactions",
            {"client_message_id": "wrong-session", "text": "another task"},
        )
        assert redirected.status == 409 and sid in str(redirected.body)
        page = (await fx.client.get(path + "/timeline")).json()
        cards = [item["result"] for item in page["items"] if item.get("result")]
        outcome = next(item for item in cards if item["workflow_run_id"] == run_id)
        assert outcome["task_run_id"]
        assert outcome["body"]["text"] == "The full leaf answer."
        assert outcome["body"]["content_complete"] is True
        [delivery] = outcome["files"]
        artifact_id = delivery["artifact_id"]
        read_url = f"/artifacts/{artifact_id}/content"
        assert (await fx.client.get(path + read_url)).json()["content"] == "verified findings\n"
        artifact_panel = await fx.client.get(path + f"/task-artifacts?workflow_run_id={run_id}")
        assert artifact_panel.status == 200, artifact_panel.body
        origin = next(row for row in visible if row["session_id"] == sid)
        assert artifact_panel.json()["title"] == origin["metadata"]["title"]
        default_view = (await fx.client.get(path + "/task-artifacts")).json()
        assert default_view["workflow_run_id"] == run_id
        assert default_view["task_run_id"] == outcome["task_run_id"]
        assert (
            await fx.client.get(path + f"/task-artifacts?task_run_id={outcome['task_run_id']}")
        ).status == 200
        execution_path = sessions + "/" + execution_sid
        (execution_row,) = [row for row in all_sessions if row["session_id"] == execution_sid]
        rejected = await fx.client.post(
            execution_path + "/archive",
            {"expected_updated_at": execution_row["updated_at"]},
        )
        assert rejected.status == 400, rejected.body
        _, unrelated = await new_session(fx, "cmd_unrelated")
        forbidden = await fx.client.get(unrelated + f"/task-artifacts?workflow_run_id={run_id}")
        assert forbidden.status == 404
        assert (await fx.client.get(unrelated + read_url)).status == 404
        fx.bank.scripts.append(
            [
                tool_call("read_artifact", artifact_id=artifact_id),
                ["The registered file was readable."],
            ]
        )
        artifact_turn = await send(fx, sid, path, "read-delivery", "Read the delivered file")

        def verify_tool_read():
            c = fx.host.context
            (execution,) = c.journal.list_executions(
                fx.workspace_id, agent_run_id=artifact_turn["agent_run_id"]
            )
            assert execution.disposition.value == "succeeded"

        await fx.on_core(verify_tool_read)
        download = await fx.client.get(
            path + f"/task-artifacts/{artifact_id}/download?workflow_run_id={run_id}"
        )
        assert download.body == b"verified findings\n"

        accepted = await fx.client.post(
            f"/v1/tasks/{outcome['task_run_id']}/accept", {"command_id": "cmd_accept_result"}
        )
        assert accepted.status == 200, accepted.body
        page = (await fx.client.get(path + "/timeline")).json()
        result = next(
            row["result"]
            for row in page["items"]
            if row.get("result") and row["result"]["trigger"] == "acceptance"
        )
        assert result["workflow_run_id"] == run_id
        assert result["body"] == outcome["body"]
        assert result["files"] == outcome["files"]

        def learning_source():
            from morrow.core.learning import LearningEvidenceSourceKind
            from test_stage5_learning_store import _candidate, _evidence, _review

            c = fx.host.context
            journal = c.journal
            review = _review().model_copy(
                update={
                    "workspace_id": fx.workspace_id,
                    "task_run_id": result["task_run_id"],
                    "task_outcome_id": result["outcome_id"],
                    "review_version": 2,
                }
            )
            journal.put_learning_review(fx.workspace_id, review)
            journal.put_learning_evidence(
                fx.workspace_id,
                _evidence(
                    workspace_id=fx.workspace_id,
                    task_run_id=review.task_run_id,
                    source_kind=LearningEvidenceSourceKind.TASK_OUTCOME,
                    source_id=review.task_outcome_id,
                    source_pointer="summary",
                ),
            )
            journal.put_learning_candidate(
                fx.workspace_id, _candidate().model_copy(update={"workspace_id": fx.workspace_id})
            )
            queries = c.context_management.queries
            [candidate] = queries.learning(session_id=sid)["candidates"]
            assert candidate["source"]["session_id"] == sid
            assert candidate["source"]["task_run_id"] == result["task_run_id"]
            assert not queries.learning(session_id=unrelated.rsplit("/", 1)[-1])["candidates"]

        await fx.on_core(learning_source)
        body_record = outcome["body_ref"]["record_id"]
        assert (await fx.client.get(path + f"/content/{body_record}")).status == 200
        assert (await fx.client.get(unrelated + f"/content/{body_record}")).status == 404
        assert (
            OperationalDoctor(OperationalStore(fx.state_root)).inspect(fx.workspace_id).health.value
            == "ok"
        )
    finally:
        fx.close()


async def test_origin_chat_can_inspect_and_pause_a_parked_node_with_cold_runtime(tmp_path):
    fx = ServerFixture(tmp_path)
    rules = fx.workspace_dir / "AGENTS.md"
    rules.write_text("Keep fixture checks deterministic.")
    (fx.workspace_dir / "data.txt").write_text("untouched")
    entered = asyncio.Event()
    outer = asyncio.get_running_loop()
    try:
        revision = await publish_pipeline(fx)
        sid, path = await new_session(fx)
        source = await send(fx, sid, path, "actual", "Audit the checklist, read-only.")
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [source["user_record_id"]],
                    },
                ),
                ["Awaiting confirmation"],
            ]
        )
        await send(fx, sid, path, "select", "Use that workflow")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]

        def park_next_provider(index):
            provider = fx.bank.providers[index - 1]
            stream = provider.stream

            async def parked(*args, **kwargs):
                outer.call_soon_threadsafe(entered.set)
                await asyncio.Event().wait()
                async for event in stream(*args, **kwargs):
                    yield event

            provider.stream = parked
            fx.bank.on_create = None

        await fx.on_core(lambda: setattr(fx.bank, "on_create", park_next_provider))
        started = await fx.client.post(
            path + "/workflow-operations/" + proposal["command_id"],
            {"expected_revision": proposal["revision"], "choice": "confirm"},
        )
        assert started.status == 200, started.body
        run_id = started.json()["operation"]["result_run_id"]
        await asyncio.wait_for(entered.wait(), 5)

        def inspect_run():
            return fx.host.context.journal.workflows.get_run(fx.workspace_id, run_id)

        live = await fx.on_core(inspect_run)
        assert live.status.value == "running"
        fx.bank.scripts.append(
            [
                tool_call("workflow_inspect", kind="run", target_id=run_id),
                ["The first node is running."],
            ]
        )
        await asyncio.wait_for(send(fx, sid, path, "inspect", "What step is running?"), 5)

        def evict_idle_chat():
            fx.host.context.chat.runtimes.pop(sid)

        await fx.on_core(evict_idle_chat)
        rules.write_text("New live contents should be deferred.")
        fx.bank.scripts.extend(
            [
                [["runtime construction only"]],
                [
                    AssistantMessage(
                        tool_calls=(
                            FunctionToolCall(
                                id="call_read", name="read", arguments='{"path":"data.txt"}'
                            ),
                            FunctionToolCall(
                                id="call_write",
                                name="write",
                                arguments='{"path":"data.txt","content":"unexpected"}',
                            ),
                            tool_call(
                                "workflow_control",
                                selection={
                                    "action": "pause",
                                    "workflow_run_id": run_id,
                                    "expected_row_version": live.row_version,
                                },
                            ).tool_calls[0],
                        )
                    ),
                    ["Pause awaits your decision."],
                ],
            ]
        )
        receipt = await asyncio.wait_for(
            send(fx, sid, path, "pause", "先暂停，再告诉我 data.txt 是什么"), 5
        )

        def check_busy_tools():
            c = fx.host.context
            executions = c.journal.list_session_executions(fx.workspace_id, sid)
            assert all(
                item.disposition.value == "denied"
                for item in executions
                if item.tool_name in {"read", "write"}
            )
            request = c.journal.get_agent_run_observation(fx.workspace_id, receipt["agent_run_id"])
            for attempt, messages in zip(
                request.requests,
                fx.bank.providers[-1].stream_calls,
                strict=True,
            ):
                from morrow.core.domain import sha256_digest
                from morrow.core.workflow_operations import WORKFLOW_INDEX_PREFIX

                assert attempt.context_manifest is not None
                actual = next(
                    message.content
                    for message in messages
                    if message.role == "system"
                    and message.content.startswith(WORKFLOW_INDEX_PREFIX)
                )
                source = next(
                    src
                    for src in attempt.context_manifest.sources
                    if getattr(src, "kind", None) == "workflow_index"
                )
                assert source.content_sha256 == sha256_digest(actual)
                assert any(
                    "Keep fixture checks deterministic." in message.content
                    for message in messages
                    if message.role == "system"
                )
                assert not any(
                    "New live contents should be deferred." in message.content
                    for message in messages
                    if message.role == "system"
                )

        await fx.on_core(check_busy_tools)
        assert (fx.workspace_dir / "data.txt").read_text() == "untouched"
        pause = next(
            item
            for item in (await fx.client.get(path + "/workflow-operations")).json()["operations"]
            if item["action"] == "pause"
        )
        assert pause["state"] == "pending"
        assert (await fx.on_core(inspect_run)).status.value == "running"
        paused = await fx.client.post(
            path + "/workflow-operations/" + pause["command_id"],
            {"choice": "confirm", "expected_revision": pause["revision"]},
        )
        assert paused.status == 200 and paused.json()["operation"]["state"] == "applied", (
            paused.body
        )

        async def wait():
            await fx.host.context.supervisor.wait_driver(run_id)

        await asyncio.wait_for(fx.host.execute_preparation(wait), 5)
        settled = await fx.on_core(inspect_run)
        assert settled.status.value == "paused"
        assert settled.pause_requested
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_control",
                    selection={
                        "action": "cancel",
                        "workflow_run_id": run_id,
                        "expected_row_version": settled.row_version,
                    },
                ),
                ["Cancellation needs your confirmation."],
            ]
        )
        await send(fx, sid, path, "maybe-cancel", "Show me what cancelling means")
        cancel = next(
            item
            for item in (await fx.client.get(path + "/workflow-operations")).json()["operations"]
            if item["action"] == "cancel"
        )
        assert cancel["state"] == "pending"
        assert (await fx.on_core(inspect_run)).pending_terminal_intent is None
        resume = await fx.client.post(
            path + "/workflow-operations",
            {
                "workflow_run_id": run_id,
                "expected_row_version": settled.row_version,
                "action": "resume",
            },
        )
        assert resume.status == 200 and resume.json()["operation"]["state"] == "applied", (
            resume.body
        )
        await asyncio.wait_for(fx.host.execute_preparation(wait), 5)
        assert (await fx.on_core(inspect_run)).status.value == "completed"
        stale = await fx.client.post(
            path + "/workflow-operations/" + cancel["command_id"],
            {"expected_revision": cancel["revision"], "choice": "confirm"},
        )
        assert stale.json()["operation"]["state"] == "stale"
    finally:
        fx.close()


@pytest.mark.parametrize("default", ["workspace", "none", "unavailable"])
async def test_start_recovers_prepared_bytes_and_drives_once_after_provider_returns(
    tmp_path, default
):
    from morrow.core.faults import FaultPoint, InjectedFault
    from morrow.core.models import CredentialRef, ModelRef
    from morrow.core.workflow_operations import WorkflowOperationDecision
    from test_stage8_core_api import wait_for_run

    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(fx)
        sid, path = await new_session(fx)
        source = await send(fx, sid, path, "task", "Audit the checklist")
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [source["user_record_id"]],
                    },
                ),
                ["Review the workflow"],
            ]
        )
        await send(fx, sid, path, "select", "Use that workflow")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        operation_id = proposal["command_id"]
        endpoint = path + "/workflow-operations/" + operation_id
        decision = WorkflowOperationDecision(choice="confirm", expected_revision=1)

        def fail_after_file():
            context = fx.host.context
            artifacts = context.runtime.start.artifacts
            original = artifacts.register_workflow_task_input

            def stop_before_commit(*_args):
                raise InjectedFault(FaultPoint.ARTIFACT_BEFORE_MARK_AVAILABLE)

            artifacts.register_workflow_task_input = stop_before_commit
            try:
                context.chat.workflow_operations.decide(sid, operation_id, decision)
            finally:
                artifacts.register_workflow_task_input = original

        with pytest.raises(InjectedFault):
            await fx.host.execute_command(fail_after_file)
        assert (await fx.client.get(endpoint)).json()["operation"]["state"] == "pending"

        def before_retry():
            c = fx.host.context
            assert not c.journal.workflows.list_runs(fx.workspace_id)
            sessions = c.journal.list_sessions(fx.workspace_id, include_execution=True)
            assert {session.session_id for session in sessions} == {sid}

        await fx.on_core(before_retry)
        fx.host.stop()
        fx.host.start()
        assert (await fx.client.get(endpoint)).json()["operation"]["state"] == "pending"

        def skip_start_notification():
            c = fx.host.context
            service = c.chat.workflow_operations
            service._after_apply = lambda *_args: None

        await fx.on_core(skip_start_notification)
        response = await fx.client.post(endpoint, decision.model_dump())
        assert response.status == 200, response.body
        accepted = response.json()["operation"]
        run_id = accepted["result_run_id"]
        fx.host.stop()

        credential_ref = "provider:fake-provider:test"
        fx.app.credentials.delete(credential_ref)
        fx.host.start()
        management = (await fx.client.get(path + "/snapshot")).json()
        assert management["execution"]["state"] == "waiting_for_provider"
        directory = path.rsplit("/", 1)[0]
        (item,) = (await fx.client.get(directory + "?search=" + sid)).json()["sessions"]
        assert item["execution_status"] == "waiting_for_provider"
        assert (await fx.client.get(endpoint)).json()["operation"] == accepted
        fx.host.stop()

        store = fx.app.global_store
        config = store.load()
        active = None
        providers = config.value.providers
        if default == "unavailable":
            active = ModelRef(provider_id="invalid-default", model_id="m1")
            providers = {
                **providers,
                active.provider_id: providers["fake-provider"].model_copy(
                    update={
                        "credential_ref": CredentialRef(
                            ref="provider:invalid-default:test", version=1
                        )
                    }
                ),
            }
        store.update(
            lambda value: value.model_copy(update={"active_model": active, "providers": providers}),
            expected_revision=config.revision,
        )
        fx.host.start()
        fx.app.credentials.set(credential_ref, "test-credential-returned")
        settings_path = f"/v1/workspaces/{fx.workspace_id}/chat-settings"
        scope = "workspace" if default == "workspace" else "session"
        if scope == "session":
            settings_path = path + "/settings"
        settings = (await fx.client.get(settings_path)).json()
        changed = await fx.client.post(
            settings_path,
            {
                "scope": scope,
                "expected_revision": settings["documents"][scope]["revision"],
                "settings": {"model": {"provider_id": "fake-provider", "model_id": "m1"}},
            },
        )
        assert changed.status == 200, changed.body
        capabilities = (
            await fx.client.get(f"/v1/workspaces/{fx.workspace_id}/capabilities")
        ).json()
        if default == "workspace":
            assert capabilities["execution_ready"] is True
            assert capabilities["effective_settings"]["model"] == "fake-provider/m1"
        if default == "none":
            assert capabilities["execution_ready"] is False
        await wait_for_run(fx.client, run_id, "completed")
        await fx.on_core(fx.host.context.workflow_drivers.reconcile)
        replay = await fx.client.post(endpoint, decision.model_dump())
        assert replay.json()["operation"] == accepted
        await fx.on_core(lambda: assert_one_run(fx, run_id))
    finally:
        fx.close()


def assert_one_run(fx, run_id):
    (run,) = fx.host.context.journal.workflows.list_runs(fx.workspace_id)
    assert run.workflow_run_id == run_id


async def test_read_only_task_rejects_published_write_nodes_without_proposal(tmp_path):
    from test_stage7_serial_scheduler import agent_source
    from test_stage8_core_api import write_pair_source

    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(
            fx, agent=agent_source(access_mode_ceiling="write"), make_source=write_pair_source
        )
        sid, path = await new_session(fx)
        source = await send(fx, sid, path, "readonly", "Review data.txt. Read-only.")
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [source["user_record_id"]],
                    },
                ),
                ["The selected workflow conflicts with read-only scope."],
            ]
        )
        await send(fx, sid, path, "choose", "Use that workflow")
        assert (await fx.client.get(path + "/workflow-operations")).json()["operations"] == []
        messages = [
            message.content
            for messages in fx.bank.providers[-1].stream_calls
            for message in messages
            if message.role == "tool"
        ]
        assert any("Read-only task conflicts with write nodes" in message for message in messages)
        assert not await fx.on_core(
            lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
        )
    finally:
        fx.close()


async def test_published_repair_uses_original_task_despite_unrelated_write_draft(
    tmp_path, monkeypatch
):
    from test_workflow_task_planning import request, spec

    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(
            fx,
            agent=agent_source(access_mode_ceiling="write"),
            make_source=lambda ref: workflow_source(ref).model_copy(
                update={"name": "Refactor auth module"}
            ),
        )
        sid, path = await new_session(fx)
        objective = "Explain auth module. Read-only."
        source = await send(fx, sid, path, "goal_read_repair", objective)
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [source["user_record_id"]],
                    },
                ),
                ["Review the proposed run."],
            ]
        )
        await send(fx, sid, path, "select_read_repair", "Use that workflow.")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]

        ctx = fx.host.context
        monkeypatch.setattr(ctx.workflow_drivers, "reconcile", lambda *_: None)
        started = await fx.client.post(
            path + "/workflow-operations/" + proposal["command_id"],
            {"choice": "confirm", "expected_revision": proposal["revision"]},
        )
        assert started.status == 200, started.body
        run_id = started.json()["operation"]["result_run_id"]
        assert (await fx.client.get(path + "/task-plan")).json()["run"] is None
        fx.bank.scripts.append([[json.dumps(spec("unrelated"))]])
        unrelated = await fx.client.post(path + "/task-plan", request(sid))
        assert unrelated.status == 200 and unrelated.json()["status"] == "succeeded", unrelated.body
        unrelated_id = unrelated.json()["planning_binding_id"]
        cancelled = await fx.on_core(lambda: ctx.runtime.finalizer.finalize_cancel(run_id))
        repaired = await fx.client.post(
            path + "/task-plan/repair",
            {
                "session_id": sid,
                "command_id": "cmd_prepare_read_repair",
                "workflow_run_id": run_id,
                "expected_row_version": cancelled.row_version,
                "origin_interaction_id": "repair",
                "action_source": "button",
            },
        )
        assert repaired.status == 200, repaired.body
        binding = repaired.json()["binding"]
        assert binding["parent_run_id"] == run_id
        assert binding["context_ref"]["task_contract"]["objective"] == objective
        assert binding["context_ref"]["task_access_mode"] == "read"

        def verify():
            repo = ctx.chat.planning.repo
            other = repo.get_binding(fx.workspace_id, unrelated_id)
            assert other.status == "active"
            assert other.context_ref.task_access_mode == "write"
            assert (
                ctx.journal.workflows.get_task_plan_provenance(
                    fx.workspace_id, revision.workflow_revision_id
                )
                is None
            )
            return ctx.chat.planning.drafts.get(binding["current_draft_id"]).draft

        draft = await fx.on_core(verify)
        source = draft.source.model_dump(mode="json")
        source["nodes"][0]["access_mode"] = "write"
        changed = await fx.client.post(
            path + "/task-plan/edit",
            {
                "binding_id": binding["planning_binding_id"],
                "command_id": "cmd_edit_read_repair",
                "expected_version": draft.row_version,
                "source": source,
            },
        )
        assert changed.status == 200, changed.body
        preview = await fx.on_core(
            lambda: ctx.chat.admission.preview(
                sid, draft_id=draft.draft_id, draft_version=draft.row_version + 1
            )
        )
        assert not preview.allowed and preview.blockers == ("invalid",)
    finally:
        fx.close()


async def test_repair_selects_newer_cancelled_published_run_after_plan(tmp_path, monkeypatch):
    from morrow.core.workflows.planning import StartWorkflowPlanRequest
    from test_workflow_plan_change import _start_body
    from test_workflow_task_planning import request, spec

    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
    fx = ServerFixture(tmp_path, scripts=[[[json.dumps(spec("work"))]], [["Done"]]])
    try:
        sid, path = await new_session(fx)
        planned = await fx.client.post(path + "/task-plan", request(sid))
        assert planned.status == 200 and planned.json()["status"] == "succeeded", planned.body
        ctx = fx.host.context
        view = (await fx.client.get(path + "/task-plan")).json()
        command = StartWorkflowPlanRequest.model_validate(_start_body(sid, view))
        old = await fx.on_core(lambda: ctx.chat.admission.start(command, isolated=True).run)
        await fx.on_core(lambda: ctx.workflow_drivers.reconcile(old.workflow_run_id))
        await wait_for_run(fx.client, old.workflow_run_id, "completed")

        revision = await publish_pipeline(fx, make_source=workflow_source)
        source = await send(fx, sid, path, "repair_goal", "Review data.txt.")
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [source["user_record_id"]],
                    },
                ),
                ["Review the proposed run."],
            ]
        )
        await send(fx, sid, path, "repair_launch", "Use that workflow.")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        monkeypatch.setattr(ctx.workflow_drivers, "reconcile", lambda *_: None)
        response = await fx.client.post(
            path + "/workflow-operations/" + proposal["command_id"],
            {"choice": "confirm", "expected_revision": proposal["revision"]},
        )
        assert response.status == 200, response.body
        run_id = response.json()["operation"]["result_run_id"]
        assert (await fx.client.get(path + "/task-plan")).json()["run"]["workflow_run_id"] == (
            old.workflow_run_id
        )
        cancelled = await fx.on_core(lambda: ctx.runtime.finalizer.finalize_cancel(run_id))
        view = (await fx.client.get(path + "/task-plan")).json()
        assert view["run"]["workflow_run_id"] == run_id
        assert "repair" in view["allowed_actions"]
        assert (
            await fx.on_core(lambda: ctx.chat.admission._current_run(sid))
        ).workflow_run_id == old.workflow_run_id

        endpoint = path + "/task-plan/repair"
        body = {
            "session_id": sid,
            "command_id": "cmd_repair_fallback",
            "origin_interaction_id": "repair",
            "action_source": "button",
        }
        explicit = {
            **body,
            "command_id": "cmd_repair_explicit",
            "workflow_run_id": run_id,
            "expected_row_version": cancelled.row_version,
        }
        wrong_version = await fx.client.post(
            endpoint, {**explicit, "expected_row_version": cancelled.row_version + 1}
        )
        assert wrong_version.status == 409, wrong_version.body
        other, other_path = await new_session(fx, "cmd_other_repair_session")
        foreign = await fx.client.post(
            other_path + "/task-plan/repair", {**explicit, "session_id": other}
        )
        assert foreign.status == 404, foreign.body
        assert (await fx.client.post(endpoint, body)).status == 400
        repaired = await fx.client.post(endpoint, explicit)
        assert repaired.status == 200, repaired.body
        assert repaired.json()["binding"]["parent_run_id"] == run_id
        replayed = await fx.client.post(endpoint, explicit)
        assert replayed.status == 200 and replayed.json()["replayed"], replayed.body
        assert (await fx.client.get(path + "/task-plan")).json()["run"]["workflow_run_id"] == run_id
    finally:
        fx.close()


async def test_disabled_and_enabled_chat_toolsets_rehydrate_with_the_frozen_digest(
    tmp_path, monkeypatch
):
    from morrow.application.agent_runs.preparation import tool_schema_digest

    fx = ServerFixture(tmp_path)
    try:
        managed = {"workflow_inspect", "workflow_start", "workflow_control"}
        monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "0")
        old_sid, old_path = await new_session(fx, "cmd_old")
        old = await send(fx, old_sid, old_path, "before", "Plain old chat")
        monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
        new_sid, new_path = await new_session(fx, "cmd_new")
        new = await send(fx, new_sid, new_path, "after", "Plain chat after the upgrade")

        async def verify():
            c = fx.host.context
            for sid, receipt, expected in [(old_sid, old, set()), (new_sid, new, managed)]:
                snapshot = c.journal.get_agent_run(
                    fx.workspace_id, receipt["agent_run_id"]
                ).snapshot
                preparation = c.chat.runtimes[sid].orchestrator.preparation
                preparation.main_chat_toolset_version = None
                rebuilt = preparation.rehydrate(snapshot, agent_run_id=receipt["agent_run_id"])
                try:
                    definitions = rebuilt.tool_executor.definitions
                    assert tool_schema_digest(definitions) == snapshot.tool_schema_digest
                    assert {tool.function.name for tool in definitions} & managed == expected
                finally:
                    await rebuilt.aclose()

        await fx.host.execute_preparation(verify)
    finally:
        fx.close()


@pytest.mark.parametrize(
    "mode, toolset, frozen_workflow_digest",
    [
        ("3", "workflow-c", "5258f4edb71195e4f9ad8192179061733219af2ef67de2c73c1eee38c1accae8"),
    ],
)
async def test_offline_cli_uses_the_frozen_chat_workflow_tool_digest(
    tmp_path, monkeypatch, mode, toolset, frozen_workflow_digest
):
    from morrow.application.agent_runs.preparation import (
        AgentRunPreparationError,
        tool_schema_digest,
    )
    from morrow.bootstrap import bind_offline_workflow_tools, build_session_application
    from morrow.core.capabilities import ToolRunContext
    from morrow.core.workflow_operations import (
        WORKFLOW_TOOL_DECLARATIONS,
        WorkflowOperationDecision,
    )

    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", mode)
    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(fx, make_source=workflow_source)
        sid, path = await new_session(fx)
        reply = await send(fx, sid, path, "goal", "Audit the release notes, read-only.")
        agent = await fx.on_core(
            lambda: fx.host.context.journal.get_agent_run(fx.workspace_id, reply["agent_run_id"])
        )
        core_tools = fx.bank.providers[-1].stream_tools[0]
        workflow_tools = tuple(
            tool for tool in core_tools if tool.function.name.startswith("workflow_")
        )
        assert tool_schema_digest(workflow_tools) == frozen_workflow_digest
        if mode == "3":
            from morrow.core.workflow_operations import WorkflowDraftTargetArguments

            schema = next(
                tool.function.parameters
                for tool in workflow_tools
                if tool.function.name == "workflow_start"
            )
            draft_schema = schema["$defs"][WorkflowDraftTargetArguments.__name__]
            assert "admission_digest" not in draft_schema["properties"]
        fx.host.stop()
        products = build_session_application(fx.app, fx.identity, resume_session_id=sid)
        try:
            bind_offline_workflow_tools(products, fx.app, fx.identity)
            preparation = products.orchestrator.preparation
            original_factory = preparation.main_chat_workflow_factory
            constructed = []

            def build_workflow_services():
                service = original_factory()
                constructed.append(service)
                return service

            preparation.main_chat_workflow_factory = build_workflow_services
            drifted = agent.snapshot.model_copy(update={"tool_schema_digest": "b" * 64})
            with pytest.raises(AgentRunPreparationError, match="tool schema drifted"):
                preparation.rehydrate(drifted, agent_run_id=agent.agent_run_id)
            declarations = WORKFLOW_TOOL_DECLARATIONS
            (name, model, description), *rest = declarations[toolset]
            with monkeypatch.context() as patch:
                patch.setitem(declarations, toolset, ((name, model, description + "!"), *rest))
                with pytest.raises(AgentRunPreparationError, match="tool schema drifted"):
                    preparation.rehydrate(agent.snapshot, agent_run_id=agent.agent_run_id)
            after_drift = len(constructed)
            prepared = preparation.rehydrate(agent.snapshot, agent_run_id=agent.agent_run_id)
            try:
                assert agent.snapshot.main_chat_toolset_version == toolset
                assert prepared.tool_executor.definitions == core_tools
                assert tool_schema_digest(core_tools) == agent.snapshot.tool_schema_digest
                before_use = len(constructed)
                index = prepared.context_builder.workflow_index(sid, agent.agent_run_id)
                assert reply["user_record_id"] in index

                async def call(name, **arguments):
                    outcome = await prepared.tool_executor.execute_with_context(
                        FunctionToolCall(
                            id="call_" + name, name=name, arguments=json.dumps(arguments)
                        ),
                        run_context=ToolRunContext(run_id=agent.agent_run_id, session_id=sid),
                        ordinal=1,
                        total=1,
                    )
                    assert outcome.ok, outcome.envelope
                    return json.loads(outcome.envelope)["result"]

                inspected = await call(
                    "workflow_inspect", kind="published", target_id=revision.workflow_revision_id
                )
                assert inspected["workflow_revision_id"] == revision.workflow_revision_id
                arguments = {
                    "workflow_revision_id": revision.workflow_revision_id,
                    "source_record_ids": [reply["user_record_id"]],
                }
                pending = await call("workflow_start", selection=arguments)
                service = constructed[0]
                if mode == "3":
                    draft = await call(
                        "workflow_draft",
                        action="create",
                        source_record_ids=[reply["user_record_id"]],
                        spec={
                            "nodes": [
                                {
                                    "node_id": "audit",
                                    "title": "Audit",
                                    "task": "Review the release notes",
                                    "agent": "custom:helper",
                                    "responsibility": "research",
                                    "completion": ["Report discrepancies"],
                                }
                            ],
                            "deliverables": ["audit"],
                        },
                    )
                    summary = await call("workflow_inspect", kind="draft")
                    assert summary["drafts"][0]["summary"]["node_count"] == 1
                    assert "admission_digest" not in summary["drafts"][0]
                    detail = await call(
                        "workflow_inspect", kind="draft", target_id=draft["draft_id"]
                    )
                    pending_draft = await call(
                        "workflow_start",
                        selection={
                            "draft_id": draft["draft_id"],
                            "expected_draft_version": draft["version"],
                        },
                    )
                    assert pending_draft["action"] == "start_draft"
                    durable = service.get(sid, pending_draft["command_id"])
                    assert durable.admission_digest == detail["admission_digest"]
                assert pending["state"] == "pending"
                decision = WorkflowOperationDecision(expected_revision=1, choice="reject")
                for _ in range(2):
                    settled = service.decide(sid, pending["command_id"], decision)
                    assert (settled.state, settled.revision) == ("rejected", 2)
                assert (after_drift, before_use, len(constructed)) == (0, 0, 1)
            finally:
                await prepared.aclose()
        finally:
            products.persistence.store_session.close()
    finally:
        fx.close()


async def test_same_second_operations_page_in_admission_order_and_anchor_to_origin(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(fx)
        sid, path = await new_session(fx)
        source = await send(fx, sid, path, "task", "Audit the checklist, read-only.")
        origin = await send(fx, sid, path, "select", "Show me the launch proposal.")

        def seed():
            from morrow.core.workflow_operations import WorkflowOperation

            c = fx.host.context
            stamp = c.journal.now()
            receipt_ids = [f"cmd_wop_{index:040x}" for index in reversed(range(31))]

            def insert(txn):
                for command_id in receipt_ids:
                    txn.workflow_operations.insert(
                        WorkflowOperation(
                            command_id=command_id,
                            workspace_id=fx.workspace_id,
                            session_id=sid,
                            client_message_id="select",
                            action="start",
                            definition_id=revision.workflow_definition_id,
                            target_id=revision.workflow_revision_id,
                            access_mode="read",
                            input_digest="a" * 64,
                            source_record_ids=(source["user_record_id"],),
                            created_at=stamp,
                            updated_at=stamp,
                        )
                    )

            c.journal.transact(insert)
            return receipt_ids

        expected = await fx.host.execute_command(seed)
        snapshot = (await fx.client.get(path + "/snapshot")).json()
        operations = snapshot["workflow_operations"]
        assert len(operations) == 8
        assert all(item["origin_user_record_id"] == origin["user_record_id"] for item in operations)
        cursor = snapshot["workflow_operations_next_cursor"]
        for _ in range(2):
            assert cursor
            page = (await fx.client.get(path + "/workflow-operations?before=" + cursor)).json()
            operations = [*page["operations"], *operations]
            cursor = page["next_cursor"]
        assert cursor is None
        assert [item["command_id"] for item in operations] == expected
        unknown = await fx.client.get(path + "/workflow-operations?before=unknown")
        assert unknown.status == 400
        older = await fx.client.get(path + "/workflow-operations?operation_id=" + expected[0])
        assert older.json()["operations"][0]["command_id"] == expected[0]
    finally:
        fx.close()


@pytest.mark.parametrize(
    "followup", ["alternating", "retry", "diagnose", "parallel", "unknown_tool", "unavailable"]
)
async def test_read_only_workflow_conflict_bounds_only_unproductive_calls(
    tmp_path, monkeypatch, followup
):
    from morrow.core.application import ApplicationError, ApplicationErrorCode
    from morrow.core.models import ToolMessage
    from morrow.runtime.durable_log import restore_conversation_log

    fx = ServerFixture(tmp_path, workflow_mode="3")
    try:
        data = fx.workspace_dir / "data.txt"
        data.write_text("fixture evidence\n")
        writes = await publish_pipeline(
            fx, agent=agent_source(access_mode_ceiling="write"), make_source=write_pair_source
        )
        sid, path = await new_session(fx)
        source = await send(fx, sid, path, "readonly", "Review data.txt. Read-only.")
        selection = {
            "workflow_revision_id": writes.workflow_revision_id,
            "source_record_ids": [source["user_record_id"]],
        }
        denied = tool_call("workflow_start", selection=selection)
        inspect = tool_call("workflow_inspect", kind="published")
        bash = tool_call("bash", command="printf changed > data.txt")
        read = tool_call("read", path="data.txt")
        scripts = {
            "alternating": [
                inspect if i % 2 == 0 else tool_call("bash", command=f"ls -a # {i}")
                for i in range(9)
            ],
            "retry": [denied] * 9,
            "unknown_tool": [tool_call("read_file", path="data.txt"), read],
            "unavailable": [tool_call("bash", command="ls -a")],
            "diagnose": [
                tool_call("find", pattern="*.txt"),
                tool_call("grep", pattern="fixture", path="."),
                read,
            ],
            "parallel": [
                AssistantMessage(
                    tool_calls=(
                        bash.tool_calls[0].model_copy(update={"id": "call_bash"}),
                        tool_call("write", path="data.txt", content="changed")
                        .tool_calls[0]
                        .model_copy(update={"id": "call_write"}),
                        read.tool_calls[0].model_copy(update={"id": "call_read"}),
                    )
                ),
            ],
        }
        fx.bank.scripts.append([denied, *scripts[followup], ["Read-only diagnosis complete."]])
        goal = "Use that workflow."
        if followup == "diagnose":
            goal += " If it cannot run, read relevant files and suggest a manual fix."
        operations = fx.host.context.chat.workflow_operations
        started, inspected = [], []
        original_start, original_inspect = operations.propose_start, operations.inspect

        def track_start(*args):
            started.append(True)
            return original_start(*args)

        def track_inspect(*args, **kwargs):
            inspected.append(True)
            return original_inspect(*args, **kwargs)

        if followup == "unavailable":
            check = operations.check_published_start

            def check_unavailable(session_id, message_id, args):
                if message_id == "choose" and len(started) and checked:
                    raise ApplicationError(
                        ApplicationErrorCode.STALE, "Task constraints unavailable"
                    )
                checked.append(True)
                return check(session_id, message_id, args)

            checked = []
            monkeypatch.setattr(operations, "check_published_start", check_unavailable)
        monkeypatch.setattr(operations, "propose_start", track_start)
        monkeypatch.setattr(operations, "inspect", track_inspect)
        receipt = await send(fx, sid, path, "choose", goal)
        provider = fx.bank.providers[-1]
        denial = json.loads(provider.stream_calls[1][-1].content)["error"]
        assert denial["reason"] == "workflow_read_only_conflict"
        assert "read-only" in denial["message"].lower()
        assert (await fx.client.get(path + "/workflow-operations")).json()["operations"] == []
        assert not await fx.on_core(
            lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
        )
        assert data.read_text() == "fixture evidence\n"
        assert len(started) == 1
        if followup in {"alternating", "retry", "unavailable"}:
            calls = 3 if followup == "alternating" else 2
            assert len(provider.stream_calls) == calls
            assert len(inspected) == (1 if followup == "alternating" else 0)

            def check_stop():
                journal = fx.host.context.journal
                turn = restore_conversation_log(journal, fx.workspace_id, sid)
                latest = turn.snapshot().public_turns()[-1]
                message = latest.final_assistant.message.content
                assert "写入权限" in message and "只读" in message and "已停止" in message
                assert "ask the user" not in message
                metrics = journal.get_agent_run_terminal_metrics(
                    fx.workspace_id, receipt["agent_run_id"]
                )
                assert metrics.model_attempts == calls
                assert metrics.finish_reason.value == "stop"

            await fx.on_core(check_stop)
        else:
            expected = {"diagnose": 5, "parallel": 3, "unknown_tool": 4}[followup]
            assert len(provider.stream_calls) == expected
            tool_messages = [
                msg for msg in provider.stream_calls[-1] if isinstance(msg, ToolMessage)
            ]
            assert "fixture evidence" in tool_messages[-1].content
            if followup == "parallel":
                blocked = tool_messages[-3:-1]
                assert [msg.tool_call_id for msg in blocked] == ["call_bash", "call_write"]
                assert all(
                    json.loads(msg.content)["error"]["code"] == "permission_denied"
                    for msg in blocked
                )
            elif followup == "unknown_tool":
                assert json.loads(tool_messages[-2].content)["error"]["code"] == "unknown_tool"
            else:
                assert all(json.loads(msg.content)["ok"] for msg in tool_messages[-3:]), [
                    msg.content for msg in tool_messages[-3:]
                ]

        # A new user task must get a fresh admission decision.
        task = await send(fx, sid, path, "write", "Modify data.txt to add a new entry.")
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={**selection, "source_record_ids": [task["user_record_id"]]},
                ),
                ["Waiting for confirmation."],
            ]
        )
        await send(fx, sid, path, "new-start", "Use that workflow for the new task.")
        assert len((await fx.client.get(path + "/workflow-operations")).json()["operations"]) == 1
        assert data.read_text() == "fixture evidence\n"
    finally:
        fx.close()


async def test_read_only_refusal_rechecks_a_changed_workspace_constraint(tmp_path, monkeypatch):
    from morrow.application.workflows import planning_features
    from morrow.core.models import ToolMessage

    fx = ServerFixture(tmp_path, workflow_mode="3")
    try:
        revision = await publish_pipeline(
            fx, agent=agent_source(access_mode_ceiling="write"), make_source=write_pair_source
        )
        sid, path = await new_session(fx)
        source = await send(fx, sid, path, "task", "Modify data.txt to add a new entry.")
        blocked = ("Workspace is read-only.",)
        constraints = [blocked]
        monkeypatch.setattr(
            planning_features, "workspace_task_constraints", lambda *_: constraints[0]
        )
        selection = tool_call(
            "workflow_start",
            selection={
                "workflow_revision_id": revision.workflow_revision_id,
                "source_record_ids": [source["user_record_id"]],
            },
        )
        fx.bank.scripts.append([selection, selection, ["Waiting for confirmation."]])

        def on_create(_):
            provider = fx.bank.providers[-1]
            original = provider.stream

            async def stream(model, messages, *args, **kwargs):
                if isinstance(last := messages[-1], ToolMessage):
                    error = json.loads(last.content).get("error", {})
                    if error.get("reason") == "workflow_read_only_conflict":
                        # Simulate a host-side policy update between requests.
                        constraints[0] = ()
                async for item in original(model, messages, *args, **kwargs):
                    yield item

            provider.stream = stream

        fx.bank.on_create = on_create
        await send(fx, sid, path, "choose", "Use that workflow.")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        assert proposal["state"] == "pending"
        assert not await fx.on_core(
            lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
        )
    finally:
        fx.close()


async def publish_other_pipeline(fx, first):
    def publish_second():
        management = fx.host.context.management
        other = write_pair_source(
            first.nodes[0].agent_definition_ref, workflow_definition_id="other_pipeline"
        )
        management.create_workflow_source(other, expected_source_revision=1)
        return management.publish_workflow(
            "other_pipeline", expected_head_revision=0, command_id="cmd_pub_other"
        ).revision

    return await fx.on_core(publish_second)


async def test_read_only_conflict_reuses_guard_across_alternating_write_revisions(tmp_path):
    fx = ServerFixture(tmp_path, workflow_mode="3")
    try:
        first = await publish_pipeline(
            fx, agent=agent_source(access_mode_ceiling="write"), make_source=write_pair_source
        )

        second = await publish_other_pipeline(fx, first)
        assert first.workflow_revision_id != second.workflow_revision_id
        sid, path = await new_session(fx)
        source = await send(fx, sid, path, "readonly", "Review data.txt. Read-only.")
        starts = [
            tool_call(
                "workflow_start",
                selection={
                    "workflow_revision_id": revision.workflow_revision_id,
                    "source_record_ids": [source["user_record_id"]],
                },
            )
            for revision in (first, second)
        ]
        fx.bank.scripts.append([*(starts * 5), ["The guard let me keep trying."]])
        await send(fx, sid, path, "choose", "Use one of those workflows.")
        provider = fx.bank.providers[-1]
        assert len(provider.stream_calls) == 3
        assert [
            json.loads(request[-1].content)["error"]["reason"]
            for request in provider.stream_calls[1:]
        ] == ["workflow_read_only_conflict", "workflow_read_only_conflict"]
        assert (await fx.client.get(path + "/workflow-operations")).json()["operations"] == []
        assert not await fx.on_core(
            lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
        )
    finally:
        fx.close()


@pytest.mark.parametrize("diagnosis", ["progress", "read_limit", "grep_glob", "code", "artifact"])
async def test_read_only_conflict_allows_real_diagnostics(tmp_path, diagnosis):
    from morrow.core.models import ToolMessage

    fx = ServerFixture(tmp_path, workflow_mode="3")
    try:
        data = fx.workspace_dir / "data.py"
        data.write_text("def fixture():\n    return 42\n\nfixture()\n")
        (fx.workspace_dir / "test_data.py").write_text("from data import fixture\n")
        writes = await publish_pipeline(
            fx, agent=agent_source(access_mode_ceiling="write"), make_source=write_pair_source
        )
        sid, path = await new_session(fx)
        source = await send(fx, sid, path, "readonly", "Review data.py. Read-only.")
        denied = tool_call(
            "workflow_start",
            selection={
                "workflow_revision_id": writes.workflow_revision_id,
                "source_record_ids": [source["user_record_id"]],
            },
        )
        observe = tool_call("ls")
        read = tool_call("read", path="data.py", limit=1)
        grep = tool_call("grep", pattern="fixture", glob="data.py")
        if diagnosis == "artifact":
            artifact = await fx.on_core(
                lambda: fx.host.context.api.artifacts.publish_bytes(
                    b"artifact evidence", kind="command_output", session_id=sid
                )
            )
            calls = [observe, tool_call("read_artifact", artifact_id=artifact.artifact_id)]
        else:
            calls = {
                "progress": [
                    observe,
                    read,
                    grep,
                    tool_call("grep", pattern="no-such-fixture"),
                    tool_call("read", path="data.py", offset=2),
                ],
                "read_limit": [read, observe, tool_call("read", path="data.py", limit=2)],
                "grep_glob": [
                    grep,
                    observe,
                    tool_call("grep", pattern="fixture", glob="test_*.py"),
                ],
                "code": [
                    observe,
                    tool_call("code_symbols", path="data.py", query="fixture"),
                    tool_call("code_references", path="data.py", symbol="fixture"),
                    tool_call("code_related_tests", path="data.py", symbol="fixture"),
                ],
            }[diagnosis]
        fx.bank.scripts.append([denied, *calls, ["Read-only diagnosis complete."]])
        await send(fx, sid, path, "choose", "Use that workflow or diagnose it manually.")
        provider = fx.bank.providers[-1]
        names = {definition.function.name for definition in provider.stream_tools[0]}
        assert {frame.tool_calls[0].name for frame in calls} <= names
        assert len(provider.stream_calls) == len(calls) + 2
        results = [
            json.loads(msg.content)
            for msg in provider.stream_calls[-1]
            if isinstance(msg, ToolMessage)
        ][-len(calls) :]
        assert all(result["ok"] for result in results)
        if diagnosis == "artifact":
            assert results[-1]["result"]["content"] == "artifact evidence"
        elif diagnosis == "code":
            symbols, references, related = (result["result"] for result in results[-3:])
            assert symbols["items"][0]["symbol"] == "fixture"
            assert references["tool"] == "code_references"
            assert related["tool"] == "code_related_tests"
    finally:
        fx.close()


@pytest.mark.parametrize("envelope", ['{"result":', "[]", None])
def test_read_only_conflict_tolerates_invalid_tool_envelopes(envelope):
    from types import SimpleNamespace

    from morrow.application.workflows.tool_feedback import WorkflowConflictGuard
    from morrow.core.capabilities import OperationKind
    from morrow.core.execution import tool_declaration
    from morrow.core.models import ToolEffect

    read = SimpleNamespace(
        runtime_contract=SimpleNamespace(
            intent_kind=OperationKind.WORKSPACE_READ, intent_effect=ToolEffect.NONE
        ),
        recovery_declaration=tool_declaration("read"),
    )
    guard = WorkflowConflictGuard(
        SimpleNamespace(workflow_revision_id="revision"), None, {"read": read}
    )
    call = tool_call("read", path="data.py").tool_calls[0]
    guard.observe(call, ok=True, envelope=envelope)
    assert guard.observation_used
    assert not guard.progress
    guard.observe(call, ok=True, envelope=envelope)
    assert guard.finish_cycle()


@pytest.mark.parametrize("switch_target", [False, True])
async def test_read_only_guard_accepts_corrected_source(tmp_path, switch_target):
    fx = ServerFixture(tmp_path, workflow_mode="3")
    try:
        revision = await publish_pipeline(
            fx, agent=agent_source(access_mode_ceiling="write"), make_source=write_pair_source
        )
        sid, path = await new_session(fx)
        read = await send(fx, sid, path, "review", "Review data.txt. Read-only.")
        write = await send(fx, sid, path, "update", "Modify data.txt to add a new entry.")

        target = await publish_other_pipeline(fx, revision) if switch_target else revision

        def select(record, selected):
            return tool_call(
                "workflow_start",
                selection={
                    "workflow_revision_id": selected.workflow_revision_id,
                    "source_record_ids": [record["user_record_id"]],
                },
            )

        fx.bank.scripts.append(
            [
                select(read, revision),
                tool_call("ls"),
                select(write, target),
                ["Review the proposal."],
            ]
        )
        await send(fx, sid, path, "choose", "Use that workflow for the update.")
        provider = fx.bank.providers[-1]
        assert len(provider.stream_calls) == 4
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        assert proposal["state"] == "pending"
        assert proposal["target_id"] == target.workflow_revision_id
        assert proposal["access_mode"] == "write"
        assert not await fx.on_core(
            lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
        )
    finally:
        fx.close()


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        (
            "workflow_start",
            {
                "action": "apply_change",
                "state": "pending",
                "command_id": "change",
                "plan_impact": {"writing_nodes": []},
            },
        ),
        (
            "workflow_start",
            {"action": "start", "state": "pending", "command_id": "other", "access_mode": "write"},
        ),
        (
            "workflow_start",
            {
                "action": "start_draft",
                "state": "pending",
                "command_id": "draft",
                "plan_impact": {"writing_nodes": ["write"]},
            },
        ),
        ("workflow_control", {"action": "pause", "state": "pending", "command_id": "pause"}),
        (
            "code_symbols",
            {"target": {"path": "a.py", "start_line": 1}, "repo_map": None, "items": None},
        ),
    ],
)
def test_repair_evidence_counts_once(name, payload):
    from types import SimpleNamespace

    from morrow.application.workflows.tool_feedback import WorkflowConflictGuard
    from morrow.core.capabilities import OperationKind
    from morrow.core.execution import tool_declaration
    from morrow.core.models import ToolEffect

    tool = SimpleNamespace(
        runtime_contract=SimpleNamespace(
            intent_kind=OperationKind.WORKSPACE_READ, intent_effect=ToolEffect.NONE
        ),
        recovery_declaration=tool_declaration("read"),
    )
    guard = WorkflowConflictGuard(
        SimpleNamespace(workflow_revision_id="revision"), None, {name: tool}
    )
    call = tool_call(name).tool_calls[0]
    for expected in (True, False):
        guard.observation_used = True
        guard.observe(call, ok=True, envelope=json.dumps({"result": payload}))
        assert guard.progress is expected
        assert (guard.finish_cycle() is None) is expected


async def test_returned_workflow_correction_targets_original_task(tmp_path, monkeypatch):
    monkeypatch.delenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS")
    fx = ServerFixture(tmp_path)
    try:
        path, sid, approval, snapshot, chat = await isolated_approval_snapshot(fx)
        run = snapshot["workflow_runs"][0]
        rid, tid = run["workflow_run_id"], run["root_task_run_id"]
        ordinary = chat["session"]["current_task_run_id"]
        await fx.client.post(
            f"/v1/approvals/{approval['approval_id']}/resolve", {"decision": "allow_once"}
        )
        await wait_for_run(fx.client, rid, "completed")

        async def task(t):
            return (await fx.client.get("/v1/tasks/" + t)).json()["task"]

        before = await task(ordinary)
        result = await fx.client.post(
            f"/v1/tasks/{tid}/resume", {"expected_row_version": (await task(tid))["row_version"]}
        )
        assert result.status == 200
        version = (await task(tid))["row_version"]
        url = f"/v1/workflow-runs/{rid}/rerun"
        correction = dict(
            origin_session_id=sid,
            task_run_id=tid,
            expected_row_version=version - 1,
            instructions="Add a migration note",
        )
        body = dict(command_id="cmd_fix_result", full=True, correction=correction)
        assert (await fx.client.post(url, body)).status == 409
        correction["expected_row_version"] = version
        fx.bank.scripts.extend([["corrected"], ["verified"]])
        result = await fx.client.post(url, body)
        assert result.status == 200, result.body
        child = result.json()["result"]["child"]
        assert child["root_task_run_id"] == tid
        assert (await fx.client.post(url, body)).json()["receipt"]["disposition"] == "replay"
        await wait_for_run(fx.client, child["workflow_run_id"], "completed")
        assert (await task(tid))["status"] == "ready_for_acceptance"
        assert await task(ordinary) == before
        assert any("Add a migration note" in str(p.stream_calls) for p in fx.bank.providers)
    finally:
        fx.close()
