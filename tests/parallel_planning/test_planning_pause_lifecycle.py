"""Planning request accounting and retired pause-event handling through Core."""

import asyncio
import json

from morrow.core.workflows.planning import (
    PlanSpec,
    PlanWorkflowRequest,
)
from test_stage8_chat_submission import new_session
from test_stage8_core_api import ServerFixture
from test_workflow_task_planning import request, spec


class HangingGenerator:
    """Stub plan generator that blocks until released (no wall-clock sleeps)."""

    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def generate(self, prepared, *, diagnostics, observe):
        self.entered.set()
        await self.release.wait()
        return PlanSpec.model_validate(spec("fresh"))


async def facts(fx, sid, identity=None):
    def read():
        svc = fx.host.context.chat.planning
        op_identity = identity
        if op_identity is None:
            ops = svc.repo.operations(svc.workspace_id, sid)
            op_identity = ops[-1].planning_operation_id
        return {
            "operation_id": op_identity,
            "operation": svc.repo.operation(svc.workspace_id, sid, op_identity),
            "outcomes": svc.repo.outcomes(svc.workspace_id, op_identity),
            "view": svc.view(sid),
            "requests": fx.host.context.journal._backend.read_all(
                "SELECT attempt,body_json FROM workflow_planning_requests WHERE planning_operation_id=?",
                (op_identity,),
            ),
        }

    return await fx.on_core(read)


async def test_first_planning_input_persists_title_and_request_payload(tmp_path):
    fx = ServerFixture(tmp_path, scripts=[[[json.dumps(spec("build", "audit"))]]])
    try:
        sid, root = await new_session(fx)
        reply = await fx.client.post(root + "/task-plan", request(sid, command_id="cmd_in"))
        assert reply.status == 200, reply.body
        state = await facts(fx, sid)

        def title_and_payload():
            svc = fx.host.context.chat.planning

            metadata = svc.journal.session_metadata.get(svc.workspace_id, sid)
            payload = PlanWorkflowRequest.model_validate_json(
                state["operation"].accepted_request_json
            )
            return (
                metadata["title"],
                payload.digest == state["operation"].request_digest,
                payload.task.objective,
            )

        title, digest_ok, objective = await fx.on_core(title_and_payload)
        # The accepted goal named the Session in the admission transaction.
        assert "Implement the requested calculator" in title
        assert digest_ok and "Implement the requested calculator" == objective

        # A user-defined title wins over every later planning input.
        def customize():
            svc = fx.host.context.chat.planning
            current = svc.journal.session_metadata.get(svc.workspace_id, sid)

            def work(_):
                svc.journal.session_metadata.update(
                    svc.workspace_id,
                    sid,
                    expected_revision=current["revision"],
                    title="自定义标题",
                )

            svc.journal.transact(work)

        await fx.on_core(customize)
        replay = await fx.client.post(root + "/task-plan", request(sid, command_id="cmd_in"))
        assert replay.status == 200
        state2 = await facts(fx, sid)

        def read_title():
            svc = fx.host.context.chat.planning
            return svc.journal.session_metadata.get(svc.workspace_id, sid)["title"]

        assert await fx.on_core(read_title) == "自定义标题"
        assert state2["operation"].planning_operation_id == state["operation"].planning_operation_id
    finally:
        fx.close()


async def test_graceful_shutdown_settles_generation_and_request(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        sid, _ = await new_session(fx)

        async def journey():
            svc = fx.host.context.chat.planning
            prepared = svc.begin(PlanWorkflowRequest.model_validate(request(sid)))
            generator = HangingGenerator()
            svc.generation.generator = generator
            svc.schedule(prepared, command=fx.host.execute_command)
            await generator.entered.wait()
            await svc.shutdown()
            return prepared.operation.planning_operation_id

        identity = await fx.host.execute_preparation(journey)
        state = await facts(fx, sid, identity)
        assert state["operation"].status == "cancelled"
        assert state["operation"].cancel_reason == "shutdown"
        assert [(row[3], row[6]) for row in state["outcomes"] if row[0] == "model_request"] == [
            ("interrupted", "shutdown"),
        ]
    finally:
        fx.close()


async def test_user_cancel_preserves_the_completed_model_request(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        sid, _ = await new_session(fx)

        async def journey():
            svc = fx.host.context.chat.planning
            prepared = svc.begin(PlanWorkflowRequest.model_validate(request(sid)))
            identity = prepared.operation.planning_operation_id
            generator = HangingGenerator()
            svc.generation.generator = generator
            asyncio.create_task(svc.dispatch(prepared, command=fx.host.execute_command))
            await generator.entered.wait()
            # Cooperative cancel: the terminal fact lands while the model wait
            # is still open (the execution projection keeps showing planning).
            svc.cancel(sid, identity)
            cancelled = svc.get_operation(sid, identity)
            assert cancelled.status == "cancelled"
            for index in range(50):
                svc.repo.save_operation(
                    cancelled.model_copy(
                        update={
                            "planning_operation_id": f"wop_history_{index}",
                            "command_id": f"cmd_history_{index}",
                            "row_version": 1,
                        }
                    )
                )
            assert identity not in {
                operation.planning_operation_id
                for operation in svc.repo.operations(svc.workspace_id, sid)
            }
            live = fx.host.context.chat.execution.build(sid)
            assert (live["state"], live["planning_operation_id"]) == ("stopping", identity)
            # The generation task observes the terminal state when the wait
            # resolves and settles its own request evidence honestly.
            generator.release.set()
            result = await svc.jobs[identity]
            return identity, result.status

        identity, job_status = await fx.host.execute_preparation(journey)
        assert job_status == "cancelled"
        state = await facts(fx, sid, identity)
        assert state["operation"].status == "cancelled"
        settled = await fx.on_core(lambda: fx.host.context.chat.execution.build(sid))
        assert settled["planning_operation_id"] is None
        # The request that really completed is recorded as succeeded (never
        # overwritten into a fake pause outcome); no resumable safe point.
        model_rows = [
            (row[1], row[2], row[3]) for row in state["outcomes"] if row[0] == "model_request"
        ]
        assert model_rows == [(1, 1, "succeeded")]

    finally:
        fx.close()


async def test_provider_failure_yields_distinct_layered_outcomes_without_zero_cost(tmp_path):
    fx = ServerFixture(tmp_path, scripts=[[RuntimeError("provider down")]])
    try:
        sid, root = await new_session(fx)
        result = await fx.client.post(root + "/task-plan", request(sid))
        assert result.json()["status"] == "failed"
        assert result.json()["error_code"] == "unavailable"
        state = await facts(fx, sid)
        layers = [(row[0], row[3], row[6]) for row in state["outcomes"]]
        # The scripted error event classifies as network: the compound reason
        # keeps the stable client prefix and records the sanitized cause.
        assert layers == [
            ("planning_operation", "running", None),
            ("model_request", "failed", "planning_provider_unavailable:network"),
            ("candidate_validation", "not_produced", "planning_provider_unavailable:network"),
            ("planning_operation", "failed", "unavailable"),
        ]
        model_row = [row for row in state["outcomes"] if row[0] == "model_request"][0]
        usage = json.loads(model_row[8])["usage"]
        # Cost is unknown after a failed call: never fabricated zero (A11).
        assert usage["availability"] == "unavailable"
        view_usage = state["view"]["operations"][0]["usage"]
        assert "cost_amount_minor" not in view_usage and "cost_currency" not in view_usage
        assert view_usage["reported_cost"]["availability"] == "unavailable"
        events = (await fx.client.get(root + "/task-plan/events?after=0")).json()
        assert all(item.get("status") != "finished" for item in events)
        statuses = [item["status"] for item in events if item.get("stage") == "model_finished"]
        assert statuses == ["failed"]
    finally:
        fx.close()


async def test_request_outcome_commits_before_operation_terminal(tmp_path):
    fx = ServerFixture(tmp_path, scripts=[[[json.dumps(spec("build", "audit"))]]])
    try:
        sid, root = await new_session(fx)
        result = await fx.client.post(root + "/task-plan", request(sid))
        assert result.json()["status"] == "succeeded"
        events = (await fx.client.get(root + "/task-plan/events?after=0")).json()
        order = [item["stage"] for item in events if "stage" in item]
        # The request settles durably before the operation terminal commit.
        assert order.index("model_finished") < order.index("operation_terminal")
        terminal_index = order.index("operation_terminal")
        outcomes_after = [
            item for item in events[terminal_index:] if item.get("stage") == "request_outcome"
        ]
        assert all(item["layer"] != "model_request" for item in outcomes_after)
    finally:
        fx.close()


async def test_legacy_duplicate_revisions_remain_readable_accountable_and_monotonic_forward(
    tmp_path,
):
    from datetime import UTC, datetime

    from morrow.core.models import ModelCost, ModelUsage

    fx = ServerFixture(tmp_path)
    try:
        sid, _ = await new_session(fx)

        def seed_legacy_and_verify():
            svc = fx.host.context.chat.planning
            prepared = svc.begin(PlanWorkflowRequest.model_validate(request(sid)))
            op_id = prepared.operation.planning_operation_id
            model_wire = prepared.context.model.model_dump(mode="json")
            now = datetime.now(UTC).isoformat()

            def insert_legacy(_):
                legacy_rows = (
                    (1, 1, 1, 10, 5),
                    (1, 2, 2, 20, 7),
                    (2, 3, 1, 30, 9),
                )
                for attempt, seq, rev, tokens, cost_minor in legacy_rows:
                    body = json.dumps(
                        {
                            "model": model_wire,
                            "usage": ModelUsage(
                                input_tokens=tokens,
                                output_tokens=0,
                                total_tokens=tokens,
                                availability="available",
                            ).model_dump(mode="json"),
                            "cost": ModelCost(
                                amount_minor=cost_minor,
                                currency="USD",
                                source="provider_reported",
                                availability="available",
                            ).model_dump(mode="json"),
                        }
                    )
                    svc.repo.save_outcome(
                        svc.workspace_id,
                        op_id,
                        layer="model_request",
                        attempt=attempt,
                        request_sequence=seq,
                        outcome="succeeded",
                        started_at=now,
                        ended_at=now,
                        revision=rev,
                        body_json=body,
                    )

            svc.journal.transact(insert_legacy)
            # Finish the operation so accounting sees a complete legacy inventory.
            svc.generation.operations.finish(
                svc.repo.operation(svc.workspace_id, sid, op_id),
                status="failed",
                error_code="invalid",
                diagnostics=("legacy_fixture",),
            )
            raw_rows = svc.repo.outcomes(svc.workspace_id, op_id, layer="model_request")
            ledger = svc.journal.accounting.planning(svc.workspace_id, op_id)
            usage = svc.request_usage(op_id)
            next_rev = svc.repo.next_outcome_revision(svc.workspace_id, op_id, "model_request")
            return raw_rows, ledger, usage, next_rev

        raw_rows, ledger, usage, next_rev = await fx.on_core(seed_legacy_and_verify)
        assert [(row[1], row[2], row[7]) for row in raw_rows] == [(1, 1, 1), (1, 2, 2), (2, 3, 1)]
        assert ledger.inventory_complete is True
        assert [(row.ordinal, row.usage.total_tokens) for row in ledger.requests] == [
            (1, 10),
            (2, 20),
            (3, 30),
        ]
        assert usage["attempts"] == 3
        assert usage["total_tokens"] == 60
        assert "cost_amount_minor" not in usage and "cost_currency" not in usage
        assert usage["reported_cost"]["availability"] == "complete"
        assert usage["reported_cost"]["amounts"] == [
            {
                "currency": "USD",
                "source": "provider_reported",
                "amount_minor": 21,
                "observed_requests": 3,
            }
        ]
        assert usage["availability"] == "available"
        # Next revision uses max(revision) + 1 = 3, never regressing to 2 from last row's rev=1.
        assert next_rev == 3
    finally:
        fx.close()
