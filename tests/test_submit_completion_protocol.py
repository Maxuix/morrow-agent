"""Completion-protocol regressions for the workflow leaf submit tool.

Covers the TextResult incident: a node whose only output contract is a
TextResult must complete through the final assistant reply, its submit tool
must say so explicitly, and an empty submission must answer with the stable
``empty_submission`` correction instead of an opaque value_error.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from fixtures.testing import make_run_policy
from morrow.application.workflows.submit import make_submit_node_result_tool
from morrow.core.workflows.contracts import OutputContract
from morrow.runtime.tool_arguments import ToolArgumentsValidationError
from morrow.runtime.tools import ToolExecutor, ToolRegistry

TEXT_RESULT_CONTRACT = OutputContract(kind="TextResult", slot="result")

VALID_REPLAN = {
    "schema_version": 2,
    "reason": "missing_dependency",
    "affected_facts": [{"summary": "缺少 utils 模块", "impact": "invalidate"}],
}


class RecordingHooks:
    def __init__(self) -> None:
        self.arguments = None
        self.call_id = None

    def submit_node_result(self, arguments, *, call_id=None, agent_run_id=None):
        self.arguments = arguments
        self.call_id = call_id
        return {"submitted": True}, ()


def _tool(contract, hooks=None):
    return make_submit_node_result_tool(hooks or RecordingHooks(), (contract,))


def _executor(tool) -> ToolExecutor:
    registry = ToolRegistry()
    registry.register(tool)
    return ToolExecutor(registry.snapshot(), make_run_policy())


def _call(name: str, arguments: dict):
    return SimpleNamespace(
        id="call_1", name=name, arguments=json.dumps(arguments, ensure_ascii=False)
    )


def test_text_result_node_switches_to_the_replan_only_protocol():
    tool = _tool(TEXT_RESULT_CONTRACT)
    schema = tool.definition.function.parameters

    # The declared-but-empty outputs slot keeps the curated rejection on the
    # pydantic pass; a JSON required entry would only answer with a generic
    # missing-field error.
    assert schema["properties"]["outputs"] == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
        "minProperties": 0,
    }
    assert "replan" not in schema.get("required", [])
    description = tool.definition.function.description
    assert "NO structured output slots" in description
    assert "final report" in description
    # The current protocol lets such a node register delivered files.
    assert "deliverables" in description
    assert schema["properties"]["deliverables"]["type"] == "object"


def test_current_protocol_requires_delivery_support():
    current = _tool(OutputContract(kind="SynthesisReport", slot="report"))
    assert current.definition.function.parameters["properties"]["deliverables"]["type"]
    with pytest.raises(ValueError, match="unsupported submission protocol"):
        make_submit_node_result_tool(RecordingHooks(), (TEXT_RESULT_CONTRACT,), protocol_version=1)


def test_empty_submission_names_the_completion_protocol():
    tool = _tool(TEXT_RESULT_CONTRACT)
    with pytest.raises(ToolArgumentsValidationError) as exc:
        tool.arguments_validator.validate(json.dumps({"outputs": {}, "summary": "调查完成"}))

    assert exc.value.code == "empty_submission"
    assert "最终答复" in str(exc.value)
    assert exc.value.details == ({"path": "$", "type": "empty_submission"},)


def test_structured_slot_on_a_text_result_node_is_rejected_at_the_schema():
    tool = _tool(TEXT_RESULT_CONTRACT)
    with pytest.raises(ToolArgumentsValidationError) as exc:
        tool.arguments_validator.validate(json.dumps({"outputs": {"result": {"text": "x"}}}))

    assert exc.value.details == ({"path": "outputs.result", "type": "additionalProperties"},)


def test_structured_node_keeps_its_slot_requirements():
    tool = _tool(OutputContract(kind="PlanArtifact", slot="plan"))
    with pytest.raises(ToolArgumentsValidationError) as exc:
        tool.arguments_validator.validate(json.dumps({"outputs": {}}))

    assert exc.value.details == ({"path": "outputs.plan", "type": "missing"},)


def test_mixed_node_description_excludes_text_result_from_submission():
    tool = _tool(
        OutputContract(kind="PlanArtifact", slot="plan"),
    )
    plain = tool.definition.function.description
    assert "TextResult outputs are never submitted here" not in plain

    mixed = make_submit_node_result_tool(
        RecordingHooks(),
        (OutputContract(kind="PlanArtifact", slot="plan"), TEXT_RESULT_CONTRACT),
    )
    assert "TextResult outputs are never submitted here" in mixed.definition.function.description


def test_replan_only_submission_reaches_the_hook_with_replan_intact():
    hooks = RecordingHooks()
    executor = _executor(_tool(TEXT_RESULT_CONTRACT, hooks))

    outcome = asyncio.run(
        executor.execute(_call("submit_node_result", {"outputs": {}, "replan": VALID_REPLAN}))
    )

    assert outcome.ok
    assert json.loads(outcome.envelope)["result"] == {"submitted": True}
    assert hooks.arguments is not None
    assert hooks.arguments.outputs == {}
    assert hooks.arguments.replan is not None
    assert hooks.arguments.replan.reason == "missing_dependency"


def test_empty_submission_outcome_carries_the_stable_reason():
    executor = _executor(_tool(TEXT_RESULT_CONTRACT))

    outcome = asyncio.run(
        executor.execute(_call("submit_node_result", {"outputs": {}, "summary": "ok"}))
    )

    assert not outcome.ok
    assert outcome.validation_reason == "empty_submission"
    assert outcome.validation_path == "$"
    error = json.loads(outcome.envelope)["error"]
    assert error["reason"] == "empty_submission"
    assert "最终答复" in error["message"]
    assert error["details"] == [{"path": "$", "type": "empty_submission"}]


def test_submission_digest_includes_delivery_map():

    from morrow.application.workflows.submit import submission_digest
    from morrow.core.domain import canonical_json_bytes, sha256_digest
    from morrow.core.workflows.contracts import PlanArtifact

    payload = PlanArtifact(steps=("do it",))
    expected = sha256_digest(
        canonical_json_bytes(
            {
                "outputs": {"plan": payload.model_dump(mode="json")},
                "summary": "submitted",
                "evidence_refs": ["tex_1"],
                "deliverables": {},
            }
        )
    )
    assert submission_digest({"plan": payload}, "submitted", ("tex_1",), None, {}) == expected
    assert (
        submission_digest(
            {"plan": payload},
            "submitted",
            ("tex_1",),
            None,
            deliverables={"plan": [{"path": "a.py", "label": None}]},
        )
        != expected
    )
