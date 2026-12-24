"""Build distributable GUI assets, then the sdist and wheel from a clean checkout."""

import argparse
import configparser
import hashlib
import json
import os
import posixpath
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import zipfile
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath

_FORBIDDEN_PARTS = {
    "node_modules",
    ".agent",
    ".agents",
    ".git",
    ".codex",
    ".venv",
    "__pycache__",
    ".morrow",
    ".pytest_cache",
    ".ruff_cache",
}
_GUI_SUFFIXES = {".html", ".js", ".css", ".svg", ".png", ".ico", ".woff", ".woff2", ".md"}


def _runtime_member(path: PurePosixPath) -> bool:
    if path.as_posix() in {
        "morrow/testing.py",
        "morrow/application/preferences/evaluation.py",
        "morrow/resources/stage5-preference-v2-evaluation.json",
    }:
        return False
    if path.parts[:1] != ("morrow",):
        return False
    if path.parts[:2] == ("morrow", "gui_static"):
        return path.suffix in _GUI_SUFFIXES
    return path.suffix == ".py" or path.as_posix() in {
        "morrow/resources/runtime-policy.toml",
    }


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


class _LocalAssetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.assets: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for key, value in attrs:
            if key not in {"src", "href"} or not value:
                continue
            if value.startswith(("http://", "https://", "data:", "mailto:", "#")):
                continue
            cleaned = value.split("#", 1)[0].split("?", 1)[0]
            if cleaned.startswith("/"):
                cleaned = cleaned.lstrip("/")
            cleaned = posixpath.normpath(cleaned)
            if cleaned and cleaned != ".":
                self.assets.append(cleaned)


def _read_project_meta(root: Path) -> tuple[str, str]:
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    return str(project["name"]), str(project["version"])


def expected_runtime_manifest(root: Path) -> dict[str, str]:
    """Build expected runtime path -> sha256 map from controlled source + fresh gui_static."""
    manifest: dict[str, str] = {}
    if (root / ".git").exists():
        listed = subprocess.run(
            ["git", "ls-files", "-z", "src/morrow"],
            cwd=root,
            check=True,
            capture_output=True,
        ).stdout.split(b"\0")
        source_paths = [root / raw.decode("utf-8") for raw in listed if raw]
    else:
        source_paths = [path for path in (root / "src/morrow").rglob("*") if path.is_file()]
    for path in source_paths:
        rel = PurePosixPath(path.relative_to(root / "src").as_posix())
        if rel.parts[:2] == ("morrow", "gui_static"):
            continue
        if _runtime_member(rel):
            manifest[rel.as_posix()] = _sha256_file(path)
    static_root = root / "src/morrow/gui_static"
    if static_root.is_dir():
        for path in sorted(static_root.rglob("*")):
            if not path.is_file():
                continue
            rel = PurePosixPath(path.relative_to(root / "src").as_posix())
            if _runtime_member(rel):
                manifest[rel.as_posix()] = _sha256_file(path)
    return manifest


def _validate_entry_points(content: str, members: set[str]) -> None:
    parser = configparser.ConfigParser()
    parser.read_string(content)
    if not parser.has_section("console_scripts") or not parser.has_option(
        "console_scripts", "morrow"
    ):
        raise ValueError("Release wheel is missing morrow console_scripts entry point")
    target = parser.get("console_scripts", "morrow").strip()
    if ":" not in target:
        raise ValueError(f"Invalid console_scripts entry point: {target}")
    module_name, attr_name = target.split(":", 1)
    if not module_name or not attr_name:
        raise ValueError(f"Invalid console_scripts entry point: {target}")
    module_path = module_name.replace(".", "/") + ".py"
    package_init = module_name.replace(".", "/") + "/__init__.py"
    if module_path not in members and package_init not in members:
        raise ValueError(f"console_scripts target module missing from wheel: {module_name}")


def _validate_dist_metadata(content: str, dist_info_dir: str, expected_name, expected_version):
    name = version = None
    for line in content.splitlines():
        if line == "":
            break
        if line.startswith("Name:") and name is None:
            name = line.split(":", 1)[1].strip()
        elif line.startswith("Version:") and version is None:
            version = line.split(":", 1)[1].strip()
    if not name or not version:
        raise ValueError("Release wheel METADATA missing Name or Version")
    norm_name = _normalize_name(name)
    expected_prefix = f"{norm_name.replace('-', '_')}-{version}.dist-info"
    if _normalize_name(dist_info_dir.removesuffix(".dist-info")) != _normalize_name(
        expected_prefix.removesuffix(".dist-info")
    ):
        raise ValueError(f"dist-info directory disagrees with METADATA: {dist_info_dir}")
    if expected_name is not None and norm_name != _normalize_name(expected_name):
        raise ValueError(f"Wheel project name mismatch: {name} != {expected_name}")
    if expected_version is not None and version != expected_version:
        raise ValueError(f"Wheel version mismatch: {version} != {expected_version}")
    return name, version


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def validate_archive(
    archive: Path,
    *,
    expected_name: str | None = None,
    expected_version: str | None = None,
    expected_runtime: dict[str, str] | None = None,
) -> dict[str, str | int]:
    """Fail closed on unexpected, duplicate, missing, or mismatched release members."""
    wheel = archive.suffix == ".whl"
    payloads: dict[str, bytes] = {}
    if wheel:
        with zipfile.ZipFile(archive) as bundle:
            infos = [item for item in bundle.infolist() if not item.is_dir()]
            raw_names = [item.filename for item in infos]
            if len(raw_names) != len(set(raw_names)):
                raise ValueError("Duplicate member in wheel archive")
            names = raw_names
            for item in infos:
                payloads[item.filename] = bundle.read(item)
    else:
        with tarfile.open(archive, "r:gz") as bundle:
            entries = bundle.getmembers()
            if any(not (item.isfile() or item.isdir()) for item in entries):
                raise ValueError("Release archives must contain only regular files/directories")
            roots = {PurePosixPath(item.name).parts[0] for item in entries}
            if len(roots) != 1:
                raise ValueError("sdist must have one project root")
            file_entries = [item for item in entries if item.isfile()]
            raw_names = [item.name for item in file_entries]
            if len(raw_names) != len(set(raw_names)):
                raise ValueError("Duplicate member in sdist archive")
            names = raw_names
            for item in file_entries:
                extracted = bundle.extractfile(item)
                assert extracted is not None
                payloads[item.name] = extracted.read()

    members: set[str] = set()
    runtime_digests: dict[str, str] = {}
    dist_infos: set[str] = set()
    normalized_payloads: dict[str, bytes] = {}
    for name in names:
        raw = PurePosixPath(name)
        if raw.is_absolute() or ".." in raw.parts or "\\" in name:
            raise ValueError(f"Unsafe release member: {name}")
        path = raw if wheel else PurePosixPath(*raw.parts[1:])
        if _FORBIDDEN_PARTS.intersection(path.parts):
            raise ValueError(f"Forbidden release member: {name}")
        member = path.as_posix()
        if member in members:
            raise ValueError(f"Duplicate release member: {name}")
        allowed = (
            _runtime_member(path)
            if wheel
            else (
                member
                in {
                    "pyproject.toml",
                    ".gitignore",
                    "README.md",
                    "README.zh-CN.md",
                    "PKG-INFO",
                    "scripts/build_release.py",
                }
                or (path.parts[:1] == ("src",) and _runtime_member(PurePosixPath(*path.parts[1:])))
            )
        )
        if wheel and path.parts[0].endswith(".dist-info"):
            dist_infos.add(path.parts[0])
            allowed = len(path.parts) == 2 and path.name in {
                "METADATA",
                "WHEEL",
                "RECORD",
                "entry_points.txt",
            }
        if not allowed:
            raise ValueError(f"Unexpected release member: {name}")
        members.add(member)
        data = payloads[name]
        normalized_payloads[member] = data
        if wheel and _runtime_member(path):
            runtime_digests[member] = _sha256_bytes(data)
        elif not wheel and path.parts[:1] == ("src",):
            inner = PurePosixPath(*path.parts[1:])
            if _runtime_member(inner):
                runtime_digests[inner.as_posix()] = _sha256_bytes(data)

    prefix = "" if wheel else "src/"
    required = {
        prefix + member
        for member in (
            "morrow/__init__.py",
            "morrow/interfaces/cli.py",
            "morrow/server/app.py",
            "morrow/resources/runtime-policy.toml",
            "morrow/gui_static/index.html",
        )
    }
    if not required <= members:
        raise ValueError("Release archive is missing required runtime/GUI files")
    assets = [m for m in members if m.startswith(prefix + "morrow/gui_static/assets/")]
    if not any(a.endswith(".js") for a in assets) or not any(a.endswith(".css") for a in assets):
        raise ValueError("Release archive is missing required GUI JS/CSS assets")

    tomllib.loads(normalized_payloads[prefix + "morrow/resources/runtime-policy.toml"].decode())
    parser = _LocalAssetParser()
    parser.feed(normalized_payloads[prefix + "morrow/gui_static/index.html"].decode("utf-8"))
    for asset in parser.assets:
        expected_asset = prefix + "morrow/gui_static/" + asset
        if expected_asset not in members:
            raise ValueError(f"GUI index.html references missing asset: {asset}")

    proj_name = expected_name or ""
    proj_version = expected_version or ""
    if wheel:
        if len(dist_infos) != 1:
            raise ValueError(f"Wheel must contain exactly one .dist-info directory: {dist_infos}")
        dist_info = next(iter(dist_infos))
        meta_path = f"{dist_info}/METADATA"
        ep_path = f"{dist_info}/entry_points.txt"
        if meta_path not in normalized_payloads or ep_path not in normalized_payloads:
            raise ValueError("Release wheel is missing required dist-info metadata")
        proj_name, proj_version = _validate_dist_metadata(
            normalized_payloads[meta_path].decode("utf-8"),
            dist_info,
            expected_name,
            expected_version,
        )
        _validate_entry_points(normalized_payloads[ep_path].decode("utf-8"), members)
    else:
        pyproject_raw = normalized_payloads.get("pyproject.toml")
        if pyproject_raw is not None:
            parsed = tomllib.loads(pyproject_raw.decode("utf-8"))
            project = parsed.get("project", {})
            sdist_name = project.get("name")
            sdist_version = project.get("version")
            if expected_name is not None and (
                not sdist_name or _normalize_name(str(sdist_name)) != _normalize_name(expected_name)
            ):
                raise ValueError(f"sdist project name mismatch: {sdist_name} != {expected_name}")
            if expected_version is not None and str(sdist_version) != expected_version:
                raise ValueError(f"sdist version mismatch: {sdist_version} != {expected_version}")
            if sdist_name:
                proj_name = str(sdist_name)
            if sdist_version:
                proj_version = str(sdist_version)

    if expected_runtime is not None and runtime_digests != expected_runtime:
        missing = sorted(set(expected_runtime) - set(runtime_digests))
        extra = sorted(set(runtime_digests) - set(expected_runtime))
        changed = sorted(
            k
            for k in set(expected_runtime) & set(runtime_digests)
            if expected_runtime[k] != runtime_digests[k]
        )
        raise ValueError(
            f"Release runtime inventory mismatch (missing={missing[:5]}, "
            f"extra={extra[:5]}, changed={changed[:5]})"
        )

    return {
        "name": archive.name,
        "kind": "wheel" if wheel else "sdist",
        "sha256": _sha256_file(archive),
        "bytes": archive.stat().st_size,
        "project_name": proj_name,
        "project_version": proj_version,
    }


def _publish_manifest(destination: Path, payload: dict) -> Path:
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".release-manifest-", dir=destination)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            os.fchmod(handle.fileno(), 0o644)
            handle.flush()
            os.fsync(handle.fileno())
        target = destination / "release-manifest.json"
        os.replace(tmp_name, target)
        _fsync_dir(destination)
        return target
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Use only cached build dependencies")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    offline = ["--offline"] if args.offline else []
    subprocess.run(
        ["pnpm", "--dir", "gui", "install", "--frozen-lockfile", *offline], cwd=root, check=True
    )
    subprocess.run(["pnpm", "--dir", "gui", "build"], cwd=root, check=True)
    expected_name = expected_version = None
    expected_runtime: dict[str, str] | None = None
    if (root / "pyproject.toml").is_file():
        expected_name, expected_version = _read_project_meta(root)
    if (root / "src/morrow").is_dir():
        expected_runtime = expected_runtime_manifest(root)
    destination = root / "dist"
    destination.mkdir(exist_ok=True)
    releases = destination / "releases"
    releases.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    build_id = f"{expected_version or 'build'}-{stamp}-{secrets.token_hex(4)}"
    with tempfile.TemporaryDirectory(prefix=".morrow-release-", dir=destination) as temporary:
        output = Path(temporary)
        subprocess.run(["uv", "build", "--out-dir", str(output), *offline], cwd=root, check=True)
        sdists = sorted(output.glob("*.tar.gz"))
        wheels = sorted(output.glob("*.whl"))
        if len(sdists) != 1 or len(wheels) != 1:
            raise ValueError(
                f"Expected exactly one sdist and one wheel (got {len(sdists)} sdist, {len(wheels)} wheel)"
            )
        sdist_meta = validate_archive(
            sdists[0],
            expected_name=expected_name,
            expected_version=expected_version,
            expected_runtime=expected_runtime,
        )
        wheel_meta = validate_archive(
            wheels[0],
            expected_name=expected_name,
            expected_version=expected_version,
            expected_runtime=expected_runtime,
        )
        if (
            sdist_meta["project_name"]
            and wheel_meta["project_name"]
            and _normalize_name(str(sdist_meta["project_name"]))
            != _normalize_name(str(wheel_meta["project_name"]))
        ) or (
            sdist_meta["project_version"]
            and wheel_meta["project_version"]
            and sdist_meta["project_version"] != wheel_meta["project_version"]
        ):
            raise ValueError("sdist and wheel project metadata disagree")
        release_dir = releases / build_id
        if release_dir.exists():
            raise ValueError(f"Release directory already exists: {build_id}")
        _fsync_dir(output)
        output.replace(release_dir)
        _fsync_dir(releases)
        try:
            manifest = {
                "build_id": build_id,
                "project_name": wheel_meta["project_name"],
                "version": wheel_meta["project_version"],
                "wheel": {
                    "path": f"releases/{build_id}/{wheels[0].name}",
                    "sha256": wheel_meta["sha256"],
                    "bytes": wheel_meta["bytes"],
                },
                "sdist": {
                    "path": f"releases/{build_id}/{sdists[0].name}",
                    "sha256": sdist_meta["sha256"],
                    "bytes": sdist_meta["bytes"],
                },
            }
            _publish_manifest(destination, manifest)
        except Exception:
            # Leave release_dir unreferenced if pointer update failed, never touching prior releases.
            if release_dir.exists():
                shutil.rmtree(release_dir, ignore_errors=True)
            raise


if __name__ == "__main__":
    main()
