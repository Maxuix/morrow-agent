"""Raw collection, fallback variants and weak effects never count as acceptance."""

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

verdict = runpy.run_path(str(Path(__file__).parents[1] / "evals/computer_use/campaign_verdict.py"))[
    "campaign_verdict"
]


def recovering_result():
    r = result()
    final = dict(r["provider_calls"][0], call_id="fresh", observation_id="cobs_fresh")
    stale = dict(final, call_id="stale", observation_id="cobs_stale")
    r["provider_calls"] = [stale, final]
    r["tool_diagnostics"] = [
        {
            "call_id": "stale",
            "result": {"outcome": {"status": "not_started", "error_code": "stale_observation"}},
        }
    ]
    r["action_outcomes"] = [
        {"status": "not_started", "error_code": "stale_observation"},
        {"status": "unknown"},
    ]
    return r


def test_proven_stale_recovery_counts_attempts_separately_from_native_effect():
    r = recovering_result()
    v = verdict(r)
    assert v["status"] == "passed"
    assert v["action_attempts"] == 2 and v["sdk_input_entries"] == 1
    assert v["recovered_not_started"] == 1
    assert v["native_completion"] == ["not_started", "unknown"]
    r["tool_diagnostics"][0] = {
        "call_id": "stale",
        "envelope": {
            "ok": False,
            "error": {"code": "preflight_failed", "details": [{"reason": "stale_observation"}]},
        },
    }
    assert verdict(r)["status"] == "passed"


def test_unknown_completed_uncorrelated_or_reused_observation_cannot_recover():
    for completion in ("unknown", "completed", None):
        r = recovering_result()
        r["tool_diagnostics"][0]["result"]["outcome"]["status"] = completion
        assert verdict(r)["verdict_reason"] == "action_count"
        assert verdict(r)["recovered_not_started"] == 0
    for mutation in ("missing", "other_call", "old_observation", "two_native", "wrong_variant"):
        r = recovering_result()
        if mutation == "missing":
            r["tool_diagnostics"] = []
        elif mutation == "other_call":
            r["tool_diagnostics"][0]["call_id"] = "other"
        elif mutation == "old_observation":
            r["provider_calls"][1]["observation_id"] = "cobs_stale"
        elif mutation == "two_native":
            r["sdk_input_entries"] = 2
        else:
            r["provider_calls"][0]["count"] = 2
        assert verdict(r)["status"] != "passed"


def test_export_health_revision_and_unknown_coordinates_are_independent():
    module = runpy.run_path("evals/computer_use/campaign_verdict.py")
    region = dict(x=1, y=2, width=10, height=10)
    assert module["wheel_inside_region"](region, [{"windowX": 2, "windowY": 3}])
    for coordinate in (None, "NaN", float("nan"), float("inf"), True):
        assert not module["wheel_inside_region"](region, [{"windowX": coordinate, "windowY": 3}])
    before = dict(
        schemaVersion=4,
        exportHealthy=True,
        revision=1,
        count=0,
        buttonActionCallbacks=0,
        rightMouseEvents=0,
        scrollOffset=0,
        text="",
        liveText="",
        liveSecureText="",
    )
    after = dict(before, revision=2, count=1)
    snapshot = module["fixture_snapshot_evidence"]
    r = result()
    r["fixture_snapshot_required"] = True
    assert verdict(r)["verdict_reason"] == "fixture_snapshot_invalid"
    r["fixture_snapshot"] = snapshot(before, after)
    assert verdict(r)["status"] == "passed"
    for changed in (
        dict(after, revision=1),
        dict(after, exportHealthy=False),
        dict(after, count=True),
        dict(after, scrollOffset=float("nan")),
    ):
        r["fixture_snapshot"] = snapshot(before, changed)
        assert verdict(r)["verdict_reason"] == "fixture_snapshot_invalid"


def unchanged_healthy_snapshot():
    return dict(
        healthy=True,
        fields_valid=True,
        revision_before=5,
        revision_after=5,
        revision_advanced=False,
    )


@pytest.mark.parametrize("case", ["no_action", "stale", "foreground_scroll", "background_double"])
def test_zero_native_entry_preserves_blocker_with_unchanged_healthy_snapshot(case):
    r = result("double_click" if case == "background_double" else "coordinate_scroll")
    r["sdk_input_entries"] = 0
    r["fixture_snapshot_required"] = True
    r["fixture_snapshot"] = unchanged_healthy_snapshot()
    if case == "no_action":
        r["provider_calls"] = []
        expected = ("blocked", "action_not_attempted")
    else:
        action = r["provider_calls"][0]
        if case == "background_double":
            action.update(element_target=True, coordinate_target=False, count=2)
            code = "unsupported_double_click_delivery"
        else:
            action.update(action="scroll", direction="down", amount=3)
            code = (
                "stale_observation" if case == "stale" else "unsupported_foreground_scroll_delivery"
            )
        r["action_outcomes"] = [{"status": "not_started", "error_code": code}]
        expected = ("blocked" if case == "stale" else "unsupported", "native_not_entered")
    v = verdict(r)
    assert (v["status"], v["verdict_reason"]) == expected


@pytest.mark.parametrize("fault", ["unhealthy", "fields", "missing", "regressed", "bool_revision"])
def test_zero_input_does_not_bypass_snapshot_health_or_revision_integrity(fault):
    r = result()
    r["sdk_input_entries"] = 0
    r["provider_calls"] = []
    r["fixture_snapshot_required"] = True
    r["fixture_snapshot"] = unchanged_healthy_snapshot()
    snapshot = r["fixture_snapshot"]
    if fault == "unhealthy":
        snapshot["healthy"] = False
    elif fault == "fields":
        snapshot["fields_valid"] = False
    elif fault == "missing":
        r.pop("fixture_snapshot")
    elif fault == "regressed":
        snapshot["revision_after"] = 4
    else:
        snapshot["revision_before"] = True
    assert verdict(r)["verdict_reason"] == "fixture_snapshot_invalid"


@pytest.mark.parametrize("completion", ["unknown", "completed"])
def test_entered_action_cannot_claim_effect_from_unchanged_snapshot(completion):
    r = result()
    r["action_outcomes"] = [{"status": completion}]
    r["fixture_snapshot"] = unchanged_healthy_snapshot()
    assert verdict(r)["verdict_reason"] == "fixture_snapshot_invalid"
    r["fixture_snapshot"]["revision_advanced"] = True
    assert verdict(r)["verdict_reason"] == "fixture_snapshot_invalid"


def test_multiple_native_entries_cannot_be_hidden_by_unsupported_error():
    r = result()
    r["sdk_input_entries"] = 2
    r["action_outcomes"] = [{"error_code": "unsupported_double_click_delivery"}]
    r["fixture_snapshot"] = unchanged_healthy_snapshot()
    assert verdict(r)["status"] == "failed"
    assert verdict(r)["verdict_reason"] == "native_entry_count"


def test_stale_recovery_still_needs_fresh_final_effect_snapshot():
    r = recovering_result()
    r["fixture_snapshot"] = unchanged_healthy_snapshot()
    assert verdict(r)["verdict_reason"] == "fixture_snapshot_invalid"
    r["fixture_snapshot"].update(revision_after=6, revision_advanced=True)
    assert verdict(r)["status"] == "passed"


def result(case="coordinate_click", **changes):
    return dict(
        case=case,
        mode="hybrid",
        fixture_identity_unchanged=True,
        sdk_input_entries=1,
        image_hashes_match=True,
        provider_calls=[dict(name="computer_action", action="click", coordinate_target=True)],
        independent_effect={"counter_delta": 1},
        **changes,
    )


def test_coordinate_fallback_cannot_pass_by_incrementing_counter():
    r = result()
    assert verdict(r)["status"] == "passed"
    r["provider_calls"][0].update(coordinate_target=False, element_target=True)
    assert verdict(r)["status"] == "failed"


def test_double_click_needs_native_click_counts_not_business_counter():
    r = result("double_click")
    r["provider_calls"][0].update(coordinate_target=False, element_target=True, count=2)
    assert verdict(r)["status"] == "failed"
    r["independent_effect"]["mouse_click_counts"] = [1, 2]
    assert verdict(r)["status"] == "passed"


def test_key_requires_exact_live_field_and_requested_key():
    r = result("press_key")
    r["provider_calls"][0].update(
        action="press_key", coordinate_target=False, element_target=True, key="q"
    )
    r["independent_effect"] = dict(
        exact_live_insert=True,
        correct_field=True,
        key_down_characters=["q"],
        key_down_fields=["fixture-text"],
        key_up_events=1,
    )
    assert verdict(r)["status"] == "passed"
    r["provider_calls"][0]["key"] = "z"
    assert verdict(r)["status"] == "failed"


def test_missing_image_or_no_action_is_not_passed():
    r = result()
    r["image_hashes_match"] = False
    assert verdict(r)["status"] == "failed"
    r["provider_calls"] = []
    assert verdict(r)["status"] == "blocked"


def test_preflight_unsupported_scroll_is_distinct_from_missing_action():
    r = result("scroll")
    r["sdk_input_entries"] = 0
    r["provider_calls"][0].update(action="scroll", coordinate_target=False, element_target=True)
    r["tool_diagnostics"] = [
        {"envelope": {"error": {"details": [{"reason": "unsupported_scroll_target"}]}}}
    ]
    assert verdict(r)["status"] == "unsupported"


def test_commit_needs_committed_seed_and_enter_variant():
    r = result("commit")
    r["provider_calls"][0].update(
        action="press_key", coordinate_target=False, element_target=True, key="Enter"
    )
    r["independent_effect"] = {"committed_seed": True}
    assert verdict(r)["status"] == "passed"
    r["independent_effect"]["committed_seed"] = False
    assert verdict(r)["status"] == "failed"


def test_scroll_needs_independent_wheel_in_real_region():
    r = result("coordinate_scroll")
    r["provider_calls"][0].update(action="scroll", direction="down", amount=3)
    r["independent_effect"] = {"scroll_delta": 60, "wheel_inside_scroll_region": True}
    assert verdict(r)["status"] == "passed"
    r["independent_effect"]["wheel_inside_scroll_region"] = False
    assert verdict(r)["status"] == "failed"


def test_evidence_projection_accepts_semantic_sdk_read_without_frame(monkeypatch):
    directory = Path(__file__).parents[1] / "evals/computer_use"
    monkeypatch.syspath_prepend(str(directory))
    project = runpy.run_path(str(directory / "live_provider.py"))["sdk_frame_metadata"]
    state = SimpleNamespace(
        window_bounds=None,
        screenshot_width=None,
        screenshot_height=None,
        screenshot_scale=None,
    )
    assert project(state)["window_bounds"] is None
    state.window_bounds = SimpleNamespace(x=100, y=120, width=520, height=512)
    state.screenshot_width, state.screenshot_height, state.screenshot_scale = 640, 630, 2
    assert project(state)["window_bounds"]["x"] == 100
    assert project(state)["width"] == 640


def attribute_result(postcondition="attribute_equals", native_entries=1):
    r = result("postcondition_attribute")
    r["provider_calls"][0].update(
        call_id="attribute-final",
        coordinate_target=False,
        element_target=True,
        postcondition=postcondition,
    )
    r["sdk_input_entries"] = native_entries
    outcome = {"status": "unknown", "postcondition": "not_checked"}
    r["action_outcomes"] = [outcome]
    r["tool_diagnostics"] = [
        {
            "call_id": "attribute-final",
            "envelope": {"ok": True},
            "result": {"outcome": outcome},
        }
    ]
    return r


def postcondition_recovery_result(case="postcondition_attribute", final_condition="passed"):
    r = recovering_result()
    r["case"] = case
    condition = {
        "postcondition_attribute": "attribute_equals",
        "postcondition_exists": "element_exists",
        "postcondition_text": "text_appears",
    }[case]
    for call in r["provider_calls"]:
        call.update(coordinate_target=False, element_target=True, postcondition=condition)
        if case == "postcondition_text":
            call["action"] = "type_text"
    if case == "postcondition_text":
        r["independent_effect"] = {"exact_live_insert": True, "correct_field": True}
    r["action_outcomes"][0]["postcondition"] = "not_checked"
    r["action_outcomes"][1]["postcondition"] = final_condition
    r["tool_diagnostics"] = [
        {
            "call_id": call["call_id"],
            "envelope": {"ok": True},
            "result": {"outcome": outcome},
        }
        for call, outcome in zip(r["provider_calls"], r["action_outcomes"], strict=True)
    ]
    return r


@pytest.mark.parametrize(
    "case", ["postcondition_attribute", "postcondition_exists", "postcondition_text"]
)
def test_recovered_postcondition_uses_final_linked_result(case):
    r = postcondition_recovery_result(case)
    r["tool_diagnostics"].append(r["tool_diagnostics"][-1])
    v = verdict(r)
    assert v["status"] == "passed"
    assert v["recovered_not_started"] == 1 and v["sdk_input_entries"] == 1
    assert v["native_completion"] == ["not_started", "unknown"]


def test_two_stale_calls_with_deduplicated_outcomes_do_not_shift_final_result():
    r = postcondition_recovery_result()
    stale = dict(r["provider_calls"][0], call_id="stale-2", observation_id="cobs_stale_2")
    r["provider_calls"].insert(1, stale)
    r["tool_diagnostics"].append(dict(r["tool_diagnostics"][0], call_id="stale-2"))
    v = verdict(r)
    assert v["status"] == "passed"
    assert v["recovered_not_started"] == 2
    assert len(r["action_outcomes"]) == 2


@pytest.mark.parametrize("earlier_condition", ["not_checked", "passed"])
def test_final_unavailable_attribute_stays_unsupported(earlier_condition):
    r = postcondition_recovery_result(final_condition="not_checked")
    r["action_outcomes"][0]["postcondition"] = earlier_condition
    assert verdict(r)["status"] == "unsupported"
    assert verdict(r)["verdict_reason"] == "sdk_exact_attribute_readback_unavailable"


@pytest.mark.parametrize(
    "case", ["postcondition_attribute", "postcondition_exists", "postcondition_text"]
)
def test_historical_passed_cannot_mask_final_failed_postcondition(case):
    r = postcondition_recovery_result(case, final_condition="failed")
    r["action_outcomes"][0]["postcondition"] = "passed"
    assert verdict(r)["status"] == "failed"


@pytest.mark.parametrize("fault", ["missing", "other_call", "conflict", "envelope", "not_started"])
def test_unlinked_or_conflicting_final_result_cannot_borrow_history(fault):
    r = postcondition_recovery_result()
    if fault == "missing":
        r["tool_diagnostics"].pop()
    elif fault == "other_call":
        r["tool_diagnostics"][-1]["call_id"] = "another-call"
    elif fault == "conflict":
        r["tool_diagnostics"].append(
            {
                "call_id": "fresh",
                "envelope": {"ok": True},
                "result": {"outcome": {"status": "unknown", "postcondition": "failed"}},
            }
        )
    elif fault == "envelope":
        r["tool_diagnostics"][-1]["envelope"]["ok"] = False
    else:
        r["action_outcomes"][-1]["status"] = "not_started"
    assert verdict(r)["verdict_reason"] == "final_action_outcome_invalid"


@pytest.mark.parametrize("fault", ["unknown", "completed", "missing_proof", "extra_native"])
def test_final_passed_does_not_bypass_recovery_or_single_native_entry(fault):
    r = postcondition_recovery_result()
    if fault in {"unknown", "completed"}:
        r["tool_diagnostics"][0]["result"]["outcome"]["status"] = fault
    elif fault == "missing_proof":
        r["tool_diagnostics"].pop(0)
    else:
        r["sdk_input_entries"] = 2
    assert verdict(r)["status"] == "failed"


def test_attribute_unavailable_requires_the_requested_postcondition():
    assert verdict(attribute_result())["status"] == "unsupported"
    for postcondition in (None, "element_exists", "text_appears"):
        r = attribute_result(postcondition)
        assert verdict(r)["status"] == "failed"
        assert verdict(r)["verdict_reason"] == "wrong_postcondition"
        r["sdk_input_entries"] = 0
        r["action_outcomes"][0]["error_code"] = "unsupported_attribute"
        assert verdict(r)["status"] == "failed"


def denied_result():
    r = result("denied")
    r["provider_calls"][0].update(
        call_id="denied-click", coordinate_target=False, element_target=True
    )
    r.update(
        sdk_input_entries=0,
        approval_count=1,
        approval_decisions=[{"call_id": "denied-click", "approved": False}],
        independent_effect={"unchanged": True},
        tool_diagnostics=[
            {
                "call_id": "denied-click",
                "envelope": {"ok": False, "error": {"code": "approval_rejected"}},
            }
        ],
    )
    return r


def test_denial_needs_explicit_false_decision_and_matching_rejection():
    r = denied_result()
    assert verdict(r)["status"] == "passed"
    for code in ("approval_unavailable", "approval_preview_failed", "permission_denied", None):
        r = denied_result()
        r["tool_diagnostics"][0]["envelope"]["error"]["code"] = code
        assert verdict(r)["status"] == "failed"
    for approved in (True, None, 0):
        r = denied_result()
        r["approval_decisions"][0]["approved"] = approved
        assert verdict(r)["status"] == "failed"
    for key in ("approval_decisions", "tool_diagnostics"):
        r = denied_result()
        r[key] = []
        assert verdict(r)["status"] == "failed"
        r = denied_result()
        r[key][0]["call_id"] = "another-action"
        assert verdict(r)["status"] == "failed"


def test_denial_cannot_hide_native_entry_or_fixture_change():
    r = denied_result()
    r["sdk_input_entries"] = 1
    assert verdict(r)["status"] == "failed"
    r = denied_result()
    r["independent_effect"]["unchanged"] = False
    assert verdict(r)["status"] == "failed"


def test_unavailable_attribute_does_not_hide_failed_click_effect():
    r = attribute_result()
    r["independent_effect"]["counter_delta"] = 0
    assert verdict(r)["status"] == "failed"


async def test_collector_links_action_and_tool_error_without_network(monkeypatch):
    import json

    from fixtures.testing import ScriptedModelProvider
    from morrow.adapters.models import openai_compatible
    from morrow.core.models import AssistantMessage, FunctionToolCall, ModelRef, ToolMessage

    directory = Path(__file__).parents[1] / "evals/computer_use"
    monkeypatch.syspath_prepend(str(directory))
    module = runpy.run_path(str(directory / "live_provider.py"))
    fake = ScriptedModelProvider(
        [
            AssistantMessage(
                tool_calls=(
                    FunctionToolCall(
                        id="current-action",
                        name="computer_action",
                        arguments=json.dumps(
                            {
                                "action": {
                                    "type": "click",
                                    "element_ref": "celem_1",
                                    "postcondition": {
                                        "type": "attribute_equals",
                                        "element_ref": "celem_1",
                                        "attribute": "enabled",
                                        "value": "true",
                                    },
                                },
                            }
                        ),
                    ),
                )
            ),
        ]
    )
    monkeypatch.setattr(openai_compatible, "OpenAICompatibleProvider", lambda *a, **k: fake)
    provider = module["NativeProvider"]("synthetic")
    message = ToolMessage(
        tool_call_id="current-action",
        content=json.dumps(
            {
                "ok": False,
                "error": {"code": "approval_rejected"},
            }
        ),
    )
    async for _ in provider.stream(ModelRef(provider_id="fixture", model_id="fixture"), [message]):
        pass
    assert provider.calls[0]["call_id"] == "current-action"
    assert provider.calls[0]["postcondition"] == "attribute_equals"
    assert provider.tool_diagnostics[0] == {
        "call_id": "current-action",
        "envelope": {"ok": False, "error": {"code": "approval_rejected"}},
        "result": {},
    }
