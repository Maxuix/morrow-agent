"""Freeze RealTask selections, identities, and admission limits."""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Context, Decimal, localcontext
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, TypeAdapter, model_serializer, model_validator

from morrow.adapters.local.sandbox import default_sandbox_backend

from ._identity import digest
from .contracts import (
    CampaignSpec,
    ComparisonIdentity,
    Count,
    Identifier,
    Money,
    Record,
    Sha256,
    SystemVariant,
    TaskCase,
    TrialKey,
)
from .pricing import PriceSnapshot
from .qualification import HERE, ROOT, CaseCard, Qualification, binding, environment_identity

DEFAULT_PRICE = HERE / "prices/openai-gpt-5.4-mini-2026-11-08.json"
Suite = Literal["all", "coding"]
Split = Literal["development", "holdout"]
Mode = Literal["scripted", "real-plan", "live-pilot", "live-baseline", "codex-relay"]
LIVE_MODES = {"live-pilot", "live-baseline"}
RELAY_MODEL = "gpt-6-luna"
RELAY_CONTEXT = 400_000
RELAY_REQUEST_RESERVATION = 1_178_000
RELAY_VALUATION = "codex-chatgpt-subscription-unpriced-v1"
RELAY_VALUATION_SHA256 = digest(RELAY_VALUATION)
PILOT_CASE_IDS = frozenset(f"DEV-{index:02d}" for index in range(1, 6))


class Limits(Record):
    campaign_tokens: int = Field(gt=0, le=10**15)
    campaign_usd: Money | None
    max_output_tokens: int = Field(gt=0, le=128_000)

    @model_validator(mode="after")
    def validate_usd(self) -> Self:
        if self.campaign_usd is not None and (
            self.campaign_usd.currency != "USD" or Decimal(self.campaign_usd.amount) <= 0
        ):
            raise ValueError("campaign admission cap must be positive USD")
        return self


class Selection(Record):
    suite: Suite
    split: Split
    case_ids: tuple[Identifier, ...] = ()
    repetitions: int = Field(ge=1, le=100)
    seed: Count


class Reservation(Record):
    tokens: Count
    usd: Money | None


class RelayClient(Record):
    executable: str
    version: str
    executable_sha256: Sha256
    disabled_features: tuple[Identifier, ...]
    catalog_path: str | None = None
    catalog_sha256: Sha256 | None = None

    @model_serializer(mode="wrap")
    def preserve_original(self, handler):
        payload = handler(self)
        if self.catalog_path is None:
            payload.pop("catalog_path", None)
            payload.pop("catalog_sha256", None)
        return payload

    @model_validator(mode="after")
    def check_catalog(self) -> Self:
        if (self.catalog_path is None) != (self.catalog_sha256 is None):
            raise ValueError("Codex catalog path and digest must be paired")
        return self


def private_path(path: Path) -> Path:
    path = path.expanduser().resolve()
    home = Path.home().resolve()
    protected = tuple(Path(item).resolve() for item in (sys.prefix, sys.base_prefix))
    if (
        path == home
        or not path.is_relative_to(home)
        or any(path.is_relative_to(root) for root in protected)
    ):
        raise ValueError(
            "campaign requires a private path below the operator home and outside the toolchain"
        )
    return path


def campaign_directory(path: Path) -> Path:
    path = private_path(path)
    if any(
        (root / ".git").exists() or (root / ".git").is_symlink() for root in (path, *path.parents)
    ):
        raise ValueError("campaign directory must be outside every Git checkout")
    return path


def reserve(price: PriceSnapshot, limits: Limits, request_limit: int) -> Reservation:
    context = price.context_window_tokens
    if (
        price.currency != "USD"
        or limits.max_output_tokens >= context
        or price.bands[-1].max_input_tokens < context
    ):
        raise ValueError("price and output cap do not cover the full frozen context")
    with localcontext(Context(prec=64)):
        input_rate = max(
            Decimal(rate)
            for band in price.bands
            for rate in (band.uncached_input_per_million, band.cached_input_per_million)
        )
        output_rate = max(Decimal(band.output_per_million) for band in price.bands)
        usd = (
            request_limit
            * (context * input_rate + limits.max_output_tokens * output_rate)
            / Decimal(1_000_000)
        )
    return Reservation(
        tokens=request_limit * context, usd=Money(currency="USD", amount=format(usd, "f"))
    )


def schedule(
    campaign_id: str, cases: tuple[TaskCase, ...], variants: tuple[str, ...], selection: Selection
) -> tuple[TrialKey, ...]:
    pairs = [
        (case.case_id, repetition) for case in cases for repetition in range(selection.repetitions)
    ]
    random.Random(selection.seed).shuffle(pairs)
    return tuple(
        TrialKey(
            campaign_id=campaign_id, variant_id=variant, case_id=case_id, repetition=repetition
        )
        for index, (case_id, repetition) in enumerate(pairs)
        for variant in (variants if index % 2 == 0 else variants[::-1])
    )


def _file_identity(paths: list[Path]) -> str:
    return digest({p.relative_to(ROOT).as_posix(): digest(p.read_bytes()) for p in paths})


def source_identity() -> str:
    # The headless path never loads the packaged GUI. Include actual dirty source bytes.
    paths = [
        p
        for p in (ROOT / "src/morrow").rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and "gui_static" not in p.parts
    ]
    return _file_identity([*paths, ROOT / "pyproject.toml", ROOT / "uv.lock"])


def harness_identity() -> str:
    names = (
        "_identity.py",
        "_pytest_grade.py",
        "accounting.py",
        "campaign.py",
        "common.py",
        "contracts.py",
        "live_pilot.py",
        "pricing.py",
        "qualification.py",
        "relay.py",
        "qualify.py",
        "run.py",
        "trial_store.py",
        "worker.py",
    )
    return _file_identity([HERE / name for name in names])


def admit_cases(
    selection: Selection,
    catalog: Path,
    qualifications: tuple[Qualification, ...],
    environment: dict,
) -> tuple[tuple[CaseCard, ...], tuple[TaskCase, ...]]:
    from .qualification import load_cases

    certificate_by_id = {item.case_id: item for item in qualifications}
    if len(certificate_by_id) != len(qualifications):
        raise ValueError("duplicate qualification")
    cards = tuple(
        card
        for card in load_cases(catalog)
        if card.split == selection.split
        and (selection.suite == "all" or card.category in {"bugfix", "feature"})
        and (not selection.case_ids or card.case_id in selection.case_ids)
    )
    if not cards or (
        selection.case_ids and sorted(selection.case_ids) != sorted(card.case_id for card in cards)
    ):
        raise ValueError("case selection is empty, duplicated, or outside the selected suite")
    dataset = digest(catalog.read_bytes())
    cases = []
    for card in cards:
        if card.entrypoint not in {"cli_run", "session"}:
            raise ValueError("runner does not support the selected product entrypoint")
        certificate = certificate_by_id.get(card.case_id)
        if certificate is None:
            raise ValueError("selected case is missing qualification")
        cases.append(
            certificate.admit(card, binding(card, dataset_sha256=dataset, environment=environment))
        )
    return cards, tuple(cases)


def read_qualifications(path: Path) -> tuple[Qualification, ...]:
    rows = json.loads(path.read_bytes())["certificates"]
    return TypeAdapter(tuple[Qualification, ...]).validate_json(json.dumps(rows))


class FrozenCampaign(Record):
    schema_version: Literal[1] = 1
    spec: CampaignSpec
    mode: Mode
    selection: Selection
    catalog_sha256: Sha256
    price: PriceSnapshot | None
    limits: Limits
    script_sha256: Sha256 | None
    reservations: dict[Identifier, Reservation]
    approved_plan_sha256: Sha256 | None = None
    relay: RelayClient | None = None
    continuation_from_sha256: Sha256 | None = None

    @model_serializer(mode="wrap")
    def preserve_e5_wire(self, handler):
        payload = handler(self)
        if self.approved_plan_sha256 is None:
            payload.pop("approved_plan_sha256", None)
        if self.relay is None:
            payload.pop("relay", None)
        if self.continuation_from_sha256 is None:
            payload.pop("continuation_from_sha256", None)
        return payload

    @property
    def sha256(self) -> str:
        return digest(self.model_dump(mode="json"))

    @property
    def model_profile(self) -> dict:
        if self.mode == "codex-relay":
            return {
                "transport": self.mode,
                "deployment": "codex-cli-chatgpt",
                "provider": "codex",
                "model_snapshot": RELAY_MODEL,
                "reasoning_effort": "medium",
                "text_only": True,
                "context_window_tokens": RELAY_CONTEXT,
                "reported_output_token_limit": self.limits.max_output_tokens,
                "provider_output_cap_enforced": False,
                "client_version": self.relay.version,
                "client_sha256": self.relay.executable_sha256,
                "disabled_features": self.relay.disabled_features,
                **(
                    {"model_catalog_sha256": self.relay.catalog_sha256}
                    if self.relay.catalog_sha256
                    else {}
                ),
            }
        return {
            "transport": self.mode,
            "deployment": self.price.deployment,
            "model_snapshot": self.price.model_snapshot,
            "provider": self.price.provider,
            "service_tier": self.price.service_tier,
            "reasoning_effort": "medium",
            "text_only": True,
            "context_window_tokens": self.price.context_window_tokens,
            "max_output_tokens": self.limits.max_output_tokens,
            "script_sha256": self.script_sha256,
            **(
                {"store": False, "sdk_retries": 0, "routing": "direct-no-proxy"}
                if self.mode in LIVE_MODES
                else {}
            ),
        }

    @property
    def policy_profile(self) -> dict:
        return {
            "permission": "auto-sandboxed",
            "backend": "macos-seatbelt",
            "top_level_concurrency": 1,
            "external_assistance": "disabled",
            "local_state": "fresh-per-trial",
            "unknown_exposure": "retain-reservation-and-stop",
            "rerun_agent": "disabled",
            **(
                {"approved_plan_sha256": self.approved_plan_sha256, "request_framing_bytes": 4096}
                if self.mode == "live-pilot"
                else {
                    "approved_plan_sha256": self.approved_plan_sha256,
                    "request_reservation_tokens": RELAY_REQUEST_RESERVATION,
                    "unknown_exposure": "retain-token-reservation-and-stop",
                    "currency_cost": "unavailable",
                    **(
                        {"continuation_from_sha256": self.continuation_from_sha256}
                        if self.continuation_from_sha256
                        else {}
                    ),
                }
                if self.mode == "codex-relay"
                else {}
            ),
            **({"request_framing_bytes": 4096} if self.mode == "live-baseline" else {}),
            "limits": self.limits.model_dump(mode="json"),
            "reservations": {
                key: value.model_dump(mode="json") for key, value in self.reservations.items()
            },
        }

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        variants = self.spec.variants
        if self.spec.schedule != schedule(
            self.spec.campaign_id,
            self.spec.cases,
            tuple(v.variant_id for v in variants),
            self.selection,
        ):
            raise ValueError("frozen schedule has missing, duplicate, or misordered positions")
        if self.reservations.keys() != {case.case_id for case in self.spec.cases}:
            raise ValueError("reservations differ from selected cases")
        if (self.mode == "scripted") != (self.script_sha256 is not None):
            raise ValueError("script identity does not match the execution mode")
        if self.mode == "scripted" and self.spec.kind != "diagnostic":
            raise ValueError("scripted trials require a diagnostic campaign")
        if self.mode == "real-plan" and (self.spec.kind == "diagnostic" or len(variants) != 1):
            raise ValueError("real-run plan requires one real variant")
        pilot_modes = {"live-pilot", "codex-relay"}
        if (self.mode in {*LIVE_MODES, "codex-relay"}) != (self.approved_plan_sha256 is not None):
            raise ValueError("live execution requires an approved plan reference")
        relay = self.mode == "codex-relay"
        cases = {case.case_id for case in self.spec.cases}
        if self.continuation_from_sha256 and (
            not relay
            or self.relay is None
            or self.relay.catalog_sha256 is None
            or not cases < PILOT_CASE_IDS
            or cases != set(self.selection.case_ids)
        ):
            raise ValueError("continuation requires a hardened relay and a strict Pilot subset")
        if (
            relay != (self.relay is not None)
            or relay != (self.price is None)
            or relay != (self.limits.campaign_usd is None)
            or any(relay != (item.usd is None) for item in self.reservations.values())
        ):
            raise ValueError("relay mode requires its own token-only reservation and valuation")
        if self.mode == "live-baseline" and (
            self.spec.kind != "baseline"
            or len(variants) != 1
            or self.selection.suite != "all"
            or self.selection.split != "holdout"
            or self.selection.repetitions != 3
            or len(self.spec.cases) != 30
            or self.price.service_tier != "default"
        ):
            raise ValueError("live baseline requires the frozen 30-case, three-repeat holdout plan")
        if self.mode in pilot_modes and (
            self.spec.kind != "pilot"
            or len(variants) != 1
            or self.selection.suite != "all"
            or self.selection.split != "development"
            or self.selection.repetitions != 1
            or (not self.continuation_from_sha256 and cases != PILOT_CASE_IDS)
            or (
                not relay
                and (
                    self.price.service_tier != "default"
                    or self.price.model_snapshot != "gpt-5.4-mini-2026-03-17"
                )
            )
        ):
            raise ValueError("live execution is restricted to the authorized five-case Pilot")
        if len(variants) > 2 or self.spec.kind == "comparison":
            raise ValueError("E5 supports one or two diagnostic lanes, or one real lane")
        valuation = RELAY_VALUATION if relay else self.price.valuation_id
        valuation_sha = RELAY_VALUATION_SHA256 if relay else self.price.sha256
        for variant in variants:
            if (
                variant.valuation_id != valuation
                or variant.price_snapshot_sha256 != valuation_sha
                or variant.identity.valuation != valuation_sha
                or variant.identity.model != digest(self.model_profile)
                or variant.identity.policy != digest(self.policy_profile)
            ):
                raise ValueError("variant profile differs from frozen manifest")
        return self


def build_campaign(
    campaign_id: str,
    selection: Selection,
    variants: tuple[str, ...],
    *,
    mode: Mode,
    kind: Literal["diagnostic", "pilot", "baseline"],
    limits: Limits,
    price: PriceSnapshot | None,
    catalog: Path,
    qualifications: tuple[Qualification, ...],
    script_sha256: str | None,
    approved_plan_sha256: str | None = None,
    relay: RelayClient | None = None,
    continuation_from_sha256: str | None = None,
) -> FrozenCampaign:
    if not variants or len(variants) > 2 or len(set(variants)) != len(variants):
        raise ValueError("declare one or two unique variants")
    environment = environment_identity()
    cards, cases = admit_cases(selection, catalog, qualifications, environment)
    if kind == "pilot" and (selection.split != "development" or selection.repetitions != 1):
        raise ValueError("pilot requires development cases and one repetition")
    if kind == "baseline" and selection.split != "holdout":
        raise ValueError("baseline requires holdout cases")
    if (
        price is not None
        and mode != "scripted"
        and not price.valid_from <= datetime.now(UTC) < price.valid_until
    ):
        raise ValueError("real-run plan requires a current price snapshot")
    catalog_sha = digest(catalog.read_bytes())
    fields = {
        "mode": mode,
        "selection": selection,
        "catalog_sha256": catalog_sha,
        "price": price,
        "limits": limits,
        "script_sha256": script_sha256,
        "approved_plan_sha256": approved_plan_sha256,
        "relay": relay,
        "continuation_from_sha256": continuation_from_sha256,
        "reservations": {
            card.case_id: reserve(price, limits, card.request_limit)
            if price
            else Reservation(tokens=card.request_limit * RELAY_CONTEXT, usd=None)
            for card in cards
        },
    }
    profiles = FrozenCampaign.model_construct(**fields)
    identity = ComparisonIdentity(
        subject=source_identity(),
        harness=harness_identity(),
        dataset=digest(
            {"catalog": catalog_sha, "cases": [case.model_dump(mode="json") for case in cases]}
        ),
        model=digest(profiles.model_profile),
        environment=digest(
            {
                "qualification": environment,
                "logical_cpu_count": os.cpu_count(),
                "worker_environment": "isolated-defaults-v1",
                "workspace_state": "fresh",
            }
        ),
        policy=digest(profiles.policy_profile),
        valuation=price.sha256 if price else RELAY_VALUATION_SHA256,
    )
    spec = CampaignSpec(
        campaign_id=campaign_id,
        kind=kind,
        cases=cases,
        variants=tuple(
            SystemVariant(
                variant_id=name,
                identity=identity,
                valuation_id=price.valuation_id if price else RELAY_VALUATION,
                price_snapshot_sha256=price.sha256 if price else RELAY_VALUATION_SHA256,
            )
            for name in variants
        ),
        schedule=schedule(campaign_id, cases, variants, selection),
    )
    return FrozenCampaign(spec=spec, **fields)


def preflight(
    frozen: FrozenCampaign,
    catalog: Path,
    qualifications: tuple[Qualification, ...],
    script_sha: str | None,
) -> tuple[CaseCard, ...]:
    capability = default_sandbox_backend().probe()
    if (
        sys.platform != "darwin"
        or capability.backend != "macos-seatbelt"
        or not capability.supported
        or capability.executable != "/usr/bin/sandbox-exec"
    ):
        raise ValueError("qualified macOS Seatbelt backend is required")
    if (
        subprocess.run(
            [
                capability.executable,
                "-p",
                "(version 1) (allow default) (deny network*)",
                "--",
                "/usr/bin/true",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).returncode
        != 0
    ):
        raise ValueError("Seatbelt could not apply the native policy")
    if digest(catalog.read_bytes()) != frozen.catalog_sha256:
        raise ValueError("catalog differs from frozen manifest")
    current = build_campaign(
        frozen.spec.campaign_id,
        frozen.selection,
        tuple(v.variant_id for v in frozen.spec.variants),
        mode=frozen.mode,
        kind=frozen.spec.kind,
        limits=frozen.limits,
        price=frozen.price,
        catalog=catalog,
        qualifications=qualifications,
        script_sha256=script_sha,
        approved_plan_sha256=frozen.approved_plan_sha256,
        relay=frozen.relay,
        continuation_from_sha256=frozen.continuation_from_sha256,
    )
    if current != frozen:
        raise ValueError("preflight identities differ from frozen manifest")
    from .qualification import load_cases

    ids = {case.case_id for case in frozen.spec.cases}
    return tuple(case for case in load_cases(catalog) if case.case_id in ids)


def validate_approval(approved: FrozenCampaign, live: FrozenCampaign) -> None:
    continuation = live.continuation_from_sha256 is not None
    selected = (
        set(live.selection.case_ids)
        if continuation
        else {case.case_id for case in approved.spec.cases}
    )
    expected_selection = (
        approved.selection.model_copy(update={"case_ids": live.selection.case_ids})
        if continuation
        else approved.selection
    )
    expected_tokens = {
        case: cap.tokens for case, cap in approved.reservations.items() if case in selected
    }
    approved_positions = [
        (row.case_id, row.variant_id, row.repetition)
        for row in approved.spec.schedule
        if row.case_id in selected
    ]
    positions = [(row.case_id, row.variant_id, row.repetition) for row in live.spec.schedule]
    if (
        approved.mode != "real-plan"
        or (approved.spec.kind, live.mode)
        not in {("pilot", "live-pilot"), ("pilot", "codex-relay"), ("baseline", "live-baseline")}
        or live.spec.kind != approved.spec.kind
        or live.approved_plan_sha256 != approved.sha256
        or live.selection != expected_selection
        or live.spec.cases
        != tuple(case for case in approved.spec.cases if case.case_id in selected)
        or live.catalog_sha256 != approved.catalog_sha256
        or live.limits.campaign_tokens
        != (sum(expected_tokens.values()) if continuation else approved.limits.campaign_tokens)
        or live.limits.max_output_tokens != approved.limits.max_output_tokens
        or {case: cap.tokens for case, cap in live.reservations.items()} != expected_tokens
        or (
            live.mode in LIVE_MODES
            and (
                live.price != approved.price
                or live.limits != approved.limits
                or live.reservations != approved.reservations
            )
        )
        or (
            sorted(positions) != sorted(approved_positions)
            if continuation
            else positions != approved_positions
        )
        or any(
            getattr(live.spec.variants[0].identity, field)
            != getattr(approved.spec.variants[0].identity, field)
            for field in (
                (
                    ("subject", "environment")
                    if continuation
                    else ("subject", "dataset", "environment")
                )
                if live.mode == "codex-relay"
                else ("subject", "dataset", "environment", "valuation")
                + (("harness",) if live.mode == "live-baseline" else ())
            )
        )
    ):
        raise ValueError(
            "live Pilot differs from the approved cases, bounds, or measurement identity"
        )


def prepare_pilot(
    campaign_id: str,
    approved: FrozenCampaign,
    catalog: Path,
    qualifications: tuple[Qualification, ...],
    *,
    relay: RelayClient | None = None,
    continuation_from_sha256: str | None = None,
    remaining_cases: tuple[str, ...] = (),
) -> FrozenCampaign:
    selection = approved.selection
    limits = approved.limits
    if relay:
        limits = limits.model_copy(update={"campaign_usd": None})
    if continuation_from_sha256:
        selection = selection.model_copy(update={"case_ids": remaining_cases})
        limits = limits.model_copy(
            update={
                "campaign_tokens": sum(
                    approved.reservations[case].tokens for case in remaining_cases
                ),
            }
        )
    live = build_campaign(
        campaign_id,
        selection,
        tuple(variant.variant_id for variant in approved.spec.variants),
        mode="codex-relay" if relay else "live-pilot",
        kind="pilot",
        limits=limits,
        price=None if relay else approved.price,
        catalog=catalog,
        qualifications=qualifications,
        script_sha256=None,
        approved_plan_sha256=approved.sha256,
        relay=relay,
        continuation_from_sha256=continuation_from_sha256,
    )
    validate_approval(approved, live)
    return live


def prepare_baseline(campaign_id, approved, catalog, qualifications) -> FrozenCampaign:
    live = build_campaign(
        campaign_id,
        approved.selection,
        tuple(variant.variant_id for variant in approved.spec.variants),
        mode="live-baseline",
        kind="baseline",
        limits=approved.limits,
        price=approved.price,
        catalog=catalog,
        qualifications=qualifications,
        script_sha256=None,
        approved_plan_sha256=approved.sha256,
    )
    validate_approval(approved, live)
    return live
