"""Single source of truth for interactive slash commands, help, and input classification."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

CommandCategory = Literal["session", "task", "project", "recovery", "attach", "retired"]
CommandSurface = Literal["repl", "attach"]

HELP_CATEGORY_ORDER: tuple[tuple[CommandCategory, str], ...] = (
    ("session", "会话"),
    ("task", "任务"),
    ("project", "项目"),
    ("recovery", "恢复"),
)

RUNTIME_CONTROL_KEYS_HINT = (
    "运行控制：运行中 Ctrl+C 取消当前任务，Enter 发送纠偏，Alt+Enter（ESC+Enter）排队追加；"
    "空闲输入 Ctrl+C 清空当前输入，Ctrl+D 或 /exit 退出并保留已持久化历史；"
    "审批确认中 y 允许，Enter 默认拒绝并继续，Ctrl+C 拒绝并中断当前回合。"
)

_TOP_LEVEL_HELP_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "状态与会话",
        (
            ("/status", "查看工作区、会话、任务与运行状态"),
            ("/compact", "压缩空闲会话上下文"),
            ("/new", "开启新会话（保留已保存历史）"),
            ("/exit", "退出终端（保留已保存历史）"),
        ),
    ),
    (
        "任务推进",
        (
            ("/task", "查看或操作当前前台任务"),
            ("/accept", "验收当前前台任务结果"),
        ),
    ),
    (
        "工作区与恢复",
        (
            ("/workspace", "查看或设置工作空间 Profile"),
            ("/preferences", "管理全局或工作空间偏好"),
            ("/recovery", "查看恢复报告并确认恢复"),
        ),
    ),
)


@dataclass(frozen=True)
class CommandSpec:
    name: str
    category: CommandCategory
    syntax: str
    scope: str
    summary: str
    surfaces: frozenset[CommandSurface]
    aliases: tuple[str, ...] = ()
    attach_syntax: str | None = None
    attach_scope: str | None = None
    attach_summary: str | None = None


COMMAND_CATALOG: tuple[CommandSpec, ...] = (
    CommandSpec(
        name="/help",
        category="session",
        syntax="/help [all|<命令>]",
        scope="当前终端模式",
        summary="查看常用命令（/help）、全部命令（/help all）或单条命令用法（/help <命令>）",
        surfaces=frozenset({"repl", "attach"}),
        attach_scope="当前 attach 客户端",
        attach_summary="查看短帮助（/help）、完整参数与作用域（/help all）或单条用法（/help <命令>）",
    ),
    CommandSpec(
        name="/status",
        category="session",
        syntax="/status",
        scope="当前工作区与前台 Session",
        summary="显示工作区、会话短号、保存与恢复、任务短号、权限预设与运行状态",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/compact",
        category="session",
        syntax="/compact [说明]",
        scope="当前空闲 Session 上下文（说明最多 512 字符）",
        summary="手动压缩已完成的上下文并保留程序证据",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/new",
        category="session",
        syntax="/new",
        scope="当前前台 Session",
        summary="切换到新的独立会话，保留已持久化历史",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/exit",
        category="session",
        syntax="/exit",
        scope="当前终端会话",
        summary="退出 REPL 并保留已持久化历史",
        surfaces=frozenset({"repl", "attach"}),
        attach_scope="当前 attach 客户端",
        attach_summary="断开 attach 客户端连接（Core 继续运行）",
    ),
    CommandSpec(
        name="/task",
        category="task",
        syntax="/task [show|new|accept|cancel|abandon|resume|retry]",
        scope="当前前台 TaskRun",
        summary="查看或操作当前前台任务（仅作用于前台任务）",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/accept",
        category="task",
        syntax="/accept",
        scope="当前前台 TaskRun（等价于 /task accept）",
        summary="验收当前前台任务结果",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/workspace",
        category="project",
        syntax="/workspace [show|edit <field> <value>|reset]",
        scope="当前 Workspace Profile",
        summary="查看、编辑或重置工作空间 Profile",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/preferences",
        category="project",
        aliases=("/preference",),
        syntax=(
            "/preferences [list [scope]|show <scope> <id>|add <scope> <statement>|"
            "replace <scope> <id> <statement>|remove|enable|disable <scope> <id>]"
        ),
        scope="global / workspace Preferences",
        summary="查看或管理不同作用域的原子偏好规则",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/learn",
        category="project",
        syntax=(
            "/learn [status|mode|review|retry|inbox|show|accept|edit|reject|"
            "reviews|promotions|undo]"
        ),
        scope="当前 Workspace Learning Inbox 与候选晋升",
        summary="管理 Learning 策略、审查与候选决策",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/memory",
        category="project",
        syntax=(
            "/memory [list [--type knowledge]|selection [show <id>]|"
            "show|disable|enable|dispute|delete]"
        ),
        scope="当前 Workspace Project Knowledge 与 Memory Selection",
        summary="查看或管理项目知识与记忆选择记录",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/grant",
        category="project",
        syntax="/grant",
        scope="仅下一次前台 AgentRun（需 full-access-manual）",
        summary="为下次前台运行申请未受操作系统隔离的 Host 权限",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/computer",
        category="project",
        syntax="/computer [select|status|clear]",
        scope="仅下一次前台 AgentRun 本地窗口",
        summary="选择、查看或清除下次运行的桌面受控窗口",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/recovery",
        category="recovery",
        syntax="/recovery [show|ack <item_id>|abort [item_id]|quarantine|resume]",
        scope="当前 Session 未闭合 Recovery 报告",
        summary="查看恢复报告并确认恢复决策",
        surfaces=frozenset({"repl"}),
    ),
    CommandSpec(
        name="/stop",
        category="attach",
        syntax="/stop [RUN_ID ROW_VERSION]",
        scope="附接会话的活动普通运行或指定工作流",
        summary="停止活动的普通运行，或按运行 ID 与行版本停止工作流",
        surfaces=frozenset({"attach"}),
    ),
    CommandSpec(
        name="/receipt",
        category="attach",
        syntax="/receipt <CLIENT_MESSAGE_ID>",
        scope="附接会话交互回执",
        summary="核对指定消息的回执状态（如 queued/settled，不取回复正文）",
        surfaces=frozenset({"attach"}),
    ),
    CommandSpec(
        name="/reply",
        category="attach",
        syntax="/reply <CLIENT_MESSAGE_ID>",
        scope="附接会话历史回复",
        summary="获取指定消息对应回合的完整回复正文（不重发消息）",
        surfaces=frozenset({"attach"}),
    ),
    CommandSpec(
        name="/workflow-operations",
        category="attach",
        syntax="/workflow-operations",
        scope="附接会话工作流提议",
        summary="列出待审批的工作流操作提议",
        surfaces=frozenset({"attach"}),
    ),
    CommandSpec(
        name="/workflow-details",
        category="attach",
        syntax="/workflow-details <OPERATION_ID>",
        scope="指定工作流操作提议",
        summary="查看工作流操作提议的完整预览",
        surfaces=frozenset({"attach"}),
    ),
    CommandSpec(
        name="/workflow-confirm",
        category="attach",
        syntax="/workflow-confirm <OPERATION_ID> <REVISION>",
        scope="指定工作流操作与修订",
        summary="确认并执行待审批的工作流操作",
        surfaces=frozenset({"attach"}),
    ),
    CommandSpec(
        name="/workflow-reject",
        category="attach",
        syntax="/workflow-reject <OPERATION_ID> <REVISION>",
        scope="指定工作流操作与修订",
        summary="拒绝待审批的工作流操作",
        surfaces=frozenset({"attach"}),
    ),
    CommandSpec(
        name="/config",
        category="retired",
        syntax="/config",
        scope="已退役命令",
        summary="已退役，请改用 /preferences 或 /workspace",
        surfaces=frozenset(),
    ),
)

REPL_COMMANDS: tuple[CommandSpec, ...] = tuple(
    spec for spec in COMMAND_CATALOG if "repl" in spec.surfaces
)
ATTACH_COMMANDS: tuple[CommandSpec, ...] = tuple(
    spec for spec in COMMAND_CATALOG if "attach" in spec.surfaces
)


def _index_for_surface(surface: CommandSurface | None) -> dict[str, CommandSpec]:
    mapping: dict[str, CommandSpec] = {}
    for spec in COMMAND_CATALOG:
        if surface is not None and surface not in spec.surfaces and spec.category != "retired":
            continue
        if surface == "attach" and "attach" not in spec.surfaces:
            continue
        for token in (spec.name, *spec.aliases):
            mapping[token.casefold()] = spec
    return mapping


_REPL_INDEX: dict[str, CommandSpec] = {
    token.casefold(): spec
    for spec in COMMAND_CATALOG
    if "repl" in spec.surfaces or spec.category == "retired"
    for token in (spec.name, *spec.aliases)
}
_ATTACH_INDEX: dict[str, CommandSpec] = _index_for_surface("attach")
RESERVED_SLASH_COMMANDS: frozenset[str] = frozenset(
    token.casefold() for spec in COMMAND_CATALOG for token in (spec.name, *spec.aliases)
)


def resolve_repl_command(token: str) -> CommandSpec | None:
    return _REPL_INDEX.get(token.casefold())


def resolve_attach_command(token: str) -> CommandSpec | None:
    return _ATTACH_INDEX.get(token.casefold())


def short_id(value: str | None) -> str:
    """Return a stable short identifier for terminal displays without hiding the prefix."""
    if not value:
        return "无"
    prefix, sep, tail = value.partition("_")
    if not sep or len(tail) <= 8:
        return value
    return f"{prefix}_{tail[:8]}"


def is_clear_slash_path(text: str) -> bool:
    """True only when a leading-slash token contains a nested '/' and is not a reserved command."""
    normalized = text.strip()
    if not normalized.startswith("/"):
        return False
    first_token = normalized.split(None, 1)[0]
    if first_token.casefold() in RESERVED_SLASH_COMMANDS:
        return False
    head, sep, _tail = first_token[1:].partition("/")
    return bool(head and sep)


def validate_headless_prompt(prompt: str) -> str | None:
    """Validate one headless `morrow run` prompt using a normalized copy only.

    Returns an error message when the prompt must be rejected before session assembly,
    or None when the original prompt may proceed as ordinary model input.
    """
    normalized = prompt.strip()
    if not normalized:
        return "headless run requires an explicit prompt"
    if not normalized.startswith("/"):
        return None
    first_token = normalized.split(None, 1)[0]
    if first_token.casefold() in RESERVED_SLASH_COMMANDS:
        return (
            f"headless run does not execute local command {first_token}; "
            "use interactive `morrow` for terminal commands or invoke the explicit CLI "
            "subcommand (such as `morrow task` or `morrow attach`)."
        )
    if is_clear_slash_path(normalized):
        return None
    return (
        "headless run cannot distinguish a single-segment leading '/' input from a custom "
        "command; rewrite it as an explanatory sentence without leading '/' or provide a nested path."
    )


def classify_runtime_slash_input(
    text: str,
) -> tuple[Literal["ordinary", "control_command", "ambiguous_slash"], str | None]:
    """Classify runtime prompt input so control commands never auto-send to the model."""
    normalized = text.strip()
    if not normalized.startswith("/"):
        return "ordinary", None
    first_token = normalized.split(None, 1)[0]
    if first_token.casefold() in RESERVED_SLASH_COMMANDS:
        return "control_command", first_token
    if is_clear_slash_path(normalized):
        return "ordinary", None
    return "ambiguous_slash", first_token


def format_repl_full_help() -> list[str]:
    """Format full REPL help with syntax, aliases, scope, and runtime key controls."""
    lines = [
        "停止与按键（运行中优先）：",
        "  运行中：Ctrl+C 取消任务 · Enter 纠偏 · Alt+Enter 追加",
        "  空闲时：Enter 发送 · Ctrl+C 清空当前行 · Ctrl+D 或 /exit 退出",
        "  审批中：y 允许 · Enter 拒绝并继续 · Ctrl+C 拒绝并中断回合",
        "完整命令列表（按作用范围分组）：",
    ]
    for category, label in HELP_CATEGORY_ORDER:
        items = [spec for spec in REPL_COMMANDS if spec.category == category]
        if not items:
            continue
        lines.append(f"[{label}]")
        for spec in items:
            alias_note = f"（别名：{'、'.join(spec.aliases)}）" if spec.aliases else ""
            lines.append(f"  {spec.syntax}{alias_note}")
            lines.append(f"    {spec.summary}（作用范围：{spec.scope}）")
    lines.append(RUNTIME_CONTROL_KEYS_HINT)
    return lines


def format_repl_command_help(token: str) -> list[str]:
    """Format detailed help for a single REPL command (with or without leading slash)."""
    normalized = token if token.startswith("/") else f"/{token}"
    spec = resolve_repl_command(normalized)
    if spec is None:
        attach_spec = resolve_attach_command(normalized)
        if attach_spec is not None:
            return [f"{attach_spec.name} 仅用于 attach 模式；本地运行中请按 Ctrl+C 取消当前任务。"]
        return [f"未找到命令：{token}；输入 /help 查看常用命令，或 /help all 查看完整列表。"]
    if spec.category == "retired":
        return [f"{spec.name} 已退役：{spec.summary}"]
    alias_note = f"（别名：{'、'.join(spec.aliases)}）" if spec.aliases else ""
    return [
        f"命令：{spec.name}{alias_note}",
        f"用法：{spec.syntax}",
        f"说明：{spec.summary}",
        f"作用范围：{spec.scope}",
    ]


def format_repl_help(topic: str | None = None) -> list[str]:
    """Format concise task-oriented REPL help, full help (`all`), or per-command help."""
    if topic is not None:
        cleaned = topic.strip()
        if cleaned:
            if cleaned.casefold() in {"all", "full", "--all"}:
                return format_repl_full_help()
            return format_repl_command_help(cleaned)
    lines = [
        "停止与按键（运行中优先）：",
        "  运行中：Ctrl+C 取消任务 · Enter 纠偏 · Alt+Enter 追加",
        "  空闲时：Enter 发送 · Ctrl+C 清空当前行 · Ctrl+D 或 /exit 退出",
        "  审批中：y 允许 · Enter 拒绝并继续 · Ctrl+C 拒绝并中断回合",
        "常用命令（按任务）：",
    ]
    for label, entries in _TOP_LEVEL_HELP_GROUPS:
        lines.append(f"[{label}]")
        for command, summary in entries:
            lines.append(f"  {command:<12} {summary}")
    lines.append("完整命令（含 /learn、/memory、/grant、/computer）与语法：/help all")
    lines.append("单条命令用法与作用范围查询：/help <命令>（如 /help /task）")
    return lines


def format_attach_full_help() -> list[str]:
    """Format full attach help with exact syntax, scope, and client control rules."""
    lines = ["attach 模式完整命令（仅附接端支持子集，作用于当前附接会话）："]
    for spec in ATTACH_COMMANDS:
        syntax = spec.attach_syntax or spec.syntax
        scope = spec.attach_scope or spec.scope
        summary = spec.attach_summary or spec.summary
        alias_note = f"（别名：{'、'.join(spec.aliases)}）" if spec.aliases else ""
        lines.append(f"  {syntax}{alias_note}")
        lines.append(f"    {summary}")
        lines.append(f"    作用范围：{scope}")
    lines.append("attach 控制：/exit 或 Ctrl+C 仅断开客户端（不停止 Core）；停止当前运行用 /stop。")
    return lines


def format_attach_command_help(token: str) -> list[str]:
    """Format detailed help for a single attach command (with or without leading slash)."""
    normalized = token if token.startswith("/") else f"/{token}"
    spec = resolve_attach_command(normalized)
    if spec is None:
        repl_spec = resolve_repl_command(normalized)
        if repl_spec is not None:
            if repl_spec.category == "retired":
                return [f"{repl_spec.name} 已退役，且 attach 模式不支持：{repl_spec.summary}"]
            return [
                f"{repl_spec.name} 仅用于本地 REPL 模式，attach 客户端不支持；"
                "输入 /help 查看可用命令。"
            ]
        return [f"未找到命令：{token}；输入 /help 查看可用命令，或 /help all 查看完整列表。"]
    syntax = spec.attach_syntax or spec.syntax
    scope = spec.attach_scope or spec.scope
    summary = spec.attach_summary or spec.summary
    alias_note = f"（别名：{'、'.join(spec.aliases)}）" if spec.aliases else ""
    return [
        f"命令：{spec.name}{alias_note}",
        f"用法：{syntax}",
        f"说明：{summary}",
        f"作用范围：{scope}",
    ]


def format_attach_help(topic: str | None = None) -> list[str]:
    """Format concise attach help, full help (`all`), or per-command attach help."""
    if topic is not None:
        cleaned = topic.strip()
        if cleaned:
            if cleaned.casefold() in {"all", "full", "--all"}:
                return format_attach_full_help()
            return format_attach_command_help(cleaned)
    return [
        "attach 模式可用命令（仅附接端支持子集，作用于当前附接会话）：",
        "[运行与断开]",
        "  /stop                停止当前会话活动运行，或按 ID 与版本停工作流",
        "  /exit                仅断开本客户端连接（不停止 Core）",
        "[回执与回复]",
        "  /receipt <ID>        核对消息回执状态（不取回复正文）",
        "  /reply <ID>          获取消息对应回合回复正文（不重发）",
        "[工作流审批]",
        "  /workflow-operations 列出待审批工作流操作提议",
        "  /workflow-details    查看工作流操作提议完整预览",
        "  /workflow-confirm    确认并执行待审批工作流操作",
        "  /workflow-reject     拒绝待审批工作流操作",
        "attach 控制：/exit 或 Ctrl+C 仅断开客户端（不停止 Core）；停止当前运行用 /stop。",
        "完整参数与作用域：/help all；单条用法与作用域：/help <命令>",
    ]


__all__ = [
    "ATTACH_COMMANDS",
    "COMMAND_CATALOG",
    "HELP_CATEGORY_ORDER",
    "REPL_COMMANDS",
    "RESERVED_SLASH_COMMANDS",
    "RUNTIME_CONTROL_KEYS_HINT",
    "CommandCategory",
    "CommandSpec",
    "CommandSurface",
    "classify_runtime_slash_input",
    "format_attach_command_help",
    "format_attach_full_help",
    "format_attach_help",
    "format_repl_command_help",
    "format_repl_full_help",
    "format_repl_help",
    "is_clear_slash_path",
    "resolve_attach_command",
    "resolve_repl_command",
    "short_id",
    "validate_headless_prompt",
]
