"""Chat-facing preset preference and quick-save endpoints over production Core."""

import asyncio
import threading

import pytest

from morrow.core.models import ModelRef
from morrow.server.workspaces import MAX_WORKSPACE_RUNTIMES
from morrow.services.workspace import WorkspaceWriterLock
from test_stage8_chat_submission import new_session
from test_stage8_core_api import ServerFixture

MODEL = ModelRef(provider_id="fake-provider", model_id="m1")


def presets_root(fx):
    return f"/v1/workspaces/{fx.workspace_id}/agent-presets"


async def test_preset_catalog_lists_fixed_roles_and_availability(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        sid, root = await new_session(fx)
        assert sid
        page = await fx.client.get(presets_root(fx))
        assert page.status == 200, page.body
        body = page.json()
        assert [row["role"] for row in body["presets"]] == ["general", "explore", "review"]
        assert all(row["preference"] is None for row in body["presets"])
        assert all(row["preference_source"] == "inherit_session" for row in body["presets"])
        assert body["revision"] == 0
        capabilities = await fx.client.get("/v1/capabilities")
        features = capabilities.json()["features"]
        assert features["agent_presets"]["available"] is True
        assert features["agent_quick_save"]["available"] is True
    finally:
        fx.close()


async def test_preference_put_occ_and_save_time_validation(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        sid, _root = await new_session(fx)
        assert sid
        first = await fx.client.request(
            "PUT",
            presets_root(fx) + "/builtin_general",
            body={
                "command_id": "cmd_pref_1",
                "definition_id": "builtin_general",
                "preference": {
                    "definition_id": "builtin_general",
                    "model": {"provider_id": "fake-provider", "model_id": "m1"},
                },
                "expected_revision": 0,
            },
        )
        assert first.status == 200, first.body
        assert first.json()["revision"] == 1
        page = await fx.client.get(presets_root(fx))
        general = next(row for row in page.json()["presets"] if row["role"] == "general")
        assert general["preference_source"] == "preset_preference"
        assert general["preference"]["model"] == {"provider_id": "fake-provider", "model_id": "m1"}

        stale = await fx.client.request(
            "PUT",
            presets_root(fx) + "/builtin_general",
            body={
                "command_id": "cmd_pref_2",
                "definition_id": "builtin_general",
                "preference": {
                    "definition_id": "builtin_general",
                    "model": {"provider_id": "fake-provider", "model_id": "m2"},
                },
                "expected_revision": 0,
            },
        )
        assert stale.status == 409, stale.body

        # An unsupported explicit effort is rejected at save time, not at task start.
        unsupported = await fx.client.request(
            "PUT",
            presets_root(fx) + "/builtin_explore",
            body={
                "command_id": "cmd_pref_3",
                "definition_id": "builtin_explore",
                "preference": {
                    "definition_id": "builtin_explore",
                    "model": {"provider_id": "fake-provider", "model_id": "m1"},
                    "generation": {"mode": "explicit", "value": "high"},
                },
                "expected_revision": 1,
            },
        )
        assert unsupported.status == 400, unsupported.body

        wrong_target = await fx.client.request(
            "PUT",
            presets_root(fx) + "/builtin_review",
            body={
                "command_id": "cmd_pref_4",
                "definition_id": "builtin_general",
                "preference": {"definition_id": "builtin_general"},
                "expected_revision": 1,
            },
        )
        assert wrong_target.status == 400, wrong_target.body
    finally:
        fx.close()


async def test_quick_save_is_available_and_replays_one_receipt(tmp_path):
    fx = ServerFixture(tmp_path, scripts=[[]])
    try:
        sid, _root = await new_session(fx)
        assert sid
        body = {
            "command_id": "cmd_quick_1",
            "name": "Helper Agent",
            "purpose": "Inspect recovery tests",
            "prompt": "Inspect the assigned files and report findings.",
            "tools": ["read", "grep"],
        }
        saved = await fx.client.post("/v1/agent-definitions/quick-save", body)
        assert saved.status == 200, saved.body
        result = saved.json()
        assert result["definition_id"] == "helper-agent"
        assert result["enabled"] is True
        assert (
            result["available_version_id"]
            == result["agent_definition"]["published_version"]["version_id"]
        )

        replay = await fx.client.post("/v1/agent-definitions/quick-save", body)
        assert replay.status == 200, replay.body
        assert (
            replay.json()["agent_definition"]["published_version"]["version_id"]
            == result["available_version_id"]
        )
        assert replay.json()["receipt"]["disposition"] == "replay"

        def facts():
            backend = fx.host.context.journal._backend
            return backend.read_one(
                "SELECT count(*) FROM agent_definition_versions WHERE workspace_id=? AND definition_id='helper-agent'",
                (fx.workspace_id,),
            )[0]

        assert await fx.on_core(facts) == 1

        conflict = await fx.client.post(
            "/v1/agent-definitions/quick-save", {**body, "prompt": "A different prompt entirely."}
        )
        assert conflict.status == 409, conflict.body

        listing = await fx.client.get("/v1/catalog/agent-definitions")
        assert any(
            item["definition_id"] == "helper-agent" for item in listing.json()["agent_definitions"]
        )
    finally:
        fx.close()


def register_workspace(fx, folder):
    folder.mkdir()
    service = fx.app.workspace_service
    return service.confirm(service.resolve(folder)).workspace_id


PRESETS = "/agent-presets"
SAVE = "/agent-definitions/quick-save"
PREFERENCE = {
    "command_id": "cmd_scoped_pref",
    "definition_id": "builtin_general",
    "preference": {"definition_id": "builtin_general"},
    "expected_revision": 0,
}
QUICK_SAVE = {
    "command_id": "cmd_scoped_save",
    "name": "Scoped Agent",
    "prompt": "Inspect the assigned files.",
}


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("GET", PRESETS, None),
        ("PUT", PRESETS + "/builtin_general", PREFERENCE),
        ("POST", SAVE, QUICK_SAVE),
    ],
)
async def test_agent_routes_resolve_cold_and_warm_workspaces_on_core(
    tmp_path, monkeypatch, method, suffix, body
):
    import morrow.server.composition as composition

    fx = ServerFixture(tmp_path)
    try:
        wid = await fx.on_core(lambda: register_workspace(fx, tmp_path / "cold"))
        registry = fx.host.context.workspaces
        owner = await fx.on_core(threading.get_ident)
        calls = []
        original_get = registry.get
        original_build = composition._build_management_context

        def get(workspace_id):
            calls.append(("get", workspace_id, threading.get_ident()))
            return original_get(workspace_id)

        def build(*args, **kwargs):
            calls.append(("build", args[1].workspace_id, threading.get_ident()))
            return original_build(*args, **kwargs)

        monkeypatch.setattr(registry, "get", get)
        monkeypatch.setattr(composition, "_build_management_context", build)
        for workspace_id in (wid, wid, fx.workspace_id):
            request_body = body
            if body is not None and workspace_id == fx.workspace_id:
                request_body = {**body, "command_id": body["command_id"] + "_default"}
            response = await fx.client.request(
                method, f"/v1/workspaces/{workspace_id}{suffix}", body=request_body
            )
            assert response.status == 200, response.body
            if body is not None:
                assert response.json()["receipt"]["workspace_id"] == workspace_id
        assert calls == [
            ("get", wid, owner),
            ("build", wid, owner),
            ("get", wid, owner),
            ("get", fx.workspace_id, owner),
        ]
        if method == "POST":

            def published_versions():
                return registry.get(wid).journal._backend.read_one(
                    "SELECT count(*) FROM agent_definition_versions "
                    "WHERE workspace_id=? AND definition_id='scoped-agent'",
                    (wid,),
                )[0]

            assert await fx.on_core(published_versions) == 1
        if method == "PUT":
            stale = await fx.client.request(
                method,
                f"/v1/workspaces/{wid}{suffix}",
                body={**body, "command_id": "cmd_scoped_stale"},
            )
            assert stale.status == 409, stale.body
    finally:
        fx.close()


@pytest.mark.parametrize("change", ["malformed", "remove", "evict"])
async def test_scoped_quick_save_resolves_after_streamed_body(tmp_path, change):
    fx = ServerFixture(tmp_path)
    try:
        registry = fx.host.context.workspaces
        target = await fx.on_core(lambda: register_workspace(fx, tmp_path / "target"))
        others = [
            await fx.on_core(lambda i=i: register_workspace(fx, tmp_path / f"other-{i}"))
            for i in range(MAX_WORKSPACE_RUNTIMES - 1)
        ]
        await fx.on_core(lambda: [registry.get(wid) for wid in others])
        middleware = fx.client.app
        original_app = middleware.app
        path = f"/v1/workspaces/{target}{SAVE}"
        assert (
            sum(
                route.path == f"/v1/workspaces/{{workspace_id}}{SAVE}"
                and "POST" in (getattr(route, "methods", None) or ())
                for route in original_app.routes
            )
            == 1
        )
        if change == "malformed":
            malformed = await fx.client.post(path, b"{")
            assert malformed.status == 400
            assert set(await fx.on_core(lambda: tuple(registry.contexts))) == {
                fx.workspace_id,
                *others,
            }
            return
        if change == "evict":
            await fx.on_core(lambda: registry.get(target))
            await fx.on_core(lambda: registry.get(fx.workspace_id))
        before = await fx.on_core(lambda: tuple(registry.contexts))

        reading = asyncio.Event()
        resume = asyncio.Event()

        async def with_slow_body(scope, receive, send):
            async def blocked_receive():
                reading.set()
                await resume.wait()
                return await receive()

            await original_app(scope, blocked_receive, send)

        middleware.app = with_slow_body
        pending = asyncio.create_task(fx.client.post(path, QUICK_SAVE))
        try:
            await asyncio.wait_for(reading.wait(), timeout=5)
            assert await fx.on_core(lambda: tuple(registry.contexts)) == before

            def change_workspace():
                if change == "remove":
                    service = fx.app.workspace_service
                    service.update_entry(
                        target, removed=True, expected_revision=service._entries().revision
                    )
                else:
                    registry.unload(target)

            await fx.on_core(change_workspace)
        finally:
            resume.set()
            result = await pending
            middleware.app = original_app
        assert result.status == (403 if change == "remove" else 200), result.body
        if change == "evict":
            assert result.json()["receipt"]["workspace_id"] == target
        default = await fx.client.get("/v1/catalog/agent-definitions")
        assert all(
            item["definition_id"] != "scoped-agent" for item in default.json()["agent_definitions"]
        )
    finally:
        fx.close()


async def test_scoped_agent_writes_respect_writer_lock_and_maintenance(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        registry = fx.host.context.workspaces
        wid = await fx.on_core(lambda: register_workspace(fx, tmp_path / "locked"))
        path = f"/v1/workspaces/{wid}{SAVE}"
        with WorkspaceWriterLock(fx.app.data_root, wid):
            locked = await fx.client.post(path, QUICK_SAVE)
            assert locked.status == 503, locked.body
        await fx.on_core(lambda: registry.get(wid))
        await fx.on_core(lambda: setattr(registry, "maintaining", True))
        try:
            maintenance = await fx.client.post(path, QUICK_SAVE)
            assert maintenance.status == 503, maintenance.body
        finally:
            await fx.on_core(lambda: setattr(registry, "maintaining", False))
        saved = await fx.client.post(path, QUICK_SAVE)
        assert saved.status == 200, saved.body
        assert saved.json()["receipt"]["workspace_id"] == wid
    finally:
        fx.close()


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [("PUT", PRESETS + "/builtin_general", PREFERENCE), ("POST", SAVE, QUICK_SAVE)],
)
async def test_agent_writes_reject_foreign_command_id_before_writing(
    tmp_path, method, suffix, body
):
    fx = ServerFixture(tmp_path)
    try:
        wid = await fx.on_core(lambda: register_workspace(fx, tmp_path / "other"))
        first = await fx.client.request(method, f"/v1/workspaces/{wid}{suffix}", body=body)
        assert first.status == 200, first.body
        default = f"/v1/workspaces/{fx.workspace_id}"
        rejected = await fx.client.request(method, default + suffix, body=body)
        assert rejected.status == 409, rejected.body
        if method == "PUT":
            view = await fx.client.get(default + PRESETS)
            assert view.json()["revision"] == 0
        else:
            view = await fx.client.get(default + "/catalog/agent-definitions")
            assert all(
                item["definition_id"] != "scoped-agent" for item in view.json()["agent_definitions"]
            )
        retry = await fx.client.request(
            method, default + suffix, body={**body, "command_id": body["command_id"] + "_default"}
        )
        assert retry.status == 200, retry.body
        assert retry.json()["receipt"]["workspace_id"] == fx.workspace_id
    finally:
        fx.close()


async def test_quick_save_respects_head_preserves_policy_and_replays_exact_version(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        url = "/v1/agent-definitions/quick-save"
        base = dict(
            name="Demo One",
            prompt="Read only",
            tools=["read"],
            generation={"mode": "model_default"},
            command_id="cmd_create",
        )
        first = (await fx.client.post(url, base)).json()
        old = first["agent_definition"]
        await fx.host.execute_command(
            lambda: fx.host.context.management.set_agent_enabled(
                "demo-one", enabled=False, expected_head_revision=1
            )
        )
        stale = {
            **base,
            "expected_source_revision": 1,
            "expected_head_revision": 1,
            "command_id": "cmd_stale",
        }
        assert (await fx.client.post(url, stale)).status == 409
        assert (
            await fx.client.post(
                url,
                {
                    **stale,
                    "expected_head_revision": 0,
                    "name": "Demo-One",
                    "prompt": "Wrong",
                    "command_id": "cmd_conflict",
                },
            )
        ).status == 409
        replay = (await fx.client.post(url, base)).json()
        assert not replay["enabled"]
        assert replay["agent_definition"]["source_revision"] == 1
        assert replay["agent_definition"]["source"] == old["source"]
        edit = dict(
            name="Demo One",
            base_definition_id="demo-one",
            prompt="Read only",
            purpose="New",
            expected_source_revision=1,
            expected_head_revision=2,
            command_id="cmd_edit",
        )
        updated = (await fx.client.post(url, edit)).json()
        assert updated["enabled"]
        assert updated["agent_definition"]["source"] == {**old["source"], "description": "New"}
        again = (await fx.client.post(url, base)).json()
        assert (
            again["available_version_id"]
            == first["available_version_id"]
            != updated["available_version_id"]
        )
        assert again["agent_definition"] == updated["agent_definition"]
        clone = await fx.client.post(
            url,
            {
                **edit,
                "name": "Different",
                "save_as": True,
                "expected_source_revision": 2,
                "expected_head_revision": 0,
                "command_id": "cmd_clone",
            },
        )
        assert clone.status == 200
        assert clone.json()["agent_definition"]["source"]["access_mode_ceiling"] == "read"
    finally:
        fx.close()


async def test_preference_replay_returns_original_revision_and_payload(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        url = presets_root(fx) + "/builtin_general"
        original = {
            **PREFERENCE,
            "preference": {**PREFERENCE["preference"], "model": MODEL.model_dump()},
        }
        first = (await fx.client.request("PUT", url, body=original)).json()
        later = await fx.client.request(
            "PUT", url, body={**PREFERENCE, "command_id": "cmd_next", "expected_revision": 1}
        )
        assert later.status == 200
        replay = (await fx.client.request("PUT", url, body=original)).json()
        assert first["revision"] == replay["revision"] == 1
        assert replay["preference"] == first["preference"]
    finally:
        fx.close()
