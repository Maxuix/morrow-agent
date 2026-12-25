"""Dependency-boundary regression tests without an external lint dependency."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SOURCE_ROOT = Path(__file__).parents[1] / "src" / "morrow"


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            modules.add(node.module)
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    return modules


def test_core_does_not_depend_on_outer_layers():
    forbidden = ("morrow.adapters", "morrow.application", "morrow.interfaces", "morrow.runtime")
    core_files = sorted((SOURCE_ROOT / "core").rglob("*.py"))

    assert core_files, "core boundary check must inspect at least one Python module"

    for path in core_files:
        violations = sorted(module for module in _imports(path) if module.startswith(forbidden))
        assert violations == [], f"{path.name} imports outer layers: {violations}"


def test_local_filesystem_adapter_does_not_import_the_services_layer():
    imports = _imports(SOURCE_ROOT / "adapters/local/filesystem.py")
    forbidden = {"morrow.services", "services"}
    violations = sorted(
        module
        for module in imports
        if any(module == prefix or module.startswith(prefix + ".") for prefix in forbidden)
    )
    assert violations == []


def test_domain_services_depend_on_journal_ports_not_sqlite_adapter():
    port_owned_modules = (
        "application/artifacts.py",
        "application/checkpoints.py",
        "application/grants.py",
        "application/recovery.py",
        "application/tasks.py",
        "runtime/durable_log.py",
        "application/api_permissions.py",
        "application/api_recovery.py",
        "application/turn_permissions.py",
        "application/tool_persistence.py",
        "application/turn_lifecycle.py",
    )

    for relative in port_owned_modules:
        imports = _imports(SOURCE_ROOT / relative)
        assert "morrow.adapters.state.journal" not in imports, relative


def test_recovery_lifecycle_has_one_application_command_owner():
    turns = ast.parse((SOURCE_ROOT / "application/turns.py").read_text(encoding="utf-8"))
    persistence = next(
        node
        for node in turns.body
        if isinstance(node, ast.ClassDef) and node.name == "SessionPersistence"
    )
    methods = {
        node.name
        for node in persistence.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    assert "apply_recovery" not in methods


def test_agent_loop_uses_one_explicit_durable_runtime_contract():
    agent_source = (SOURCE_ROOT / "runtime/agent.py").read_text(encoding="utf-8")
    session_tree = ast.parse((SOURCE_ROOT / "runtime/session.py").read_text(encoding="utf-8"))
    turns_tree = ast.parse((SOURCE_ROOT / "application/turns.py").read_text(encoding="utf-8"))

    assert "session.committer" not in agent_source
    assert 'getattr(session, "committer"' not in agent_source
    assert "getattr(session.committer" not in agent_source
    assert ".journal.get_capability_grant" not in agent_source

    contract = next(
        node
        for node in session_tree.body
        if isinstance(node, ast.ClassDef) and node.name == "DurableRunCoordinator"
    )
    implementation = next(
        node
        for node in turns_tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SessionPersistence"
    )
    required = {
        node.name
        for node in contract.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    provided = {
        node.name
        for node in implementation.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    assert required <= provided


def test_tool_cycle_executor_does_not_own_chat_history_or_public_events():
    path = SOURCE_ROOT / "runtime/tool_cycle.py"
    source = path.read_text(encoding="utf-8")
    agent_source = (SOURCE_ROOT / "runtime/agent.py").read_text(encoding="utf-8")

    assert "morrow.runtime.conversation" not in _imports(path)
    assert "morrow.core.events" not in _imports(path)
    assert "commit_tool_message" not in source
    assert "commit_tool_message" in agent_source


def test_session_persistence_delegates_permission_evidence():
    source = (SOURCE_ROOT / "application/turns.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    persistence = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SessionPersistence"
    )
    methods = {
        node.name: node
        for node in persistence.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    assert "build_permission_snapshot" not in source
    assert "assert_grant_snapshot_matches" not in source
    assert "_assert_execution_permission" not in methods
    for name in (
        "freeze_permission_snapshot",
        "has_active_unconfined_grant",
        "assert_handler_may_enter",
    ):
        assert any(
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "self"
            and node.value.attr == "permissions"
            for node in ast.walk(methods[name])
        ), name


def test_session_persistence_delegates_durable_tool_state():
    source = (SOURCE_ROOT / "application/turns.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    persistence = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SessionPersistence"
    )
    methods = {
        node.name: node
        for node in persistence.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    for symbol in (
        "prepare_cycle_executions",
        "transition_execution",
        "resolve_approval",
        "approval_preview_digest",
    ):
        assert symbol not in source
    assert "_close_execution_before_handler" not in methods

    owners = {
        "prepare_and_commit_assistant": "tool_conversation",
        "execution_is_visible": "tool_executions",
        "create_pending_approval": "tool_executions",
        "consume_and_mark_executing": "tool_executions",
        "mark_executing": "tool_executions",
        "get_execution": "tool_executions",
        "deny_execution_before_handler": "tool_executions",
        "cancel_execution_before_handler": "tool_executions",
        "record_handler_completed": "tool_executions",
        "commit_tool_message": "tool_conversation",
    }
    for name, owner in owners.items():
        assert any(
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "self"
            and node.value.attr == owner
            for node in ast.walk(methods[name])
        ), name


def test_session_persistence_delegates_turn_lifecycle_and_restore():
    source = (SOURCE_ROOT / "application/turns.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    persistence = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SessionPersistence"
    )
    methods = {
        node.name: node
        for node in persistence.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    for symbol in (
        "build_agent_run_snapshot",
        "session_can_start_work",
        "restore_conversation_log",
        "_apply_task_terminal_in_txn",
        "_close_open_receipt_in_txn",
    ):
        assert symbol not in source

    owners = {
        "commit": "turn_submission",
        "close_open_receipt": "turn_submission",
        "submit_user": "turn_submission",
        "start_new_session": "session_restore",
        "restore_into": "session_restore",
        "synchronize_projection": "session_restore",
        "synchronize_recovery_projection": "session_restore",
    }
    for name, owner in owners.items():
        assert any(
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "self"
            and node.value.attr == owner
            for node in ast.walk(methods[name])
        ), name


def test_application_collaborators_do_not_mutate_persistence_private_state():
    api_source = (SOURCE_ROOT / "application/api.py").read_text(encoding="utf-8")
    recovery_source = (SOURCE_ROOT / "application/api_recovery.py").read_text(encoding="utf-8")
    commands_source = (SOURCE_ROOT / "application/commands.py").read_text(encoding="utf-8")
    combined = api_source + recovery_source + commands_source

    assert "persistence._session" not in combined
    assert "persistence._last_client_message_id" not in combined
    assert "persistence.current_task_run_id =" not in combined
    assert "session.committer.current_task_run_id" not in combined


def test_operational_journal_delegates_partitioned_state_domains():
    source = (SOURCE_ROOT / "adapters/state/journal.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    journal = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SqliteOperationalJournal"
    )
    methods = {
        node.name: node
        for node in journal.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    owners = {
        "put_application_event": "_application_journal",
        "reserve_artifact": "_artifact_journal",
        "put_context_checkpoint": "_context_journal",
        "append_records": "_conversation_journal",
        "put_report": "_recovery_journal",
        "get_task_run": "_task_journal",
        "put_execution": "_tool_journal",
        "get_agent_run": "_permission_journal",
    }

    for method_name, owner in owners.items():
        assert any(
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "self"
            and node.attr == owner
            for node in ast.walk(methods[method_name])
        ), method_name


def test_partitioned_state_repositories_do_not_depend_on_parent_facade():
    repositories = sorted((SOURCE_ROOT / "adapters/state").rglob("*journal.py"))
    for path in repositories:
        if path.name == "journal.py":
            continue
        filename = str(path.relative_to(SOURCE_ROOT))
        source = path.read_text(encoding="utf-8")
        assert "morrow.adapters.state.journal" not in _imports(path), filename
        assert "SqliteOperationalJournal" not in source, filename


def test_private_backend_access_does_not_expand_beyond_recorded_query_debt():
    # Existing read-model debt is explicit; new modules and extra accesses fail.
    ceilings = {
        "application/timeline_index.py": 15,
        "application/chat_workflows.py": 1,
        "application/attachments.py": 4,
        "application/workspace_change_doctor.py": 1,
        "application/workflows/plan_admission.py": 1,
        "application/workflows/drafts.py": 1,
        "application/workflows/task_planning.py": 8,
        "server/workspaces.py": 1,
    }
    for directory in ("application", "server", "runtime", "interfaces"):
        for path in sorted((SOURCE_ROOT / directory).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            count = sum(
                isinstance(node, ast.Attribute)
                and (
                    node.attr == "_backend"
                    or (
                        node.attr in {"read_one", "read_all", "read_snapshot", "executor"}
                        and isinstance(node.value, ast.Attribute)
                        and node.value.attr == "backend"
                    )
                )
                for node in ast.walk(tree)
            )
            relative = path.relative_to(SOURCE_ROOT).as_posix()
            assert count <= ceilings.get(relative, 0), (relative, count)
            assert not any(
                isinstance(node, ast.Attribute)
                and node.attr in {"_executor", "_session"}
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "journal"
                for node in ast.walk(tree)
            ), relative


def test_operational_storage_uses_public_transaction_boundary():
    journal_source = (SOURCE_ROOT / "adapters/state/journal.py").read_text(encoding="utf-8")
    cleanup_source = (SOURCE_ROOT / "application/cleanup.py").read_text(encoding="utf-8")
    backup_source = (SOURCE_ROOT / "application/backup.py").read_text(encoding="utf-8")

    for legacy_state in (
        "_transaction_time",
        "_transaction_replayable",
        "_touched_session_ids",
    ):
        assert legacy_state not in journal_source
    assert "journal._session" not in cleanup_source
    assert "journal._executor" not in cleanup_source
    assert "journal._session" not in backup_source


def test_application_command_handlers_receive_explicit_context():
    api_source = (SOURCE_ROOT / "application/api.py").read_text(encoding="utf-8")
    context_path = SOURCE_ROOT / "application/api_context.py"

    assert "morrow.application.api" not in _imports(context_path)
    assert "PermissionApplicationService(self.command_context)" in api_source
    assert "RecoveryApplicationService(self.command_context)" in api_source
    for filename in ("api_permissions.py", "api_recovery.py"):
        source = (SOURCE_ROOT / "application" / filename).read_text(encoding="utf-8")
        assert "self.application" not in source, filename
        assert "context: ApplicationCommandContext" in source, filename


def _cli_files(interfaces: Path) -> set[Path]:
    return {*interfaces.rglob("cli*.py"), *interfaces.rglob("*_cli.py")}


def _cli_operational_edges(interfaces: Path) -> tuple[set[str], list[tuple[str, str]]]:
    builders = {"build_operational_services", "build_operational_api"}
    private = {
        "ArtifactService",
        "ContextCheckpointService",
        "SessionForkService",
        "RecoveryService",
        "OperationalApplicationService",
    }
    composition = set()
    violations = []
    for path in sorted(_cli_files(interfaces)):
        relative = path.relative_to(interfaces).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = {
            alias.asname or alias.name: alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        from_bootstrap = {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "morrow.bootstrap"
            for alias in node.names
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    name = imported.get(node.func.id, node.func.id)
                    if name in builders and node.func.id in from_bootstrap:
                        composition.add(name)
                elif isinstance(node.func, ast.Attribute):
                    name = node.func.attr
                else:
                    continue
                if name in private:
                    violations.append((relative, name))
            elif (
                isinstance(node, ast.Attribute)
                and node.attr == "journal"
                and isinstance(node.value, ast.Name)
                and node.value.id == "api"
            ):
                violations.append((relative, "api.journal"))
    return composition, violations


def test_cli_uses_shared_operational_composition():
    composition, violations = _cli_operational_edges(SOURCE_ROOT / "interfaces")

    assert composition == {"build_operational_api", "build_operational_services"}
    assert sorted(violations) == [
        # Existing scriptable management wiring and offline patch validation.
        ("management_cli.py", "api.journal"),
        ("workflow_cli.py", "ArtifactService"),
    ]


@pytest.mark.parametrize(
    ("source", "violation"),
    [
        ("def read(api): return api.journal.get_session()", "api.journal"),
        (
            "from morrow.application.artifacts import ArtifactService as Build\nBuild()",
            "ArtifactService",
        ),
        ("from morrow.application import recovery\nrecovery.RecoveryService()", "RecoveryService"),
    ],
)
def test_cli_boundary_detects_violations_in_command_modules(tmp_path, source, violation):
    module = tmp_path / "nested" / "extra_cli.py"
    module.parent.mkdir()
    module.write_text(source, encoding="utf-8")

    assert _cli_operational_edges(tmp_path) == (set(), [("nested/extra_cli.py", violation)])


@pytest.mark.parametrize("builder", ["build_operational_api", "build_operational_services"])
def test_cli_boundary_requires_composition_calls(tmp_path, builder):
    module = tmp_path / "cli_support.py"
    module.write_text(
        f"from morrow.bootstrap import {builder} as compose\n# {builder}()\n", encoding="utf-8"
    )
    assert _cli_operational_edges(tmp_path) == (set(), [])

    with module.open("a", encoding="utf-8") as output:
        output.write("compose()\n")
    assert _cli_operational_edges(tmp_path) == ({builder}, [])


def _learning_python_files() -> tuple[Path, ...]:
    root = SOURCE_ROOT / "application" / "learning"
    return tuple(sorted(root.rglob("*.py"))) if root.exists() else ()


def test_stage5_task_and_agent_boundaries_do_not_reach_learning_application():
    for relative in ("application/tasks.py", "runtime/agent.py"):
        path = SOURCE_ROOT / relative
        imports = _imports(path)
        violations = sorted(
            module for module in imports if module.startswith("morrow.application.learning")
        )
        assert violations == [], relative


def test_stage5_reviewer_adapter_has_no_runtime_or_context_ownership():
    path = SOURCE_ROOT / "adapters/models/learning_reviewer.py"
    if not path.exists():
        return

    forbidden = (
        "morrow.runtime.tools",
        "morrow.runtime.session",
        "morrow.application.context",
        "morrow.runtime.conversation",
    )
    violations = sorted(module for module in _imports(path) if module.startswith(forbidden))
    assert violations == []


def test_stage5_scripted_reviewer_stays_out_of_production_composition():
    bootstrap = SOURCE_ROOT / "bootstrap.py"
    assert "ScriptedLearningReviewer" not in bootstrap.read_text()


def test_stage5_learning_ui_does_not_import_storage_or_configuration_adapters():
    candidates = [
        path for path in (SOURCE_ROOT / "interfaces").glob("*learning*.py") if path.is_file()
    ]
    candidates.extend(
        path
        for path in _learning_python_files()
        if any(token in path.stem for token in ("command", "query", "ui", "cli"))
    )
    forbidden = ("morrow.adapters.state", "morrow.adapters.configuration")
    for path in candidates:
        violations = sorted(module for module in _imports(path) if module.startswith(forbidden))
        assert violations == [], path.relative_to(SOURCE_ROOT)


def test_stage5_only_promotion_may_depend_on_configuration_mutation():
    for path in _learning_python_files():
        imports = _imports(path)
        if "morrow.application.configuration" not in imports:
            continue
        assert path.stem in {"promotion", "promotion_service"}, path.relative_to(SOURCE_ROOT)


def test_computer_use_does_not_import_the_native_driver():
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        imported = _imports(path)
        assert "cua_driver" not in imported
        assert not any(name.startswith("cua_driver.") for name in imported), path
    for name in ("computer_use.py", "computer_actions.py", "computer_admission.py"):
        core = (SOURCE_ROOT / "core" / name).read_text(encoding="utf-8")
        assert "cua_driver" not in core
        assert "cua-driver" not in core
    adapter = (SOURCE_ROOT / "adapters" / "computer_use" / "__init__.py").read_text(
        encoding="utf-8"
    )
    assert adapter.count("cua_driver") == 1
    assert 'find_spec("cua_driver")' in adapter
