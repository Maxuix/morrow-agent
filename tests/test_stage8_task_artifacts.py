"""Subplan 8 TaskArtifacts/CommandOutput authorization and availability tests."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from morrow.application.task_artifacts import TaskArtifactsService
from morrow.core.application import ApplicationError
from morrow.core.artifacts import ArtifactKind
from morrow.core.execution import DurableCommandFacts, DurableToolFacts
from morrow.core.task_artifacts import CommandOutputWire, TaskArtifactsWire, TaskArtifactWire
from test_stage7_isolated_workflow_slice import (
    SliceFixture,
    only_node,
    publish,
    start,
)
from test_stage7_serial_scheduler import MODEL, WS, pair_source
from test_stage8_core_api import ServerFixture, create_session_and_task, wait_for_run
from test_stage8_patch_continuation import _patch, _paused_after_first_node
from test_workflow_chat_operations import isolated_approval_snapshot


async def test_default_evidence_ranks_current_and_isolated_root_by_update(tmp_path, monkeypatch):
    monkeypatch.delenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", raising=False)
    fx = ServerFixture(tmp_path)
    try:
        path, sid, approval, snapshot, chat = await isolated_approval_snapshot(fx)
        (run,) = snapshot["workflow_runs"]
        current = chat["session"]["current_task_run_id"]
        root_task = run["root_task_run_id"]
        endpoint = path + "/task-artifacts"

        async def selected(suffix=""):
            response = await fx.client.get(endpoint + suffix)
            assert response.status == 200, response.body
            return response.json()["task_run_id"]

        def publish_evidence(kind):
            return fx.host.context.api.artifacts.publish_bytes(
                b"recorded evidence", kind=kind, session_id=sid, task_run_id=current
            )

        await fx.on_core(
            lambda: fx.host.context.api.artifacts.publish_workspace_snapshot(
                b"internal snapshot", session_id=sid, task_run_id=current
            )
        )
        assert await selected() == root_task  # no visible evidence, isolated fallback
        await fx.on_core(lambda: publish_evidence(ArtifactKind.DIFF))
        assert await selected() == current  # workflow input and pending approval alone

        result = await fx.client.post(
            f"/v1/approvals/{approval['approval_id']}/resolve", {"decision": "allow_once"}
        )
        assert result.status == 200, result.body
        await wait_for_run(fx.client, run["workflow_run_id"], "completed")

        async def set_times(ordinary_time, workflow_time):
            def update():
                def work(txn):
                    for task_id, stamp in ((current, ordinary_time), (root_task, workflow_time)):
                        txn._backend.executor().execute(
                            "UPDATE task_runs SET updated_at_unix=? WHERE task_run_id=?",
                            (stamp, task_id),
                        )

                fx.host.context.journal.transact(work)

            await fx.on_core(update)

        base = await fx.on_core(lambda: int(fx.host.context.journal.now().timestamp()) + 10)
        await set_times(base, base + 1)
        assert await selected() == root_task
        assert await selected(f"?task_run_id={current}") == current
        await set_times(base + 2, base + 1)
        assert await selected() == current
        assert await selected(f"?task_run_id={root_task}") == root_task
        await set_times(base + 2, base + 2)
        assert await selected() == current

        leaf = path.rsplit("/", 1)[0] + "/" + approval["session_id"] + "/task-artifacts"
        assert (await fx.client.get(leaf)).json()["task_run_id"] == approval["task_run_id"]

        await set_times(base - 20, base - 20)

        path_to_task = f"/v1/tasks/{current}"
        ready = (await fx.client.get(path_to_task)).json()["task"]
        assert ready["status"] == "ready_for_acceptance"
        accepted = await fx.client.post(
            path_to_task + "/accept",
            {"command_id": "cmd_accept_ordinary", "expected_row_version": ready["row_version"]},
        )
        assert accepted.status == 200, accepted.body
        session = (await fx.client.get(path + "/snapshot")).json()["session"]
        assert session["current_task_run_id"] is None
        assert await selected() == current
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_task_artifact_route_reads_only_the_selected_session_task(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        session_id, task_id, _ = await create_session_and_task(fixture.client)

        def publish_artifact():
            return fixture.host.context.api.artifacts.publish_bytes(
                b"@@ -1 +1 @@\n-old\n+new\n",
                kind=ArtifactKind.DIFF,
                session_id=session_id,
                task_run_id=task_id,
            )

        artifact = await fixture.on_core(publish_artifact)
        path = (
            f"/v1/workspaces/{fixture.workspace_id}/sessions/{session_id}/task-artifacts"
            f"?task_run_id={task_id}"
        )
        listing = await fixture.client.get(path)
        assert listing.status == 200, listing.body
        body = listing.json()
        assert body["accounting"]["root_task_run_id"] == task_id
        assert body["accounting"]["cost_scope"] == "product_model"
        assert body["artifacts"][0]["artifact_id"] == artifact.artifact_id
        assert body["artifacts"][0]["retention"] == "standard"
        assert body["artifacts"][0]["row_version"] == artifact.row_version
        assert body["artifacts"][0]["diff"].startswith("@@")

        content = await fixture.client.get(
            f"/v1/workspaces/{fixture.workspace_id}/sessions/{session_id}/task-artifacts/"
            f"{artifact.artifact_id}/content?task_run_id={task_id}"
        )
        assert content.status == 200
        assert content.json()["content"].startswith("@@")

        other_session, other_task, _ = await create_session_and_task(fixture.client)
        assert other_session != session_id
        assert (
            await fixture.client.get(
                f"/v1/workspaces/{fixture.workspace_id}/sessions/{other_session}/task-artifacts?task_run_id={task_id}"
            )
        ).status == 404
        assert (
            await fixture.client.get(
                f"/v1/workspaces/{fixture.workspace_id}/sessions/{other_session}/task-artifacts/"
                f"{artifact.artifact_id}/content?task_run_id={other_task}"
            )
        ).status == 404
        assert (
            await fixture.client.get(
                f"/v1/workspaces/ws_missing/sessions/{session_id}/task-artifacts"
            )
        ).status == 403
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_root_workflow_task_artifacts_follow_run_node_session_authority(tmp_path):
    fixture = SliceFixture(tmp_path, scripts=[["node result"]])
    try:
        _agent, revision = publish(fixture)
        started = start(fixture, revision)
        run = await fixture.runtime.scheduler.run(started.run.workflow_run_id)
        node = only_node(fixture, run.workflow_run_id)
        assert node.conversation_session_id is not None

        service = TaskArtifactsService(
            fixture.journal,
            artifacts=fixture.artifacts,
            workflow_queries=fixture.runtime.queries,
            workspace_id="ws_one",
        )
        root_view = service.view("ses_root", workflow_run_id=run.workflow_run_id)
        output = next(item for item in root_view.artifacts if item.node_run_id == node.node_run_id)
        assert output.source == "workflow_output"
        assert service.read_content(
            "ses_root",
            output.artifact_id,
            workflow_run_id=run.workflow_run_id,
        )["content"]

        leaf_view = service.view(
            node.conversation_session_id,
            node_run_id=node.node_run_id,
            task_run_id=node.leaf_task_run_id,
        )
        assert [item.artifact_id for item in leaf_view.artifacts] == [output.artifact_id]
        with pytest.raises(ApplicationError):
            service.view("ses_root", node_run_id=node.node_run_id, workflow_run_id="wf_other")
        with pytest.raises(ApplicationError):
            service.read_content("ses_root", output.artifact_id, node_run_id="nrun_other")
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_root_task_view_includes_authorized_inherited_workflow_output(tmp_path):
    fixture, base, parent = await _paused_after_first_node(tmp_path)
    try:
        source = pair_source(base.nodes[0].agent_definition_ref)
        child = fixture.runtime.patches.apply(
            _patch(parent, base, source=source), active_model=MODEL
        ).child
        assert child is not None
        imported = fixture.journal.workflows.list_artifact_imports(WS, child.workflow_run_id)
        assert imported
        child_revision = fixture.journal.workflows.get_revision(WS, child.workflow_revision_id)
        paused = fixture.runtime.transitions.request_pause(child.workflow_run_id)
        grandchild = fixture.runtime.patches.apply(
            _patch(paused, child_revision, source=source, patch_id="wpatch_two"),
            active_model=MODEL,
            command_id="cmd_patch_two",
        ).child

        service = TaskArtifactsService(
            fixture.journal,
            artifacts=fixture.artifacts,
            workflow_queries=fixture.runtime.queries,
            workspace_id=WS,
        )
        view = service.view("ses_root", workflow_run_id=grandchild.workflow_run_id)
        artifact = next(
            item for item in view.artifacts if item.artifact_id == imported[0].artifact_id
        )
        assert artifact.source == "workflow_output"
        assert service.read_content(
            "ses_root",
            artifact.artifact_id,
            workflow_run_id=grandchild.workflow_run_id,
        )["content"]
        from types import SimpleNamespace

        from morrow.application.workflows.chat_operations import ChatWorkflowOperations
        from morrow.core.workflow_operations import WorkflowOperation, WorkflowOperationDecision

        ops = ChatWorkflowOperations(
            SimpleNamespace(
                workspace_id=WS,
                journal=fixture.journal,
                chat=SimpleNamespace(
                    planning=SimpleNamespace(repo=fixture.journal.workflows.planning)
                ),
            ),
        )
        now = fixture.journal.now()
        historical = WorkflowOperation(
            command_id="cmd_wop_" + "a" * 40,
            workspace_id=WS,
            session_id="ses_root",
            client_message_id="workflow_start",
            action="pause",
            target_id=parent.workflow_run_id,
            target_row_version=parent.row_version,
            state="applied",
            revision=2,
            decision=WorkflowOperationDecision(choice="confirm", expected_revision=1),
            result_run_id=parent.workflow_run_id,
            result_row_version=parent.row_version,
            result_status="paused",
            created_at=now,
            updated_at=now,
        )
        preview = ops.preview(historical, include_run=True)
        assert preview["run"]["workflow_run_id"] == parent.workflow_run_id
        assert preview["run"]["status"] == "superseded"
        assert preview["successor_run_id"] == grandchild.workflow_run_id
    finally:
        fixture.close()


def test_command_facts_are_value_free_and_reconnectable():
    facts = DurableToolFacts(
        commands=(
            DurableCommandFacts(
                command_class="workspace_read",
                status="succeeded",
                cwd=".",
                exit_code=0,
                duration_ms=42,
            ),
        )
    )
    assert facts.commands[0].cwd == "."
    assert "password" not in facts.model_dump_json().lower()


def test_task_artifact_contracts_reject_forged_identities():
    now = datetime.now(UTC)
    base = {
        "kind": ArtifactKind.DIFF,
        "name": "example.py",
        "source": "task_evidence",
        "availability": "available",
        "byte_size": 1,
        "retention": "standard",
        "row_version": 1,
        "created_at": now,
        "updated_at": now,
    }
    with pytest.raises(ValidationError):
        TaskArtifactWire(artifact_id="not_an_artifact", **base)
    with pytest.raises(ValidationError):
        TaskArtifactWire(artifact_id="art_ok", session_id="ses_other/escape", **base)
    with pytest.raises(ValidationError):
        TaskArtifactsWire(session_id="ses_ok", workflow_run_ids=("workflow_forged",))
    with pytest.raises(ValidationError):
        CommandOutputWire(
            tool_execution_id="execution_forged",
            tool_name="bash",
            ordinal=1,
            state="succeeded",
            disposition="succeeded",
            started_at=now,
            output_availability="not_persisted",
        )


@pytest.mark.asyncio
async def test_artifact_content_and_download_describe_the_actual_bytes(tmp_path):
    """Content metadata and the download response agree on the real bytes."""

    fixture = ServerFixture(tmp_path)
    try:
        session_id, task_id, _ = await create_session_and_task(fixture.client)

        def publish_text():
            return fixture.host.context.api.artifacts.publish_bytes(
                "你好，world\n".encode(),
                kind=ArtifactKind.DELIVERABLE,
                session_id=session_id,
                task_run_id=task_id,
            )

        def publish_png():
            return fixture.host.context.api.artifacts.publish_bytes(
                b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
                kind=ArtifactKind.DELIVERABLE,
                session_id=session_id,
                task_run_id=task_id,
            )

        text_artifact = await fixture.on_core(publish_text)
        png_artifact = await fixture.on_core(publish_png)
        base = (
            f"/v1/workspaces/{fixture.workspace_id}/sessions/{session_id}"
            f"/task-artifacts/{text_artifact.artifact_id}"
        )

        content = await fixture.client.get(f"{base}/content?task_run_id={task_id}")
        assert content.status == 200, content.body
        body = content.json()
        assert body["content"] == "你好，world\n"
        assert body["content_kind"] == "text" and body["preview"] == "text"
        assert body["name"] == text_artifact.artifact_id
        assert body["byte_size"] == len("你好，world\n".encode())

        png = await fixture.client.get(
            f"/v1/workspaces/{fixture.workspace_id}/sessions/{session_id}"
            f"/task-artifacts/{png_artifact.artifact_id}/content?task_run_id={task_id}"
        )
        assert png.status == 200, png.body
        png_body = png.json()
        # A markerless delivery never claims a decodable text body.
        assert png_body["content"] is None
        assert png_body["content_kind"] == "binary" and png_body["preview"] == "binary"

        download = await fixture.client.get(
            f"/v1/workspaces/{fixture.workspace_id}/sessions/{session_id}"
            f"/task-artifacts/{png_artifact.artifact_id}/download?task_run_id={task_id}"
        )
        assert download.status == 200
        assert download.body == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        headers = dict(download.headers)
        assert headers["content-type"].startswith("application/octet-stream")
        assert headers["content-disposition"].startswith("attachment")
        assert png_artifact.artifact_id in headers["content-disposition"]
    finally:
        fixture.close()


def test_preview_family_classifies_known_names():
    from morrow.application.task_artifacts import _preview_family

    assert _preview_family("a.png", "application/octet-stream") == "image"
    assert _preview_family("a.pdf", "application/octet-stream") == "pdf"
    assert _preview_family("a.html", "text/html") == "html"
    assert _preview_family("a.py", "text/x-python") == "text"
    assert _preview_family("a.bin", "application/octet-stream") == "binary"


async def test_async_artifact_listing_uses_pre_read_facts_and_does_not_mark_missing(
    tmp_path, monkeypatch
):
    import asyncio
    import threading

    fixture = ServerFixture(tmp_path)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    read = None
    try:
        sid, task_id, _ = await create_session_and_task(fixture.client)

        def seed():
            service = fixture.host.context.api.artifacts
            metadata = service.publish_bytes(
                b"@@ -1 +1 @@\n-old\n+new\n",
                kind=ArtifactKind.DIFF,
                session_id=sid,
                task_run_id=task_id,
            )
            filesystem = service.filesystem
            original = type(filesystem).read

            def parked_read(self, item, **kwargs):
                if item.artifact_id == metadata.artifact_id:
                    loop.call_soon_threadsafe(entered.set)
                    assert release.wait(5)
                return original(self, item, **kwargs)

            monkeypatch.setattr(type(filesystem), "read", parked_read)
            return metadata, filesystem.final_path(metadata.artifact_id)

        artifact, file_path = await fixture.host.execute_command(seed)
        path = (
            f"/v1/workspaces/{fixture.workspace_id}/sessions/{sid}/task-artifacts"
            f"?task_run_id={task_id}"
        )
        read = asyncio.create_task(fixture.client.get(path))
        await asyncio.wait_for(entered.wait(), timeout=5)
        file_path.unlink()
        await fixture.host.execute_command(
            lambda: fixture.host.context.api.task_abandon(
                task_id, command_id="cmd_concurrent_abandon"
            )
        )
        release.set()
        response = await read
        assert response.status == 200, response.body
        result = response.json()
        assert result["status"] == "open" and not result["outcomes"]
        assert result["artifacts"][0]["availability"] == "missing"
        content_url = path.replace("?", f"/{artifact.artifact_id}/content?", 1)
        assert (await fixture.client.get(content_url)).status == 503
        metadata = await fixture.on_core(
            lambda: fixture.host.context.api.artifacts.get(artifact.artifact_id)
        )
        assert metadata == artifact
    finally:
        release.set()
        if read is not None:
            await asyncio.gather(read, return_exceptions=True)
        fixture.close()


@pytest.mark.parametrize("cancel_request", [False, True])
async def test_task_artifact_preview_does_not_use_workspace_after_unload(
    tmp_path, monkeypatch, cancel_request
):
    import asyncio
    import threading

    from morrow.core.domain import DurableSession, DurableTaskRun

    fixture = ServerFixture(tmp_path)
    started = asyncio.Event()
    finished = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    request = None
    try:

        def seed():
            other = tmp_path / "preview-workspace"
            other.mkdir()
            manager = fixture.app.workspace_service
            identity = manager.confirm(manager.resolve(other))
            workspace_id = identity.workspace_id
            context = fixture.host.context.workspaces.get(workspace_id)
            session_id, task_id = "ses_preview", "task_preview"
            context.journal.create_session(
                DurableSession(workspace_id=workspace_id, session_id=session_id),
                task=DurableTaskRun(
                    workspace_id=workspace_id, session_id=session_id, task_run_id=task_id
                ),
            )
            artifact = context.api.artifacts.publish_bytes(
                b"@@ -1 +1 @@\n-old\n+new\n",
                kind=ArtifactKind.DIFF,
                session_id=session_id,
                task_run_id=task_id,
            )
            filesystem = type(context.api.artifacts.filesystem)
            original_read = filesystem.read

            def parked_read(self, metadata, **kwargs):
                if metadata.artifact_id != artifact.artifact_id:
                    return original_read(self, metadata, **kwargs)
                loop.call_soon_threadsafe(started.set)
                try:
                    assert release.wait(5)
                    return original_read(self, metadata, **kwargs)
                finally:
                    loop.call_soon_threadsafe(finished.set)

            monkeypatch.setattr(filesystem, "read", parked_read)
            return workspace_id, session_id, task_id, artifact

        workspace_id, sid, task_id, artifact = await fixture.on_core(seed)
        path = f"/v1/workspaces/{workspace_id}/sessions/{sid}/task-artifacts?task_run_id={task_id}"
        request = asyncio.create_task(fixture.client.get(path))
        async with asyncio.timeout(5):
            await started.wait()
            if cancel_request:
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request

            def unload():
                registry = fixture.host.context.workspaces
                registry.unload(workspace_id)
                assert workspace_id not in registry.contexts

            await fixture.on_core(unload)
            release.set()
            await finished.wait()
            if not cancel_request:
                response = await request
                assert response.status == 409
                assert response.json()["error"]["code"] == "stale"
                assert workspace_id not in fixture.host.context.workspaces.contexts
                # A fresh authorized request can still read the durable artifact.
                refreshed = await fixture.client.get(path)
                assert refreshed.status == 200
                (entry,) = refreshed.json()["artifacts"]
                assert entry["artifact_id"] == artifact.artifact_id
                assert "+new" in entry["diff"]

            def reload_artifact():
                context = fixture.host.context.workspaces.get(workspace_id)
                return context.api.artifacts.get(artifact.artifact_id)

            assert await fixture.on_core(reload_artifact) == artifact
    finally:
        release.set()
        if request is not None:
            await asyncio.gather(request, return_exceptions=True)
        fixture.close()
