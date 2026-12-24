"""Validate, version and edit planning drafts at the existing transaction boundary."""

from morrow.application.workflows import planning_features
from morrow.application.workflows.plan_spec import (
    enforce_review,
    normalize,
)
from morrow.application.workflows.planning_workspace import (
    PlanningOperationLifecycle,
    PlanningWorkspace,
    digest,
)
from morrow.core.application import (
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.execution import StaleRowVersionError
from morrow.core.workflows.drafts import WorkflowDraft, WorkflowDraftStatus
from morrow.core.workflows.planning import (
    DraftVersion,
    PlanningOperation,
)


class PlanEditingService:
    def __init__(self, workspace: PlanningWorkspace, operations: PlanningOperationLifecycle):
        self.workspace = workspace
        self.context = workspace.context
        self.journal = workspace.journal
        self.workspace_id = workspace.workspace_id
        self.repo = workspace.repo
        self.operations = operations

    def validate_future_changes(self, binding, source):
        run = self.journal.workflows.get_run(self.workspace_id, binding.parent_run_id or "")
        runtime = getattr(self.context, "runtime", None)
        if run is None or runtime is None or getattr(runtime, "patches", None) is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "change parent run is missing")
        from morrow.core.workflows.patches import FutureGraphPatch

        patch = FutureGraphPatch(
            workflow_patch_id=self.context.application.id_source.new_id("wpatch"),
            workspace_id=self.workspace_id,
            parent_run_id=run.workflow_run_id,
            base_workflow_revision_id=run.workflow_revision_id,
            expected_parent_row_version=max(run.row_version, 1),
            source=source,
            requested_by=binding.origin_interaction_id,
        )
        try:
            # A draft can retain other blocked nodes while the user edits one step.
            # Admission and patch application check access for every future node.
            return runtime.patches.validate(
                patch, active_model=binding.context_ref.model, check_access=False
            )
        except ApplicationError as exc:
            if "past_forgery" in str(exc).casefold() or "immutable" in str(exc).casefold():
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    "已开始的节点不能改写；请新增后续修订步骤，而不是修改已准入或已完成的节点。",
                ) from exc
            raise

    def resolve_selections(self, source, context_ref, metadata, session_id):
        from morrow.adapters.state.preset_preference_yaml import AgentPresetPreferenceYamlStore
        from morrow.core.execution_selections import SelectionInputs, resolve_selection
        from morrow.core.models import ModelRef

        prefs = AgentPresetPreferenceYamlStore(self.context.application.data_root.root).load(
            self.workspace_id
        )
        preferences = {p.definition_id: p for p in prefs.presets}
        values = {}
        for node in source.nodes:
            version = self.journal.agent_definitions.get_version(
                self.workspace_id, node.agent_definition_ref.version_id
            )
            if version is None:
                raise ValueError("agent_unavailable")
            pref = preferences.get(version.source.definition_id)
            info = metadata.get(node.node_id)
            inputs = SelectionInputs(
                node_model=info.model_choice if info else None,
                node_generation=info.generation_choice if info else None,
                agent_model=version.source.model_selection
                if isinstance(version.source.model_selection, ModelRef)
                else (pref.model if pref else None),
                agent_generation=version.source.generation_selection
                or (pref.generation if pref else None),
                session_model=context_ref.model,
                session_generation=context_ref.generation,
                adapter_default_model=context_ref.model,
            )
            preliminary = resolve_selection(
                inputs, model_available=self.workspace.drafts.model_available
            )
            if preliminary.model is None:
                raise ValueError("model_unavailable")
            resolved = resolve_selection(
                inputs,
                model_available=self.workspace.drafts.model_available,
                exact_reasoning_efforts=self.workspace.capabilities(
                    preliminary.model
                ).reasoning_efforts,
            )
            if resolved.status != "ok":
                raise ValueError("execution_selection_incompatible")
            self.context.chat.attachments.validate(
                session_id,
                context_ref.attachments,
                image_supported="image" in self.workspace.capabilities(resolved.model).input_types,
            )
            values[node.node_id] = {
                **resolved.summary(),
                "agent_ref": node.agent_definition_ref.model_dump(mode="json"),
            }
        return values

    def save_candidate_version(
        self,
        source,
        metadata,
        selections,
        command_id,
        created_from,
        *,
        base=None,
        extra_errors=(),
        write_access_confirmed=False,
    ):
        """Save a candidate and its immutable history under the caller's transaction."""
        if base and base.row_version >= 1000:
            raise ApplicationError(ApplicationErrorCode.BUSY, "Draft history capacity reached")
        from morrow.core.workflows.definitions import WorkflowDefinitionSource

        # JSON-round-trip so stored source_hash matches the bytes get_draft reloads.
        source = WorkflowDefinitionSource.model_validate(source.model_dump(mode="json"))
        result, diagnostics = self.workspace.drafts.validate(source)
        from morrow.core.workflows.drafts import WorkflowDraftDiagnostic

        diagnostics = (
            *diagnostics,
            *(
                WorkflowDraftDiagnostic(
                    severity="warning",
                    code="implementation_requires_write_access",
                    message="This implementation node is read-only under the task access limit",
                    node_id=node.node_id,
                )
                for node in source.nodes
                if node.access_mode == "read"
                and (info := metadata.get(node.node_id)) is not None
                and info.responsibility == "implementation"
            ),
            *(
                WorkflowDraftDiagnostic(
                    severity="error",
                    code=e,
                    message="Choose compatible execution settings before starting",
                )
                for e in extra_errors
            ),
        )
        now = self.journal.now()
        values = dict(
            source=source,
            source_hash=source.content_hash,
            status=WorkflowDraftStatus.VALID
            if result.candidate and not any(d.severity == "error" for d in diagnostics)
            else WorkflowDraftStatus.INVALID,
            diagnostics=diagnostics,
            row_version=base.row_version + 1 if base else 1,
            updated_at=now,
        )
        draft = (
            WorkflowDraft.model_validate({**base.model_dump(mode="json"), **values})
            if base
            else WorkflowDraft(
                draft_id=self.context.application.id_source.new_id("wdraft"),
                workspace_id=self.workspace_id,
                created_at=now,
                **values,
            )
        )
        draft = WorkflowDraft.model_validate_json(draft.model_dump_json())
        version = DraftVersion(
            workspace_id=self.workspace_id,
            draft_id=draft.draft_id,
            version=draft.row_version,
            source=draft.source,
            source_hash=draft.source_hash,
            node_metadata=metadata,
            execution_selections=selections,
            command_id=command_id,
            created_from=created_from,
            validation_digest=digest([(d.severity, d.code, d.node_id) for d in diagnostics]),
            write_access_confirmed=write_access_confirmed,
            created_at=now,
        )
        if base:
            self.journal.workflows.save_draft(
                draft, expected_row_version=base.row_version, history=version
            )
        else:
            self.journal.workflows.create_draft(draft, history=version)
        return draft, version

    def edit(
        self,
        session_id,
        binding_id,
        *,
        source,
        metadata,
        expected_version,
        command_id,
        confirm_impact=False,
        confirm_write_access=False,
    ):
        self.workspace.require_active_session(session_id)
        self.workspace.guard_live_run(session_id, allow_change=True)
        binding = self.repo.binding(self.workspace_id, session_id, binding_id)
        if binding is None or not binding.current_draft_id or binding.status != "active":
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning draft is missing")
        request_hash = digest(
            {
                "binding": binding_id,
                "source": source.model_dump(mode="json"),
                "metadata": {k: v.model_dump(mode="json") for k, v in metadata.items()},
                "base": expected_version,
                "confirm_impact": confirm_impact,
                **({"confirm_write_access": True} if confirm_write_access else {}),
            }
        )
        replay = self.repo.command(self.workspace_id, command_id)
        if replay:
            if replay.session_id != session_id or replay.request_digest != request_hash:
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT, "Planning command payload changed"
                )
            return replay
        base = self.workspace.drafts._require_mutable(binding.current_draft_id, expected_version)
        if (
            source.workflow_definition_id != base.source.workflow_definition_id
            or len(source.nodes) > 16
        ):
            raise ValueError("draft identity or node limit is invalid")
        previous = self.repo.version(self.workspace_id, base.draft_id, base.row_version)
        combined = {**previous.node_metadata, **metadata}
        # Existing review responsibilities cannot be relabelled to bypass their report contract.
        for key, info in previous.node_metadata.items():
            if info.responsibility == "review" and key in combined:
                combined[key] = combined[key].model_copy(update={"responsibility": "review"})
        combined = {k: v for k, v in combined.items() if k in {n.node_id for n in source.nodes}}
        removed = {n.node_id for n in base.source.nodes} - {n.node_id for n in source.nodes}
        impact = bool(removed & {r.node_id for r in base.source.required_outputs}) or any(
            sum(e.from_node_id == n for e in base.source.edges) > 1 for n in removed
        )
        source = enforce_review(source, combined)
        if binding.mode == "change":
            validation = self.validate_future_changes(binding, source)
            for node_id in validation.past_node_ids:
                prior = previous.node_metadata.get(node_id)
                selected = combined.get(node_id)
                if selected is not None and (
                    selected.model_choice != (prior.model_choice if prior else None)
                    or selected.generation_choice != (prior.generation_choice if prior else None)
                ):
                    raise ApplicationError(
                        ApplicationErrorCode.INVALID,
                        "The execution selection of a Past node is immutable",
                    )
        now = self.journal.now()
        operation = PlanningOperation(
            planning_operation_id=self.context.application.id_source.new_id("wop"),
            workspace_id=self.workspace_id,
            session_id=session_id,
            planning_binding_id=binding_id,
            operation="validate",
            command_id=command_id,
            request_digest=request_hash,
            base_draft_id=base.draft_id,
            base_draft_version=base.row_version,
            status="running",
            row_version=1,
            created_at=now,
            updated_at=now,
        )
        selection_errors = ()
        try:
            selections = self.resolve_selections(source, binding.context_ref, combined, session_id)
        except (ValueError, ApplicationError):
            selections = {}
            selection_errors = ("execution_selection_incompatible",)

        def work(_):
            if confirm_write_access:
                if (
                    binding.mode != "initial"
                    or self.repo.binding_has_started(self.workspace_id, binding_id)
                    or binding.context_ref.task_contract is None
                    or not any(node.access_mode == "write" for node in source.nodes)
                ):
                    raise ApplicationError(
                        ApplicationErrorCode.INVALID,
                        "Confirm write access for an unstarted plan with writing steps",
                    )
                planning_features.require_confirmable_write_access(
                    self.context,
                    binding.context_ref.task_contract,
                    constraints=self.context.chat.admission.merged_constraints(
                        binding.context_ref.constraints
                    ),
                )
            self.repo.save_operation(operation)
            if impact and not confirm_impact:
                return self.operations.finish(
                    operation,
                    status="expired",
                    error_code="stale",
                    diagnostics=(
                        "deletion_affects_delivery_or_multiple_dependents: confirm impact",
                    ),
                    candidate_source=source,
                )
            draft, _ = self.save_candidate_version(
                source,
                combined,
                selections,
                command_id,
                "manual_edit",
                base=base,
                extra_errors=selection_errors,
                write_access_confirmed=confirm_write_access,
            )
            self.repo.event(
                self.workspace_id,
                session_id,
                {
                    "draft_id": draft.draft_id,
                    "version": draft.row_version,
                    "status": draft.status.value,
                },
            )
            return self.operations.finish(
                operation,
                status="succeeded",
                result_draft_id=draft.draft_id,
                result_draft_version=draft.row_version,
            )

        return self.journal.transact(work)

    def edit_node(self, session_id, edit):
        from morrow.core.workflows.contracts import (
            ContractRef,
            NodeOutputBinding,
            NodeOutputRef,
            TaskContract,
        )
        from morrow.core.workflows.definitions import WorkflowDefinitionSource, WorkflowEdge
        from morrow.core.workflows.planning import PlanSpec

        self.workspace.guard_live_run(session_id, allow_change=True)
        binding = self.repo.binding(self.workspace_id, session_id, edit.binding_id)
        if binding is None or not binding.current_draft_id:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning draft is missing")
        if edit.action == "restore":
            return self.restore(
                session_id,
                edit.binding_id,
                version=edit.restore_version,
                expected_version=edit.expected_version,
                command_id=edit.command_id,
            )
        base = self.repo.version(self.workspace_id, binding.current_draft_id, edit.expected_version)
        if base is None:
            raise StaleRowVersionError("planning baseline is missing")
        source, metadata = base.source, dict(base.node_metadata)
        nodes = {n.node_id: n for n in source.nodes}
        edges, outputs = list(source.edges), list(source.required_outputs)
        if edit.action == "layout":
            if edit.node_id not in metadata:
                raise ValueError("node metadata is missing")
            metadata[edit.node_id] = metadata[edit.node_id].model_copy(
                update={"x": edit.x, "y": edit.y}
            )
        elif edit.action == "remove":
            if edit.node_id not in nodes or len(nodes) == 1:
                raise ValueError("cannot remove the last or missing node")
            parents = [e.from_node_id for e in edges if e.to_node_id == edit.node_id]
            children = [e.to_node_id for e in edges if e.from_node_id == edit.node_id]
            del nodes[edit.node_id]
            metadata.pop(edit.node_id, None)
            edges = [e for e in edges if edit.node_id not in {e.from_node_id, e.to_node_id}]
            # A single predecessor can deterministically supply the removed node's dependents.
            for child in children:
                bindings = [
                    b
                    for b in nodes[child].input_bindings
                    if not (
                        isinstance(b, NodeOutputBinding) and b.node_output.node_id == edit.node_id
                    )
                ]
                if len(parents) == 1:
                    parent = parents[0]
                    if not any(e.from_node_id == parent and e.to_node_id == child for e in edges):
                        edges.append(WorkflowEdge(from_node_id=parent, to_node_id=child))
                    if not any(
                        isinstance(b, NodeOutputBinding) and b.node_output.node_id == parent
                        for b in bindings
                    ):
                        bindings.append(
                            NodeOutputBinding(
                                source="node_output",
                                input_name=f"input_{parent}",
                                accepts=ContractRef(kind="TextResult"),
                                node_output=NodeOutputRef(node_id=parent, output_slot="result"),
                            )
                        )
                nodes[child] = nodes[child].model_copy(update={"input_bindings": tuple(bindings)})
            # Keep dangling required outputs as explicit invalid diagnostics until user repairs delivery.
        elif edit.action == "dependencies":
            # Dedicated dependency rewrite. Unlike `replace` it never re-lowers
            # the node through normalize(), so model choices, task constraints
            # and layout metadata of the edited node all survive.
            if edit.node_id not in nodes:
                raise ValueError("node edit identity is missing")
            parents = sorted(set(edit.depends_on))
            if edit.node_id in parents or any(parent not in nodes for parent in parents):
                raise ValueError("dependency endpoints are invalid")
            node = nodes[edit.node_id]
            bindings = [b for b in node.input_bindings if not isinstance(b, NodeOutputBinding)]
            edges = [e for e in edges if e.to_node_id != edit.node_id]
            for parent in parents:
                edges.append(WorkflowEdge(from_node_id=parent, to_node_id=edit.node_id))
                bindings.append(
                    NodeOutputBinding(
                        source="node_output",
                        input_name=f"input_{parent}",
                        accepts=ContractRef(kind="TextResult"),
                        node_output=NodeOutputRef(node_id=parent, output_slot="result"),
                    )
                )
            nodes[edit.node_id] = node.model_copy(update={"input_bindings": tuple(bindings)})
        else:
            item = edit.node
            if (edit.action == "add") == (item.node_id in nodes):
                raise ValueError("node edit identity conflict")
            # Lower one node using the same normalizer, then attach the chosen dependencies.
            lowered, info = normalize(
                PlanSpec(
                    nodes=(item.model_copy(update={"depends_on": ()}),),
                    deliverables=(item.node_id,),
                ),
                TaskContract(objective=item.task),
                edit.binding_id,
                self.workspace.catalog.nodes(),
                constraints=binding.context_ref.constraints,
                saved_access_mode=binding.context_ref.task_access_mode,
                scope_task=binding.context_ref.task_contract,
            )
            node = lowered.nodes[0]
            if edit.action == "replace":
                old = nodes[item.node_id]
                previous = metadata.get(item.node_id)
                # The simple editor owns only the objective, completion line,
                # executor and dependencies. Preserve advanced fields verbatim.
                constraints = tuple(
                    c
                    for c in old.task_contract.constraints
                    if not c.startswith("Completion criteria: ")
                )
                contract = TaskContract.model_validate(
                    {
                        **old.task_contract.model_dump(),
                        "objective": item.task,
                        "constraints": (*constraints, node.task_contract.constraints[-1]),
                    }
                )
                same_agent = previous and previous.agent_selection == item.agent
                node = old.model_copy(
                    update={
                        "agent_definition_ref": old.agent_definition_ref
                        if same_agent
                        else node.agent_definition_ref,
                        "access_mode": old.access_mode if same_agent else node.access_mode,
                        "task_contract": contract,
                    }
                )
                if previous:
                    info[item.node_id] = previous.model_copy(
                        update={
                            "title": item.title,
                            "agent_selection": item.agent,
                            "responsibility": previous.responsibility
                            if same_agent
                            else info[item.node_id].responsibility,
                        }
                    )
            parents = set(item.depends_on)
            bindings = [
                b
                for b in node.input_bindings
                if not isinstance(b, NodeOutputBinding) or b.node_output.node_id in parents
            ]
            bound = {b.node_output.node_id for b in bindings if isinstance(b, NodeOutputBinding)}
            edges = [e for e in edges if e.to_node_id != item.node_id]
            for parent in sorted(set(item.depends_on)):
                edges.append(WorkflowEdge(from_node_id=parent, to_node_id=item.node_id))
                if parent in bound:
                    continue
                bindings.append(
                    NodeOutputBinding(
                        source="node_output",
                        input_name=f"input_{parent}",
                        accepts=ContractRef(kind="TextResult"),
                        node_output=NodeOutputRef(node_id=parent, output_slot="result"),
                    )
                )
            nodes[item.node_id] = node.model_copy(update={"input_bindings": tuple(bindings)})
            metadata.update(info)
        updated = WorkflowDefinitionSource.model_validate(
            {
                **source.model_dump(mode="json"),
                "nodes": tuple(nodes.values()),
                "edges": tuple(edges),
                "required_outputs": tuple(outputs),
            }
        )
        return self.edit(
            session_id,
            edit.binding_id,
            source=updated,
            metadata=metadata,
            expected_version=edit.expected_version,
            command_id=edit.command_id,
            confirm_impact=edit.confirm_impact,
        )

    def restore(self, session_id, binding_id, *, version, expected_version, command_id):
        binding = self.repo.binding(self.workspace_id, session_id, binding_id)
        if binding is None or not binding.current_draft_id:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning draft is missing")
        historical = self.repo.version(self.workspace_id, binding.current_draft_id, version)
        if historical is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Draft version is missing")
        return self.edit(
            session_id,
            binding_id,
            source=historical.source,
            metadata=historical.node_metadata,
            expected_version=expected_version,
            command_id=command_id,
            confirm_impact=True,
        )
