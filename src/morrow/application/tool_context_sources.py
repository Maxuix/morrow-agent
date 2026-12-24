"""Source metadata from the built-in tools' final, bounded result wire only."""

from __future__ import annotations

import json

from morrow.core.context_sources import ContextSource
from morrow.core.domain import canonical_json_bytes, sha256_digest


def _result(envelope):
    return json.loads(envelope)["result"]


def read_sources(envelope):
    result = _result(envelope)
    revision = result.get("revision") or {}
    digest = revision.get("sha256")
    start, end = result["start_line"], result["end_line"]
    byte_start = result.get("start_byte")
    # Byte continuation results count lines within their returned window. Those
    # numbers are not absolute file lines, even when the window is not truncated.
    full = (
        byte_start in (None, 0)
        and start == 1
        and end == result["total_lines"]
        and not result["truncated"]
    )
    return (
        ContextSource(
            kind="file_read",
            source_id=result["path"],
            path=result["path"],
            state="included",
            reason="structured_read",
            content_sha256=digest or sha256_digest(result["text"].encode()),
            hash_domain="raw_file" if digest else "excerpt",
            version=digest,
            extent="full_file"
            if full
            else "line_prefix"
            if result.get("start_byte") is not None
            else "line_range",
            start_line=start if byte_start is None and end >= start else None,
            end_line=end if byte_start is None and end >= start else None,
            start_byte=result.get("start_byte"),
            byte_domain="decoded_utf8" if result.get("start_byte") is not None else None,
            end_byte=(result["start_byte"] + len(result["text"].encode()))
            if result.get("start_byte") is not None
            else None,
            byte_count=len(result["text"].encode()),
        ),
    )


def grep_sources(envelope):
    result = _result(envelope)
    sources = []
    for match in result["matches"]:
        before, after = match.get("before", []), match.get("after", [])
        payload = {key: match[key] for key in ("path", "line", "column", "snippet")}
        payload.update(before=before, after=after)
        sources.append(
            ContextSource(
                kind="grep_snippet",
                source_id=match["path"],
                path=match["path"],
                state="included",
                reason="bounded_grep_match",
                start_line=match["line"] - len(before),
                end_line=match["line"] + len(after),
                extent="line_prefix",
                content_sha256=sha256_digest(canonical_json_bytes(payload)),
                hash_domain="excerpt",
                byte_count=len(canonical_json_bytes(payload)),
            )
        )
    return tuple(sources)


def artifact_sources(envelope):
    result = _result(envelope)
    start = result["start_byte"]
    return (
        ContextSource(
            kind="artifact",
            source_id=result["artifact_id"],
            version=result["sha256"],
            state="included",
            reason="bounded_artifact_read",
            content_sha256=result["sha256"],
            hash_domain="artifact_bytes",
            extent="metadata",
            start_byte=start,
            byte_domain="artifact_bytes",
            end_byte=start + len(result["content"].encode()),
            byte_count=len(result["content"].encode()),
        ),
    )
