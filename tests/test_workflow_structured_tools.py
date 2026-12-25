"""Main chat drafts are frozen and launched from an explicit approval."""

import pytest

from morrow.adapters.state.operational import OperationalStore
from morrow.application.doctor import OperationalDoctor
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.workflow_operations import WorkflowInspectArgumentsV2
from morrow.core.workflows.definitions import WorkflowRevisionRevocation
from test_stage7_serial_scheduler import agent_source
from test_stage8_chat_submission import new_session
from test_stage8_core_api import ServerFixture, publish_pipeline, wait_for_run
from test_workflow_chat_operations import send, tool_call


def selected_draft(drafts, sid):
    (summary,) = drafts.summaries(sid)
    return drafts.view(sid, summary["draft_id"])


async def test_structured_read_plan_starts_on_an_independent_root(tmp_path, monkeypatch):
    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
    fx = ServerFixture(tmp_path)
    try:
        published = await publish_pipeline(fx, agent=agent_source(access_mode_ceiling="write"))
        sid, path = await new_session(fx)
        original = "Explain the migration checklist. Read-only."
        source = await send(fx, sid, path, "task", original)
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_draft",
                    action="create",
                    source_record_ids=[source["user_record_id"]],
                    spec={
                        "nodes": [
                            {
                                "node_id": "work",
                                "title": "Explain",
                                "task": "Explain the checklist",
                                "agent": "custom:helper",
                                "responsibility": "implementation",
                                "completion": ["Summarize all checklist steps"],
                            }
                        ],
                        "deliverables": ["work"],
                    },
                ),
                ["Review the plan"],
            ]
        )
        await send(fx, sid, path, "draft", "Create a plan for that task")

        draft = await fx.on_core(
            lambda: selected_draft(fx.host.context.chat.workflow_operations.drafts, sid)
        )
        assert draft["access_mode"] == "read" and draft["writing_nodes"] == []
        assert draft["admission_digest"]
        assert any(
            item["code"] == "implementation_requires_write_access" and item["node_id"] == "work"
            for item in draft["diagnostics"]
        )
        followup = await send(fx, sid, path, "question", "What will the plan check?")
        assert followup["user_record_id"]
        assert (await fx.client.get(path + "/workflow-operations")).json()["operations"] == []
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "draft_id": draft["draft_id"],
                        "expected_draft_version": draft["version"],
                    },
                ),
                ["The draft is ready to start"],
            ]
        )
        await send(fx, sid, path, "start", "Start the plan")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        assert proposal["action"] == "start_draft"
        assert proposal["task"]["objective"] == original
        decision = await fx.client.post(
            path + "/workflow-operations/" + proposal["command_id"],
            {"choice": "confirm", "expected_revision": proposal["revision"]},
        )
        assert decision.status == 200, decision.body
        run_id = decision.json()["operation"]["result_run_id"]
        await wait_for_run(fx.client, run_id, "completed")

        def verify():
            c = fx.host.context
            run = c.journal.workflows.get_run(fx.workspace_id, run_id)
            assert run.origin_session_id == sid
            root = c.journal.get_task_run(fx.workspace_id, run.root_task_run_id)
            assert root.session_id != sid
            binding = c.journal.workflows.planning.binding_for_draft(
                fx.workspace_id, sid, draft["draft_id"]
            )
            assert binding.status == "closed"

            service = c.chat.workflow_operations
            with pytest.raises(ApplicationError) as private:
                service.inspect(
                    sid,
                    WorkflowInspectArgumentsV2(
                        kind="published", target_id=run.workflow_revision_id
                    ),
                )
            assert private.value.code is ApplicationErrorCode.NOT_FOUND
            head = c.journal.workflows.get_head(fx.workspace_id, published.workflow_definition_id)
            c.journal.workflows.set_enabled(
                fx.workspace_id,
                head.workflow_definition_id,
                enabled=False,
                expected_row_version=head.row_version,
            )
            c.journal.workflows.put_revocation(
                WorkflowRevisionRevocation(
                    workspace_id=fx.workspace_id,
                    workflow_revision_id=published.workflow_revision_id,
                    reason="Fixture revocation",
                    command_id="cmd_revoke_fixture",
                    created_at=c.journal.now(),
                )
            )
            detail = service.inspect(
                sid,
                WorkflowInspectArgumentsV2(
                    kind="published", target_id=published.workflow_revision_id
                ),
            )
            listed = service.inspect(sid, WorkflowInspectArgumentsV2(kind="published"))["published"]
            assert not detail["enabled"] and detail["revoked"]
            assert {
                "definition_id": published.workflow_definition_id,
                "revision_id": published.workflow_revision_id,
                "enabled": False,
                "revoked": True,
            } in listed
            assert run.workflow_revision_id not in {item["revision_id"] for item in listed}

        await fx.on_core(verify)
        result = OperationalDoctor(OperationalStore(fx.state_root)).inspect(fx.workspace_id)
        assert result.health.value == "ok", result.issues

        def corrupt_controls():
            journal = fx.host.context.journal

            def work(_):
                executor = journal._backend.executor()
                executor.execute(
                    "UPDATE command_receipts SET workspace_id='ws_outside' "
                    "WHERE receipt_kind='workflow_operation'"
                )
                executor.execute(
                    "INSERT INTO workflow_node_steers(workspace_id,session_id,workflow_run_id,"
                    "node_run_id,graph_revision_id,client_message_id,text,status,created_at_unix) "
                    "VALUES(?,?,?,'nrun_missing',?,'message','fixture','pending',0)",
                    (fx.workspace_id, sid, run_id, published.workflow_revision_id),
                )

            journal.transact(work)

        await fx.on_core(corrupt_controls)
        result = OperationalDoctor(OperationalStore(fx.state_root)).inspect(fx.workspace_id)
        assert {"command_receipts_invalid", "workflow_node_steers_invalid"} <= {
            issue.code for issue in result.issues
        }

    finally:
        fx.close()


async def test_repair_pins_an_older_failed_run_without_replacing_other_candidate(
    tmp_path, monkeypatch
):
    from unittest.mock import patch

    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(fx)
        sid, path = await new_session(fx)
        goal = await send(fx, sid, path, "goal", "Audit the results, read-only.")
        task_ref = goal["user_record_id"]

        def prepare_fixture():
            c = fx.host.context
            drivers = c.workflow_drivers
            original = drivers._ensure_driver
            drivers._ensure_driver = lambda _run: None
            return original

        ensure_driver = await fx.on_core(prepare_fixture)
        runs = []
        for index in range(8):
            key = f"attempt-{index}"
            fx.bank.scripts.append(
                [
                    tool_call(
                        "workflow_start",
                        selection={
                            "workflow_revision_id": revision.workflow_revision_id,
                            "source_record_ids": [task_ref],
                        },
                    ),
                    ["Review this run"],
                ]
            )
            await send(fx, sid, path, key, "Use that workflow")
            operations = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
            proposal = next(row for row in operations if row["client_message_id"] == key)
            applied = await fx.client.post(
                path + "/workflow-operations/" + proposal["command_id"],
                {"choice": "confirm", "expected_revision": proposal["revision"]},
            )
            run_id = applied.json()["operation"]["result_run_id"]
            run = await fx.on_core(
                lambda run_id=run_id: fx.host.context.runtime.finalizer.finalize_failure(
                    run_id, reason="node_failed"
                )
            )
            assert run.status.value == "failed"
            runs.append(run)

        await fx.on_core(
            lambda: setattr(fx.host.context.workflow_drivers, "_ensure_driver", ensure_driver)
        )

        def check_preview_cost(expected):
            chat = fx.host.context.chat
            publication = chat.planning.drafts.management.workflow_publication
            with patch.object(publication, "validate", wraps=publication.validate) as compile_plan:
                summaries = chat.workflow_operations.inspect(
                    sid, WorkflowInspectArgumentsV2(kind="draft")
                )["drafts"]
                assert len(summaries) == expected
                assert len({item["draft_id"] for item in summaries}) == expected
                assert summaries[0].keys() == {
                    "draft_id",
                    "version",
                    "mode",
                    "parent_run_id",
                    "status",
                    "binding_status",
                    "summary",
                }
                assert all(item["mode"] == "repair" for item in summaries)
                assert compile_plan.call_count == 0
                detail = chat.workflow_operations.inspect(
                    sid,
                    WorkflowInspectArgumentsV2(kind="draft", target_id=summaries[-1]["draft_id"]),
                )
                assert detail["admission_digest"]
                assert detail["parent_row_version"] == runs[0].row_version
                assert compile_plan.call_count == 1

        for index, run in enumerate(runs):
            fx.bank.scripts.append(
                [
                    tool_call(
                        "workflow_draft",
                        action="create",
                        mode="repair",
                        parent_run_id=run.workflow_run_id,
                        parent_row_version=run.row_version,
                        source_record_ids=[task_ref],
                        spec={
                            "nodes": [
                                {
                                    "node_id": "repair",
                                    "title": "Check again",
                                    "task": "Audit the results",
                                    "agent": "custom:helper",
                                    "responsibility": "research",
                                    "completion": ["State discrepancies"],
                                }
                            ],
                            "deliverables": ["repair"],
                        },
                    ),
                    ["Review this repair draft"],
                ]
            )
            await send(fx, sid, path, f"repair-{index}", "Prepare a repair for this run")
            if index in {0, 7}:
                await fx.on_core(lambda expected=index + 1: check_preview_cost(expected))
        drafts = await fx.on_core(
            lambda: fx.host.context.chat.workflow_operations.drafts.summaries(sid)
        )
        by_parent = {draft["parent_run_id"]: draft for draft in drafts}
        assert set(by_parent) == {run.workflow_run_id for run in runs}
        unselected = (await fx.client.get(path + "/task-plan")).json()
        assert unselected["binding"] is None
        assert unselected["execution"]["blockers"] == ["select_plan"]
        assert {item["draft_id"] for item in unselected["draft_options"]} == {
            item["draft_id"] for item in drafts
        }
        _, other_path = await new_session(fx, "cmd_other_draft_owner")
        for option in unselected["draft_options"]:
            suffix = "/task-plan/drafts/" + option["draft_id"]
            detail = (await fx.client.get(path + suffix)).json()
            assert detail["draft"]["draft"]["draft_id"] == option["draft_id"]
            assert detail["version"]["node_metadata"]["repair"]["title"] == "Check again"
            history = (await fx.client.get(path + suffix + "/history")).json()
            assert history[0]["source"]["nodes"][0]["node_id"] == "repair"
            assert (await fx.client.get(other_path + suffix)).status == 404
            assert (await fx.client.get(other_path + suffix + "/history")).status == 404
        previous = runs[0]
        repair = by_parent[previous.workflow_run_id]
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "draft_id": repair["draft_id"],
                        "expected_draft_version": repair["version"],
                        "parent_run_id": previous.workflow_run_id,
                        "parent_row_version": previous.row_version,
                    },
                ),
                ["Review the proposed repair"],
            ]
        )
        await send(fx, sid, path, "fix-earlier", "Start the earlier repair")
        operations = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        proposal = next(row for row in operations if row["client_message_id"] == "fix-earlier")
        applied = await fx.client.post(
            path + "/workflow-operations/" + proposal["command_id"],
            {"choice": "confirm", "expected_revision": proposal["revision"]},
        )
        assert applied.status == 200, applied.body
        repaired = applied.json()["operation"]["result_run_id"]
        await wait_for_run(fx.client, repaired, "completed")

        def verify():
            journal = fx.host.context.journal
            new = journal.workflows.get_run(fx.workspace_id, repaired)
            provenance = journal.workflows.get_task_plan_provenance(
                fx.workspace_id, new.workflow_revision_id
            )
            assert provenance.repair_of_run_id == previous.workflow_run_id
            assert new.root_task_run_id != previous.root_task_run_id
            sibling = journal.workflows.planning.binding_for_parent(
                fx.workspace_id, sid, runs[1].workflow_run_id
            )
            assert sibling.current_draft_id == by_parent[runs[1].workflow_run_id]["draft_id"]

        await fx.on_core(verify)
    finally:
        fx.close()


@pytest.mark.parametrize(
    "change",
    [
        "stable",
        "narrow",
        "revoked",
        "compile_error",
        "read_parent",
        "terminal_discard",
        "parent_changed",
    ],
)
async def test_handoff_proposal_rechecks_access_and_replays(tmp_path, monkeypatch, change):
    import asyncio

    from morrow.application.workflows.compiler import WorkflowCompilationError
    from morrow.core.agent_definitions import AgentDefinitionRevocation

    writable_agent = change in {"narrow", "read_parent"}
    narrow_access = change == "narrow"

    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(
            fx, agent=agent_source(access_mode_ceiling="write" if writable_agent else "read")
        )
        sid, path = await new_session(fx)
        objective = (
            "Implement the checklist updates."
            if narrow_access
            else "Audit the checklist. Read-only."
        )
        source = await send(fx, sid, path, "task", objective)
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [source["user_record_id"]],
                    },
                ),
                ["Confirm the run"],
            ]
        )
        await send(fx, sid, path, "start", "Use that workflow")
        (parent_start,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        drivers = fx.host.context.workflow_drivers
        operations = fx.host.context.chat.workflow_operations
        normal_driver = drivers._ensure_driver
        await fx.on_core(lambda: setattr(drivers, "_ensure_driver", lambda _run: None))
        started = await fx.client.post(
            path + "/workflow-operations/" + parent_start["command_id"],
            {"choice": "confirm", "expected_revision": parent_start["revision"]},
        )
        run_id = started.json()["operation"]["result_run_id"]
        run = await wait_for_run(fx.client, run_id, "queued")
        paused = await fx.client.post(
            path + "/workflow-operations",
            {
                "action": "pause",
                "workflow_run_id": run_id,
                "expected_row_version": run["run"]["row_version"],
            },
        )
        assert paused.status == 200, paused.body
        run = (await wait_for_run(fx.client, run_id, "paused"))["run"]
        await fx.on_core(lambda: setattr(drivers, "_ensure_driver", normal_driver))

        change_source = (
            await send(fx, sid, path, "expansion", "Implement a checklist update.")
            if change == "read_parent"
            else source
        )
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_draft",
                    action="create",
                    mode="change",
                    parent_run_id=run_id,
                    parent_row_version=run["row_version"],
                    source_record_ids=[change_source["user_record_id"]],
                    spec={
                        "nodes": [
                            {
                                "node_id": "followup",
                                "title": "Report",
                                "task": "Return findings as JSON",
                                "agent": "custom:helper",
                                "responsibility": "synthesis",
                                "completion": ["Return a JSON report"],
                            }
                        ],
                        "deliverables": ["followup"],
                    },
                ),
                ["Review the change"],
            ]
        )
        await send(fx, sid, path, "change", "Change the remaining plan")
        candidate = await fx.on_core(lambda: selected_draft(operations.drafts, sid))
        assert candidate["candidate"]["stable"]
        assert "followup" in candidate["candidate"]["added_node_ids"]
        if change == "terminal_discard":
            from morrow.core.workflow_operations import WorkflowDraftArguments

            def close_and_repair():
                c = fx.host.context
                c.runtime.transitions.request_resume(run_id, command_id="cmd_failed_after_resume")
                parent = c.runtime.finalizer.finalize_failure(run_id, reason="node_failed")
                args = {
                    "draft_id": candidate["draft_id"],
                    "expected_version": candidate["version"],
                    "parent_run_id": run_id,
                    "parent_row_version": run["row_version"],
                }
                entry = {"interaction_id": "int_terminal_discard"}
                saved = operations.drafts.propose(
                    sid, entry, WorkflowDraftArguments(action="save", **args)
                )
                assert saved["saved_version"] == args["expected_version"]
                discarded = operations.drafts.propose(
                    sid, entry, WorkflowDraftArguments(action="discard", **args)
                )
                assert discarded["binding_status"] == "closed"
                replay = operations.drafts.propose(
                    sid, entry, WorkflowDraftArguments(action="save", **args)
                )
                assert replay["saved_version"] == saved["saved_version"]
                history = operations.drafts.repo.version(
                    fx.workspace_id, saved["draft_id"], saved["saved_version"]
                )
                assert history.source.nodes[0].node_id == "followup"
                with pytest.raises(ApplicationError) as stale:
                    operations.drafts.propose(
                        sid,
                        {"interaction_id": "int_stale_save"},
                        WorkflowDraftArguments(action="save", **args),
                    )
                assert stale.value.code is ApplicationErrorCode.STALE
                repair = operations.drafts.propose(
                    sid,
                    entry,
                    WorkflowDraftArguments(
                        action="create",
                        mode="repair",
                        parent_run_id=run_id,
                        parent_row_version=parent.row_version,
                        source_record_ids=[source["user_record_id"]],
                        spec={
                            "nodes": [
                                {
                                    "node_id": "repair",
                                    "title": "Check again",
                                    "task": "Audit checklist",
                                    "agent": "custom:helper",
                                    "responsibility": "research",
                                    "completion": ["State discrepancies"],
                                }
                            ],
                            "deliverables": ["repair"],
                        },
                    ),
                )
                assert repair["mode"] == "repair"
                assert repair["parent_run_id"] == run_id

            await fx.on_core(close_and_repair)
            return
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "draft_id": candidate["draft_id"],
                        "expected_draft_version": candidate["version"],
                        "parent_run_id": run_id,
                        "parent_row_version": run["row_version"],
                    },
                ),
                ["Confirm the handoff"],
            ]
        )
        await send(fx, sid, path, "handoff", "Adopt that change")
        rows = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        handoff = next(item for item in rows if item["action"] == "apply_change")
        assert handoff["plan_impact"]["added_node_ids"] == ["followup"]
        assert handoff["plan_impact"]["writing_nodes"] == (["followup"] if narrow_access else [])
        assert handoff["access_mode"] == ("write" if narrow_access else "read")
        if narrow_access:
            monkeypatch.setattr(
                "morrow.application.workflows.planning_features.workspace_task_constraints",
                lambda *_: ("Workspace is read-only.",),
            )
        if change == "revoked":

            def revoke():
                c = fx.host.context
                c.journal.transact(
                    lambda _: c.journal.agent_definitions.put_revocation(
                        AgentDefinitionRevocation(
                            workspace_id=fx.workspace_id,
                            version_id=revision.nodes[0].agent_definition_ref.version_id,
                            reason="Fixture revocation",
                            command_id="cmd_revoke_agent_fixture",
                            created_at=c.journal.now(),
                        )
                    )
                )

            await fx.on_core(revoke)
        if change == "compile_error":

            def no_longer_compiles(*args, **kwargs):
                raise WorkflowCompilationError(())

            await fx.on_core(
                lambda: monkeypatch.setattr(
                    fx.host.context.runtime.patches, "apply", no_longer_compiles
                )
            )
        if change == "parent_changed":
            await fx.on_core(
                lambda: fx.host.context.runtime.transitions.request_resume(
                    run_id, command_id="cmd_move_parent"
                )
            )
        endpoint = path + "/workflow-operations/" + handoff["command_id"]
        body = {"choice": "confirm", "expected_revision": handoff["revision"]}
        first, second = await asyncio.gather(
            fx.client.post(endpoint, body), fx.client.post(endpoint, body)
        )
        assert first.status == second.status == 200 and first.json() == second.json(), first.body
        if change in {"narrow", "revoked", "compile_error", "parent_changed"}:
            operation = first.json()["operation"]
            assert operation["state"] == "stale"
            messages = {"compile_error": "compiles", "parent_changed": "parent changed"}
            assert messages.get(change, "followup") in operation["message"]
            assert operation.get("result_run_id") is None
            runs = await fx.on_core(
                lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
            )
            assert [run.workflow_run_id for run in runs] == [run_id]
            if change != "parent_changed":
                assert runs[0].status.value == "paused"
            return
        child_id = first.json()["operation"]["result_run_id"]
        child = (await wait_for_run(fx.client, child_id, "completed"))["run"]
        assert child["parent_run_id"] == run_id
        assert child["root_task_run_id"] == run["root_task_run_id"]
        assert (
            len(
                await fx.on_core(
                    lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
                )
            )
            == 2
        )
    finally:
        fx.close()


async def test_task_sources_distinguish_references_and_conflicting_write_instructions(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        sid, path = await new_session(fx)
        texts = (
            "就用这个工作流。",
            "用这个工作流把缓存模块重构一下",
            "Use that workflow to refactor the cache module.",
            "只读，不要修改文件。",
            "Describe how to refactor the cache module.",
            "把缓存模块重构一下，但不要改任何文件。",
            "先说明原因再修复缓存模块，但请勿改文件。",
            "在 src/cache.py 中修复超时",
            "给 API 增加限流",
            "为解析器编写单测",
            "Can you fix the cache module?",
            "Let's refactor the cache module.",
            "如何给 API 增加限流？",
            "If this is a bug, fix the cache module.",
        )
        sources = [
            (await send(fx, sid, path, f"source-{n}", text))["user_record_id"]
            for n, text in enumerate(texts)
        ]

        def verify():
            operations = fx.host.context.chat.workflow_operations
            with pytest.raises(ApplicationError, match="actual task"):
                operations._contract(sid, sources[:1])
            for index in (1, 2):
                contract = operations._contract(sid, (sources[index], sources[0]))
                assert contract.objective == texts[index]
                assert operations._access(contract) == "write"
                with pytest.raises(ApplicationError) as conflict:
                    operations._contract(sid, (sources[index], sources[3]))
                assert conflict.value.code is ApplicationErrorCode.CONFLICT
            for index in (5, 6):
                with pytest.raises(ApplicationError) as conflict:
                    operations._contract(sid, (sources[index],))
                assert conflict.value.code is ApplicationErrorCode.CONFLICT
            for index in range(7, 12):
                assert operations._access(operations._contract(sid, (sources[index],))) == "write"
            for index in (12, 13):
                assert operations._access(operations._contract(sid, (sources[index],))) == "read"
            readonly = operations._contract(sid, (sources[3], sources[4]))
            assert operations._access(readonly) == "read"

        await fx.on_core(verify)
    finally:
        fx.close()


async def test_draft_summaries_reflect_version_conflicts_and_discard(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from morrow.core.workflow_operations import (
        WorkflowDraftArguments,
        WorkflowDraftTargetArguments,
    )
    from morrow.core.workflows.drafts import WorkflowDraftDiagnostic

    fx = ServerFixture(tmp_path, workflow_mode="3")
    try:
        await publish_pipeline(fx)
        sid, path = await new_session(fx)
        goal = await send(fx, sid, path, "goal", "Audit the checklist. Read-only.")
        service = fx.host.context.chat.workflow_operations
        drafts = service.drafts
        inspect = WorkflowInspectArgumentsV2(kind="draft")

        def spec(title):
            return {
                "nodes": [
                    {
                        "node_id": "audit",
                        "title": title,
                        "task": title,
                        "agent": "custom:helper",
                        "responsibility": "research",
                        "completion": ["List discrepancies"],
                    }
                ],
                "deliverables": ["audit"],
            }

        def submit(identity, args):
            return drafts.propose(
                sid, {"interaction_id": identity}, WorkflowDraftArguments.model_validate(args)
            )

        initial = await fx.host.execute_command(
            lambda: submit(
                "initial",
                {
                    "action": "create",
                    "source_record_ids": [goal["user_record_id"]],
                    "spec": spec("Original review"),
                },
            )
        )
        draft_id = initial["draft_id"]
        targets = {"draft_id": draft_id, "expected_version": 1}

        async def revise(title):
            return await fx.host.execute_command(
                lambda: submit(title, {"action": "revise", **targets, "spec": spec(title)})
            )

        titles = ("Review checkout flow", "Review retry flow")
        outcomes = await asyncio.gather(
            *(revise(title) for title in titles), return_exceptions=True
        )
        winner = next(
            title for title, item in zip(titles, outcomes, strict=True) if isinstance(item, dict)
        )
        (conflict,) = [item for item in outcomes if isinstance(item, ApplicationError)]
        assert conflict.code is ApplicationErrorCode.STALE
        assert (await revise(winner))["version"] == 2

        def check_and_discard():
            def version(number):
                return drafts.repo.version(fx.workspace_id, draft_id, number)

            assert version(1).node_metadata["audit"].title == "Original review"
            assert version(2).node_metadata["audit"].title == winner
            (visible,) = service.inspect(sid, inspect)["drafts"]
            assert visible["version"] == 2
            with monkeypatch.context() as patch:
                patch.setattr(
                    drafts.planning.drafts,
                    "validate",
                    lambda _: (
                        SimpleNamespace(candidate=None),
                        (
                            WorkflowDraftDiagnostic(
                                severity="error", code="invalid_fixture", message="Invalid edit"
                            ),
                        ),
                    ),
                )
                invalid = submit(
                    "invalid",
                    {
                        "action": "revise",
                        **targets,
                        "expected_version": 2,
                        "spec": spec("Invalid edit"),
                    },
                )
            assert invalid["status"] == "invalid" and invalid["blockers"] == ("invalid_draft",)
            (visible,) = service.inspect(sid, inspect)["drafts"]
            assert (visible["version"], visible["status"]) == (3, "invalid")
            with pytest.raises(ApplicationError) as blocked:
                service.propose_draft_start(
                    sid,
                    "goal",
                    WorkflowDraftTargetArguments(draft_id=draft_id, expected_draft_version=3),
                )
            assert blocked.value.code is ApplicationErrorCode.STALE
            discarded = submit("discard", {"action": "discard", **targets, "expected_version": 3})
            assert discarded["binding_status"] == "closed"
            assert service.inspect(sid, inspect)["drafts"] == []
            assert version(2).node_metadata["audit"].title == winner

        await fx.host.execute_command(check_and_discard)
    finally:
        fx.close()


async def test_workflow_draft_errors_guide_single_corrections_in_chat(tmp_path):
    import json

    from morrow.core.models import ToolMessage

    fx = ServerFixture(tmp_path, workflow_mode="3")
    try:
        sid, path = await new_session(fx)
        goal = await send(fx, sid, path, "task", "Audit the checklist. Read-only.")
        sources = [goal["user_record_id"]]
        node = {
            "node_id": "audit",
            "title": "Audit checklist",
            "task": "Compare checklist entries",
            "agent": "preset:explore",
            "responsibility": "research",
            "completion": ["List discrepancies"],
        }
        spec = {"nodes": [node], "deliverables": ["audit"]}
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_draft",
                    action="create",
                    source_record_ids=sources,
                    spec={**spec, "deliverables": ["report"]},
                ),
                tool_call("workflow_draft", action="create", source_record_ids=sources, spec=spec),
                ["Plan created"],
            ]
        )
        await send(fx, sid, path, "create", "Create a draft")
        create_provider = fx.bank.providers[-1]
        (draft,) = await fx.on_core(
            lambda: fx.host.context.chat.workflow_operations.drafts.summaries(sid)
        )
        assert draft["version"] == 1
        kwargs = dict(action="revise", draft_id=draft["draft_id"], expected_version=1, spec=spec)
        fx.bank.scripts.append(
            [
                tool_call("workflow_draft", **kwargs, source_record_ids=sources),
                tool_call("workflow_draft", **kwargs, source_record_ids=[]),
                ["Plan revised"],
            ]
        )
        await send(fx, sid, path, "revise", "Revise the draft")
        revise_provider = fx.bank.providers[-1]
        (draft,) = await fx.on_core(
            lambda: fx.host.context.chat.workflow_operations.drafts.summaries(sid)
        )
        assert draft["version"] == 2

        for provider, reason, field, correction in [
            (create_provider, "unknown_deliverable_node", "spec.deliverables", "node_id"),
            (revise_provider, "unexpected_sources", "source_record_ids", "expected_version"),
        ]:
            previous = provider.stream_calls[1][-1]
            assert isinstance(previous, ToolMessage)
            error = json.loads(previous.content)["error"]
            assert error["code"] == "invalid_arguments"
            assert error["details"] == [{"path": field, "type": reason}]
            assert error["reason"] == reason
            assert correction in error["message"]
            assert (
                "report" not in previous.content and goal["user_record_id"] not in previous.content
            )
            assert json.loads(provider.stream_calls[2][-1].content)["ok"] is True
    finally:
        fx.close()


@pytest.mark.parametrize(
    "changes, reason, path",
    [
        ({"action": "create", "source_record_ids": []}, "missing_sources", "source_record_ids"),
        ({"action": "save", "draft_id": None}, "missing_draft_id", "draft_id"),
        ({"action": "discard", "expected_version": None}, "missing_version", "expected_version"),
        ({"parent_run_id": "wrun_test"}, "missing_parent_version", "parent_row_version"),
        ({"parent_row_version": 1}, "missing_parent_run", "parent_run_id"),
        ({"draft_id": 123, "source_record_ids": ["rec_secret"]}, "validation_failed", "draft_id"),
    ],
)
def test_workflow_draft_error_fields_use_the_frozen_schema_first(changes, reason, path):
    import json

    from morrow.core.workflow_operations import WorkflowDraftArguments
    from morrow.runtime.tool_arguments import (
        PydanticArgumentsValidator,
        ToolArgumentsValidationError,
    )

    args = {"action": "discard", "draft_id": "wdraft_test", "expected_version": 1}
    validator = PydanticArgumentsValidator(WorkflowDraftArguments)
    with pytest.raises(ToolArgumentsValidationError) as exc:
        validator.validate(json.dumps(args | changes))
    assert exc.value.code == reason
    assert exc.value.details[0]["path"] == path


@pytest.mark.parametrize(
    "nodes, deliverables, reason, path",
    [
        (["audit", "audit"], ["audit"], "duplicate_node_id", "spec.nodes"),
        (["audit"], ["audit"], "unknown_dependency_node", "spec.nodes.0.depends_on"),
        (["audit", "report"], ["audit"], "dependency_cycle", "spec.nodes"),
        (["audit"], ["audit"], "validation_failed", "spec.nodes.0"),
    ],
)
def test_workflow_graph_feedback_is_bounded(nodes, deliverables, reason, path):
    import json

    from morrow.core.workflow_operations import WorkflowDraftArguments
    from morrow.runtime.tool_arguments import (
        PydanticArgumentsValidator,
        ToolArgumentsValidationError,
    )

    arguments = {
        "action": "create",
        "source_record_ids": ["rec_original"],
        "spec": {
            "nodes": [
                {
                    "node_id": node,
                    "title": "Review",
                    "task": "Compare",
                    "agent": "preset:explore",
                    "responsibility": "research",
                    "completion": ["X" * 1024] if reason == "validation_failed" else ["Compare"],
                    "depends_on": ["report" if node == "audit" else "audit"],
                }
                for node in nodes
            ],
            "deliverables": deliverables,
        },
    }
    with pytest.raises(ToolArgumentsValidationError) as exc:
        PydanticArgumentsValidator(WorkflowDraftArguments).validate(json.dumps(arguments))
    assert exc.value.code == reason
    assert exc.value.details[0]["path"] == path
    assert "X" * 32 not in (str(exc.value) + str(exc.value.details))


async def test_workflow_draft_does_not_echo_unknown_argument_keys(tmp_path):
    import json

    fx = ServerFixture(tmp_path, workflow_mode="3")
    try:
        sid, path = await new_session(fx)
        await send(fx, sid, path, "goal", "Review these checklist steps.")
        untrusted_key = "do_not_echo_" + "a" * 400
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_draft",
                    action="discard",
                    draft_id="wdraft_fixture",
                    expected_version=1,
                    **{untrusted_key: "untrusted_value"},
                ),
                ["The request used an undeclared field."],
            ]
        )
        await send(fx, sid, path, "review", "Check the plan arguments.")
        result = fx.bank.providers[-1].stream_calls[1][-1].content
        assert "do_not_echo_" not in result and "untrusted_value" not in result
        details = json.loads(result)["error"]["details"]
        assert details == [{"path": "$", "type": "additionalProperties"}]
    finally:
        fx.close()
