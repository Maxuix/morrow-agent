"""Versioned Provider/Model control operations used by the CLI and composition root."""

from __future__ import annotations

from morrow.core.models import (
    ModelCapabilityOverrides,
    ModelErrorCode,
    ModelProviderError,
    ModelRef,
    ProviderConfig,
    ProviderModelConfig,
    StateLoadStatus,
    StateWriteStatus,
    provider_error_message,
)
from morrow.core.preference_documents import GlobalConfig
from morrow.core.providers import (
    validate_base_url,
    validate_model_id,
    validate_provider_id,
)


class ProviderControlError(ValueError):
    """Safe, actionable control-plane failure."""


class IncompatibleGeneration(ProviderControlError):
    """The selected model cannot inherit the configured reasoning effort."""


class ProviderControlConflict(ProviderControlError):
    """The YAML revision changed while a control operation was being committed."""


_UNCERTAIN_WRITE_ERRORS = frozenset({"published_durability_unconfirmed", "publication_unconfirmed"})


class ProviderControlMixin:
    """Mixin kept separate from preset onboarding for a small composition surface."""

    def _validate_secret_write(self, provider_id: str, secret: str | None) -> None:
        if secret is None:
            return
        from morrow.adapters.credentials.environment import environment_credential

        if environment_credential(provider_id):
            raise ProviderControlError("环境变量凭据正在生效；请先取消该环境变量再保存或替换凭据")
        if not secret.strip():
            raise ProviderControlError("凭据不能为空")

    def _safe_delete_unpublished(self, ref: str) -> None:
        try:
            self.credentials.delete(ref)
        except Exception:
            # Compensation must never mask the original probe/commit error.
            return

    def _ref_is_published(self, provider_id: str, ref: str) -> bool | None:
        try:
            loaded = self.global_store.load()
        except Exception:
            return None
        if loaded.status is not StateLoadStatus.OK or loaded.value is None:
            return None
        provider = loaded.value.providers.get(provider_id)
        if provider is None or provider.credential_ref is None:
            return False
        return provider.credential_ref.ref == ref

    def _commit(self, current: GlobalConfig, mutator) -> GlobalConfig:
        result = self.global_store.update(mutator, expected_revision=current.revision)
        if result.status is StateWriteStatus.REVISION_CONFLICT:
            raise ProviderControlConflict("配置已变化，请重新读取后重试")
        if result.status is not StateWriteStatus.OK:
            raise ProviderControlError("Provider 配置保存失败")
        return result.value

    def _commit_with_new_ref(
        self,
        current: GlobalConfig,
        provider_id: str,
        new_ref,
        mutator,
    ) -> GlobalConfig:
        try:
            result = self.global_store.update(mutator, expected_revision=current.revision)
        except BaseException:
            if new_ref is not None:
                published = self._ref_is_published(provider_id, new_ref.ref)
                if published is False:
                    self._safe_delete_unpublished(new_ref.ref)
            raise
        if result.status is StateWriteStatus.OK:
            return result.value
        if result.status is StateWriteStatus.REVISION_CONFLICT:
            if new_ref is not None:
                self._safe_delete_unpublished(new_ref.ref)
            raise ProviderControlConflict("配置已变化，请重新读取后重试")
        if new_ref is not None and result.error in _UNCERTAIN_WRITE_ERRORS:
            published = self._ref_is_published(provider_id, new_ref.ref)
            if published is True:
                raise ProviderControlError(
                    "配置已发布但持久化未确认；新凭据引用已保留，请重新加载核对"
                )
            raise ProviderControlError("配置提交结果不确定；新凭据引用已保留，请重新加载核对")
        if new_ref is not None:
            self._safe_delete_unpublished(new_ref.ref)
        raise ProviderControlError("Provider 配置保存失败")

    def configure_saved(
        self,
        provider_id: str,
        *,
        base_url: str | None = None,
        secret: str | None = None,
        expected_revision: int | None = None,
    ) -> None:
        """Save desired configuration without an implicit network probe."""
        provider_id = validate_provider_id(provider_id)
        current = self.list()
        if expected_revision is not None and current.revision != expected_revision:
            raise ProviderControlConflict("配置已变化，请重新读取后重试")
        old = current.providers.get(provider_id)
        if old is None:
            raise ProviderControlError("Provider 不存在")
        updates = {"last_test": None}
        if base_url is not None:
            updates["base_url"] = validate_base_url(base_url)
        new_ref = None
        if secret is not None:
            self._validate_secret_write(provider_id, secret)
            new_ref = self._ref(provider_id)
            self.credentials.set(new_ref.ref, secret)
            updates["credential_ref"] = new_ref
        self._commit_with_new_ref(
            current,
            provider_id,
            new_ref,
            lambda value: value.model_copy(
                update={
                    "providers": {
                        **value.providers,
                        provider_id: old.model_copy(update=updates),
                    }
                }
            ),
        )
        # Keep old references: immutable AgentRuns may still need them for recovery.

    def add_preset_saved(self, preset_id: str) -> ModelRef:
        from morrow.adapters.registry import PRESETS

        preset = PRESETS.get(preset_id)
        if preset is None:
            raise ProviderControlError("Provider 预设不存在")
        current = self.list()
        provider_id = preset["provider_id"]
        old = current.providers.get(provider_id)
        if old and (old.adapter != preset["adapter"] or old.base_url != preset["base_url"]):
            raise ProviderControlError("已有 Provider 与预设配置冲突")
        config = old or ProviderConfig(adapter=preset["adapter"], base_url=preset["base_url"])
        model_id = preset["model_id"]
        if model_id in config.models:
            raise ProviderControlError("预设模型已存在")
        config = config.model_copy(
            update={
                "models": {
                    **config.models,
                    model_id: ProviderModelConfig(api_model_id=preset["api_model_id"]),
                }
            }
        )
        self._commit(
            current,
            lambda value: value.model_copy(
                update={"providers": {**value.providers, provider_id: config}}
            ),
        )
        return ModelRef(provider_id=provider_id, model_id=model_id)

    @staticmethod
    def _require_adapter(registry, adapter_id: str) -> None:
        if not adapter_id.strip():
            raise ProviderControlError("Adapter ID 不能为空")
        if not registry.contains(adapter_id):
            raise ProviderControlError(f"未注册 Adapter: {adapter_id}")

    @staticmethod
    def _require_capability_override(registry, adapter_id: str, overrides) -> None:
        if overrides is None:
            return
        if not isinstance(overrides, ModelCapabilityOverrides):
            try:
                overrides = ModelCapabilityOverrides.model_validate(overrides)
            except ValueError as exc:
                raise ProviderControlError("模型能力覆盖项无效") from exc
        if overrides.reasoning_efforts and not set(overrides.reasoning_efforts).issubset(
            registry.capabilities(adapter_id).reasoning_efforts
        ):
            raise ProviderControlError("模型思考选项不能超出 Adapter 已实现的参数")
        if overrides.tool_protocol not in (None, "none"):
            declared = registry.capabilities(adapter_id).tool_protocol
            if declared != overrides.tool_protocol:
                raise ProviderControlError("模型能力覆盖项不能发明 Adapter 不支持的工具协议")

    def add_provider(
        self,
        provider_id: str,
        *,
        adapter_id: str,
        base_url: str,
        secret: str | None = None,
    ) -> ProviderConfig:
        provider_id = validate_provider_id(provider_id)
        self._require_adapter(self.registry, adapter_id)
        try:
            base_url = validate_base_url(base_url)
        except ValueError as exc:
            raise ProviderControlError(str(exc)) from None
        current = self.list()
        if provider_id in current.providers:
            raise ProviderControlError(f"Provider 已存在: {provider_id}")
        config = ProviderConfig(adapter=adapter_id, base_url=base_url)
        credential_ref = None
        if secret is not None:
            self._validate_secret_write(provider_id, secret)
            credential_ref = self._ref(provider_id)
            config = config.model_copy(update={"credential_ref": credential_ref})
            self.credentials.set(credential_ref.ref, secret)
        self._commit_with_new_ref(
            current,
            provider_id,
            credential_ref,
            lambda value: value.model_copy(
                update={"providers": {**value.providers, provider_id: config}}
            ),
        )
        return config

    def remove_provider(self, provider_id: str) -> None:
        provider_id = validate_provider_id(provider_id)
        current = self.list()
        config = current.providers.get(provider_id)
        if config is None:
            raise ProviderControlError(f"未知 Provider: {provider_id}")
        if current.active_model and current.active_model.provider_id == provider_id:
            raise ProviderControlError("不能移除当前 active_model 所属的 Provider")
        self._commit(
            current,
            lambda value: value.model_copy(
                update={
                    "providers": {
                        key: item for key, item in value.providers.items() if key != provider_id
                    }
                }
            ),
        )
        # Removing desired configuration does not revoke immutable AgentRuns.
        # As with rotation, their frozen references must remain resolvable.

    def add_model(
        self,
        provider_id: str,
        model_id: str,
        *,
        api_model_id: str | None = None,
        capabilities: ModelCapabilityOverrides | dict | None = None,
    ) -> ModelRef:
        provider_id = validate_provider_id(provider_id)
        model_id = validate_model_id(model_id)
        api_model_id = validate_model_id(api_model_id or model_id)
        current = self.list()
        provider = current.providers.get(provider_id)
        if provider is None:
            raise ProviderControlError(f"未知 Provider: {provider_id}")
        self._require_adapter(self.registry, provider.adapter)
        self._require_capability_override(self.registry, provider.adapter, capabilities)
        parsed_capabilities = (
            capabilities
            if isinstance(capabilities, ModelCapabilityOverrides)
            else ModelCapabilityOverrides.model_validate(capabilities)
            if capabilities is not None
            else None
        )
        if model_id in provider.models:
            raise ProviderControlError(f"模型已存在: {provider_id}/{model_id}")
        next_model = ProviderModelConfig(
            api_model_id=api_model_id,
            capabilities=parsed_capabilities,
        )
        self._commit(
            current,
            lambda value: value.model_copy(
                update={
                    "providers": {
                        **value.providers,
                        provider_id: provider.model_copy(
                            update={"models": {**provider.models, model_id: next_model}}
                        ),
                    }
                }
            ),
        )
        return ModelRef(provider_id=provider_id, model_id=model_id)

    def configure_model(self, provider_id, model_id, *, api_model_id=None, capabilities=None):
        current = self.list()
        provider = current.providers.get(validate_provider_id(provider_id))
        if provider is None or model_id not in provider.models:
            raise ProviderControlError("模型不存在")
        self._require_capability_override(self.registry, provider.adapter, capabilities)
        old = provider.models[model_id]
        config = ProviderModelConfig(
            api_model_id=validate_model_id(api_model_id or old.api_model_id),
            capabilities=capabilities,
        )
        updated = provider.model_copy(
            update={"models": {**provider.models, model_id: config}, "last_test": None}
        )
        if current.active_model == ModelRef(provider_id=provider_id, model_id=model_id):
            self._validate_generation(current, current.active_model, updated)
        self._commit(
            current,
            lambda value: value.model_copy(
                update={"providers": {**value.providers, provider_id: updated}}
            ),
        )

    def remove_model(self, provider_id: str, model_id: str) -> None:
        provider_id = validate_provider_id(provider_id)
        model_id = validate_model_id(model_id)
        current = self.list()
        provider = current.providers.get(provider_id)
        if provider is None or model_id not in provider.models:
            raise ProviderControlError(f"未知模型: {provider_id}/{model_id}")
        if current.active_model == ModelRef(provider_id=provider_id, model_id=model_id):
            raise ProviderControlError("不能移除当前 active_model")
        self._commit(
            current,
            lambda value: value.model_copy(
                update={
                    "providers": {
                        **value.providers,
                        provider_id: provider.model_copy(
                            update={
                                "models": {
                                    key: item
                                    for key, item in provider.models.items()
                                    if key != model_id
                                },
                                "last_test": (
                                    provider.last_test
                                    if provider.last_test
                                    and provider.last_test.model_id not in (None, model_id)
                                    else None
                                ),
                            }
                        ),
                    }
                }
            ),
        )

    def _validate_generation(self, current, model, provider):
        from morrow.core.agent_runs import exact_model_capabilities

        generation = current.chat_settings.generation
        if not generation or not generation.reasoning_effort:
            return
        exact = exact_model_capabilities(
            provider.adapter,
            self.registry.capabilities(provider.adapter),
            model,
            provider.models[model.model_id].capabilities,
        )
        if generation.reasoning_effort not in exact.reasoning_efforts:
            raise IncompatibleGeneration("目标模型不支持全局思考参数，请先重置思考参数")

    def use_model(
        self, provider_id: str, model_id: str, *, reset_generation: bool = False
    ) -> ModelRef:
        provider_id = validate_provider_id(provider_id)
        model_id = validate_model_id(model_id)
        current = self.list()
        provider = current.providers.get(provider_id)
        if provider is None or model_id not in provider.models:
            raise ProviderControlError(f"未知模型: {provider_id}/{model_id}")
        model = ModelRef(provider_id=provider_id, model_id=model_id)
        updates = {"active_model": model}
        if reset_generation:
            updates["chat_settings"] = current.chat_settings.model_copy(update={"generation": None})
        else:
            self._validate_generation(current, model, provider)
        self._commit(current, lambda value: value.model_copy(update=updates))
        return model

    def merge_discovered_models(self, provider, discovered):
        """Discovery is additive. Deletion and mapping changes are explicit edits."""
        models = dict(provider.models)
        for item in discovered:
            if item.model_id in models:
                continue
            self._require_capability_override(self.registry, provider.adapter, item.capabilities)
            models[item.model_id] = ProviderModelConfig(
                api_model_id=item.api_model_id, capabilities=item.capabilities
            )
        return models

    async def sync_models_async(self, provider_id: str) -> tuple[ModelRef, ...]:
        provider_id = validate_provider_id(provider_id)
        current = self.list()
        provider = current.providers.get(provider_id)
        if provider is None:
            raise ProviderControlError(f"未知 Provider: {provider_id}")
        credential = self._read_credential(provider_id, provider.credential_ref)
        if not credential:
            raise ProviderControlError("Provider 凭据不可用")
        try:
            discovered = await self.registry.discover_models(provider, credential)
        except ModelProviderError as exc:
            raise ProviderControlError(provider_error_message_safe(exc.code)) from None
        except ValueError:
            raise
        except Exception:
            raise ProviderControlError("模型发现失败，请稍后重试") from None
        if not discovered:
            raise ProviderControlError("未发现可用模型，配置未修改")
        models = self.merge_discovered_models(provider, discovered)
        self._commit(
            current,
            lambda value: value.model_copy(
                update={
                    "providers": {
                        **value.providers,
                        provider_id: provider.model_copy(update={"models": models}),
                    }
                }
            ),
        )
        return tuple(
            ModelRef(provider_id=provider_id, model_id=item.model_id) for item in discovered
        )

    def sync_models(self, provider_id: str) -> tuple[ModelRef, ...]:
        import asyncio

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.sync_models_async(provider_id))
        raise RuntimeError("在异步上下文中请使用 sync_models_async")

    # Verbose aliases keep the control-plane vocabulary discoverable to callers
    # without changing the ``ProviderService.add`` preset API.
    def provider_add(self, provider_id: str, **kwargs) -> ProviderConfig:
        return self.add_provider(provider_id, **kwargs)

    def provider_remove(self, provider_id: str) -> None:
        self.remove_provider(provider_id)

    def model_add(self, provider_id: str, model_id: str, **kwargs) -> ModelRef:
        return self.add_model(provider_id, model_id, **kwargs)

    def model_remove(self, provider_id: str, model_id: str) -> None:
        self.remove_model(provider_id, model_id)

    def model_use(self, provider_id: str, model_id: str) -> ModelRef:
        return self.use_model(provider_id, model_id)

    def model_sync(self, provider_id: str) -> tuple[ModelRef, ...]:
        return self.sync_models(provider_id)


def provider_error_message_safe(code: ModelErrorCode) -> str:
    return provider_error_message(code)


__all__ = ["ProviderControlConflict", "ProviderControlError", "ProviderControlMixin"]
