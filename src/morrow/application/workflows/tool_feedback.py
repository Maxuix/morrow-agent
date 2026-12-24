"""Run-local progress checks after a Workflow write admission is refused."""

import json
import posixpath

from morrow.application.workflows.planning_features import ReadOnlyNodeConflict
from morrow.core.application import ApplicationError
from morrow.core.capabilities import OperationKind
from morrow.core.code_intelligence import CODE_TOOL_NAMES
from morrow.core.execution import EffectClass, StaleRowVersionError
from morrow.core.models import ToolEffect
from morrow.runtime.tool_arguments import ToolArgumentsValidationError

READ_ONLY_GUIDANCE = (
    "This Workflow requires writes that the task's read-only scope does not authorize. "
    "Choose a read-only plan, use targeted reads for a manual recommendation, "
    "or ask the user to clarify the task."
)
_STOP_MESSAGE = (
    "此工作流需要写入权限，当前任务的范围是只读。连续排查未获得新进展，已停止。"
    "你可以根据已有信息继续处理、改选只读方案，或明确允许写入。"
)
_REPAIR_TOOLS = frozenset({"workflow_start", "workflow_draft", "workflow_control"})
_OBSERVATION_TOOLS = frozenset({"ls", "workflow_inspect"})


def _target(selection):
    if hasattr(selection, "draft_id"):
        return (
            selection.draft_id,
            selection.expected_draft_version,
            selection.parent_run_id,
            selection.parent_row_version,
        )
    return (selection.workflow_revision_id,)


def _is_local_read(tool):
    contract = tool.runtime_contract if tool is not None else None
    return (
        contract is not None
        and contract.intent_kind in {OperationKind.WORKSPACE_READ, OperationKind.INTERNAL_READ}
        and contract.intent_effect is ToolEffect.NONE
        and tool.recovery_declaration.effect_class is EffectClass.BOUNDED_READ
    )


def _attempt(name, args):
    if isinstance(args, dict):
        return name, json.dumps(args, sort_keys=True)
    if name == "read":
        return name, posixpath.normpath(args.path), max(1, args.offset), args.limit
    if name == "grep":
        return (
            name,
            posixpath.normpath(args.path),
            args.pattern,
            args.glob,
            args.literal,
            args.ignore_case,
            args.limit,
            args.context,
        )
    if name == "find":
        return name, posixpath.normpath(args.path), args.pattern, args.limit
    return name, args.model_dump_json()


def _evidence(name, payload):
    """Count actual results, independent of query spelling, flags or order."""
    if not isinstance(payload, dict):
        return
    if name == "find":
        yield from (("path", path) for path in payload.get("paths", ()))
    elif name == "grep":
        yield from (
            ("match", row.get("path"), row.get("line")) for row in payload.get("matches", ())
        )
    elif name == "read" and isinstance(text := payload.get("text"), str) and text:
        start, end = payload.get("start_line"), payload.get("end_line")
        if type(start) is int and type(end) is int:
            yield from (
                ("read", payload.get("path"), line)
                for line in range(start, min(end + 1, start + len(text.splitlines())))
            )
    elif name in CODE_TOOL_NAMES:
        locations = (
            payload.get("target"),
            *(payload.get("items") or ()),
            *(payload.get("repo_map") or ()),
        )
        for row in locations:
            if isinstance(row, dict):
                yield (
                    "code",
                    row.get("path"),
                    row.get("start_line"),
                    row.get("start_column"),
                    row.get("relation"),
                    row.get("symbol"),
                )
    elif name == "read_artifact" and isinstance(content := payload.get("content"), str) and content:
        yield "artifact", payload.get("artifact_id"), payload.get("start_byte"), len(content)
    elif name == "workflow_draft" and payload.get("access_mode") == "read":
        if payload.get("draft_id") and payload.get("writing_nodes") == []:
            yield "draft", payload.get("draft_id"), payload.get("version")
    elif (
        name == "workflow_control"
        and payload.get("state") == "pending"
        and payload.get("command_id")
    ):
        yield "control", payload["command_id"]
    elif (
        name == "workflow_start"
        and payload.get("state") == "pending"
        and payload.get("action") in {"start", "start_draft", "apply_change"}
        and payload.get("command_id")
    ):
        # Admission checked this proposal's own authority. A different target
        # counts once as progress without clearing the original refusal.
        yield "proposal", payload["command_id"]


class WorkflowConflictGuard:
    """Keep refused targets and diagnostic progress for one chat run."""

    def __init__(self, selection, check_start, registry):
        self.registry = registry
        self.conflicts = {}
        self.observation_used = False
        self.progress = False
        self.stop_requested = False
        self.attempts = set()
        self.evidence = set()
        self.record_conflict(selection, check_start)

    def record_conflict(self, selection, check_start):
        self.conflicts[_target(selection)] = (selection, check_start)
        self.active = True

    def admitted(self, selection):
        # Only the actual admission service can supersede a refusal. A stale
        # version alone says nothing about authority for the new draft.
        target = _target(selection)
        for key in tuple(self.conflicts):
            if key == target or (
                len(key) == len(target) == 4 and key[0] == target[0] and key[1] < target[1]
            ):
                del self.conflicts[key]
                self.progress = True
        self.active = bool(self.conflicts)

    @staticmethod
    def _available(selection, check_start):
        try:
            check_start(selection)
        except (ApplicationError, StaleRowVersionError):
            # A failed check cannot establish broader authority.
            return False
        return True

    def block(self, call):
        if not self.active:
            return None
        if all(self._available(*conflict) for conflict in self.conflicts.values()):
            self.active = False
            return None

        name = call.name
        tool = self.registry.get(name)
        if tool is None or name in _OBSERVATION_TOOLS:
            return self._observe_once()
        if name not in _REPAIR_TOOLS and not _is_local_read(tool):
            # No process or write tool may substitute for the refused Workflow.
            return self._block()
        try:
            args = tool.arguments_validator.validate(call.arguments)
        except ToolArgumentsValidationError:
            return self._observe_once()
        if name == "workflow_start":
            candidate = getattr(args, "selection", args)
            known = self.conflicts.get(_target(candidate))
            if known is not None:
                _, check_start = known
                try:
                    check_start(candidate)
                except ReadOnlyNodeConflict:
                    return self._block()
                except (ApplicationError, StaleRowVersionError):
                    return self._observe_once()
            return None
        if name in _REPAIR_TOOLS:
            return None

        attempt = _attempt(name, args)
        if attempt in self.attempts:
            return self._observe_once()
        self.attempts.add(attempt)
        return None

    def _observe_once(self):
        if self.observation_used:
            return self._block()
        self.observation_used = True
        return None

    def _block(self):
        self.stop_requested = True
        return READ_ONLY_GUIDANCE

    def observe(self, call, *, ok, envelope):
        if not self.active or call.name in _OBSERVATION_TOOLS:
            return
        if call.name not in _REPAIR_TOOLS and not _is_local_read(self.registry.get(call.name)):
            return
        evidence = set()
        if ok:
            try:
                decoded = json.loads(envelope)
                if isinstance(decoded, dict):
                    evidence.update(_evidence(call.name, decoded.get("result")))
            except (ValueError, TypeError, AttributeError, RecursionError):
                # A truncated or malformed result cannot establish progress.
                evidence.clear()
        if evidence - self.evidence:
            self.evidence.update(evidence)
            self.progress = True
        elif self.observation_used:
            self.stop_requested = True
        else:
            self.observation_used = True

    def finish_cycle(self):
        message = (
            _STOP_MESSAGE if self.active and self.stop_requested and not self.progress else None
        )
        if self.progress:
            self.observation_used = False
        self.stop_requested = self.progress = False
        return message
