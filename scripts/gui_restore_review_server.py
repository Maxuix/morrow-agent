"""Serve the built GUI and a real Core with a scripted change-review task."""

import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import uvicorn  # noqa: E402

from morrow.server.app import create_asgi_app  # noqa: E402
from test_stage8_chat_submission import drain, new_session  # noqa: E402
from test_stage8_core_api import ServerFixture  # noqa: E402
from test_workspace_change_routes import seed  # noqa: E402

PORT = int(os.environ.get("MORROW_REVIEW_PORT", "8871"))
TOKEN = "restore-review-fixture"
BEFORE = b'def render():\n    return "user"\n'
AFTER = b'def render():\n    return "agent"\n'


async def main(directory, multi=False):
    fixture = ServerFixture(
        directory, scripts=[["Review fixture ready."], ["Review fixture ready."]]
    )
    try:
        sid, root = await new_session(fixture)
        submitted = await fixture.client.post(
            root + "/interactions", {"client_message_id": "fixture", "text": "Review the change."}
        )
        assert submitted.status == 202, submitted.body
        await drain(fixture, sid)
        receipt = (await fixture.client.get(root + "/interactions/fixture")).json()["receipt"]
        task = await fixture.on_core(
            lambda: (
                fixture.host.context.journal.get_turn(
                    fixture.workspace_id, receipt["turn_id"]
                ).task_run_id
            )
        )
        await seed(fixture, sid, task, path="a.py", before=BEFORE, after=AFTER)
        files = {"a.py": str(fixture.workspace_dir / "a.py")}
        if multi:
            import hashlib

            from morrow.core.workspace_changes import FileManifest, WorkspaceChange
            from test_workspace_change_routes import identity

            def seed_second():
                c = fixture.host.context
                snapshots = [
                    c.api.artifacts.publish_workspace_snapshot(
                        raw, session_id=sid, task_run_id=task
                    )
                    for raw in (BEFORE, AFTER)
                ]
                manifests = [
                    FileManifest(
                        exists=True,
                        sha256=hashlib.sha256(raw).hexdigest(),
                        byte_size=len(raw),
                        mode=0o644,
                        snapshot_id=snapshot.artifact_id,
                    )
                    for raw, snapshot in zip((BEFORE, AFTER), snapshots, strict=True)
                ]
                (fixture.workspace_dir / "b.py").write_bytes(AFTER)
                (fixture.workspace_dir / "b.py").chmod(0o644)
                return c.journal.workspace_changes.insert(
                    WorkspaceChange(
                        change_id="chg_two",
                        workspace_id=fixture.workspace_id,
                        root_identity=identity(fixture.workspace_dir),
                        session_id=sid,
                        task_run_id=task,
                        mutation_key="tex_two:1",
                        path="b.py",
                        operation="replace",
                        before=manifests[0],
                        after=manifests[1],
                        effect_state="applied",
                    )
                )

            await fixture.on_core(seed_second)
            files["b.py"] = str(fixture.workspace_dir / "b.py")
        (directory / "facts.json").write_text(
            json.dumps(
                {
                    "url": f"http://127.0.0.1:{PORT}/#token={TOKEN}",
                    "file": str(fixture.workspace_dir / "a.py"),
                    "files": files,
                    "multi": multi,
                }
            )
        )
        app = create_asgi_app(
            fixture.host,
            auth_token=TOKEN,
            gui_static_dir=ROOT / "src/morrow/gui_static",
            listen_port=PORT,
        )
        await uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning", access_log=False)
        ).serve()
    finally:
        fixture.close()


if __name__ == "__main__":
    main_args = [arg for arg in sys.argv[1:] if arg != "--multi"]
    asyncio.run(main(Path(main_args[0]), multi="--multi" in sys.argv[1:]))
