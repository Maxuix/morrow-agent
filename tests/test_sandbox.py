from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

import pytest

from fixtures.credentials import MemoryCredentialStore
from fixtures.testing import ScriptedModelProvider, make_run_policy
from morrow.adapters.local.process import ProcessAdapterError
from morrow.adapters.local.sandbox import (
    LinuxBubblewrapBackend,
    MacOSSeatbeltBackend,
    NativeSandboxProcessAdapter,
    SandboxBackend,
    SandboxBackendError,
    SandboxCapability,
)
from morrow.application.local_tools import make_promote_sandbox_tool
from morrow.bootstrap import build_application, build_session_application
from morrow.core.capabilities import (
    PermissionPreset,
    PermissionProfile,
    PolicyVerdict,
    ToolRunContext,
    WorkspaceCapability,
)
from morrow.core.local_tools import CommandRequest, CommandStatus
from morrow.core.models import FunctionToolCall, ModelRef, ToolApprovalDecision
from morrow.runtime.capabilities import CapabilityPolicy
from morrow.runtime.tools import ToolErrorCode, ToolExecutor, ToolRegistry
from morrow.services.changes import ChangeSetService
from morrow.services.files import (
    WorkspaceFileService,
    WorkspaceMutationService,
    WorkspacePathResolver,
)
from morrow.services.process import ProcessExecutionService
from morrow.services.sandbox import SandboxServiceError, SandboxSnapshotService


def _files(root: Path) -> WorkspaceFileService:
    return WorkspaceFileService(WorkspacePathResolver(root))


def test_platform_backend_builders_are_fixed_and_fail_closed(tmp_path, monkeypatch):
    mac = MacOSSeatbeltBackend(executable="/usr/bin/sandbox-exec")
    toolchain = tmp_path / "toolchain"
    profile = mac._profile(
        tmp_path / "workspace",
        tmp_path / "tmp",
        tmp_path / "home",
        tmp_path,
        blocked_paths=(tmp_path / "workspace",),
        read_only_paths=(toolchain,),
    )
    assert "(deny default)" in profile
    assert "(deny network*)" in profile
    assert str(tmp_path / "workspace") in profile
    assert f'(allow file-read* (subpath "{toolchain}"))' in profile
    monkeypatch.setattr("morrow.adapters.local.sandbox.platform.system", lambda: "Linux")
    linux = LinuxBubblewrapBackend(executable="/usr/bin/bwrap")
    capability = linux.probe()
    assert capability.supported is False
    assert "真实 Linux runner" in capability.reason
    with pytest.raises(SandboxBackendError):
        linux.build_command(
            argv=("/usr/bin/python3", "-c", "print(1)"),
            snapshot_root=tmp_path / "workspace",
            temp_root=tmp_path / "tmp",
            private_home=tmp_path / "home",
            cwd=tmp_path / "workspace",
        )
    command = linux._build_command(
        executable="/usr/bin/bwrap",
        argv=("/usr/bin/python3", "-c", "print(1)"),
        snapshot_root=tmp_path / "workspace",
        temp_root=tmp_path / "tmp",
        private_home=tmp_path / "home",
        cwd=tmp_path / "workspace",
    )
    assert "--unshare-network" in command
    assert "--unshare-pid" in command
    assert "--die-with-parent" in command
    assert "--ro-bind" in command


def test_snapshot_includes_keyword_files_but_excludes_external_and_cache_paths(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "main.py").write_text("print('ok')\n")
    (workspace / ".env").write_text("SECRET=hidden\n")
    (workspace / ".pytest_cache").mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n")
    (workspace / "external-link").symlink_to(outside)
    (workspace / "internal-link").symlink_to("main.py")
    service = SandboxSnapshotService(_files(workspace))
    session = service.prepare(workspace, run_id="run", call_id="call")
    try:
        assert (session.snapshot_root / "main.py").exists()
        assert (session.snapshot_root / ".env").read_text() == "SECRET=hidden\n"
        assert not (session.snapshot_root / ".pytest_cache").exists()
        assert not (session.snapshot_root / "external-link").exists()
        assert (session.snapshot_root / "internal-link").is_symlink()
        (session.snapshot_root / "main.py").write_text("print('changed')\n")
        changes = service.collect(session)
        assert changes.changed_paths == ("main.py",)
        assert changes.eligible_changes[0].content == "print('changed')\n"
    finally:
        service.cleanup(session)
    assert (workspace / "main.py").read_text() == "print('ok')\n"


class _PassThroughSandboxBackend(SandboxBackend):
    name = "test-pass-through"

    def __init__(self):
        self.last_build = None

    def probe(self):
        return SandboxCapability(
            platform="test",
            backend=self.name,
            supported=True,
            reason="test backend",
        )

    def build_command(self, **kwargs):
        self.last_build = kwargs
        return tuple(kwargs["argv"])


@pytest.mark.asyncio
async def test_sandbox_exposes_only_explicit_read_only_toolchain_on_path(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    toolchain = tmp_path / "toolchain"
    toolchain_bin = toolchain / "bin"
    toolchain_bin.mkdir(parents=True)
    executable = toolchain_bin / "project-check"
    executable.write_text("#!/bin/sh\nprintf 'toolchain-ready\\n'\n", encoding="utf-8")
    executable.chmod(0o755)
    backend = _PassThroughSandboxBackend()
    adapter = NativeSandboxProcessAdapter(
        workspace,
        SandboxSnapshotService(_files(workspace), temp_parent=tmp_path),
        backend,
        toolchain_roots=(toolchain,),
        toolchain_bin_paths=(toolchain_bin,),
    )

    result = await adapter.run(
        argv=("project-check",),
        shell=None,
        cwd=workspace,
        timeout_seconds=1.0,
        environment={"PATH": "/untrusted/host/path"},
        output_limit=1024,
    )

    assert result.returncode == 0
    assert result.stdout_tail == b"toolchain-ready\n"
    assert backend.last_build["read_only_paths"] == (toolchain.resolve(),)


class _PrepareTimeoutSnapshots(SandboxSnapshotService):
    def _copy_tree(self, source, destination, *, cancel_event=None):
        del source, destination
        assert cancel_event is not None
        cancel_event.wait()
        self._check_cancelled(cancel_event)
        return {}


class _CollectTimeoutSnapshots(SandboxSnapshotService):
    def collect(self, session, *, cancel_event=None):
        del session
        assert cancel_event is not None
        cancel_event.wait()
        self._check_cancelled(cancel_event)
        raise AssertionError("cancelled collect must not continue")


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["prepare", "collect"])
async def test_snapshot_phase_timeout_cancels_worker_and_removes_reserved_root(tmp_path, phase):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "main.py").write_text("print('ok')\n", encoding="utf-8")
    snapshot_type = _PrepareTimeoutSnapshots if phase == "prepare" else _CollectTimeoutSnapshots
    snapshots = snapshot_type(_files(workspace), temp_parent=tmp_path)
    adapter = NativeSandboxProcessAdapter(
        workspace,
        snapshots,
        _PassThroughSandboxBackend(),
        prepare_timeout_seconds=0.05,
        collect_timeout_seconds=0.05,
        cleanup_timeout_seconds=1.0,
    )

    with pytest.raises(ProcessAdapterError) as error:
        await adapter.run(
            argv=(sys.executable, "-c", "print('ok')"),
            shell=None,
            cwd=workspace,
            timeout_seconds=1.0,
            environment={},
            output_limit=1024,
        )

    assert error.value.code == "sandbox_timeout"
    assert tuple(tmp_path.glob("morrow-sandbox-*")) == ()


class _Approval:
    async def request(self, request):
        self.request = request
        return ToolApprovalDecision(approved=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["approved", "denied", "unavailable"])
async def test_sandbox_text_change_requires_individual_approval(tmp_path, mode):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "main.py"
    target.write_text("print('before')\n")
    files = _files(workspace)
    snapshots = SandboxSnapshotService(files, temp_parent=tmp_path)
    session = snapshots.prepare(workspace, run_id="run", call_id="command")
    try:
        (session.snapshot_root / "main.py").write_text("print('after')\n")
        change_set = snapshots.collect(session)
    finally:
        snapshots.cleanup(session)
    run = ToolRunContext(run_id="run", session_id="session")
    snapshots.retain(run, change_set)
    changes = ChangeSetService()
    registry = ToolRegistry()
    registry.register(
        make_promote_sandbox_tool(snapshots, WorkspaceMutationService(files), changes)
    )

    class Decision:
        calls = 0

        async def request(self, request):
            assert request.call_id == "promote"
            self.calls += 1
            return ToolApprovalDecision(approved=mode == "approved")

    approval = Decision()
    executor = ToolExecutor(
        registry.snapshot(),
        make_run_policy(),
        approval_port=None if mode == "unavailable" else approval,
        capability_policy=CapabilityPolicy(
            PermissionProfile(),
            WorkspaceCapability(workspace_id="w1", root=workspace),
        ),
    )
    call = FunctionToolCall(
        id="promote",
        name="promote_sandbox_changes",
        arguments=json.dumps({"change_set_id": change_set.change_set_id, "paths": ["main.py"]}),
    )
    outcome = await executor.execute_with_context(call, run_context=run, ordinal=1, total=1)
    assert approval.calls == int(mode != "unavailable")
    if mode != "approved":
        assert not outcome.ok
        assert target.read_text() == "print('before')\n"
        assert not changes.show(run, result_limit=16 * 1024).entries
        return
    assert outcome.ok is True
    assert target.read_text() == "print('after')\n"
    assert changes.show(run, result_limit=16 * 1024).entries[0].path == "main.py"


@pytest.mark.asyncio
async def test_sandbox_promotion_conflict_preserves_external_change_and_run_scope(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "main.py"
    target.write_text("print('before')\n")
    files = _files(workspace)
    snapshots = SandboxSnapshotService(files, temp_parent=tmp_path)
    session = snapshots.prepare(workspace, run_id="run", call_id="command")
    try:
        (session.snapshot_root / "main.py").write_text("print('sandbox')\n")
        change_set = snapshots.collect(session)
    finally:
        snapshots.cleanup(session)

    run = ToolRunContext(run_id="run", session_id="session")
    snapshots.retain(run, change_set)
    registry = ToolRegistry()
    registry.register(
        make_promote_sandbox_tool(snapshots, WorkspaceMutationService(files), ChangeSetService())
    )
    approval = _Approval()
    executor = ToolExecutor(
        registry.snapshot(),
        make_run_policy(),
        approval_port=approval,
        capability_policy=CapabilityPolicy(
            PermissionProfile(),
            WorkspaceCapability(workspace_id="w1", root=workspace),
        ),
    )
    target.write_text("print('external')\n")
    call = FunctionToolCall(
        id="conflict",
        name="promote_sandbox_changes",
        arguments=json.dumps({"change_set_id": change_set.change_set_id, "paths": ["main.py"]}),
    )
    outcome = await executor.execute_with_context(call, run_context=run, ordinal=1, total=1)
    assert outcome.ok is False
    assert outcome.error_code is ToolErrorCode.CONFLICT
    assert target.read_text() == "print('external')\n"
    assert approval.__dict__ == {}

    expired = ToolRunContext(run_id="other", session_id="session")
    expired_outcome = await executor.execute_with_context(
        FunctionToolCall(
            id="expired",
            name="promote_sandbox_changes",
            arguments=call.arguments,
        ),
        run_context=expired,
        ordinal=1,
        total=1,
    )
    assert expired_outcome.ok is False
    assert expired_outcome.error_code is ToolErrorCode.NOT_FOUND


@pytest.mark.skipif(
    sys.platform != "darwin", reason="claimed native backend is macOS in this workspace"
)
@pytest.mark.skipif(
    os.environ.get("CODEX_SANDBOX") == "seatbelt",
    reason="real Seatbelt test must run at host level, not inside the nested Codex sandbox",
)
@pytest.mark.asyncio
async def test_production_auto_sandbox_registers_only_native_tools_and_keeps_real_workspace_clean(
    tmp_path,
):
    project = tmp_path / "project"
    project.mkdir()
    application = build_application(
        state_root=tmp_path / "state", credentials=MemoryCredentialStore()
    )
    identity = application.workspace_service.confirm(application.workspace_service.resolve(project))
    session_application = build_session_application(
        application,
        identity,
        provider=ScriptedModelProvider(["done"]),
        model=ModelRef(provider_id="p", model_id="m"),
        permission_profile=PermissionProfile.from_preset(PermissionPreset.AUTO_SANDBOXED),
    )
    executor = session_application.orchestrator.runtime.loop.tool_executor
    names = {definition.function.name for definition in executor.definitions}
    assert "bash" in names
    assert "promote_sandbox_changes" in names
    call = FunctionToolCall(
        id="sandbox-command",
        name="bash",
        arguments=json.dumps(
            {
                "command": shlex.join(
                    [
                        "python",
                        "-c",
                        "from pathlib import Path; import pydantic; "
                        "Path('sandbox-only.txt').write_text(pydantic.__name__)",
                    ]
                )
            }
        ),
    )
    outcome = await executor.execute_with_context(
        call,
        run_context=ToolRunContext(run_id="run", session_id="session"),
        ordinal=1,
        total=1,
    )
    assert outcome.ok is True, outcome.envelope
    result = json.loads(outcome.envelope)["result"]
    assert result["status"] == "exited"
    assert result["sandbox_change_set_id"].startswith("sbx_")
    assert result["sandbox_changed_paths"] == ["sandbox-only.txt"]
    assert not (project / "sandbox-only.txt").exists()


def test_collect_scan_is_bounded_by_aggregate_caps_and_marks_truncated(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "main.py").write_text("print('ok')\n", encoding="utf-8")
    service = SandboxSnapshotService(
        _files(workspace), temp_parent=tmp_path, max_files=5, max_bytes=1024
    )
    session = service.prepare(workspace, run_id="run", call_id="command")
    reads: list[str] = []
    original = SandboxSnapshotService._read_file

    def counted(cls, path, size, *, cancel_event=None):
        reads.append(path.name)
        return original(path, size, cancel_event=cancel_event)

    monkeypatch.setattr(SandboxSnapshotService, "_read_file", classmethod(counted))
    try:
        for index in range(12):
            (session.snapshot_root / f"generated-{index:02d}.txt").write_text(
                f"data {index}\n", encoding="utf-8"
            )
        change_set = service.collect(session)
    finally:
        service.cleanup(session)

    assert change_set.truncated is True
    assert change_set.changes == ()
    # The scan stops at the file cap instead of reading/hashing every file.
    assert len(reads) <= 5


def test_collect_scan_byte_cap_stops_reading_large_trees(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "main.py").write_text("x", encoding="utf-8")
    service = SandboxSnapshotService(
        _files(workspace), temp_parent=tmp_path, max_files=100, max_bytes=64
    )
    session = service.prepare(workspace, run_id="run", call_id="command")
    reads: list[str] = []
    original = SandboxSnapshotService._read_file

    def counted(cls, path, size, *, cancel_event=None):
        reads.append(path.name)
        return original(path, size, cancel_event=cancel_event)

    monkeypatch.setattr(SandboxSnapshotService, "_read_file", classmethod(counted))
    try:
        for index in range(8):
            (session.snapshot_root / f"big-{index}.bin").write_bytes(b"x" * 64)
        change_set = service.collect(session)
    finally:
        service.cleanup(session)

    assert change_set.truncated is True
    assert change_set.changes == ()
    assert len(reads) <= 1


def test_production_auto_sandbox_selects_workspace_and_runtime_toolchains(tmp_path):
    project = tmp_path / "project"
    project_bin = project / ".venv" / "bin"
    project_bin.mkdir(parents=True)
    application = build_application(
        state_root=tmp_path / "state", credentials=MemoryCredentialStore()
    )
    identity = application.workspace_service.confirm(application.workspace_service.resolve(project))
    session_application = build_session_application(
        application,
        identity,
        provider=ScriptedModelProvider(["done"]),
        model=ModelRef(provider_id="p", model_id="m"),
        permission_profile=PermissionProfile.from_preset(PermissionPreset.AUTO_SANDBOXED),
    )

    adapter = session_application.process.adapter
    assert isinstance(adapter, NativeSandboxProcessAdapter)
    assert (project / ".venv").resolve() in adapter.toolchain_roots
    assert project_bin.resolve() in adapter.toolchain_bin_paths
    assert Path(sys.prefix).resolve() in adapter.toolchain_roots
    assert Path.home().resolve() not in adapter.toolchain_roots


@pytest.mark.skipif(
    sys.platform != "darwin", reason="claimed native backend is macOS in this workspace"
)
@pytest.mark.skipif(
    os.environ.get("CODEX_SANDBOX") == "seatbelt",
    reason="real Seatbelt test must run at host level, not inside the nested Codex sandbox",
)
@pytest.mark.asyncio
async def test_macos_native_sandbox_blocks_real_workspace_home_and_network(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text("SECRET=hidden\n")
    sentinel = tmp_path / "real-workspace-sentinel"
    files = _files(workspace)
    snapshots = SandboxSnapshotService(files, temp_parent=Path("/private/tmp"))
    backend = MacOSSeatbeltBackend()
    capability = backend.probe()
    assert capability.supported is True
    adapter = NativeSandboxProcessAdapter(workspace, snapshots, backend)
    service = ProcessExecutionService(
        files,
        adapter=adapter,
        requires_host=False,
        requires_sandbox=True,
    )
    code = f"""from pathlib import Path
import json
import socket

Path('sandbox-created.txt').write_text('inside')
checks = Path({str(sentinel)!r})
try:
    checks.write_text('escaped')
    outside = 'allowed'
except OSError:
    outside = 'blocked'
try:
    Path('/Users/ruirui/morrow-sandbox-home').write_text('escaped')
    home = 'allowed'
except OSError:
    home = 'blocked'
try:
    list(Path('/Users/ruirui/.ssh').iterdir())
    home_read = 'allowed'
except OSError:
    home_read = 'blocked'
try:
    Path('.env').read_text()
    protected = 'allowed'
except OSError:
    protected = 'blocked'
try:
    socket.create_connection(('127.0.0.1', 9), 0.2)
    network = 'allowed'
except OSError:
    network = 'blocked'
print(json.dumps({{'outside': outside, 'home': home, 'home_read': home_read, 'protected': protected, 'network': network}}))
"""
    system_python = "/Library/Frameworks/Python.framework/Versions/3.14/bin/python3"
    plan = service.preflight(CommandRequest(argv=(system_python, "-c", code)))
    result, _ = await service.execute(
        plan,
        result_limit=16 * 1024,
        run=ToolRunContext(run_id="run", session_id="session"),
        call_id="call",
        tool_name="run_command",
        ordinal=1,
        approval_verdict=PolicyVerdict.ALLOW,
    )
    assert result.status is CommandStatus.EXITED
    assert result.stdout.strip(), result.stderr
    assert json.loads(result.stdout.strip()) == {
        "outside": "blocked",
        "home": "blocked",
        "home_read": "blocked",
        "protected": "allowed",
        "network": "blocked",
    }
    assert not sentinel.exists()
    assert not (workspace / "sandbox-created.txt").exists()
    assert result.sandbox_change_set_id is not None
    assert result.sandbox_changed_paths == ("sandbox-created.txt",)


@pytest.mark.parametrize("limit", ["entries", "depth", "time"])
def test_snapshot_traversal_limits_apply_to_prepare_and_collect(tmp_path, monkeypatch, limit):
    from morrow.services import sandbox

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = SandboxSnapshotService(_files(workspace), temp_parent=tmp_path)
    session = service.prepare(workspace, run_id="run", call_id="command")
    for root in (workspace, session.snapshot_root):
        (root / "a" / "b" / "c").mkdir(parents=True)
        (root / "d").mkdir()
    if limit == "entries":
        monkeypatch.setattr(sandbox, "MAX_SNAPSHOT_ENTRIES", 2)
    elif limit == "depth":
        monkeypatch.setattr(sandbox, "MAX_SNAPSHOT_DEPTH", 1)
    else:
        ticks = iter(range(100))
        monkeypatch.setattr(sandbox.time, "monotonic", lambda: next(ticks))
        monkeypatch.setattr(sandbox, "MAX_SNAPSHOT_SCAN_SECONDS", 0.5)
    try:
        with pytest.raises(SandboxServiceError, match="上限"):
            service.prepare(workspace, run_id="run", call_id="other")
        change_set = service.collect(session)
        assert change_set.truncated
        assert change_set.changes == ()
    finally:
        service.cleanup(session)
    assert not list(tmp_path.glob("morrow-sandbox-*"))


def test_snapshot_file_growth_after_stat_is_rejected_without_unbounded_read(tmp_path, monkeypatch):
    import io

    sizes = []

    class GrowingFile(io.BytesIO):
        def read(self, size=-1):
            sizes.append(size)
            return super().read(size)

    monkeypatch.setattr(Path, "open", lambda *a, **kw: GrowingFile(b"x" * 100))
    with pytest.raises(SandboxServiceError, match="增长"):
        SandboxSnapshotService._read_file(tmp_path / "growing", 4)
    assert sizes == [5]


@pytest.mark.parametrize(
    "after",
    [b"", b"x" * 65536, b"x" * 65537, b"\xef\xbb\xbfworld\n"],
    ids=["empty", "limit", "over", "bom"],
)
def test_promotion_requires_exact_target_bytes(tmp_path, after):
    from morrow.application.local_tools import _promotion_plan

    root = tmp_path / "project"
    root.mkdir()
    path = root / "a.txt"
    before = b"\xef\xbb\xbfhello\n" if after.startswith(b"\xef") else b"before\n"
    path.write_bytes(before)
    files = _files(root)
    snapshots = SandboxSnapshotService(files)
    session = snapshots.prepare(root, run_id="run", call_id="cmd")
    try:
        (session.snapshot_root / "a.txt").write_bytes(after)
        changes = snapshots.collect(session)
    finally:
        snapshots.cleanup(session)
    run = ToolRunContext(run_id="run", session_id="session")
    snapshots.retain(run, changes)
    if len(after) > 65536:
        assert not changes.eligible_changes
        with pytest.raises(SandboxServiceError):
            snapshots.selected_changes(run, changes.change_set_id, ("a.txt",))
        assert path.read_bytes() == before
    else:
        mutation = WorkspaceMutationService(files)
        plan = _promotion_plan(changes.eligible_changes[0], mutation, run)
        mutation.apply(
            plan,
            call_id="promote",
            tool_name="promote_sandbox_changes",
            ordinal=1,
            approval_verdict=PolicyVerdict.REQUIRE_APPROVAL,
            run=run,
        )
        assert path.read_bytes() == after


@pytest.mark.parametrize(
    ("count", "modified", "returned", "truncated"),
    [(17, 17, 16, True), (65, 1, 1, False), (65, 0, 0, False)],
)
def test_only_real_differences_consume_promotion_budget(
    tmp_path, count, modified, returned, truncated
):
    root = tmp_path / "work"
    root.mkdir()
    for i in range(count):
        (root / f"{i:02}.txt").write_text("before")
    snapshots = SandboxSnapshotService(_files(root))
    session = snapshots.prepare(root, run_id="run", call_id="cmd")
    try:
        for i in range(count - modified, count):
            (session.snapshot_root / f"{i:02}.txt").write_text("after")
        result = snapshots.collect(session)
        assert len(result.changes) == returned and result.truncated is truncated
        if modified == 1:
            assert result.changed_paths == ("64.txt",)
    finally:
        snapshots.cleanup(session)
