"""GUI control projection and split-phase, explicit Provider probes.

Only execute_probe runs away from the Core owner. Its immutable input carries
no store handle; credentials never enter responses, receipts or event payloads.
"""

from dataclasses import dataclass, field
from typing import Literal

from morrow.adapters.credentials.environment import environment_credential
from morrow.adapters.registry import PRESETS
from morrow.core.agent_runs import exact_model_capabilities
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.credentials import CredentialAccessError
from morrow.core.models import CredentialRef, ModelRef
from morrow.core.preference_documents import GlobalConfig


@dataclass(frozen=True, repr=False)
class ProviderProbeInput:
    provider_id: str
    operation: Literal["test", "discover"]
    current: GlobalConfig
    registry: object = field(repr=False)
    credential_ref: CredentialRef | None = field(repr=False)
    credentials: object = field(repr=False)


@dataclass(frozen=True, repr=False)
class ProviderProbe:
    provider_id: str
    operation: Literal["test", "discover"]
    current: GlobalConfig
    registry: object = field(repr=False)
    credential: str = field(repr=False)


def require_revision(service, revision):
    current = service.list()
    if current.revision != revision:
        raise ApplicationError(ApplicationErrorCode.CONFLICT, "配置已变化，请刷新后重试")
    return current


def settings_view(service, *, credential_store: dict[str, object] | None = None):
    current = service.list()
    view = {
        "revision": current.revision,
        "active_model": current.active_model.model_dump() if current.active_model else None,
        "adapters": list(service.registry.catalog()),
        "presets": list(PRESETS.values()),
        "providers": [
            {
                "provider_id": pid,
                "adapter": config.adapter,
                "base_url": config.base_url,
                "credential_status": service.credential_status(pid, config),
                "models": [
                    {
                        "model_id": mid,
                        "api_model_id": model.api_model_id,
                        "effective_capabilities": exact_model_capabilities(
                            config.adapter,
                            service.registry.capabilities(config.adapter),
                            ModelRef(provider_id=pid, model_id=mid),
                            model.capabilities,
                        ).model_dump(mode="json"),
                        "capabilities": model.capabilities.model_dump(mode="json")
                        if model.capabilities
                        else None,
                    }
                    for mid, model in sorted(config.models.items())
                ],
                "last_test": config.last_test.model_dump(mode="json") if config.last_test else None,
            }
            for pid, config in sorted(current.providers.items())
        ],
    }
    if credential_store is not None:
        view["credential_store"] = credential_store
    return view


def prepare_probe_input(service, provider_id, operation, expected_revision) -> ProviderProbeInput:
    current = require_revision(service, expected_revision)
    config = current.providers.get(provider_id)
    if config is None:
        raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Provider 不存在")
    if operation == "test" and not config.models:
        raise ApplicationError(ApplicationErrorCode.INVALID, "请先添加模型")
    return ProviderProbeInput(
        provider_id,
        operation,
        current,
        service.registry,
        config.credential_ref,
        service.credentials,
    )


def read_probe_credential(spec: ProviderProbeInput) -> str:
    """Pure credential I/O safe to run on a blocking executor thread."""

    configured = environment_credential(spec.provider_id)
    if configured:
        return configured
    if spec.credential_ref is None:
        raise ApplicationError(ApplicationErrorCode.INVALID, "请先配置 Provider 凭据")
    try:
        credential = spec.credentials.get(spec.credential_ref.ref)
    except CredentialAccessError as exc:
        status = (
            ApplicationErrorCode.BUSY if exc.code == "locked" else ApplicationErrorCode.UNAVAILABLE
        )
        raise ApplicationError(status, exc.message) from None
    if not credential:
        raise ApplicationError(ApplicationErrorCode.INVALID, "请先配置 Provider 凭据")
    return credential


def prepare_probe(service, provider_id, operation, expected_revision):
    spec = prepare_probe_input(service, provider_id, operation, expected_revision)
    credential = read_probe_credential(spec)
    return ProviderProbe(spec.provider_id, spec.operation, spec.current, spec.registry, credential)


async def execute_probe(probe):
    import asyncio

    if probe.operation == "test":
        from morrow.services.provider import test_connection

        return await test_connection(
            probe.registry, probe.current, probe.provider_id, probe.credential
        )
    try:
        async with asyncio.timeout(30):
            return await probe.registry.discover_models(
                probe.current.providers[probe.provider_id], probe.credential
            )
    except Exception:
        raise ApplicationError(
            ApplicationErrorCode.INVALID, "模型发现失败，请检查连接后重试"
        ) from None


def finish_probe(service, probe, result, *, credential_store: dict[str, object] | None = None):

    current = require_revision(service, probe.current.revision)
    config = current.providers[probe.provider_id]
    if probe.operation == "test":
        updated = config.model_copy(update={"last_test": result})
    else:
        if not result:
            raise ApplicationError(ApplicationErrorCode.INVALID, "未发现可用模型，配置未修改")
        try:
            models = service.merge_discovered_models(config, result)
        except ValueError:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "发现的模型能力与适配器不兼容"
            ) from None
        updated = config.model_copy(update={"models": models})
    service._commit(
        current,
        lambda value: value.model_copy(
            update={"providers": {**value.providers, probe.provider_id: updated}}
        ),
    )
    return settings_view(service, credential_store=credential_store)
