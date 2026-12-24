"""Authenticated Provider controls; keys have a separate write-only endpoint."""

import asyncio
from contextlib import contextmanager
from typing import Literal

from pydantic import Field, SecretStr
from starlette.responses import JSONResponse
from starlette.routing import Route

from morrow.application.providers.control import (
    IncompatibleGeneration,
    ProviderControlConflict,
    ProviderControlError,
)
from morrow.application.providers.settings import (
    ProviderProbe,
    execute_probe,
    finish_probe,
    prepare_probe_input,
    read_probe_credential,
    require_revision,
    settings_view,
)
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.credentials import CredentialAccessError
from morrow.core.models import ModelCapabilityOverrides, ProtocolModel


class RevisionRequest(ProtocolModel):
    expected_revision: int = Field(ge=0, strict=True)


class ProviderAddRequest(RevisionRequest):
    provider_id: str = Field(min_length=1, max_length=64)
    adapter_id: str = Field(min_length=1, max_length=128)
    base_url: str = Field(min_length=1, max_length=2048)


class PresetRequest(RevisionRequest):
    preset_id: str = Field(min_length=1, max_length=128)


class ProviderConfigureRequest(RevisionRequest):
    base_url: str = Field(min_length=1, max_length=2048)


class CredentialRequest(RevisionRequest):
    secret: SecretStr = Field(min_length=1, max_length=16384, repr=False)


class ModelRequest(RevisionRequest):
    model_id: str = Field(min_length=1, max_length=128)
    api_model_id: str | None = Field(default=None, min_length=1, max_length=256)
    capabilities: ModelCapabilityOverrides | None = None


class ModelActionRequest(RevisionRequest):
    reset_generation: bool = Field(default=False, strict=True)
    model_id: str = Field(min_length=1, max_length=128)
    action: Literal["use", "remove"]


def provider_routes(host, parse):
    probes = asyncio.Semaphore(2)

    def service():
        return host.context.application.provider_service

    def credential_store_info():
        app = host.context.application
        return {
            "backend": app.credential_backend,
            "env_override": app.credential_env_override,
        }

    def changed():
        registry = host.context.workspaces
        contexts = registry.contexts.values() if registry is not None else (host.context,)
        for c in contexts:
            c.emitter.emit("capabilities.changed", "workspace", c.workspace_id, {})
            asyncio.get_running_loop().call_soon(c.workflow_drivers.reconcile)
            for sid in tuple(c.chat.streams.states):
                c.chat.streams.changed(sid)

    @contextmanager
    def control_errors():
        try:
            yield
        except ProviderControlConflict:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT, "配置已变化，请刷新后重试"
            ) from None
        except IncompatibleGeneration as exc:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                str(exc),
                details={"reason": "incompatible_generation"},
            ) from None
        except CredentialAccessError as exc:
            status = (
                ApplicationErrorCode.BUSY
                if exc.code == "locked"
                else ApplicationErrorCode.UNAVAILABLE
            )
            raise ApplicationError(status, exc.message) from None
        except ProviderControlError as exc:
            raise ApplicationError(ApplicationErrorCode.INVALID, str(exc)) from None

    def apply(body, action):
        svc = service()
        require_revision(svc, body.expected_revision)
        with control_errors():
            action(svc)
        changed()
        return settings_view(svc, credential_store=credential_store_info())

    async def catalog(request):
        return JSONResponse(
            await host.execute_query(
                lambda: settings_view(service(), credential_store=credential_store_info())
            )
        )

    async def add(request):
        body = await parse(request, ProviderAddRequest)
        return JSONResponse(
            await host.execute_command(
                lambda: apply(
                    body,
                    lambda s: s.add_provider(
                        body.provider_id, adapter_id=body.adapter_id, base_url=body.base_url
                    ),
                )
            )
        )

    async def preset(request):
        body = await parse(request, PresetRequest)
        return JSONResponse(
            await host.execute_command(
                lambda: apply(body, lambda s: s.add_preset_saved(body.preset_id))
            )
        )

    async def configure(request):
        body = await parse(request, ProviderConfigureRequest)
        return JSONResponse(
            await host.execute_command(
                lambda: apply(
                    body,
                    lambda s: s.configure_saved(
                        request.path_params["provider_id"], base_url=body.base_url
                    ),
                )
            )
        )

    async def credential(request):
        body = await parse(request, CredentialRequest)

        # No command receipt or request digest includes a secret, even on failure.
        async def write():
            svc = service()
            # This service operation touches only the credential store and versioned YAML.
            # Keep its compensating delete off-loop too. Publication checks the revision
            # under the YAML lock after the potentially interactive Keyring write.
            with control_errors():
                await asyncio.to_thread(
                    svc.configure_saved,
                    request.path_params["provider_id"],
                    secret=body.secret.get_secret_value(),
                    expected_revision=body.expected_revision,
                )
            changed()

        await host.execute_command(write)
        return JSONResponse({"saved": True}, headers={"Cache-Control": "no-store"})

    async def remove(request):
        body = await parse(request, RevisionRequest)
        return JSONResponse(
            await host.execute_command(
                lambda: apply(body, lambda s: s.remove_provider(request.path_params["provider_id"]))
            )
        )

    async def model_add(request):
        body = await parse(request, ModelRequest)
        return JSONResponse(
            await host.execute_command(
                lambda: apply(
                    body,
                    lambda s: (
                        s.configure_model
                        if request.url.path.endswith("/configure-model")
                        else s.add_model
                    )(
                        request.path_params["provider_id"],
                        body.model_id,
                        api_model_id=body.api_model_id,
                        capabilities=body.capabilities,
                    ),
                )
            )
        )

    async def model_action(request):
        body = await parse(request, ModelActionRequest)
        return JSONResponse(
            await host.execute_command(
                lambda: apply(
                    body,
                    lambda s: (
                        s.use_model(
                            request.path_params["provider_id"],
                            body.model_id,
                            reset_generation=body.reset_generation,
                        )
                        if body.action == "use"
                        else s.remove_model(request.path_params["provider_id"], body.model_id)
                    ),
                )
            )
        )

    def prepare_input(request, body):
        context = host.context
        registry = context.workspaces
        binding = None
        # Explicit aliases already bind via WorkspacePreparation. A global
        # probe can start without a workspace, but must detect replacement of
        # a startup runtime that was present when the probe began.
        if (
            "workspace_id" not in request.path_params
            and registry is not None
            and context.workspace_id in registry.contexts
        ):
            binding = registry.binding(context.workspace_id)
        spec = prepare_probe_input(
            service(),
            request.path_params["provider_id"],
            request.path_params["operation"],
            body.expected_revision,
        )
        return spec, binding

    def verify_probe_state(spec, binding):
        if binding is not None:
            host.context.workspaces.require_binding(binding)
        require_revision(service(), spec.current.revision)

    def finish_and_notify(prepared, result, binding):
        if binding is not None:
            host.context.workspaces.require_binding(binding)
        value = finish_probe(service(), prepared, result, credential_store=credential_store_info())
        changed()
        return value

    async def probe(request):
        if request.path_params["operation"] not in {"test", "discover"}:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "操作不存在")
        body = await parse(request, RevisionRequest)
        if probes.locked():
            raise ApplicationError(ApplicationErrorCode.BUSY, "已有连接检查，请稍后重试")
        async with probes:
            spec, binding = await host.execute_query(lambda: prepare_input(request, body))
            credential_value = await host.execute_query(
                lambda: read_probe_credential(spec), blocking=True
            )
            await host.execute_query(lambda: verify_probe_state(spec, binding))
            prepared = ProviderProbe(
                spec.provider_id,
                spec.operation,
                spec.current,
                spec.registry,
                credential_value,
            )
            result = await execute_probe(prepared)
            return JSONResponse(
                await host.execute_command(lambda: finish_and_notify(prepared, result, binding))
            )

    root = "/v1/providers"
    return [
        Route(root, catalog),
        Route(root, add, methods=["POST"]),
        Route(root + "/presets", preset, methods=["POST"]),
        Route(root + "/{provider_id}/configure", configure, methods=["POST"]),
        Route(root + "/{provider_id}/credentials", credential, methods=["POST"]),
        Route(root + "/{provider_id}/remove", remove, methods=["POST"]),
        Route(root + "/{provider_id}/models", model_add, methods=["POST"]),
        Route(root + "/{provider_id}/configure-model", model_add, methods=["POST"]),
        Route(root + "/{provider_id}/model", model_action, methods=["POST"]),
        Route(root + "/{provider_id}/{operation}", probe, methods=["POST"]),
    ]
