from __future__ import annotations

import pytest
from typer.testing import CliRunner

from fixtures.credentials import MemoryCredentialStore
from morrow.adapters.models.openai_compatible import estimate_request_chars
from morrow.adapters.registry import AdapterRegistry
from morrow.application.agent_runs.preparation import AgentRunPreparationService
from morrow.application.providers.control import ProviderControlConflict
from morrow.bootstrap import build_application
from morrow.core.agent_runs import ProviderCapabilities, exact_model_capabilities
from morrow.core.models import (
    ModelCapabilityOverrides,
    ModelErrorCode,
    ModelFailure,
    ModelFailureOrigin,
    ModelProviderError,
    ModelRef,
    StateWriteResult,
    StateWriteStatus,
)
from morrow.core.providers import DiscoveredModel, validate_base_url
from morrow.interfaces import cli as cli_module
from morrow.interfaces.cli import app as cli_app
from morrow.runtime.policy import load_runtime_policy


class FakeProvider:
    async def complete(self, model, messages):
        del model, messages
        return "ok"

    async def stream(self, model, messages, tools=()):
        del model, messages, tools
        if False:
            yield


def _app(tmp_path, *, discovery=None):
    app = build_application(
        state_root=tmp_path / "state",
        credentials=MemoryCredentialStore(),
    )
    app.registry.register(
        "fake-adapter",
        lambda config, credential: FakeProvider(),
        capabilities=ProviderCapabilities(
            tool_protocol="openai_function",
            multiple_tool_calls=True,
            structured_output=True,
            safe_request_chars=1000,
            safe_context_chars=8000,
            input_types=("text", "image"),
        ),
        discovery=discovery,
    )
    return app


def test_provider_model_control_keeps_credentials_out_of_yaml_and_has_no_default_provider(
    tmp_path,
):
    app = _app(tmp_path)
    config = app.provider_service.add_provider(
        "demo",
        adapter_id="fake-adapter",
        base_url="https://example.test/v1/",
        secret="credential-secret",
    )
    assert config.base_url == "https://example.test/v1"
    assert app.provider_service.current_model() is None

    first = app.provider_service.add_model("demo", "text-model", api_model_id="vendor/text")
    second = app.provider_service.add_model("demo", "vision-model")
    assert first == ModelRef(provider_id="demo", model_id="text-model")
    assert second == ModelRef(provider_id="demo", model_id="vision-model")
    raw = app.data_root.config_path.read_text(encoding="utf-8")
    assert "credential-secret" not in raw
    assert "provider:demo:" in raw

    active = app.provider_service.use_model("demo", "text-model")
    assert active == first
    with pytest.raises(ValueError, match="active_model"):
        app.provider_service.remove_model("demo", "text-model")

    assert app.provider_service.test("demo").model_id == "text-model"
    app.provider_service.use_model("demo", "vision-model")
    app.provider_service.remove_model("demo", "text-model")
    assert app.provider_service.provider("demo").last_test is None
    with pytest.raises(ValueError, match="active_model"):
        app.provider_service.remove_provider("demo")


def test_model_capability_override_is_persisted_and_narrows_the_next_run_snapshot(tmp_path):
    app = _app(tmp_path)
    app.provider_service.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret="secret"
    )
    app.provider_service.add_model(
        "demo",
        "model",
        capabilities=ModelCapabilityOverrides(
            streaming_text=False,
            tool_protocol="none",
            multiple_tool_calls=True,
            structured_output=True,
            safe_request_chars=200,
            safe_context_chars=4000,
            input_types=("image",),
        ),
    )
    model = app.provider_service.use_model("demo", "model")
    stored = app.provider_service.provider("demo").models[model.model_id]
    exact = exact_model_capabilities(
        "fake-adapter", app.registry.capabilities("fake-adapter"), model, stored.capabilities
    )
    assert exact.streaming_text is False
    assert exact.tool_protocol == "none"
    assert exact.multiple_tool_calls is True
    assert exact.structured_output is True
    assert exact.safe_request_chars == 200
    assert exact.safe_context_chars == 4000
    assert exact.input_types == ("image",)

    preparation = AgentRunPreparationService(
        global_store=app.global_store,
        registry=app.registry,
        agent_policy=load_runtime_policy().agent_run,
        credential_source_resolver=app.provider_service.resolve_run_credential,
        frozen_credential_resolver=app.provider_service.resolve_frozen_credential,
        estimate_request_chars=estimate_request_chars,
        tool_factory=lambda policy: None,
    )
    runtime = preparation.prepare_new()
    assert runtime.spec.provider_runtime.capabilities == exact
    assert runtime.spec.provider_runtime.config_revision == app.global_store.load().revision


def test_model_sync_is_explicit_projection_and_preserves_active_model(tmp_path):
    async def discover(config, credential):
        assert config.adapter == "fake-adapter"
        assert credential == "secret"
        return (DiscoveredModel(model_id="new-model", api_model_id="vendor/new-model"),)

    app = _app(tmp_path, discovery=discover)
    app.provider_service.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret="secret"
    )
    app.provider_service.add_model("demo", "old-model")
    app.provider_service.use_model("demo", "old-model")

    app.provider_service.add_model("demo", "manual")
    app.provider_service.add_model("demo", "new-model", api_model_id="manual-remote")
    models = app.provider_service.sync_models("demo")

    assert models == (ModelRef(provider_id="demo", model_id="new-model"),)
    stored = app.provider_service.provider("demo")
    assert set(stored.models) == {"old-model", "new-model", "manual"}
    assert stored.models["new-model"].api_model_id == "manual-remote"
    assert app.provider_service.current_model() == ModelRef(
        provider_id="demo", model_id="old-model"
    )


def test_model_sync_failure_is_typed_and_sanitized(tmp_path):
    async def discover(config, credential):
        del config, credential
        raise ModelProviderError(
            ModelFailure(
                code=ModelErrorCode.AUTH,
                origin=ModelFailureOrigin.PROVIDER,
                message="raw-key-and-response",
            )
        )

    app = _app(tmp_path, discovery=discover)
    app.provider_service.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret="secret"
    )

    with pytest.raises(ValueError, match="认证失败") as caught:
        app.provider_service.sync_models("demo")
    assert "raw-key" not in str(caught.value)
    assert "raw-key" not in app.data_root.config_path.read_text(encoding="utf-8")


def test_provider_control_uses_occ_and_rejects_unsafe_urls(tmp_path, monkeypatch):
    app = _app(tmp_path)
    with pytest.raises(ValueError):
        validate_base_url("https://user:password@example.test/v1")
    with pytest.raises(ValueError):
        app.provider_service.add_provider(
            "demo", adapter_id="fake-adapter", base_url="https://example.test?token=secret"
        )

    app.provider_service.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret="secret"
    )
    original_update = app.global_store.update

    def conflict(*args, **kwargs):
        del args, kwargs
        return StateWriteResult(status=StateWriteStatus.REVISION_CONFLICT, revision=99)

    monkeypatch.setattr(app.global_store, "update", conflict)
    with pytest.raises(ProviderControlConflict, match="配置已变化"):
        app.provider_service.add_model("demo", "m")
    monkeypatch.setattr(app.global_store, "update", original_update)
    assert "m" not in app.provider_service.provider("demo").models


def test_second_adapter_can_be_registered_without_registry_branches():
    registry = AdapterRegistry()
    registry.register(
        "second",
        lambda config, credential: FakeProvider(),
        capabilities=ProviderCapabilities(input_types=("audio",), safe_context_chars=1234),
    )
    exact = exact_model_capabilities(
        "second",
        registry.capabilities("second"),
        ModelRef(provider_id="p", model_id="m"),
    )
    assert exact.input_types == ("audio",)
    assert exact.safe_context_chars == 1234


def test_cli_provider_and_model_control_commands_are_local_and_explicit(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    monkeypatch.setattr(cli_module, "_secret", lambda provider_id="": "cli-secret")
    credentials = MemoryCredentialStore()
    monkeypatch.setattr(
        cli_module,
        "build_cli_application",
        lambda **kwargs: build_application(credentials=credentials, **kwargs),
    )
    runner = CliRunner()

    added = runner.invoke(
        cli_app,
        [
            "provider",
            "add",
            "--name",
            "demo",
            "--adapter",
            "openai-compatible",
            "--base-url",
            "https://example.test/v1",
            "--state-root",
            str(state_root),
        ],
    )
    assert added.exit_code == 0, added.output
    model = runner.invoke(
        cli_app,
        [
            "model",
            "add",
            "--provider",
            "demo",
            "--model-id",
            "m",
            "--state-root",
            str(state_root),
        ],
    )
    assert model.exit_code == 0, model.output
    selected = runner.invoke(
        cli_app,
        ["model", "use", "demo/m", "--state-root", str(state_root)],
    )
    assert selected.exit_code == 0, selected.output
    shown = runner.invoke(
        cli_app,
        ["model", "show", "demo/m", "--state-root", str(state_root)],
    )
    assert shown.exit_code == 0, shown.output
    assert "api_model_id: m" in shown.output


@pytest.mark.parametrize("outcome", ["success", "timeout", "cancel"])
async def test_connection_probe_closes_only_its_own_client(tmp_path, monkeypatch, outcome):
    import asyncio

    app = _app(tmp_path)
    service = app.provider_service
    service.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret="secret"
    )
    service.add_model("demo", "target")
    entered = asyncio.Event()
    closed = []

    class Probe:
        async def complete(self, model, messages):
            entered.set()
            if outcome == "timeout":
                raise TimeoutError("private timeout")
            if outcome == "cancel":
                await asyncio.Event().wait()
            return "ok"

        async def aclose(self):
            closed.append(self)

    probe = Probe()
    monkeypatch.setattr(app.registry, "create", lambda config, credential: probe)
    task = asyncio.create_task(service.test_async("demo"))
    if outcome == "cancel":
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert service.provider("demo").last_test is None
    else:
        result = await task
        assert result.model_id == "target"
        assert result.ok is (outcome == "success")
        if outcome == "timeout":
            assert result.error_code == ModelErrorCode.TIMEOUT
            assert "private timeout" not in result.message
    assert closed == [probe]


class _CountingCredentialStore(MemoryCredentialStore):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str]] = []
        self.delete_error: Exception | None = None

    def get(self, ref: str) -> str | None:
        self.calls.append(("get", ref))
        return super().get(ref)

    def set(self, ref: str, secret: str) -> None:
        self.calls.append(("set", ref))
        super().set(ref, secret)

    def delete(self, ref: str) -> None:
        self.calls.append(("delete", ref))
        if self.delete_error is not None:
            raise self.delete_error
        super().delete(ref)


def test_env_only_cli_add_and_onboarding_make_zero_store_calls(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    credentials = _CountingCredentialStore()
    seen_probe_secrets: list[str] = []

    class ProbeProvider(FakeProvider):
        def __init__(self, secret: str) -> None:
            seen_probe_secrets.append(secret)

    def build_app(**kwargs):
        app = build_application(credentials=credentials, **kwargs)
        app.registry.register("openai-compatible", lambda _cfg, cred: ProbeProvider(cred))
        return app

    monkeypatch.setattr(cli_module, "build_cli_application", build_app)
    monkeypatch.setattr(
        cli_module, "_secret", lambda: pytest.fail("must not prompt when env var is set")
    )
    monkeypatch.setenv("MORROW_VOLCENGINE_API_KEY", "synthetic-env-preset")
    monkeypatch.setenv("MORROW_CUSTOM_API_KEY", "synthetic-env-custom")
    runner = CliRunner()

    preset_res = runner.invoke(
        cli_app, ["provider", "add", "--preset", "volcengine", "--state-root", str(state_root)]
    )
    assert preset_res.exit_code == 0, preset_res.output

    custom_res = runner.invoke(
        cli_app,
        [
            "provider",
            "add",
            "--name",
            "custom",
            "--adapter",
            "openai-compatible",
            "--base-url",
            "https://example.test/v1",
            "--state-root",
            str(state_root),
        ],
    )
    assert custom_res.exit_code == 0, custom_res.output
    assert credentials.calls == []
    assert seen_probe_secrets == ["synthetic-env-preset"]

    app = build_app(state_root=state_root)
    config = app.provider_service.list()
    assert config.providers["volcengine"].credential_ref is None
    assert config.providers["custom"].credential_ref is None

    # First-run onboarding path in _run_workspace also stays env-only with zero store calls.
    onboarding_root = tmp_path / "onboarding"
    onboarding_app = build_app(state_root=onboarding_root)
    project = tmp_path / "proj"
    project.mkdir()
    identity = onboarding_app.workspace_service.confirm(
        onboarding_app.workspace_service.resolve(project)
    )
    monkeypatch.setattr("morrow.interfaces.cli.typer.prompt", lambda *_args, **_kwargs: "")

    class _StopAfterOnboard(RuntimeError):
        pass

    monkeypatch.setattr(
        "morrow.bootstrap.build_session_application",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(_StopAfterOnboard()),
    )
    with pytest.raises(_StopAfterOnboard):
        cli_module._run_workspace(
            onboarding_app,
            identity,
            permission_profile=__import__(
                "morrow.core.capabilities", fromlist=["PermissionProfile"]
            ).PermissionProfile(),
        )
    assert credentials.calls == []
    assert onboarding_app.provider_service.list().providers["volcengine"].credential_ref is None

    # Explicit replace refuses before prompting when env var overrides.
    replace_res = runner.invoke(
        cli_app,
        [
            "provider",
            "configure",
            "volcengine",
            "--replace-credential",
            "--state-root",
            str(state_root),
        ],
    )
    assert replace_res.exit_code == 2
    assert "环境变量" in replace_res.output
    assert credentials.calls == []

    # Non-secret configure under env override keeps existing ref (None) and zero store calls.
    reconf_res = runner.invoke(
        cli_app,
        [
            "provider",
            "configure",
            "volcengine",
            "--base-url",
            "https://reconf.example.test/v1",
            "--state-root",
            str(state_root),
        ],
    )
    assert reconf_res.exit_code == 0, reconf_res.output
    assert credentials.calls == []
    assert (
        build_app(state_root=state_root).provider_service.provider("volcengine").base_url
        == "https://reconf.example.test/v1"
    )


def test_env_only_preset_probe_failure_does_not_commit_or_touch_store(tmp_path, monkeypatch):
    credentials = _CountingCredentialStore()
    app = build_application(state_root=tmp_path / "state", credentials=credentials)

    class BrokenProvider:
        async def complete(self, model, messages):
            del model, messages
            raise ModelProviderError(
                ModelFailure(
                    code=ModelErrorCode.AUTH,
                    origin=ModelFailureOrigin.PROVIDER,
                    message="probe auth failed",
                )
            )

    app.registry.register("openai-compatible", lambda _cfg, _cred: BrokenProvider())
    monkeypatch.setenv("MORROW_VOLCENGINE_API_KEY", "synthetic-env-secret")

    with pytest.raises(ModelProviderError):
        app.provider_service.add("volcengine", None)
    assert credentials.calls == []
    assert app.provider_service.list().providers == {}


def test_cli_configure_refuses_to_prompt_on_backend_error(tmp_path, monkeypatch):
    from morrow.core.credentials import CredentialAccessError

    state_root = tmp_path / "state"
    credentials = _CountingCredentialStore()
    app = build_application(state_root=state_root, credentials=credentials)
    app.provider_service.add_provider(
        "demo", adapter_id="openai-compatible", base_url="https://example.test", secret="stored"
    )

    class FailingStore(_CountingCredentialStore):
        def get(self, ref: str) -> str | None:
            raise CredentialAccessError("corrupt", "凭据文件损坏，请先修复")

    failing = FailingStore()
    monkeypatch.setattr(
        cli_module,
        "build_cli_application",
        lambda **kwargs: build_application(credentials=failing, **kwargs),
    )
    monkeypatch.setattr(
        cli_module, "_secret", lambda: pytest.fail("must not prompt on backend error")
    )
    monkeypatch.delenv("MORROW_DEMO_API_KEY", raising=False)
    result = CliRunner().invoke(
        cli_app, ["provider", "configure", "demo", "--state-root", str(state_root)]
    )
    assert result.exit_code == 2
    assert "凭据文件损坏" in result.output


@pytest.mark.asyncio
async def test_service_layer_rejects_secret_writes_under_env_override_and_blank_values(
    tmp_path, monkeypatch
):
    credentials = _CountingCredentialStore()
    app = build_application(state_root=tmp_path / "state", credentials=credentials)
    app.registry.register("openai-compatible", lambda _cfg, _cred: FakeProvider())
    app.registry.register("fake-adapter", lambda _cfg, _cred: FakeProvider())
    service = app.provider_service

    # Seed stored provider first.
    service.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret="old-secret"
    )
    old_ref = service.provider("demo").credential_ref.ref
    service.add_model("demo", "m")
    credentials.calls.clear()

    # Blank secret rejected across all write paths.
    for call in (
        lambda: service.add_provider(
            "blank", adapter_id="fake-adapter", base_url="https://example.test", secret="   "
        ),
        lambda: service.configure_saved("demo", secret="  "),
    ):
        with pytest.raises(ValueError, match="凭据不能为空"):
            call()
    with pytest.raises(ValueError, match="凭据不能为空"):
        await service.configure_async("demo", secret="  ")
    with pytest.raises(ValueError, match="凭据不能为空"):
        await service.add_async("volcengine", "   ")
    assert credentials.calls == []

    # Under env override, all four write entry points reject explicit secret even without flag.
    monkeypatch.setenv("MORROW_DEMO_API_KEY", "synthetic-env-demo")
    monkeypatch.setenv("MORROW_VOLCENGINE_API_KEY", "synthetic-env-volc")
    with pytest.raises(ValueError, match="环境变量"):
        service.configure_saved("demo", secret="new")
    with pytest.raises(ValueError, match="环境变量"):
        await service.configure_async("demo", secret="new", replace_credential=False)
    with pytest.raises(ValueError, match="环境变量"):
        await service.add_async("volcengine", "new")
    monkeypatch.setenv("MORROW_FRESH_API_KEY", "synthetic-env-fresh")
    with pytest.raises(ValueError, match="环境变量"):
        service.add_provider(
            "fresh", adapter_id="fake-adapter", base_url="https://example.test", secret="new"
        )
    assert credentials.calls == []

    # Non-secret updates remain allowed and preserve the old credential_ref.
    service.configure_saved("demo", base_url="https://new.example.test")
    await service.configure_async("demo", base_url="https://newer.example.test")
    assert service.provider("demo").credential_ref.ref == old_ref
    assert service.provider("demo").base_url == "https://newer.example.test"
    assert credentials.calls == []

    # Reconfiguring an existing provider with preset env-only preserves existing credential_ref.
    monkeypatch.delenv("MORROW_VOLCENGINE_API_KEY")
    await service.add_async("volcengine", "stored-volc")
    volc_ref = service.provider("volcengine").credential_ref.ref
    credentials.calls.clear()
    monkeypatch.setenv("MORROW_VOLCENGINE_API_KEY", "synthetic-env-volc")
    await service.add_async("volcengine", None)
    assert service.provider("volcengine").credential_ref.ref == volc_ref
    assert credentials.calls == []


@pytest.mark.asyncio
async def test_rotation_compensation_and_uncertain_commit_preserve_published_refs(
    tmp_path, monkeypatch
):
    import asyncio

    credentials = _CountingCredentialStore()
    app = build_application(state_root=tmp_path / "state", credentials=credentials)
    app.registry.register("fake-adapter", lambda _cfg, _cred: FakeProvider())
    service = app.provider_service
    service.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret="old-secret"
    )
    old_ref = service.provider("demo").credential_ref.ref
    service.add_model("demo", "m")

    # 1. Probe failure compensates new_ref only, never old_ref; delete failure does not mask.
    class FailingProbe:
        async def complete(self, model, messages):
            del model, messages
            raise ModelProviderError(
                ModelFailure(
                    code=ModelErrorCode.AUTH,
                    origin=ModelFailureOrigin.PROVIDER,
                    message="probe auth failed",
                )
            )

    app.registry.register("fake-adapter", lambda _cfg, _cred: FailingProbe())
    credentials.delete_error = RuntimeError("cleanup failed")
    with pytest.raises(ModelProviderError):
        await service.configure_async("demo", secret="new-1")
    credentials.delete_error = None
    assert service.provider("demo").credential_ref.ref == old_ref
    assert credentials.get(old_ref) == "old-secret"

    # 2. Cancellation during probe compensates new_ref only.
    entered = asyncio.Event()

    class HangingProbe:
        async def complete(self, model, messages):
            del model, messages
            entered.set()
            await asyncio.Event().wait()

    app.registry.register("fake-adapter", lambda _cfg, _cred: HangingProbe())
    credentials.calls.clear()
    task = asyncio.create_task(service.configure_async("demo", secret="new-cancel"))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    new_sets = [ref for op, ref in credentials.calls if op == "set"]
    assert len(new_sets) == 1 and new_sets[0] != old_ref
    assert credentials.get(new_sets[0]) is None
    assert credentials.get(old_ref) == "old-secret"

    # 3. Confirmed REVISION_CONFLICT deletes new_ref only.
    app.registry.register("fake-adapter", lambda _cfg, _cred: FakeProvider())
    original_update = app.global_store.update
    monkeypatch.setattr(
        app.global_store,
        "update",
        lambda *_a, **_kw: StateWriteResult(status=StateWriteStatus.REVISION_CONFLICT, revision=99),
    )
    credentials.calls.clear()
    with pytest.raises(ProviderControlConflict):
        await service.configure_async("demo", secret="new-conflict")
    conflict_sets = [ref for op, ref in credentials.calls if op == "set"]
    assert len(conflict_sets) == 1
    assert credentials.get(conflict_sets[0]) is None
    assert credentials.get(old_ref) == "old-secret"

    # 4. Uncertain commit (published_durability_unconfirmed) preserves new_ref.
    monkeypatch.setattr(
        app.global_store,
        "update",
        lambda *_a, **_kw: StateWriteResult(
            status=StateWriteStatus.FAILED, error="published_durability_unconfirmed"
        ),
    )
    credentials.calls.clear()
    with pytest.raises(ValueError, match="新凭据引用已保留"):
        service.configure_saved("demo", secret="new-uncertain")
    uncertain_sets = [ref for op, ref in credentials.calls if op == "set"]
    assert len(uncertain_sets) == 1
    assert credentials.get(uncertain_sets[0]) == "new-uncertain"
    assert not any(op == "delete" for op, _ in credentials.calls)
    monkeypatch.setattr(app.global_store, "update", original_update)


@pytest.mark.parametrize("stage", ["replace", "directory_fsync"])
def test_credential_compensation_tracks_real_yaml_publication(tmp_path, monkeypatch, stage):
    monkeypatch.delenv("MORROW_DEMO_API_KEY", raising=False)
    app = _app(tmp_path)
    svc = app.provider_service
    svc.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret="one"
    )
    old = svc.provider("demo").credential_ref

    def fail(point):
        if point == stage:
            raise OSError("injected")

    app.global_store.preference_store.failure_injector = fail
    with pytest.raises(ValueError) as error:
        svc.configure_saved("demo", secret="two")
    current = svc.provider("demo").credential_ref
    assert app.credentials.get(old.ref) == "one"
    if stage == "directory_fsync":
        assert "新凭据引用已保留" in str(error.value)
        assert current != old
        assert app.credentials.get(current.ref) == "two"
    else:
        assert current == old
        assert len(app.credentials._values) == 1


async def test_configure_without_models_never_writes_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("MORROW_DEMO_API_KEY", raising=False)
    app = _app(tmp_path)
    svc = app.provider_service
    svc.add_provider("demo", adapter_id="fake-adapter", base_url="https://example.test")
    with pytest.raises(ValueError, match="请先添加模型"):
        await svc.configure_async("demo", secret="fixture", replace_credential=True)
    assert not app.credentials._values
    assert svc.provider("demo").credential_ref is None


def test_save_rechecks_revision_after_credential_write(tmp_path, monkeypatch):
    monkeypatch.delenv("MORROW_DEMO_API_KEY", raising=False)
    app = _app(tmp_path)
    svc = app.provider_service
    svc.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret="old"
    )
    revision = svc.list().revision
    original = svc.provider("demo").credential_ref
    save = app.credentials.set
    written = []

    def concurrent_update(ref, secret):
        save(ref, secret)
        written.append(ref)
        svc.configure_saved("demo", base_url="https://updated.test")

    monkeypatch.setattr(app.credentials, "set", concurrent_update)
    with pytest.raises(ProviderControlConflict):
        svc.configure_saved("demo", secret="replacement", expected_revision=revision)
    assert len(written) == 1
    assert app.credentials.get(written[0]) is None
    assert svc.provider("demo").base_url == "https://updated.test"
    assert svc.provider("demo").credential_ref == original
    assert app.credentials.get(original.ref) == "old"
    with pytest.raises(ProviderControlConflict):
        svc.configure_saved("demo", secret="stale", expected_revision=revision)
    assert len(written) == 1
