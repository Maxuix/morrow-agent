from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from morrow.core.accounting import TaskRequestLedger

with pytest.MonkeyPatch.context() as path:
    path.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.project_metrics import run, trial_store, worker
    from evals.project_metrics._identity import digest
    from evals.project_metrics.campaign import (
        DEFAULT_PRICE,
        Limits,
        RelayClient,
        Selection,
        build_campaign,
        prepare_pilot,
    )
    from evals.project_metrics.contracts import Money
    from evals.project_metrics.pricing import PriceSnapshot
    from evals.project_metrics.qualification import (
        CaseCard,
        binding,
        environment_identity,
        qualify,
    )
    from evals.project_metrics.relay import CodexRelay
    from evals.project_metrics.report import write_bundle
    from evals.project_metrics.report_data import Evidence, report


@pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("CODEX_SANDBOX") == "seatbelt",
    reason="RealTask uses the qualified macOS Seatbelt layout",
)
@pytest.mark.parametrize("tool_content", [None, "", "   ", "Reading state."])
async def test_relay_session_preserves_root_usage_seals_and_unpriced_reports(
    monkeypatch, tool_content
):
    with tempfile.TemporaryDirectory(prefix="morrow-relay-e2e-", dir=Path.home()) as temporary:
        private = Path(temporary)
        cards = tuple(
            CaseCard(
                case_id=f"DEV-{index:02d}",
                family_id=f"relay-probe-{index}",
                split="development",
                source_kind="synthetic",
                source_ref="offline relay integration fixture",
                entrypoint="session",
                category="continuation",
                instruction="Read state.txt and wait for a follow-up.",
                follow_up="Confirm the state as JSON.",
                follow_up_trigger="first_turn_terminal",
                fixture={"state.txt": "complete"},
                expected_answer={"state": "complete"},
                request_limit=5,
            )
            for index in range(1, 6)
        )
        catalog = private / "cases.json"
        catalog.write_text(json.dumps([card.model_dump(mode="json") for card in cards]))
        environment = environment_identity()
        certificates = tuple(
            qualify(
                card,
                private / f"qualification-{card.case_id}",
                binding(
                    card,
                    dataset_sha256=digest(catalog.read_bytes()),
                    environment=environment,
                ),
            )
            for card in cards
        )
        today = datetime.now(UTC)
        price = PriceSnapshot.model_validate_json(DEFAULT_PRICE.read_bytes()).model_copy(
            update={
                "valid_from": today - timedelta(days=1),
                "valid_until": today + timedelta(days=1),
            }
        )
        approved = build_campaign(
            "approved",
            Selection(suite="all", split="development", repetitions=1, seed=42),
            ("morrow",),
            mode="real-plan",
            kind="pilot",
            limits=Limits(
                campaign_tokens=10_000_000,
                campaign_usd=Money(currency="USD", amount="100"),
                max_output_tokens=4096,
            ),
            price=price,
            catalog=catalog,
            qualifications=certificates,
            script_sha256=None,
        )
        client = RelayClient(
            executable="/offline/unused-codex",
            version="fixture",
            executable_sha256="a" * 64,
            disabled_features=("shell_tool",),
        )
        frozen = prepare_pilot("relay", approved, catalog, certificates, relay=client)
        directory = private / "campaign"
        run.create(directory, frozen)
        trial_store.publish(directory / "approved-plan.json", approved)
        key = frozen.spec.schedule[0]
        case = next(card for card in cards if card.case_id == key.case_id)
        slot = run.admit(directory, frozen, key)
        relay = CodexRelay(slot.folder, frozen, case)
        answers = iter(
            [
                {
                    "content": tool_content,
                    "tool_calls": [
                        {"name": "read", "arguments_json": json.dumps({"path": "state.txt"})}
                    ],
                },
                {"content": "Ready for the follow-up.", "tool_calls": []},
                {"content": json.dumps({"state": "complete"}), "tool_calls": []},
            ]
        )
        calls = 0

        async def codex(_prompt):
            nonlocal calls
            calls += 1
            events = [
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": json.dumps(next(answers))},
                },
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 20, "cached_input_tokens": 5, "output_tokens": 4},
                },
            ]
            return b"\n".join(json.dumps(event).encode() for event in events), 0

        monkeypatch.setattr(relay, "_codex", codex)
        started = worker.now()
        await worker.drive(
            slot.folder, frozen, case, key, (), relay=relay, credential="offline-fixture"
        )
        sealed = run.seal(slot, frozen, case, started=started)
        original = (slot.folder / "result.json").read_bytes()
        slots = trial_store.inspect(directory, frozen)
        audit = trial_store.audit(frozen, slots)
        output = report(Evidence.load(directory))
        write_bundle(private / "report", output)

        assert sealed.result.autonomous_success is True
        assert sealed.result.usage_completeness == "complete"
        assert calls == len(sealed.result.requests) == 3
        assert audit["budget"]["charged_tokens"] == 72
        assert audit["budget"]["charged_usd"] is None
        assert audit["budget"]["unknown_exposure"] == []
        assert output["valuation"]["kind"] == "unavailable"
        assert output["variants"]["morrow"]["product_model_cost"]["total_usd"] is None
        assert not output["variants"]["morrow"]["data_complete"]
        for name in ("turn-0.json", "turn-1.json"):
            ledger = trial_store.read(slot.folder / name, TaskRequestLedger)
            assert ledger.root_task_run_id == sealed.result.root_task_id
        for name in ("report.json", "report.md", "trials.csv"):
            assert (private / "report" / name).is_file()
        assert report(Evidence.load(directory)) == output
        assert (slot.folder / "result.json").read_bytes() == original
        for receipt in relay.folder.glob("*.json"):
            assert "state.txt" not in receipt.read_text()
