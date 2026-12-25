"""Release boundary and atomic bundle publication checks."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "build_release", Path(__file__).resolve().parents[1] / "scripts/build_release.py"
)
assert _spec is not None and _spec.loader is not None
_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_release)
validate_archive = _release.validate_archive

_HTML = (
    '<!doctype html><script type="module" src="./assets/app.js"></script>'
    '<link rel="stylesheet" href="./assets/app.css">'
)
_POLICY = "[agent_run]\ntool_timeout_seconds = 60\n"
_METADATA = "Metadata-Version: 2.1\nName: morrow-agent\nVersion: 0.1.0\n\n"
_ENTRY_POINTS = "[console_scripts]\nmorrow = morrow.interfaces.cli:app\n"
_PYPROJECT = '[project]\nname = "morrow-agent"\nversion = "0.1.0"\n'

RUNTIME_FILES = {
    "morrow/__init__.py": b"",
    "morrow/interfaces/cli.py": b"app = object()\n",
    "morrow/server/app.py": b"app = object()\n",
    "morrow/resources/runtime-policy.toml": _POLICY.encode("utf-8"),
    "morrow/gui_static/index.html": _HTML.encode("utf-8"),
    "morrow/gui_static/assets/app.js": b"console.log(1)\n",
    "morrow/gui_static/assets/app.css": b"body{}\n",
}


def archive(
    tmp_path: Path,
    kind: str,
    extra: tuple[str, ...] | list[str] = (),
    missing: str | None = None,
    *,
    filename: str | None = None,
    overrides: dict[str, bytes] | None = None,
    dist_info_extra: dict[str, bytes] | None = None,
    omit_dist_info: tuple[str, ...] = (),
    duplicate: str | None = None,
    pyproject: str = _PYPROJECT,
    metadata: str = _METADATA,
    entry_points: str = _ENTRY_POINTS,
) -> Path:
    files = {k: v for k, v in RUNTIME_FILES.items() if k != missing}
    if overrides:
        files.update(overrides)
    if kind == "wheel":
        path = tmp_path / (filename or "morrow_agent-0.1.0-py3-none-any.whl")
        with zipfile.ZipFile(path, "w") as bundle:
            for name, content in files.items():
                bundle.writestr(name, content)
            for name in extra:
                bundle.writestr(name, b"fixture")
            if duplicate is not None:
                bundle.writestr(duplicate, b"dup")
            dist_items = {
                "morrow_agent-0.1.0.dist-info/METADATA": metadata.encode("utf-8"),
                "morrow_agent-0.1.0.dist-info/entry_points.txt": entry_points.encode("utf-8"),
            }
            if dist_info_extra:
                dist_items.update(dist_info_extra)
            for name, content in dist_items.items():
                if name.rsplit("/", 1)[-1] not in omit_dist_info:
                    bundle.writestr(name, content)
    else:
        path = tmp_path / (filename or "morrow_agent-0.1.0.tar.gz")
        with tarfile.open(path, "w:gz") as bundle:
            entries = [("src/" + name, content) for name, content in files.items()]
            entries.extend((name, b"fixture") for name in extra)
            entries.append(("pyproject.toml", pyproject.encode("utf-8")))
            if duplicate is not None:
                entries.append((duplicate, b"dup"))
            for name, content in entries:
                member = tarfile.TarInfo("morrow_agent-0.1.0/" + name)
                member.size = len(content)
                bundle.addfile(member, io.BytesIO(content))
    return path


@pytest.mark.parametrize("kind", ["wheel", "sdist"])
def test_required_release_inventory(tmp_path, kind):
    expected_runtime = {k: hashlib.sha256(v).hexdigest() for k, v in RUNTIME_FILES.items()}
    meta = validate_archive(
        archive(tmp_path, kind),
        expected_name="morrow-agent",
        expected_version="0.1.0",
        expected_runtime=expected_runtime,
    )
    assert meta["project_version"] == "0.1.0"
    with pytest.raises(ValueError, match="missing required"):
        validate_archive(archive(tmp_path, kind, missing="morrow/resources/runtime-policy.toml"))


@pytest.mark.parametrize(
    "missing",
    [
        "morrow/server/app.py",
        "morrow/gui_static/assets/app.js",
        "morrow/gui_static/assets/app.css",
    ],
)
def test_wheel_and_sdist_reject_missing_runtime_members(tmp_path, missing):
    for kind in ("wheel", "sdist"):
        sub = tmp_path / kind
        sub.mkdir(exist_ok=True)
        with pytest.raises(ValueError, match="missing required"):
            validate_archive(archive(sub, kind, missing=missing))


def test_wheel_rejects_missing_entry_points_multiple_dist_info_duplicates_and_bad_versions(
    tmp_path,
):
    with pytest.raises(ValueError, match="dist-info metadata"):
        validate_archive(archive(tmp_path, "wheel", omit_dist_info=("entry_points.txt",)))
    with pytest.raises(ValueError, match="entry point"):
        validate_archive(archive(tmp_path, "wheel", entry_points="[console_scripts]\n"))
    with pytest.raises(ValueError, match="console_scripts target"):
        validate_archive(
            archive(
                tmp_path,
                "wheel",
                entry_points="[console_scripts]\nmorrow = morrow.missing:app\n",
            )
        )
    with pytest.raises(ValueError, match="exactly one .dist-info"):
        validate_archive(
            archive(
                tmp_path,
                "wheel",
                dist_info_extra={"other_pkg-1.0.0.dist-info/METADATA": b"Name: other\n"},
            )
        )
    with pytest.raises(ValueError, match="Duplicate"):
        validate_archive(archive(tmp_path, "wheel", duplicate="morrow/__init__.py"))
    with pytest.raises(ValueError, match="version mismatch"):
        validate_archive(
            archive(tmp_path, "wheel"), expected_name="morrow-agent", expected_version="9.9.9"
        )
    with pytest.raises(ValueError, match="references missing asset"):
        validate_archive(
            archive(
                tmp_path,
                "wheel",
                overrides={
                    "morrow/gui_static/index.html": (
                        b'<script src="/assets/lazy-missing.js"></script>'
                        b'<link rel="stylesheet" href="/assets/app.css">'
                    )
                },
            )
        )
    with pytest.raises(ValueError, match="runtime inventory mismatch"):
        validate_archive(
            archive(tmp_path, "wheel"),
            expected_runtime={"morrow/__init__.py": "0" * 64},
        )


def test_sdist_rejects_duplicates_and_mixed_version(tmp_path):
    with pytest.raises(ValueError, match="Duplicate"):
        validate_archive(archive(tmp_path, "sdist", duplicate="src/morrow/__init__.py"))
    with pytest.raises(ValueError, match="version mismatch"):
        validate_archive(
            archive(
                tmp_path, "sdist", pyproject='[project]\nname = "morrow-agent"\nversion = "9.9.9"\n'
            ),
            expected_name="morrow-agent",
            expected_version="0.1.0",
        )


@pytest.mark.parametrize(
    "member",
    [
        "gui/node_modules/vitest/main.js",
        ".agent/LOG.md",
        ".agents/state.json",
        "docs/research/local.md",
        "src/morrow/__pycache__/test.pyc",
        "../outside.py",
        "src/morrow/local.log",
        "src/morrow/.env",
        "gui/package.json",
    ],
)
def test_sdist_rejects_local_development_content(tmp_path, member):
    with pytest.raises(ValueError):
        validate_archive(archive(tmp_path, "sdist", [member]))


@pytest.mark.parametrize(
    "member",
    [
        "morrow/testing.py",
        "morrow/application/preferences/evaluation.py",
        "morrow/resources/stage5-preference-v2-evaluation.json",
        "tests/test_runtime.py",
        "evals/pilot.py",
        "morrow/resources/local.json",
        "morrow/__pycache__/app.pyc",
        "morrow/gui_static/assets/fixture.test.ts",
    ],
)
def test_wheel_rejects_unexpected_members(tmp_path, member):
    with pytest.raises(ValueError):
        validate_archive(archive(tmp_path, "wheel", [member]))


def release_checkout(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    script = root / "scripts/build_release.py"
    script.parent.mkdir(parents=True)
    system_temp = tmp_path / "system-temp"
    system_temp.mkdir()
    monkeypatch.setattr(_release, "__file__", str(script))
    monkeypatch.setattr("sys.argv", [str(script), "--offline"])
    monkeypatch.setattr(_release.tempfile, "tempdir", str(system_temp))
    return root, system_temp


def test_release_publishes_versioned_directory_and_manifest_without_touching_old_dist(
    tmp_path, monkeypatch
):
    root, system_temp = release_checkout(tmp_path, monkeypatch)
    destination = root / "dist"
    destination.mkdir()
    legacy = destination / "morrow_agent-0.0.1-py3-none-any.whl"
    legacy.write_bytes(b"legacy-wheel")
    commands = []

    def build(command, **kwargs):
        commands.append(command)
        assert kwargs == {"cwd": root, "check": True}
        if command[:2] == ["uv", "build"]:
            output = Path(command[command.index("--out-dir") + 1])
            assert output.parent == destination
            assert output.is_dir() and not list(output.iterdir())
            archive(output, "wheel")
            archive(output, "sdist")

    monkeypatch.setattr(_release.subprocess, "run", build)
    _release.main()
    assert legacy.read_bytes() == b"legacy-wheel"
    manifest = json.loads((destination / "release-manifest.json").read_text(encoding="utf-8"))
    for key in ("wheel", "sdist"):
        artifact = destination / manifest[key]["path"]
        assert artifact.is_file()
        assert hashlib.sha256(artifact.read_bytes()).hexdigest() == manifest[key]["sha256"]
        validate_archive(artifact)
    assert not list(system_temp.iterdir())
    assert [command[0] for command in commands] == ["pnpm", "pnpm", "uv"]
    assert commands[-1][-1] == "--offline"


@pytest.mark.parametrize(
    "failure", ["missing_archive", "two_wheels", "invalid_archive", "pointer_fail"]
)
def test_release_keeps_previous_manifest_on_any_failure(tmp_path, monkeypatch, failure):
    root, system_temp = release_checkout(tmp_path, monkeypatch)
    destination = root / "dist"
    destination.mkdir()
    prev_manifest = json.dumps({"build_id": "prev", "wheel": {"path": "prev.whl"}})
    (destination / "release-manifest.json").write_text(prev_manifest, encoding="utf-8")

    def build(command, **_kwargs):
        if command[:2] == ["uv", "build"]:
            output = Path(command[command.index("--out-dir") + 1])
            archive(output, "wheel")
            if failure == "two_wheels":
                archive(output, "wheel", filename="second.whl")
            elif failure == "invalid_archive":
                archive(output, "sdist", [".agent/LOG.md"])
            elif failure == "pointer_fail":
                archive(output, "sdist")

    if failure == "pointer_fail":

        def boom(*_args, **_kwargs):
            raise OSError("manifest replace failed")

        monkeypatch.setattr(_release, "_publish_manifest", boom)

    monkeypatch.setattr(_release.subprocess, "run", build)
    with pytest.raises((ValueError, OSError)):
        _release.main()
    assert (destination / "release-manifest.json").read_text(encoding="utf-8") == prev_manifest
    assert not list(system_temp.iterdir())
    assert list((destination / "releases").iterdir()) == []
