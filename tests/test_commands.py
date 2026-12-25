"""Regression tests for M02-01 strict command parsing and M02-05 /help & /status."""

from __future__ import annotations

from pathlib import Path

import pytest

from fixtures.credentials import MemoryCredentialStore
from fixtures.testing import FixedIdSource, ScriptedModelProvider, seed_user_turn
from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import OperationalStore
from morrow.application.command_catalog import (
    ATTACH_COMMANDS,
    COMMAND_CATALOG,
    REPL_COMMANDS,
    format_attach_help,
    format_repl_help,
    short_id,
)
from morrow.application.commands import CommandService
from morrow.bootstrap import build_application, build_session_application
from morrow.core.capabilities import (
    PermissionPreset,
    PermissionProfile,
    WorkspaceCapability,
)
from morrow.core.domain import (
    SessionHealth,
    TaskRunStatus,
)
from morrow.core.learning import LearningMode
from morrow.core.models import ModelRef, Profile
from morrow.core.recovery import RecoveryReport, RecoveryReportStatus
from morrow.core.store import StoreOpenMode
from morrow.runtime.session import Session


def _build_real_session(tmp_path: Path, *, answers: list[str] | None = None):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    app = build_application(
        state_root=tmp_path / "state",
        credentials=MemoryCredentialStore(),
        id_source=FixedIdSource(),
    )
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    provider = ScriptedModelProvider(answers or ["task output"])
    products = build_session_application(
        app,
        identity,
        provider=provider,
        model=ModelRef(provider_id="scripted", model_id="test-model"),
    )
    return app, identity, provider, products


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        "/accept task_other",
        "/task accept task_other",
        "/task cancel extra",
        "/task abandon extra",
        "/task resume extra",
        "/task retry extra",
        "/task show extra",
        "/task new extra",
    ],
)
async def test_task_commands_reject_extra_args_before_reading_or_issuing_ids(tmp_path, raw):
    app, identity, provider, products = _build_real_session(tmp_path)
    try:
        await products.orchestrator.dispatch("build feature A")
        task_id = products.persistence.current_task_run_id
        assert task_id is not None
        before_task = products.tasks.get(task_id)
        assert before_task is not None
        assert before_task.status is TaskRunStatus.READY_FOR_ACCEPTANCE
        assert before_task.row_version == 2
        before_outcomes = products.api.list_outcomes(task_id)
        before_reviews = products.api.list_learning_reviews().items

        issued_ids: list[str] = []
        original_new_id = products.commands.id_source.new_id

        def tracking_new_id(prefix: str) -> str:
            value = original_new_id(prefix)
            issued_ids.append(value)
            return value

        products.commands.id_source.new_id = tracking_new_id
        products.commands._current_task = lambda: (_ for _ in ()).throw(
            AssertionError("invalid syntax must not inspect current task")
        )

        result = products.commands.execute(raw)

        assert result.action is None
        assert result.value is None
        assert issued_ids == []
        assert any("此命令仅作用于前台任务，请先用 /task 核对" in line for line in result.lines)
        assert len(provider.stream_calls) == 1
        assert len(provider.complete_calls) == 0

        with OperationalStore(app.data_root.root).open(StoreOpenMode.READ_ONLY) as handle:
            journal = SqliteOperationalJournal(handle)
            reloaded_task = journal.get_task_run(identity.workspace_id, task_id)
            reloaded_session = journal.get_session(
                identity.workspace_id, products.session.session_id
            )
            assert reloaded_task is not None
            assert reloaded_task.row_version == 2
            assert reloaded_task.status is TaskRunStatus.READY_FOR_ACCEPTANCE
            assert reloaded_session.current_task_run_id == task_id
            assert journal.list_task_outcomes(identity.workspace_id, task_id) == before_outcomes
            assert len(journal.list_learning_reviews(identity.workspace_id)) == len(before_reviews)
    finally:
        products.persistence.store_session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cmd", ["/accept", "/task accept"])
async def test_accept_and_alias_show_target_summary_version_and_persist_once(tmp_path, cmd):
    app, identity, _provider, products = _build_real_session(tmp_path)
    try:
        app.project_store.write_profile(identity.workspace_id, Profile(name="demo"))
        products.api.set_learning_mode(
            LearningMode.REVIEW_ONLY,
            expected_row_version=products.api.learning_status().policy.row_version,
            command_id="cmd_lmode",
        )
        await products.orchestrator.dispatch("complete goal")
        task_id = products.persistence.current_task_run_id
        assert task_id is not None
        before = products.tasks.get(task_id)
        assert before is not None and before.row_version == 2

        accept_calls = []
        original_accept = products.api.task_accept

        def spy_accept(*args, **kwargs):
            accept_calls.append((args, kwargs))
            return original_accept(*args, **kwargs)

        products.api.task_accept = spy_accept

        result = products.commands.execute(cmd)

        assert len(accept_calls) == 1
        assert accept_calls[0][0] == (task_id,)
        assert accept_calls[0][1]["expected_row_version"] == 2
        joined = "\n".join(result.lines)
        assert short_id(task_id) in joined
        assert "v2" in joined
        assert "摘要：" in joined
        assert f"TaskRun {task_id}：accepted" in joined
        assert result.value.task.status is TaskRunStatus.ACCEPTED

        with OperationalStore(app.data_root.root).open(StoreOpenMode.READ_ONLY) as handle:
            journal = SqliteOperationalJournal(handle)
            reloaded = journal.get_task_run(identity.workspace_id, task_id)
            assert reloaded is not None
            assert reloaded.status is TaskRunStatus.ACCEPTED
            assert reloaded.row_version == 3
            reloaded_session = journal.get_session(
                identity.workspace_id, products.session.session_id
            )
            assert reloaded_session.current_task_run_id is None
            assert len(journal.list_task_outcomes(identity.workspace_id, task_id)) == 2
            assert journal.count_learning_reviews(identity.workspace_id) == 1
    finally:
        products.persistence.store_session.close()


@pytest.mark.asyncio
async def test_task_commands_refuse_cleanly_without_foreground_task(tmp_path):
    _app, _identity, _provider, products = _build_real_session(tmp_path)
    try:
        issued = []
        orig = products.commands.id_source.new_id
        products.commands.id_source.new_id = lambda prefix: issued.append(prefix) or orig(prefix)
        for cmd in ("/accept", "/task accept", "/task cancel", "/task abandon", "/task resume"):
            res = products.commands.execute(cmd)
            assert res.action is None
            assert res.value is None
            assert res.lines == ["当前没有可操作的前台 TaskRun。"]
        assert issued == []
    finally:
        products.persistence.store_session.close()


@pytest.mark.asyncio
async def test_stale_task_version_and_pinned_abandon_never_retry_against_new_foreground_task(
    tmp_path,
):
    app, identity, _provider, products = _build_real_session(tmp_path)
    try:
        await products.orchestrator.dispatch("first task")
        task_a_id = products.persistence.current_task_run_id
        assert task_a_id is not None
        task_a_v2 = products.tasks.get(task_a_id)
        assert task_a_v2 is not None and task_a_v2.row_version == 2

        # Direct stale conflict: cached current_task is stale (v2) while DB moved to v3 (accepted).
        products.api.task_accept(
            task_a_id, command_id="cmd_external_accept", expected_row_version=2
        )
        stale_accept_calls = []
        original_accept = products.api.task_accept

        def spy_stale_accept(*args, **kwargs):
            stale_accept_calls.append((args, kwargs))
            return original_accept(*args, **kwargs)

        products.api.task_accept = spy_stale_accept
        products.commands._current_task = lambda: task_a_v2
        conflict = products.commands.execute("/accept")
        assert len(stale_accept_calls) == 1
        assert conflict.action is None
        assert "版本已过时" in conflict.lines[0]
        assert "/task" in conflict.lines[0]

        # Pinned abandon preview: create Task B, preview abandon on B v2, then switch foreground
        # to Task C before applying; applying MUST stay pinned to Task B v2 and fail cleanly.
        products.commands._current_task = CommandService._current_task.__get__(products.commands)
        products.commands.execute("/task new")
        task_b_id = products.persistence.current_task_run_id
        assert task_b_id is not None and task_b_id != task_a_id
        preview = products.commands.execute("/task abandon")
        assert preview.action == "task_abandon_preview"
        assert preview.value.task_run_id == task_b_id
        assert preview.value.expected_row_version == 1

        # Create Task C (abandons Task B from v1 -> v2 and makes Task C current).
        products.commands.execute("/task new")
        task_c_id = products.persistence.current_task_run_id
        assert task_c_id is not None and task_c_id != task_b_id

        applied = products.commands.apply_task_command(preview.value)
        assert applied.action is None
        assert "版本已过时" in applied.lines[0]

        with OperationalStore(app.data_root.root).open(StoreOpenMode.READ_ONLY) as handle:
            journal = SqliteOperationalJournal(handle)
            task_c = journal.get_task_run(identity.workspace_id, task_c_id)
            assert task_c is not None
            assert task_c.status is TaskRunStatus.OPEN
            assert task_c.row_version == 1
            reloaded_session = journal.get_session(
                identity.workspace_id, products.session.session_id
            )
            assert reloaded_session.current_task_run_id == task_c_id
    finally:
        products.persistence.store_session.close()


def test_new_and_exit_extra_args_show_usage_without_reset_or_exit(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    session = Session(session_id="ses_keep")
    seed_user_turn(session, "keep this")
    commands = CommandService(
        session=session,
        identity=identity,
        project_store=app.project_store,
    )

    new_res = commands.execute("/new extra")
    exit_res = commands.execute("/exit extra")

    assert new_res.action is None
    assert "用法：/new" in new_res.lines[0]
    assert exit_res.action is None
    assert "用法：/exit" in exit_res.lines[0]
    assert session.session_id == "ses_keep"
    assert session.log.messages_view()[0].content == "keep this"


def test_compact_and_multiword_edit_commands_preserve_free_text_and_limits(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    session = Session(session_id="ses_edit")
    commands = CommandService(
        session=session,
        identity=identity,
        project_store=app.project_store,
    )

    compact_ok = commands.execute("/compact 保留 所有 文件 版本 与 测试 证据")
    assert compact_ok.action == "compact"
    assert compact_ok.value == "保留 所有 文件 版本 与 测试 证据"

    compact_too_long = commands.execute("/compact " + "a" * 513)
    assert compact_too_long.action is None
    assert "512" in compact_too_long.lines[0]


def test_learn_and_memory_reject_unexpected_extra_arguments():
    class FakeApi:
        pass

    commands = CommandService(
        session=Session(session_id="ses_1"),
        identity=type("Id", (), {"display_name": "demo", "path": ".", "workspace_id": "ws_1"})(),
        project_store=None,
        api=FakeApi(),
    )
    assert "用法：/learn status" in commands.execute("/learn status extra").lines[0]
    assert "用法：/learn show" in commands.execute("/learn show lcn_1 extra").lines[0]
    assert "用法：/learn reject" in commands.execute("/learn reject lcn_1 extra").lines[0]
    assert "用法：/memory show" in commands.execute("/memory show kn_1 extra").lines[0]
    assert "用法：/memory delete" in commands.execute("/memory delete kn_1 extra").lines[0]


def _display_width(text: str) -> int:
    import unicodedata

    return sum(2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1 for ch in text)


def test_help_groups_commands_explains_ctrl_c_and_stays_in_sync_with_catalog(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    commands = CommandService(
        session=Session(session_id="ses_help"),
        identity=identity,
        project_store=app.project_store,
    )

    result = commands.execute("/help")
    joined = "\n".join(result.lines)

    # Top-level /help puts stop/Ctrl+C guidance before commands and stays compact for 80 cols.
    assert "Ctrl+C" in result.lines[1]
    assert result.lines.index("常用命令（按任务）：") > 1
    assert all(_display_width(line) <= 80 for line in result.lines)
    for section in ("[状态与会话]", "[任务推进]", "[工作区与恢复]"):
        assert section in joined
    for common_cmd in ("/status", "/task", "/accept", "/workspace", "/preferences", "/recovery"):
        assert common_cmd in joined
    assert "作用范围：" not in joined
    assert "[list [scope]|" not in joined
    assert "/help all" in joined
    assert "/help <命令>" in joined
    assert "/stop" not in joined
    assert "/config" not in joined
    assert format_repl_help() == result.lines

    # Full help (/help all and /help full) covers every REPL command, alias, syntax, and scope.
    full_result = commands.execute("/help all")
    full_joined = "\n".join(full_result.lines)
    assert full_result.lines == commands.execute("/help full").lines
    assert full_result.lines == format_repl_help("all")
    for section in ("[会话]", "[任务]", "[项目]", "[恢复]"):
        assert section in full_joined
    assert "Ctrl+C" in full_joined
    assert "作用范围：" in full_joined
    for spec in REPL_COMMANDS:
        assert spec.name in full_joined
        assert spec.syntax in full_joined
        for alias in spec.aliases:
            assert alias in full_joined
    assert "/stop" not in full_joined
    assert "/config" not in full_joined

    # Per-command query works with or without leading '/', including aliases and scope notices.
    task_help = "\n".join(commands.execute("/help task").lines)
    assert task_help == "\n".join(commands.execute("/help /task").lines)
    assert "/task [show|new|accept|cancel|abandon|resume|retry]" in task_help
    assert "作用范围：当前前台 TaskRun" in task_help

    pref_help = "\n".join(commands.execute("/help preference").lines)
    assert "/preferences" in pref_help
    assert "/preference" in pref_help
    assert "作用范围：" in pref_help

    stop_help = "\n".join(commands.execute("/help /stop").lines)
    assert "attach" in stop_help
    assert "Ctrl+C" in stop_help

    retired_help = "\n".join(commands.execute("/help /config").lines)
    assert "已退役" in retired_help

    unknown_help = "\n".join(commands.execute("/help nonexistent").lines)
    assert "/help all" in unknown_help
    assert commands.execute("/help extra arg").lines == ["用法：/help [all|<命令>]"]

    # Attach-only commands appear only in attach help, /receipt vs /reply stay distinct,
    # top-level help stays 80-col readable, and /help all + /help <cmd> work consistently.
    attach_short = format_attach_help()
    attach_joined = "\n".join(attach_short)
    assert len(attach_joined) < 550
    assert all(_display_width(line) <= 80 for line in attach_short)
    for spec in ATTACH_COMMANDS:
        assert spec.name in attach_joined
    assert "回执状态" in attach_joined
    assert "回复正文" in attach_joined
    assert "/help all" in attach_joined
    assert "/help <命令>" in attach_joined
    for spec in REPL_COMMANDS:
        if "attach" not in spec.surfaces:
            assert spec.name not in attach_joined

    attach_full = format_attach_help("all")
    attach_full_joined = "\n".join(attach_full)
    assert attach_full == format_attach_help("full")
    assert all(_display_width(line) <= 80 for line in attach_full)
    assert "作用范围：" in attach_full_joined
    for spec in ATTACH_COMMANDS:
        assert spec.name in attach_full_joined
        assert (spec.attach_syntax or spec.syntax) in attach_full_joined
        assert (spec.attach_scope or spec.scope) in attach_full_joined
    for spec in REPL_COMMANDS:
        if "attach" not in spec.surfaces:
            assert spec.name not in attach_full_joined

    attach_stop_help = "\n".join(format_attach_help("stop"))
    assert attach_stop_help == "\n".join(format_attach_help("/stop"))
    assert "/stop [RUN_ID ROW_VERSION]" in attach_stop_help
    assert "作用范围：附接会话的活动普通运行或指定工作流" in attach_stop_help
    attach_repl_only_help = "\n".join(format_attach_help("/status"))
    assert "REPL" in attach_repl_only_help and "不支持" in attach_repl_only_help
    attach_retired_help = "\n".join(format_attach_help("/config"))
    assert "已退役" in attach_retired_help
    attach_unknown_help = "\n".join(format_attach_help("nonexistent"))
    assert "/help all" in attach_unknown_help
    # Every catalog entry is covered by either REPL or attach or retired.
    assert set(COMMAND_CATALOG) == set(REPL_COMMANDS) | set(ATTACH_COMMANDS) | {
        spec for spec in COMMAND_CATALOG if spec.category == "retired"
    }


@pytest.mark.asyncio
async def test_status_reports_unpersisted_readonly_recovery_task_and_unknown_runtime_truthfully(
    tmp_path,
):
    project = tmp_path / "project"
    project.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))

    # 1. Unpersisted clean session: no task, runtime unknown, zero model/storage calls.
    unpersisted = Session(
        session_id="ses_abcdef123456",
        permission_profile=PermissionProfile.from_preset(PermissionPreset.AUTO_SAFE),
    )
    cmd_unpersisted = CommandService(
        session=unpersisted,
        identity=identity,
        project_store=app.project_store,
    )
    status_clean = "\n".join(cmd_unpersisted.execute("/status").lines)
    assert "工作区：project" in status_clean
    assert "会话短号：ses_abcdef12" in status_clean
    assert "未持久化（干净）" in status_clean
    assert "当前任务：无" in status_clean
    assert "权限预设：auto-safe" in status_clean
    assert "运行状态：运行状态未知" in status_clean

    # 2. Unpersisted dirty + read-only session.
    seed_user_turn(unpersisted, "unsaved")
    unpersisted.read_only = True
    unpersisted.workspace_capability = WorkspaceCapability(
        workspace_id=identity.workspace_id, root=project, read_only=True
    )
    status_ro = "\n".join(cmd_unpersisted.execute("/status").lines)
    assert "只读" in status_ro
    assert "未持久化（只读，禁止写入）" in status_ro

    # 3. Persisted session WITH NO observation must STILL show "运行状态未知"
    # (never infer run ended from "已保存"!).
    provider = ScriptedModelProvider(["answer"])
    products = build_session_application(
        app,
        identity,
        provider=provider,
        model=ModelRef(provider_id="scripted", model_id="test-model"),
    )
    try:
        status_saved_no_run = "\n".join(products.commands.execute("/status").lines)
        assert "保存状态：已保存" in status_saved_no_run
        assert "运行状态：运行状态未知" in status_saved_no_run
        assert "当前任务：无" in status_saved_no_run

        # Run one real turn -> now task short ID + completed observation appear.
        await products.orchestrator.dispatch("hello")
        task_id = products.persistence.current_task_run_id
        assert task_id is not None
        status_with_task = "\n".join(products.commands.execute("/status").lines)
        assert f"当前任务：{short_id(task_id)}" in status_with_task
        assert "运行状态：已结束（stop）" in status_with_task

        # If observation returns terminal_metrics=None, runtime must stay unknown.
        original_obs = products.api.get_agent_run_observation
        products.api.get_agent_run_observation = lambda run_id: original_obs(run_id).model_copy(
            update={"terminal_metrics": None}
        )
        products.session.latest_metrics = None
        status_unconfirmed = "\n".join(products.commands.execute("/status").lines)
        assert "运行状态：运行状态未知" in status_unconfirmed

        # 4. Pending recovery status.
        products.session.health = SessionHealth.NEEDS_RECOVERY
        products.api.list_recovery = lambda _sid: (
            RecoveryReport(
                report_id="rrp_1",
                workspace_id=identity.workspace_id,
                session_id=products.session.session_id,
                status=RecoveryReportStatus.OPEN,
                items=(),
            ),
        )
        status_recovery = "\n".join(products.commands.execute("/status").lines)
        assert "恢复状态：待恢复" in status_recovery
        assert "运行状态：待恢复" in status_recovery
        assert len(provider.stream_calls) == 1
        assert len(provider.complete_calls) == 0
    finally:
        products.persistence.store_session.close()
