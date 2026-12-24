"""Per-AgentRun preparation: frozen spec plus a composed live runtime.

This is the only cross-domain composition boundary. ``prepare_new()`` reads the
current global configuration; ``rehydrate()`` rebuilds from stored AgentRun
evidence only and never consults the current active model. Skills and MCP plug
into this seam in later subplans.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any

from morrow.adapters.registry import AdapterRegistry
from morrow.application.agent_runs.errors import AgentRunPreparationError
from morrow.application.computer_runs import PreparedComputerUseRun
from morrow.application.context import ContextBuilder
from morrow.application.mcp.runtime import PreparedMcpRun, register_mcp_tools
from morrow.core.agent_runs import (
    CredentialSource,
    ExactModelCapabilities,
    PreparedAgentRunSpec,
    ProviderRuntimeSnapshot,
    exact_model_capabilities,
)
from morrow.core.credentials import CredentialAccessError
from morrow.core.domain import AgentRunSnapshot, canonical_json_bytes, sha256_digest
from morrow.core.models import (
    CredentialRef,
    GenerationOptions,
    ModelRef,
    ProviderConfig,
    ProviderModelConfig,
    RunPolicy,
    ToolDefinition,
)
from morrow.core.preference_documents import GlobalConfig
from morrow.runtime.policy import AgentPolicy, LongHorizonPolicySettings
from morrow.runtime.tools import ToolExecutor, ToolRegistry


class ProviderUnavailableError(AgentRunPreparationError):
    """A frozen CredentialRef is not resolvable; there is no silent fallback."""


@dataclass(frozen=True, slots=True)
class PreparedAgentRunRuntime:
    """Live per-run objects; never stored in Pydantic models, SQLite or events."""

    spec: PreparedAgentRunSpec
    provider: Any
    model: ModelRef
    context_builder: ContextBuilder
    tool_executor: ToolExecutor | None
    run_policy: RunPolicy
    mcp_run: PreparedMcpRun | None = None
    agent_run_id: str | None = None
    computer_run: PreparedComputerUseRun | None = None
    owns_provider: bool = False
    code_lifecycle: object | None = None

    _closed: bool = field(default=False, init=False, compare=False, repr=False)

    def activate(self, session) -> None:
        if self.computer_run is not None and self.computer_run.activate_local is not None:
            self.computer_run.activate_local(session)

    def close(self) -> None:
        """Stop desktop admission immediately; async consumers drain with :meth:`aclose`."""
        if self.computer_run is not None:
            self.computer_run.close()

    async def aclose(self) -> None:
        """Close run resources through the ordinary loop's existing cleanup seam."""
        if self._closed:
            return
        object.__setattr__(self, "_closed", True)
        try:
            if self.mcp_run is not None:
                await self.mcp_run.pool.close()
        finally:
            try:
                if self.code_lifecycle is not None:
                    await asyncio.to_thread(self.code_lifecycle.close)
            finally:
                await self._close_remaining()

    async def _close_remaining(self):
        try:
            if self.computer_run is not None:
                await self.computer_run.aclose()
        finally:
            if self.owns_provider:
                close = getattr(self.provider, "aclose", None)
                if close is not None:
                    await close()


_cleanup_tasks: set[asyncio.Task] = set()
_failure_cleanup: ContextVar[list | None] = ContextVar("preparation_failure_cleanup", default=None)


@dataclass(frozen=True, slots=True, repr=False)
class _RunCredential:
    model: ModelRef
    revision: int | None
    ref: CredentialRef | None
    value: str | None
    source: CredentialSource | None


async def prepare_owned(
    factory, /, snapshot: AgentRunSnapshot | None = None, *, preparation=None, **kwargs
):
    """Bind synchronous construction to its async caller, including nested factories."""
    cleanup = []
    token = _failure_cleanup.set(cleanup)
    try:
        if isinstance(preparation, AgentRunPreparationService) and preparation.offload_credentials:
            resolved = await preparation.read_credential(kwargs.get("model"), snapshot)
            if resolved is not None:
                kwargs["_resolved"] = resolved
        return factory(snapshot, **kwargs) if snapshot is not None else factory(**kwargs)
    finally:
        _failure_cleanup.reset(token)
        for release in cleanup:
            task = asyncio.create_task(release())
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # The caller owns the barrier, even if cancelled during teardown.
                await task
                raise


def _discard_unpublished(provider, mcp_run, computer_run):
    """Release objects that never reached the caller of a synchronous factory."""

    async def release():
        for resource, method in (
            (computer_run, "aclose"),
            (getattr(mcp_run, "pool", None), "close"),
            (provider, "aclose"),
        ):
            close = getattr(resource, method, None)
            if close is not None:
                try:
                    async with asyncio.timeout(5):
                        await close()
                except (Exception, asyncio.CancelledError) as exc:
                    logging.getLogger(__name__).warning(
                        "preparation cleanup failed: %s", type(exc).__name__
                    )

    owner = _failure_cleanup.get()
    if owner is not None:
        owner.append(release)
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(release())
    else:
        # Compatibility for synchronous integrations inside asyncio.run. At
        # immediate loop shutdown cancellation must arrive before any close.
        async def finish():
            try:
                await asyncio.sleep(0)
            finally:
                await release()

        task = loop.create_task(finish())
        _cleanup_tasks.add(task)
        task.add_done_callback(_cleanup_tasks.discard)


def tool_schema_digest(tools: tuple[ToolDefinition, ...]) -> str:
    payload = [tool.model_dump(mode="json") for tool in tools]
    return sha256_digest(canonical_json_bytes(payload))


def run_policy_digest(run_policy: RunPolicy) -> str:
    return sha256_digest(canonical_json_bytes(run_policy.model_dump(mode="json")))


def validate_frozen_runtime_evidence(snapshot: AgentRunSnapshot) -> ProviderRuntimeSnapshot:
    """Validate the persisted provider and policy evidence without using the adapter."""
    frozen = snapshot.provider_runtime
    if frozen is None or snapshot.run_policy is None:
        raise AgentRunPreparationError("AgentRun frozen evidence is incomplete")
    if run_policy_digest(snapshot.run_policy) != snapshot.run_policy_digest:
        raise AgentRunPreparationError("AgentRun run-policy evidence is inconsistent")
    if frozen.generation_digest is not None and frozen.generation_digest != sha256_digest(
        canonical_json_bytes(frozen.generation.model_dump(mode="json"))
    ):
        raise AgentRunPreparationError("Frozen generation options are inconsistent")
    return frozen


def build_prepared_spec(
    *,
    provider_config: ProviderConfig,
    model: ModelRef,
    exact_capabilities: ExactModelCapabilities,
    config_revision: int,
    run_policy: RunPolicy,
    tools: tuple[ToolDefinition, ...],
    mcp_run_snapshot_ids: tuple[str, ...] = (),
    prompt_assembler=None,
    generation: GenerationOptions | None = None,
    settings_sources=None,
    permission_preset=None,
    credential_source: CredentialSource,
) -> PreparedAgentRunSpec:
    """Freeze the sanitized evidence one AgentRun will be rebuilt from."""
    api_model_id = provider_config.models[model.model_id].api_model_id
    frozen_ref = None if credential_source == "environment" else provider_config.credential_ref
    provider_runtime = ProviderRuntimeSnapshot(
        provider_id=model.provider_id,
        adapter_id=provider_config.adapter,
        model=model,
        api_model_id=api_model_id,
        endpoint=provider_config.base_url or None,
        credential_ref=frozen_ref,
        credential_source=credential_source,
        capabilities=exact_capabilities,
        config_revision=config_revision,
        generation=generation or GenerationOptions(),
        generation_digest=sha256_digest(
            canonical_json_bytes((generation or GenerationOptions()).model_dump(mode="json"))
        ),
        settings_sources=settings_sources or {},
        permission_preset=permission_preset,
        config_digest=sha256_digest(canonical_json_bytes(provider_config.model_dump(mode="json"))),
    )
    prompt_values = {}
    if prompt_assembler is not None:
        evidence = prompt_assembler.evidence_for()
        prompt_values = {
            "prompt_profile_id": evidence.profile_id,
            "prompt_profile_version": evidence.profile_version,
            "prompt_profile_digest": evidence.profile_digest,
            "role_prompt_digest": evidence.role_prompt_digest,
            "project_instruction_resolver_version": evidence.project_instruction_resolver_version,
            "project_instruction_sources": evidence.project_instruction_sources,
            "project_instruction_selection_digest": evidence.project_instruction_selection_digest,
        }
    return PreparedAgentRunSpec(
        provider_runtime=provider_runtime,
        run_policy=run_policy,
        run_policy_digest=run_policy_digest(run_policy),
        tool_schema_digest=tool_schema_digest(tools),
        tool_count=len(tools),
        mcp_run_snapshot_ids=mcp_run_snapshot_ids,
        **prompt_values,
    )


class AgentRunPreparationService:
    """Compose one Provider/Model/RunPolicy/ToolSet per AgentRun."""

    def __init__(
        self,
        *,
        global_store,
        attachment_resolver=None,
        registry: AdapterRegistry,
        agent_policy: AgentPolicy,
        credential_source_resolver: Callable[
            [str, CredentialRef | None], tuple[str | None, CredentialSource | None]
        ],
        frozen_credential_resolver: Callable[..., str | None],
        offload_credentials: bool = False,
        estimate_request_chars,
        estimate_request_bytes=None,
        make_estimate_request_tokens=None,
        bind_request_estimators=None,
        tool_factory: Callable[[RunPolicy], ToolExecutor | None],
        injected: PreparedAgentRunRuntime | None = None,
        workspace_id: str | None = None,
        mcp_factory: Callable[[str, RunPolicy], PreparedMcpRun | None] | None = None,
        mcp_rehydrate_factory: Callable[[AgentRunSnapshot, str], PreparedMcpRun | None]
        | None = None,
        prompt_assembler=None,
        long_horizon_settings: LongHorizonPolicySettings | None = None,
        permission_configurator=None,
        computer_factory: Callable[[str, RunPolicy], PreparedComputerUseRun | None] | None = None,
        code_lifecycle=None,
    ) -> None:
        self.global_store = global_store
        self.attachment_resolver = attachment_resolver
        self.registry = registry
        self.agent_policy = agent_policy
        self.credential_source_resolver = credential_source_resolver
        self.frozen_credential_resolver = frozen_credential_resolver
        self.offload_credentials = offload_credentials
        self.estimate_request_chars = estimate_request_chars
        self.estimate_request_bytes = estimate_request_bytes
        self.make_estimate_request_tokens = make_estimate_request_tokens
        self.bind_request_estimators = bind_request_estimators
        self.tool_factory = tool_factory
        self.main_chat_workflows = None
        self.main_chat_workflow_factory = None
        self.main_chat_toolset_version = None
        self.injected = injected
        self.workspace_id = workspace_id
        self.mcp_factory = mcp_factory
        self.mcp_rehydrate_factory = mcp_rehydrate_factory
        self.prompt_assembler = prompt_assembler
        self.long_horizon_settings = long_horizon_settings
        self.permission_configurator = permission_configurator
        self.computer_factory = computer_factory
        self.code_lifecycle = code_lifecycle

    async def read_credential(self, model, snapshot) -> _RunCredential | None:
        """Only credential I/O leaves the owner thread. Never cache a resolved value."""
        try:
            if snapshot is not None:
                frozen = validate_frozen_runtime_evidence(snapshot)
                value = await asyncio.to_thread(
                    self.frozen_credential_resolver,
                    frozen.provider_id,
                    frozen.credential_ref,
                    source=frozen.credential_source,
                )
                return _RunCredential(
                    frozen.model, None, frozen.credential_ref, value, frozen.credential_source
                )
            config = self.global_store.load().value
            if config is None or (model is None and config.active_model is None):
                return None  # Explicitly injected runtime, no configured provider.
            model = model or config.active_model
            provider = config.providers.get(model.provider_id)
            if provider is None or model.model_id not in provider.models:
                raise ProviderUnavailableError("Provider model is unavailable")
            value, source = await asyncio.to_thread(
                self.credential_source_resolver, model.provider_id, provider.credential_ref
            )
            return _RunCredential(model, config.revision, provider.credential_ref, value, source)
        except CredentialAccessError as exc:
            raise ProviderUnavailableError(exc.message) from None

    def prepare_new(
        self,
        *,
        agent_run_id: str | None = None,
        model: ModelRef | None = None,
        prompt_assembler=None,
        tool_transform=None,
        generation: GenerationOptions | None = None,
        settings_sources=None,
        permission_preset=None,
        computer_request=None,
        summary_only: bool = False,
        _resolved: _RunCredential | None = None,
    ) -> PreparedAgentRunRuntime:
        """Prepare the next new AgentRun from the current configuration.

        Reads the active model and its ProviderConfig once per run. The
        credential value is resolved here and never frozen into evidence.
        """
        loaded = self.global_store.load()
        config: GlobalConfig | None = loaded.value
        if config is None or (model is None and config.active_model is None):
            if (
                self.injected is not None
                and model is None
                and prompt_assembler is None
                and tool_transform is None
            ):
                if summary_only:
                    return self.injected
                computer_run = self._computer_run(
                    agent_run_id, self.injected.run_policy, request=computer_request
                )
                try:
                    version = self.main_chat_toolset_version
                    if computer_run is None and version is None:
                        return self.injected
                    executor = self.injected.tool_executor
                    context_builder = self.injected.context_builder
                    if computer_run is not None:
                        executor = computer_run.extend(executor)
                        context_builder = computer_run.bind_context(
                            context_builder, self.injected.spec.provider_runtime.capabilities
                        )
                    executor, version = self._with_chat_tools(executor, context_builder, version)
                    tools = executor.definitions if executor is not None else ()
                    spec = self.injected.spec.model_copy(
                        update={
                            "tool_schema_digest": tool_schema_digest(tools),
                            "tool_count": len(tools),
                            "main_chat_toolset_version": version,
                        }
                    )
                    return replace(
                        self.injected,
                        spec=spec,
                        context_builder=context_builder,
                        tool_executor=executor,
                        agent_run_id=agent_run_id,
                        computer_run=computer_run,
                    )
                except BaseException:
                    _discard_unpublished(None, None, computer_run)
                    raise
            raise ValueError("尚未配置 active_model")
        model = model or config.active_model
        prompt_assembler = prompt_assembler or self.prompt_assembler
        provider_config = config.providers.get(model.provider_id)
        if provider_config is None:
            raise ValueError(f"未知 Provider: {model.provider_id}")
        if model.model_id not in provider_config.models:
            raise ValueError(f"模型不属于 Provider: {model.model_id}")
        try:
            if _resolved is None:
                credential, credential_source = self.credential_source_resolver(
                    model.provider_id, provider_config.credential_ref
                )
            else:
                if (
                    _resolved.model != model
                    or _resolved.revision != config.revision
                    or _resolved.ref != provider_config.credential_ref
                ):
                    raise ProviderUnavailableError("Provider configuration changed during lookup")
                credential, credential_source = _resolved.value, _resolved.source
        except CredentialAccessError as exc:
            raise ValueError(exc.message) from None
        if not credential or credential_source is None:
            raise ValueError("Provider 凭据不可用")
        capabilities = self.registry.capabilities(provider_config.adapter)
        model_config = provider_config.models[model.model_id]
        exact = exact_model_capabilities(
            provider_config.adapter,
            capabilities,
            model,
            model_config.capabilities,
        )
        generation = generation or GenerationOptions()
        if (
            generation.reasoning_effort is not None
            and generation.reasoning_effort not in exact.reasoning_efforts
        ):
            raise AgentRunPreparationError(
                "Selected reasoning option is unavailable for this model"
            )
        run_policy = self.agent_policy.resolve(
            model,
            tool_protocol=exact.tool_protocol,
            multiple_tool_calls=exact.multiple_tool_calls,
            context_window_tokens=exact.context_window_tokens,
            max_output_tokens=exact.max_output_tokens,
            settings=self.long_horizon_settings,
        )
        try:
            provider = self.registry.create(provider_config, credential)
        except (KeyError, ValueError, RuntimeError):
            raise ProviderUnavailableError("Provider cannot be constructed") from None
        mcp_run = computer_run = None
        try:
            estimate_chars, estimate_bytes, estimate_tokens = self._request_estimators(
                provider, model
            )
            context_builder = ContextBuilder(
                run_policy=run_policy,
                estimate_request_chars=estimate_chars,
                estimate_request_bytes=estimate_bytes,
                estimate_request_tokens=estimate_tokens,
                attachment_resolver=self.attachment_resolver,
                input_types=exact.input_types,
                prompt_assembler=prompt_assembler,
            )
            if summary_only:
                spec = build_prepared_spec(
                    provider_config=provider_config,
                    model=model,
                    exact_capabilities=exact,
                    config_revision=loaded.revision,
                    run_policy=run_policy,
                    tools=(),
                    credential_source=credential_source,
                )
                return PreparedAgentRunRuntime(
                    spec, provider, model, context_builder, None, run_policy, owns_provider=True
                )
            if self.permission_configurator is not None:
                self.permission_configurator(permission_preset, credential)
            tool_executor = self.tool_factory(run_policy)
            if self.mcp_factory is not None and agent_run_id is not None:
                if self.workspace_id is None:
                    raise AgentRunPreparationError("MCP preparation workspace is unavailable")
                try:
                    mcp_run = self.mcp_factory(agent_run_id, run_policy)
                except AgentRunPreparationError:
                    raise
                except Exception as exc:
                    raise AgentRunPreparationError("MCP preparation failed") from exc
                tool_executor = self._merge_mcp_tools(
                    tool_executor, mcp_run, agent_run_id=agent_run_id
                )
            computer_run = self._computer_run(agent_run_id, run_policy, request=computer_request)
            if computer_run is not None:
                tool_executor = computer_run.extend(tool_executor)
                context_builder = computer_run.bind_context(context_builder, exact)
            if tool_transform is not None:
                tool_executor = tool_transform(tool_executor)
            tool_executor, toolset_version = self._with_chat_tools(
                tool_executor, context_builder, self.main_chat_toolset_version
            )
            tools = tool_executor.definitions if tool_executor is not None else ()
            spec = build_prepared_spec(
                provider_config=provider_config,
                model=model,
                exact_capabilities=exact,
                config_revision=loaded.revision,
                generation=generation,
                settings_sources=settings_sources,
                permission_preset=permission_preset,
                credential_source=credential_source,
                run_policy=run_policy,
                tools=tools,
                mcp_run_snapshot_ids=mcp_run.snapshot_ids if mcp_run is not None else (),
                prompt_assembler=prompt_assembler,
            )
            spec = spec.model_copy(update={"main_chat_toolset_version": toolset_version})
            return PreparedAgentRunRuntime(
                spec=spec,
                provider=provider,
                model=model,
                context_builder=context_builder,
                tool_executor=tool_executor,
                run_policy=run_policy,
                mcp_run=mcp_run,
                agent_run_id=agent_run_id,
                computer_run=computer_run,
                owns_provider=True,
                code_lifecycle=self.code_lifecycle,
            )
        except BaseException:
            _discard_unpublished(provider, mcp_run, computer_run)
            raise

    def _chat_workflow_service(self):
        if self.main_chat_workflows is None:
            self.main_chat_workflows = self.main_chat_workflow_factory()
        return self.main_chat_workflows

    def _with_chat_tools(self, executor, context_builder, version):
        if version is None or executor is None:
            return executor, None
        if self.main_chat_workflows is None and self.main_chat_workflow_factory is None:
            raise AgentRunPreparationError("Frozen main-chat Workflow tools are unavailable")

        def render_index(session_id, agent_run_id=None):
            return self._chat_workflow_service().render_index(session_id, agent_run_id)

        context_builder.workflow_index = render_index
        if version == "workflow-c":
            from morrow.application.workflows.tool_binding import extend_workflow_tools

            return extend_workflow_tools(executor, self._chat_workflow_service), version
        raise AgentRunPreparationError("Unsupported Workflow toolset")

    def rehydrate(
        self,
        snapshot: AgentRunSnapshot,
        *,
        agent_run_id: str | None = None,
        prompt_assembler=None,
        tool_transform=None,
        computer_request=None,
        _resolved: _RunCredential | None = None,
    ) -> PreparedAgentRunRuntime:
        """Rebuild a runtime from stored AgentRun evidence only.

        An unresolvable frozen CredentialRef makes the run unavailable instead of falling back.
        """
        if snapshot.definition_ref is not None and (
            prompt_assembler is None or tool_transform is None
        ):
            raise AgentRunPreparationError(
                "Agent definition recovery requires its published factory"
            )
        frozen = validate_frozen_runtime_evidence(snapshot)
        if frozen.generation.reasoning_effort is not None and (
            frozen.generation_digest is None
            or frozen.generation.reasoning_effort not in frozen.capabilities.reasoning_efforts
            or frozen.generation.reasoning_effort
            not in self.registry.capabilities(frozen.adapter_id).reasoning_efforts
        ):
            raise AgentRunPreparationError("Frozen generation mapping is unavailable")
        if _resolved is not None and (
            _resolved.revision is not None
            or _resolved.model != frozen.model
            or _resolved.source != frozen.credential_source
            or _resolved.ref != frozen.credential_ref
        ):
            raise ProviderUnavailableError("Frozen credential identity mismatch")
        try:
            credential = (
                _resolved.value
                if _resolved is not None
                else self.frozen_credential_resolver(
                    frozen.provider_id,
                    frozen.credential_ref,
                    source=frozen.credential_source,
                )
            )
        except CredentialAccessError as exc:
            raise ProviderUnavailableError(exc.message) from None
        if not credential:
            raise ProviderUnavailableError(
                f"frozen credential for provider {frozen.provider_id} is unavailable"
            )
        provider_config = ProviderConfig(
            adapter=frozen.adapter_id,
            base_url=frozen.endpoint or "",
            credential_ref=frozen.credential_ref,
            models={frozen.model.model_id: ProviderModelConfig(api_model_id=frozen.api_model_id)},
        )
        try:
            provider = self.registry.create(provider_config, credential)
        except (KeyError, ValueError, RuntimeError):
            raise ProviderUnavailableError("Frozen Provider cannot be constructed") from None
        mcp_run = computer_run = None
        try:
            estimate_chars, estimate_bytes, estimate_tokens = self._request_estimators(
                provider, frozen.model
            )
            context_builder = ContextBuilder(
                run_policy=snapshot.run_policy,
                estimate_request_chars=estimate_chars,
                estimate_request_bytes=estimate_bytes,
                estimate_request_tokens=estimate_tokens,
                attachment_resolver=self.attachment_resolver,
                input_types=frozen.capabilities.input_types,
                prompt_assembler=prompt_assembler or self.prompt_assembler,
            )
            if self.permission_configurator is not None:
                self.permission_configurator(frozen.permission_preset, credential)
            tool_executor = self.tool_factory(snapshot.run_policy)
            if snapshot.mcp_run_snapshot_ids:
                if self.mcp_rehydrate_factory is None:
                    raise AgentRunPreparationError("AgentRun MCP evidence cannot be rehydrated")
                if agent_run_id is None:
                    raise AgentRunPreparationError("AgentRun MCP subject is unavailable")
                try:
                    mcp_run = self.mcp_rehydrate_factory(snapshot, agent_run_id)
                except AgentRunPreparationError:
                    raise
                except Exception as exc:
                    raise AgentRunPreparationError("MCP rehydration failed") from exc
                if mcp_run is None or mcp_run.snapshot_ids != snapshot.mcp_run_snapshot_ids:
                    raise AgentRunPreparationError("AgentRun MCP snapshot evidence is inconsistent")
                tool_executor = self._merge_mcp_tools(
                    tool_executor, mcp_run, agent_run_id=agent_run_id
                )
            computer_run = self._computer_run(
                agent_run_id, snapshot.run_policy, request=computer_request, recovering=True
            )
            if computer_run is not None:
                tool_executor = computer_run.extend(tool_executor)
                context_builder = computer_run.bind_context(context_builder, frozen.capabilities)
            if tool_transform is not None:
                tool_executor = tool_transform(tool_executor)
            tool_executor, _ = self._with_chat_tools(
                tool_executor, context_builder, snapshot.main_chat_toolset_version
            )
            tools = tool_executor.definitions if tool_executor is not None else ()
            if snapshot.tool_schema_digest != tool_schema_digest(tools):
                raise AgentRunPreparationError("AgentRun tool schema drifted from frozen evidence")
            spec = PreparedAgentRunSpec(
                definition_ref=snapshot.definition_ref,
                max_agent_generation_requests=snapshot.max_agent_generation_requests,
                conversation_session_id=snapshot.conversation_session_id,
                provider_runtime=frozen,
                run_policy=snapshot.run_policy,
                run_policy_digest=snapshot.run_policy_digest,
                tool_schema_digest=snapshot.tool_schema_digest,
                main_chat_toolset_version=snapshot.main_chat_toolset_version,
                tool_count=len(tools),
                skill_selection_ids=snapshot.skill_selection_ids,
                skill_context_ids=snapshot.skill_context_ids,
                skill_selection_digest=snapshot.skill_selection_digest,
                skill_context_digest=snapshot.skill_context_digest,
                mcp_run_snapshot_ids=snapshot.mcp_run_snapshot_ids,
                prompt_profile_id=snapshot.prompt_profile_id,
                prompt_profile_version=snapshot.prompt_profile_version,
                prompt_profile_digest=snapshot.prompt_profile_digest,
                role_prompt_digest=snapshot.role_prompt_digest,
                project_instruction_resolver_version=snapshot.project_instruction_resolver_version,
                project_instruction_sources=snapshot.project_instruction_sources,
                project_instruction_selection_digest=snapshot.project_instruction_selection_digest,
            )
            return PreparedAgentRunRuntime(
                spec=spec,
                provider=provider,
                model=frozen.model,
                context_builder=context_builder,
                tool_executor=tool_executor,
                run_policy=snapshot.run_policy,
                mcp_run=mcp_run,
                agent_run_id=agent_run_id,
                computer_run=computer_run,
                owns_provider=True,
                code_lifecycle=self.code_lifecycle,
            )
        except BaseException:
            _discard_unpublished(provider, mcp_run, computer_run)
            raise

    def _computer_run(self, agent_run_id, policy, *, request=None, recovering=False):
        if self.computer_factory is None or agent_run_id is None:
            if request is not None:
                raise AgentRunPreparationError(
                    "Computer-use selection requires a durable run subject"
                )
            return None
        try:
            if request is not None:
                return self.computer_factory.prepare_selected(agent_run_id, policy, request)
            if recovering and hasattr(self.computer_factory, "rehydrate"):
                return self.computer_factory.rehydrate(agent_run_id, policy)
            return self.computer_factory(agent_run_id, policy)
        except Exception as exc:
            raise AgentRunPreparationError("Computer-use frozen authority is unavailable") from exc

    def _request_estimators(self, provider, model: ModelRef):
        if self.bind_request_estimators is not None:
            return self.bind_request_estimators(provider, model)
        estimate_tokens = (
            self.make_estimate_request_tokens(model)
            if self.make_estimate_request_tokens is not None
            else None
        )
        return self.estimate_request_chars, self.estimate_request_bytes, estimate_tokens

    def _merge_mcp_tools(
        self,
        tool_executor: ToolExecutor | None,
        mcp_run: PreparedMcpRun | None,
        *,
        agent_run_id: str,
    ) -> ToolExecutor | None:
        if mcp_run is None:
            return tool_executor
        if tool_executor is None or self.workspace_id is None:
            raise AgentRunPreparationError("MCP tools require an ordinary function-tool runtime")
        registry = ToolRegistry()
        for registered in tool_executor.tool_set.tools.values():
            registry.register(registered)
        register_mcp_tools(
            registry,
            mcp_run,
            capability_policy=tool_executor.capability_policy,
            workspace_id=self.workspace_id,
            agent_run_id=agent_run_id,
        )
        return ToolExecutor(
            registry.snapshot(),
            tool_executor.run_policy,
            approval_port=tool_executor.approval_port,
            capability_policy=tool_executor.capability_policy,
            expected_process_isolation=tool_executor.expected_process_isolation,
        )
