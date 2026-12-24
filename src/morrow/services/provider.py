"""Provider onboarding and local provider/model management."""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass
from typing import Literal

from morrow.adapters.credentials.environment import environment_credential
from morrow.adapters.registry import PRESETS, AdapterRegistry
from morrow.application.providers.control import ProviderControlMixin
from morrow.core.credentials import (
    VALID_CREDENTIAL_BACKENDS,
    CredentialAccessError,
    CredentialSource,
)
from morrow.core.models import (
    CredentialRef,
    LastTestResult,
    Message,
    ModelErrorCode,
    ModelProviderError,
    ModelRef,
    ProviderConfig,
    ProviderModelConfig,
    StateLoadStatus,
    UserMessage,
    provider_error_message,
)
from morrow.core.preference_documents import GlobalConfig
from morrow.core.providers import validate_base_url

CredentialStatus = Literal["available", "unchecked", "missing"]


@dataclass(frozen=True)
class CredentialInspection:
    available: bool
    code: str
    message: str = ""


@dataclass(frozen=True)
class ProviderCatalogSnapshot:
    """Read-only Provider facts safe for an interface projection boundary."""

    config: GlobalConfig
    credential_statuses: tuple[tuple[str, CredentialStatus], ...]


def probe_model(current, provider_id):
    active = current.active_model
    if active and active.provider_id == provider_id:
        return active
    models = current.providers[provider_id].models
    if not models:
        raise ValueError("请先添加模型再测试或更新 Provider")
    return ModelRef(provider_id=provider_id, model_id=next(iter(models)))


async def complete_probe(registry, config, credential, model):
    """A probe owns its short-lived client, including on cancellation."""
    provider = registry.create(config, credential)
    try:
        async with asyncio.timeout(30):
            await provider.complete(model, ProviderService._probe_messages())
    finally:
        close = getattr(provider, "aclose", None)
        if close is not None:
            await close()


async def test_connection(registry, current, provider_id, credential):
    model = probe_model(current, provider_id)
    try:
        await complete_probe(registry, current.providers[provider_id], credential, model)
    except Exception as exc:
        code = ModelErrorCode.INTERNAL
        if isinstance(exc, ModelProviderError):
            code = exc.code
        elif isinstance(exc, TimeoutError):
            code = ModelErrorCode.TIMEOUT
        return LastTestResult(
            ok=False, model_id=model.model_id, error_code=code, message=provider_error_message(code)
        )
    return LastTestResult(ok=True, model_id=model.model_id)


class ProviderService(ProviderControlMixin):
    def __init__(self, global_store, credentials, registry: AdapterRegistry) -> None:
        self.global_store = global_store
        self.credentials = credentials
        self.registry = registry

    def resolve_run_credential(
        self, provider_id: str, credential_ref
    ) -> tuple[str | None, CredentialSource | None]:
        """Resolve a value and its non-sensitive source together for a new run."""

        configured = environment_credential(provider_id)
        if configured:
            return configured, "environment"
        if credential_ref is None:
            return None, None
        credential = self.credentials.get(credential_ref.ref)
        return credential, self.credentials.source

    def resolve_frozen_credential(
        self, provider_id: str, credential_ref, *, source: CredentialSource
    ) -> str | None:
        """Read only the frozen source; never probe or fall back across backends."""

        if source == "environment":
            return environment_credential(provider_id)
        if source not in VALID_CREDENTIAL_BACKENDS:
            raise CredentialAccessError("invalid_snapshot", "运行凭据来源无效")
        if credential_ref is None:
            raise CredentialAccessError("invalid_snapshot", "运行凭据来源与引用不匹配")
        current_source = self.credentials.source
        if current_source != source:
            raise CredentialAccessError(
                "backend_mismatch",
                f"当前凭据后端为 {current_source}，但此运行需要 {source}；"
                f"请切回 {source} 并重启 Core 后重试",
            )
        return self.credentials.get(credential_ref.ref)

    def _read_credential(self, provider_id: str, credential_ref) -> str | None:
        try:
            credential, _source = self.resolve_run_credential(provider_id, credential_ref)
            return credential
        except CredentialAccessError as exc:
            raise ValueError(exc.message) from None

    def inspect_credential(self, provider_id: str) -> CredentialInspection:
        config = self.provider(provider_id)
        try:
            secret, _source = self.resolve_run_credential(provider_id, config.credential_ref)
        except CredentialAccessError as exc:
            return CredentialInspection(available=False, code=exc.code, message=exc.message)
        if secret:
            return CredentialInspection(available=True, code="available")
        return CredentialInspection(available=False, code="missing", message="凭据不可用")

    def credential_status(
        self, provider_id: str, config: ProviderConfig | None = None
    ) -> CredentialStatus:
        """Return lightweight credential state without touching any persistent backend."""

        if environment_credential(provider_id):
            return "available"
        target = config if config is not None else self.provider(provider_id)
        return "unchecked" if target.credential_ref is not None else "missing"

    def credential_available(self, provider_id: str) -> bool:
        return self.inspect_credential(provider_id).available

    def _ref(self, provider_id: str) -> CredentialRef:
        return CredentialRef(ref=f"provider:{provider_id}:{secrets.token_hex(16)}")

    @staticmethod
    def _probe_messages() -> list[Message]:
        return [UserMessage(content="请回复：连接测试成功。")]

    async def add_async(
        self, preset_id: str, secret: str | None = None, *, activate_if_empty: bool = True
    ) -> ModelRef:
        preset = PRESETS.get(preset_id)
        if not preset:
            raise ValueError(f"未知 Provider 预设: {preset_id}")
        provider_id = preset["provider_id"]
        model_id = preset["model_id"]
        current = self.list()
        existing = current.providers.get(provider_id)
        models = {**(existing.models if existing else {})}
        models[model_id] = ProviderModelConfig(api_model_id=preset["api_model_id"])
        adapter_id = preset["adapter"]
        if not self.registry.contains(adapter_id):
            raise ValueError(f"未注册 Adapter: {adapter_id}")
        new_ref = None
        if secret is not None:
            self._validate_secret_write(provider_id, secret)
            new_ref = self._ref(provider_id)
            credential_ref = new_ref
            probe_secret = secret
        else:
            env_secret = environment_credential(provider_id)
            if not env_secret:
                raise ValueError("凭据不能为空")
            credential_ref = existing.credential_ref if existing else None
            probe_secret = env_secret
        config = ProviderConfig(
            adapter=adapter_id,
            base_url=preset["base_url"],
            credential_ref=credential_ref,
            models=models,
        )
        if new_ref is not None:
            self.credentials.set(new_ref.ref, probe_secret)
        try:
            model = ModelRef(provider_id=provider_id, model_id=model_id)
            # Explicit test before publishing usable configuration.
            await complete_probe(self.registry, config, probe_secret, model)
        except (Exception, asyncio.CancelledError):
            if new_ref is not None:
                self._safe_delete_unpublished(new_ref.ref)
            raise
        existing_active = current.active_model
        self._commit_with_new_ref(
            current,
            provider_id,
            new_ref,
            lambda value: value.model_copy(
                update={
                    "providers": {
                        **value.providers,
                        provider_id: config.model_copy(
                            update={"last_test": LastTestResult(ok=True, model_id=model.model_id)}
                        ),
                    },
                    "active_model": existing_active
                    if existing_active or not activate_if_empty
                    else model,
                }
            ),
        )
        return model

    def add(
        self, preset_id: str, secret: str | None = None, *, activate_if_empty: bool = True
    ) -> ModelRef:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(
                self.add_async(preset_id, secret, activate_if_empty=activate_if_empty)
            )
        raise RuntimeError("在异步上下文中请使用 add_async")

    async def configure_async(
        self,
        provider_id: str,
        *,
        secret: str | None = None,
        base_url: str | None = None,
        replace_credential: bool = False,
    ) -> None:
        current = self.list()
        old = current.providers.get(provider_id)
        if not old:
            raise ValueError(f"未知 Provider: {provider_id}")
        next_base_url = old.base_url
        if base_url is not None:
            next_base_url = validate_base_url(base_url)
        next_config = old.model_copy(update={"base_url": next_base_url})
        new_ref = None
        credential = None
        if replace_credential and environment_credential(provider_id):
            raise ValueError("环境变量凭据正在生效；请先取消该环境变量再替换凭据")
        if replace_credential and secret is None:
            raise ValueError("替换凭据需要新的隐藏凭据值")
        model = probe_model(current, provider_id)
        if secret is not None:
            self._validate_secret_write(provider_id, secret)
            new_ref = self._ref(provider_id)
            self.credentials.set(new_ref.ref, secret)
            next_config = next_config.model_copy(update={"credential_ref": new_ref})
            credential = secret
        else:
            credential = self._read_credential(provider_id, old.credential_ref)
        if not credential:
            raise ValueError("Provider 凭据不可用")
        try:
            await complete_probe(self.registry, next_config, credential, model)
            next_config = next_config.model_copy(
                update={"last_test": LastTestResult(ok=True, model_id=model.model_id)}
            )
        except (Exception, asyncio.CancelledError):
            if new_ref is not None:
                self._safe_delete_unpublished(new_ref.ref)
            raise
        self._commit_with_new_ref(
            current,
            provider_id,
            new_ref,
            lambda value: value.model_copy(
                update={"providers": {**value.providers, provider_id: next_config}}
            ),
        )

    def configure(
        self,
        provider_id: str,
        *,
        secret: str | None = None,
        base_url: str | None = None,
        replace_credential: bool = False,
    ) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(
                self.configure_async(
                    provider_id,
                    secret=secret,
                    base_url=base_url,
                    replace_credential=replace_credential,
                )
            )
            return
        raise RuntimeError("在异步上下文中请使用 configure_async")

    async def test_async(self, provider_id: str) -> LastTestResult:
        current = self.list()
        config = current.providers.get(provider_id)
        if not config:
            raise ValueError(f"未知 Provider: {provider_id}")
        credential = self._read_credential(provider_id, config.credential_ref)
        if not credential:
            raise ValueError("Provider 凭据不可用")
        if not config.models:
            raise ValueError("Provider 尚未配置模型")
        result = await test_connection(self.registry, current, provider_id, credential)
        updated = self.global_store.update(
            lambda value: value.model_copy(
                update={
                    "providers": {
                        **value.providers,
                        provider_id: value.providers[provider_id].model_copy(
                            update={"last_test": result}
                        ),
                    }
                }
            ),
            expected_revision=current.revision,
        )
        if updated.status.value != "ok":
            raise RuntimeError(updated.error or updated.status.value)
        return result

    def test(self, provider_id: str) -> LastTestResult:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.test_async(provider_id))
        raise RuntimeError("在异步上下文中请使用 test_async")

    def list(self) -> GlobalConfig:
        result = self.global_store.load()
        if result.status is StateLoadStatus.OK:
            return result.value if result.value is not None else GlobalConfig()
        path = getattr(getattr(self.global_store, "preference_store", None), "global_path", None)
        location = f" ({path})" if path is not None else ""
        raise ValueError(
            f"全局配置不可用{location}: {result.status.value}: {result.error or 'unknown error'}"
        )

    def catalog_snapshot(self) -> ProviderCatalogSnapshot:
        config = self.list()
        return ProviderCatalogSnapshot(
            config=config,
            credential_statuses=tuple(
                (provider_id, self.credential_status(provider_id, provider))
                for provider_id, provider in sorted(config.providers.items())
            ),
        )

    def current_model(self) -> ModelRef | None:
        return self.list().active_model

    def provider(self, provider_id: str) -> ProviderConfig:
        config = self.list().providers.get(provider_id)
        if not config:
            raise ValueError(f"未知 Provider: {provider_id}")
        return config

    async def model_input(self, model=None):
        """Resolve on the worker only when the selected backend may prompt."""
        config = self.list()
        model = model or config.active_model
        if model is None:
            raise ValueError("尚未配置 active_model")
        provider = config.providers.get(model.provider_id)
        if provider is None or model.model_id not in provider.models:
            raise ValueError("Provider model is unavailable")
        if self.credentials.source == "keyring":
            credential = await asyncio.to_thread(
                self._read_credential, model.provider_id, provider.credential_ref
            )
            if self.list().revision != config.revision:
                raise ValueError("读取凭据期间配置已变化，请重试")
        else:
            credential = self._read_credential(model.provider_id, provider.credential_ref)
        if not credential:
            raise ValueError("Provider 凭据不可用")
        return provider, model, credential

    async def build_active_async(self):
        config, model, credential = await self.model_input()
        return self.registry.create(config, credential), model

    def build_active(self):
        config = self.list()
        if not config.active_model:
            raise ValueError("尚未配置 active_model")
        provider, credential = self.build_model(config.active_model)
        return provider, config.active_model, credential

    def build_model(self, model):
        provider_config = self.provider(model.provider_id)
        if model.model_id not in provider_config.models:
            raise ValueError("Provider model is unavailable")
        credential = self._read_credential(model.provider_id, provider_config.credential_ref)
        if not credential:
            raise ValueError("Provider 凭据不可用")
        return self.registry.create(provider_config, credential), credential
