"""Regression checks for public evidence and Markdown link/anchor verification."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "verify_public_evidence",
    Path(__file__).resolve().parents[1] / "evals/computer_use/verify_public_evidence.py",
)
assert _spec is not None and _spec.loader is not None
_verifier = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_verifier)


def _seed_minimal_tree(dest: Path) -> None:
    """Create a self-contained tree matching verify_detailed() expectations."""
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("AGENTS.md", "CONTRIBUTING.md", "README.md", "README.zh-CN.md"):
        (dest / name).write_text(f"# {name}\n", encoding="utf-8")

    mod_dir = dest / "docs/architecture/modules"
    mod_dir.mkdir(parents=True)
    (mod_dir / "40-recovery.md").write_text("# Recovery\n", encoding="utf-8")

    plan_dir = dest / "docs/archive/optimization"
    plan_dir.mkdir(parents=True)
    (plan_dir / "optimization-route.md").write_text("# Route\n", encoding="utf-8")

    portable = dest / "docs/acceptance/portable"
    portable.mkdir(parents=True)
    raw = b"sample evidence\n"
    raw_sha = hashlib.sha256(raw).hexdigest()
    raw_path = portable / "sample.txt"
    raw_path.write_bytes(raw)
    (portable / "README.md").write_text("# Portable\n", encoding="utf-8")
    (portable / "manifest.json").write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "source": "sample.txt",
                        "archive_path": "docs/acceptance/portable/sample.txt",
                        "bytes": len(raw),
                        "sha256": raw_sha,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    sidecar = dest / "docs/acceptance/evidence/computer-use-recovery-verdict-2026-10-05"
    sidecar.mkdir(parents=True)
    (sidecar / "recomputed.json").write_text(
        json.dumps({"cases": [], "original_summary_sha256": raw_sha}), encoding="utf-8"
    )

    validation = dest / "docs/acceptance/evidence/version-closeout-2026-10-06"
    validation.mkdir(parents=True)
    (validation / "manifest.json").write_text('{"entries":[]}', encoding="utf-8")


def test_public_evidence_verifier_single_condition_failures(tmp_path):
    clean = tmp_path / "clean"
    _seed_minimal_tree(clean)
    raw_hashes, _links, _anchors_verified, _unverified = _verifier.verify_detailed(clean)
    assert raw_hashes == 1

    # Negative 1: broken module link.
    bad_link = tmp_path / "bad_link"
    shutil.copytree(clean, bad_link)
    mod_readme = bad_link / "docs/architecture/modules/40-recovery.md"
    mod_readme.write_text(
        mod_readme.read_text(encoding="utf-8") + "\n[broken](does-not-exist.md)\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing local link"):
        _verifier.verify_detailed(bad_link)

    # Relocated plans must remain in the public link scan.
    mod_readme.write_bytes((clean / mod_readme.relative_to(bad_link)).read_bytes())
    plan = bad_link / "docs/archive/optimization/optimization-route.md"
    plan.write_text(plan.read_text(encoding="utf-8") + "\n[broken](does-not-exist.md)\n")
    with pytest.raises(ValueError, match="missing local link"):
        _verifier.verify_detailed(bad_link)

    # Negative 2: broken anchor.
    bad_anchor = tmp_path / "bad_anchor"
    shutil.copytree(clean, bad_anchor)
    readme = bad_anchor / "docs/architecture/modules/40-recovery.md"
    readme.write_text(
        readme.read_text(encoding="utf-8") + "\n[bad](#no-such-heading-here)\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing anchor"):
        _verifier.verify_detailed(bad_anchor)

    # Negative 3: tampered archive byte.
    bad_byte = tmp_path / "bad_byte"
    shutil.copytree(clean, bad_byte)
    target = bad_byte / "docs/acceptance/portable/sample.txt"
    target.write_bytes(target.read_bytes() + b"x")
    with pytest.raises(ValueError, match="digest mismatch"):
        _verifier.verify_detailed(bad_byte)


def test_markdown_anchor_rules_handle_cjk_duplicates_fences_and_external_links(tmp_path):
    # Minimal portable/validation fixture so verify_detailed exercises only markdown rules.
    portable = tmp_path / "docs/acceptance/portable"
    portable.mkdir(parents=True)
    (portable / "manifest.json").write_text('{"entries":[]}', encoding="utf-8")
    (portable / "README.md").write_text("# Portable\n", encoding="utf-8")
    sidecar = tmp_path / "docs/acceptance/evidence/computer-use-recovery-verdict-2026-10-05"
    sidecar.mkdir(parents=True)
    (sidecar / "recomputed.json").write_text(
        '{"cases":[],"original_summary_sha256":"unused"}', encoding="utf-8"
    )
    validation = tmp_path / "docs/acceptance/evidence/version-closeout-2026-10-06"
    validation.mkdir(parents=True)
    (validation / "manifest.json").write_text('{"entries":[]}', encoding="utf-8")

    # Exercise heading rules directly.
    doc = (
        "# 中文标题\n\n"
        "## 重复标题\n\n"
        "## 重复标题\n\n"
        "```markdown\n"
        "[ignored](missing.md#bad)\n"
        "# ignored heading\n"
        "```\n\n"
        "[cjk](#中文标题) [dup1](#重复标题) [dup2](#重复标题-1) "
        "[ext](https://example.com/x)\n"
    )
    anchors = _verifier._heading_anchors(doc)
    assert "中文标题" in anchors
    assert "重复标题" in anchors
    assert "重复标题-1" in anchors
    assert "ignored-heading" not in anchors
    assert "[ignored]" not in _verifier._strip_fences(doc)
