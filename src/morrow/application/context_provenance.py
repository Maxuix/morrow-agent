"""Shared read-only request inspection and current rule previews."""

from __future__ import annotations

import unicodedata
from pathlib import Path

from morrow.adapters.local.filesystem import FileSystemAdapter, FileSystemReadError
from morrow.application.project_instructions import ProjectInstructionResolver
from morrow.core.context_manifest import RuleManifestSource
from morrow.core.domain import sha256_digest
from morrow.services.files import LocalFileError, WorkspacePathResolver

_GROUPS = (
    ("rules", "规则与提示约束"),
    ("files", "文件与检索"),
    ("knowledge", "知识、Skills 与偏好"),
    ("summary", "摘要与检查点"),
)
_LABELS = {
    "knowledge": "项目知识",
    "skill": "Skill",
    "preference": "偏好",
    "profile": "项目画像",
    "prompt_profile": "提示配置",
    "role": "角色约束",
    "artifact": "Artifact 片段",
    "tool_output": "工具输出",
    "code_query": "代码结构查询",
    "code_symbol": "代码定义签名",
    "code_reference": "引用候选片段",
    "related_test": "关联测试候选",
    "repo_map": "任务局部代码概览",
    "compaction_summary": "模型压缩摘要",
    "compaction_evidence": "程序提取的压缩证据",
    "checkpoint": "上下文检查点",
    "instruction_candidate": "规则候选",
}
_REASONS = {
    "invalid_path": "路径无效",
    "outside_workspace": "目标越出工作区",
    "symlink_not_allowed": "此符号链接不允许访问",
    "protected_resource": "目标属于受保护资源",
    "candidate_unreadable": "候选规则无法读取",
    "candidate_not_regular": "候选规则不是普通文件",
    "candidate_invalid_utf8": "候选规则不是有效 UTF-8",
    "candidate_control_text": "候选规则含不支持的控制字符",
    "candidate_too_large": "候选规则超过单文件预算",
    "source_count_exceeded": "规则来源超过数量上限",
    "total_bytes_exceeded": "规则超过总字节预算",
    "root_rule": "工作区根规则",
    "target_ancestor": "目标路径的祖先规则",
    "candidate_lower_priority": "同目录已有更高优先级规则",
    "structured_read": "结构化文件读取",
    "bounded_grep_match": "实际返回的有界搜索命中",
    "bounded_artifact_read": "实际读取的 Artifact 区间",
    "code_query_ok": "已执行结构查询，结果不保证语义完整",
    "code_query_degraded": "结构查询已降级，可继续使用grep/find/read",
    "code_query_unavailable": "结构查询不可用，可继续使用grep/find/read",
    "structural_candidate": "实际返回的结构候选片段；编辑前需读取源码",
    "semantic_reference": "语言服务器返回并核对当前文件版本的引用；覆盖仍有限",
    "related_test_explicit_mapping": "测试候选：显式项目映射",
    "related_test_import_reference": "测试候选：导入或引用",
    "related_test_naming_convention": "测试候选：路径或命名约定",
    "related_test_lexical_candidate": "测试候选：词法匹配",
    "frozen_knowledge": "准入时冻结的知识修订",
    "frozen_skill": "准入时冻结的 Skill 版本",
    "frozen_preference": "准入时冻结的偏好",
    "frozen_profile": "准入时冻结的项目画像",
    "verified_prompt_profile": "已验证的提示配置",
    "frozen_role": "准入时冻结的角色约束",
    "outside_request": "本请求未纳入",
    "outside_current_request": "原始内容不在本请求中",
    "historical_tool_body_unavailable": "历史工具正文未保存，不能重建为完整原文",
    "file_coverage_unknown_or_no_file_body": "该输出没有可核验的文件原文范围",
    "model_summary_unverified": "模型生成摘要，未作事实验证",
    "application_derived_evidence": "来自原始用户消息、工具记录和请求版本的证据",
    "summary_reference_only_unverified": "仅保留摘要中的文件引用，原文未纳入",
    "existing_checkpoint": "已有持久化上下文检查点",
    "selection_budget_or_eligibility": "选择预算或可用性限制",
}


def _group(kind):
    if kind in {"project_instruction", "instruction_candidate", "prompt_profile", "role"}:
        return "rules"
    if kind in {
        "file_read",
        "grep_snippet",
        "artifact",
        "tool_output",
        "code_query",
        "code_symbol",
        "code_reference",
        "related_test",
        "repo_map",
    }:
        return "files"
    return (
        "summary"
        if kind in {"checkpoint", "compaction_summary", "compaction_evidence"}
        else "knowledge"
    )


class ContextProvenanceQueries:
    def __init__(self, workspace_root=None):
        self.root = Path(workspace_root) if workspace_root is not None else None

    def _views(self, sources):
        cache = {}
        consumed = 0
        try:
            paths = WorkspacePathResolver(self.root) if self.root is not None else None
        except (LocalFileError, OSError, ValueError, RuntimeError):
            paths = None
        views = []
        for value in sources:
            item = dict(value)
            status = "not_applicable"
            path, domain, digest = (
                item.get("path"),
                item.get("hash_domain"),
                item.get("content_sha256"),
            )
            if path is not None and digest is not None:
                status = (
                    "not_recorded"
                    if domain not in {"raw_file", "nfc_utf8"}
                    else "workspace_unavailable"
                )
                if domain in {"raw_file", "nfc_utf8"} and paths is not None:
                    key = (path, domain)
                    if key not in cache:
                        result = "not_checked_budget"
                        if len(cache) < 32:
                            try:
                                resolved = paths.resolve_file(path)
                                size = resolved.target.stat().st_size
                                limit = min(
                                    8 * 1024 * 1024 - consumed,
                                    16384 if domain == "nfc_utf8" else 8 * 1024 * 1024,
                                )
                                if size <= limit:
                                    raw = FileSystemAdapter().read_bytes(
                                        resolved.target, max_bytes=limit
                                    )
                                    consumed += len(raw)
                                    if domain == "nfc_utf8":
                                        raw = unicodedata.normalize(
                                            "NFC", raw.decode("utf-8")
                                        ).encode()
                                    result = sha256_digest(raw)
                            except (
                                FileSystemReadError,
                                LocalFileError,
                                OSError,
                                UnicodeError,
                                ValueError,
                            ):
                                result = "unavailable"
                        cache[key] = result
                    current = cache[key]
                    status = (
                        "matches"
                        if current == digest
                        else "stale"
                        if len(current) == 64
                        else current
                    )
            item["current_status"] = status
            item["body_status"] = (
                "current_matches_recorded_version"
                if status == "matches"
                else "historical_body_unavailable"
            )
            item["label"] = path or _LABELS.get(item["kind"], item["kind"])
            item["reason_label"] = _REASONS.get(item["reason"], item["reason"])
            views.append(item)
        return [
            {
                "key": key,
                "label": label,
                "sources": [item for item in views if _group(item["kind"]) == key],
            }
            for key, label in _GROUPS
        ]

    def inspect(self, request, *, evidence_entries=None, evidence_pages=None):
        if request is None:
            return {"status": "no_requests", "model_request_id": None, "groups": []}
        manifest = request.context_manifest
        result = {
            "status": "not_recorded",
            "model_request_id": request.model_request_id,
            "agent_run_id": request.agent_run_id,
            "attempt_ordinal": request.attempt_ordinal,
            "groups": [],
            "message": "此历史请求未保存来源清单；不从当前磁盘补造历史上下文。",
        }
        if manifest is None:
            return result
        sources = []
        refs = {ref.digest: ref for ref in request.prompt_evidence.project_instruction_sources}
        bindings = {binding.reference_digest: binding for binding in manifest.revision.bindings}
        for source in manifest.sources:
            if isinstance(source, RuleManifestSource):
                ref = refs[source.reference_digest]
                binding = bindings.get(source.reference_digest)
                sources.append(
                    {
                        "kind": "project_instruction",
                        "source_id": ref.path,
                        "path": ref.path,
                        "scope": ref.scope,
                        "state": "included",
                        "extent": "full_file",
                        "reason": binding.reason if binding else "root_rule",
                        "targets": list(binding.targets) if binding else [],
                        "content_sha256": ref.content_sha256,
                        "hash_domain": "nfc_utf8",
                        "byte_count": ref.byte_count,
                        "version": ref.version,
                        "evidence_refs": [ref.digest],
                    }
                )
            else:
                sources.append(source.model_dump(mode="json"))
        result.update(
            status="recorded",
            message=None,
            schema_version=manifest.schema_version,
            context_revision=manifest.revision.number,
            revision_digest=manifest.revision.digest,
            estimated_context_tokens=manifest.estimated_context_tokens,
            estimator=manifest.estimator,
            compaction_boundary=manifest.compaction_boundary,
            coverage=manifest.revision.coverage,
            unknown_access_count=manifest.revision.unknown_access_count,
            omitted_count=manifest.omitted_count,
            groups=self._views(sources),
            conflict_audit="作用域重叠，未进行语义冲突审计。",
        )
        evidence_sources = [
            source
            for source in manifest.sources
            if source.kind == "compaction_evidence" and source.state == "included"
        ]
        if evidence_sources:
            from morrow.application.compaction_evidence import evidence_view

            result["evidence_bundles"] = [
                {
                    "entry_id": source.source_id,
                    "status": "recorded",
                    "value": evidence_view(evidence_entries[source.source_id].evidence, self.root),
                    **(
                        {"history_page": evidence_pages[source.source_id]}
                        if source.source_id in (evidence_pages or {})
                        else {}
                    ),
                }
                if source.source_id in (evidence_entries or {})
                else {
                    "entry_id": source.source_id,
                    "status": "unavailable",
                    "message": "原始压缩证据不可用，不能从模型摘要或当前磁盘补造。",
                }
                for source in evidence_sources
            ]
        return result

    def explain(self, paths=()):
        if self.root is None:
            raise ValueError("workspace is unavailable")
        if len(paths) > 128:
            raise ValueError("too many preview targets")
        selection = ProjectInstructionResolver(self.root).resolve_for_paths(paths)
        sources = [
            {
                "kind": "project_instruction",
                "source_id": ref.path,
                "path": ref.path,
                "scope": ref.scope,
                "state": "discovered",
                "reason": binding.reason,
                "targets": list(binding.targets),
                "content_sha256": ref.content_sha256,
                "hash_domain": "nfc_utf8",
                "byte_count": ref.byte_count,
                "version": ref.version,
            }
            for ref, binding in zip(selection.references, selection.bindings, strict=True)
        ]
        sources.extend(
            {
                "kind": "instruction_candidate",
                "source_id": note.path or note.code,
                "path": note.path,
                "scope": note.scope,
                "state": "omitted" if note.scope_complete else "unavailable",
                "reason": note.code,
            }
            for note in selection.diagnostics
        )
        return {
            "status": "preview",
            "coverage": "complete" if selection.complete else "partial",
            "selection_digest": selection.selection_digest,
            "groups": self._views(sources),
            "diagnostics": [
                note.model_dump(mode="json", exclude_none=True) for note in selection.diagnostics
            ],
            "message": "只读规则预览；不代表任何历史或未来模型请求已经纳入。",
            "conflict_audit": "作用域重叠，未进行语义冲突审计。",
        }
