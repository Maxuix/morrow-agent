"""Canonical evidence digest shared with the historical four-metric wire."""

import hashlib
import json


def digest(value: object) -> str:
    raw = (
        value
        if isinstance(value, bytes)
        else json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    )
    return hashlib.sha256(raw).hexdigest()
