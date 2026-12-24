"""Display metadata, separate from Session lifecycle and ConversationLog."""

import json

from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.domain import redact_workflow_text

DEFAULT_SESSION_TITLE = "新对话"
MAX_SESSION_PAGE_SIZE = 1000

INVALID_SESSION_METADATA_SQL = """
    CASE
        WHEN metadata_json IS NULL THEN 0
        WHEN NOT json_valid(metadata_json) THEN 1
        WHEN json_type(metadata_json) <> 'object' THEN 1
        ELSE COALESCE(json_type(metadata_json,'$.title') NOT IN ('text','null'),0)
          OR COALESCE(json_type(metadata_json,'$.pinned') NOT IN ('true','false'),0)
          OR COALESCE(json_type(metadata_json,'$.revision') <> 'integer',0)
    END
"""


def invalid_session_metadata():
    return ApplicationError(ApplicationErrorCode.UNAVAILABLE, "Session metadata is invalid")


def safe_title(text):
    return " ".join(redact_workflow_text(text[:4096])[0].split())[:120]


class SessionMetadataJournal:
    def __init__(self, backend, get_session):
        self.backend = backend
        self.get_session = get_session

    def get(self, workspace_id, session_id):
        if self.get_session(workspace_id, session_id) is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Session is missing")
        row = self.backend.read_one(
            "SELECT metadata_json FROM sessions WHERE session_id=?", (session_id,)
        )
        return self.decode(row[0] if row else None)

    @staticmethod
    def decode(raw):
        try:
            metadata = json.loads(raw) if raw is not None else {}
            if not isinstance(metadata, dict):
                raise ValueError("metadata payload must be an object")
            title = metadata.get("title")
            pinned = metadata.get("pinned", False)
            revision = metadata.get("revision", 0)
            if title is not None and not isinstance(title, str):
                raise ValueError("metadata title must be text")
            if type(pinned) is not bool:
                raise ValueError("metadata pin must be boolean")
            if type(revision) is not int:
                raise ValueError("metadata revision must be an integer")
        except (TypeError, ValueError, RecursionError):
            raise invalid_session_metadata() from None
        return {
            "title": title or DEFAULT_SESSION_TITLE,
            "pinned": bool(pinned),
            "revision": revision,
        }

    def update(self, workspace_id, session_id, *, expected_revision, title=None, pinned=None):
        current = self.get(workspace_id, session_id)
        if current["revision"] != expected_revision:
            raise ApplicationError(
                ApplicationErrorCode.STALE, "Session metadata changed; refresh and retry"
            )
        if title is not None:
            title = safe_title(title)
            if not title:
                raise ApplicationError(ApplicationErrorCode.INVALID, "A Session title is required")
        self.backend.executor().execute(
            "UPDATE sessions SET metadata_json=? WHERE session_id=?",
            (
                json.dumps(
                    {
                        "title": title if title is not None else current["title"],
                        "pinned": bool(current["pinned"] if pinned is None else pinned),
                        "revision": current["revision"] + 1,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                session_id,
            ),
        )
        return self.get(workspace_id, session_id)

    def default_title(self, workspace_id, session_id, text):
        current = self.get(workspace_id, session_id)
        if current["title"] != DEFAULT_SESSION_TITLE:
            return
        self.backend.transact(
            lambda: self.backend.executor().execute(
                "UPDATE sessions SET metadata_json=? WHERE session_id=?",
                (
                    json.dumps(
                        {
                            "title": safe_title(text) or DEFAULT_SESSION_TITLE,
                            "pinned": current["pinned"],
                            "revision": current["revision"] + 1,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    session_id,
                ),
            )
        )
