"""Metadata OCC, original lifecycle and immutable checkpoint/edit forks."""

from urllib.parse import quote

import pytest

from morrow.core.application import ApplicationError
from test_stage8_chat_submission import drain, new_session
from test_stage8_core_api import ServerFixture


async def test_metadata_search_pin_archive_unarchive_and_default_title(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        assert (await fixture.client.get(path + "/metadata")).json()["title"] == "新对话"
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "hello", "text": "讨论工作区管理"}
        )
        await drain(fixture, sid)
        data = (await fixture.client.get(path + "/metadata")).json()
        assert data["title"] == "讨论工作区管理"
        response = await fixture.on_core(
            lambda: fixture.host.context.api.update_session_metadata(
                sid,
                command_id="cmd_title",
                expected_revision=data["revision"],
                title="项目计划",
                pinned=True,
            )
        )
        assert response.value["pinned"]
        snapshot = (await fixture.client.get(path + "/snapshot")).json()
        assert snapshot["session"]["metadata"]["title"] == "项目计划"
        assert snapshot["session"]["metadata"]["pinned"]
        root = path.rsplit("/", 1)[0]
        page = (
            await fixture.client.get(root + "?search=" + quote("项目") + "&archived=false")
        ).json()
        assert [s["session_id"] for s in page["sessions"]] == [sid]
        with pytest.raises(ApplicationError, match="changed"):
            await fixture.on_core(
                lambda: fixture.host.context.api.update_session_metadata(
                    sid,
                    command_id="cmd_stale",
                    expected_revision=data["revision"],
                    title="stale",
                )
            )
        session = (await fixture.client.get(path)).json()["session"]
        archived = await fixture.client.post(
            path + "/archive",
            {"command_id": "cmd_archive_busy", "expected_updated_at": session["updated_at"]},
        )
        assert archived.status == 400  # Original TaskRun must be closed explicitly.
        await fixture.on_core(
            lambda: fixture.host.context.api.task_cancel(
                session["current_task_run_id"], command_id="cmd_cancel"
            )
        )
        session = (await fixture.client.get(path)).json()["session"]
        archived = await fixture.client.post(
            path + "/archive",
            {"command_id": "cmd_archive", "expected_updated_at": session["updated_at"]},
        )
        assert archived.status == 200, archived.body
        assert (await fixture.client.get(root + "?archived=true")).json()["sessions"][0][
            "session_id"
        ] == sid
        response = await fixture.client.post(
            path + "/unarchive",
            {
                "command_id": "cmd_restore",
                "expected_updated_at": archived.json()["session"]["updated_at"],
            },
        )
        assert response.status == 200, response.body
        assert response.json()["session"]["lifecycle"] == "active"
        assert (await fixture.client.get(path + "/snapshot")).json()["session"][
            "lifecycle"
        ] == "active"
        assert (await fixture.client.get(path + "/metadata")).json()["title"] == "项目计划"
    finally:
        fixture.close()


async def test_checkpoint_fork_and_edit_preserve_source_and_cutoff(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        for i in range(2):
            await fixture.client.post(
                path + "/interactions", {"client_message_id": f"msg-{i}", "text": f"original {i}"}
            )
            await drain(fixture, sid)
        original = (await fixture.client.get(path + "/timeline")).json()
        users = [i for i in original["items"] if i["kind"] == "user_message"]
        response = await fixture.client.post(path + "/fork", {"command_id": "cmd_fork"})
        assert response.status == 200, response.body
        child = response.json()["session"]
        assert child["parent_session_id"] == sid
        fork_path = path.rsplit("/", 1)[0] + "/" + child["session_id"]
        directory = path.rsplit("/", 1)[0]
        (listed_child,) = (
            await fixture.client.get(directory + "?search=" + child["session_id"])
        ).json()["sessions"]
        assert listed_child["parent_session_id"] == sid
        assert listed_child["execution_status"] == "idle"
        assert [
            i["content"]
            for i in (await fixture.client.get(fork_path + "/timeline")).json()["items"]
            if i["kind"] == "user_message"
        ] == ["original 0", "original 1"]
        response = await fixture.client.post(
            path + "/fork",
            {"command_id": "cmd_edit", "edit_record_id": users[1]["source"]["record_id"]},
        )
        assert response.status == 200, response.body
        edited_sid = response.json()["session"]["session_id"]
        edited_path = path.rsplit("/", 1)[0] + "/" + edited_sid
        before = (await fixture.client.get(edited_path + "/timeline")).json()
        assert [i["content"] for i in before["items"] if i["kind"] == "user_message"] == [
            "original 0"
        ]
        await fixture.client.post(
            edited_path + "/interactions", {"client_message_id": "edited", "text": "replacement"}
        )
        await drain(fixture, edited_sid)
        assert (await fixture.client.get(path + "/timeline")).json() == original
        replay = await fixture.client.post(
            path + "/fork",
            {"command_id": "cmd_edit", "edit_record_id": users[1]["source"]["record_id"]},
        )
        assert replay.json()["session"]["session_id"] == edited_sid
        empty = await fixture.client.post(
            path + "/fork",
            {"command_id": "cmd_edit_first", "edit_record_id": users[0]["source"]["record_id"]},
        )
        assert empty.status == 200, empty.body
        assert empty.json()["empty_prefix"] and empty.json()["session"]["parent_session_id"] is None
        _, stranger = await new_session(fixture, "cmd_stranger")
        assert (
            await fixture.client.post(
                stranger + "/fork",
                {"command_id": "cmd_cross", "edit_record_id": users[0]["source"]["record_id"]},
            )
        ).status == 404
    finally:
        fixture.close()


async def test_edit_fork_rejects_workflow_leaf_record_without_side_effects(tmp_path):
    from test_stage8_chat_timeline import indexed_fixture, seed_workflow_leaf

    fixture = await indexed_fixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "root", "text": "根消息"}
        )
        await drain(fixture, sid)
        run_id = await seed_workflow_leaf(fixture, sid, "ses_leafp03", "rec_leafp03", "叶子消息")
        root = path.rsplit("/", 1)[0]
        sessions_before = len((await fixture.client.get(root)).json()["sessions"])

        # The workflow-leaf record is a visible timeline entry but never a
        # legal edit source: the strict ancestry precheck rejects it before
        # any session or checkpoint is created.
        response = await fixture.client.post(
            path + "/fork",
            {"command_id": "cmd_edit_leaf", "edit_record_id": "rec_leafp03"},
        )
        assert response.status == 404, response.body
        assert len((await fixture.client.get(root)).json()["sessions"]) == sessions_before
        assert (await fixture.client.get(path + "/checkpoints")).json()["checkpoints"] == []
        # The leaf body stays readable (read scope), while forking keeps 404.
        assert (await fixture.client.get(path + "/content/rec_leafp03")).json()[
            "content"
        ] == "叶子消息"
        replay = await fixture.client.post(
            path + "/fork",
            {"command_id": "cmd_edit_leaf", "edit_record_id": "rec_leafp03"},
        )
        assert replay.status == 404
        # An active Workflow also blocks a fork from the root's own message.
        view = (await fixture.client.get(path + "/timeline")).json()
        root_record = next(
            i["source"]["record_id"]
            for i in view["items"]
            if i["kind"] == "user_message" and i["source"].get("origin_session_id") == sid
        )
        request = {"command_id": "cmd_edit_root", "edit_record_id": root_record}
        blocked = await fixture.client.post(path + "/fork", request)
        assert blocked.status == 400, blocked.body

        def settle():
            journal = fixture.host.context.journal
            journal.transact(
                lambda txn: txn._backend.executor().execute(
                    "UPDATE workflow_runs SET status='completed' WHERE workflow_run_id=?", (run_id,)
                )
            )

        await fixture.on_core(settle)
        legal = await fixture.client.post(path + "/fork", request)
        assert legal.status == 200, legal.body
        assert len((await fixture.client.get(root)).json()["sessions"]) == sessions_before + 1
    finally:
        fixture.close()


async def test_fork_boundary_preview_counterexample_stale_guard_and_secondary_fork(tmp_path):
    fixture = ServerFixture(
        tmp_path,
        scripts=[
            ["extra init"],
            ["answer 0"],
            ["answer 1"],
            ["answer 2"],
            ["child answer"],
            ["grandchild answer"],
        ],
    )
    try:
        note = fixture.workspace_dir / "note.txt"
        note.write_text("v1", encoding="utf-8")

        sid, path = await new_session(fixture)
        root = path.rsplit("/", 1)[0]

        # Empty session preview is not forkable.
        empty_preview = (await fixture.client.get(path + "/checkpoints")).json()
        assert empty_preview["forkable"] is False
        assert empty_preview["blocked_reason"] == "no_closed_turn"
        assert empty_preview["current_end"] is None
        assert empty_preview["checkpoints"] == []

        # Turn 1: question 0 -> answer 0, then create checkpoint chk_turn1 (source_end_position == 4).
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "m0", "text": "question 0"}
        )
        await drain(fixture, sid)
        chk1 = await fixture.on_core(
            lambda: (
                fixture.host.context.api.create_checkpoint(
                    sid, checkpoint_id="chk_turn1", command_id="cmd_chk_1"
                ).value
            )
        )
        assert chk1.source_end_position == 4

        # Turn 2: question 1 -> answer 1 (timeline has item at order_key[0] == 4).
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "m1", "text": "question 1"}
        )
        await drain(fixture, sid)
        timeline = (await fixture.client.get(path + "/timeline")).json()
        assert any(item["order_key"][0] == 4 for item in timeline["items"])

        # Preview must strictly summarize Turn 1 for chk_turn1 (zero Turn 2 leakage) and Turn 2 for current_end.
        preview = (await fixture.client.get(path + "/checkpoints")).json()
        assert preview["forkable"] is True
        assert preview["blocked_reason"] is None
        assert preview["current_end"]["turn_number"] == 2
        assert preview["current_end"]["summary"] == "answer 1"
        assert preview["current_end"]["summary_role"] == "assistant"
        assert preview["current_end"]["boundary_at"] is not None
        (cp1,) = preview["checkpoints"]
        assert cp1["checkpoint_id"] == "chk_turn1"
        assert cp1["source_end_position"] == 4
        assert cp1["source_end_record_id"] == chk1.source_end_record_id
        assert cp1["turn_number"] == 1
        assert cp1["summary"] == "answer 0"
        assert cp1["summary_role"] == "assistant"
        assert cp1["valid"] is True
        assert cp1["invalid_reason"] is None
        assert cp1["boundary_at"] is not None
        assert cp1["created_at"] == chk1.created_at.isoformat()
        # Preview must not create extra checkpoints.
        assert (
            await fixture.on_core(
                lambda: len(
                    fixture.host.context.journal.list_context_checkpoints(fixture.workspace_id, sid)
                )
            )
            == 1
        )

        # Mutually exclusive fork options rejected cleanly.
        exclusive = await fixture.client.post(
            path + "/fork",
            {
                "command_id": "cmd_exclusive",
                "checkpoint_id": "chk_turn1",
                "expected_end_record_id": preview["current_end"]["record_id"],
            },
        )
        assert exclusive.status == 400

        # Update workspace file v1 -> v2, then concurrently append Turn 3 before tail fork.
        note.write_text("v2", encoding="utf-8")
        stale_expected = preview["current_end"]["record_id"]
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "m2", "text": "question 2"}
        )
        await drain(fixture, sid)
        parent_records_before = await fixture.on_core(
            lambda: fixture.host.context.journal.load_records(fixture.workspace_id, sid)
        )
        sessions_before = len((await fixture.client.get(root)).json()["sessions"])

        # Tail fork with stale expected_end_record_id -> 409 STALE (history_changed), zero side effects.
        stale_res = await fixture.client.post(
            path + "/fork",
            {"command_id": "cmd_stale_tail", "expected_end_record_id": stale_expected},
        )
        assert stale_res.status == 409, stale_res.body
        assert stale_res.json()["error"]["code"] == "stale"
        assert stale_res.json()["error"]["details"] == {"reason": "history_changed"}
        assert len((await fixture.client.get(root)).json()["sessions"]) == sessions_before

        # Old valid checkpoint still forks cleanly at Turn 1.
        fork1 = await fixture.client.post(
            path + "/fork",
            {"command_id": "cmd_fork_cp1", "checkpoint_id": "chk_turn1"},
        )
        assert fork1.status == 200, fork1.body
        child_id = fork1.json()["session"]["session_id"]
        child_path = f"{root}/{child_id}"
        child_users = [
            i["content"]
            for i in (await fixture.client.get(child_path + "/timeline")).json()["items"]
            if i["kind"] == "user_message"
        ]
        assert child_users == ["question 0"]

        # Append a turn in child, then secondary-fork grandchild and first-message edit on child.
        await fixture.client.post(
            child_path + "/interactions", {"client_message_id": "cm0", "text": "child q1"}
        )
        await drain(fixture, child_id)
        child_preview = (await fixture.client.get(child_path + "/checkpoints")).json()
        assert child_preview["forkable"] is True
        assert child_preview["current_end"]["turn_number"] == 2
        grandchild = await fixture.client.post(
            child_path + "/fork",
            {
                "command_id": "cmd_grandchild",
                "expected_end_record_id": child_preview["current_end"]["record_id"],
            },
        )
        assert grandchild.status == 200, grandchild.body
        gc_id = grandchild.json()["session"]["session_id"]
        assert grandchild.json()["session"]["parent_session_id"] == child_id
        assert [
            i["content"]
            for i in (await fixture.client.get(f"{root}/{gc_id}/timeline")).json()["items"]
            if i["kind"] == "user_message"
        ] == ["question 0", "child q1"]

        # First-message edit on child produces empty_prefix=True and parent_session_id=None.
        child_timeline = (await fixture.client.get(child_path + "/timeline")).json()
        first_user_rec = next(
            i["source"]["record_id"] for i in child_timeline["items"] if i["kind"] == "user_message"
        )
        edit_first = await fixture.client.post(
            child_path + "/fork",
            {"command_id": "cmd_child_edit_first", "edit_record_id": first_user_rec},
        )
        assert edit_first.status == 200, edit_first.body
        assert edit_first.json()["empty_prefix"] is True
        assert edit_first.json()["session"]["parent_session_id"] is None

        # Parent records and workspace file v2 are untouched.
        assert (
            await fixture.on_core(
                lambda: fixture.host.context.journal.load_records(fixture.workspace_id, sid)
            )
            == parent_records_before
        )
        assert note.read_text(encoding="utf-8") == "v2"
    finally:
        fixture.close()


async def test_fork_preview_cold_workspace_and_replay_while_parent_busy(tmp_path):
    fixture = ServerFixture(tmp_path, scripts=[["answer 0"]])
    try:
        # Register a second workspace, create a session + checkpoint, then unload it (cold).
        cold_dir = tmp_path / "cold_ws"
        cold_dir.mkdir()
        reg = await fixture.client.post(
            "/v1/workspaces",
            {"command_id": "cmd_reg_cold", "action": "open", "path": str(cold_dir)},
        )
        assert reg.status == 200, reg.body
        cold_wid = reg.json()["workspace"]["workspace_id"]
        cold_sid, cold_path = (
            lambda r: (
                r["session"]["session_id"],
                f"/v1/workspaces/{cold_wid}/sessions/{r['session']['session_id']}",
            )
        )(
            (
                await fixture.client.post(
                    f"/v1/workspaces/{cold_wid}/sessions", {"command_id": "cmd_cold_ses"}
                )
            ).json()["result"]
        )
        await fixture.client.post(
            cold_path + "/interactions", {"client_message_id": "c0", "text": "cold q0"}
        )
        await drain_workspace(fixture, cold_wid, cold_sid)
        await fixture.on_core(
            lambda: fixture.host.context.workspaces.get(cold_wid).api.create_checkpoint(
                cold_sid, checkpoint_id="chk_cold", command_id="cmd_chk_cold"
            )
        )
        await fixture.on_core(lambda: fixture.host.context.workspaces.unload(cold_wid))
        assert await fixture.on_core(
            lambda: cold_wid not in fixture.host.context.workspaces.contexts
        )

        cold_preview_res = await fixture.client.get(cold_path + "/checkpoints")
        assert cold_preview_res.status == 200, cold_preview_res.body
        cold_preview = cold_preview_res.json()
        assert cold_preview["forkable"] is True
        assert cold_preview["current_end"]["turn_number"] == 1
        assert [c["checkpoint_id"] for c in cold_preview["checkpoints"]] == ["chk_cold"]
        # Cold workspace must NOT be loaded into registry.contexts and zero checkpoints added.
        assert await fixture.on_core(
            lambda: cold_wid not in fixture.host.context.workspaces.contexts
        )
        assert (
            await fixture.on_core(
                lambda: len(
                    fixture.host.context.journal.list_context_checkpoints(cold_wid, cold_sid)
                )
            )
            == 1
        )

        # Legacy replay & first-message edit replay work even when parent later becomes busy.
        sid, path = await new_session(fixture, "cmd_hot_ses")
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "h0", "text": "hot q0"}
        )
        await drain(fixture, sid)
        users = [
            i
            for i in (await fixture.client.get(path + "/timeline")).json()["items"]
            if i["kind"] == "user_message"
        ]
        legacy_fork = await fixture.client.post(path + "/fork", {"command_id": "cmd_legacy_replay"})
        assert legacy_fork.status == 200, legacy_fork.body
        legacy_child_id = legacy_fork.json()["session"]["session_id"]

        edit_first = await fixture.client.post(
            path + "/fork",
            {
                "command_id": "cmd_edit_first_replay",
                "edit_record_id": users[0]["source"]["record_id"],
            },
        )
        assert edit_first.status == 200, edit_first.body
        assert edit_first.json()["empty_prefix"] is True
        edit_child_id = edit_first.json()["session"]["session_id"]

        # Simulate parent becoming busy (active driver) after the initial responses.
        import asyncio

        gate = asyncio.Event()
        await fixture.on_core(
            lambda: fixture.host.context.chat.drivers.__setitem__(
                sid, asyncio.create_task(gate.wait())
            )
        )
        try:
            replay_legacy = await fixture.client.post(
                path + "/fork", {"command_id": "cmd_legacy_replay"}
            )
            assert replay_legacy.status == 200, replay_legacy.body
            assert replay_legacy.json()["disposition"] == "replay"
            assert replay_legacy.json()["session"]["session_id"] == legacy_child_id
            assert replay_legacy.json()["empty_prefix"] is False

            replay_edit = await fixture.client.post(
                path + "/fork",
                {
                    "command_id": "cmd_edit_first_replay",
                    "edit_record_id": users[0]["source"]["record_id"],
                },
            )
            assert replay_edit.status == 200, replay_edit.body
            assert replay_edit.json()["disposition"] == "replay"
            assert replay_edit.json()["session"]["session_id"] == edit_child_id
            assert replay_edit.json()["empty_prefix"] is True
            assert replay_edit.json()["session"]["parent_session_id"] is None
        finally:
            await fixture.on_core(
                lambda: (gate.set(), fixture.host.context.chat.drivers.pop(sid, None))
            )
    finally:
        fixture.close()


async def drain_workspace(fixture, wid, sid):
    async def wait():
        import asyncio

        task = fixture.host.context.workspaces.get(wid).chat.drivers.get(sid)
        if task:
            await asyncio.shield(task)

    await fixture.host.execute_preparation(wait)


async def test_all_four_fork_paths_reject_faulty_parent_without_side_effects(tmp_path):
    from morrow.core.domain import DurableConversationRecord, SessionHealth

    fixture = ServerFixture(tmp_path, scripts=[["a0"], ["a1"]])
    try:
        sid, path = await new_session(fixture)
        for idx in range(2):
            await fixture.client.post(
                path + "/interactions", {"client_message_id": f"f-{idx}", "text": f"q-{idx}"}
            )
            await drain(fixture, sid)
        await fixture.on_core(
            lambda: fixture.host.context.journal.transact(
                lambda _txn: fixture.host.context.api.checkpoints.create(
                    sid, source_end_position=4, checkpoint_id="chk_f1"
                )
            )
        )
        timeline = (await fixture.client.get(path + "/timeline")).json()
        users = [i["source"]["record_id"] for i in timeline["items"] if i["kind"] == "user_message"]
        fork_bodies = [
            ("tail", {"command_id": "cmd_rej_tail"}),
            ("checkpoint", {"command_id": "cmd_rej_cp", "checkpoint_id": "chk_f1"}),
            ("edit_second", {"command_id": "cmd_rej_e2", "edit_record_id": users[1]}),
            ("edit_first", {"command_id": "cmd_rej_e1", "edit_record_id": users[0]}),
        ]

        def counts():
            j = fixture.host.context.journal
            ses_count = j._backend.read_one(
                "SELECT COUNT(*) FROM sessions WHERE workspace_id=?", (fixture.workspace_id,)
            )[0]
            cp_count = len(j.list_context_checkpoints(fixture.workspace_id, sid))
            rec_count = j._backend.read_one(
                "SELECT COUNT(*) FROM command_receipts WHERE workspace_id=? AND receipt_kind='application'",
                (fixture.workspace_id,),
            )[0]
            return ses_count, cp_count, rec_count

        # 1. Unhealthy parent
        await fixture.on_core(
            lambda: fixture.host.context.journal.save_session(
                fixture.workspace_id,
                fixture.host.context.journal.get_session(fixture.workspace_id, sid).model_copy(
                    update={"health": SessionHealth.NEEDS_RECOVERY}
                ),
            )
        )
        before = await fixture.on_core(counts)
        for idx, (_label, body) in enumerate(fork_bodies):
            res = await fixture.client.post(
                path + "/fork", {**body, "command_id": f"{body['command_id']}_h_{idx}"}
            )
            assert res.status == 400, (body, res.body)
            assert await fixture.on_core(counts) == before

        # Restore healthy, then 2. Active workflow run
        await fixture.on_core(
            lambda: fixture.host.context.journal.save_session(
                fixture.workspace_id,
                fixture.host.context.journal.get_session(fixture.workspace_id, sid).model_copy(
                    update={"health": SessionHealth.OK}
                ),
            )
        )

        def seed_active_workflow():
            j = fixture.host.context.journal
            ws = fixture.workspace_id

            def w(_):
                ex = j._backend.executor()
                ex.execute(
                    "INSERT OR IGNORE INTO task_runs (task_run_id, session_id, workspace_id, status,"
                    " row_version, attempt, created_at_unix, updated_at_unix)"
                    " VALUES ('task_wf_blk', ?, ?, 'open', 1, 1, 1000, 1000)",
                    (sid, ws),
                )
                ex.execute(
                    "INSERT INTO workflow_revisions (workflow_revision_id, workspace_id,"
                    " workflow_definition_id, revision, content_hash, body_json)"
                    " VALUES ('rev_wf_blk', ?, 'wf_blk', 1, ?, '{}')",
                    (ws, "b" * 64),
                )
                ex.execute(
                    "INSERT INTO workflow_runs (workflow_run_id, workspace_id, workflow_revision_id,"
                    " root_task_run_id, status, lineage_budget_root_run_id, body_json)"
                    " VALUES ('wrun_blk', ?, 'rev_wf_blk', 'task_wf_blk', 'running', 'wrun_blk', '{}')",
                    (ws,),
                )

            j.transact(w)

        await fixture.on_core(seed_active_workflow)
        before = await fixture.on_core(counts)
        for idx, (_label, body) in enumerate(fork_bodies):
            res = await fixture.client.post(
                path + "/fork", {**body, "command_id": f"{body['command_id']}_wf_{idx}"}
            )
            assert res.status == 400, (body, res.body)
            assert await fixture.on_core(counts) == before

        # Complete workflow, then 3. Open trailing turn
        await fixture.on_core(
            lambda: fixture.host.context.journal.transact(
                lambda txn: txn._backend.executor().execute(
                    "UPDATE workflow_runs SET status='completed' WHERE workflow_run_id='wrun_blk'"
                )
            )
        )
        await fixture.on_core(
            lambda: fixture.host.context.journal.append_records(
                fixture.workspace_id,
                (
                    DurableConversationRecord(
                        record_id="rec_open_turn_u",
                        session_id=sid,
                        conversation_position=7,
                        kind="message",
                        payload={"role": "user", "content": "dangling open turn"},
                    ),
                ),
            )
        )
        before = await fixture.on_core(counts)
        for idx, (_label, body) in enumerate(fork_bodies):
            res = await fixture.client.post(
                path + "/fork", {**body, "command_id": f"{body['command_id']}_open_{idx}"}
            )
            assert res.status == 400, (body, res.body)
            assert await fixture.on_core(counts) == before
    finally:
        fixture.close()


async def test_session_detail_lineage_for_active_archived_and_deleted_parent(tmp_path):
    from morrow.core.domain import SessionLifecycle

    fixture = ServerFixture(tmp_path, scripts=[["a0"]])
    try:
        sid, path = await new_session(fixture)
        root = path.rsplit("/", 1)[0]
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "lin-0", "text": "父对话第一问"}
        )
        await drain(fixture, sid)
        parent_detail = (await fixture.client.get(path)).json()
        assert "lineage" not in parent_detail

        forked = await fixture.client.post(path + "/fork", {"command_id": "cmd_lin_fork"})
        assert forked.status == 200, forked.body
        child_id = forked.json()["session"]["session_id"]
        child_path = f"{root}/{child_id}"

        active_detail = (await fixture.client.get(child_path)).json()
        assert active_detail["lineage"] == {
            "parent_session_id": sid,
            "parent_title": "父对话第一问",
            "parent_available": True,
            "parent_archived": False,
            "cut_record_id": active_detail["lineage"]["cut_record_id"],
            "cut_position": 3,
            "checkpoint_id": active_detail["lineage"]["checkpoint_id"],
            "turn_number": 1,
        }

        # Archive parent -> parent_available=True, parent_archived=True
        parent_row = (await fixture.client.get(path)).json()["session"]
        await fixture.on_core(
            lambda: fixture.host.context.api.task_cancel(
                parent_row["current_task_run_id"], command_id="cmd_lin_cancel"
            )
        )
        parent_row = (await fixture.client.get(path)).json()["session"]
        arch = await fixture.client.post(
            path + "/archive",
            {"command_id": "cmd_lin_arch", "expected_updated_at": parent_row["updated_at"]},
        )
        assert arch.status == 200, arch.body
        archived_detail = (await fixture.client.get(child_path)).json()
        assert archived_detail["lineage"]["parent_available"] is True
        assert archived_detail["lineage"]["parent_archived"] is True
        assert archived_detail["lineage"]["parent_title"] == "父对话第一问"
        assert archived_detail["lineage"]["turn_number"] == 1

        # Deleted parent -> degrades cleanly without error
        await fixture.on_core(
            lambda: fixture.host.context.journal.save_session(
                fixture.workspace_id,
                fixture.host.context.journal.get_session(fixture.workspace_id, sid).model_copy(
                    update={"lifecycle": SessionLifecycle.DELETED}
                ),
            )
        )
        deleted_detail = (await fixture.client.get(child_path)).json()
        assert deleted_detail["lineage"]["parent_available"] is False
        assert deleted_detail["lineage"]["parent_archived"] is False
        assert deleted_detail["lineage"]["parent_title"] is None
        assert deleted_detail["lineage"]["turn_number"] is None
    finally:
        fixture.close()


async def test_archive_and_unarchive_replay_before_idle_and_stale_conflict(tmp_path):
    import asyncio
    from unittest.mock import patch

    fixture = ServerFixture(tmp_path, scripts=[["a0"]])
    try:
        sid, path = await new_session(fixture)
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "m-arch", "text": "hello"}
        )
        await drain(fixture, sid)

        session = (await fixture.client.get(path)).json()["session"]
        # First archive with stale timestamp -> 409 STALE before committing anything.
        stale = await fixture.client.post(
            path + "/archive",
            {"command_id": "cmd_arch_stale", "expected_updated_at": "2020-01-01T00:00:00Z"},
        )
        assert stale.status == 409, stale.body

        await fixture.on_core(
            lambda: fixture.host.context.api.task_cancel(
                session["current_task_run_id"], command_id="cmd_cancel_for_arch"
            )
        )
        session = (await fixture.client.get(path)).json()["session"]
        archived = await fixture.client.post(
            path + "/archive",
            {"command_id": "cmd_arch_ok", "expected_updated_at": session["updated_at"]},
        )
        assert archived.status == 200, archived.body
        assert archived.json()["session"]["lifecycle"] == "archived"

        # Reused command_id with different expected_updated_at -> 409 CONFLICT.
        conflict = await fixture.client.post(
            path + "/archive",
            {"command_id": "cmd_arch_ok", "expected_updated_at": "2020-01-01T00:00:00Z"},
        )
        assert conflict.status == 409, conflict.body

        # Simulate session becoming busy (driving + pending) after archive, then replay archive.
        gate = asyncio.Event()
        await fixture.on_core(
            lambda: fixture.host.context.chat.drivers.__setitem__(
                sid, asyncio.create_task(gate.wait())
            )
        )
        try:
            with (
                patch.object(
                    fixture.host.context.chat,
                    "discard_runtime",
                    side_effect=AssertionError("discard_runtime must not run on replay"),
                ),
                patch.object(
                    fixture.host.context.chat.streams,
                    "changed",
                    side_effect=AssertionError("streams.changed must not run on replay"),
                ),
            ):
                replay_arch = await fixture.client.post(
                    path + "/archive",
                    {"command_id": "cmd_arch_ok", "expected_updated_at": session["updated_at"]},
                )
            assert replay_arch.status == 200, replay_arch.body
            assert replay_arch.json()["receipt"]["disposition"] == "replay"
            assert replay_arch.json()["session"]["lifecycle"] == "archived"
        finally:
            await fixture.on_core(
                lambda: (gate.set(), fixture.host.context.chat.drivers.pop(sid, None))
            )

        # Now unarchive on first call, then replay unarchive while busy (driving + queued input).
        archived_updated = archived.json()["session"]["updated_at"]
        unarchived = await fixture.client.post(
            path + "/unarchive",
            {"command_id": "cmd_unarch_ok", "expected_updated_at": archived_updated},
        )
        assert unarchived.status == 200, unarchived.body
        assert unarchived.json()["session"]["lifecycle"] == "active"

        gate2 = asyncio.Event()
        await fixture.on_core(
            lambda: (
                fixture.host.context.chat.drivers.__setitem__(
                    sid, asyncio.create_task(gate2.wait())
                ),
                fixture.host.context.journal.transact(
                    lambda txn: txn._backend.executor().execute(
                        "INSERT INTO chat_interactions"
                        "(interaction_id, workspace_id, session_id, client_message_id,"
                        " request_digest, binding_digest, request_json, binding_json, status)"
                        " VALUES ('int_busy_1', ?, ?, 'cm_busy', ?, ?, '{}', '{}', 'queued')",
                        (fixture.workspace_id, sid, "a" * 64, "b" * 64),
                    )
                ),
            )
        )
        try:
            with (
                patch.object(
                    fixture.host.context.chat,
                    "discard_runtime",
                    side_effect=AssertionError("discard_runtime must not run on replay"),
                ),
                patch.object(
                    fixture.host.context.chat.streams,
                    "changed",
                    side_effect=AssertionError("streams.changed must not run on replay"),
                ),
            ):
                replay_unarch = await fixture.client.post(
                    path + "/unarchive",
                    {"command_id": "cmd_unarch_ok", "expected_updated_at": archived_updated},
                )
            assert replay_unarch.status == 200, replay_unarch.body
            assert replay_unarch.json()["receipt"]["disposition"] == "replay"
            assert replay_unarch.json()["session"]["lifecycle"] == "active"
        finally:
            await fixture.on_core(
                lambda: (
                    gate2.set(),
                    fixture.host.context.chat.drivers.pop(sid, None),
                    fixture.host.context.journal.transact(
                        lambda txn: txn._backend.executor().execute(
                            "DELETE FROM chat_interactions WHERE interaction_id='int_busy_1'"
                        )
                    ),
                )
            )
    finally:
        fixture.close()


async def test_session_actions_cold_safe_and_status_matrix(tmp_path):
    import asyncio

    from morrow.core.domain import SessionHealth, SessionLifecycle, TaskRunStatus

    fixture = ServerFixture(tmp_path, scripts=[["cold answer"], ["hot answer"]])
    try:
        # 1. Cold workspace check: register ws_cold, create session + closed turn, unload it.
        cold_dir = tmp_path / "cold_actions_ws"
        cold_dir.mkdir()
        reg = await fixture.client.post(
            "/v1/workspaces",
            {"command_id": "cmd_reg_cold_act", "action": "open", "path": str(cold_dir)},
        )
        assert reg.status == 200, reg.body
        cold_wid = reg.json()["workspace"]["workspace_id"]
        cold_ses = (
            await fixture.client.post(
                f"/v1/workspaces/{cold_wid}/sessions", {"command_id": "cmd_cold_act_ses"}
            )
        ).json()["result"]["session"]
        cold_sid = cold_ses["session_id"]
        cold_path = f"/v1/workspaces/{cold_wid}/sessions/{cold_sid}"
        await fixture.client.post(
            cold_path + "/interactions", {"client_message_id": "ca0", "text": "cold q"}
        )
        await drain_workspace(fixture, cold_wid, cold_sid)
        await fixture.on_core(lambda: fixture.host.context.workspaces.unload(cold_wid))
        assert await fixture.on_core(
            lambda: cold_wid not in fixture.host.context.workspaces.contexts
        )

        cold_actions_res = await fixture.client.get(cold_path + "/actions")
        assert cold_actions_res.status == 200, cold_actions_res.body
        cold_actions = cold_actions_res.json()
        assert await fixture.on_core(
            lambda: cold_wid not in fixture.host.context.workspaces.contexts
        )
        assert cold_actions["session"]["session_id"] == cold_sid
        assert cold_actions["session"]["metadata"]["title"] == "cold q"
        assert cold_actions["metadata"]["title"] == "cold q"
        assert cold_actions["current_task"]["cancellable"] is True
        assert cold_actions["current_task"]["status"] == "ready_for_acceptance"
        assert cold_actions["driving"] is False
        assert cold_actions["queued_input_count"] == 0
        assert cold_actions["is_user_session"] is True
        assert cold_actions["active_workflow_runs"] == []
        assert cold_actions["actions"]["archive"]["allowed"] is True
        assert cold_actions["actions"]["archive"]["mode"] == "cancel_task_first"
        assert cold_actions["actions"]["unarchive"]["allowed"] is False
        assert cold_actions["actions"]["unarchive"]["reasons"] == [{"code": "not_archived"}]
        assert cold_actions["actions"]["fork"]["allowed"] is True
        assert cold_actions["actions"]["fork"]["mode"] == "direct"

        # 2. Hot workspace status matrix.
        sid, path = await new_session(fixture, "cmd_hot_act_ses")
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "ha0", "text": "hot q"}
        )
        await drain(fixture, sid)

        confirmed = (await fixture.client.get(path + "/actions")).json()
        task = confirmed["current_task"]
        cancel_path = f"/v1/workspaces/{fixture.workspace_id}/tasks/{task['task_run_id']}/cancel"
        guard = {
            "session_id": sid,
            "expected_updated_at": confirmed["session"]["updated_at"],
            "expected_end_record_id": confirmed["session"]["last_record_id"],
        }

        missing_version = await fixture.client.post(
            cancel_path, {"command_id": "cmd_cancel_missing_version", "archive_guard": guard}
        )
        assert missing_version.status == 400, missing_version.body

        # 2a. Driving + queued input -> archive/unarchive/fork blocked with structured reasons.
        gate = asyncio.Event()

        def start_driver():
            fixture.host.context.chat.drivers[sid] = asyncio.create_task(gate.wait())

        def finish_driver():
            gate.set()
            fixture.host.context.chat.drivers.pop(sid, None)

        async def assert_cancel_blocked(activity):
            denied = await fixture.client.post(
                cancel_path,
                {
                    "command_id": f"cmd_cancel_{activity}",
                    "expected_row_version": task["row_version"],
                    "archive_guard": guard,
                },
            )
            assert denied.status == 409, denied.body
            assert (await fixture.client.get(path + "/actions")).json()["current_task"] == task

        # New activity may leave both versions and history unchanged.
        await fixture.on_core(start_driver)
        try:
            await assert_cancel_blocked("driving")
            await fixture.on_core(
                lambda: fixture.host.context.journal.transact(
                    lambda txn: txn._backend.executor().execute(
                        "INSERT INTO chat_interactions"
                        "(interaction_id, workspace_id, session_id, client_message_id,"
                        " request_digest, binding_digest, request_json, binding_json, status)"
                        " VALUES ('int_act_q', ?, ?, 'cm_q', ?, ?, '{}', '{}', 'queued')",
                        (fixture.workspace_id, sid, "c" * 64, "d" * 64),
                    )
                )
            )
            busy_act = (await fixture.client.get(path + "/actions")).json()
            assert busy_act["driving"] is True
            assert busy_act["queued_input_count"] == 1
            assert busy_act["actions"]["archive"]["allowed"] is False
            assert busy_act["actions"]["archive"]["mode"] == "blocked"
            assert {"code": "driving"} in busy_act["actions"]["archive"]["reasons"]
            assert {
                "code": "queued_inputs",
                "count": 1,
            } in busy_act["actions"]["archive"]["reasons"]
            assert busy_act["actions"]["fork"]["allowed"] is False
            assert busy_act["actions"]["fork"]["mode"] == "blocked"

            await fixture.on_core(finish_driver)
            await assert_cancel_blocked("queued")
        finally:
            await fixture.on_core(
                lambda: (
                    finish_driver(),
                    fixture.host.context.journal.transact(
                        lambda txn: txn._backend.executor().execute(
                            "DELETE FROM chat_interactions WHERE interaction_id='int_act_q'"
                        )
                    ),
                )
            )

        # 2b. Failed current task -> task_not_cancellable blocks archive.
        task_id = (await fixture.client.get(path)).json()["session"]["current_task_run_id"]
        await fixture.on_core(
            lambda: (
                fixture.host.context.api.tasks._transition(
                    fixture.host.context.api.get_task(task_id),
                    TaskRunStatus.OPEN,
                    reason="reopen_for_fail",
                    turn_id=None,
                    command_id=None,
                ),
            )
        )
        await fixture.on_core(
            lambda: fixture.host.context.api.tasks.fail(task_id, command_id="cmd_fail_act")
        )
        failed_act = (await fixture.client.get(path + "/actions")).json()
        assert failed_act["current_task"]["status"] == "failed"
        assert failed_act["current_task"]["cancellable"] is False
        assert failed_act["actions"]["archive"]["allowed"] is False
        assert failed_act["actions"]["archive"]["mode"] == "blocked"
        assert failed_act["actions"]["archive"]["reasons"] == [
            {"code": "task_not_cancellable", "status": "failed"}
        ]

        # 2c. Resume and cancel task -> direct archive, then archived state -> unarchive direct & fork direct.
        await fixture.on_core(
            lambda: fixture.host.context.api.task_resume(task_id, command_id="cmd_res_act")
        )
        await fixture.on_core(
            lambda: fixture.host.context.api.task_cancel(task_id, command_id="cmd_can_act")
        )
        direct_act = (await fixture.client.get(path + "/actions")).json()
        assert direct_act["current_task"] is None
        assert direct_act["actions"]["archive"] == {
            "allowed": True,
            "mode": "direct",
            "reasons": [],
            "health_warning": None,
        }

        cur = (await fixture.client.get(path)).json()["session"]
        arch = await fixture.client.post(
            path + "/archive",
            {"command_id": "cmd_arch_act", "expected_updated_at": cur["updated_at"]},
        )
        assert arch.status == 200, arch.body
        archived_act = (await fixture.client.get(path + "/actions")).json()
        assert archived_act["actions"]["archive"]["allowed"] is False
        assert archived_act["actions"]["archive"]["reasons"] == [{"code": "already_archived"}]
        assert archived_act["actions"]["unarchive"]["allowed"] is True
        assert archived_act["actions"]["unarchive"]["mode"] == "direct"
        assert archived_act["actions"]["fork"]["allowed"] is True
        assert archived_act["actions"]["fork"]["mode"] == "direct"

        # 2d. Unhealthy (even when archived) -> health_warning blocks archive, unarchive, fork.
        await fixture.on_core(
            lambda: fixture.host.context.journal.save_session(
                fixture.workspace_id,
                fixture.host.context.journal.get_session(fixture.workspace_id, sid).model_copy(
                    update={"health": SessionHealth.NEEDS_RECOVERY}
                ),
            )
        )
        unhealthy_act = (await fixture.client.get(path + "/actions")).json()
        for key in ("archive", "unarchive", "fork"):
            assert unhealthy_act["actions"][key]["allowed"] is False
            assert unhealthy_act["actions"][key]["mode"] == "blocked"
            assert unhealthy_act["actions"][key]["reasons"] == [{"code": "health_needs_recovery"}]
            assert unhealthy_act["actions"][key]["health_warning"]

        # 2e. Active workflow & execution session.
        await fixture.on_core(
            lambda: fixture.host.context.journal.save_session(
                fixture.workspace_id,
                fixture.host.context.journal.get_session(fixture.workspace_id, sid).model_copy(
                    update={"health": SessionHealth.OK, "lifecycle": SessionLifecycle.ACTIVE}
                ),
            )
        )

        def seed_workflow_and_exec():
            from morrow.core.workflows.contracts import ArtifactBinding, ContractRef
            from morrow.core.workflows.definitions import WorkflowBudget
            from morrow.core.workflows.runs import WorkflowRun, WorkflowStatus

            j = fixture.host.context.journal
            ws = fixture.workspace_id
            run = WorkflowRun(
                workflow_run_id="wrun_act_1",
                workspace_id=ws,
                workflow_revision_id="wrev_act_wf",
                root_task_run_id="task_act_wf",
                status=WorkflowStatus.RUNNING,
                started_at=j.now(),
                budget_snapshot=WorkflowBudget(
                    max_agent_generation_requests=1,
                    default_node_max_agent_generation_requests=1,
                    admission_timeout_seconds=300,
                    max_concurrency=1,
                ),
                input_artifacts=(
                    ArtifactBinding(
                        name="task",
                        artifact_id="art_act_1",
                        contract=ContractRef(kind="TaskContract"),
                    ),
                ),
                lineage_budget_root_run_id="wrun_act_1",
            )

            def w(_):
                ex = j._backend.executor()
                ex.execute(
                    "INSERT OR IGNORE INTO task_runs (task_run_id, session_id, workspace_id, status,"
                    " row_version, attempt, created_at_unix, updated_at_unix)"
                    " VALUES ('task_act_wf', ?, ?, 'open', 1, 1, 1000, 1000)",
                    (sid, ws),
                )
                ex.execute(
                    "INSERT INTO workflow_revisions (workflow_revision_id, workspace_id,"
                    " workflow_definition_id, revision, content_hash, body_json)"
                    " VALUES ('wrev_act_wf', ?, 'wf_act', 1, ?, '{}')",
                    (ws, "e" * 64),
                )
                ex.execute(
                    "INSERT INTO workflow_runs (workflow_run_id, workspace_id, workflow_revision_id,"
                    " root_task_run_id, status, lineage_budget_root_run_id, body_json)"
                    " VALUES ('wrun_act_1', ?, 'wrev_act_wf', 'task_act_wf', 'running', 'wrun_act_1', ?)",
                    (ws, run.model_dump_json()),
                )
                ex.execute(
                    "INSERT INTO sessions (session_id, workspace_id, conversation_position, lifecycle, health,"
                    " created_at_unix, updated_at_unix)"
                    " VALUES ('ses_exec_act', ?, 0, 'active', 'ok', 1000, 1000)",
                    (ws,),
                )
                ex.execute(
                    "INSERT INTO task_runs (task_run_id, session_id, workspace_id, status,"
                    " row_version, attempt, created_at_unix, updated_at_unix, purpose)"
                    " VALUES ('task_exec_leaf', 'ses_exec_act', ?, 'open', 1, 1, 1000, 1000, 'workflow_node')",
                    (ws,),
                )

            j.transact(w)

        await fixture.on_core(seed_workflow_and_exec)
        wf_act = (await fixture.client.get(path + "/actions")).json()
        assert wf_act["is_user_session"] is True
        assert wf_act["active_workflow_runs"] == [
            {"workflow_run_id": "wrun_act_1", "status": "running"}
        ]
        assert wf_act["actions"]["archive"]["allowed"] is False
        assert {"code": "active_workflow", "count": 1} in wf_act["actions"]["archive"]["reasons"]
        assert wf_act["actions"]["fork"]["allowed"] is False
        assert {"code": "active_workflow", "count": 1} in wf_act["actions"]["fork"]["reasons"]

        exec_act = (
            await fixture.client.get(
                f"/v1/workspaces/{fixture.workspace_id}/sessions/ses_exec_act/actions"
            )
        ).json()
        assert exec_act["is_user_session"] is False
        assert exec_act["actions"]["archive"]["allowed"] is False
        assert exec_act["actions"]["archive"]["reasons"] == [{"code": "execution_session"}]
        assert exec_act["actions"]["fork"]["allowed"] is False
        assert exec_act["actions"]["fork"]["reasons"] == [{"code": "execution_session"}]

        # Missing session -> 404.
        missing_act = await fixture.client.get(
            f"/v1/workspaces/{fixture.workspace_id}/sessions/ses_does_not_exist/actions"
        )
        assert missing_act.status == 404
    finally:
        fixture.close()


async def test_command_receipt_cold_safe_isolated_and_non_sensitive(tmp_path):
    fixture = ServerFixture(tmp_path, scripts=[["secret answer sk-1234567890abcdef"]])
    try:
        # Register ws_other, run a session + fork, then unload ws_other (cold).
        other_dir = tmp_path / "other_cmd_ws"
        other_dir.mkdir()
        reg = await fixture.client.post(
            "/v1/workspaces",
            {"command_id": "cmd_reg_other_receipt", "action": "open", "path": str(other_dir)},
        )
        assert reg.status == 200, reg.body
        other_wid = reg.json()["workspace"]["workspace_id"]
        other_sid = (
            await fixture.client.post(
                f"/v1/workspaces/{other_wid}/sessions", {"command_id": "cmd_other_ses"}
            )
        ).json()["result"]["session"]["session_id"]
        other_path = f"/v1/workspaces/{other_wid}/sessions/{other_sid}"
        await fixture.client.post(
            other_path + "/interactions",
            {"client_message_id": "o0", "text": "private body text"},
        )
        await drain_workspace(fixture, other_wid, other_sid)
        fork_res = await fixture.client.post(other_path + "/fork", {"command_id": "cmd_other_fork"})
        assert fork_res.status == 200, fork_res.body
        child_id = fork_res.json()["session"]["session_id"]

        await fixture.on_core(lambda: fixture.host.context.workspaces.unload(other_wid))
        assert await fixture.on_core(
            lambda: other_wid not in fixture.host.context.workspaces.contexts
        )

        # Cold-safe lookup returns only non-sensitive receipt fields.
        lookup = await fixture.client.get(f"/v1/workspaces/{other_wid}/commands/cmd_other_fork")
        assert lookup.status == 200, lookup.body
        body = lookup.json()
        assert body["found"] is True
        assert set(body["receipt"]) == {
            "command_id",
            "operation",
            "result_kind",
            "result_id",
            "session_id",
            "row_version",
            "created_at",
        }
        assert body["receipt"]["command_id"] == "cmd_other_fork"
        assert body["receipt"]["operation"] == "chat_fork"
        assert body["receipt"]["result_kind"] == "session"
        assert body["receipt"]["result_id"] == child_id
        assert body["receipt"]["session_id"] == other_sid
        assert b"private body text" not in lookup.body
        assert b"sk-1234567890abcdef" not in lookup.body
        assert await fixture.on_core(
            lambda: other_wid not in fixture.host.context.workspaces.contexts
        )

        # Workspace isolation: default workspace cannot read ws_other's receipt.
        cross = await fixture.client.get(
            f"/v1/workspaces/{fixture.workspace_id}/commands/cmd_other_fork"
        )
        assert cross.status == 200
        assert cross.json() == {"found": False, "receipt": None}

        # Disallowed workspace-admin operation (written on default workspace) is NOT exposed.
        admin_lookup = await fixture.client.get(
            f"/v1/workspaces/{fixture.workspace_id}/commands/cmd_reg_other_receipt"
        )
        assert admin_lookup.status == 200
        assert admin_lookup.json() == {"found": False, "receipt": None}

        # Unknown command_id -> found=False.
        unknown = await fixture.client.get(f"/v1/workspaces/{other_wid}/commands/cmd_unknown_xyz")
        assert unknown.status == 200
        assert unknown.json() == {"found": False, "receipt": None}
    finally:
        fixture.close()


async def test_cross_workspace_task_cancel_with_archive_guard_and_archive(tmp_path):
    fixture = ServerFixture(tmp_path, scripts=[["reply 0"], ["reply 1"]])
    try:
        # Keep default workspace active while operating on a second workspace.
        _default_sid, _ = await new_session(fixture, "cmd_def_ses")

        other_dir = tmp_path / "other_cancel_ws"
        other_dir.mkdir()
        reg = await fixture.client.post(
            "/v1/workspaces",
            {"command_id": "cmd_reg_cancel_ws", "action": "open", "path": str(other_dir)},
        )
        assert reg.status == 200, reg.body
        other_wid = reg.json()["workspace"]["workspace_id"]
        created = (
            await fixture.client.post(
                f"/v1/workspaces/{other_wid}/sessions", {"command_id": "cmd_other_ses_cancel"}
            )
        ).json()["result"]["session"]
        other_sid = created["session_id"]
        other_path = f"/v1/workspaces/{other_wid}/sessions/{other_sid}"
        await fixture.client.post(
            other_path + "/interactions", {"client_message_id": "m0", "text": "first turn"}
        )
        await drain_workspace(fixture, other_wid, other_sid)

        session_info = (await fixture.client.get(other_path)).json()["session"]
        task_id = session_info["current_task_run_id"]
        task_info = (
            await fixture.client.get(f"/v1/workspaces/{other_wid}/tasks/{task_id}")
        ).json()["task"]
        end_rec_id = await fixture.on_core(
            lambda: (
                fixture.host.context.journal.load_effective_records(other_wid, other_sid)[
                    -1
                ].record_id
            )
        )

        # 1. Stale session.updated_at -> 409 STALE without cancelling task.
        stale_ts = await fixture.client.post(
            f"/v1/workspaces/{other_wid}/tasks/{task_id}/cancel",
            {
                "command_id": "cmd_cancel_stale_ts",
                "expected_row_version": task_info["row_version"],
                "archive_guard": {
                    "session_id": other_sid,
                    "expected_updated_at": "2020-01-01T00:00:00Z",
                    "expected_end_record_id": end_rec_id,
                },
            },
        )
        assert stale_ts.status == 409, stale_ts.body
        assert (await fixture.client.get(f"/v1/workspaces/{other_wid}/tasks/{task_id}")).json()[
            "task"
        ]["status"] == "ready_for_acceptance"

        # 2. Stale expected_end_record_id -> 409 STALE without cancelling task.
        stale_end = await fixture.client.post(
            f"/v1/workspaces/{other_wid}/tasks/{task_id}/cancel",
            {
                "command_id": "cmd_cancel_stale_end",
                "expected_row_version": task_info["row_version"],
                "archive_guard": {
                    "session_id": other_sid,
                    "expected_updated_at": session_info["updated_at"],
                    "expected_end_record_id": "rec_wrong_end",
                },
            },
        )
        assert stale_end.status == 409, stale_end.body
        assert (await fixture.client.get(f"/v1/workspaces/{other_wid}/tasks/{task_id}")).json()[
            "task"
        ]["status"] == "ready_for_acceptance"

        # 3. Concurrent message append advances end_record_id and session.updated_at -> old guard is 409 STALE.
        await fixture.client.post(
            other_path + "/interactions", {"client_message_id": "m1", "text": "second turn"}
        )
        await drain_workspace(fixture, other_wid, other_sid)
        concurrent_guard_fail = await fixture.client.post(
            f"/v1/workspaces/{other_wid}/tasks/{task_id}/cancel",
            {
                "command_id": "cmd_cancel_concurrent",
                "expected_row_version": task_info["row_version"],
                "archive_guard": {
                    "session_id": other_sid,
                    "expected_updated_at": session_info["updated_at"],
                    "expected_end_record_id": end_rec_id,
                },
            },
        )
        assert concurrent_guard_fail.status == 409, concurrent_guard_fail.body
        latest_task = (
            await fixture.client.get(f"/v1/workspaces/{other_wid}/tasks/{task_id}")
        ).json()["task"]
        assert latest_task["status"] == "ready_for_acceptance"

        # The sidebar has only /actions, without the active chat's checkpoint preview.
        actions = (await fixture.client.get(other_path + "/actions")).json()
        latest_session = actions["session"]
        assert actions["actions"]["archive"]["mode"] == "cancel_task_first"
        latest_end_id = await fixture.on_core(
            lambda: (
                fixture.host.context.journal.load_effective_records(other_wid, other_sid)[
                    -1
                ].record_id
            )
        )
        assert latest_session.get("last_record_id") == latest_end_id
        guard = {
            "session_id": other_sid,
            "expected_updated_at": latest_session["updated_at"],
            "expected_end_record_id": latest_session["last_record_id"],
        }
        cancel_res = await fixture.client.post(
            f"/v1/workspaces/{other_wid}/tasks/{task_id}/cancel",
            {
                "command_id": "cmd_cancel_guarded",
                "expected_row_version": latest_task["row_version"],
                "archive_guard": guard,
            },
        )
        assert cancel_res.status == 200, cancel_res.body
        cancel_json = cancel_res.json()
        assert cancel_json["receipt"]["disposition"] == "accepted"
        assert cancel_json["result"]["task"]["status"] == "cancelled"
        precondition = cancel_json["result"]["archive_precondition"]
        assert precondition["session_id"] == other_sid
        assert precondition["end_record_id"] == latest_end_id
        # Retry compares the version to the refreshed actions response verbatim.
        updated_actions = await fixture.client.get(other_path + "/actions")
        assert updated_actions.status == 200
        assert precondition["updated_at"] == updated_actions.json()["session"]["updated_at"]

        # 5. Replay of guarded cancel returns NO archive_precondition; mismatched guard -> 409 CONFLICT.
        replay_cancel = await fixture.client.post(
            f"/v1/workspaces/{other_wid}/tasks/{task_id}/cancel",
            {
                "command_id": "cmd_cancel_guarded",
                "expected_row_version": latest_task["row_version"],
                "archive_guard": guard,
            },
        )
        assert replay_cancel.status == 200, replay_cancel.body
        assert replay_cancel.json()["receipt"]["disposition"] == "replay"
        assert "archive_precondition" not in replay_cancel.json()["result"]

        mismatch_cancel = await fixture.client.post(
            f"/v1/workspaces/{other_wid}/tasks/{task_id}/cancel",
            {
                "command_id": "cmd_cancel_guarded",
                "expected_row_version": latest_task["row_version"],
            },
        )
        assert mismatch_cancel.status == 409, mismatch_cancel.body

        # 6. Subsequent archive using archive_precondition.updated_at succeeds.
        archive_res = await fixture.client.post(
            other_path + "/archive",
            {
                "command_id": "cmd_arch_after_cancel",
                "expected_updated_at": precondition["updated_at"],
            },
        )
        assert archive_res.status == 200, archive_res.body
        assert archive_res.json()["session"]["lifecycle"] == "archived"

        # 6b. Newer task replacing current_task_run_id causes 409 STALE without cancelling either task.
        new_task_sid = (
            await fixture.client.post(
                f"/v1/workspaces/{other_wid}/sessions", {"command_id": "cmd_other_new_task_ses"}
            )
        ).json()["result"]["session"]["session_id"]
        t1 = (
            await fixture.client.post(
                f"/v1/workspaces/{other_wid}/tasks",
                {"command_id": "cmd_other_t1", "session_id": new_task_sid},
            )
        ).json()["result"]["task"]
        s1 = (
            await fixture.client.get(f"/v1/workspaces/{other_wid}/sessions/{new_task_sid}")
        ).json()["session"]
        t2 = (
            await fixture.client.post(
                f"/v1/workspaces/{other_wid}/tasks",
                {"command_id": "cmd_other_t2", "session_id": new_task_sid},
            )
        ).json()["result"]["task"]
        stale_task_ptr = await fixture.client.post(
            f"/v1/workspaces/{other_wid}/tasks/{t1['task_run_id']}/cancel",
            {
                "command_id": "cmd_cancel_old_t1",
                "expected_row_version": t1["row_version"],
                "archive_guard": {
                    "session_id": new_task_sid,
                    "expected_updated_at": s1["updated_at"],
                    "expected_end_record_id": None,
                },
            },
        )
        assert stale_task_ptr.status == 409, stale_task_ptr.body
        assert (
            await fixture.client.get(f"/v1/workspaces/{other_wid}/tasks/{t2['task_run_id']}")
        ).json()["task"]["status"] == "open"

        # 7. Legacy cancel without archive_guard preserves legacy response & digest.
        legacy_sid = (
            await fixture.client.post(
                f"/v1/workspaces/{other_wid}/sessions", {"command_id": "cmd_other_legacy"}
            )
        ).json()["result"]["session"]["session_id"]
        legacy_task = (
            await fixture.client.post(
                f"/v1/workspaces/{other_wid}/tasks",
                {"command_id": "cmd_other_legacy_task", "session_id": legacy_sid},
            )
        ).json()["result"]["task"]
        legacy_cancel = await fixture.client.post(
            f"/v1/workspaces/{other_wid}/tasks/{legacy_task['task_run_id']}/cancel",
            {
                "command_id": "cmd_other_legacy_cancel",
                "expected_row_version": legacy_task["row_version"],
            },
        )
        assert legacy_cancel.status == 200, legacy_cancel.body
        assert set(legacy_cancel.json()["result"]) == {"task"}
        assert legacy_cancel.json()["result"]["task"]["status"] == "cancelled"
    finally:
        fixture.close()
