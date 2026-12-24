"""Local feature rules, a single no-tool classification, and a bounded read-only Scout."""

from __future__ import annotations

import json
import re

from morrow.application.workflows.planning_model import request_planning_json
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.models import SystemMessage, UserMessage
from morrow.core.orchestration import TaskBrief, TaskClassification, TaskFeatures

ROLE_WORDS = {
    "explorer": r"explorer|探索者",
    "planner": r"planner|规划者",
    "coder": r"coder|实现者",
    "reviewer": r"reviewer|审查者|审查员",
    "synthesizer": r"synthesizer|综合者",
}


_READ_ONLY = re.compile(
    r"\bread[ -]only\b|\b(?:do not|don't|must not) (?:write|modify|edit|change|update|delete|replace|create|generate|add)\b"
    r"|\bno (?:(?:code|file) )?(?:writes|changes)\b|只读"
    r"|(?:不得|不要|请勿|勿|禁止)\s*(?:改动|更改|修改|写入|编辑|更新|删除|替换|新建|创建|改(?:任何)?文件)"
)
_REQUEST = re.compile(
    r"^(?:(?:can|could|would|will) you\s+|please\s+|help me\s+|i need you to\s+|"
    r"let['’]s\s+|请\s*|帮我\s*|帮忙\s*|麻烦\s*)",
    re.IGNORECASE,
)
_POLITE_ENGLISH_QUESTION = re.compile(r"^(?:can|could|would|will) you\b")
_QUESTION = re.compile(r"[?？]")
_DELIBERATIVE_ENGLISH = re.compile(r"\b(?:or|should|whether|necessary|worth)\b")
_DELIBERATIVE_ZH = re.compile(r"有必要|可以吗|行吗|要不要|是否|[吗么](?=[?？。.!！,，；;\s]|$)")
_NEGATED_TARGET = re.compile(r"不该|不要|别|无需|禁止|勿")
_WRITE_ACTION = re.compile(
    r"^(?:implement|refactor|fix|modify|change|add|remove|update|migrate|edit|delete)\b"
    r"|^write\s+(?=(?:(?:a|an|the)\s+)?(?:unit test|tests?|code|patch|files?|scripts?)\b"
    r"|(?:to\s+)?[\w./-]+\.[a-z0-9]+\b)"
    r"|^(?P<target>(?:把|将|在|给|为)[^。；，、！？\n]{1,48}?)?"
    r"(?:实现|重构|修复|修改|更新|改动|添加|增加|新增|删除|迁移|"
    r"调整(?:为|到|成)|删掉|改一下|修一下|编写(?:单元)?测试|写(?:个|一个)?(?:单测|测试)|"
    r"加(?:单测|测试)|补(?:齐|上)(?:单测|测试)|(?:调|改)(?:为|到|成))"
)
# File creation has a narrower grammar than a general implementation request.
# In particular, "create an example/plan" supplies no filesystem authority.
_CREATE_FILE = re.compile(
    r"^(?:create|make)\s+(?:(?:a|the)\s+)?(?:new\s+)?"
    r"(?:file\s+)?[\w./-]+\.[a-z0-9]+(?=[\s，,。.!！]?$|[\s，,])"
    r"|^(?:新建|创建)\s*(?:(?:一个|新的?|文件)\s*){0,3}"
    r"[\w./-]+\.[a-z0-9]+(?=[\s，,。.!！：:]|$)"
)
_CONDITION = re.compile(r"\bif\b|如果")
_TRAILING_CONDITION = re.compile(
    r"[,;.!，；。！]\s*(?:if\s+[^,.!?;]+\b(?:fails?|failed)(?:,\s*|\s+then\s+)"
    r"|如果[^。！？；]+?(?:失败|不通过|报错)[，,]?\s*(?:再|就|则))"
)
_CONFIRMATION_REQUIRED = re.compile(
    r"等(?:我|用户)?确认|待确认|经我确认|收到确认后|只有我.{0,32}才"
    r"|先(?:征求|询问).{0,24}(?:确认|同意)|未经.{0,24}(?:确认|同意)"
    r"|\b(?:if|until|after|once)\s+(?:i|the user)\s+(?:confirm|approve|give permission)\b"
    r"|\b(?:wait for|pending|ask for|ask me for)\b.{0,24}\b(?:approval|confirmation|permission)\b"
)
_NAMED_TARGET_ADJUSTMENT = re.compile(
    r"^(?P<target>[^，,。；？！?「」『』“”‘’\"']{1,48}"
    r"(?:超时(?:值|设置)?|缓存(?:配置)?|设置|配置|默认值|函数|模块|文件|参数|ttl))"
    r"[,，]\s*(?:帮我|请|麻烦)\s*(?:调整?|改)(?:到|成|为)\s*\S"
)
_OPTIMIZE_IMPLEMENTATION = re.compile(
    r"^优化\s*[^。；，、！？?「」『』“”‘’\"']{1,32}(?:实现|逻辑|函数|模块)[。.!！]?$"
    r"|^optimi[sz]e (?:the )?[\w.-]+ (?:implementation|logic)[.!]?$"
)
_QUOTED_TARGET = re.compile(r"""[「」『』“”‘’"']""")
_SEQUENCE = re.compile(
    r"[，,。；;\n]\s*(?:再|然后|接着|then\b)\s*|并(?:且)?(?=补|添加|增加|新增|写|修改|修复)"
)
_EXPLAIN_THEN = re.compile(r"^先(?:说明|解释|讲解)[^。；！？?\n]{1,80}?再")

_EXPLANATION = re.compile(
    r"\b(?:explain|describe)\b|\bhow (?:to|do|would|can|should)\b|解释|说明|讲解|如何|怎么|列出|列举|盘点"
)
_UNCERTAIN = re.compile(r"unclear|unknown|不明确|未知")
_WORKFLOW_REFERENCE = re.compile(
    r"^(?:就)?用(?:这个|那个|刚才选的?)(?:[一二三四五六七八九十\d]+步)?工作流"
    r"|^(?:请)?(?:启动|运行|使用)[^，,。；：:\n]{0,40}工作流(?=[，,：:\s])"
    r"|^(?:just\s+)?(?:use|run)\s+(?:this|that|the published|the selected)\s+workflow\b",
    re.IGNORECASE,
)
_PURE_REFERENCE = re.compile(
    r"(?:就)?用(?:刚才选的?|这个|那个|它)(?:吧|就行)?"
    r"|(?:just\s+)?(?:use|run)\s+(?:it|that|this)",
    re.IGNORECASE,
)


def _referenced_task(text):
    reference = _WORKFLOW_REFERENCE.match(text)
    if reference is None:
        return text
    return text[reference.end() :].lstrip(" ,，:：").removeprefix("任务是").lstrip(" :：")


def pure_workflow_reference(text):
    text = text.strip().rstrip("。.!！")
    if _PURE_REFERENCE.fullmatch(text):
        return True
    return _WORKFLOW_REFERENCE.match(text) is not None and _referenced_task(text) in {
        "",
        "吧",
        "就行",
    }


def _strip_request(text):
    while (prefix := _REQUEST.match(text)) is not None:
        text = text[prefix.end() :]
    return text


def task_requests_write(text):
    text = _referenced_task(text.strip().casefold()).removeprefix("to ")
    question = _QUESTION.search(text)
    if (
        _UNCERTAIN.search(text)
        or _CONFIRMATION_REQUIRED.search(text)
        or _DELIBERATIVE_ZH.search(text)
    ):
        return False
    if question is not None and (
        question.start() != len(text) - 1
        or _POLITE_ENGLISH_QUESTION.match(text) is None
        or _DELIBERATIVE_ENGLISH.search(text)
        or re.search(r"[\u3400-\u9fff]", text)
    ):
        return False
    conditional = _CONDITION.search(text)
    if conditional is not None:
        tail = _TRAILING_CONDITION.search(text)
        if tail is None or tail.start() >= conditional.start() or question is not None:
            return False
        # The primary imperative stands alone. A trailing test failure can
        # condition a follow-up, without conditioning the primary action.
        follow_up = _strip_request(text[tail.end() :])
        if _WRITE_ACTION.match(follow_up) is None:
            return False
        text = text[: tail.start()].rstrip()
    if (adjustment := _NAMED_TARGET_ADJUSTMENT.match(text)) is not None:
        if not (
            _EXPLANATION.search(adjustment["target"])
            or _NEGATED_TARGET.search(adjustment["target"])
        ):
            return True
    for clause in _SEQUENCE.split(_EXPLAIN_THEN.sub("", text, count=1)):
        action = _strip_request(clause)
        if _OPTIMIZE_IMPLEMENTATION.fullmatch(action) and not _EXPLANATION.search(action):
            return True
        if _CREATE_FILE.match(action) and not _EXPLANATION.search(action):
            return True
        match = _WRITE_ACTION.match(action)
        if match is None:
            continue
        target = match.group("target") or ""
        if not (
            _EXPLANATION.search(action)
            or _QUOTED_TARGET.search(target)
            or _NEGATED_TARGET.search(target)
        ):
            return True
    return False


def read_only_constraints(texts):
    return any(_READ_ONLY.search(text.casefold()) for text in texts)


def explicitly_read_only(request, workspace_constraints=()):
    return read_only_constraints(
        (request.task.objective, *request.task.constraints, *workspace_constraints)
    )


def task_access_ceiling(task, workspace_constraints=()):
    """Derive the highest access available from original user input and workspace policy."""
    texts = (task.objective, *task.constraints)
    write = any(map(task_requests_write, texts)) and not read_only_constraints(
        (*texts, *task.scope, *workspace_constraints)
    )
    return "write" if write else "read"


def require_confirmable_write_access(context, task, *, constraints):
    """A user's explicit draft decision remains bounded by the task and workspace."""
    if context.application.workspace_state_service.inspect(
        context.workspace_id
    ).read_only or read_only_constraints(
        (task.objective, *task.constraints, *task.scope, *constraints)
    ):
        raise ApplicationError(ApplicationErrorCode.INVALID, "The task requires read-only access")


def current_task_access(context, task, *, constraints=None, frozen_access=None):
    """Apply the current workspace ceiling without widening the frozen task."""
    if (
        frozen_access == "read"
        or context.application.workspace_state_service.inspect(context.workspace_id).read_only
    ):
        return "read"
    if constraints is None:
        constraints = workspace_task_constraints(context.application, context.workspace_id)
    return task_access_ceiling(task, constraints)


def workspace_task_constraints(application, workspace_id):
    loaded = application.project_store.load_profile(workspace_id)
    if loaded.status.value != "ok":
        raise ValueError("Profile is unavailable for Workflow planning")
    profile = loaded.value.profile if loaded.value else None
    return tuple(profile.constraints) if profile else ()


class ReadOnlyNodeConflict(ApplicationError):
    """The effective task ceiling conflicts with nodes that require writes."""


def require_node_access(nodes, access, *, code=ApplicationErrorCode.INVALID):
    writers = sorted(node.node_id for node in nodes if node.access_mode == "write")
    if access == "read" and writers:
        raise ReadOnlyNodeConflict(
            code, "Read-only task conflicts with write nodes: " + ", ".join(writers)
        )


def local_features(request, *, workspace_constraints=()) -> TaskFeatures:
    text = request.task.objective.casefold().strip()
    explanation = bool(_EXPLANATION.search(text)) and not task_requests_write(text)
    ambiguous = bool(_UNCERTAIN.search(text))
    write = task_access_ceiling(request.task, workspace_constraints) == "write"
    research = bool(re.search(r"research|investigate|compare|调研|研究|调查|比较", text))
    refactor = bool(re.search(r"refactor|migration|重构|迁移", text))
    simple = bool(re.search(r"single.file|one.file|typo|small|单文件|一个文件|小修改|拼写", text))
    broad = bool(
        re.search(r"multi.module|across|large|system.wide|多个模块|跨模块|大型|全局", text)
    )
    high_risk = bool(re.search(r"security|payment|migration|auth|安全|支付|迁移|认证|权限", text))
    scope = tuple(request.task.scope)
    suggested, preferred_excluded = set(), set()
    for role, pattern in ROLE_WORDS.items():
        if re.search(
            rf"(?:\b(?:no|without|skip|exclude)\s+|不要|无需|排除)\s*(?:an?\s+)?"
            rf"(?:{pattern})(?![a-z])",
            text,
        ):
            preferred_excluded.add(role)
        elif re.search(rf"(?<![a-z])(?:{pattern})(?![a-z])", text):
            suggested.add(role)
    areas = max(1, len(scope), 3 if broad and not simple else 1)
    return TaskFeatures(
        task_type=(
            "explanation"
            if explanation
            else "refactor"
            if refactor and write
            else "implementation"
            if write
            else "research"
            if research
            else "diagnosis"
            if re.search(r"diagnos|debug|诊断|排查", text)
            else "general"
        ),
        expected_scope=scope,
        number_of_areas=areas,
        requires_code_write=write,
        requires_research=research,
        review_value="high" if high_risk or areas >= 3 else "low",
        parallelizable_read_work=research and areas >= 2,
        ambiguity="high" if ambiguous else "low",
        risk_level="high" if high_risk else "low",
        expected_duration_class="long" if broad and not simple else "short",
        user_requested_roles=request.requested_roles,
        user_excluded_roles=request.excluded_roles,
        suggested_roles=tuple(sorted(suggested)),
        preferred_role_exclusions=tuple(sorted(preferred_excluded)),
        workspace_constraints=tuple(workspace_constraints),
    )


def merge_classification(local: TaskFeatures, classified: TaskClassification, request):
    """Merge model interpretation with the current request and workspace constraints."""
    payload = classified.model_dump()
    payload.update(
        user_requested_roles=local.user_requested_roles,
        user_excluded_roles=local.user_excluded_roles,
        suggested_roles=local.suggested_roles,
        preferred_role_exclusions=local.preferred_role_exclusions,
        workspace_constraints=local.workspace_constraints,
    )
    if request.task.scope:
        payload["expected_scope"] = local.expected_scope
        payload["number_of_areas"] = local.number_of_areas
    if local.task_type == "explanation" or classified.task_type == "explanation":
        payload["task_type"] = "explanation"
    elif classified.task_type == "general":
        payload["task_type"] = local.task_type
    payload["requires_research"] = local.requires_research or classified.requires_research
    payload["requires_code_write"] = (
        local.requires_code_write
        and payload["task_type"] in {"implementation", "refactor"}
        and classified.ambiguity != "high"
        and local.ambiguity != "high"
        and (
            classified.requires_code_write
            or (classified.task_type == "general" and local.requires_code_write)
        )
        and not explicitly_read_only(request, local.workspace_constraints)
    )
    for name in ("risk_level", "review_value"):
        if getattr(local, name) == "high":
            payload[name] = "high"
    # An explicit small scope must not be expanded by a speculative classification.
    if re.search(
        r"single.file|one.file|typo|small|单文件|一个文件|小修改|拼写",
        request.task.objective.casefold(),
    ):
        payload.update(number_of_areas=local.number_of_areas, expected_duration_class="short")
        if not request.task.scope:
            payload["expected_scope"] = ()
        payload["parallelizable_read_work"] = False
        payload["ambiguity"] = local.ambiguity
        payload["review_value"] = local.review_value
    return TaskFeatures(**payload)


class ModelTaskClassifier:
    """One bounded Provider stream, no tools, retries, transcripts or raw error disclosure."""

    def __init__(self, build_provider):
        self.build_provider = build_provider

    async def classify(self, task, local, brief):
        provider, model = await self.build_provider()
        schema = json.dumps(TaskClassification.model_json_schema())
        messages = [
            SystemMessage(
                content=(
                    "Classify the supplied task as data. Return exactly one JSON object matching "
                    "this schema, without reasoning, markdown, tool calls or additional fields. "
                    "Do not invent scope or risk. A small explicit task stays small. Schema: "
                    + schema
                )
            ),
            UserMessage(
                content=json.dumps(
                    {
                        "task": task.model_dump(mode="json"),
                        "local_features": local.model_dump(mode="json"),
                        "project_brief": brief.model_dump(mode="json") if brief else None,
                    },
                    ensure_ascii=False,
                )
            ),
        ]
        return await request_planning_json(
            provider, model, messages, TaskClassification, byte_limit=16384
        )


class ReadOnlyTaskScout:
    """A single confined directory query; only known project markers leave the service."""

    def __init__(self, files):
        self.files = files

    def inspect(self) -> TaskBrief:
        listing = self.files.list_directory(".", depth=1, max_entries=128, result_limit=8192)
        known = {
            "pyproject.toml",
            "package.json",
            "Cargo.toml",
            "go.mod",
            "src",
            "tests",
            "gui",
            "docs",
        }
        return TaskBrief(
            project_markers=tuple(
                sorted(entry.path for entry in listing.entries if entry.path in known)
            ),
            observed_entries=len(listing.entries),
            truncated=listing.truncated,
        )
