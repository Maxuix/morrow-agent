"""Prebuilt GUI asset serving for the local Core server.

These handlers are only mounted when the server is started with a GUI asset
directory (`morrow gui`). The surface is read-only GET/HEAD, confined to the
asset root with an extension allowlist; GUI mode is local and the static
surface needs no auth and carries no state. Content-hashed assets under
``assets/`` are immutable;
everything else is served ``no-cache`` so a GUI upgrade is never masked by a
stale shell.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

# Package-data location: src/morrow/gui_static in a source checkout,
# site-packages/morrow/gui_static in an installed wheel.
DEFAULT_GUI_STATIC_DIR = Path(__file__).resolve().parents[1] / "gui_static"

_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".ico": "image/x-icon",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".map": "application/json",
    ".md": "text/markdown; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}


_SUPPORTS_DIR_FD = (
    os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
)


def gui_assets_available(root: Path | None = None) -> bool:
    """Whether a usable prebuilt GUI bundle is present."""

    base = root if root is not None else DEFAULT_GUI_STATIC_DIR
    return (base / "index.html").is_file()


def _confined_fd_supported() -> bool:
    return _SUPPORTS_DIR_FD and all(
        getattr(os, flag, 0) for flag in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK")
    )


def _read_asset(root: Path, relative: str, head: bool) -> tuple[Path, int, bytes] | None:
    if "\x00" in relative:
        return None
    # Snapshot the resolved root before the path walk so a changed directory
    # cannot become the anchor between resolution and open.
    root_info = root.stat(follow_symlinks=False) if _confined_fd_supported() else None
    candidate = Path(os.path.realpath(root / relative, strict=True))
    if (
        candidate == root
        or not candidate.is_relative_to(root)
        or candidate.suffix.lower() not in _CONTENT_TYPES
    ):
        return None

    asset_path = candidate.relative_to(root)
    if root_info is not None:
        result = _read_confined_asset(root, root_info, asset_path, head)
    else:
        result = _read_portable_asset(candidate, head)
    return (asset_path, *result) if result is not None else None


def _read_confined_asset(
    root: Path, root_info: os.stat_result, asset_path: Path, head: bool
) -> tuple[int, bytes] | None:
    # The root's ancestors only need to be traversable. Anchor at the root
    # and open every component beneath it without following links.
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root, dir_flags)
    try:
        if not os.path.samestat(root_info, os.fstat(parent)):
            return None
        for part in asset_path.parts[:-1]:
            child = os.open(part, dir_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        name = asset_path.name
        checked = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(checked.st_mode):
            return None
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(name, flags, dir_fd=parent)
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(checked, opened):
                return None
            if head:
                return opened.st_size, b""
            with os.fdopen(descriptor, "rb", closefd=False) as source:
                body = source.read()
            return len(body), body
        finally:
            os.close(descriptor)
    finally:
        os.close(parent)


def _read_portable_asset(candidate: Path, head: bool) -> tuple[int, bytes] | None:
    checked = candidate.stat(follow_symlinks=False)
    if not stat.S_ISREG(checked.st_mode):
        return None
    if head:
        return checked.st_size, b""
    with candidate.open("rb") as source:
        opened = os.fstat(source.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(checked, opened):
            return None
        body = source.read()
    return len(body), body


def make_gui_static_handler(root: Path):
    """Build the catch-all static handler confined to ``root``."""

    resolved_root = root.resolve()

    async def gui_static(request: Request) -> Response:
        head = request.method == "HEAD"
        relative = request.path_params.get("path", "").lstrip("/") or "index.html"
        try:
            asset = await run_in_threadpool(_read_asset, resolved_root, relative, head)
        except OSError:
            asset = None
        if asset is None:
            missing = JSONResponse(
                {"error": {"code": "not_found", "message": "unknown path"}},
                status_code=404,
            )
            return Response(status_code=404, headers=missing.headers) if head else missing
        path, size, body = asset
        headers = {
            "content-type": _CONTENT_TYPES[path.suffix.lower()],
            "content-length": str(size),
            "cache-control": "public, max-age=31536000, immutable"
            if path.parts[0] == "assets"
            else "no-cache",
        }
        return Response(content=body, headers=headers)

    return gui_static
