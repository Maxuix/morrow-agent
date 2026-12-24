"""Agent preset preferences and quick-save: the bounded Chat-facing surface.

D04: preset identity, prompts and tool policy stay fixed; this module only
exposes the model/thinking preference overlay (independent non-sensitive YAML)
and the few-field custom save path. The full advanced surface stays on the
existing definition routes; quick saves are a distinct controlled endpoint, not
a second full source writer.
"""

from typing import Literal

from pydantic import Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from morrow.adapters.state.preset_preference_yaml import AgentPresetPreferenceYamlStore
from morrow.application.agent_definitions.preferences import AgentPresetPreferenceService
from morrow.application.agent_definitions.quick_save import (
    AgentQuickSaveFields,
    build_quick_save_source,
    derive_definition_id,
)
from morrow.core.agent_presets import (
    PRESET_DEFINITION_IDS,
    PRESET_ROLE_BY_ID,
    AgentPresetPreference,
)
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.execution_selections import GenerationChoice
from morrow.core.models import ModelRef
from morrow.server.commands import ServerCommands
from morrow.server.protocol import CommandRequest


class PresetPreferenceWrite(CommandRequest):
    definition_id: str = Field(max_length=128)
    preference: AgentPresetPreference
    expected_revision: int = Field(ge=0, strict=True)


class AgentQuickSaveWrite(CommandRequest):
    name: str = Field(min_length=1, max_length=128)
    purpose: str = Field(default="", max_length=2048)
    prompt: str = Field(min_length=1, max_length=8192)
    save_as: bool = False
    base_definition_id: str | None = Field(default=None, max_length=64)
    tools: Literal["all"] | tuple[str, ...] = "all"
    model: ModelRef | None = None
    generation: GenerationChoice | None = None
    expected_source_revision: int = Field(default=0, ge=0, strict=True)
    expected_head_revision: int = Field(default=0, ge=0, strict=True)


def preference_service(c) -> AgentPresetPreferenceService:
    """The Application service over the workspace preference YAML overlay."""

    def efforts(model):
        from morrow.core.agent_runs import exact_model_capabilities

        config = c.application.global_store.load().value.providers[model.provider_id]
        exact = exact_model_capabilities(
            config.adapter,
            c.application.registry.capabilities(config.adapter),
            model,
            config.models[model.model_id].capabilities,
        )
        return exact.reasoning_efforts

    return AgentPresetPreferenceService(
        AgentPresetPreferenceYamlStore(c.application.data_root.root),
        workspace_id=c.workspace_id,
        validator=efforts,
    )


def agent_routes(host, parse_body):
    def resolve(workspace_id, *, write=False):
        current = host.context
        target = current.workspace_id if workspace_id is None else workspace_id
        registry = current.workspaces
        if registry is not None:
            resolved = registry.get(target)
            if write:
                registry.check_admission()
            return resolved
        if target != current.workspace_id:
            raise ApplicationError(ApplicationErrorCode.CROSS_WORKSPACE, "Unknown workspace scope")
        return current

    def write_commands(workspace_id, command_id):
        c = resolve(workspace_id, write=True)
        # Application receipt IDs are unique in the shared store. Reject a
        # collision before a YAML write can outlive a failed receipt insert.
        if command_id and c.journal.has_foreign_application_command_receipt(
            c.workspace_id, command_id
        ):
            raise ApplicationError(ApplicationErrorCode.CONFLICT, "Command ID is already in use")
        return c, ServerCommands(c)

    async def presets(request):
        workspace_id = request.path_params["workspace_id"]

        def query():
            c = resolve(workspace_id)
            service = preference_service(c)
            document = service.document()
            commands = ServerCommands(c)
            rows = []
            for definition_id in PRESET_DEFINITION_IDS:
                try:
                    view = commands.catalog_agent_definition(definition_id)["agent_definition"]
                except ApplicationError:
                    view = None
                # Presets materialize without a desired YAML source; their
                # display facts come from the admission-proven exact version.
                published = (view or {}).get("published_version") or {}
                source = published.get("source") or (view or {}).get("source") or {}
                preference = document.preference_for(definition_id)
                rows.append(
                    {
                        "definition_id": definition_id,
                        "role": PRESET_ROLE_BY_ID[definition_id],
                        "name": source.get("name") or definition_id,
                        "description": source.get("description") or "",
                        "access": "write" if definition_id == "builtin_general" else "read",
                        "available": bool(
                            view
                            and view.get("head")
                            and view["head"].get("enabled")
                            and view.get("published_version")
                            and not view.get("revoked")
                        ),
                        "preference": preference.model_dump(mode="json", exclude={"definition_id"})
                        if preference
                        else None,
                        "preference_source": "preset_preference"
                        if preference
                        else "inherit_session",
                    }
                )
            return {"presets": rows, "revision": document.revision}

        return JSONResponse(await host.execute_query(query))

    async def preference(request):
        workspace_id = request.path_params["workspace_id"]
        definition_id = request.path_params["definition_id"]
        body = await parse_body(request, PresetPreferenceWrite)
        if body.definition_id != definition_id:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Preference path and body identities differ"
            )
        if definition_id not in PRESET_DEFINITION_IDS:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Preferences apply only to the fixed workflow presets"
            )

        def apply_preference():
            c, commands = write_commands(workspace_id, body.command_id)

            def apply():
                document = preference_service(c).set(
                    definition_id, body.preference, expected_revision=body.expected_revision
                )
                return {
                    "definition_id": definition_id,
                    "revision": document.revision,
                    "preference": body.preference.model_dump(
                        mode="json", exclude={"definition_id"}
                    ),
                }, definition_id

            def rebuild(_):
                # The verified request identifies both the preference and its original revision.
                return {
                    "definition_id": definition_id,
                    "revision": body.expected_revision + 1,
                    "preference": body.preference.model_dump(
                        mode="json", exclude={"definition_id"}
                    ),
                }

            value, receipt = commands._idempotent(
                "agent_preset_preference",
                body.command_id,
                {
                    "definition_id": definition_id,
                    "expected_revision": body.expected_revision,
                    "preference": body.preference.model_dump(mode="json"),
                },
                apply,
                rebuild,
                result_kind="session",
            )
            return {**value, "receipt": receipt.model_dump(mode="json")}

        return JSONResponse(await host.execute_command(apply_preference))

    async def quick_save(request):
        workspace_id = request.path_params.get("workspace_id")
        body = await parse_body(request, AgentQuickSaveWrite)

        def apply_quick_save():
            c, commands = write_commands(workspace_id, body.command_id)

            command_id = body.command_id or c.api.id_source.new_id("cmd")
            definition_id = (
                body.base_definition_id
                if body.base_definition_id and not body.save_as
                else derive_definition_id(body.name)
            )

            def response(version_id):
                view = commands.catalog_agent_definition(definition_id)["agent_definition"]
                return {
                    "definition_id": definition_id,
                    "available_version_id": version_id,
                    "enabled": (view.get("head") or {}).get("version_id") == version_id
                    and bool((view.get("head") or {}).get("enabled"))
                    and not view["revoked"],
                    "agent_definition": view,
                }

            def apply():
                try:
                    base = body.base_definition_id
                    existing = c.management._desired_agent_source(base or definition_id)
                    if base and (existing is None or base.startswith("builtin_")):
                        raise ValueError("Agent edit source conflict")
                    if body.save_as and (
                        not base or base == definition_id or body.expected_head_revision
                    ):
                        raise ValueError("Agent copy identity conflict")
                    if base and base == definition_id and existing.name != body.name:
                        raise ValueError("Agent name conflict: choose a distinct name")
                    source = build_quick_save_source(
                        AgentQuickSaveFields(
                            name=body.name,
                            purpose=body.purpose,
                            prompt=body.prompt,
                            tools=body.tools,
                            model=body.model,
                            generation=body.generation,
                        ),
                        existing=existing,
                        definition_id=definition_id,
                        preserve=({"tools", "generation", "model"} - body.model_fields_set)
                        if existing
                        else set(),
                        catalog=c.management.agent_publication.catalog,
                    )
                    if not body.expected_head_revision and (not base or base != definition_id):
                        doc = c.management.agent_sources.load(c.workspace_id)
                        target = next(
                            (x for x in doc.definitions if x.definition_id == definition_id), None
                        )
                        if target and not (
                            target == source and doc.revision == body.expected_source_revision + 1
                        ):
                            raise ValueError("Agent name conflict: choose a distinct name")
                    result = c.management.save_and_publish_agent(
                        source,
                        expected_source_revision=body.expected_source_revision,
                        expected_head_revision=body.expected_head_revision,
                        command_id=command_id,
                    )
                except ValueError as exc:
                    # Receipt conflicts and empty custom tool lists surface as
                    # bounded user errors, never as unhandled 500s.
                    raise ApplicationError(
                        ApplicationErrorCode.CONFLICT
                        if "conflict" in str(exc) or "receipt" in str(exc)
                        else ApplicationErrorCode.INVALID,
                        str(exc),
                    ) from None
                return response(result.available_version_id), result.available_version_id

            def rebuild(receipt):
                if receipt.result_kind == "agent_version":
                    return response(receipt.result_id)
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "Original Agent version unavailable"
                )

            payload = body.model_dump(
                mode="json", exclude={"command_id", "base_definition_id", "save_as"}
            )
            if body.base_definition_id:
                payload["base_definition_id"] = body.base_definition_id
            if body.save_as:
                payload["save_as"] = True
            if body.expected_head_revision or body.base_definition_id:
                payload["provided"] = sorted(
                    body.model_fields_set & {"tools", "model", "generation"}
                )
            # External YAML is recoverable on retry. Never automatically replay I/O
            # inside a retryable database transaction.
            value, receipt = c.journal.transact_once(
                lambda _: commands._idempotent(
                    "agent_quick_save",
                    command_id,
                    payload,
                    apply,
                    rebuild,
                    result_kind="agent_version",
                )
            )
            return {**value, "receipt": receipt.model_dump(mode="json")}

        return JSONResponse(await host.execute_command(apply_quick_save))

    root = "/v1/workspaces/{workspace_id}/agent-presets"
    quick_save_path = "/v1/agent-definitions/quick-save"
    return [
        Route(root, presets),
        Route(root + "/{definition_id}", preference, methods=["PUT"]),
        Route(quick_save_path, quick_save, methods=["POST"]),
        # Parse the body before resolving on Core, without the generic scoped wrapper.
        Route("/v1/workspaces/{workspace_id}" + quick_save_path[3:], quick_save, methods=["POST"]),
    ]
