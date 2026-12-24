"""Durable chat trajectory index (P06): the real TimelineSinkPort owner.

The unified root-session display index lives in ``chat_timeline_entries``.
Every entry references its durable source fact; bodies stay with their original
owner, ``conversation_position`` is never rewritten and no conversation record
is ever written here. Index writes run strictly inside the caller's transaction
(``TimelineSinkPort.record``), source identity
``(workspace_id, root_session_id, source_kind, source_id)`` is globally deduped
by a unique index, and ``timeline_position``/``revision`` are assigned by this
service — the index owner per the frozen contract.

The reconcile sweep is the same-transaction outbox backstop: any source fact
that committed without an index row (a caller seam that has not been wired, a
crash between fact and index) is (re)indexed deterministically; a rolled-back
fact never leaves an entry, and an already-indexed source is never duplicated.
Read-side authorization walks the root→run→node lineage and applies fork cuts,
so a forked session inherits exactly the prefix it was cut from.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from datetime import UTC, datetime

from morrow.core import chat_trajectory as trajectory
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.contracts import (
    SafeContentRef,
    TimelineCursor,
    TimelineEntryIdentity,
    TimelineSinkEntry,
)
from morrow.core.models import AgentStopCode, OutputLimitCause
from morrow.core.store import StorageError
from morrow.core.workflows.planning import PlanWorkflowRequest

#: Hard cap of one durable activity content body; mirrors the current-schema CHECK.
ACTIVITY_CONTENT_MAX_BYTES = 65536

#: Unified mixed-timeline page limits (P08.1): bounded items and bytes per page.
PAGE_MAX_ITEMS = 100
PAGE_MAX_BYTES = 1024 * 1024


_MAX_LINEAGE_DEPTH = 33


class _TimelineRepairRequired(Exception):
    """A source sweep found a missing entry or a changed fingerprint."""


def _require_timeline_repair(_identity, _fingerprint):
    raise _TimelineRepairRequired


def _is_integrity_error(error):
    return isinstance(error, sqlite3.IntegrityError) or isinstance(
        error.__cause__, sqlite3.IntegrityError
    )


class TimelineIndexService:
    """Owns the durable display index: sink, dedup, reconcile and reads."""

    def __init__(self, journal, workspace_id: str, *, result_projector=None) -> None:
        self.journal = journal
        self.workspace_id = workspace_id
        self.repository = journal.chat_timeline.index
        # Optional: the chat-result projection needs the Artifact store. A
        # lightweight index (tests, sink-only wiring) keeps serving items and
        # simply omits the optional result payload.
        self.result_projector = result_projector

    # --- frozen TimelineSinkPort (P01 contract 1.0.0) ---

    def record(self, identity: TimelineEntryIdentity) -> TimelineSinkEntry:
        """Record one display entry inside the caller's open transaction.

        The entry becomes visible only when the caller's source fact commits;
        a rollback removes it. Re-recording the same source identity never
        duplicates the entry — a strictly higher revision updates it in place
        and keeps its ``timeline_position`` stable.
        """

        if not isinstance(identity, TimelineEntryIdentity):
            raise ApplicationError(ApplicationErrorCode.INVALID, "Timeline identity is required")
        if not self.journal.transaction_is_active():
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Timeline entries must be recorded inside the caller's transaction",
            )
        now = int(self.journal.now().timestamp())
        existing = self.repository.get_by_source(
            identity.workspace_id,
            identity.root_session_id,
            identity.source_kind,
            identity.source_id,
        )
        if existing is not None:
            if identity.revision <= existing["revision"]:
                return _wire_entry(existing)
            self.repository.update_entry(
                identity.workspace_id,
                identity.root_session_id,
                existing["timeline_position"],
                item_id=identity.item_id,
                revision=identity.revision,
                source_position=identity.source_position,
                occurred_at_unix=_unix(identity.occurred_at),
                updated_at_unix=now,
                source_state=existing["source_state"],
                content_ref=identity.content_ref,
                availability=identity.availability,
            )
            row = self.repository.get_by_source(
                identity.workspace_id,
                identity.root_session_id,
                identity.source_kind,
                identity.source_id,
            )
            return _wire_entry(row)
        entry = {
            "workspace_id": identity.workspace_id,
            "root_session_id": identity.root_session_id,
            "timeline_position": self.repository.next_position(
                identity.workspace_id, identity.root_session_id
            ),
            "item_id": identity.item_id,
            "kind": identity.kind,
            "source_kind": identity.source_kind,
            "source_id": identity.source_id,
            "source_session_id": identity.source_session_id,
            "source_position": identity.source_position,
            "planning_binding_id": identity.planning_binding_id,
            "planning_operation_id": identity.planning_operation_id,
            "workflow_run_id": identity.workflow_run_id,
            "node_run_id": identity.node_run_id,
            "segment_id": identity.segment_id,
            "parent_item_id": identity.parent_item_id,
            "revision": identity.revision,
            "occurred_at_unix": _unix(identity.occurred_at),
            "content_ref": identity.content_ref,
            "availability": identity.availability,
            "source_state": None,
            "broadcast_state": "pending",
            "created_at_unix": now,
            "updated_at_unix": now,
        }
        try:
            self.repository.insert_entry(entry)
        except (sqlite3.IntegrityError, StorageError) as error:
            if not _is_integrity_error(error):
                raise
            # Lost a dedup race against another writer of the same source:
            # the identity is unique, so keep the winner instead of failing.
            row = self.repository.get_by_source(
                identity.workspace_id,
                identity.root_session_id,
                identity.source_kind,
                identity.source_id,
            )
            if row is None:
                raise
            return _wire_entry(row)
        return _wire_entry(entry)

    # --- frozen PostCommitNotifierPort (P01 contract 1.0.0) ---

    def _record_source(self, identity: TimelineEntryIdentity, fingerprint: str | None):
        """Record a swept source and persist its change-detection fingerprint."""

        entry = self.record(identity)
        if fingerprint is not None:
            self.repository.set_source_state(
                self.workspace_id,
                identity.root_session_id,
                entry.timeline_position,
                fingerprint,
            )
        return entry

    def notify_after_commit(self, entry: TimelineEntryIdentity) -> None:
        """Schedule the post-commit fan-out; a rollback must never notify.

        The durable outbox row stays ``pending`` until the fan-out actually
        ran: a crash between commit and broadcast leaves it behind and the
        replay sweep re-emits it (idempotent, clients merge by item_id).
        """

        self.journal.after_commit(self._make_broadcast_callback(entry))

    def _make_broadcast_callback(self, identity: TimelineEntryIdentity):
        def broadcast() -> None:
            fan_out = getattr(self, "broadcast", None)
            if fan_out is not None:
                fan_out(identity)
            row = self.repository.get_by_source(
                identity.workspace_id,
                identity.root_session_id,
                identity.source_kind,
                identity.source_id,
            )
            if row is None:
                return
            self.journal.transact(
                lambda _: self.repository.mark_broadcast(
                    identity.workspace_id,
                    identity.root_session_id,
                    row["timeline_position"],
                )
            )

        return broadcast

    def pending_broadcasts(
        self, root_session_id: str, *, limit: int = 200
    ) -> list[TimelineSinkEntry]:
        rows = self.repository.pending_broadcasts(self.workspace_id, root_session_id, limit=limit)
        return [_wire_entry(row) for row in rows]

    def replay_outbox(self, root_session_id: str, *, limit: int = 200) -> int:
        """Re-emit pending outbox rows after a restart; returns replayed count."""

        pending = self.pending_broadcasts(root_session_id, limit=limit)
        fan_out = getattr(self, "broadcast", None)
        if fan_out is not None:
            for row in pending:
                fan_out(_identity_of(row))
        if not pending:
            return 0
        self.journal.transact(
            lambda _: [
                self.repository.mark_broadcast(
                    self.workspace_id, root_session_id, row.timeline_position
                )
                for row in pending
            ]
        )
        return len(pending)

    # --- bounded safe activity content (P07.1/P07.2) ---

    def persist_activity_content(
        self,
        session_id: str,
        activity_id: str,
        delta: str,
        *,
        kind: str,
        revision: int,
    ) -> SafeContentRef:
        """Durably append one already-projected safe fragment (commit-then-send).

        Only text that the projection layer already redacted ever reaches this
        store; tool results and artifacts stay behind owner references. The
        write runs in its own transaction and returns the frozen SafeContentRef
        with the committed offset — callers broadcast only after this returns,
        and a failure must be diagnosed, never silently swallowed.
        """

        if not delta:
            latest = self.repository.latest_content(self.workspace_id, session_id, activity_id)
            return SafeContentRef(
                content_id=latest["content_id"]
                if latest
                else _content_id(self.workspace_id, session_id, activity_id),
                kind="inline",
                committed_offset=latest["committed_offset"] if latest else 0,
                total_length=latest["total_length"] if latest else 0,
                availability="committed",
            )
        latest = self.repository.latest_content(self.workspace_id, session_id, activity_id)
        prev_body = latest["body"] if latest else ""
        prev_offset = latest["committed_offset"] if latest else 0
        prev_total = (
            latest["total_length"] if latest is not None and latest["total_length"] else prev_offset
        )

        content_id = (
            latest["content_id"]
            if latest
            else _content_id(self.workspace_id, session_id, activity_id)
        )

        def work(_):
            body, committed = _append_bounded(prev_body, delta, ACTIVITY_CONTENT_MAX_BYTES)
            total = prev_total + len(delta.encode())
            now = int(self.journal.now().timestamp())
            self.repository.put_content(
                {
                    "content_id": content_id,
                    "workspace_id": self.workspace_id,
                    "session_id": session_id,
                    "activity_id": activity_id,
                    "revision": max(int(revision), 1),
                    "kind": kind[:32],
                    "body": body,
                    "committed_offset": committed,
                    "total_length": total,
                    "availability": "committed",
                    "created_at_unix": latest["created_at_unix"] if latest else now,
                    "updated_at_unix": now,
                }
            )
            return SafeContentRef(
                content_id=content_id,
                kind="inline",
                committed_offset=committed,
                total_length=total,
                availability="committed",
            )

        return self.journal.transact(work)

    def read_activity_content(
        self, session_id: str, activity_id: str, *, max_bytes: int = 16384, revision=None
    ) -> SafeContentRef | None:
        """Bounded controlled read of one activity's durable safe content."""

        row = self.repository.latest_content(
            self.workspace_id, session_id, activity_id, revision=revision
        )
        if row is None:
            return None
        body = row["body"]
        encoded = body.encode()
        ref = SafeContentRef(
            content_id=row["content_id"],
            kind="inline",
            committed_offset=row["committed_offset"],
            total_length=row["total_length"],
            availability=row["availability"],
        )
        return {
            "ref": ref,
            "body": _bounded_text(body, max_bytes),
            "truncated": len(encoded) > max_bytes,
        }

    def read_activity_content_authorized(
        self, requesting_session_id: str, activity_id: str, *, max_bytes: int = 16384
    ) -> dict:
        """Resolve the highest-revision copy within the requesting timeline."""
        scope, launches, copy_origins = self._resolve_workflow_scope(
            *self._scope_inputs(requesting_session_id)
        )
        source = self._activity_source(activity_id, scope, launches)
        if source is not None and not scope.visible(*source):
            raise ApplicationError(
                ApplicationErrorCode.NOT_FOUND, "Activity content is outside this Session"
            )
        visible_sessions = scope.cutoffs.keys() | scope.run_leaf_sessions
        for owner, revision in self.repository.activity_content_sources(
            self.workspace_id, activity_id, visible_sessions
        ):
            if not scope.visible(owner, source[1] if source and owner == source[0] else None):
                # The other copy of a Workflow activity may belong to its
                # origin. Its inherited position comes from the launch fact.
                if source is None or owner not in copy_origins.get(source[0], ()):
                    continue
            result = self.read_activity_content(
                owner, activity_id, max_bytes=max_bytes, revision=revision
            )
            if result is not None:
                return result
        raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Activity content is unavailable")

    def _activity_source(self, activity_id, scope, launches):
        if activity_id.startswith("act_tool_"):
            return self.repository.tool_activity_source(
                self.workspace_id, activity_id.removeprefix("act_tool_")
            )
        if activity_id.startswith("act_model_"):
            identity, _, attempt = activity_id.removeprefix("act_model_").rpartition("_")
            if attempt.isdecimal():
                if identity.startswith("nrun_"):
                    node = self.journal.workflows.get_node(self.workspace_id, identity)
                    if node is not None:
                        session = node.conversation_session_id
                        if session in scope.cutoffs:
                            # Invoking-session nodes share the origin, so
                            # their launch position is still subject to a cut.
                            return session, launches.get(node.workflow_run_id)
                        if session is not None:
                            return session, None
                return self.repository.turn_activity_source(self.workspace_id, identity)
        return None

    def durable_content_revisions(self, session_id: str, activity_ids) -> dict[str, int]:
        """Latest durable content revision per activity (recovery rehydration)."""

        return self.repository.content_revisions(self.workspace_id, session_id, list(activity_ids))

    # --- lineage authorization (P06.4) ---

    def lineage(self, session_id: str) -> tuple[str, ...]:
        """Root-first lineage ids of one session (fork ancestors included)."""

        return tuple(session.session_id for session in self._lineage_sessions(session_id))

    def _lineage_sessions(self, session_id):
        chain = []
        current: str | None = session_id
        for _ in range(_MAX_LINEAGE_DEPTH):
            if current is None:
                break
            session = self.journal.get_session(self.workspace_id, current)
            if session is None:
                raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Session is missing")
            chain.append(session)
            current = session.parent_session_id
        else:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "Session lineage is invalid"
            )
        chain.reverse()
        return tuple(chain)

    def visible_cutoffs(self, session_id: str) -> trajectory.LineageCutoff:
        """Read-side authorization: which ancestor generations and how much.

        The requesting session sees its own stream unbounded; each ancestor
        generation only up to the fork cut its child was created with — a fork
        never inherits entries past its cut point. Workflow leaf sessions of
        runs rooted inside the requesting lineage are authorized through the
        durable root→run→node→leaf chain (P06.4).
        """

        scope, _, _ = self._resolve_workflow_scope(*self._scope_inputs(session_id))
        return scope

    def _scope_inputs(self, session_id):
        sessions = self._lineage_sessions(session_id)
        owners = self._workflow_owners(tuple(session.session_id for session in sessions))
        leaves = self.repository.workflow_leaf_sessions(
            self.workspace_id, [row[0] for row in owners]
        )
        return sessions, owners, leaves

    def _resolve_workflow_scope(self, sessions, owners, leaves):
        root = sessions[0].session_id
        cutoffs: dict[str, int | None] = {}
        depth: dict[str, int] = {}
        for index, session in enumerate(sessions):
            remaining = len(sessions) - 1 - index
            cutoffs[session.session_id] = (
                (sessions[index + 1].parent_cut_position or 0) if remaining else None
            )
            depth[session.session_id] = remaining
        scope = trajectory.LineageCutoff(root, cutoffs, depth)
        launches = {run_id: position for run_id, _, _, _, _, position in owners}
        visible_runs = {
            run_id: origin or execution
            for run_id, _, execution, _, origin, position in owners
            if scope.visible(origin or execution, position)
        }
        copy_origins: dict[str, set[str]] = {}
        for run_id, leaf in leaves:
            if run_id in visible_runs and leaf not in cutoffs:
                copy_origins.setdefault(leaf, set()).add(visible_runs[run_id])
        scope = trajectory.LineageCutoff(root, cutoffs, depth, frozenset(copy_origins))
        return scope, launches, copy_origins

    def _workflow_owners(self, lineage):
        """Resolve run execution and display scopes by the committed launch interaction."""
        generations = tuple(lineage)
        placeholders = ",".join("?" * len(generations))
        rows = self.journal._backend.read_all(
            "SELECT r.workflow_run_id,r.status,t.session_id,r.root_task_run_id,"
            "r.origin_session_id,COALESCE("
            "CASE WHEN r.run_relation='initial' THEN u.conversation_position END, "
            "json_extract(r.body_json,'$.launch_position'),plan_input.conversation_position) "
            "FROM workflow_runs r JOIN task_runs t "
            "ON t.workspace_id=r.workspace_id AND t.task_run_id=r.root_task_run_id "
            "LEFT JOIN command_receipts p ON p.receipt_kind='workflow_operation' "
            "AND p.workspace_id=r.workspace_id AND p.session_id=r.origin_session_id "
            "AND p.command_id=r.origin_command_id "
            "LEFT JOIN chat_interactions i ON i.workspace_id=r.workspace_id "
            "AND i.session_id=COALESCE(p.session_id,t.session_id) "
            "AND i.client_message_id=COALESCE(p.client_message_id,"
            "json_extract(r.body_json,'$.invoking_client_message_id')) "
            "LEFT JOIN conversation_records u ON u.session_id=i.session_id "
            "AND u.record_id=i.user_record_id "
            "LEFT JOIN workflow_task_plan_provenance vp ON vp.workspace_id=r.workspace_id "
            "AND vp.workflow_revision_id=r.workflow_revision_id "
            "LEFT JOIN workflow_plan_decisions d ON d.plan_decision_id=vp.plan_decision_id "
            "AND d.workspace_id=r.workspace_id AND d.session_id=t.session_id "
            "AND d.result_id=r.workflow_run_id "
            "LEFT JOIN chat_interactions plan ON plan.interaction_id=json_extract(d.body_json,'$.interaction_id') "
            "AND plan.workspace_id=r.workspace_id AND plan.session_id=t.session_id "
            "LEFT JOIN conversation_records plan_input ON plan_input.record_id=plan.user_record_id "
            "AND plan_input.session_id=t.session_id "
            "WHERE r.workspace_id=? AND (r.origin_session_id IN ("
            + placeholders
            + ") OR t.session_id IN ("
            + placeholders
            + "))",
            (self.workspace_id, *generations, *generations),
        )
        return tuple(
            (run_id, status, execution, task, origin, position)
            if origin in generations
            else (run_id, status, execution, task, None, position if origin is None else None)
            for run_id, status, execution, task, origin, position in rows
        )

    # --- unified mixed-timeline pagination, snapshot and replay (P08) ---

    def snapshot_page(
        self,
        session_id: str,
        *,
        before: str | None = None,
        limit: int = 50,
        after_position: int | None = None,
    ) -> dict:
        """One server-side mixed page over every indexed source (P08.1).

        The cursor binds schema version, scope, high-water and the before
        position. Inserting new entries never moves old page boundaries.
        """

        if not isinstance(limit, int) or not 1 <= limit <= PAGE_MAX_ITEMS:
            raise ApplicationError(ApplicationErrorCode.INVALID, "Invalid history limit")

        def read_page(*, probe=False):
            inputs = self._scope_inputs(session_id)
            if probe:
                self._reconcile_sources(*inputs, record_source=_require_timeline_repair)
            cutoffs, _, _ = self._resolve_workflow_scope(*inputs)
            return self._read_page(session_id, cutoffs, before, limit, after_position)

        read_snapshot = self.journal._backend.read_snapshot
        if not self.journal.supports_writes():
            return read_snapshot(read_page)
        try:
            # Probe and render from one coherent read snapshot. Never upgrade
            # that snapshot to a writer after another connection may commit.
            return read_snapshot(lambda: read_page(probe=True))
        except _TimelineRepairRequired:
            pass

        try:
            self.journal.transact(
                lambda _: self._reconcile_sources(
                    *self._scope_inputs(session_id), record_source=self._record_source
                )
            )
        except (sqlite3.IntegrityError, StorageError) as conflict:
            if not _is_integrity_error(conflict):
                raise
            # A concurrent repair is harmless only when the entries now match.
            try:
                return read_snapshot(lambda: read_page(probe=True))
            except _TimelineRepairRequired:
                raise conflict from None
        return read_snapshot(read_page)

    def _read_page(self, session_id, cutoffs, before, limit, after_position):
        root = cutoffs.root_session_id
        now_high, revision = self._visible_head(cutoffs)
        if after_position is not None:
            if not isinstance(after_position, int) or after_position < 0:
                raise ApplicationError(ApplicationErrorCode.INVALID, "Invalid replay position")
            return self._replay_window(
                session_id, cutoffs, after_position, limit, now_high, revision
            )

        before_position = now_high + 1
        bound_high = None
        reset = False
        if before:
            cursor = _decode_cursor(before)
            if (
                cursor.workspace_id != self.workspace_id
                or cursor.root_session_id != root
                or cursor.schema_version != 1
            ):
                raise ApplicationError(ApplicationErrorCode.INVALID, "Invalid history cursor")
            elif cursor.high_water > now_high:
                # The cursor references positions this index never issued
                # (rebuilt index): force a clean re-fetch.
                reset = True
            else:
                # The cursor binds its snapshot's high-water: pages walked with
                # it stay stable even as new entries commit.
                bound_high = cursor.high_water
                if cursor.before_position is not None:
                    before_position = cursor.before_position

        collected: list[dict] = []  # newest → oldest while scanning
        used = 0
        has_more = False
        rows = self.repository.page(
            self.workspace_id, root, before_position=before_position, limit=limit + 1, scope=cutoffs
        )
        for row in rows:
            if len(collected) >= limit:
                has_more = True
                break
            item = self._display_item(session_id, row, cutoffs=cutoffs)
            size = len(json.dumps(item, ensure_ascii=False).encode())
            if used + size > PAGE_MAX_BYTES and collected:
                has_more = True
                break
            used += size
            collected.append(item)
        items = list(reversed(collected))  # display order: oldest → newest
        reported_high = bound_high if bound_high is not None else now_high
        cursor = None
        if has_more and collected:
            cursor = _encode_cursor(
                TimelineCursor(
                    schema_version=1,
                    workspace_id=self.workspace_id,
                    root_session_id=root,
                    high_water=reported_high,
                    before_position=collected[-1]["timeline_position"],
                )
            )
        return {
            "items": items,
            "next_cursor": cursor,
            "has_more": has_more,
            "snapshot_high_water": reported_high,
            "high_water": now_high,
            "revision": revision,
            "reset": reset,
            "bytes": used,
        }

    def _replay_window(self, session_id, cutoffs, after_position, limit, now_high, revision):
        """Replay only visible entries after the subscriber's high-water."""
        rows = self.repository.after(
            self.workspace_id,
            cutoffs.root_session_id,
            after_position,
            limit=limit + 1,
            scope=cutoffs,
        )
        items: list[dict] = []
        used = 0
        for row in rows[:limit]:
            item = self._display_item(session_id, row, cutoffs=cutoffs)
            size = len(json.dumps(item, ensure_ascii=False).encode())
            if used + size > PAGE_MAX_BYTES and items:
                break
            used += size
            items.append(item)
        has_more = len(rows) > len(items)
        return {
            "items": items,
            "has_more": has_more,
            "snapshot_high_water": now_high,
            "revision": revision,
            "bytes": used,
        }

    def _display_item(
        self,
        session_id: str,
        row: dict,
        *,
        cutoffs: trajectory.LineageCutoff | None = None,
    ) -> dict:
        """Wire item for one index row; bodies stay behind content refs."""

        source = {
            "origin_session_id": row["source_session_id"],
            "source_kind": row["source_kind"],
            "source_id": row["source_id"],
        }
        content = None
        content_ref = row["content_ref"]
        record_id = None
        if row["source_kind"] == trajectory.CONVERSATION_RECORD:
            record_id = row["source_id"]
        elif content_ref:
            # An admitted chat interaction owns its input's display slot; the
            # referenced conversation record stays the body owner.
            record_id = content_ref.rsplit("/", 1)[-1]
        attachments: list[dict] = []
        if record_id is not None:
            source["record_id"] = record_id
            # Reuse the conversation owner's attribution rather than guessing
            # a turn from display order (including visible ancestor records).
            if row["source_kind"] == trajectory.CHAT_INTERACTION:
                binding = self.journal.interactions.display_binding(
                    self.workspace_id, row["source_session_id"], row["source_id"], record_id
                )
                if binding:
                    source.update(
                        client_message_id=binding[0],
                        turn_id=binding[1],
                        agent_run_id=binding[2],
                        task_run_id=binding[3],
                    )
            elif row["source_kind"] == trajectory.CONVERSATION_RECORD:
                source.update(
                    self.journal.chat_timeline.source(
                        self.workspace_id,
                        {
                            "origin_session_id": row["source_session_id"],
                            "position": row["source_position"],
                            "record_id": record_id,
                        },
                    )
                )
            # References are extracted independently of the 16 KiB body gate:
            # a long message must not lose its attachment entry (BUG-GUI-004).
            attachments = self._record_attachments(row["source_session_id"], record_id)
            payload = self._inline_record_payload(row["source_session_id"], record_id)
            if payload is not None:
                if row["kind"] in {"turn_status", "interruption"}:
                    content = {
                        "finish_reason": payload.get("finish_reason", "error"),
                        "stop_code": payload.get("stop_code"),
                    }
                    cause = payload.get("output_limit_cause")
                    if (
                        content["stop_code"] == AgentStopCode.MODEL_OUTPUT_LIMIT
                        and isinstance(cause, str)
                        and cause in OutputLimitCause
                    ):
                        content["output_limit_cause"] = cause
                elif row["kind"] != "tool_activity":
                    content = payload.get("content") or ""
        for key in ("workflow_run_id", "node_run_id", "segment_id", "planning_operation_id"):
            if row[key]:
                source[key] = row[key]
        kind = row["kind"]
        if kind == "user_message":
            message_id = source.get("client_message_id") or ""
            if message_id.startswith("workflow:nrun_"):
                node = self.journal.workflows.get_node(
                    self.workspace_id, message_id.removeprefix("workflow:")
                )
                if node is not None and node.conversation_session_id == row["source_session_id"]:
                    kind = "workflow_node_prompt"
                    source.update(
                        workflow_run_id=node.workflow_run_id, node_run_id=node.node_run_id
                    )
        item = {
            "item_id": row["item_id"],
            "kind": kind,
            "workspace_id": self.workspace_id,
            "session_id": session_id,
            "order_key": [row["timeline_position"], 0, 0, row["item_id"]],
            "revision": row["revision"],
            "timeline_position": row["timeline_position"],
            "parent_item_id": row["parent_item_id"],
            "occurred_at": datetime.fromtimestamp(row["occurred_at_unix"], tz=UTC).isoformat(),
            "source": source,
            "content": content,
            "content_ref": content_ref,
            "availability": row["availability"],
            **({"attachments": attachments} if attachments else {}),
        }
        if kind == "user_message" and record_id is not None:
            item["actions"] = {"edit_fork": self._edit_fork_action(session_id, row, cutoffs)}
        if row["source_kind"] == trajectory.PLANNING_OPERATION:
            planning = self.journal.workflows.planning
            operation = planning.operation(
                self.workspace_id, row["source_session_id"], row["source_id"]
            )
            if operation is not None and operation.accepted_request_json:
                try:
                    request = PlanWorkflowRequest.model_validate_json(
                        operation.accepted_request_json
                    )
                except ValueError:
                    return item
                item["planning"] = {
                    "objective": request.task.objective,
                    "status": operation.status,
                    "draft_id": operation.result_draft_id,
                    "draft_version": operation.result_draft_version,
                }
        if row["kind"] == "result" and row["source_kind"] == trajectory.TASK_OUTCOME:
            projection = self._result_projection(row["source_id"])
            if projection is not None:
                item["result"] = projection
        return item

    def _result_projection(self, outcome_id: str) -> dict | None:
        """Optional readable projection of one durable TaskOutcome.

        The entry, its item_id and its timeline position are already durable;
        this only adds the bounded display body. A missing projector or an
        unreadable Outcome leaves the item exactly as before, so no page can be
        broken by one damaged result.
        """

        if self.result_projector is None:
            return None
        outcome = self.journal.get_task_outcome(self.workspace_id, outcome_id)
        if outcome is None:
            return None
        try:
            return self.result_projector.project(outcome)
        except ApplicationError:
            return None

    def _edit_fork_action(
        self,
        session_id: str,
        row: dict,
        cutoffs: trajectory.LineageCutoff | None = None,
    ) -> dict:
        """Whether 编辑到新对话 may fork from this user message.

        Only the requesting session itself and its fork ancestors are legal
        edit sources: the fork endpoint re-checks ancestry against the strict
        ``content`` walk. Workflow leaf records are visible in this view but
        can never be forked from here, so the entry is disabled up front
        instead of failing inside the fork endpoint.
        """

        if cutoffs is None:
            cutoffs = self.visible_cutoffs(session_id)
        origin = row["source_session_id"]
        if origin in cutoffs.cutoffs:
            return {"available": True, "reason_code": None}
        if origin in cutoffs.run_leaf_sessions:
            return {"available": False, "reason_code": "workflow_leaf"}
        return {"available": False, "reason_code": "outside_lineage"}

    def read_record_content_authorized(self, session_id: str, record_id: str) -> dict:
        """View-scoped body resolver for ``GET …/content/{record}``.

        The strict fork-lineage ``content`` walk stays the first gate. When it
        rejects a record, the record's owning session is re-derived server
        side from ``conversation_records`` (never from client-supplied
        source fields) and read anyway when that owner is a workflow leaf
        session of a run rooted in this view. Reading never grants forking:
        the fork endpoint keeps the strict ancestry precheck, so a readable
        workflow-leaf body can never become an edit-fork source.
        """

        try:
            return self.journal.chat_timeline.content(self.workspace_id, session_id, record_id)
        except ApplicationError as error:
            if error.code is not ApplicationErrorCode.NOT_FOUND:
                raise
        row = self.journal._backend.read_one(
            "SELECT session_id,json_extract(payload_json,'$.role'),payload_json "
            "FROM conversation_records WHERE record_id=?",
            (record_id,),
        )
        if row is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Record is missing")
        if row[0] not in self.visible_cutoffs(session_id).run_leaf_sessions:
            raise ApplicationError(
                ApplicationErrorCode.NOT_FOUND, "Record is outside this timeline"
            )
        if row[1] not in ("user", "assistant"):
            raise ApplicationError(
                ApplicationErrorCode.NOT_FOUND, "Record is outside this timeline"
            )
        payload = json.loads(row[2])
        return {
            "record_id": record_id,
            "content": payload.get("content") or "",
            **({"attachments": payload["attachments"]} if payload.get("attachments") else {}),
        }

    def _record_attachments(self, session_id: str, record_id: str) -> list[dict]:
        """Bounded reference-only projection of one record's attachments.

        The query reads just the ``$.attachments`` array elements — never the
        body and never attachment bytes — and is not subject to the inline
        payload-byte gate, so a >16 KiB message keeps its history entry.
        """

        rows = self.journal._backend.read_all(
            "SELECT json_extract(a.value,'$.version'),json_extract(a.value,'$.attachment_id'),"
            "json_extract(a.value,'$.content_digest'),json_extract(a.value,'$.representation_id'),"
            "json_extract(a.value,'$.representation_digest') "
            "FROM conversation_records c,json_each(c.payload_json,'$.attachments') a "
            "WHERE c.record_id=? AND c.session_id=?",
            (record_id, session_id),
        )
        refs = []
        for (
            version,
            attachment_id,
            content_digest,
            representation_id,
            representation_digest,
        ) in rows:
            if not (
                isinstance(version, int)
                and isinstance(attachment_id, str)
                and isinstance(content_digest, str)
                and isinstance(representation_id, str)
                and isinstance(representation_digest, str)
            ):
                continue
            refs.append(
                {
                    "version": version,
                    "attachment_id": attachment_id,
                    "content_digest": content_digest,
                    "representation_id": representation_id,
                    "representation_digest": representation_digest,
                }
            )
        return refs

    def _inline_record_payload(self, session_id: str, record_id: str) -> dict | None:
        payload_json = self.journal._backend.read_one(
            "SELECT CASE WHEN payload_bytes<=? THEN payload_json ELSE NULL END "
            "FROM conversation_records WHERE record_id=? AND session_id=?",
            (16 * 1024, record_id, session_id),
        )
        if not payload_json or not payload_json[0]:
            return None
        return json.loads(payload_json[0])

    # --- source reconcile sweep (P06.2/P06.3) ---

    def reconcile(self, session_id: str) -> dict[str, int]:
        """Index any committed source facts that have no entry yet.

        Deterministic, idempotent and bounded: append-only streams advance by
        watermark, mutable sources re-fingerprint a bounded recent window. Runs
        in its own transaction so a partial failure leaves the index unchanged.
        """

        try:
            return self.journal.transact(
                lambda _: self._reconcile_sources(
                    *self._scope_inputs(session_id), record_source=self._record_source
                )
            )
        except sqlite3.IntegrityError:
            # Another repair may have already indexed the unique identities.
            return {}

    def _reconcile_sources(self, sessions, owners, leaves, *, record_source):
        lineage = tuple(session.session_id for session in sessions)
        root = lineage[0]
        stats: dict[str, int] = {}
        # Publish new inputs at their record position, after the preceding reply.
        deferred = {}

        def stage_input(identity, fingerprint):
            if identity.content_ref:
                deferred[identity.content_ref.rsplit("/", 1)[-1]] = (identity, fingerprint)
            else:
                record_source(identity, fingerprint)

        interaction_map = self._sweep_chat_interactions(lineage, root, stage_input)
        stats["chat_interaction"] = len(interaction_map)
        stats["conversation_record"] = self._sweep_conversation_records(
            sessions, root, interaction_map, record_source, deferred
        )
        for identity, fingerprint in deferred.values():
            record_source(identity, fingerprint)
        # Repair every owned source. Cutoffs still govern which repaired rows
        # the requesting fork can see.
        for leaf in sorted({sid for _, sid in leaves} - set(lineage)):
            session = self.journal.get_session(self.workspace_id, leaf)
            if session is not None:
                stats["conversation_record"] += self._sweep_conversation_records(
                    (session,), root, {}, record_source
                )
        stats["task_outcome"] = self._sweep_task_outcomes(lineage, root, owners, record_source)
        stats.update(self._sweep_workflows(root, owners, record_source))
        stats.update(self._sweep_planning(lineage, root, record_source))
        return stats

    def _visible_head(self, cutoffs: trajectory.LineageCutoff) -> tuple[int, int]:
        row = self.repository.visible_head(self.workspace_id, cutoffs)
        return (int(row[0]), int(row[1]) + 1) if row else (-1, 1)

    def _sweep_chat_interactions(self, lineage, root: str, record_source) -> dict[str, str]:
        """Index admitted chat inputs; returns user_record_id → interaction_id.

        The admission (D10) owns the display slot of its user input, so the
        conversation record sweep can skip records an interaction already
        covers — one input, one entry, no second user_message.
        """

        generations = [sid for sid in lineage]
        rows = self.journal._backend.read_all(
            "SELECT ci.position, ci.interaction_id, ci.session_id, ci.client_message_id, "
            "ci.status, ci.turn_id, ci.agent_run_id, ci.user_record_id, "
            "json_extract(ci.request_json,'$.intent'), cr.conversation_position "
            "FROM chat_interactions ci "
            "LEFT JOIN conversation_records cr "
            "ON cr.record_id=ci.user_record_id "
            "WHERE ci.workspace_id=? AND ci.session_id IN ("
            + ",".join("?" * len(generations))
            + ") ORDER BY ci.position DESC LIMIT ?",
            (self.workspace_id, *generations, trajectory.MUTABLE_SOURCE_WINDOW),
        )
        candidates = {}
        for (
            _position,
            interaction_id,
            session_id,
            cmid,
            status,
            turn_id,
            agent_run_id,
            user_record_id,
            intent,
            record_position,
        ) in rows:
            if not user_record_id and intent != "explicit_workflow":
                continue
            if intent == "steer":
                kind = "control_input"
            elif intent == "explicit_workflow":
                kind = "planning_input"
            else:
                kind = "user_message"
            # Anchor the entry to the conversation-record position whenever the
            # admitted input has one: fork cuts are record positions, so an
            # interaction-space position would leak entries past a cut (A23).
            candidates[interaction_id] = (
                record_position if record_position is not None else None,
                session_id,
                cmid,
                status,
                turn_id,
                agent_run_id,
                user_record_id,
                kind,
            )
        known = self.repository.fingerprints(
            self.workspace_id, root, trajectory.CHAT_INTERACTION, list(candidates)
        )
        indexed: dict[str, str] = {}
        for interaction_id, fact in sorted(
            candidates.items(), key=lambda item: (item[1][0] is None, item[1][0] or 0)
        ):
            (
                position,
                session_id,
                cmid,
                status,
                turn_id,
                agent_run_id,
                user_record_id,
                kind,
            ) = fact
            fingerprint = trajectory.source_fingerprint(
                {"status": status, "turn": turn_id, "run": agent_run_id, "position": position}
            )
            if interaction_id not in known or known[interaction_id][1] != fingerprint:
                revision = (known[interaction_id][0] + 1) if interaction_id in known else 1
                record_source(
                    TimelineEntryIdentity(
                        workspace_id=self.workspace_id,
                        root_session_id=root,
                        item_id=trajectory.user_item_id(session_id, cmid, interaction_id),
                        kind=kind,
                        source_kind=trajectory.CHAT_INTERACTION,
                        source_id=interaction_id,
                        source_session_id=session_id,
                        source_position=position,
                        parent_item_id=None,
                        revision=revision,
                        occurred_at=self.journal.now(),
                        content_ref=trajectory.content_ref_for(
                            self.workspace_id, session_id, user_record_id
                        )
                        if user_record_id
                        else None,
                        availability="committed",
                    ),
                    fingerprint,
                )
            indexed[user_record_id or interaction_id] = interaction_id
        return indexed

    def _sweep_conversation_records(
        self, sessions, root: str, interaction_map, record_source, deferred=None
    ) -> int:
        indexed = 0
        for session in sessions:
            session_id = session.session_id
            watermark = self.repository.source_watermark(
                self.workspace_id, root, trajectory.CONVERSATION_RECORD, session_id
            )
            if (
                self.journal._backend.read_one(
                    "SELECT 1 FROM conversation_records WHERE session_id=? "
                    "AND conversation_position>? LIMIT 1",
                    (session_id, watermark),
                )
                is None
            ):
                continue
            turn_rows = self.journal._backend.read_all(
                "SELECT turn_id, task_run_id, client_message_id, created_at_unix FROM turns "
                "WHERE session_id=? ORDER BY rowid",
                (session_id,),
            )
            user_offset = self._user_turn_offset(session_id, watermark)
            while True:
                records = self.journal._backend.read_all(
                    "SELECT record_id, conversation_position, "
                    "CASE WHEN payload_bytes<=? THEN payload_json ELSE NULL END, "
                    "json_extract(payload_json,'$.role'), "
                    "json_extract(payload_json,'$.finish_reason') "
                    "FROM conversation_records WHERE session_id=? AND conversation_position>? "
                    "ORDER BY conversation_position LIMIT ?",
                    (16 * 1024, session_id, watermark, trajectory.RECORD_SCAN_STEP),
                )
                if not records:
                    break
                for record_id, position, payload_json, role, finish_reason in records:
                    turn = None
                    if role == "user":
                        if user_offset < len(turn_rows):
                            turn = turn_rows[user_offset]
                        user_offset += 1
                    elif user_offset and turn_rows:
                        turn = turn_rows[min(user_offset, len(turn_rows)) - 1]
                    if record_id in interaction_map:
                        if deferred and record_id in deferred:
                            record_source(*deferred.pop(record_id))
                        watermark = position
                        continue
                    indexed += self._index_conversation_record(
                        root,
                        session_id,
                        int(session.created_at.timestamp()),
                        record_id,
                        position,
                        payload_json,
                        role,
                        finish_reason,
                        turn,
                        record_source,
                    )
                    watermark = position
                if len(records) < trajectory.RECORD_SCAN_STEP:
                    break
        return indexed

    def _user_turn_offset(self, session_id: str, before_position: int) -> int:
        row = self.journal._backend.read_one(
            "SELECT COUNT(*) FROM conversation_records WHERE session_id=? "
            "AND conversation_position<=? "
            "AND CASE WHEN json_valid(payload_json) "
            "THEN json_extract(payload_json,'$.role')='user' ELSE 0 END",
            (session_id, before_position),
        )
        return int(row[0]) if row else 0

    def _index_conversation_record(
        self,
        root: str,
        session_id: str,
        session_created_unix: int,
        record_id: str,
        position: int,
        payload_json: str | None,
        role: str | None,
        finish_reason: str | None,
        turn,
        record_source,
    ) -> int:
        if role == "user":
            item_id = trajectory.user_item_id(session_id, turn[2] if turn else None, record_id)
        elif role == "assistant":
            item_id = trajectory.reply_item_id(session_id, position)
        else:
            item_id = record_id
        occurred_unix = turn[3] if turn else session_created_unix
        identity = TimelineEntryIdentity(
            workspace_id=self.workspace_id,
            root_session_id=root,
            item_id=item_id,
            kind=trajectory.conversation_entry_kind(role, finish_reason),
            source_kind=trajectory.CONVERSATION_RECORD,
            source_id=record_id,
            source_session_id=session_id,
            source_position=position,
            parent_item_id=None,
            revision=1,
            occurred_at=datetime.fromtimestamp(int(occurred_unix), tz=UTC),
            content_ref=trajectory.content_ref_for(self.workspace_id, session_id, record_id)
            if role in {"user", "assistant"}
            else None,
            availability="committed",
        )
        record_source(identity, None)
        return 1

    def _sweep_task_outcomes(self, lineage, root: str, owners, record_source) -> int:
        execution_origins = {
            (execution, task): (origin, position)
            for _, _, execution, task, origin, position in owners
            if origin is not None and position is not None
        }
        generations = sorted(set(lineage) | {execution for execution, _ in execution_origins})
        placeholders = ",".join("?" * len(generations))
        window = trajectory.MUTABLE_SOURCE_WINDOW
        # Newest window first: this is the pass that notices a status change
        # and bumps the entry revision.
        recent = self.journal._backend.read_all(
            "SELECT rowid, outcome_id, session_id, task_run_id, task_status, created_at_unix "
            "FROM task_outcomes WHERE workspace_id=? AND session_id IN ("
            + placeholders
            + ") ORDER BY rowid DESC LIMIT ?",
            (self.workspace_id, *generations, window),
        )
        # Long-history backstop: a session with more Outcomes than the window
        # would otherwise never surface its older ones, because the window is
        # always re-read from the newest row. This pass selects exactly the
        # rows that still have no index entry, oldest first, so the sweep
        # converges one bounded batch per reconcile instead of rescanning the
        # whole history or rebuilding the index.
        missing = self.journal._backend.read_all(
            "SELECT o.rowid, o.outcome_id, o.session_id, o.task_run_id, o.task_status,"
            " o.created_at_unix FROM task_outcomes o WHERE o.workspace_id=?"
            " AND o.session_id IN (" + placeholders + ")"
            " AND NOT EXISTS (SELECT 1 FROM chat_timeline_entries e"
            " WHERE e.workspace_id=o.workspace_id AND e.root_session_id=?"
            " AND e.source_kind=? AND e.source_id=o.outcome_id)"
            " ORDER BY o.rowid LIMIT ?",
            (self.workspace_id, *generations, root, trajectory.TASK_OUTCOME, window),
        )
        rows = sorted({row[0]: row for row in (*recent, *missing)}.values())
        known = self.repository.fingerprints(
            self.workspace_id, root, trajectory.TASK_OUTCOME, [row[1] for row in rows]
        )
        indexed = 0
        for _rowid, outcome_id, session_id, task_run_id, task_status, created_at in rows:
            scope = execution_origins.get((session_id, task_run_id))
            if session_id not in lineage and scope is None:
                continue
            origin, position = scope if scope is not None else (session_id, None)
            fingerprint = trajectory.source_fingerprint({"status": task_status})
            if outcome_id in known and known[outcome_id][1] == fingerprint:
                continue
            record_source(
                TimelineEntryIdentity(
                    workspace_id=self.workspace_id,
                    root_session_id=root,
                    item_id=trajectory.outcome_item_id(session_id, task_run_id, outcome_id),
                    kind="result",
                    source_kind=trajectory.TASK_OUTCOME,
                    source_id=outcome_id,
                    source_session_id=origin,
                    source_position=position,
                    parent_item_id=None,
                    revision=(known[outcome_id][0] + 1) if outcome_id in known else 1,
                    occurred_at=datetime.fromtimestamp(int(created_at), tz=UTC),
                    content_ref=None,
                    availability="committed",
                ),
                fingerprint,
            )
            indexed += 1
        return indexed

    def _sweep_workflows(self, root: str, owners, record_source) -> dict[str, int]:
        run_rows = [
            (run_id, status, origin or execution, position)
            for run_id, status, execution, _, origin, position in owners
            if origin is None or position is not None
        ]
        if not run_rows:
            return {"workflow_run": 0, "workflow_node": 0}
        run_scope = {row[0]: (row[2], row[3]) for row in run_rows}
        known = self.repository.fingerprints(
            self.workspace_id, root, trajectory.WORKFLOW_RUN, [row[0] for row in run_rows]
        )
        indexed = 0
        for workflow_run_id, status, session_id, position in run_rows:
            fingerprint = trajectory.source_fingerprint({"status": status, "position": position})
            if workflow_run_id in known and known[workflow_run_id][1] == fingerprint:
                continue
            record_source(
                TimelineEntryIdentity(
                    workspace_id=self.workspace_id,
                    root_session_id=root,
                    item_id=trajectory.run_item_id(workflow_run_id),
                    kind="node_progress",
                    source_kind=trajectory.WORKFLOW_RUN,
                    source_id=workflow_run_id,
                    source_session_id=session_id,
                    source_position=position,
                    workflow_run_id=workflow_run_id,
                    parent_item_id=None,
                    revision=(known[workflow_run_id][0] + 1) if workflow_run_id in known else 1,
                    occurred_at=self.journal.now(),
                    content_ref=None,
                    availability="committed",
                ),
                fingerprint,
            )
            indexed += 1
        run_ids = [row[0] for row in run_rows]
        node_rows = self.journal._backend.read_all(
            "SELECT node_run_id, workflow_run_id, status FROM workflow_node_runs "
            "WHERE workspace_id=? AND workflow_run_id IN ("
            + ",".join("?" * len(run_ids))
            + ") ORDER BY rowid",
            (self.workspace_id, *run_ids),
        )
        known_nodes = self.repository.fingerprints(
            self.workspace_id, root, trajectory.WORKFLOW_NODE, [row[0] for row in node_rows]
        )
        node_indexed = 0
        for node_run_id, workflow_run_id, status in node_rows:
            session_id, position = run_scope[workflow_run_id]
            fingerprint = trajectory.source_fingerprint({"status": status, "position": position})
            if node_run_id in known_nodes and known_nodes[node_run_id][1] == fingerprint:
                continue
            record_source(
                TimelineEntryIdentity(
                    workspace_id=self.workspace_id,
                    root_session_id=root,
                    item_id=trajectory.node_item_id(workflow_run_id, node_run_id),
                    kind="node_progress",
                    source_kind=trajectory.WORKFLOW_NODE,
                    source_id=node_run_id,
                    source_session_id=session_id,
                    source_position=position,
                    workflow_run_id=workflow_run_id,
                    node_run_id=node_run_id,
                    parent_item_id=trajectory.run_item_id(workflow_run_id),
                    revision=(known_nodes[node_run_id][0] + 1) if node_run_id in known_nodes else 1,
                    occurred_at=self.journal.now(),
                    content_ref=None,
                    availability="committed",
                ),
                fingerprint,
            )
            node_indexed += 1
        return {"workflow_run": indexed, "workflow_node": node_indexed}

    def _sweep_planning(self, lineage, root: str, record_source) -> dict[str, int]:
        generations = list(lineage)
        op_rows = self.journal._backend.read_all(
            "SELECT planning_operation_id, session_id, status, planning_binding_id, "
            "result_draft_id, result_draft_version FROM workflow_planning_operations "
            "WHERE workspace_id=? AND session_id IN ("
            + ",".join("?" * len(generations))
            + ") ORDER BY rowid DESC LIMIT ?",
            (self.workspace_id, *generations, trajectory.MUTABLE_SOURCE_WINDOW),
        )
        known = self.repository.fingerprints(
            self.workspace_id,
            root,
            trajectory.PLANNING_OPERATION,
            [row[0] for row in op_rows],
        )
        indexed = 0
        for operation_id, session_id, status, binding_id, draft_id, draft_version in reversed(
            op_rows
        ):
            fingerprint = trajectory.source_fingerprint({"status": status})
            if operation_id in known and known[operation_id][1] == fingerprint:
                continue
            record_source(
                TimelineEntryIdentity(
                    workspace_id=self.workspace_id,
                    root_session_id=root,
                    item_id=trajectory.planning_operation_item_id(operation_id),
                    kind="planning_input",
                    source_kind=trajectory.PLANNING_OPERATION,
                    source_id=operation_id,
                    source_session_id=session_id,
                    source_position=None,
                    planning_binding_id=binding_id,
                    planning_operation_id=operation_id,
                    parent_item_id=None,
                    revision=(known[operation_id][0] + 1) if operation_id in known else 1,
                    occurred_at=self.journal.now(),
                    content_ref=None,
                    availability="committed",
                ),
                fingerprint,
            )
            indexed += 1
            if draft_id and draft_version:
                self._index_draft_version(
                    root, session_id, draft_id, draft_version, binding_id, record_source
                )
        return {"planning_operation": indexed}

    def _index_draft_version(
        self, root, session_id, draft_id, version, binding_id, record_source
    ) -> None:
        source_id = f"{draft_id}:{version}"
        known = self.repository.fingerprints(
            self.workspace_id, root, trajectory.PLANNING_DRAFT_VERSION, [source_id]
        )
        if source_id in known:
            return
        record_source(
            TimelineEntryIdentity(
                workspace_id=self.workspace_id,
                root_session_id=root,
                item_id=trajectory.draft_version_item_id(draft_id, version),
                kind="plan_version",
                source_kind=trajectory.PLANNING_DRAFT_VERSION,
                source_id=source_id,
                source_session_id=session_id,
                source_position=None,
                planning_binding_id=binding_id,
                parent_item_id=None,
                revision=1,
                occurred_at=self.journal.now(),
                content_ref=None,
                availability="committed",
            ),
            None,
        )


def _unix(value: datetime) -> int:
    return int(value.timestamp())


def _encode_cursor(cursor: TimelineCursor) -> str:
    return base64.urlsafe_b64encode(
        json.dumps(cursor.model_dump(mode="json"), separators=(",", ":")).encode()
    ).decode()


def _decode_cursor(raw: str) -> TimelineCursor:
    """Decode a current page cursor."""

    try:
        if len(raw) > 1024:
            raise ValueError
        decoded = json.loads(base64.urlsafe_b64decode(raw.encode()))
        return TimelineCursor.model_validate(decoded)
    except Exception:
        raise ApplicationError(ApplicationErrorCode.INVALID, "Invalid history cursor") from None


def _content_id(workspace_id: str, session_id: str, activity_id: str) -> str:
    """Each stream owns its durable copy of a projected activity."""

    identity = f"{workspace_id}\0{session_id}\0{activity_id}"
    return "actc_" + hashlib.sha256(identity.encode()).hexdigest()[:32]


def _append_bounded(body: str, delta: str, cap_bytes: int) -> tuple[str, int]:
    """Append a fragment to a bounded body, cutting at a UTF-8 char boundary."""

    room = cap_bytes - len(body.encode())
    if room <= 0:
        return body, len(body.encode())
    encoded = delta.encode()
    if len(encoded) <= room:
        return body + delta, len(body.encode()) + len(encoded)
    cut = encoded[:room].decode(errors="ignore")
    return body + cut, len(body.encode()) + len(cut.encode())


def _bounded_text(text: str, max_bytes: int) -> str:
    encoded = text.encode()
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode(errors="ignore")


def _wire_entry(row: dict) -> TimelineSinkEntry:
    return TimelineSinkEntry(
        workspace_id=row["workspace_id"],
        root_session_id=row["root_session_id"],
        timeline_position=row["timeline_position"],
        item_id=row["item_id"],
        kind=row["kind"],
        source_kind=row["source_kind"],
        source_id=row["source_id"],
        source_session_id=row["source_session_id"],
        source_position=row["source_position"],
        planning_binding_id=row["planning_binding_id"],
        planning_operation_id=row["planning_operation_id"],
        workflow_run_id=row["workflow_run_id"],
        node_run_id=row["node_run_id"],
        segment_id=row["segment_id"],
        parent_item_id=row["parent_item_id"],
        revision=row["revision"],
        occurred_at=datetime.fromtimestamp(row["occurred_at_unix"], tz=UTC),
        content_ref=row["content_ref"],
        availability=row["availability"],
    )


def _identity_of(entry: TimelineSinkEntry) -> TimelineEntryIdentity:
    return TimelineEntryIdentity(**entry.model_dump(exclude={"timeline_position"}, mode="python"))
