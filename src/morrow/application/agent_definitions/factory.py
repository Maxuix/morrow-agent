"""Definition-bound preparation for a caller-owned, isolated Session/Task pair."""

from __future__ import annotations

from dataclasses import replace

from morrow.application.agent_definitions.errors import (
    AgentDefinitionAdmissionError,
    DefinitionFailure,
)
from morrow.application.agent_definitions.publication import resolve_definition_tools
from morrow.application.computer_requests import LocalComputerUseRequest
from morrow.application.prompt import DirectCodingPromptAssembler
from morrow.core.agent_definitions import AgentDefinitionVersion
from morrow.core.agent_presets import LoadedPresetPreference
from morrow.core.agent_runs import AgentDefinitionRef, SettingSource
from morrow.core.capabilities import OperationIntent, OperationKind, PolicyVerdict
from morrow.core.computer_use import COMPUTER_TOOL_NAMES, ComputerUseContractError
from morrow.core.domain import TaskRunPurpose, TaskRunStatus, session_can_start_work
from morrow.core.models import GenerationOptions, ModelRef, ToolEffect
from morrow.core.workflows.contracts import MECHANISM_TOOL_NAMES
from morrow.runtime.tools import ToolExecutor, ToolRegistry


class AgentFactory:
    """Implements the same preparation seam used by SessionOrchestrator.

    The caller creates an empty standalone Session with a matching current TaskRun.
    The factory never forks, restores, copies or writes a ConversationLog. Input is
    passed by the caller through run_task; Artifact links use the existing reader.
    """

    def __init__(
        self,
        preparation,
        publication,
        *,
        version_id,
        session,
        task_run_id,
        invoking_session_id,
        conversation_scope="isolated",
        resolved_tool_requirements=None,
        node_access_mode=None,
        parallel_read_candidate=False,
        preset_preference: LoadedPresetPreference | None = None,
    ):
        self.preparation = preparation
        self.publication = publication
        self.version_id = version_id
        self.session = session
        self.task_run_id = task_run_id
        self.invoking_session_id = invoking_session_id
        self.conversation_scope = conversation_scope
        self.resolved_tool_requirements = resolved_tool_requirements
        self.node_access_mode = node_access_mode
        self.parallel_read_candidate = parallel_read_candidate
        self.parallel_read_proven = parallel_read_candidate
        self.preset_preference = preset_preference
        self.diagnostics = ()

    def _scope(self, *, fresh, allow_history: bool = False):
        ws = self.publication.workspace_id
        journal = self.publication.journal
        stored = journal.get_session(ws, self.session.session_id)
        task = journal.get_task_run(ws, self.task_run_id)
        common_invalid = (
            stored is None
            or task is None
            or task.session_id != stored.session_id
            or stored.current_task_run_id != task.task_run_id
            or not session_can_start_work(stored.lifecycle, stored.health)
            or task.status is not TaskRunStatus.OPEN
        )
        if common_invalid:
            failure = (
                DefinitionFailure.DIRECT_SCOPE
                if self.conversation_scope == "invoking_session"
                else DefinitionFailure.SCOPE
            )
            raise AgentDefinitionAdmissionError(failure)
        if self.conversation_scope == "invoking_session":
            if (
                stored.session_id != self.invoking_session_id
                or task.purpose is not TaskRunPurpose.USER
            ):
                raise AgentDefinitionAdmissionError(DefinitionFailure.DIRECT_SCOPE)
            return stored
        if stored.session_id == self.invoking_session_id or stored.parent_session_id is not None:
            raise AgentDefinitionAdmissionError(DefinitionFailure.SCOPE)
        if (
            fresh
            and not allow_history
            and (stored.conversation_position != 0 or self.session.log.snapshot().records)
        ):
            raise AgentDefinitionAdmissionError(DefinitionFailure.NONEMPTY)
        return stored

    def _assembler(self, version):
        base = self.preparation.prompt_assembler
        assembler = DirectCodingPromptAssembler(
            profile=base.profile if base else None,
            resolver=base.resolver if base else None,
            role_prompt=version.source.role_prompt,
        )
        if self.session.durable_runtime is not None:
            self.session.durable_runtime.bind_prompt_assembler(assembler)
        return assembler

    def _tools(self, version, *, preflight_skills=False, allow_computer_use=False):
        try:
            validation = resolve_definition_tools(version.source, self.publication.catalog)
        except ValueError:
            raise AgentDefinitionAdmissionError(DefinitionFailure.TOOLS) from None
        selected = set(validation.tool_names)
        required = {
            item.name for item in version.source.tool_requirements if item.requirement == "required"
        }
        if self.resolved_tool_requirements is not None:
            allowed = {
                item.name
                for item in self.resolved_tool_requirements
                if item.requirement != "forbidden"
            }
            required = {
                item.name
                for item in self.resolved_tool_requirements
                if item.requirement == "required"
            }
            selected &= allowed
        diagnostics = list(validation.diagnostics)
        evidence_names = selected if self.resolved_tool_requirements is None else allowed

        def restrict(executor):
            available = executor.tool_set.tools if executor else {}
            if self.parallel_read_candidate:
                from morrow.application.workflows.parallel import read_tool_evidence

                # Inspect before optional-tool filtering: a changed read contract
                # must not silently disappear and become a parallel-safe ToolSet.
                for name in sorted(evidence_names):
                    tool = available.get(name)
                    if tool is None or read_tool_evidence(tool) is None:
                        self.parallel_read_proven = False
                    if name not in selected:
                        self.parallel_read_proven = False
            chosen = {}
            for name in sorted(selected):
                if name in MECHANISM_TOOL_NAMES:
                    if name in required:
                        raise AgentDefinitionAdmissionError(DefinitionFailure.TOOLS)
                    diagnostics.append(f"optional_removed:{name}")
                    continue
                tool = available.get(name)
                safe = tool is not None
                if safe and "read" in {self.node_access_mode, version.source.access_mode_ceiling}:
                    contract = tool.runtime_contract
                    safe = (
                        contract is not None
                        and contract.intent_effect is ToolEffect.NONE
                        and contract.intent_kind
                        in {
                            OperationKind.INTERNAL_READ,
                            OperationKind.WORKSPACE_READ,
                            OperationKind.GIT_READ,
                        }
                        and not contract.requires_host
                        and not contract.requires_sandbox
                    )
                if (
                    safe
                    and executor.capability_policy is not None
                    and tool.runtime_contract is not None
                    and tool.policy_resolver is None
                ):
                    contract = tool.runtime_contract
                    decision = executor.capability_policy.evaluate(
                        OperationIntent(
                            kind=contract.intent_kind,
                            effect=contract.intent_effect,
                            requires_host=bool(contract.requires_host),
                            requires_sandbox=bool(contract.requires_sandbox),
                        ),
                        allow_computer_use=allow_computer_use and name in COMPUTER_TOOL_NAMES,
                    )
                    safe = decision.verdict is not PolicyVerdict.DENY
                if not safe:
                    if name in required:
                        raise AgentDefinitionAdmissionError(DefinitionFailure.TOOLS)
                    diagnostics.append(f"optional_removed:{name}")
                    continue
                chosen[name] = tool
            if self.resolved_tool_requirements is not None and not required <= set(chosen):
                raise AgentDefinitionAdmissionError(DefinitionFailure.TOOLS)
            self.diagnostics = tuple(sorted(set(diagnostics)))
            if preflight_skills and version.source.skill_version_ids:
                if self.session.durable_runtime is None:
                    raise AgentDefinitionAdmissionError(DefinitionFailure.SKILLS)
                self.session.durable_runtime.preflight_definition_skills(
                    version.source.skill_version_ids, available_tools=tuple(chosen)
                )
            if executor is None:
                return None
            registry = ToolRegistry()
            for tool in chosen.values():
                registry.register(tool)
            return ToolExecutor(
                registry.snapshot(),
                executor.run_policy,
                approval_port=executor.approval_port,
                capability_policy=executor.capability_policy,
                expected_process_isolation=executor.expected_process_isolation,
            )

        return restrict

    def _resolve_model(self, version: AgentDefinitionVersion) -> ModelRef | None:
        """Agent-level explicit model: definition first, then the preset overlay."""
        selection = version.source.model_selection
        if isinstance(selection, ModelRef):
            return selection
        if self.preset_preference is not None and self.preset_preference.preference.model:
            return self.preset_preference.preference.model
        return None

    def _resolve_generation(
        self, version: AgentDefinitionVersion
    ) -> tuple[GenerationOptions, SettingSource | None]:
        """Resolve the D06 generation chain down to the frozen request options.

        Node-level explicit choices join this chain in the task-plan slices;
        in the current path the agent-level choice (definition field or preset
        preference overlay) is the deepest explicit level, then the adapter
        default applies. The returned source marker freezes where the value
        came from into the AgentRun evidence.
        """
        choice = version.source.generation_selection
        source_scope = "explicit" if choice is not None else None
        source_revision = 0
        if choice is None and self.preset_preference is not None:
            choice = self.preset_preference.preference.generation
            if choice is not None:
                source_scope = "workspace"
                source_revision = self.preset_preference.revision
        if choice is None:
            # No explicit level: adapter omission behavior, no source marker,
            # keeping evidence identical to the pre-selection wire format.
            return GenerationOptions(), None
        if choice.mode == "explicit":
            return (
                GenerationOptions(reasoning_effort=choice.value),
                SettingSource(scope=source_scope, revision=source_revision),
            )
        # An explicit model_default stops the chain at the adapter omission
        # behavior; the marker records that a choice (not silence) decided it.
        return GenerationOptions(), SettingSource(scope=source_scope, revision=source_revision)

    def prepare_new(
        self,
        *,
        agent_run_id=None,
        model: ModelRef | None = None,
        max_agent_generation_requests=None,
        require_enabled: bool = True,
        generation=None,
        settings_sources=None,
        allow_history: bool = False,
        computer_request=None,
        _resolved=None,
    ):
        """Prepare one new AgentRun for this factory's caller-owned leaf.

        ``require_enabled=False`` is the Workflow path: an admitted Run checks
        only one-way revocation, never the mutable head. ``model`` pins the
        Compiler-frozen ``resolved_model_ref``; without it the Definition's own
        selector or the preset preference applies (the standalone admission-time
        ``invoking_active`` resolution). ``max_agent_generation_requests``
        overrides the Definition ceiling with the Workflow's frozen effective
        node cap. The resolved generation options freeze into the AgentRun
        snapshot so tool follow-ups, Provider retries and recovery all read the
        same value.
        """

        self._scope(fresh=True, allow_history=allow_history)
        if computer_request is not None and (
            not isinstance(computer_request, LocalComputerUseRequest)
            or computer_request.session is not self.session
            or self.parallel_read_candidate
        ):
            raise ComputerUseContractError("execution_not_authorized")
        if require_enabled:
            version = self.publication.admit(self.version_id)
        else:
            version = self.publication.require_unrevoked(
                self.publication.journal.agent_definitions.get_version(
                    self.publication.workspace_id,
                    self.version_id,
                )
            )
        if model is None:
            model = self._resolve_model(version)
        if generation is None:
            generation, generation_source = self._resolve_generation(version)
            settings_sources = (
                {"generation": generation_source} if generation_source is not None else None
            )
        runtime = self.preparation.prepare_new(
            _resolved=_resolved,
            agent_run_id=agent_run_id,
            model=model,
            prompt_assembler=self._assembler(version),
            tool_transform=self._tools(
                version, preflight_skills=True, allow_computer_use=computer_request is not None
            ),
            computer_request=computer_request,
            generation=generation,
            settings_sources=settings_sources,
        )
        spec = runtime.spec.model_copy(
            update={
                "definition_ref": AgentDefinitionRef(
                    definition_id=version.source.definition_id,
                    version_id=version.version_id,
                    content_hash=version.content_hash,
                ),
                "conversation_session_id": self.session.session_id,
                "max_agent_generation_requests": (
                    max_agent_generation_requests
                    if max_agent_generation_requests is not None
                    else version.source.max_agent_generation_requests
                ),
            }
        )
        return replace(runtime, spec=spec)

    def _recovery_definition(self, snapshot):
        self._scope(fresh=False)
        version = self.publication.require_unrevoked(
            self.publication.journal.agent_definitions.get_version(
                self.publication.workspace_id,
                self.version_id,
            )
        )
        ref = snapshot.definition_ref
        if (
            ref is None
            or ref.version_id != version.version_id
            or ref.definition_id != version.source.definition_id
            or ref.content_hash != version.content_hash
            or snapshot.conversation_session_id != self.session.session_id
        ):
            raise AgentDefinitionAdmissionError(DefinitionFailure.EVIDENCE)
        return version

    def bind_recovery_prompt(self, snapshot):
        """Check the frozen definition and bind the prompt for Session restore."""
        self._assembler(self._recovery_definition(snapshot))

    def rehydrate(self, snapshot, *, agent_run_id=None, mechanism_transform=None, _resolved=None):
        version = self._recovery_definition(snapshot)
        transform = self._tools(version)

        def tools(executor):
            executor = transform(executor)
            return mechanism_transform(executor) if mechanism_transform else executor

        # Ordinary disable must not block recovery of an admitted run.
        return self.preparation.rehydrate(
            snapshot,
            _resolved=_resolved,
            agent_run_id=agent_run_id,
            prompt_assembler=self._assembler(version),
            tool_transform=tools,
        )
