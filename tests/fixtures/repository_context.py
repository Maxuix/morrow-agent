"""Frozen repository-context acceptance inputs; no product selection logic lives here.

Development consumers must opt in to holdout data explicitly. M0 integrity checks
validate both partitions without executing a candidate against their goldens.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

DATA = Path(__file__).with_suffix("")


class FixtureModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Location(FixtureModel):
    path: str
    line: int = Field(ge=1)
    text: str
    relation: Literal["definition", "reference", "related_test"]
    symbol: str
    target_path: str | None = None
    reference_kind: Literal["call", "import", "reexport"] | None = None


class Scenario(FixtureModel):
    scenario_id: str
    partition: Literal["development", "holdout"]
    stratum: Literal["selection", "boundary", "runtime", "provenance", "retrieval", "continuity"]
    stages: tuple[str, ...]
    targets: tuple[str, ...]
    setup: tuple[dict[str, str], ...] = ()
    actions: tuple[dict[str, object], ...]
    expected_rules: tuple[str, ...]
    excluded_rules: tuple[str, ...] = ()
    bindings: dict[str, tuple[str, ...]]
    locations: tuple[Location, ...] = ()
    invariants: tuple[str, ...] = Field(min_length=1)
    checkpoints: tuple[dict[str, object], ...] = Field(min_length=1)

    @model_validator(mode="after")
    def valid_bindings(self) -> Scenario:
        if set(self.bindings) != set(self.expected_rules):
            raise ValueError("every golden rule needs explicit target bindings")
        if set(self.expected_rules) & set(self.excluded_rules):
            raise ValueError("a rule cannot be both included and excluded")
        for targets in self.bindings.values():
            if not targets or not set(targets) <= set(self.targets):
                raise ValueError("rule bindings must name scenario targets")
        return self


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_frozen(name: str) -> dict | list:
    """Verify byte identity before interpreting inputs. Never regenerate the seal here."""
    seal = json.loads((DATA / "freeze.json").read_text(encoding="utf-8"))
    raw = (DATA / name).read_bytes()
    if digest(raw) != seal["sha256"][name]:
        raise ValueError(f"frozen repository-context input changed: {name}")
    return json.loads(raw)


def scenarios(*, include_holdout: bool = False) -> tuple[Scenario, ...]:
    names = ["development.json"]
    if include_holdout:
        names.append("holdout.json")
    return tuple(Scenario.model_validate(item) for name in names for item in read_frozen(name))


def materialize(parent: Path) -> tuple[Path, Path]:
    """Create isolated workspace/outside siblings, including real adversarial symlinks."""
    spec = read_frozen("repository.json")
    workspace = parent / "workspace"
    outside = parent / "outside"
    workspace.mkdir(parents=True, exist_ok=False)
    outside.mkdir(exist_ok=False)
    for relative, text in spec["files"].items():
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for relative, text in spec["outside_files"].items():
        path = outside / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for relative, target in spec["symlinks"].items():
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
    return workspace, outside


def materialize_large(parent: Path) -> Path:
    """Fixed 10k-file workload; generation is outside any query timing interval."""
    spec = read_frozen("performance.json")
    root = parent / "large-repository"
    root.mkdir(parents=True, exist_ok=False)
    for language, config in spec["languages"].items():
        for index in range(config["count"]):
            path = root / language / f"unit_{index:04d}{config['suffix']}"
            path.parent.mkdir(exist_ok=True)
            path.write_text(config["template"].replace("{index}", str(index)), encoding="utf-8")
    return root
