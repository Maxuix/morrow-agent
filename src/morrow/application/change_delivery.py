"""Read-only command evidence and fixed, reviewed historical patch export."""

import base64
import json
from collections import defaultdict

from morrow.application.text_diff import unified_text_lines
from morrow.application.workspace_restore import continuous, digest, fail, structure
from morrow.core.application import ApplicationErrorCode
from morrow.core.domain import canonical_json_bytes, refuse_secret_material, sha256_digest
from morrow.services.git import GitInspectionService, GitServiceError

PATCH_BUDGET = 1024 * 1024
PATCH_INPUT_BUDGET = 8 * PATCH_BUDGET


class ChangeDeliveryService:
    def __init__(self, review):
        self.review = review

    def commands(self, session_id, *, selectors, cursor=None):
        app = self.review
        scope = app.scope(session_id, selectors)
        executions = sorted(
            (
                e
                for task in scope.task_ids
                for e in app.journal.list_task_executions(app.workspace_id, task)
                if e.tool_name in {"bash", "run_command"}
            ),
            key=lambda e: (e.created_at, e.tool_execution_id),
        )
        latest_sequence = app.records.high_watermark(app.workspace_id)
        revision = digest(
            [
                app.workspace_id,
                session_id,
                selectors,
                latest_sequence,
                [(e.tool_execution_id, e.row_version) for e in executions],
            ]
        )
        offset = 0
        if cursor:
            try:
                data = json.loads(base64.urlsafe_b64decode(cursor))
                offset = int(data["offset"])
                if data["revision"] != revision:
                    fail("命令证据视图已更新，请刷新", ApplicationErrorCode.STALE)
                if offset < 0 or offset > len(executions):
                    raise ValueError()
            except (ValueError, KeyError, TypeError):
                fail("命令证据游标无效", ApplicationErrorCode.INVALID)
        items = []
        for e in executions[offset : offset + 10]:
            stamp = e.handler_completed_at or e.closed_at
            facts = e.facts.commands if e.facts else ()
            later = any(
                (
                    f.workspace_change_sequence is not None
                    and latest_sequence > f.workspace_change_sequence
                )
                or (f.validation is not None and f.validation.historical)
                for f in facts
            )
            items.append(
                {
                    "tool_execution_id": e.tool_execution_id,
                    "task_run_id": e.task_run_id,
                    "state": e.state.value,
                    "disposition": e.disposition.value,
                    "started_at": (e.executing_at or e.created_at).isoformat(),
                    "ended_at": stamp.isoformat() if stamp else None,
                    "preview": list(e.intent.preview),
                    "commands": [f.model_dump(mode="json") for f in facts],
                    "output_artifact_ids": [
                        r.artifact_id for r in e.artifact_refs if r.role == "tool_output"
                    ],
                    "version_status": "later_workspace_change" if later else "current_not_verified",
                    "coverage_message": "只观察声明文件；范围外未观察，变化来源不确定，不支持命令撤销"
                    if any(f.observation for f in facts)
                    else "无完整前后观察；文件影响未知，不支持命令撤销",
                }
            )
        return {
            "items": items,
            "total": len(executions),
            "next_cursor": (
                base64.urlsafe_b64encode(
                    canonical_json_bytes({"revision": revision, "offset": offset + 10})
                ).decode()
                if offset + 10 < len(executions)
                else None
            ),
        }

    def patch_material(self, session_id, ids, versions, *, selectors):
        """Read snapshots on the journal owner; render the bounded patch in a worker."""
        app = self.review
        rows = app.selected(session_id, ids, selectors)
        if len(rows) > 50:
            fail("补丁最多选择 50 次修改", ApplicationErrorCode.INVALID)
        if sum(r.before.byte_size + r.after.byte_size for r in rows) > PATCH_INPUT_BUDGET:
            fail("补丁原文超出 8 MiB 预算，请拆分选择", ApplicationErrorCode.INVALID)
        for row in rows:
            if (
                versions.get(row.change_id) != row.row_version
                or row.review_state != "reviewed"
                or row.reviewed_digest != digest([row.before.model_dump(), row.after.model_dump()])
            ):
                fail("补丁只能导出当前已审阅的历史版本", ApplicationErrorCode.STALE)
            if row.coverage != "complete" or row.effect_state != "applied":
                fail("补丁需要完整且已核对的历史快照", ApplicationErrorCode.UNAVAILABLE)
        groups = defaultdict(list)
        for row in rows:
            groups[row.path].append(row)
        material = []
        occupied = set()
        for path, chain in groups.items():
            first, last = chain[0], chain[-1]
            if len(chain) > 1:
                if any(structure(r) for r in chain):
                    fail("结构修改需单独导出")
                for a, b in zip(chain, chain[1:], strict=False):
                    between = app.records.list(
                        app.workspace_id,
                        path=path,
                        after=a.workspace_sequence,
                        through=b.workspace_sequence,
                        limit=2,
                    )
                    if (
                        a.task_run_id != b.task_run_id
                        or not continuous(a.after, b.before)
                        or len(between) != 1
                        or between[0].change_id != b.change_id
                    ):
                        fail("修改链存在间隙，请分别导出")
            targets = (path, last.destination_path) if last.destination_path else (path,)
            if any(p in occupied for p in targets):
                fail("补丁包含相交的结构路径，请分别导出")
            occupied.update(targets)
            before, after = app.bytes(first.before), app.bytes(last.after)
            if last.destination_path:
                material.extend(
                    [
                        (path, before, None, first.before.mode, None),
                        (last.destination_path, None, after, None, last.after.mode),
                    ]
                )
            else:
                material.append((path, before, after, first.before.mode, last.after.mode))
        return material, [
            dict(
                change_id=r.change_id,
                row_version=r.row_version,
                before_sha256=r.before.sha256,
                after_sha256=r.after.sha256,
            )
            for r in rows
        ]


def render_patch(material, versions):
    parts = []
    used = 0
    for path, before, after, before_mode, after_mode in material:
        if any(ord(c) < 32 or ord(c) == 127 for c in path):
            fail("补丁不支持控制字符路径", ApplicationErrorCode.INVALID)
        if any(
            mode is not None and mode not in {0o644, 0o755} for mode in (before_mode, after_mode)
        ):
            fail("此文件权限不能由 Git 补丁准确表达", ApplicationErrorCode.INVALID)
        texts = []
        for raw in (before, after):
            try:
                if raw is not None:
                    if b"\x00" in raw:
                        raise ValueError()
                    refuse_secret_material(
                        raw, label="reviewed patch", profile="workflow_value_sensitive"
                    )
                texts.append((raw or b"").decode("utf-8"))
            except (ValueError, UnicodeError):
                fail("补丁原文不是可导出的安全 UTF-8 文本", ApplicationErrorCode.UNAVAILABLE)
        a, b = (json.dumps(prefix + path, ensure_ascii=False) for prefix in ("a/", "b/"))
        lines = [f"diff --git {a} {b}\n"]
        if before is None:
            lines.append(f"new file mode {0o100000 | after_mode:o}\n")
        elif after is None:
            lines.append(f"deleted file mode {0o100000 | before_mode:o}\n")
        elif before_mode != after_mode:
            lines.extend(
                [f"old mode {0o100000 | before_mode:o}\n", f"new mode {0o100000 | after_mode:o}\n"]
            )
        lines.extend(
            unified_text_lines(
                *texts,
                "/dev/null" if before is None else a,
                "/dev/null" if after is None else b,
            )
        )
        if len(lines) == 1:
            continue
        part = "".join(lines)
        used += len(part.encode("utf-8"))
        if used > PATCH_BUDGET:
            fail("完整补丁超过 1 MiB，请拆分选择；未导出截断补丁", ApplicationErrorCode.INVALID)
        parts.append(part)
    patch = "".join(parts)
    return {
        "patch": patch,
        "versions": versions,
        "patch_digest": sha256_digest(patch.encode("utf-8")),
        "historical": True,
        "complete": True,
        "message": "已审阅历史 A → B；未包含当前 Git 差异，不代表当前工作区或测试通过。",
    }


def git_view(files, *, staged):
    try:
        git = GitInspectionService(files)
        result = {
            "status": git.status().model_dump(mode="json"),
            "diff": git.diff(staged=staged).model_dump(mode="json"),
        }
        refuse_secret_material(
            canonical_json_bytes(result), label="Git review", profile="workflow_value_sensitive"
        )
        return result
    except GitServiceError as exc:
        fail(exc.message, ApplicationErrorCode.UNAVAILABLE)
    except ValueError:
        fail("Git 差异包含受保护内容，无法展示", ApplicationErrorCode.UNAVAILABLE)
