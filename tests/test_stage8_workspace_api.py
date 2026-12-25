import shutil
from pathlib import Path

from morrow.application.api_context import request_digest
from morrow.services.workspace import WorkspaceWriterLock
from test_stage8_core_api import ServerFixture


async def test_workspace_management_and_scoped_openedources(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        root = str(tmp_path)
        opened = await fixture.client.post(
            "/v1/workspaces",
            {
                "command_id": "cmd_project",
                "action": "create",
                "path": root,
                "name": "project-b",
            },
        )
        assert opened.status == 200, opened.body
        wid = opened.json()["workspace"]["workspace_id"]
        replay = await fixture.client.post(
            "/v1/workspaces",
            {
                "command_id": "cmd_project",
                "action": "create",
                "path": root,
                "name": "project-b",
            },
        )
        assert replay.json()["disposition"] == "replay"
        base = "/v1/workspaces/" + wid
        meta = await fixture.client.get(base + "/meta")
        assert meta.status == 200, meta.body
        assert meta.json()["workspace_id"] == wid
        created = await fixture.client.post(base + "/sessions", {"command_id": "cmd_new"})
        sid = created.json()["result"]["session"]["session_id"]
        assert (await fixture.client.get(base + "/sessions/" + sid + "/tasks")).status == 200
        task = await fixture.client.post(
            base + "/tasks", {"command_id": "cmd_task", "session_id": sid}
        )
        assert task.status == 200, task.body
        tid = task.json()["result"]["task"]["task_run_id"]
        assert (await fixture.client.get("/v1/tasks/" + tid)).status == 404
        assert (await fixture.client.get(base + "/tasks/" + tid)).status == 200
        rev = (await fixture.client.get("/v1/workspaces")).json()["revision"]
        renamed = await fixture.client.post(
            base + "/rename",
            {"command_id": "cmd_name", "expected_revision": rev, "display_name": "Second"},
        )
        assert renamed.status == 200, renamed.body
        stale = await fixture.client.post(
            base + "/rename",
            {"command_id": "cmd_stale", "expected_revision": rev, "display_name": "Stale"},
        )
        assert stale.status == 409
        removed = await fixture.client.post(
            base + "/remove", {"command_id": "cmd_remove", "expected_revision": rev + 1}
        )
        assert removed.status == 200, removed.body
        assert (tmp_path / "project-b").is_dir()
        assert (await fixture.client.get(base + "/meta")).status == 403
        reopened = await fixture.client.post(
            "/v1/workspaces",
            {"command_id": "cmd_reopen", "action": "open", "path": str(tmp_path / "project-b")},
        )
        assert reopened.json()["workspace"]["workspace_id"] == wid
        assert (await fixture.client.get(base + "/tasks/" + tid)).status == 200
    finally:
        fixture.close()


async def test_directory_auth_origin_scope_before_mutation(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        response = await fixture.client.get("/v1/directories?path=" + str(tmp_path))
        assert response.status == 200, response.body
        assert response.json()["path"] == str(tmp_path)
        response = await fixture.client.get("/v1/directories?path=/etc")
        assert response.status == 409
        response = await fixture.client.post(
            "/v1/workspaces",
            {
                "command_id": "cmd_bad",
                "action": "create",
                "path": str(tmp_path),
                "name": "forbidden",
            },
            origin="http://evil.test",
        )
        assert response.status == 403
        assert not (tmp_path / "forbidden").exists()
    finally:
        fixture.close()


async def test_workspace_resolve_endpoint_and_routing(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        root = tmp_path.resolve()
        ordinary = root / "ordinary"
        ordinary.mkdir()
        repo = root / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        repo_sub = repo / "src"
        repo_sub.mkdir()
        nested = repo / "nested"
        nested.mkdir()
        (nested / ".git").mkdir()
        nested_sub = nested / "pkg"
        nested_sub.mkdir()
        alias = root / "alias"
        alias.symlink_to(ordinary, target_is_directory=True)

        # Register a cold workspace and lock it externally to prove resolve takes no lock or runtime.
        cold_dir = root / "cold"
        cold_dir.mkdir()
        reg_res = await fixture.client.post(
            "/v1/workspaces",
            {"command_id": "cmd_cold_reg", "action": "open", "path": str(cold_dir)},
        )
        assert reg_res.status == 200
        cold_wid = reg_res.json()["workspace"]["workspace_id"]
        await fixture.on_core(lambda: fixture.host.context.workspaces.unload(cold_wid))

        listing_before = await fixture.client.get("/v1/workspaces")
        assert listing_before.status == 200
        rev_before = listing_before.json()["revision"]
        assert listing_before.json()["receipt_owner_id"] == fixture.host.context.workspace_id

        with WorkspaceWriterLock(fixture.app.data_root, cold_wid):
            # Ordinary dir
            r_ord = await fixture.client.post(
                "/v1/workspaces/resolve", {"action": "open", "path": str(ordinary)}
            )
            assert r_ord.status == 200, r_ord.body
            assert r_ord.json()["outcome"] == "create_new"
            assert r_ord.json()["resolved_root"] == str(ordinary)
            assert r_ord.json()["directory_token"]

            # Git subdir
            r_sub = await fixture.client.post(
                "/v1/workspaces/resolve", {"action": "open", "path": str(repo_sub)}
            )
            assert r_sub.status == 200
            assert r_sub.json()["resolved_root"] == str(repo)
            assert r_sub.json()["scope_widened"] is True

            # Nested repo
            r_nested = await fixture.client.post(
                "/v1/workspaces/resolve", {"action": "open", "path": str(nested_sub)}
            )
            assert r_nested.status == 200
            assert r_nested.json()["resolved_root"] == str(nested)

            # Symlink alias
            r_alias = await fixture.client.post(
                "/v1/workspaces/resolve", {"action": "open", "path": str(alias)}
            )
            assert r_alias.status == 200
            assert r_alias.json()["input_path"] == str(alias)
            assert r_alias.json()["canonical_path"] == str(ordinary)

            # Create predicted root vs already_exists vs invalid_path
            r_create = await fixture.client.post(
                "/v1/workspaces/resolve",
                {"action": "create", "path": str(repo_sub), "name": "new-sub"},
            )
            assert r_create.status == 200
            assert r_create.json()["predicted"] is True
            assert r_create.json()["resolved_root"] == str(repo)
            assert not (repo_sub / "new-sub").exists()

            r_exists = await fixture.client.post(
                "/v1/workspaces/resolve",
                {"action": "create", "path": str(root), "name": "ordinary"},
            )
            assert r_exists.status == 200
            assert r_exists.json()["outcome"] == "already_exists"

            r_bad_name = await fixture.client.post(
                "/v1/workspaces/resolve",
                {"action": "create", "path": str(root), "name": "../escape"},
            )
            assert r_bad_name.status == 200
            assert r_bad_name.json()["outcome"] == "invalid_path"

            # Relink ready vs blocked_owned_by_other vs missing_target
            r_relink_ready = await fixture.client.post(
                "/v1/workspaces/resolve",
                {"action": "relink", "path": str(ordinary), "workspace_id": cold_wid},
            )
            assert r_relink_ready.status == 200
            assert r_relink_ready.json()["outcome"] == "relink_ready"
            assert r_relink_ready.json()["directory_token"]

            r_relink_blocked = await fixture.client.post(
                "/v1/workspaces/resolve",
                {
                    "action": "relink",
                    "path": str(fixture.workspace_dir),
                    "workspace_id": cold_wid,
                },
            )
            assert r_relink_blocked.status == 200
            assert r_relink_blocked.json()["outcome"] == "blocked_owned_by_other"

            r_relink_missing = await fixture.client.post(
                "/v1/workspaces/resolve",
                {"action": "relink", "path": str(ordinary), "workspace_id": "ws_missing"},
            )
            assert r_relink_missing.status == 200
            assert r_relink_missing.json()["outcome"] == "missing_target"

        # Verify no dir created, no index write, no runtime loaded for cold_wid.
        assert (await fixture.client.get("/v1/workspaces")).json()["revision"] == rev_before
        assert cold_wid not in fixture.host.context.workspaces.contexts

        # Static POST and dynamic GET routing both reachable.
        dyn_get = await fixture.client.get(f"/v1/workspaces/{cold_wid}")
        assert dyn_get.status == 200
        assert dyn_get.json()["workspace"]["workspace_id"] == cold_wid
        assert (await fixture.client.get("/v1/workspaces/resolve")).status == 404

        # Invalid action-field combinations rejected with 400.
        for bad_body in (
            {"action": "create", "path": str(root)},
            {"action": "open", "path": str(root), "name": "x"},
            {"action": "open", "path": str(root), "workspace_id": cold_wid},
            {"action": "relink", "path": str(root)},
            {"action": "relink", "path": str(root), "name": "x", "workspace_id": cold_wid},
        ):
            bad_res = await fixture.client.post("/v1/workspaces/resolve", bad_body)
            assert bad_res.status == 400
            assert bad_res.json()["error"]["code"] == "invalid"
    finally:
        fixture.close()


async def test_verified_register_relink_drift_and_replay(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        root = tmp_path.resolve()
        swappable = root / "swappable"
        swappable.mkdir()

        # Preview swappable directory, then swap it with a new directory at the exact same path.
        preview = (
            await fixture.client.post(
                "/v1/workspaces/resolve", {"action": "open", "path": str(swappable)}
            )
        ).json()
        shutil.rmtree(swappable)
        swappable.mkdir()

        stale_open = await fixture.client.post(
            "/v1/workspaces",
            {
                "command_id": "cmd_stale_open",
                "action": "open",
                "path": str(swappable),
                "expected_revision": preview["revision"],
                "expected_root": preview["resolved_root"],
                "expected_workspace_id": None,
                "expected_outcome": preview["outcome"],
                "expected_directory_token": preview["directory_token"],
            },
        )
        assert stale_open.status == 409
        assert stale_open.json()["error"]["code"] == "stale"
        assert stale_open.json()["error"]["details"]["reason"] == "preview_stale"

        # Preview create, swap parent directory at same path -> 409 STALE, folder NOT created.
        parent_swap = root / "parent-swap"
        parent_swap.mkdir()
        c_preview = (
            await fixture.client.post(
                "/v1/workspaces/resolve",
                {"action": "create", "path": str(parent_swap), "name": "child"},
            )
        ).json()
        shutil.rmtree(parent_swap)
        parent_swap.mkdir()

        stale_create = await fixture.client.post(
            "/v1/workspaces",
            {
                "command_id": "cmd_stale_create",
                "action": "create",
                "path": str(parent_swap),
                "name": "child",
                "expected_revision": c_preview["revision"],
                "expected_root": c_preview["resolved_root"],
                "expected_workspace_id": None,
                "expected_outcome": c_preview["outcome"],
                "expected_directory_token": c_preview["directory_token"],
            },
        )
        assert stale_create.status == 409
        assert stale_create.json()["error"]["code"] == "stale"
        assert not (parent_swap / "child").exists()

        # Partial expectation fields rejected with 400.
        for partial in (
            {
                "command_id": "cmd_part1",
                "action": "open",
                "path": str(swappable),
                "expected_revision": preview["revision"],
            },
            {
                "command_id": "cmd_part2",
                "action": "open",
                "path": str(swappable),
                "expected_revision": preview["revision"],
                "expected_root": str(swappable),
                "expected_outcome": "create_new",
                "expected_workspace_id": "ws_unexpected",
                "expected_directory_token": preview["directory_token"],
            },
            {
                "command_id": "cmd_part3",
                "action": "open",
                "path": str(swappable),
                "expected_revision": preview["revision"],
                "expected_root": str(swappable),
                "expected_outcome": "reuse_existing",
                "expected_workspace_id": None,
                "expected_directory_token": preview["directory_token"],
            },
        ):
            res = await fixture.client.post("/v1/workspaces", partial)
            assert res.status == 400
            assert res.json()["error"]["code"] == "invalid"

        # Verified open + verified relink happy path + relink directory swap.
        fresh = (
            await fixture.client.post(
                "/v1/workspaces/resolve", {"action": "open", "path": str(swappable)}
            )
        ).json()
        opened = await fixture.client.post(
            "/v1/workspaces",
            {
                "command_id": "cmd_verified_open",
                "action": "open",
                "path": str(swappable),
                "expected_revision": fresh["revision"],
                "expected_root": fresh["resolved_root"],
                "expected_workspace_id": None,
                "expected_outcome": fresh["outcome"],
                "expected_directory_token": fresh["directory_token"],
            },
        )
        assert opened.status == 200, opened.body
        wid = opened.json()["workspace"]["workspace_id"]
        epoch_before = opened.json()["binding_epoch"]

        target_new = root / "target-new"
        target_new.mkdir()
        r_prev = (
            await fixture.client.post(
                "/v1/workspaces/resolve",
                {"action": "relink", "path": str(target_new), "workspace_id": wid},
            )
        ).json()

        # Partial relink expectations and relink expectations on rename -> 400.
        assert (
            await fixture.client.post(
                f"/v1/workspaces/{wid}/relink",
                {
                    "command_id": "cmd_rel_partial",
                    "expected_revision": r_prev["revision"],
                    "path": str(target_new),
                    "expected_old_path": str(swappable),
                },
            )
        ).status == 400
        assert (
            await fixture.client.post(
                f"/v1/workspaces/{wid}/rename",
                {
                    "command_id": "cmd_ren_extra",
                    "expected_revision": r_prev["revision"],
                    "display_name": "NewName",
                    "expected_old_path": str(swappable),
                    "expected_root": str(target_new),
                    "expected_directory_token": r_prev["directory_token"],
                },
            )
        ).status == 400

        # Swap target_new before relink -> 409 STALE.
        shutil.rmtree(target_new)
        target_new.mkdir()
        stale_relink = await fixture.client.post(
            f"/v1/workspaces/{wid}/relink",
            {
                "command_id": "cmd_rel_stale",
                "expected_revision": r_prev["revision"],
                "path": str(target_new),
                "expected_old_path": str(swappable),
                "expected_root": r_prev["resolved_root"],
                "expected_directory_token": r_prev["directory_token"],
            },
        )
        assert stale_relink.status == 409
        assert stale_relink.json()["error"]["code"] == "stale"

        # Fresh preview -> relink succeeds and increments binding_epoch.
        r_prev2 = (
            await fixture.client.post(
                "/v1/workspaces/resolve",
                {"action": "relink", "path": str(target_new), "workspace_id": wid},
            )
        ).json()
        relinked = await fixture.client.post(
            f"/v1/workspaces/{wid}/relink",
            {
                "command_id": "cmd_rel_ok",
                "expected_revision": r_prev2["revision"],
                "path": str(target_new),
                "expected_old_path": str(swappable),
                "expected_root": r_prev2["resolved_root"],
                "expected_directory_token": r_prev2["directory_token"],
            },
        )
        assert relinked.status == 200, relinked.body
        assert relinked.json()["workspace"]["path"] == str(target_new)
        assert relinked.json()["binding_epoch"] > epoch_before

        # Replay hashes the full current request, including unset preview fields.
        new_dir = root / "new-dir"
        new_dir.mkdir()
        expected_payload = {
            "workspace_id": None,
            "command_id": "cmd_open_replay",
            "action": "open",
            "path": str(new_dir),
            "name": None,
            "display_name": None,
            "expected_revision": None,
            "expected_root": None,
            "expected_workspace_id": None,
            "expected_outcome": None,
            "expected_directory_token": None,
        }
        opened = await fixture.client.post(
            "/v1/workspaces",
            {"command_id": "cmd_open_replay", "action": "open", "path": str(new_dir)},
        )
        assert opened.status == 200
        stored_receipt = await fixture.on_core(
            lambda: fixture.host.context.journal.get_application_command_receipt(
                fixture.host.context.workspace_id, "cmd_open_replay"
            )
        )
        assert stored_receipt is not None
        assert stored_receipt.request_digest == request_digest(
            "workspace_register", expected_payload
        )
        replay = await fixture.client.post(
            "/v1/workspaces",
            {"command_id": "cmd_open_replay", "action": "open", "path": str(new_dir)},
        )
        assert replay.status == 200
        assert replay.json()["disposition"] == "replay"
    finally:
        fixture.close()


async def test_create_post_creation_resolution_change_leaves_dir_without_registering(
    tmp_path, monkeypatch
):
    fixture = ServerFixture(tmp_path)
    try:
        root = tmp_path.resolve()
        parent = root / "parent-git-race"
        parent.mkdir()

        c_preview = (
            await fixture.client.post(
                "/v1/workspaces/resolve",
                {"action": "create", "path": str(parent), "name": "new-folder"},
            )
        ).json()
        assert c_preview["outcome"] == "create_new"
        assert c_preview["resolved_root"] == str(parent / "new-folder")

        rev_before = (await fixture.client.get("/v1/workspaces")).json()["revision"]

        dirs = fixture.host.context.workspaces.directories
        orig_create_verified = dirs.create_verified

        def create_and_add_git(p, name, *, expected_parent_entity=None):
            result = orig_create_verified(p, name, expected_parent_entity=expected_parent_entity)
            # Simulate parent becoming a git repo right as the child is created.
            (Path(p) / ".git").mkdir()
            return result

        monkeypatch.setattr(dirs, "create_verified", create_and_add_git)

        res = await fixture.client.post(
            "/v1/workspaces",
            {
                "command_id": "cmd_create_drift",
                "action": "create",
                "path": str(parent),
                "name": "new-folder",
                "expected_revision": c_preview["revision"],
                "expected_root": c_preview["resolved_root"],
                "expected_workspace_id": None,
                "expected_outcome": c_preview["outcome"],
                "expected_directory_token": c_preview["directory_token"],
            },
        )
        assert res.status == 409
        assert res.json()["error"]["code"] == "stale"
        assert res.json()["error"]["details"] == {
            "reason": "create_resolution_changed",
            "refresh_required": True,
        }
        # Directory remains on disk, no YAML index change, no success receipt persisted.
        assert (parent / "new-folder").is_dir()
        assert (await fixture.client.get("/v1/workspaces")).json()["revision"] == rev_before
        stored = await fixture.on_core(
            lambda: fixture.host.context.journal.get_application_command_receipt(
                fixture.host.context.workspace_id, "cmd_create_drift"
            )
        )
        assert stored is None
    finally:
        fixture.close()


async def test_workspace_command_receipt_verification(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        root = tmp_path.resolve()
        listing = (await fixture.client.get("/v1/workspaces")).json()
        owner_id = listing["receipt_owner_id"]
        assert owner_id == fixture.host.context.workspace_id

        project_b = root / "project-b"
        project_b.mkdir()
        p_b = (
            await fixture.client.post(
                "/v1/workspaces/resolve", {"action": "open", "path": str(project_b)}
            )
        ).json()
        reg_payload = {
            "command_id": "cmd_reg_b",
            "action": "open",
            "path": str(project_b),
            "expected_revision": p_b["revision"],
            "expected_root": p_b["resolved_root"],
            "expected_workspace_id": None,
            "expected_outcome": p_b["outcome"],
            "expected_directory_token": p_b["directory_token"],
        }
        reg_res = await fixture.client.post("/v1/workspaces", reg_payload)
        assert reg_res.status == 200
        wid_b = reg_res.json()["workspace"]["workspace_id"]

        # Found & matched under A's receipt_owner_id.
        check_a = await fixture.client.post(
            "/v1/workspaces/command-receipt",
            {
                "receipt_owner_id": owner_id,
                "command_id": "cmd_reg_b",
                "operation": "workspace_register",
                "payload": reg_payload,
            },
        )
        assert check_a.status == 200, check_a.body
        body_a = check_a.json()
        assert body_a["found"] is True
        assert body_a["matched"] is True
        assert body_a["receipt"]["result_id"] == wid_b
        assert body_a["receipt"]["result_kind"] == "workspace"
        assert set(body_a["receipt"].keys()) == {
            "command_id",
            "operation",
            "result_kind",
            "result_id",
            "created_at",
        }
        assert str(project_b) not in check_a.body.decode()

        # NOT found under B's workspace_id.
        check_b = await fixture.client.post(
            "/v1/workspaces/command-receipt",
            {
                "receipt_owner_id": wid_b,
                "command_id": "cmd_reg_b",
                "operation": "workspace_register",
                "payload": reg_payload,
            },
        )
        assert check_b.status == 200
        assert check_b.json() == {"found": False, "matched": False, "receipt": None}

        # Remove B; both registration and removal receipts remain verifiable under A's receipt_owner_id.
        rev_now = (await fixture.client.get("/v1/workspaces")).json()["revision"]
        rem_payload = {"command_id": "cmd_rem_b", "expected_revision": rev_now}
        rem_res = await fixture.client.post(f"/v1/workspaces/{wid_b}/remove", rem_payload)
        assert rem_res.status == 200

        check_after_rem = await fixture.client.post(
            "/v1/workspaces/command-receipt",
            {
                "receipt_owner_id": owner_id,
                "command_id": "cmd_reg_b",
                "operation": "workspace_register",
                "payload": reg_payload,
            },
        )
        assert check_after_rem.status == 200
        assert check_after_rem.json()["matched"] is True

        check_rem_op = await fixture.client.post(
            "/v1/workspaces/command-receipt",
            {
                "receipt_owner_id": owner_id,
                "command_id": "cmd_rem_b",
                "operation": "workspace_remove",
                "workspace_id": wid_b,
                "payload": rem_payload,
            },
        )
        assert check_rem_op.status == 200
        assert check_rem_op.json()["matched"] is True
        assert check_rem_op.json()["receipt"]["result_id"] == wid_b

        # Wrong payload / wrong workspace_id / wrong operation -> found=True, matched=False, receipt=None.
        wrong_payload = {**reg_payload, "path": str(root / "other-secret-sk-12345678901234567890")}
        res_wrong_payload = await fixture.client.post(
            "/v1/workspaces/command-receipt",
            {
                "receipt_owner_id": owner_id,
                "command_id": "cmd_reg_b",
                "operation": "workspace_register",
                "payload": wrong_payload,
            },
        )
        assert res_wrong_payload.status == 200
        assert res_wrong_payload.json() == {"found": True, "matched": False, "receipt": None}
        assert "other-secret" not in res_wrong_payload.body.decode()
        assert "sk-" not in res_wrong_payload.body.decode()

        res_wrong_wid = await fixture.client.post(
            "/v1/workspaces/command-receipt",
            {
                "receipt_owner_id": owner_id,
                "command_id": "cmd_rem_b",
                "operation": "workspace_remove",
                "workspace_id": owner_id,
                "payload": rem_payload,
            },
        )
        assert res_wrong_wid.status == 200
        assert res_wrong_wid.json() == {"found": True, "matched": False, "receipt": None}

        # Session operation or mismatched action payload rejected with 400 INVALID.
        res_session_op = await fixture.client.post(
            "/v1/workspaces/command-receipt",
            {
                "receipt_owner_id": owner_id,
                "command_id": "cmd_ses",
                "operation": "chat_fork",
                "payload": {},
            },
        )
        assert res_session_op.status == 400
        assert res_session_op.json()["error"]["code"] == "invalid"

        res_bad_action = await fixture.client.post(
            "/v1/workspaces/command-receipt",
            {
                "receipt_owner_id": owner_id,
                "command_id": "cmd_rem_b",
                "operation": "workspace_rename",
                "workspace_id": wid_b,
                "payload": rem_payload,
            },
        )
        assert res_bad_action.status == 400
        assert res_bad_action.json()["error"]["code"] == "invalid"
    finally:
        fixture.close()
