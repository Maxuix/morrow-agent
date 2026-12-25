"""Check public local links and archived evidence hashes in an exported repository.

Run against a git-archive export to avoid relying on ignored local evidence.
This reads files only; it neither runs historical scripts nor repeats native/API inputs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote, urlsplit

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_INLINE_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_LINK_RE = re.compile(r"\]\(([^)]+)\)")


def _strip_fences(text: str) -> str:
    out: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        match = _FENCE_RE.match(line)
        if match:
            marker = match.group(1)
            if fence is None:
                fence = marker[0] * len(marker)
            elif (
                line.lstrip().startswith(fence[0] * len(fence))
                and line.lstrip().strip(fence[0]) == ""
            ):
                fence = None
            continue
        if fence is None:
            out.append(line)
    return "\n".join(out)


def _slugify_heading(raw: str) -> str:
    text = _INLINE_LINK_RE.sub(r"\1", raw)
    text = text.replace("`", "")
    text = text.strip().lower()
    chars: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch in {" ", "-"} or ch == "_" or cat[0] in {"L", "N", "M"}:
            chars.append("-" if ch == " " else ch)
    return re.sub(r"-{2,}", "-", "".join(chars)).strip("-")


_HTML_ANCHOR_RE = re.compile(r'<a\s+(?:id|name)=["\']([^"\']+)["\']', re.IGNORECASE)


def _heading_anchors(text: str) -> set[str]:
    counts: dict[str, int] = {}
    anchors: set[str] = set()
    stripped = _strip_fences(text)
    for line in stripped.splitlines():
        match = _HEADING_RE.match(line)
        if not match:
            continue
        slug = _slugify_heading(match.group(2))
        if not slug:
            continue
        seen = counts.get(slug, 0)
        counts[slug] = seen + 1
        anchors.add(slug if seen == 0 else f"{slug}-{seen}")
    for html_id in _HTML_ANCHOR_RE.findall(stripped):
        anchors.add(html_id.strip().lower())
    return anchors


def verify_detailed(root: Path) -> tuple[int, int, int, int]:
    root = root.resolve()
    portable = root / "docs/acceptance/portable"
    manifest = json.loads((portable / "manifest.json").read_text(encoding="utf-8"))
    entries = manifest["entries"]
    for entry in entries:
        path = (root / entry["archive_path"]).resolve()
        if not path.is_relative_to(portable):
            raise ValueError("archive path is outside portable evidence")
        data = path.read_bytes()
        if len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError(f"evidence digest mismatch: {entry['archive_path']}")

    # The retained sidecar's original source names must resolve to exact raw bytes.
    sidecar = root / "docs/acceptance/evidence/computer-use-recovery-verdict-2026-10-05"
    recomputed = json.loads((sidecar / "recomputed.json").read_text(encoding="utf-8"))
    by_source = {entry["source"]: entry for entry in entries}
    for case in recomputed["cases"]:
        archived = by_source.get(case["source"])
        if archived is None or archived["sha256"] != case["source_sha256"]:
            raise ValueError(f"unresolved sidecar source: {case['source']}")
    if recomputed["original_summary_sha256"] not in {entry["sha256"] for entry in entries}:
        raise ValueError("original recovery summary is absent from archive")

    validation = root / "docs/acceptance/evidence/version-closeout-2026-10-06"
    checks = json.loads((validation / "manifest.json").read_text(encoding="utf-8"))
    for entry in checks["entries"]:
        path = (validation / entry["path"]).resolve()
        if not path.is_relative_to(validation):
            raise ValueError("validation log path is outside its archive")
        data = path.read_bytes()
        if len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError(f"validation log digest mismatch: {entry['path']}")

    public = [
        root / name for name in ("AGENTS.md", "CONTRIBUTING.md", "README.md", "README.zh-CN.md")
    ]
    public.extend((root / "docs").glob("*.md"))
    public.extend((root / "docs/architecture").glob("*.md"))
    public.extend((root / "docs/architecture/modules").rglob("*.md"))
    public.extend((root / "docs/acceptance").glob("*.md"))
    public.extend((root / "docs/archive").glob("*.md"))
    public.extend((root / "docs/archive/optimization").glob("*.md"))
    public.append(root / "docs/archive/annotations/README.md")
    public.extend((portable / "views").rglob("*.md"))
    public.append(portable / "README.md")
    public.extend((root / "evals").glob("*/README.md"))
    public.append(root / "evals/project_metrics/realtask/README.md")
    deduped = sorted({p.resolve() for p in public if p.is_file()})

    anchor_cache: dict[Path, set[str]] = {}

    def anchors_for(path: Path) -> set[str]:
        cached = anchor_cache.get(path)
        if cached is None:
            cached = _heading_anchors(path.read_text(encoding="utf-8"))
            anchor_cache[path] = cached
        return cached

    links = 0
    anchors_verified = 0
    anchors_unverified = 0
    for file in deduped:
        content = _strip_fences(file.read_text(encoding="utf-8"))
        for target in _LINK_RE.findall(content):
            target = target.strip().removeprefix("<").removesuffix(">")
            url = urlsplit(target)
            if url.scheme or url.netloc:
                continue
            if not url.path:
                if url.fragment:
                    fragment = unquote(url.fragment).lower()
                    if fragment in anchors_for(file):
                        anchors_verified += 1
                    else:
                        raise ValueError(
                            f"missing anchor: {file.relative_to(root)} -> #{url.fragment}"
                        )
                continue
            if url.path.startswith("/"):
                raise ValueError(f"absolute navigation: {file.relative_to(root)}")
            path = (file.parent / unquote(url.path)).resolve()
            if not path.is_relative_to(root) or not path.exists():
                raise ValueError(f"missing local link: {file.relative_to(root)} -> {target}")
            links += 1
            if url.fragment:
                if path.suffix.lower() != ".md" or not path.is_file():
                    anchors_unverified += 1
                else:
                    fragment = unquote(url.fragment).lower()
                    if fragment in anchors_for(path):
                        anchors_verified += 1
                    elif f'<a id="{fragment}"' in path.read_text(encoding="utf-8").lower():
                        anchors_verified += 1
                    else:
                        raise ValueError(f"missing anchor: {file.relative_to(root)} -> {target}")
    return len(entries), links, anchors_verified, anchors_unverified


def verify(root: Path) -> tuple[int, int]:
    raw, links, _verified, _unverified = verify_detailed(root)
    return raw, links


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="Exported repository root")
    args = parser.parse_args()
    raw, links, verified, unverified = verify_detailed(args.root)
    print(
        f"{raw} raw hashes, {links} public local links, "
        f"{verified} anchors verified, {unverified} anchors unverified"
    )


if __name__ == "__main__":
    main()
