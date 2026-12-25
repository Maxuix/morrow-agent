"""Optimization route 7. Offline entry-point regressions."""

import sys

import pytest
from typer.testing import CliRunner

from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import OperationalStore
from morrow.application.mcp.catalog import McpCatalogService, degraded_catalog_snapshot
from morrow.core.store import StoreOpenMode
from morrow.interfaces.cli import app
from test_mcp_runtime import FAKE_SERVER


def mcp(root, action, *args):
    return CliRunner().invoke(app, ["mcp", action, "mcp_local", "--state-root", str(root), *args])


def add(root, visibility="read_write"):
    assert (
        mcp(
            root,
            "add",
            "--executable",
            sys.executable,
            "--arg",
            str(FAKE_SERVER.resolve()),
            "--cwd-policy",
            "managed",
            "--visibility",
            visibility,
            "--allow-tool",
            "echo",
            "--tool-effect",
            "echo=none",
        ).exit_code
        == 0
    )


def test_22r_late_cli_result_preserves_winner(tmp_path, monkeypatch):
    add(tmp_path)

    async def discover(self, definition, **kwargs):
        with OperationalStore(tmp_path).open(StoreOpenMode.READ_WRITE) as h:
            j = SqliteOperationalJournal(h)
            rev = (kwargs["previous"].revision if kwargs["previous"] else 0) + 1
            j.put_mcp_server(
                definition,
                catalog=degraded_catalog_snapshot(definition, revision=rev, reason="winner"),
            )
        return degraded_catalog_snapshot(definition, revision=rev, reason="late")

    monkeypatch.setattr(McpCatalogService, "refresh", discover)
    result = mcp(tmp_path, "refresh")
    with OperationalStore(tmp_path).open(StoreOpenMode.READ_ONLY) as h:
        assert (
            SqliteOperationalJournal(h).get_mcp_catalog("global", "mcp_local").degraded_reason
            == "winner"
        )
    assert result.exit_code == 2


def test_22_02_03_cli_recreation_and_degraded_exit(tmp_path):
    add(tmp_path)
    assert mcp(tmp_path, "refresh").exit_code == 0
    assert mcp(tmp_path, "remove").exit_code == 0
    add(tmp_path)
    assert mcp(tmp_path, "enable").exit_code == 2
    assert mcp(tmp_path, "refresh").exit_code == 0
    assert mcp(tmp_path, "remove").exit_code == 0
    add(tmp_path, "none")
    with OperationalStore(tmp_path).open(StoreOpenMode.READ_ONLY) as h:
        assert (
            SqliteOperationalJournal(h).get_mcp_catalog("global", "mcp_local").degraded_reason
            == "configuration_changed"
        )
    r = mcp(tmp_path, "refresh", "--json")
    assert r.exit_code == 2 and "workspace_visibility_unsupported" in r.output


def test_23_01_batch_cli_replay(tmp_path):
    from morrow.adapters.state.preference_yaml import PreferenceYamlStore
    from test_preference_inbox import _inbox

    _, h, _, _, _, batch = _inbox(tmp_path, operation_count=2)
    h.close()
    root = tmp_path / "state"
    ids = [p.proposal_id for p in batch.proposals]

    def accept(ids):
        return CliRunner().invoke(
            app,
            [
                "preferences",
                "inbox",
                "accept-many",
                *ids,
                "--workspace-id",
                "ws_1",
                "--state-root",
                str(root),
                "--command-id",
                "cmd_many",
                "--expected-document-revision",
                "0",
                "--yes",
                "--json",
            ],
        )

    assert accept(ids).exit_code == 0
    replay = accept(ids)
    assert replay.exit_code == 0 and '"replayed": true' in replay.output
    assert accept(ids[::-1]).exit_code == 2
    doc = PreferenceYamlStore(root).load_workspace("ws_1")
    assert doc.revision == 1 and len(doc.value.entries) == 2


def test_23_03_remove_restores_global(tmp_path):
    from morrow.application.preferences.run_projection import select_run_preferences
    from test_preference_writer import _writer

    y, _, h, _, wr = _writer(tmp_path)
    try:
        wr.add("global", 0, "cmd_g", "Use Mint.")
        wr.add("workspace", 0, "cmd_w", "Use Mint.")
        identity = y.load_workspace("ws_1").value.entries[0].preference_id
        for rev, (op, expected) in enumerate(
            [("disable", []), ("enable", ["workspace"]), ("remove", ["global"])], 1
        ):
            getattr(wr, op)("workspace", rev, "cmd_" + op, identity)
            result = select_run_preferences(
                y.load_global().value.preferences.entries, y.load_workspace("ws_1").value.entries
            )
            assert [x.scope for x in result.entries] == expected
    finally:
        h.close()


async def test_24_01_03_read_only_candidate_endpoints(tmp_path):
    from datetime import timedelta

    from test_stage5_learning_store import _candidate, _evidence, _review, _seed_subjects
    from test_stage8_context_management import api_for, management_fixture

    _, h, s = management_fixture(tmp_path)
    try:
        j = s.api.journal
        _seed_subjects(j)
        j.put_learning_review("ws_1", _review())
        j.put_learning_evidence("ws_1", _evidence())
        j.put_learning_candidate(
            "ws_1",
            _candidate().model_copy(update={"expires_at": s.api.clock() - timedelta(days=1)}),
        )
        client = api_for(s)
        # A profile promotion must have a writable target before expiry is checked.
        initial = await client.post(
            "/v1/management/profile",
            {
                "command_id": "cmd_init",
                "expected_revision": 0,
                "command": {
                    "scope": "workspace",
                    "target": "profile",
                    "operation": "set",
                    "path": "name",
                    "value": "Example",
                },
            },
        )
        assert initial.status == 200
        base = "/v1/knowledge-management/"
        for _ in range(2):
            assert (await client.get(base + "learning-status")).status == 200
            rows = (await client.get(base + "candidates?status=proposed")).json()["items"]
            assert rows[0]["expired"] and rows[0]["task_run_id"]
            assert rows[0]["origin_review_id"] == "lrv_1"
            assert (await client.get(base + "candidates?identity=lcn_1")).json()["expired"]
        assert not j.list_learning_candidate_decisions("ws_1", candidate_id="lcn_1")
        assert j.get_learning_candidate("ws_1", "lcn_1").row_version == 1
        result = await client.post(
            "/v1/management/learning-decision/lcn_1",
            {"command_id": "cmd_late", "action": "accept", "expected_row_version": 1},
        )
        assert result.status == 409
        assert "已过期" in result.json()["error"]["message"]
        assert j.get_learning_candidate("ws_1", "lcn_1").row_version == 1
        assert not j.list_learning_candidate_decisions("ws_1", candidate_id="lcn_1")
        assert not s.queries.profile()["profile"]["summary"]
    finally:
        h.close()


def test_25_01_unique_lexical_hit_after_500(tmp_path):
    from morrow.application.learning.memory_terms import rebuild_project_knowledge_terms
    from test_stage5_memory_selector import (
        MemoryQuery,
        ProjectKnowledgeCategory,
        _add_knowledge,
        _knowledge_subject,
        _select,
    )

    with OperationalStore(tmp_path).initialize() as h:
        j = SqliteOperationalJournal(h)
        _knowledge_subject(j)

        def seed(txn):
            for i in range(500):
                _add_knowledge(
                    txn,
                    knowledge_id=f"knw_t{i}",
                    revision_id=f"krv_t{i}",
                    semantic_key=f"domain.key{i:03}",
                    category=ProjectKnowledgeCategory.DOMAIN,
                    statement="Celadonmarker" if i == 499 else "ordinary",
                )
            return rebuild_project_knowledge_terms(txn, "ws_1")

        assert j.transact(seed) == 501
        for w, expected in [("ws_1", ["krv_t499"]), ("ws_2", [])]:
            result = _select(j, MemoryQuery(workspace_id=w, task_goal="Celadonmarker"))
            assert [x.record_revision_id for x in result.selected_items] == expected


async def test_25_02_03_timeline_and_exact_evidence(tmp_path):
    from test_stage5_project_knowledge import (
        LearningConflictResolution,
        _accept_command,
        _project_candidate,
        _run_project_review,
    )

    h, j, a, c, _ = await _project_candidate(
        tmp_path, statements=[f"SQLite version number {i}." for i in range(65)]
    )
    try:
        for i in range(1, 66):
            if i > 1:
                c = await _run_project_review(a, j, index=i)
            r = a.accept_learning_candidate(
                _accept_command(
                    c,
                    f"cmd_rev{i}",
                    conflict_resolution=LearningConflictResolution.NONE
                    if i == 1
                    else LearningConflictResolution.REPLACE,
                )
            )
        k = r.value.knowledge_id
        v = a.get_project_knowledge(k)
        assert [x.revision for x in v.timeline] == list(range(34, 66))
        assert v.revision.revision == 65 and v.evidence
        assert a.list_project_knowledge().items[0].evidence_count == len(v.evidence)
        middle = a.get_project_knowledge(k, cursor=v.next_cursor)
        assert [x.revision for x in middle.timeline] == list(range(2, 34))
        oldest = a.get_project_knowledge(k, cursor=middle.next_cursor)
        assert [x.revision for x in oldest.timeline] == [1] and oldest.next_cursor is None
        assert oldest.revision == v.revision
        assert a.get_project_knowledge(k, revision=1).evidence != v.evidence
    finally:
        h.close()


@pytest.mark.parametrize("host_grant,approve_mcp", [(False, True), (True, True), (True, False)])
async def test_21_01_02_03_22_01_23_02_reused_session(tmp_path, host_grant, approve_mcp):
    from fixtures.testing import ScriptedModelProvider
    from morrow.adapters.state.extension_yaml import ExtensionYamlStore
    from morrow.application.mcp.definitions import McpDefinitionService
    from morrow.application.skill_management import SkillManagementQueries
    from morrow.bootstrap import build_session_application, build_skill_services
    from morrow.core.capabilities import PermissionPreset, PermissionProfile
    from morrow.core.models import AssistantMessage, FunctionToolCall, Profile, ToolApprovalDecision
    from morrow.services.profile_configuration import ConfigPatchService
    from test_agent_run_preparation import ProviderCapabilities, _app, _configure_active
    from test_mcp_runtime import _definition

    approvals = []

    class Approve:
        async def request(self, _request):
            approvals.append(_request.call_id)
            return ToolApprovalDecision(approved=approve_mcp)

    a = _app(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    identity = a.workspace_service.confirm(a.workspace_service.resolve(project))
    w = identity.workspace_id
    model = ScriptedModelProvider(
        [
            AssistantMessage(
                tool_calls=(
                    FunctionToolCall(id="call_fail", name="mcp__fake__fail", arguments="{}"),
                )
            ),
            "done",
            "done",
        ]
    )
    a.registry.register(
        "fake-adapter",
        lambda *_: model,
        capabilities=ProviderCapabilities(
            tool_protocol="openai_function", multiple_tool_calls=True
        ),
    )
    _configure_active(a)
    root = a.data_root.root
    cfg = ConfigPatchService(a.project_store, w)
    cfg.save_profile(Profile(name="ProfileOne"), expected_revision=0, operation_id="op1")
    defs = McpDefinitionService(ExtensionYamlStore(root), w)
    scope = dict(scope="workspace", scope_id=w)
    defs.add(_definition(tool_names=("fail",)), **scope)
    definition = defs.show("mcp_fake", "workspace", scope_id=w)
    cat = await McpCatalogService(workspace_root=project).refresh(definition)
    with OperationalStore(root).initialize() as h:
        j = SqliteOperationalJournal(h)
        j.put_mcp_server(definition, catalog=cat)
        defs.enable("mcp_fake", catalog=cat, **scope)
        s = build_skill_services(a, journal=j, workspace_id=w)
        src = tmp_path / "src"
        src.mkdir()
        for sc, body in [(None, "GlobalWave"), (w, "LocalWave")]:
            (src / "SKILL.md").write_text(
                f"---\nname: Wave\ndescription: notes\nversion: 1.0.0\nmorrow.required_mcp_servers: [mcp_fake]\n---\nUse {body}.\n"
            )
            s.lifecycle.install(src, scope_id=sc, confirmed=True)
            s.lifecycle.enable("wave", scope_id=sc, selection_mode="explicit")
        chat = build_session_application(
            a,
            identity,
            approval_port=Approve(),
            store_session=h,
            journal=j,
            permission_profile=PermissionProfile.from_preset(PermissionPreset.FULL_ACCESS_MANUAL)
            if host_grant
            else None,
        )
        if host_grant:
            assert chat.commands.execute("/grant").action == "arm_full_access_grant"
            chat.commands.arm_full_access_grant()
        await chat.orchestrator.dispatch("@skill:wave")
        sid = chat.session.session_id
        first = j.list_session_agent_runs(w, sid)[0]
        assert first.snapshot.skill_selected_count == 2 and first.snapshot.mcp_run_snapshot_ids
        execution = j.list_executions(w, agent_run_id=first.agent_run_id)[0]
        assert execution.grant_id is None and execution.isolation is None
        assert approvals == ["call_fail"]
        if not approve_mcp:
            assert execution.result_envelope is None
            assert "approval_rejected" in str(model.stream_calls[1])
            return
        assert execution.result_envelope is not None and not execution.result_envelope.ok
        assert "remote_tool_error" in str(model.stream_calls[1])
        for scope_name in ("global", "workspace"):
            row = SkillManagementQueries(s, w).catalog(scope_name)["skills"][0]
            assert [u["version_id"] for u in row["usage"]] == [
                row["versions"][0]["version"]["version_id"]
            ]

        def frozen(journal):
            rid = first.agent_run_id
            return (
                journal.get_agent_run(w, rid).snapshot,
                journal.list_skill_selections(w, rid),
                journal.list_skill_usages(w, agent_run_id=rid),
                journal.list_mcp_launch_snapshots(w, rid),
                journal.list_mcp_tool_snapshots(w, rid),
                journal.list_executions(w, agent_run_id=rid),
            )

        before = frozen(j)
        assert len(before[1]) == len(before[2]) == 2
        defs.disable("mcp_fake", **scope)
        cfg.save_profile(Profile(name="ProfileTwo"), expected_revision=1, operation_id="op2")
        await chat.orchestrator.dispatch("@skill:wave")
        second = j.list_session_agent_runs(w, sid)[-1]
        assert not second.snapshot.skill_selected_count and not second.snapshot.mcp_run_snapshot_ids

        def system(index):
            return str([m.content for m in model.stream_calls[index] if m.role == "system"])

        assert "LocalWave" in system(0) and "ProfileOne" in system(0)
        assert "LocalWave" not in system(-1) and "ProfileTwo" in system(-1)
        assert not any(t.function.name.startswith("mcp__") for t in model.stream_tools[-1])
        defs.enable("mcp_fake", catalog=cat, **scope)
        await chat.orchestrator.dispatch("@skill:wave")
        assert "LocalWave" in system(-1) and "ProfileTwo" in system(-1)
        assert frozen(j) == before
    with OperationalStore(root).open(StoreOpenMode.READ_ONLY) as h:
        assert frozen(SqliteOperationalJournal(h)) == before


async def test_24_02_ordinary_turn_is_not_profile_authority(tmp_path):
    from morrow.core.learning import CandidateDraftBatch
    from morrow.core.learning_payloads import LearningCandidateDraft, ProfileCandidatePayload
    from test_stage5_review_pipeline import _accepted, _api

    class Reviewer:
        async def review(self, context, **kwargs):
            e = next(i for i in context.evidence if i.source_kind.value == "user_turn")
            return CandidateDraftBatch(
                drafts=(
                    LearningCandidateDraft(
                        candidate_type="profile",
                        operation="set",
                        semantic_key="profile.summary",
                        proposed_scope="workspace",
                        proposed_payload=ProfileCandidatePayload(path="summary", value="Quartz"),
                        evidence_ids=(e.evidence_id,),
                        temporary_or_durable="durable",
                    ),
                )
            )

    h, j, a = _api(tmp_path, reviewer=Reviewer())
    try:
        t = _accepted(a, j, with_user_turn=True, user_content="请长期记住本项目的简介是 Quartz。")
        rev = a.list_learning_reviews(
            task_outcome_id=a.list_outcomes(t.value.task_run_id)[0].outcome_id
        ).items[0]
        result = await a.run_learning_review(rev.review_id)
        assert result.rejected_count == 1 and not result.candidate_ids
    finally:
        h.close()


def test_23_01_single_cli_replay(tmp_path):
    from test_preference_inbox import _inbox

    _, h, _, _, _, batch = _inbox(tmp_path, operation_count=1)
    h.close()
    args = [
        "preferences",
        "inbox",
        "accept",
        batch.proposals[0].proposal_id,
        "--workspace-id",
        "ws_1",
        "--state-root",
        str(tmp_path / "state"),
        "--command-id",
        "cmd_single",
        "--yes",
        "--json",
    ]
    runner = CliRunner()
    assert runner.invoke(app, args).exit_code == 0
    replay = runner.invoke(app, args)
    assert replay.exit_code == 0 and '"replayed": true' in replay.output
    assert runner.invoke(app, [*args, "--expected-document-revision", "1"]).exit_code == 2


async def test_24_03_skill_acceptance_draft_and_publication_are_separate(tmp_path):
    from test_skill_drafts import _accepted_candidate
    from test_stage8_context_management import api_for, management_fixture

    _, h, s = management_fixture(tmp_path)
    try:
        candidate = _accepted_candidate(s.api.journal)
        client = api_for(s)

        async def view():
            return (
                await client.get(
                    "/v1/knowledge-management/candidates?identity=" + candidate.candidate_id
                )
            ).json()

        assert (await view())["skill_draft_status"] == "not_created"
        draft = s.skills.drafts.create_from_candidate(candidate.candidate_id)
        assert (await view())["skill_draft_status"] == "validated"
        result = s.skills.drafts.accept(draft.draft_id)
        assert (await view())["published_version_id"] == result.version_id
        assert not s.skills.bindings.load("workspace", scope_id="ws_1").value.bindings
    finally:
        h.close()


def test_23_04_batch_wire_matches_inbox_bound():
    import pytest
    from pydantic import ValidationError

    from morrow.application.knowledge_management import InboxAdminRequest

    data = dict(
        command_id="cmd_check", action="accept_many", proposal_ids=[f"prop_{i}" for i in range(8)]
    )
    assert len(InboxAdminRequest.model_validate(data, strict=False).proposal_ids) == 8
    with pytest.raises(ValidationError):
        InboxAdminRequest.model_validate(
            {**data, "proposal_ids": [*data["proposal_ids"], "prop_9"]}, strict=False
        )


def test_22r_recreated_before_first_refresh_finishes(tmp_path, monkeypatch):
    from morrow.adapters.state.extension_yaml import ExtensionYamlStore
    from morrow.application.mcp.definitions import McpDefinitionService

    add(tmp_path)

    async def discover(self, definition, **kwargs):
        assert kwargs["previous"] is None
        service = McpDefinitionService(ExtensionYamlStore(tmp_path))
        service.remove(definition.server_id, scope="global")
        service.add(definition, scope="global")
        return degraded_catalog_snapshot(definition, revision=1, reason="late")

    monkeypatch.setattr(McpCatalogService, "refresh", discover)
    result = mcp(tmp_path, "refresh")
    with OperationalStore(tmp_path).open(StoreOpenMode.READ_ONLY) as h:
        assert SqliteOperationalJournal(h).get_mcp_catalog("global", "mcp_local") is None
    assert result.exit_code == 2 and "configuration_changed" in result.output
