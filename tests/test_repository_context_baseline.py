"""M0 characterizations: these assert current gaps, not completion of M1/M2."""

from pathlib import Path

import pytest

from morrow.application.project_instructions import ProjectInstructionResolver
from morrow.application.prompt import DirectCodingPromptAssembler
from morrow.core.prompt import PromptProfileEvidence


def test_m0_empty_override_is_valid_and_stops_fallback(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.override.md").write_bytes(b"")
    (tmp_path / "AGENTS.md").write_text("fallback must not load", encoding="utf-8")
    resolution = ProjectInstructionResolver(tmp_path).resolve()
    assert [(ref.path, ref.byte_count) for ref in resolution.references] == [
        ("AGENTS.override.md", 0)
    ]
    assert resolution.sources[0].text == ""


@pytest.mark.parametrize("change", ["modify", "delete", "new_override"])
def test_m2_rehydrate_uses_new_evidence_and_retains_previous_reference(
    tmp_path: Path, change: str
) -> None:
    source = tmp_path / "AGENTS.md"
    source.write_text("first", encoding="utf-8")
    assembler = DirectCodingPromptAssembler(tmp_path)
    original = assembler.prepare_for_task()
    frozen = original.evidence.model_dump_json()
    if change == "modify":
        source.write_text("changed", encoding="utf-8")
    elif change == "delete":
        source.unlink()
    else:
        (tmp_path / "AGENTS.override.md").write_text("new", encoding="utf-8")

    restored = assembler.rehydrate(PromptProfileEvidence.model_validate_json(frozen))
    assert original.evidence.model_dump_json() == frozen
    assert restored.evidence != original.evidence
    assert restored.previous_evidence == original.evidence
    assert restored.project_instruction_sources != original.project_instruction_sources
    assert restored.evidence.project_instruction_sources == restored.project_instruction_sources
    assembler.verify_projection(restored)


def test_m0_unchanged_and_pre_instruction_evidence_remain_readable(tmp_path: Path) -> None:
    assembler = DirectCodingPromptAssembler(tmp_path)
    original = assembler.prepare_for_task()
    assembler.verify_projection(assembler.rehydrate(original.evidence))
    legacy = original.evidence.model_dump(mode="json")
    for key in tuple(legacy):
        if key.startswith("project_instruction_"):
            del legacy[key]
    decoded = PromptProfileEvidence.model_validate(legacy)
    assert decoded.project_instruction_sources == ()
    assert decoded.project_instruction_resolver_version is None


@pytest.mark.parametrize(
    "limits,code",
    [
        ({"max_sources": 0}, "source_count_exceeded"),
        ({"max_total_bytes": 0}, "total_bytes_exceeded"),
    ],
)
def test_m1_resolver_enforces_selection_budget(tmp_path: Path, limits, code: str) -> None:
    (tmp_path / "AGENTS.md").write_text("current", encoding="utf-8")
    resolved = ProjectInstructionResolver(tmp_path, **limits).resolve()
    assert resolved.sources == ()
    assert not resolved.complete
    assert resolved.incomplete_targets == (".",)
    assert [item.code for item in resolved.diagnostics] == [code]


def test_m1_instruction_loader_rejects_external_file_symlink(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("synthetic outside rule", encoding="utf-8")
    (workspace / "AGENTS.md").symlink_to(outside)
    resolved = ProjectInstructionResolver(workspace).resolve()
    assert resolved.sources == ()
    assert not resolved.complete
    assert resolved.diagnostics[0].code == "outside_workspace"
