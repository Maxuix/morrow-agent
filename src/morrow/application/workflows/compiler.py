"""Pure deterministic Workflow compilation: normalize, validate and hash without IO.

The compiler owns every execution-affecting decision that turns a desired
WorkflowDefinitionSource into one canonical CompiledWorkflow candidate: graph
shape, exact reference resolution, publish-time model freeze, tool-requirement
merge under fixed precedence and per-node budget freeze. It never touches YAML,
SQLite, clocks, networks or processes, and it never allocates identity; the sole
publication service consumes the candidate.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import ValidationError

from morrow.core.agent_definitions import AgentDefinitionVersion, ToolRequirement
from morrow.core.models import ModelRef
from morrow.core.workflows.contracts import MECHANISM_TOOL_NAMES, SUBMIT_SCHEMA_VERSION
from morrow.core.workflows.definitions import (
    AgentNode,
    CompiledWorkflow,
    WorkflowDefinitionSource,
    compiled_content_hash,
)
from morrow.core.workflows.topology import TopologyCycle, stable_topological_order

if TYPE_CHECKING:
    from morrow.application.agent_definitions.publication import DefinitionCatalog

COMPILER_VERSION = "stage7-v2"


class DiagnosticSeverity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True)
class CompileDiagnostic:
    severity: DiagnosticSeverity
    code: str
    message: str
    node_id: str | None = None
    edge_id: str | None = None


@dataclass(frozen=True)
class CompilationResult:
    """One typed compile outcome; a None candidate means errors are present."""

    candidate: CompiledWorkflow | None
    diagnostics: tuple[CompileDiagnostic, ...]

    @property
    def errors(self) -> tuple[CompileDiagnostic, ...]:
        return tuple(d for d in self.diagnostics if d.severity is DiagnosticSeverity.ERROR)

    @property
    def content_hash(self) -> str | None:
        return compiled_content_hash(self.candidate) if self.candidate is not None else None


class WorkflowCompilationError(ValueError):
    """Actionable compile rejection carrying the full typed diagnostic set."""

    def __init__(self, diagnostics: tuple[CompileDiagnostic, ...]):
        self.diagnostics = tuple(d for d in diagnostics if d.severity is DiagnosticSeverity.ERROR)
        super().__init__("; ".join(f"{d.code}: {d.message}" for d in self.diagnostics))


def compile_workflow(
    source: WorkflowDefinitionSource,
    *,
    agent_versions: dict[str, AgentDefinitionVersion | None],
    catalog: DefinitionCatalog,
    active_model: ModelRef | None,
    node_models: dict[str, ModelRef] | None = None,
    compiler_version: str = COMPILER_VERSION,
    submission_protocol_version: int = SUBMIT_SCHEMA_VERSION,
) -> CompilationResult:
    """Compile one desired source into a canonical candidate using only typed inputs."""
    diagnostics: list[CompileDiagnostic] = []
    entry_nodes, terminal_nodes = _check_graph(source, diagnostics)
    compiled: list[AgentNode] = []
    for node in source.nodes:
        version = agent_versions.get(node.agent_definition_ref.version_id)
        ref = node.agent_definition_ref
        if (
            version is None
            or version.source.definition_id != ref.definition_id
            or version.content_hash != ref.content_hash
        ):
            diagnostics.append(
                CompileDiagnostic(
                    DiagnosticSeverity.ERROR,
                    "agent_version_unresolved",
                    f"node {node.node_id}: exact AgentDefinitionVersion {ref.version_id} is missing"
                    " or does not match its published identity; publish the definition and"
                    " reference the exact version",
                    node_id=node.node_id,
                )
            )
            continue
        model = (node_models or {}).get(node.node_id) or _resolve_model(
            version, node.node_id, active_model, diagnostics
        )
        tools = _merge_tool_requirements(version, node, catalog, diagnostics)
        if model is None or tools is None:
            continue
        ceiling = version.source.max_agent_generation_requests
        requested = (
            node.max_agent_generation_requests
            if node.max_agent_generation_requests is not None
            else source.default_budget.default_node_max_agent_generation_requests
        )
        finite_caps = tuple(value for value in (requested, ceiling) if value is not None)
        declared = min(finite_caps) if finite_caps else None
        compiled.append(
            AgentNode(
                **node.model_dump(),
                resolved_tool_requirements=tools,
                resolved_model_ref=model,
                declared_node_max_agent_generation_requests=declared,
            )
        )
    if any(d.severity is DiagnosticSeverity.ERROR for d in diagnostics):
        return CompilationResult(None, tuple(diagnostics))
    try:
        candidate = CompiledWorkflow(
            **source.model_dump(exclude={"nodes", "default_budget"}),
            nodes=tuple(compiled),
            entry_nodes=entry_nodes,
            terminal_nodes=terminal_nodes,
            budget=source.default_budget,
            compiler_version=compiler_version,
            submission_protocol_version=submission_protocol_version,
        )
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()[:3]
        )
        diagnostics.append(
            CompileDiagnostic(
                DiagnosticSeverity.ERROR,
                "structure_invalid",
                f"compiled graph violates its structural contract: {details}",
            )
        )
        return CompilationResult(None, tuple(diagnostics))
    return CompilationResult(candidate, tuple(diagnostics))


def _check_connected(node_ids, edges, diagnostics):
    if len(node_ids) <= 1:
        return
    parent = {node_id: node_id for node_id in node_ids}

    def find(node_id: str) -> str:
        while parent[node_id] != node_id:
            parent[node_id] = parent[parent[node_id]]
            node_id = parent[node_id]
        return node_id

    for from_id, to_id in edges:
        if from_id in node_ids and to_id in node_ids:
            parent[find(from_id)] = find(to_id)
    members: dict[str, list[str]] = {}
    for node_id in sorted(node_ids):
        members.setdefault(find(node_id), []).append(node_id)
    # Largest component wins; ties break lexicographically so the named
    # unattached set never depends on set iteration order.
    components = sorted(members.values(), key=lambda group: (-len(group), group))
    if len(components) > 1:
        unattached = sorted(n for group in components[1:] for n in group)
        diagnostics.append(
            CompileDiagnostic(
                DiagnosticSeverity.ERROR,
                "graph_disconnected",
                f"nodes {', '.join(unattached)} are disconnected from the main component;"
                " add an explicit control edge or remove them",
                node_id=unattached[0],
            )
        )


def _check_artifact_bindings(source, edges, diagnostics):
    outputs = {
        (node.node_id, slot.slot): slot for node in source.nodes for slot in node.output_contracts
    }
    for ref in source.required_outputs:
        slot = outputs.get((ref.node_id, ref.output_slot))
        if slot is None or not slot.required_for_node_completion:
            diagnostics.append(
                CompileDiagnostic(
                    DiagnosticSeverity.ERROR,
                    "structure_invalid",
                    f"required output {ref.node_id}.{ref.output_slot} no longer names a"
                    " completion-required Artifact; restore that output or choose another"
                    " final output",
                    node_id=ref.node_id,
                )
            )
    edge_set = set(edges)
    for node in source.nodes:
        for binding in node.input_bindings:
            if binding.source != "node_output":
                continue
            ref = binding.node_output
            slot = outputs.get((ref.node_id, ref.output_slot))
            edge_id = f"{ref.node_id}->{node.node_id}"
            if slot is None or not slot.required_for_node_completion:
                diagnostics.append(
                    CompileDiagnostic(
                        DiagnosticSeverity.ERROR,
                        "structure_invalid",
                        f"node {node.node_id} input {binding.input_name} references output"
                        f" {ref.node_id}.{ref.output_slot}, which is missing or not"
                        " completion-required; restore it or edit the binding",
                        node_id=node.node_id,
                        edge_id=edge_id,
                    )
                )
            elif (slot.kind, slot.version) != (binding.accepts.kind, binding.accepts.version):
                diagnostics.append(
                    CompileDiagnostic(
                        DiagnosticSeverity.ERROR,
                        "structure_invalid",
                        f"node {node.node_id} input {binding.input_name} has a contract mismatch:"
                        f" it does not accept {slot.kind}@{slot.version}; select a compatible"
                        " Artifact contract",
                        node_id=node.node_id,
                        edge_id=edge_id,
                    )
                )
            if (ref.node_id, node.node_id) not in edge_set:
                diagnostics.append(
                    CompileDiagnostic(
                        DiagnosticSeverity.ERROR,
                        "structure_invalid",
                        f"node {node.node_id} input {binding.input_name} requires same-direction"
                        f" edge {edge_id}; restore the edge or remove the binding",
                        node_id=node.node_id,
                        edge_id=edge_id,
                    )
                )
    consumed = {(ref.node_id, ref.output_slot) for ref in source.required_outputs}
    for node in source.nodes:
        for binding in node.input_bindings:
            if binding.source == "node_output":
                consumed.add((binding.node_output.node_id, binding.node_output.output_slot))
    for node in source.nodes:
        required_slots = {s.slot for s in node.output_contracts if s.required_for_node_completion}
        if required_slots and not any((node.node_id, slot) in consumed for slot in required_slots):
            diagnostics.append(
                CompileDiagnostic(
                    DiagnosticSeverity.WARNING,
                    "unconsumed_outputs",
                    f"node {node.node_id} outputs are neither bound downstream nor exported;"
                    " the node still executes and its failure fails the Workflow",
                    node_id=node.node_id,
                )
            )


def _check_graph(source: WorkflowDefinitionSource, diagnostics: list[CompileDiagnostic]):
    node_ids = {node.node_id for node in source.nodes}
    edges = [(edge.from_node_id, edge.to_node_id) for edge in source.edges]
    invoking = sorted(
        node.node_id for node in source.nodes if node.conversation_scope == "invoking_session"
    )
    if invoking and (len(source.nodes) != 1 or edges):
        diagnostics.append(
            CompileDiagnostic(
                DiagnosticSeverity.ERROR,
                "invoking_session_shape_invalid",
                "invoking_session is legal only for an entire graph with exactly one node and "
                "no edges; use isolated scope for multi-node Workflows",
                node_id=invoking[0],
            )
        )
    valid_edges = []
    for edge in source.edges:
        from_id, to_id = edge.from_node_id, edge.to_node_id
        if from_id not in node_ids or to_id not in node_ids or from_id == to_id:
            diagnostics.append(
                CompileDiagnostic(
                    DiagnosticSeverity.ERROR,
                    "edge_endpoint_invalid",
                    f"edge {from_id} -> {to_id} references an unknown or identical node",
                    edge_id=f"{from_id}->{to_id}",
                )
            )
        else:
            valid_edges.append(edge)
    try:
        stable_topological_order(node_ids, valid_edges)
    except TopologyCycle as error:
        diagnostics.append(
            CompileDiagnostic(
                DiagnosticSeverity.ERROR,
                "graph_cycle",
                f"declared edges form a cycle involving {', '.join(error.remaining)}; remove one edge"
                " so the graph is a DAG",
                node_id=error.remaining[0],
            )
        )
    _check_connected(node_ids, edges, diagnostics)
    _check_artifact_bindings(source, edges, diagnostics)
    successors = {node_id: set() for node_id in node_ids}
    for from_id, to_id in edges:
        if from_id in successors and to_id in successors:
            successors[from_id].add(to_id)

    def reachable(node_id):
        descendants = set()
        frontier = list(successors[node_id])
        while frontier:
            successor = frontier.pop()
            if successor not in descendants:
                descendants.add(successor)
                frontier.extend(successors[successor])
        return descendants

    writers = sorted(node.node_id for node in source.nodes if node.access_mode == "write")
    downstream = {writer: reachable(writer) for writer in writers}
    concurrent = {
        writer
        for index, left in enumerate(writers)
        for right in writers[index + 1 :]
        if right not in downstream[left] and left not in downstream[right]
        for writer in (left, right)
    }
    if concurrent:
        diagnostics.append(
            CompileDiagnostic(
                DiagnosticSeverity.WARNING,
                "independent_writers",
                f"nodes {', '.join(sorted(concurrent))} have unordered write access;"
                " consider splitting or ordering write work explicitly",
                node_id=min(concurrent),
            )
        )
    entry_nodes = tuple(sorted(node_ids - {to_id for _, to_id in edges}))
    terminal_nodes = tuple(sorted(node_ids - {from_id for from_id, _ in edges}))
    return entry_nodes, terminal_nodes


def _resolve_model(
    version: AgentDefinitionVersion,
    node_id: str,
    active_model: ModelRef | None,
    diagnostics: list[CompileDiagnostic],
) -> ModelRef | None:
    selection = version.source.model_selection
    if isinstance(selection, ModelRef):
        return selection
    if active_model is None:
        diagnostics.append(
            CompileDiagnostic(
                DiagnosticSeverity.ERROR,
                "model_unavailable",
                f"node {node_id}: model_selection=invoking_active cannot resolve because no"
                " active model is configured; configure one before publishing",
                node_id=node_id,
            )
        )
        return None
    return active_model


def _merge_tool_requirements(
    version: AgentDefinitionVersion,
    node,
    catalog: DefinitionCatalog,
    diagnostics: list[CompileDiagnostic],
) -> tuple[ToolRequirement, ...] | None:
    """Merge Definition and node declarations under the fixed Stage 7 precedence."""
    declared = {item.name: item.requirement for item in version.source.tool_requirements}
    overlay = {item.name: item.requirement for item in node.tool_requirements or ()}
    ok = True
    for name in sorted(set(declared) | set(overlay)):
        if name in MECHANISM_TOOL_NAMES:
            diagnostics.append(
                CompileDiagnostic(
                    DiagnosticSeverity.ERROR,
                    "tool_reserved",
                    f"node {node.node_id}: {name} is an internal mechanism tool and cannot be"
                    " granted by a definition, prompt, Skill or Artifact",
                    node_id=node.node_id,
                )
            )
            ok = False
    patch_required = any(
        slot.kind == "ImplementationPatch" and slot.required_for_node_completion
        for slot in node.output_contracts
    )
    if patch_required and node.access_mode != "write":
        diagnostics.append(
            CompileDiagnostic(
                DiagnosticSeverity.ERROR,
                "complete_patch_requires_write",
                f"node {node.node_id}: a required ImplementationPatch needs access_mode=write"
                " so captures can record workspace mutations",
                node_id=node.node_id,
            )
        )
        ok = False
    for name in sorted(set(overlay) - set(declared)):
        diagnostics.append(
            CompileDiagnostic(
                DiagnosticSeverity.ERROR,
                "tool_not_declared",
                f"node {node.node_id}: tool {name} is outside the declared set of Agent"
                f" definition {version.source.definition_id}; a node may only narrow its"
                " definition's declared tools",
                node_id=node.node_id,
            )
        )
        ok = False
    if node.access_mode == "write" and version.source.access_mode_ceiling == "read":
        diagnostics.append(
            CompileDiagnostic(
                DiagnosticSeverity.ERROR,
                "access_mode_escalation",
                f"node {node.node_id}: access_mode=write exceeds the read ceiling of Agent"
                f" definition {version.source.definition_id}",
                node_id=node.node_id,
            )
        )
        ok = False
    merged: dict[str, str] = {}
    for name in sorted(declared):
        base = declared[name]
        over = overlay.get(name)
        if over is None:
            merged[name] = base
            continue
        if {base, over} == {"required", "forbidden"}:
            diagnostics.append(
                CompileDiagnostic(
                    DiagnosticSeverity.ERROR,
                    "tool_requirement_conflict",
                    f"node {node.node_id}: tool {name} is both required and forbidden between"
                    " the definition and the node overlay; forbidden always wins, so a"
                    " required-plus-forbidden conflict is rejected",
                    node_id=node.node_id,
                )
            )
            ok = False
            continue
        if base == "forbidden" or over == "forbidden":
            merged[name] = "forbidden"
        elif base == "required" or over == "required":
            merged[name] = "required"
        else:
            merged[name] = "optional"
    if not ok:
        return None
    ceiling = (
        "read" if "read" in {node.access_mode, version.source.access_mode_ceiling} else "write"
    )
    frozen: list[ToolRequirement] = []
    for name in sorted(merged):
        requirement = merged[name]
        if requirement == "forbidden":
            frozen.append(ToolRequirement(name=name, requirement="forbidden"))
            continue
        access = catalog.tool_access.get(name)
        permitted = (
            name in catalog.allowed_tools
            and access is not None
            and (ceiling == "write" or access == "read")
        )
        if permitted:
            frozen.append(ToolRequirement(name=name, requirement=requirement))
        elif requirement == "required":
            diagnostics.append(
                CompileDiagnostic(
                    DiagnosticSeverity.ERROR,
                    "required_tool_denied" if access is not None else "required_tool_absent",
                    f"node {node.node_id}: required tool {name} is "
                    + (
                        "denied by task policy or the access_mode ceiling"
                        if access is not None
                        else "absent from the configured tool catalogs"
                    ),
                    node_id=node.node_id,
                )
            )
            ok = False
        else:
            diagnostics.append(
                CompileDiagnostic(
                    DiagnosticSeverity.WARNING,
                    "optional_removed",
                    f"node {node.node_id}: optional tool {name} is absent or denied and was"
                    " removed from the frozen evidence",
                    node_id=node.node_id,
                )
            )
    if patch_required and ok:
        frozen_names = {item.name for item in frozen if item.requirement != "forbidden"}
        if "bash" in frozen_names and not catalog.native_sandbox:
            diagnostics.append(
                CompileDiagnostic(
                    DiagnosticSeverity.ERROR,
                    "uncapturable_host_bash",
                    f"node {node.node_id}: Host-mode bash cannot satisfy a complete"
                    " ImplementationPatch; freeze bash to the native sandbox or omit it",
                    node_id=node.node_id,
                )
            )
            ok = False
    return tuple(frozen) if ok else None
