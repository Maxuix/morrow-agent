"""Source coordinates: LF rows, optional CR before LF, Unicode character columns.

Unicode paragraph separators, VT and FF are source characters, not rows.
Lone CR is unsupported for semantic queries because LSP and Tree-sitter differ.
Raw bytes and BOM are never rewritten for hashing.
"""

from __future__ import annotations


def source_lines(source: str | bytes, *, keepends=False):
    newline = b"\n" if isinstance(source, bytes) else "\n"
    empty = b"" if isinstance(source, bytes) else ""
    lines = source.split(newline)
    if len(lines) > 1 and lines[-1] == empty:
        lines.pop()
        trailing = True
    else:
        trailing = False
    if keepends:
        return [
            line + newline if i < len(lines) - 1 or trailing else line
            for i, line in enumerate(lines)
        ]
    carriage = b"\r" if isinstance(source, bytes) else "\r"
    return [
        line.removesuffix(carriage) if i < len(lines) - 1 or trailing else line
        for i, line in enumerate(lines)
    ]


def has_lone_cr(source: bytes) -> bool:
    return b"\r" in source.replace(b"\r\n", b"")
