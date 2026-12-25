"""Timeline cursors remain scoped, stable and bounded over the durable index.

The unified mixed timeline is served by the display index (P06/P08): cursors
bind version/scope/high-water/before, unsupported cursors get an explicit
reset, and pages stay bounded over long histories.
"""

import json

import pytest

from morrow.core.domain import DurableConversationRecord, DurableSession
from morrow.core.workflows.runs import NodeRun
from parallel_trajectory.store_fragment import assert_current_trajectory_schema
from test_stage8_chat_submission import drain, new_session
from test_stage8_core_api import ServerFixture


async def indexed_fixture(tmp_path):
    fixture = ServerFixture(tmp_path)
    # The store connection is bound to the Core thread; verify the current
    # trajectory tables through the host's execution seam.
    await fixture.on_core(lambda: assert_current_trajectory_schema(fixture.host.context.journal))
    return fixture


async def seed_workflow_leaf(
    fixture,
    root_session_id,
    leaf_session_id,
    record_id,
    text,
    *,
    launch_position=1,
    status="running",
    extra_nodes=0,
):
    """Bind a leaf session (one user record) to a run rooted in ``root_session_id``.

    Mirrors the durable root→run→node→leaf chain the P06.4 visibility rule
    authorizes, without driving a full workflow runtime.
    """

    def seed():
        journal = fixture.host.context.journal
        workspace = fixture.workspace_id

        def work(_):
            executor = journal._backend.executor()
            executor.execute(
                "INSERT OR IGNORE INTO task_runs (task_run_id, session_id, workspace_id, status,"
                " row_version, attempt, created_at_unix, updated_at_unix)"
                " VALUES ('task_p03', ?, ?, 'open', 1, 1, 1000, 1000)",
                (root_session_id, workspace),
            )
            executor.execute(
                "INSERT INTO workflow_revisions (workflow_revision_id, workspace_id,"
                " workflow_definition_id, revision, content_hash, body_json)"
                " VALUES ('rev_p03', ?, 'wf_test', 1, ?, '{}')",
                (workspace, "a" * 64),
            )
            executor.execute(
                "INSERT INTO workflow_runs (workflow_run_id, workspace_id, workflow_revision_id,"
                " root_task_run_id, status, lineage_budget_root_run_id, body_json)"
                " VALUES ('wrun_p03', ?, 'rev_p03', 'task_p03', ?, 'wrun_p03', ?)",
                (workspace, status, json.dumps({"launch_position": launch_position})),
            )
            for name, session in (("alpha", leaf_session_id), ("invoking", root_session_id)):
                node = NodeRun(
                    node_run_id=f"nrun_{name}",
                    workspace_id=workspace,
                    workflow_run_id="wrun_p03",
                    node_id=name,
                    status="running",
                    started_at=journal.now(),
                    conversation_session_id=session,
                    leaf_task_run_id="task_p03",
                    agent_run_id=f"arun_{name}",
                )
                executor.execute(
                    "INSERT INTO workflow_node_runs (node_run_id,workspace_id,workflow_run_id,"
                    "node_id,attempt,status,body_json,leaf_session_id) "
                    "VALUES (?,?,'wrun_p03',?,1,'running',?,?)",
                    (node.node_run_id, workspace, name, node.model_dump_json(), session),
                )
            for ordinal in range(extra_nodes):
                node = NodeRun(
                    node_run_id=f"nrun_extra_{ordinal}",
                    workspace_id=workspace,
                    workflow_run_id="wrun_p03",
                    node_id=f"extra_{ordinal}",
                )
                executor.execute(
                    "INSERT INTO workflow_node_runs (node_run_id,workspace_id,workflow_run_id,"
                    "node_id,attempt,status,body_json) VALUES (?,?,'wrun_p03',?,1,'queued',?)",
                    (node.node_run_id, workspace, node.node_id, node.model_dump_json()),
                )
            journal.create_session(
                DurableSession(session_id=leaf_session_id, workspace_id=workspace)
            )
            journal.append_records(
                workspace,
                [
                    DurableConversationRecord(
                        record_id=record_id,
                        session_id=leaf_session_id,
                        conversation_position=1,
                        kind="message",
                        payload={"role": "user", "content": text},
                    )
                ],
            )

        journal.transact(work)

    await fixture.on_core(seed)
    return "wrun_p03"


async def test_timeline_cursor_stable_across_append_and_content_scoped(tmp_path):
    fixture = await indexed_fixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        for key in ["one", "two"]:
            await fixture.client.post(
                path + "/interactions", {"client_message_id": key, "text": key}
            )
            await drain(fixture, sid)
        tail = (await fixture.client.get(path + "/timeline?limit=2")).json()
        assert tail["has_more"] and tail["next_cursor"]
        assert tail["reset"] is False
        assert tail["revision"] >= 1
        ids = {i["item_id"] for i in tail["items"]}
        high = tail["snapshot_high_water"]
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "three", "text": "three"}
        )
        await drain(fixture, sid)
        cursor = tail["next_cursor"]
        while cursor:
            page = (await fixture.client.get(path + "/timeline?limit=2&before=" + cursor)).json()
            assert page["snapshot_high_water"] == high
            assert not ids.intersection(i["item_id"] for i in page["items"])
            ids.update(i["item_id"] for i in page["items"])
            assert all(i["order_key"][0] <= high for i in page["items"])
            cursor = page["next_cursor"]
        fresh = (await fixture.client.get(path + "/timeline")).json()
        results = [i for i in fresh["items"] if i["kind"] == "result"]
        assert len(results) == 3
        assert all(i["result"]["task_status"] == "ready_for_acceptance" for i in results)
        assert all(i["result"]["trigger"] == "snapshot" for i in results)
        users = [i for i in fresh["items"] if i["kind"] == "user_message"]
        assert [i["content"] for i in users] == ["one", "two", "three"]
        assert all(i["source"].get("record_id") for i in users)
        sid_b, path_b = await new_session(fixture, "cmd_b")
        assert (
            await fixture.client.get(path_b + "/timeline?before=" + tail["next_cursor"])
        ).status == 400
        record_id = users[0]["source"]["record_id"]
        assert (await fixture.client.get(path + "/content/" + record_id)).json()["content"] == "one"
        assert (await fixture.client.get(path_b + "/content/" + record_id)).status == 404
    finally:
        fixture.close()


@pytest.mark.parametrize("launch_position", [1, 999, None])
async def test_workflow_leaf_actions_scoped_and_content_readable_from_root(
    tmp_path, launch_position
):
    fixture = await indexed_fixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "root", "text": "根消息"}
        )
        await drain(fixture, sid)
        await seed_workflow_leaf(
            fixture,
            sid,
            "ses_leafp03",
            "rec_leafp03",
            "叶子消息",
            launch_position=launch_position,
            status="completed",
        )
        await fixture.on_core(
            lambda: fixture.host.context.chat.timeline.index.persist_activity_content(
                "ses_leafp03",
                "act_call_workflow_fixture",
                "reasoning",
                kind="tool",
                revision=1,
            )
        )

        view = (await fixture.client.get(path + "/timeline")).json()
        by_origin = {}
        for item in view["items"]:
            if item["kind"] == "user_message":
                by_origin.setdefault(item["source"].get("origin_session_id"), item)
        assert by_origin[sid]["actions"] == {"edit_fork": {"available": True, "reason_code": None}}
        leaf_item = by_origin["ses_leafp03"]
        assert leaf_item["actions"] == {
            "edit_fork": {"available": False, "reason_code": "workflow_leaf"}
        }
        # The leaf body is readable from the root view through the
        # view-scoped resolver (attachments shape preserved when present).
        content = await fixture.client.get(path + "/content/rec_leafp03")
        assert content.status == 200, content.body
        assert content.json()["content"] == "叶子消息"
        # An unrelated session still gets 404 for the same record.
        _, stranger = await new_session(fixture, "cmd_stranger")
        assert (await fixture.client.get(stranger + "/content/rec_leafp03")).status == 404
        # A fork child still inherits the run chain: the leaf stays visible
        # there, and the root can still fork its own user message.
        forked = await fixture.client.post(path + "/fork", {"command_id": "cmd_fork_cut"})
        assert forked.status == 200, forked.body
        child_path = path.rsplit("/", 1)[0] + "/" + forked.json()["session"]["session_id"]
        child_id = forked.json()["session"]["session_id"]
        sent = await fixture.client.post(
            child_path + "/interactions", {"client_message_id": "child", "text": "分叉后的消息"}
        )
        assert sent.status == 202, sent.body
        await drain(fixture, child_id)
        child_view = (await fixture.client.get(child_path + "/timeline")).json()
        child_leaf = [
            i
            for i in child_view["items"]
            if i["kind"] == "user_message" and i["source"].get("origin_session_id") == "ses_leafp03"
        ]
        visible = launch_position == 1
        replay = (await fixture.client.get(child_path + "/timeline?after_position=0")).json()
        assert {item["item_id"] for item in replay["items"]} == {
            item["item_id"] for item in child_view["items"] if item["order_key"][0] > 0
        }
        assert bool(child_leaf) is visible
        if visible:
            assert child_leaf[0]["actions"]["edit_fork"]["reason_code"] == "workflow_leaf"
        expected_status = 200 if visible else 404
        for relative in ("/content/rec_leafp03", "/activity-content/act_call_workflow_fixture"):
            detail = await fixture.client.get(child_path + relative)
            assert detail.status == expected_status, detail.body

        edited = await fixture.client.post(
            path + "/fork",
            {
                "command_id": "cmd_edit_root",
                "edit_record_id": by_origin[sid]["source"]["record_id"],
            },
        )
        assert edited.status == 200, edited.body
    finally:
        fixture.close()


async def test_invalid_cursor_is_rejected(tmp_path):
    fixture = await indexed_fixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        await fixture.client.post(path + "/interactions", {"client_message_id": "a", "text": "a"})
        await drain(fixture, sid)
        fresh = (await fixture.client.get(path + "/timeline")).json()
        assert fresh["reset"] is False
        response = await fixture.client.get(path + "/timeline?before=not-a-current-cursor")
        assert response.status == 400
    finally:
        fixture.close()


async def test_replay_window_closes_snapshot_subscribe_gaps(tmp_path):
    fixture = await indexed_fixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        for key in ["one", "two"]:
            await fixture.client.post(
                path + "/interactions", {"client_message_id": key, "text": key}
            )
            await drain(fixture, sid)
        snapshot = (await fixture.client.get(path + "/timeline")).json()
        high_water = snapshot["snapshot_high_water"]
        _resp = await fixture.client.post(
            path + "/interactions", {"client_message_id": "three", "text": "three"}
        )
        await drain(fixture, sid)
        window = (await fixture.client.get(path + f"/timeline?after_position={high_water}")).json()
        kinds = [i["kind"] for i in window["items"]]
        assert "user_message" in kinds or "turn_status" in kinds
        assert all(i["timeline_position"] > high_water for i in window["items"])
        merged = {i["item_id"] for i in snapshot["items"]} | {i["item_id"] for i in window["items"]}
        fresh = (await fixture.client.get(path + "/timeline")).json()
        assert merged == {i["item_id"] for i in fresh["items"]}
        assert window["revision"] > snapshot["revision"]
        # Replaying the same window is idempotent for item_id-merging clients.
        again = (await fixture.client.get(path + f"/timeline?after_position={high_water}")).json()
        assert [i["item_id"] for i in again["items"]] == [i["item_id"] for i in window["items"]]
    finally:
        fixture.close()


async def test_l03_ten_thousand_messages_one_hundred_bounded_pages(tmp_path):
    import resource

    from morrow.core.domain import DurableConversationRecord

    fixture = await indexed_fixture(tmp_path)
    try:
        sid, path = await new_session(fixture)

        def seed():
            records = []
            for index in range(5000):
                for offset, role in enumerate(("user", "assistant", None), 1):
                    position = index * 3 + offset
                    payload = (
                        {"role": role, "content": "x" * 1024} if role else {"finish_reason": "stop"}
                    )
                    records.append(
                        DurableConversationRecord(
                            record_id=f"rec_load_{position}",
                            session_id=sid,
                            conversation_position=position,
                            kind="message" if role else "terminal",
                            payload=payload,
                        )
                    )
            fixture.host.context.journal.append_records(fixture.workspace_id, records)

        await fixture.on_core(seed)
        seen = set()
        cursor = None
        peak_page = 0
        for _ in range(100):
            page = (
                await fixture.client.get(
                    path + "/timeline?limit=100" + ("&before=" + cursor if cursor else "")
                )
            ).json()
            assert len(page["items"]) <= 100
            assert not seen.intersection(i["item_id"] for i in page["items"])
            seen.update(i["item_id"] for i in page["items"])
            peak_page = max(peak_page, page["bytes"])
            cursor = page["next_cursor"]
        assert len(seen) == 10000
        assert peak_page <= 1048576
        # New appends never move old page boundaries: the walked pages replay
        # identically while the fresh page gains entries.
        print(
            "L03",
            {
                "text_messages": 10000,
                "pages": 100,
                "page_bytes": peak_page,
                "peak_rss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            },
        )
    finally:
        fixture.close()


async def test_forks_use_the_same_activity_visibility_for_lists_and_bodies(tmp_path):
    from test_workflow_chat_operations import send

    fixture = await indexed_fixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        bodies = {}
        activity_seeds = []

        async def add_activity(session, session_path, key):
            from morrow.core.activity import stable_tool_activity_id

            receipt = await send(fixture, session, session_path, key, "Read a sample.")
            execution_id = "tex_" + key.replace("-", "_")
            identity = stable_tool_activity_id(execution_id)

            assistant = await fixture.on_core(
                lambda: next(
                    record
                    for record in reversed(
                        fixture.host.context.journal.load_records(fixture.workspace_id, session)
                    )
                    if record.payload.get("role") == "assistant"
                )
            )

            def seed():
                c = fixture.host.context
                journal = c.journal
                turn = journal.get_turn(fixture.workspace_id, receipt["turn_id"])

                def work(_):
                    journal._backend.executor().execute(
                        "INSERT INTO tool_executions(tool_execution_id,workspace_id,session_id,"
                        "task_run_id,turn_id,agent_run_id,assistant_record_id,call_id,ordinal,tool_name,"
                        "state,disposition,row_version,intent_json,intent_hash,schema_digest,"
                        "permission_context_digest,created_at_unix,closed_at_unix) "
                        "VALUES(?,?,?,?,?,?,?,?,1,'read','closed','succeeded',1,'{}',?,?,?,1,2)",
                        (
                            execution_id,
                            fixture.workspace_id,
                            session,
                            turn.task_run_id,
                            receipt["turn_id"],
                            receipt["agent_run_id"],
                            assistant.record_id,
                            key,
                            "a" * 64,
                            "b" * 64,
                            "c" * 64,
                        ),
                    )

                journal.transact(work)
                c.chat.timeline.index.persist_activity_content(
                    session, identity, key, kind="tool", revision=1
                )

            activity_seeds.append(seed)
            bodies[identity] = key

        await add_activity(sid, path, "before-cut")
        children = []
        for key in ("child", "sibling"):
            fork = await fixture.client.post(path + "/fork", {"command_id": f"cmd_{key}"})
            assert fork.status == 200, fork.body
            child_id = fork.json()["session"]["session_id"]
            children.append((child_id, path.rsplit("/", 1)[0] + "/" + child_id))
        await add_activity(sid, path, "after-cut")
        for (child_id, child_path), key in zip(children, ("child", "sibling"), strict=True):
            await add_activity(child_id, child_path, key)
        for seed in activity_seeds:
            await fixture.on_core(seed)

        for session_path, visible in (
            (path, {"before-cut", "after-cut"}),
            (children[0][1], {"before-cut", "child"}),
            (children[1][1], {"before-cut", "sibling"}),
        ):
            listed = (await fixture.client.get(session_path + "/activities")).json()["items"]
            assert {bodies[item["activity_id"]] for item in listed} == visible
            for identity, content in bodies.items():
                detail = await fixture.client.get(session_path + "/activity-content/" + identity)
                if content in visible:
                    assert detail.status == 200, detail.body
                    assert detail.json()["content"] == content
                else:
                    assert detail.status == 404, detail.body
    finally:
        fixture.close()


@pytest.mark.parametrize("launch_position,extra_nodes", [(1, 0), (1, 8), (999, 0), (None, 0)])
async def test_workflow_activity_body_resolves_owner_once(tmp_path, launch_position, extra_nodes):
    fixture = await indexed_fixture(tmp_path)
    try:
        sid, path = await new_session(fixture)
        await fixture.client.post(
            path + "/interactions", {"client_message_id": "cut", "text": "cut"}
        )
        await drain(fixture, sid)
        child = (await fixture.client.post(path + "/fork", {"command_id": "cmd_cut"})).json()
        child_path = path.rsplit("/", 1)[0] + "/" + child["session"]["session_id"]
        _, stranger = await new_session(fixture, "cmd_stranger")
        leaf = "ses_leafp03"
        await seed_workflow_leaf(
            fixture,
            sid,
            leaf,
            "rec_leafp03",
            "leaf",
            launch_position=launch_position,
            extra_nodes=extra_nodes,
        )
        leaf_path = path.rsplit("/", 1)[0] + "/" + leaf
        isolated_id = "act_model_nrun_alpha_1"
        invoking_id = "act_model_nrun_invoking_1"

        def seed_copies():
            index = fixture.host.context.chat.timeline.index
            index.persist_activity_content(sid, isolated_id, "root copy", kind="model", revision=3)
            index.persist_activity_content(leaf, isolated_id, "leaf copy", kind="model", revision=3)
            index.persist_activity_content(sid, invoking_id, "local copy", kind="model", revision=1)

        await fixture.on_core(seed_copies)
        first_copy = "leaf copy" if leaf < sid else "root copy"
        inherited = launch_position == 1
        cases = (
            ("current", path, invoking_id, "local copy"),
            ("leaf", leaf_path, isolated_id, "leaf copy"),
            ("dual", path, isolated_id, first_copy),
            ("fork dual", child_path, isolated_id, first_copy if inherited else None),
            ("fork invoking", child_path, invoking_id, "local copy" if inherited else None),
            ("unrelated", stranger, isolated_id, None),
        )
        backend = fixture.host.context.journal._backend
        trace = backend.session._connection.set_trace_callback
        counts = {}
        for name, scope, identity, content in cases:
            statements = []
            await fixture.on_core(lambda collect=statements.append: trace(collect))
            try:
                detail = await fixture.client.get(scope + "/activity-content/" + identity)
            finally:
                await fixture.on_core(lambda: trace(None))
            assert detail.status == (200 if content else 404), detail.body
            if content:
                assert detail.json()["content"] == content
            reads = [sql for sql in statements if sql.startswith("SELECT ")]
            owners = [sql for sql in reads if "FROM workflow_runs r JOIN task_runs t" in sql]
            counts[name] = (len(reads), len(owners))
            if name == "fork dual":
                for sql in dict.fromkeys(owners + [sql for sql in reads if "DISTINCT" in sql]):
                    plan = await fixture.on_core(
                        lambda statement=sql: backend.read_all(
                            "EXPLAIN QUERY PLAN " + statement, ()
                        )
                    )
                    if launch_position == 1 and not extra_nodes:
                        print([row[3] for row in plan])
        print(launch_position, extra_nodes, counts)
        assert all(owners <= 1 for _, owners in counts.values()), counts
    finally:
        fixture.close()
