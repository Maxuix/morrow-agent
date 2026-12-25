"""Stage 8 Subplan 4: GUI static serving and `morrow gui` wiring tests.

The prebuilt GUI bundle is served read-only from the same loopback origin as
the API: GET/HEAD only, confined to the asset root with an extension
allowlist, security headers on every response, and token-free local GUI API
access. Headless `/v1/*` keeps its full token gate.
"""

from __future__ import annotations

import asyncio
import os
import threading
import webbrowser
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from fixtures.core_api_client import CoreApiVerificationClient
from morrow.core.capabilities import PermissionPreset
from morrow.interfaces import gui_cli
from morrow.interfaces.cli import app as cli_app
from morrow.interfaces.serve_cli import public_base_url
from morrow.server.app import create_asgi_app
from morrow.server.static import gui_assets_available
from test_stage8_core_api import SERVE_TOKEN, ServerFixture

INDEX_HTML = b'<!doctype html><html><head><title>Morrow</title></head><body><div id="root"></div></body></html>'
APP_JS = b"console.log('morrow gui');"


class GuiFixture(ServerFixture):
    """ServerFixture whose ASGI app also mounts a prebuilt GUI bundle."""

    def __init__(self, tmp_path) -> None:
        super().__init__(tmp_path)
        self.gui_dir = tmp_path / "gui_static"
        (self.gui_dir / "assets").mkdir(parents=True)
        (self.gui_dir / "index.html").write_bytes(INDEX_HTML)
        (self.gui_dir / "assets" / "app.A1B2C3.js").write_bytes(APP_JS)
        (self.gui_dir / "assets" / "inter.woff2").write_bytes(b"wOF2fake")
        (self.gui_dir / "NOTICES.md").write_bytes(b"# notices\n")
        (self.gui_dir / "payload.sh").write_bytes(b"echo nope")
        self.client = CoreApiVerificationClient(
            create_asgi_app(
                self.host,
                auth_token=SERVE_TOKEN,
                ws_ping_seconds=7200,
                gui_static_dir=self.gui_dir,
            ),
            token=SERVE_TOKEN,
        )


@pytest.fixture
def gfx(tmp_path):
    fixture = GuiFixture(tmp_path)
    yield fixture
    fixture.close()


def _headers(response):
    return dict(response.headers)


async def test_static_index_served_without_token_and_hardened(gfx):
    response = await gfx.client.get("/", token="")
    assert response.status == 200
    assert response.body == INDEX_HTML
    headers = _headers(response)
    assert headers["content-type"].startswith("text/html")
    assert "default-src 'self'" in headers["content-security-policy"]
    assert "script-src 'self'" in headers["content-security-policy"]
    assert "style-src 'self' 'unsafe-inline'" in headers["content-security-policy"]
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["cache-control"] == "no-cache"


async def test_hashed_assets_are_immutable_and_typed(gfx):
    response = await gfx.client.get("/assets/app.A1B2C3.js", token="")
    assert response.status == 200
    assert response.body == APP_JS
    headers = _headers(response)
    assert headers["content-type"].startswith("text/javascript")
    assert "immutable" in headers["cache-control"]
    font = await gfx.client.get("/assets/inter.woff2", token="")
    assert font.status == 200
    assert _headers(font)["content-type"] == "font/woff2"
    notices = await gfx.client.get("/NOTICES.md", token="")
    assert notices.status == 200


@pytest.mark.parametrize(
    "asset", ["/", "/assets/app.A1B2C3.js", "/assets/app.css", "/assets/inter.woff2"]
)
async def test_static_head_matches_get_without_reading_the_body(gfx, monkeypatch, asset):
    (gfx.gui_dir / "assets" / "app.css").write_bytes(b"body { color: black }")
    expected = await gfx.client.get(asset, token="")
    assert expected.status == 200
    path = (gfx.gui_dir / (asset.lstrip("/") or "index.html")).resolve()
    _assert_no_body_reader(monkeypatch, path)
    head = await gfx.client.request("HEAD", asset, token="")
    assert head.status == expected.status
    assert head.body == b""
    assert _headers(head) == _headers(expected)
    assert _headers(head)["content-length"] == str(len(expected.body))


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("change", ["removed", "directory", "replacement", "unreadable"])
async def test_static_rechecks_file_at_open(gfx, monkeypatch, method, change):
    path = (gfx.gui_dir / "assets" / "app.A1B2C3.js").resolve()
    original_open = os.open
    original_path_open = Path.open
    original_moved = path.with_suffix(".old")

    def before_open():
        if change == "unreadable":
            raise PermissionError("synthetic file access failure")
        path.rename(original_moved)
        if change == "directory":
            path.mkdir()
        elif change == "replacement":
            path.write_bytes(b"replacement")

    def checked_open(name, flags, *args, dir_fd=None, **kwargs):
        if dir_fd is not None and name == path.name:
            before_open()
        return original_open(name, flags, *args, dir_fd=dir_fd, **kwargs)

    def checked_path_open(self, *args, **kwargs):
        if self == path:
            before_open()
        return original_path_open(self, *args, **kwargs)

    # The two hooks cover the existing and descriptor-relative opens.
    monkeypatch.setattr(os, "open", checked_open)
    monkeypatch.setattr(Path, "open", checked_path_open)
    response = await gfx.client.request(method, "/assets/" + path.name, token="")
    assert response.status == 404
    if method == "HEAD":
        assert response.body == b""
    else:
        assert response.json() == {"error": {"code": "not_found", "message": "unknown path"}}


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("failure", ["resolve", "stat", "fstat", "ancestor_open"])
async def test_static_filesystem_errors_are_safe_at_each_lookup_step(
    gfx, monkeypatch, method, failure
):
    asset = gfx.gui_dir / "assets" / "app.A1B2C3.js"
    realpath, stat, fstat, open_fd = os.path.realpath, os.stat, os.fstat, os.open
    info = asset.stat()

    def resolve(path, *args, **kwargs):
        if Path(path) == asset_path and failure == "resolve":
            raise PermissionError("synthetic path lookup failure")
        return realpath(path, *args, **kwargs)

    def stat_file(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and path == asset.name and failure == "stat":
            raise FileNotFoundError("synthetic metadata lookup failure")
        return stat(path, *args, **kwargs)

    def stat_fd(fd):
        found = fstat(fd)
        if (found.st_dev, found.st_ino) == (info.st_dev, info.st_ino) and failure == "fstat":
            raise PermissionError("synthetic descriptor metadata failure")
        return found

    def open_part(path, flags, *args, dir_fd=None, **kwargs):
        if dir_fd is not None and path == "assets" and failure == "ancestor_open":
            assert flags & os.O_NOFOLLOW and flags & os.O_DIRECTORY
            raise NotADirectoryError("synthetic directory entry changed during lookup")
        return open_fd(path, flags, *args, dir_fd=dir_fd, **kwargs)

    asset_path = asset.resolve()
    monkeypatch.setattr(os.path, "realpath", resolve)
    monkeypatch.setattr(os, "stat", stat_file)
    monkeypatch.setattr(os, "fstat", stat_fd)
    monkeypatch.setattr(os, "open", open_part)
    response = await gfx.client.request(method, "/assets/" + asset_path.name, token="")
    assert response.status == 404
    if method == "HEAD":
        assert response.body == b""
    else:
        assert response.json() == {"error": {"code": "not_found", "message": "unknown path"}}


@pytest.mark.parametrize("failure", [OSError, RuntimeError])
async def test_static_get_only_translates_file_read_errors(gfx, monkeypatch, failure):
    asset = (gfx.gui_dir / "assets" / "app.A1B2C3.js").resolve()
    original_open = Path.open
    original_fdopen = os.fdopen
    info = asset.stat()

    class FailingReader:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            raise failure("synthetic read failure")

    def bad_path_reader(self, *args, **kwargs):
        if self == asset:
            return FailingReader()
        return original_open(self, *args, **kwargs)

    def bad_fd_reader(fd, *args, **kwargs):
        found = os.fstat(fd)
        if (found.st_dev, found.st_ino) == (info.st_dev, info.st_ino):
            return FailingReader()
        return original_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(Path, "open", bad_path_reader)
    monkeypatch.setattr(os, "fdopen", bad_fd_reader)
    if failure is RuntimeError:
        with pytest.raises(RuntimeError, match="synthetic read failure"):
            await gfx.client.get("/assets/" + asset.name, token="")
    else:
        response = await gfx.client.get("/assets/" + asset.name, token="")
        assert response.status == 404
        assert response.json() == {"error": {"code": "not_found", "message": "unknown path"}}


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_static_rejects_outside_links_and_keeps_bundled_aliases(gfx, method):
    path = gfx.gui_dir / "alias.js"
    path.symlink_to(gfx.gui_dir / "assets" / "app.A1B2C3.js")
    inside = await gfx.client.request(method, "/alias.js", token="")
    assert inside.status == 200
    assert "immutable" in _headers(inside)["cache-control"]
    path.unlink()
    path.symlink_to(gfx.gui_dir.parent / "other.js")
    (gfx.gui_dir.parent / "other.js").write_bytes(b"outside fixture")
    outside = await gfx.client.request(method, "/alias.js", token="")
    assert outside.status == 404
    if method == "HEAD":
        assert outside.body == b""


@pytest.mark.parametrize("asset", ["/missing.js", "/loop.js", "/assets/bad\x00.js"])
async def test_static_unavailable_head_matches_get_headers(gfx, asset):
    (gfx.gui_dir / "loop.js").symlink_to("loop.js")
    get = await gfx.client.get(asset, token="")
    head = await gfx.client.request("HEAD", asset, token="")
    assert get.status == head.status == 404
    assert get.json() == {"error": {"code": "not_found", "message": "unknown path"}}
    assert _headers(get) == _headers(head)
    assert head.body == b""


async def test_slow_static_get_does_not_hold_up_an_independent_api_request(gfx, monkeypatch):
    path = (gfx.gui_dir / "assets" / "app.A1B2C3.js").resolve()
    info = path.stat()
    original_open = Path.open
    original_fdopen = os.fdopen
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    event_thread = threading.get_ident()

    def stall():
        loop.call_soon_threadsafe(entered.set)
        assert threading.get_ident() != event_thread
        assert release.wait(5), "test did not release static read"

    def slow_path_open(self, *args, **kwargs):
        if self == path:
            stall()
        return original_open(self, *args, **kwargs)

    def slow_fdopen(fd, *args, **kwargs):
        current = os.fstat(fd)
        if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
            stall()
        return original_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(Path, "open", slow_path_open)
    monkeypatch.setattr(os, "fdopen", slow_fdopen)
    asset = asyncio.create_task(gfx.client.get("/assets/" + path.name, token=""))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            meta = await gfx.client.get("/v1/meta", token="")
        assert meta.status == 200
        assert not asset.done()
    finally:
        release.set()
        result = await asset
    assert result.status == 200
    assert result.body == APP_JS


async def test_static_surface_is_confined_and_read_only(gfx):
    traversal = await gfx.client.get("/../pyproject.toml", token="")
    assert traversal.status == 404
    nested = await gfx.client.get("/assets/../../pyproject.toml", token="")
    assert nested.status == 404
    disallowed = await gfx.client.get("/payload.sh", token="")
    assert disallowed.status == 404
    missing = await gfx.client.get("/assets/nope.js", token="")
    assert missing.status == 404
    posted = await gfx.client.post("/", {})
    assert posted.status == 404
    evil = await gfx.client.get("/", token="", origin="https://evil.example")
    assert evil.status == 404
    head = await gfx.client.request("HEAD", "/", token="")
    assert head.status == 200
    assert head.body == b""
    assert _headers(head)["content-length"] == str(len(INDEX_HTML))


async def test_gui_api_does_not_require_token_but_keeps_origin_guard(gfx):
    missing = await gfx.client.get("/v1/meta", token="")
    assert missing.status == 200
    assert "content-security-policy" in _headers(missing)
    no_origin_mutation = await gfx.client.post("/v1/sessions", {}, token="")
    assert no_origin_mutation.status == 403
    local_mutation = await gfx.client.post("/v1/sessions", {}, token="", origin="http://127.0.0.1")
    assert local_mutation.status == 200
    evil_api = await gfx.client.get("/v1/meta", token="", origin="https://evil.example")
    assert evil_api.status == 403


async def test_serve_mode_without_gui_still_rejects_unknown_paths(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        response = await fixture.client.get("/", token="")
        assert response.status == 404
        assert response.json()["error"]["code"] == "not_found"
    finally:
        fixture.close()


def test_gui_url_is_token_free():
    url = gui_cli.gui_url("http://127.0.0.1:43123")
    assert url == "http://127.0.0.1:43123/"
    assert "token=" not in url


def test_gui_assets_availability(tmp_path):
    assert gui_assets_available(tmp_path / "nope") is False
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    assert gui_assets_available(bundle) is False
    (bundle / "index.html").write_bytes(INDEX_HTML)
    assert gui_assets_available(bundle) is True


def test_gui_refuses_to_start_without_assets(tmp_path):
    result = CliRunner().invoke(
        cli_app,
        ["gui", "--gui-dir", str(tmp_path / "missing"), "--state-root", str(tmp_path / "state")],
    )
    assert result.exit_code == 2
    assert "pnpm --dir gui build" in result.output


def test_gui_announce_opens_browser_without_token(monkeypatch, tmp_path):
    captured = {}
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "index.html").write_bytes(INDEX_HTML)
    application = SimpleNamespace(data_root=object())
    identity = SimpleNamespace(workspace_id="ws_gui")

    def fake_serve_core(**kwargs):
        captured["gui_static_dir"] = kwargs["gui_static_dir"]
        kwargs["announce"]("http://127.0.0.1:43999", "tok-xyz")

    opened = []
    monkeypatch.setattr(gui_cli, "build_cli_application", lambda **_kwargs: application)
    monkeypatch.setattr(gui_cli, "_identity", lambda *_args: identity)
    monkeypatch.setattr(gui_cli, "_serve_core", fake_serve_core)
    monkeypatch.setattr(webbrowser, "open", opened.append)

    gui_cli.gui(
        port=0,
        bind="127.0.0.1",
        workspace_id=None,
        directory=tmp_path,
        state_root=tmp_path / "state",
        permission_mode=PermissionPreset.MANUAL,
        no_browser=False,
        gui_dir=bundle,
    )

    assert captured["gui_static_dir"] == bundle
    assert opened == ["http://127.0.0.1:43999/"]


def test_public_base_url_formats_loopback_addresses():
    assert public_base_url("127.0.0.1", 8787) == "http://127.0.0.1:8787"
    assert public_base_url("::1", 8787) == "http://[::1]:8787"


def test_gui_no_browser_prints_plain_url(monkeypatch, tmp_path, capsys):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "index.html").write_bytes(INDEX_HTML)
    application = SimpleNamespace(data_root=object())
    identity = SimpleNamespace(workspace_id="ws_gui")

    def fake_serve_core(**kwargs):
        kwargs["announce"]("http://127.0.0.1:43999", "tok-xyz")

    monkeypatch.setattr(gui_cli, "build_cli_application", lambda **_kwargs: application)
    monkeypatch.setattr(gui_cli, "_identity", lambda *_args: identity)
    monkeypatch.setattr(gui_cli, "_serve_core", fake_serve_core)
    monkeypatch.setattr(webbrowser, "open", lambda _url: None)
    gui_cli.gui(
        port=0,
        bind="127.0.0.1",
        workspace_id=None,
        directory=tmp_path,
        state_root=tmp_path / "state",
        permission_mode=PermissionPreset.MANUAL,
        no_browser=True,
        gui_dir=bundle,
    )
    output = capsys.readouterr().out
    assert "GUI: http://127.0.0.1:43999/" in output
    assert "token=" not in output


def test_gui_help_smoke():
    result = CliRunner().invoke(cli_app, ["gui", "--help"])
    assert result.exit_code == 0
    assert "--no-browser" in result.output


def test_gui_first_launch_registers_selected_directory_once_without_provider(monkeypatch, tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "index.html").write_bytes(INDEX_HTML)
    project = tmp_path / "project"
    project.mkdir()
    captured = []

    def serve(**kwargs):
        application, identity = kwargs["application"], kwargs["identity"]
        config = application.global_store.load()
        assert config.value is None or config.value.providers == {}
        assert identity.path == str(project.resolve())
        entries = application.workspace_service._entries()
        assert list(entries.workspaces) == [identity.workspace_id]
        captured.append((identity.workspace_id, entries.revision))

    monkeypatch.setattr(gui_cli, "_serve_core", serve)
    args = [
        "gui",
        "--gui-dir",
        str(bundle),
        "--dir",
        str(project),
        "--state-root",
        str(tmp_path / "state"),
        "--no-browser",
    ]
    for _ in range(2):
        result = CliRunner().invoke(cli_app, args)
        assert result.exit_code == 0, result.output
    assert captured[0] == captured[1]
    result = CliRunner().invoke(cli_app, [*args, "--workspace-id", "ws_missing"])
    assert result.exit_code == 2
    assert len(captured) == 2


def _assert_no_body_reader(monkeypatch, asset):
    identity = asset.stat()
    path_open, fdopen = Path.open, os.fdopen

    def path_reader(path, *args, **kwargs):
        assert path != asset, "HEAD opened the body reader"
        return path_open(path, *args, **kwargs)

    def fd_reader(fd, *args, **kwargs):
        assert not os.path.samestat(os.fstat(fd), identity), "HEAD opened the body reader"
        return fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(Path, "open", path_reader)
    monkeypatch.setattr(os, "fdopen", fd_reader)


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory traversal permissions")
async def test_static_get_and_head_under_execute_only_ancestor(tmp_path, monkeypatch):
    ancestor = tmp_path / "execute-only-ancestor"
    ancestor.mkdir()
    gfx = GuiFixture(ancestor)
    asset = (gfx.gui_dir / "assets" / "app.A1B2C3.js").resolve()
    euid = os.geteuid()
    try:
        ancestor.chmod(0o111)
        assert ancestor.stat().st_mode & 0o777 == 0o111
        print(f"static permission check: euid={euid}, mode=0111")
        if euid == 0:
            # Root can list a mode-0111 directory. Emulate the denied read-open
            # for this ancestor while preserving normal traversal to the asset.
            real_open = os.open

            def open_as_unprivileged(path, flags, *args, dir_fd=None, **kwargs):
                if path in {ancestor, str(ancestor)} or (
                    dir_fd is not None and path == ancestor.name
                ):
                    raise PermissionError("mode-0111 ancestor denied a directory read-open")
                return real_open(path, flags, *args, dir_fd=dir_fd, **kwargs)

            monkeypatch.setattr(os, "open", open_as_unprivileged)
        else:
            with pytest.raises(PermissionError):
                os.listdir(ancestor)

        url = "/assets/" + asset.name
        get = await gfx.client.get(url, token="")
        assert get.status == 200, get.body
        assert get.body == APP_JS
        with monkeypatch.context() as patch:
            _assert_no_body_reader(patch, asset)
            head = await gfx.client.request("HEAD", url, token="")
        assert head.status == get.status
        assert head.body == b""
        assert _headers(head) == _headers(get)
    finally:
        ancestor.chmod(0o700)
        gfx.close()


async def test_static_fallback_without_posix_fd_support(gfx, monkeypatch):
    from morrow.server import static

    portable_os = SimpleNamespace(
        path=os.path,
        fstat=os.fstat,
        supports_dir_fd=set(),
        supports_follow_symlinks=set(),
    )
    monkeypatch.setattr(static, "os", portable_os)
    asset = (gfx.gui_dir / "assets" / "app.A1B2C3.js").resolve()
    url = "/assets/" + asset.name
    get = await gfx.client.get(url, token="")
    assert get.status == 200 and get.body == APP_JS
    with monkeypatch.context() as patch:
        _assert_no_body_reader(patch, asset)
        head = await gfx.client.request("HEAD", url, token="")
    assert head.status == get.status
    assert not head.body
    assert _headers(head) == _headers(get)
    directory = gfx.gui_dir / "directory.js"
    directory.mkdir()
    assert (await gfx.client.get("/directory.js", token="")).status == 404


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO")
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_static_does_not_serve_fifo(gfx, method):
    os.mkfifo(gfx.gui_dir / "pipe.js")
    resp = await gfx.client.request(method, "/pipe.js", token="")
    assert resp.status == 404
    if method == "HEAD":
        assert not resp.body
