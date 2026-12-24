"""`morrow serve`: the foreground headless Core API server.

The server binds loopback only, prints its address and private connection-file guidance,
and shuts down gracefully on SIGINT: in-flight requests drain, driver tasks are
cancelled without recording any user cancellation, and durable state stays
owned by the Core process. `morrow gui` reuses the same core runner and adds
the prebuilt GUI asset mount plus a browser open.
"""

from __future__ import annotations

import asyncio
import errno
import secrets
import socket
from collections.abc import Callable
from pathlib import Path

import typer

from morrow.core.capabilities import PermissionPreset, PermissionProfile
from morrow.interfaces.cli_support import build_cli_application
from morrow.interfaces.cli_support import resolve_registered_workspace as _identity
from morrow.interfaces.core_client import publish_connection
from morrow.services.workspace import WorkspaceError

_LOOPBACK_BINDS = {"127.0.0.1", "localhost", "::1"}


def public_base_url(bind: str, port: int) -> str:
    """Return the URL clients should open for a loopback bind."""

    if bind == "::1":
        host = "[::1]"
    elif bind in {"127.0.0.1", "localhost"}:
        host = "127.0.0.1"
    else:
        host = bind
    return f"http://{host}:{port}"


def _serve_core(
    *,
    application,
    identity,
    permission_profile: PermissionProfile,
    bind: str,
    port: int,
    gui_static_dir: Path | None = None,
    announce: Callable[[str, str], None],
) -> None:
    """Run the Core server loop shared by `serve` and `gui`.

    ``announce`` receives the loopback base URL and the one-time session token
    once the socket is bound, before uvicorn starts serving.
    """
    import uvicorn

    from morrow.server.app import create_asgi_app
    from morrow.server.composition import make_context_builder
    from morrow.server.host import CoreHost

    token = secrets.token_urlsafe(32)
    host = CoreHost(
        make_context_builder(
            application,
            identity,
            permission_profile=permission_profile,
        )
    )
    try:
        try:
            host.start()
            listener = socket.socket(socket.AF_INET6 if bind == "::1" else socket.AF_INET)
            try:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((bind, port))
                listener.listen(socket.SOMAXCONN)
                bound_port = listener.getsockname()[1]
            except OSError as exc:
                listener.close()
                if exc.errno == errno.EADDRINUSE:
                    raise WorkspaceError(
                        f"端口 {port} 已被占用；请选择其他 --port，或用 --port 0。"
                    ) from None
                raise
            asgi_app = create_asgi_app(
                host, auth_token=token, gui_static_dir=gui_static_dir, listen_port=bound_port
            )
            base_url = public_base_url(bind, bound_port)
            announce(base_url, token)
            config = uvicorn.Config(
                asgi_app,
                log_level="warning",
                access_log=False,
            )
            server = uvicorn.Server(config)
            try:
                with publish_connection(
                    application.data_root.root,
                    identity.workspace_id,
                    base_url,
                    token,
                ):
                    asyncio.run(server.serve(sockets=[listener]))
            except KeyboardInterrupt:
                pass
        finally:
            host.stop()
    except WorkspaceError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc


def serve(
    port: int = typer.Option(0, "--port", min=0, max=65535, help="监听端口；0 表示自动分配。"),
    bind: str = typer.Option("127.0.0.1", "--bind", help="绑定地址；仅允许 loopback。"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    permission_mode: PermissionPreset = typer.Option(
        PermissionPreset.MANUAL,
        "--permission-mode",
        "--mode",
        help="权限预设：manual、auto-safe、auto-sandboxed 或 full-access-manual。",
    ),
) -> None:
    """启动本地 Core API 服务器（前台、headless）。"""

    if bind not in _LOOPBACK_BINDS:
        typer.echo(
            "serve 仅允许绑定 loopback 地址（127.0.0.1/localhost/::1）。",
            err=True,
        )
        raise typer.Exit(code=2)
    application = build_cli_application(state_root=state_root)
    try:
        identity = _identity(application, workspace_id, directory)
    except WorkspaceError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc

    def announce(base_url: str, token: str) -> None:
        typer.echo(f"morrow serve listening: {base_url}")
        typer.echo("CLI: morrow attach（通过私有连接文件认证）")

    _serve_core(
        application=application,
        identity=identity,
        permission_profile=PermissionProfile.from_preset(permission_mode),
        bind=bind,
        port=port,
        announce=announce,
    )


def register(app: typer.Typer) -> None:
    app.command("serve", help="启动本地 Core API 服务器（前台、headless）。")(serve)
