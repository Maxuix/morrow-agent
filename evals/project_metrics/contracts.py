"""Versioned, immutable RealTask records. Collection and pricing live outside this wire."""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_serializer,
    model_validator,
)

from ._identity import digest

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Count = Annotated[int, Field(ge=0)]
Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Completeness = Literal["complete", "partial", "unavailable"]
Autonomy = Literal["autonomous", "human_assisted", "external_controller_assisted"]


class Record(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, revalidate_instances="always"
    )


class RealTaskRecord(Record):
    protocol: Literal["realtask-v1"] = "realtask-v1"
    schema_version: Literal[1] = 1


class TaskCase(Record):
    case_id: Identifier
    family_id: Identifier
    split: Literal["development", "holdout"]
    source_kind: Literal["original", "derived", "synthetic"]
    entrypoint: Literal["cli_run", "session", "workflow"]
    case_sha256: Sha256
    fixture_sha256: Sha256
    grader_sha256: Sha256
    qualification_sha256: Sha256 | None = None


class ComparisonIdentity(Record):
    subject: Sha256
    harness: Sha256
    dataset: Sha256
    model: Sha256
    environment: Sha256
    policy: Sha256
    valuation: Sha256


class SystemVariant(Record):
    variant_id: Identifier
    identity: ComparisonIdentity
    valuation_id: Identifier
    price_snapshot_sha256: Sha256


class TrialKey(Record):
    campaign_id: Identifier
    variant_id: Identifier
    case_id: Identifier
    repetition: Count

    @property
    def trial_id(self) -> str:
        return digest(self.model_dump(mode="json"))


class CampaignSpec(RealTaskRecord):
    campaign_id: Identifier
    kind: Literal["diagnostic", "pilot", "baseline", "comparison"]
    allowed_comparison_change: Literal["subject"] | None = None
    cases: Annotated[tuple[TaskCase, ...], Field(min_length=1)]
    variants: Annotated[tuple[SystemVariant, ...], Field(min_length=1)]
    schedule: Annotated[tuple[TrialKey, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def check_schedule(self) -> Self:
        case_ids = {case.case_id for case in self.cases}
        variant_ids = {variant.variant_id for variant in self.variants}
        if len(case_ids) != len(self.cases) or len(variant_ids) != len(self.variants):
            raise ValueError("duplicate case or variant")
        if len(set(self.schedule)) != len(self.schedule):
            raise ValueError("duplicate scheduled trial")
        if any(key.campaign_id != self.campaign_id for key in self.schedule):
            raise ValueError("schedule belongs to another campaign")
        if {key.case_id for key in self.schedule} != case_ids or {
            key.variant_id for key in self.schedule
        } != variant_ids:
            raise ValueError("schedule and declared cases or variants differ")
        if self.kind != "diagnostic" and any(c.qualification_sha256 is None for c in self.cases):
            raise ValueError("frozen non-diagnostic cases need qualification references")
        if self.allowed_comparison_change and self.kind != "comparison":
            raise ValueError("comparison change requires a comparison campaign")
        return self

    @property
    def sha256(self) -> str:
        return digest(self.model_dump(mode="json"))


TimeScope = Literal[
    "task_wall",
    "active_runtime",
    "trial_wall",
    "setup",
    "external_grader",
    "first_visible_activity",
    "queue_wait",
    "retry_wait",
    "approval_wait",
    "human_response_wait",
]


class Duration(Record):
    completeness: Completeness
    seconds: Seconds | None = None
    clock_domain_id: Identifier | None = None
    started_at_utc: AwareDatetime | None = None
    ended_at_utc: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_measurement(self) -> Self:
        if any(
            stamp is not None and stamp.utcoffset() != timedelta(0)
            for stamp in (self.started_at_utc, self.ended_at_utc)
        ):
            raise ValueError("audit timestamps must be UTC")
        if self.completeness == "complete" and self.seconds is None:
            raise ValueError("complete timing needs a duration")
        if self.completeness == "unavailable" and self.seconds is not None:
            raise ValueError("unavailable timing cannot carry a duration")
        if self.seconds is not None and self.clock_domain_id is None:
            raise ValueError("measured timing needs a clock domain")
        return self


class TimeMeasurement(Duration):
    scope: TimeScope


class RequestKey(Record):
    source: Identifier
    request_id: Identifier


class RequestUsage(Record):
    key: RequestKey
    purpose: Identifier
    input_tokens: Count | None = None
    output_tokens: Count | None = None
    total_tokens: Count | None = None
    first_response_token: Duration | None = None
    snapshot_complete: Literal[False] | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_wire(self, handler):
        payload = handler(self)
        if self.snapshot_complete is None:
            payload.pop("snapshot_complete", None)
        return payload

    @model_validator(mode="after")
    def check_total(self) -> Self:
        if self.total_tokens is None:
            return self
        if self.total_tokens < (self.input_tokens or 0) + (self.output_tokens or 0):
            raise ValueError("request total is below known token counts")
        if (
            self.input_tokens is not None
            and self.output_tokens is not None
            and self.total_tokens != self.input_tokens + self.output_tokens
        ):
            raise ValueError("request total differs from input plus output")
        return self

    @property
    def complete(self) -> bool:
        return self.snapshot_complete is not False and None not in (
            self.input_tokens,
            self.output_tokens,
            self.total_tokens,
        )

    @property
    def known_tokens(self) -> int | None:
        if self.total_tokens is not None:
            return self.total_tokens
        known = [value for value in (self.input_tokens, self.output_tokens) if value is not None]
        return sum(known) if known else None


class Money(Record):
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
    amount: Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,23})(\.[0-9]{1,18})?$")]


class CostEstimate(RealTaskRecord):
    source: Literal["provider_reported", "rate_card_estimate", "invoice_reconciled"]
    scope: Literal["product_model", "external_grader", "tool_infrastructure", "assistance"]
    valuation_id: Identifier
    price_snapshot_sha256: Sha256 | None = None
    known_amounts: tuple[Money, ...] = ()
    priced_requests: Count
    expected_requests: Count | None
    unknown_reason: (
        Literal["missing_usage", "missing_price", "unknown_requests", "unattributed", "mixed"]
        | None
    ) = None

    @model_validator(mode="after")
    def check_coverage(self) -> Self:
        if (self.source == "rate_card_estimate") != (self.price_snapshot_sha256 is not None):
            raise ValueError("rate-card estimates require a price snapshot")
        if len({amount.currency for amount in self.known_amounts}) != len(self.known_amounts):
            raise ValueError("duplicate currency in a valuation")
        if self.expected_requests is not None and self.priced_requests > self.expected_requests:
            raise ValueError("priced requests exceed inventory")
        if self.priced_requests and not self.known_amounts:
            raise ValueError("priced requests need a known amount")
        if self.priced_requests == self.expected_requests:
            if not self.known_amounts or self.unknown_reason is not None:
                raise ValueError("complete valuation needs an amount and no unknown reason")
            if self.expected_requests == 0 and any(
                amount.amount.strip("0.") for amount in self.known_amounts
            ):
                raise ValueError("zero requests cannot have a nonzero request cost")
        elif self.unknown_reason is None:
            raise ValueError("incomplete valuation needs an unknown reason")
        return self

    @property
    def completeness(self) -> Completeness:
        if self.priced_requests == self.expected_requests:
            return "complete"
        return "partial" if self.known_amounts else "unavailable"


FailureCause = Literal[
    "agent", "provider", "tool", "environment", "harness", "budget", "cancelled", "evidence"
]


class ArtifactRef(Record):
    artifact_id: Identifier
    sha256: Sha256


class TrialResult(RealTaskRecord):
    key: TrialKey
    campaign_sha256: Sha256
    root_task_id: Identifier | None = None
    execution_status: Literal["planned", "running", "finished", "interrupted", "not_started"]
    termination: (
        Literal["delivered", "failed", "timeout", "cancelled", "budget_exhausted"] | None
    ) = None
    grader_verdict: Literal["pass", "fail", "not_evaluated", "grader_error"]
    assistance: tuple[Literal["human", "external_controller"], ...] | None
    failure_causes: tuple[FailureCause, ...] = ()
    within_limits: bool | None = None
    scope_ok: bool | None = None
    final_artifact_sha256: Sha256 | None = None
    graded_artifact_sha256: Sha256 | None = None
    grader_sha256: Sha256 | None = None
    grader_evidence_sha256: Sha256 | None = None
    timing: tuple[TimeMeasurement, ...] = ()
    request_inventory_complete: bool = False
    requests: tuple[RequestUsage, ...] = ()
    costs: tuple[CostEstimate, ...] = ()
    artifacts: tuple[ArtifactRef, ...] = ()

    @model_validator(mode="after")
    def check_evidence(self) -> Self:
        if self.execution_status == "finished" and not (self.termination and self.root_task_id):
            raise ValueError("finished trial needs a root task and termination")
        if self.execution_status in ("planned", "running", "not_started") and self.termination:
            raise ValueError("termination requires a finished or interrupted trial")
        if self.execution_status in ("planned", "not_started") and (
            self.root_task_id is not None
            or self.assistance is not None
            or self.requests
            or self.final_artifact_sha256 is not None
        ):
            raise ValueError("unstarted trial cannot carry product execution evidence")
        if self.grader_verdict == "grader_error" and self.execution_status not in (
            "finished",
            "interrupted",
        ):
            raise ValueError("grader errors require an ended trial")
        if self.grader_verdict in ("pass", "fail") and (
            self.execution_status not in ("finished", "interrupted")
            or self.final_artifact_sha256 is None
            or self.final_artifact_sha256 != self.graded_artifact_sha256
            or self.grader_sha256 is None
            or self.grader_evidence_sha256 is None
        ):
            raise ValueError("verdict must bind evidence to the final artifact")
        for keys in (
            [entry.scope for entry in self.timing],
            [entry.key for entry in self.requests],
            [(entry.source, entry.scope) for entry in self.costs],
            [entry.artifact_id for entry in self.artifacts],
            self.failure_causes,
            self.assistance or (),
        ):
            if len(set(keys)) != len(keys):
                raise ValueError("duplicate measurement, evidence or assistance entry")
        expected = len(self.requests) if self.request_inventory_complete else None
        for cost in self.costs:
            if cost.scope == "product_model" and (
                cost.expected_requests != expected or cost.priced_requests > len(self.requests)
            ):
                raise ValueError("product cost coverage differs from request inventory")
        return self

    @property
    def autonomy(self) -> Autonomy | None:
        if self.assistance is None:
            return None
        if "external_controller" in self.assistance:
            return "external_controller_assisted"
        return "human_assisted" if self.assistance else "autonomous"

    @property
    def autonomous_success(self) -> bool | None:
        if (
            self.execution_status != "finished"
            or self.grader_verdict == "grader_error"
            or {"harness", "evidence"}.intersection(self.failure_causes)
        ):
            return None
        if (
            self.termination != "delivered"
            or self.grader_verdict == "fail"
            or self.scope_ok is False
            or self.within_limits is False
            or self.autonomy in ("human_assisted", "external_controller_assisted")
        ):
            return False
        if (
            self.grader_verdict == "pass"
            and self.scope_ok is True
            and self.within_limits is True
            and self.autonomy == "autonomous"
        ):
            return True
        return None

    @property
    def usage_completeness(self) -> Completeness:
        if self.request_inventory_complete and all(row.complete for row in self.requests):
            return "complete"
        return (
            "partial"
            if any(row.known_tokens is not None for row in self.requests)
            else "unavailable"
        )


class SealedTrial(Record):
    result: TrialResult
    sha256: Sha256

    @classmethod
    def seal(cls, result: TrialResult) -> Self:
        return cls(result=result, sha256=digest(result.model_dump(mode="json")))

    @model_validator(mode="after")
    def check_digest(self) -> Self:
        if self.sha256 != digest(self.result.model_dump(mode="json")):
            raise ValueError("trial digest mismatch")
        return self
