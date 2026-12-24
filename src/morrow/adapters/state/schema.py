"""Declarative v58 Operational Store catalog for fresh stores and reconciliation.

State and kind use plain TEXT. Journals and Doctor validate allowed values.
"""

from __future__ import annotations

from morrow.adapters.state.workspace_change_journal import CHANGE_SCHEMA
from morrow.core.store import SUPPORTED_SCHEMA_VERSION

CURRENT_SCHEMA_VERSION = SUPPORTED_SCHEMA_VERSION
PLANNING_PARENT_SCOPE_COLUMN = "parent_run_id TEXT NOT NULL DEFAULT ''"
PLANNING_SCOPE_INDEX = (
    "CREATE UNIQUE INDEX workflow_current_plan_scope ON workflow_planning_bindings"
    "(workspace_id,session_id,parent_run_id) WHERE status='active'"
)
WORKFLOW_ORIGIN_INDEX = (
    "CREATE INDEX workflow_runs_origin ON workflow_runs(workspace_id, origin_session_id)"
)
WORKFLOW_V56_INDEXES = (
    "CREATE INDEX workflow_node_runs_leaf_session "
    "ON workflow_node_runs(workspace_id, leaf_session_id)",
    "CREATE INDEX workflow_planning_bindings_draft "
    "ON workflow_planning_bindings(workspace_id, current_draft_id)",
    "CREATE INDEX workflow_runs_parent ON workflow_runs(workspace_id, parent_run_id)",
    "CREATE INDEX workflow_node_segments_agent_run "
    "ON workflow_node_segments(workspace_id, agent_run_id)",
)

CURRENT_SCHEMA_STATEMENTS = (
    """CREATE TABLE agent_definition_heads (
        workspace_id TEXT NOT NULL,
        definition_id TEXT NOT NULL,
        version_id TEXT NOT NULL,
        source_revision INTEGER NOT NULL CHECK(source_revision >= 0),
        source_hash TEXT NOT NULL CHECK(length(source_hash) = 64),
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
        row_version INTEGER NOT NULL CHECK(row_version >= 1),
        PRIMARY KEY(workspace_id, definition_id),
        FOREIGN KEY(workspace_id, definition_id, version_id)
            REFERENCES agent_definition_versions(workspace_id, definition_id, version_id)
    )""",
    """CREATE TABLE agent_definition_publications (
        workspace_id TEXT NOT NULL,
        command_id TEXT NOT NULL,
        request_hash TEXT NOT NULL CHECK(length(request_hash) = 64),
        version_id TEXT NOT NULL REFERENCES agent_definition_versions(version_id),
        PRIMARY KEY(workspace_id, command_id)
    )""",
    """CREATE TABLE agent_definition_revocations (
        version_id TEXT PRIMARY KEY REFERENCES agent_definition_versions(version_id),
        body_json TEXT NOT NULL CHECK(length(body_json) <= 2048)
    )""",
    """CREATE TABLE agent_definition_versions (
        version_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        definition_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version >= 1),
        content_hash TEXT NOT NULL CHECK(length(content_hash) = 64),
        body_json TEXT NOT NULL CHECK(length(body_json) <= 65536),
        UNIQUE(workspace_id, definition_id, version),
        UNIQUE(workspace_id, definition_id, version_id)
    )""",
    """CREATE TABLE agent_run_model_requests (
        usage_details_json TEXT, timing_json TEXT, context_manifest_json TEXT,
        model_request_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        agent_run_id TEXT NOT NULL REFERENCES agent_runs(agent_run_id),
        attempt_ordinal INTEGER NOT NULL CHECK (attempt_ordinal >= 1),
        state TEXT NOT NULL,
        admitted_at_unix INTEGER NOT NULL,
        settled_at_unix INTEGER,
        estimated_request_chars INTEGER NOT NULL CHECK (estimated_request_chars >= 0),
        request_char_budget INTEGER NOT NULL CHECK (request_char_budget > 0),
        cleared_cycle_count INTEGER NOT NULL CHECK (cleared_cycle_count >= 0),
        dropped_turn_count INTEGER NOT NULL CHECK (dropped_turn_count >= 0),
        dropped_cycle_count INTEGER NOT NULL CHECK (dropped_cycle_count >= 0),
        dropped_record_count INTEGER NOT NULL CHECK (dropped_record_count >= 0),
        tool_rounds INTEGER NOT NULL CHECK (tool_rounds >= 0),
        tool_calls INTEGER NOT NULL CHECK (tool_calls >= 0),
        finish_reason TEXT,
        error_code TEXT,
        usage_availability TEXT NOT NULL,
        input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
        output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
        total_tokens INTEGER CHECK (total_tokens IS NULL OR total_tokens >= 0),
        cost_availability TEXT NOT NULL,
        cost_amount_minor INTEGER CHECK (cost_amount_minor IS NULL OR cost_amount_minor >= 0),
        cost_currency TEXT CHECK (cost_currency IS NULL OR length(cost_currency) = 3),
        cost_source TEXT CHECK (cost_source IS NULL OR length(cost_source) BETWEEN 1 AND 128), purpose TEXT NOT NULL DEFAULT 'agent', prompt_evidence_json TEXT, policy_schema_version INTEGER NOT NULL, estimated_context_tokens INTEGER
        CHECK (estimated_context_tokens IS NULL OR estimated_context_tokens >= 0), context_window_tokens INTEGER
        CHECK (context_window_tokens IS NULL OR context_window_tokens > 0), reserve_tokens INTEGER
        CHECK (reserve_tokens IS NULL OR reserve_tokens > 0), keep_recent_tokens INTEGER
        CHECK (keep_recent_tokens IS NULL OR keep_recent_tokens > 0), accounting_basis TEXT, compaction_required INTEGER
        CHECK (compaction_required IS NULL OR compaction_required IN (0, 1)),
        UNIQUE (agent_run_id, attempt_ordinal),
        CHECK (settled_at_unix IS NULL OR settled_at_unix >= admitted_at_unix),
        CHECK (
            (input_tokens IS NULL OR output_tokens IS NULL OR total_tokens IS NULL
                OR total_tokens = input_tokens + output_tokens)
        )
    )""",
    """CREATE TABLE agent_run_skill_contexts (
        context_id TEXT PRIMARY KEY,
        agent_run_id TEXT NOT NULL REFERENCES agent_runs(agent_run_id),
        scope TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        skill_id TEXT NOT NULL,
        version_id TEXT NOT NULL REFERENCES skill_versions(version_id),
        context_digest TEXT NOT NULL,
        context_json TEXT NOT NULL,
        omitted_count INTEGER NOT NULL CHECK (omitted_count >= 0),
        created_at_unix INTEGER NOT NULL
    )""",
    """CREATE TABLE agent_run_skill_selections (
        selection_id TEXT PRIMARY KEY,
        agent_run_id TEXT NOT NULL REFERENCES agent_runs(agent_run_id),
        scope TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        skill_id TEXT NOT NULL,
        version_id TEXT NOT NULL REFERENCES skill_versions(version_id),
        activation_reason TEXT NOT NULL,
        tree_digest TEXT NOT NULL,
        created_at_unix INTEGER NOT NULL
    )""",
    """CREATE TABLE agent_runs (
        retry_progress_json TEXT, terminal_metrics_json TEXT,
        agent_run_id TEXT PRIMARY KEY,
        turn_id TEXT NOT NULL REFERENCES turns(turn_id),
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        resume_of_agent_run_id TEXT REFERENCES agent_runs(agent_run_id),
        snapshot_json TEXT NOT NULL,
        created_at_unix INTEGER NOT NULL
    , permission_snapshot_id TEXT
        REFERENCES permission_snapshots(permission_snapshot_id))""",
    """CREATE TABLE application_events (
        event_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        cursor INTEGER NOT NULL CHECK (cursor >= 1),
        schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
        event_type TEXT NOT NULL CHECK (length(event_type) BETWEEN 1 AND 128),
        aggregate_kind TEXT NOT NULL CHECK (length(aggregate_kind) BETWEEN 1 AND 64),
        aggregate_id TEXT NOT NULL CHECK (length(aggregate_id) BETWEEN 1 AND 128),
        payload_json TEXT NOT NULL,
        payload_bytes INTEGER NOT NULL CHECK (payload_bytes >= 0 AND payload_bytes <= 32768),
        created_at_unix INTEGER NOT NULL,
        UNIQUE (workspace_id, cursor)
    )""",
    """CREATE TABLE approvals (
        scope_revision INTEGER,
        approval_id TEXT PRIMARY KEY,
        tool_execution_id TEXT NOT NULL UNIQUE
            REFERENCES tool_executions(tool_execution_id),
        intent_hash TEXT NOT NULL CHECK (length(intent_hash) = 64),
        tool_schema_digest TEXT NOT NULL CHECK (length(tool_schema_digest) = 64),
        permission_context_digest TEXT NOT NULL
            CHECK (length(permission_context_digest) = 64),
        requested_scope TEXT NOT NULL,
        granted_scope TEXT,
        preview_json TEXT NOT NULL,
        preview_digest TEXT NOT NULL CHECK (length(preview_digest) = 64),
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        expires_at_unix INTEGER NOT NULL,
        resolution TEXT NOT NULL,
        resolved_at_unix INTEGER,
        consumed_at_unix INTEGER,
        command_id TEXT, permission_snapshot_id TEXT
        REFERENCES permission_snapshots(permission_snapshot_id), grant_id TEXT
        REFERENCES capability_grants(grant_id), isolation TEXT, revoked_at_unix INTEGER, revocation_reason TEXT,
        CHECK (expires_at_unix > created_at_unix)
    )""",
    """CREATE TABLE artifacts (
        references_json TEXT NOT NULL DEFAULT '[]',
        artifact_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT REFERENCES sessions(session_id),
        task_run_id TEXT REFERENCES task_runs(task_run_id),
        kind TEXT NOT NULL,
        sensitivity TEXT NOT NULL,
        state TEXT NOT NULL,
        retention TEXT NOT NULL,
        sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
        byte_size INTEGER NOT NULL CHECK (byte_size >= 0 AND byte_size <= 67108864),
        excerpt TEXT NOT NULL DEFAULT '',
        provenance_json TEXT NOT NULL,
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL, text_safety_profile TEXT NOT NULL DEFAULT 'legacy_strict', contract_json TEXT, producer_node_run_id TEXT REFERENCES workflow_node_runs(node_run_id), output_slot TEXT,
        CHECK (task_run_id IS NULL OR session_id IS NOT NULL)
    )""",
    """CREATE TABLE capability_grants (
        grant_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        task_run_id TEXT NOT NULL REFERENCES task_runs(task_run_id),
        agent_run_id TEXT NOT NULL REFERENCES agent_runs(agent_run_id),
        capabilities_json TEXT NOT NULL,
        granted_by TEXT NOT NULL,
        command_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        preview_digest TEXT NOT NULL CHECK (length(preview_digest) = 64),
        policy_version TEXT NOT NULL,
        schema_version INTEGER NOT NULL,
        created_at_unix INTEGER NOT NULL,
        expires_at_unix INTEGER NOT NULL,
        revoked_at_unix INTEGER,
        revocation_reason TEXT,
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        CHECK (expires_at_unix > created_at_unix),
        CHECK (revoked_at_unix IS NULL OR revoked_at_unix >= created_at_unix),
        CHECK (revoked_at_unix IS NOT NULL OR revocation_reason IS NULL),
        CHECK (revoked_at_unix IS NULL OR revocation_reason IS NOT NULL)
    )""",
    """CREATE TABLE chat_activity_content (
        content_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        activity_id TEXT NOT NULL CHECK (length(activity_id) <= 128),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        kind TEXT NOT NULL CHECK (length(kind) BETWEEN 1 AND 32),
        body TEXT NOT NULL CHECK (length(CAST(body AS BLOB)) <= 65536),
        committed_offset INTEGER NOT NULL CHECK (committed_offset >= 0),
        total_length INTEGER CHECK (total_length IS NULL OR total_length >= 0),
        availability TEXT NOT NULL,
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        UNIQUE (workspace_id, session_id, activity_id, revision)
    )""",
    """CREATE TABLE chat_attachments (
        blob_refs_json TEXT NOT NULL DEFAULT '[]',
        attachment_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        command_id TEXT NOT NULL,
        request_json TEXT NOT NULL CHECK(length(request_json)<=4096),
        byte_size INTEGER NOT NULL CHECK(byte_size BETWEEN 1 AND 8388608),
        state TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),
        reference_json TEXT CHECK(length(reference_json)<=2048),
        reason TEXT,
        UNIQUE(workspace_id,session_id,command_id)
    )""",
    """CREATE TABLE chat_interactions (
        position INTEGER PRIMARY KEY AUTOINCREMENT,
        interaction_id TEXT NOT NULL UNIQUE,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        client_message_id TEXT NOT NULL,
        request_digest TEXT NOT NULL,
        binding_digest TEXT NOT NULL,
        request_json TEXT NOT NULL CHECK(length(CAST(request_json AS BLOB)) <= 32768),
        binding_json TEXT NOT NULL CHECK(length(CAST(binding_json AS BLOB)) <= 8192),
        status TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        turn_id TEXT REFERENCES turns(turn_id),
        agent_run_id TEXT REFERENCES agent_runs(agent_run_id),
        user_record_id TEXT REFERENCES conversation_records(record_id),
        reason TEXT,
        UNIQUE(workspace_id, session_id, client_message_id)
    )""",
    """CREATE TABLE chat_timeline_entries (
        workspace_id TEXT NOT NULL,
        root_session_id TEXT NOT NULL REFERENCES sessions(session_id),
        timeline_position INTEGER NOT NULL CHECK (timeline_position >= 0),
        item_id TEXT NOT NULL CHECK (length(item_id) BETWEEN 1 AND 256),
        kind TEXT NOT NULL,
        source_kind TEXT NOT NULL CHECK (length(source_kind) BETWEEN 1 AND 64),
        source_id TEXT NOT NULL CHECK (length(source_id) BETWEEN 1 AND 256),
        source_session_id TEXT NOT NULL CHECK (length(source_session_id) BETWEEN 1 AND 128),
        source_position INTEGER CHECK (source_position IS NULL OR source_position >= 0),
        planning_binding_id TEXT CHECK (planning_binding_id IS NULL OR length(planning_binding_id) <= 128),
        planning_operation_id TEXT CHECK (planning_operation_id IS NULL OR length(planning_operation_id) <= 128),
        workflow_run_id TEXT CHECK (workflow_run_id IS NULL OR length(workflow_run_id) <= 128),
        node_run_id TEXT CHECK (node_run_id IS NULL OR length(node_run_id) <= 128),
        segment_id TEXT CHECK (segment_id IS NULL OR length(segment_id) <= 128),
        parent_item_id TEXT CHECK (parent_item_id IS NULL OR length(parent_item_id) <= 256),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        occurred_at_unix INTEGER NOT NULL,
        content_ref TEXT CHECK (content_ref IS NULL OR length(content_ref) <= 512),
        availability TEXT NOT NULL,
        source_state TEXT CHECK (source_state IS NULL OR length(source_state) <= 256),
        broadcast_state TEXT NOT NULL DEFAULT 'pending',
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        PRIMARY KEY (workspace_id, root_session_id, timeline_position)
    )""",
    """CREATE TABLE configuration_activations (
        activation_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        candidate_id TEXT NOT NULL REFERENCES learning_candidates(candidate_id),
        decision_id TEXT NOT NULL REFERENCES learning_candidate_decisions(decision_id),
        operation_id TEXT NOT NULL REFERENCES promotion_operations(operation_id),
        target TEXT NOT NULL CHECK (length(target) BETWEEN 1 AND 64),
        scope TEXT NOT NULL,
        path TEXT NOT NULL CHECK (length(path) BETWEEN 1 AND 256),
        operation TEXT NOT NULL,
        applied_revision INTEGER NOT NULL CHECK (applied_revision >= 1),
        before_digest TEXT CHECK (before_digest IS NULL OR length(before_digest) = 64),
        after_digest TEXT NOT NULL CHECK (length(after_digest) = 64),
        value_digest TEXT NOT NULL CHECK (length(value_digest) = 64),
        inverse_command_json TEXT NOT NULL CHECK (
            length(inverse_command_json) BETWEEN 2 AND 8192
        ),
        inverse_command_digest TEXT NOT NULL CHECK (length(inverse_command_digest) = 64),
        supersedes_activation_id TEXT REFERENCES configuration_activations(activation_id),
        reverses_activation_id TEXT REFERENCES configuration_activations(activation_id),
        status TEXT NOT NULL,
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        CHECK (updated_at_unix >= created_at_unix)
    )""",
    """CREATE TABLE context_checkpoints (
        checkpoint_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        task_run_id TEXT REFERENCES task_runs(task_run_id),
        source_agent_run_id TEXT REFERENCES agent_runs(agent_run_id),
        codec TEXT NOT NULL,
        method_version TEXT NOT NULL,
        source_start_record_id TEXT,
        source_start_position INTEGER NOT NULL CHECK (source_start_position >= 0),
        source_end_record_id TEXT NOT NULL,
        source_end_position INTEGER NOT NULL CHECK (source_end_position > source_start_position),
        retained_record_ids_json TEXT NOT NULL,
        sections_json TEXT NOT NULL,
        omitted_sections_json TEXT NOT NULL,
        artifact_refs_json TEXT NOT NULL,
        input_bytes INTEGER NOT NULL CHECK (input_bytes >= 0),
        output_bytes INTEGER NOT NULL CHECK (output_bytes >= 0),
        request_estimate_chars INTEGER NOT NULL CHECK (request_estimate_chars >= 0),
        created_at_unix INTEGER NOT NULL,
        CHECK (task_run_id IS NULL OR session_id IS NOT NULL)
    )""",
    """CREATE TABLE conversation_records (
        record_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        conversation_position INTEGER NOT NULL CHECK (conversation_position >= 1),
        kind TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        payload_bytes INTEGER NOT NULL CHECK (payload_bytes >= 0),
        UNIQUE (session_id, conversation_position)
    )""",
    """CREATE TABLE learning_candidate_decisions (
        decision_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        candidate_id TEXT NOT NULL REFERENCES learning_candidates(candidate_id),
        kind TEXT NOT NULL,
        actor TEXT NOT NULL,
        original_proposal_digest TEXT NOT NULL CHECK (length(original_proposal_digest) = 64),
        final_proposal_json TEXT,
        final_proposal_bytes INTEGER CHECK (
            final_proposal_bytes IS NULL OR final_proposal_bytes BETWEEN 1 AND 8192
        ),
        scope TEXT NOT NULL,
        conflict_resolution TEXT NOT NULL,
        command_id TEXT NOT NULL,
        created_at_unix INTEGER NOT NULL,
        UNIQUE (workspace_id, command_id),
        CHECK ((final_proposal_json IS NULL) = (final_proposal_bytes IS NULL)),
        CHECK (final_proposal_json IS NULL OR length(final_proposal_json) BETWEEN 2 AND 8192)
    )""",
    """CREATE TABLE learning_candidates (
        candidate_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        origin_review_id TEXT NOT NULL REFERENCES learning_reviews(review_id),
        candidate_type TEXT NOT NULL,
        operation TEXT NOT NULL,
        semantic_key TEXT NOT NULL,
        proposed_scope TEXT NOT NULL,
        proposed_payload_json TEXT NOT NULL,
        proposed_payload_bytes INTEGER NOT NULL CHECK (
            proposed_payload_bytes BETWEEN 1 AND 8192
        ),
        fingerprint TEXT NOT NULL CHECK (length(fingerprint) = 64),
        status TEXT NOT NULL,
        evidence_ids_json TEXT NOT NULL,
        confidence_band TEXT NOT NULL,
        confidence_basis_json TEXT NOT NULL,
        sensitivity TEXT NOT NULL,
        expected_target_revision INTEGER CHECK (expected_target_revision IS NULL OR expected_target_revision >= 1),
        duplicate_of_id TEXT REFERENCES learning_candidates(candidate_id),
        supersedes_id TEXT REFERENCES learning_candidates(candidate_id),
        conflict_refs_json TEXT NOT NULL,
        expires_at_unix INTEGER NOT NULL,
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        resolved_at_unix INTEGER,
        resolved_by TEXT,
        rejection_reason TEXT,
        CHECK (resolved_at_unix IS NULL OR resolved_at_unix >= created_at_unix)
    )""",
    """CREATE TABLE learning_evidence (
        evidence_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        origin_review_id TEXT NOT NULL REFERENCES learning_reviews(review_id),
        task_run_id TEXT NOT NULL REFERENCES task_runs(task_run_id),
        source_kind TEXT NOT NULL,
        source_id TEXT NOT NULL,
        source_pointer TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL,
        authority TEXT NOT NULL,
        explicitness TEXT NOT NULL,
        polarity TEXT NOT NULL,
        scope_hint TEXT,
        excerpt_redacted TEXT,
        excerpt_bytes INTEGER NOT NULL CHECK (excerpt_bytes BETWEEN 0 AND 2048),
        content_digest TEXT NOT NULL CHECK (length(content_digest) = 64),
        safety_rejection_code TEXT,
        observed_at_unix INTEGER NOT NULL,
        created_at_unix INTEGER NOT NULL,
        UNIQUE (workspace_id, source_kind, source_id, source_pointer),
        CHECK ((safety_rejection_code IS NULL) OR excerpt_redacted IS NULL),
        CHECK (excerpt_redacted IS NULL OR length(excerpt_redacted) <= 512)
    )""",
    """CREATE TABLE learning_policies (
        workspace_id TEXT PRIMARY KEY,
        mode TEXT NOT NULL,
        candidate_ttl_days INTEGER NOT NULL CHECK (candidate_ttl_days BETWEEN 1 AND 365),
        max_candidates_per_review INTEGER NOT NULL CHECK (
            max_candidates_per_review BETWEEN 1 AND 3
        ),
        max_evidence_per_review INTEGER NOT NULL CHECK (
            max_evidence_per_review BETWEEN 1 AND 32
        ),
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        CHECK (updated_at_unix >= created_at_unix)
    )""",
    """CREATE TABLE learning_reviews (
        review_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        task_run_id TEXT NOT NULL REFERENCES task_runs(task_run_id),
        task_outcome_id TEXT NOT NULL REFERENCES task_outcomes(outcome_id),
        review_version INTEGER NOT NULL CHECK (review_version >= 1),
        trigger TEXT NOT NULL,
        status TEXT NOT NULL,
        policy_snapshot_json TEXT NOT NULL,
        policy_snapshot_bytes INTEGER NOT NULL CHECK (
            policy_snapshot_bytes BETWEEN 1 AND 8192
        ),
        policy_digest TEXT NOT NULL CHECK (length(policy_digest) = 64),
        reviewer_provider_id TEXT,
        reviewer_model_id TEXT,
        reviewer_prompt_version TEXT NOT NULL,
        reviewer_schema_version TEXT NOT NULL,
        supersedes_review_id TEXT REFERENCES learning_reviews(review_id),
        lease_id TEXT UNIQUE,
        lease_expires_at_unix INTEGER,
        attempt_count INTEGER NOT NULL CHECK (attempt_count BETWEEN 0 AND 32),
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        started_at_unix INTEGER,
        completed_at_unix INTEGER,
        failure_code TEXT,
        UNIQUE (workspace_id, task_outcome_id, review_version),
        CHECK (completed_at_unix IS NULL OR completed_at_unix >= created_at_unix)
    )""",
    """CREATE TABLE learning_suppressions (
        suppression_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        candidate_type TEXT NOT NULL,
        scope TEXT NOT NULL,
        semantic_key TEXT,
        fingerprint TEXT CHECK (fingerprint IS NULL OR length(fingerprint) = 64),
        source_candidate_id TEXT REFERENCES learning_candidates(candidate_id),
        reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 256),
        status TEXT NOT NULL,
        expires_at_unix INTEGER,
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        CHECK (semantic_key IS NOT NULL OR fingerprint IS NOT NULL),
        CHECK (updated_at_unix >= created_at_unix)
    )""",
    """CREATE TABLE mcp_catalog_revisions (
        catalog_revision_id TEXT PRIMARY KEY,
        server_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        status TEXT NOT NULL,
        catalog_digest TEXT NOT NULL CHECK (length(catalog_digest) = 64),
        handshake_json TEXT,
        degraded_reason TEXT,
        created_at_unix INTEGER NOT NULL,
        UNIQUE (scope, scope_id, server_id, revision),
        FOREIGN KEY (scope, scope_id, server_id)
            REFERENCES mcp_servers(scope, scope_id, server_id)
            ON DELETE CASCADE
    )""",
    """CREATE TABLE mcp_catalog_tools (
        catalog_revision_id TEXT NOT NULL REFERENCES mcp_catalog_revisions(catalog_revision_id)
            ON DELETE CASCADE,
        remote_name TEXT NOT NULL CHECK (length(remote_name) BETWEEN 1 AND 128),
        local_name TEXT NOT NULL CHECK (length(local_name) BETWEEN 7 AND 64),
        description TEXT NOT NULL DEFAULT '',
        input_schema_json TEXT,
        output_schema_json TEXT,
        schema_dialect TEXT,
        input_schema_digest TEXT CHECK (
            input_schema_digest IS NULL OR length(input_schema_digest) = 64
        ),
        output_schema_digest TEXT CHECK (
            output_schema_digest IS NULL OR length(output_schema_digest) = 64
        ),
        annotations_json TEXT NOT NULL CHECK (length(annotations_json) BETWEEN 2 AND 8192),
        status TEXT NOT NULL,
        invalid_reason TEXT,
        effect TEXT,
        approval TEXT,
        mapping_enabled INTEGER CHECK (mapping_enabled IS NULL OR mapping_enabled IN (0, 1)),
        PRIMARY KEY (catalog_revision_id, remote_name),
        UNIQUE (catalog_revision_id, local_name),
        CHECK (input_schema_json IS NULL OR length(input_schema_json) <= 16384),
        CHECK (output_schema_json IS NULL OR length(output_schema_json) <= 16384)
    )""",
    """CREATE TABLE mcp_run_launch_snapshots (
        launch_snapshot_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        agent_run_id TEXT NOT NULL REFERENCES agent_runs(agent_run_id),
        server_id TEXT NOT NULL,
        config_revision INTEGER NOT NULL CHECK (config_revision >= 1),
        config_digest TEXT NOT NULL CHECK (length(config_digest) = 64),
        catalog_revision INTEGER NOT NULL CHECK (catalog_revision >= 1),
        catalog_digest TEXT NOT NULL CHECK (length(catalog_digest) = 64),
        transport TEXT NOT NULL,
        argv_digest TEXT NOT NULL CHECK (length(argv_digest) = 64),
        executable_digest TEXT NOT NULL CHECK (length(executable_digest) = 64),
        cwd_policy TEXT NOT NULL,
        workspace_visibility TEXT NOT NULL,
        network_risk INTEGER NOT NULL CHECK (network_risk IN (0, 1)),
        credential_risk INTEGER NOT NULL CHECK (credential_risk IN (0, 1)),
        outside_workspace_risk INTEGER NOT NULL CHECK (outside_workspace_risk IN (0, 1)),
        allowlisted_remote_tools_json TEXT NOT NULL,
        toolset_digest TEXT NOT NULL CHECK (length(toolset_digest) = 64),
        created_at_unix INTEGER NOT NULL
    )""",
    """CREATE TABLE mcp_run_tool_snapshots (
        tool_snapshot_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        launch_snapshot_id TEXT NOT NULL REFERENCES mcp_run_launch_snapshots(launch_snapshot_id),
        agent_run_id TEXT NOT NULL REFERENCES agent_runs(agent_run_id),
        server_id TEXT NOT NULL,
        remote_name TEXT NOT NULL,
        local_name TEXT NOT NULL,
        schema_dialect TEXT NOT NULL,
        input_schema_digest TEXT NOT NULL CHECK (length(input_schema_digest) = 64),
        output_schema_digest TEXT CHECK (
            output_schema_digest IS NULL OR length(output_schema_digest) = 64
        ),
        effect TEXT NOT NULL,
        approval TEXT NOT NULL,
        catalog_revision INTEGER NOT NULL CHECK (catalog_revision >= 1),
        recovery_declaration_json TEXT NOT NULL CHECK (length(recovery_declaration_json) <= 16384),
        created_at_unix INTEGER NOT NULL
    )""",
    """CREATE TABLE mcp_servers (
        server_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        display_name TEXT NOT NULL CHECK (length(display_name) BETWEEN 1 AND 256),
        transport TEXT NOT NULL,
        executable TEXT NOT NULL CHECK (length(executable) BETWEEN 1 AND 4096),
        argv_json TEXT NOT NULL CHECK (length(argv_json) BETWEEN 2 AND 262144),
        argv_digest TEXT NOT NULL CHECK (length(argv_digest) = 64),
        executable_kind TEXT NOT NULL,
        cwd_policy TEXT NOT NULL,
        cwd TEXT,
        timeout_ms INTEGER NOT NULL CHECK (timeout_ms BETWEEN 100 AND 300000),
        credential_refs_json TEXT NOT NULL CHECK (length(credential_refs_json) BETWEEN 2 AND 8192),
        workspace_visibility TEXT NOT NULL,
        launch_risks_json TEXT NOT NULL CHECK (length(launch_risks_json) BETWEEN 2 AND 4096),
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        tool_policy_json TEXT NOT NULL CHECK (length(tool_policy_json) BETWEEN 2 AND 32768),
        config_revision INTEGER NOT NULL CHECK (config_revision >= 1),
        config_digest TEXT NOT NULL CHECK (length(config_digest) = 64),
        catalog_revision INTEGER,
        catalog_digest TEXT CHECK (catalog_digest IS NULL OR length(catalog_digest) = 64),
        catalog_status TEXT NOT NULL,
        degraded_reason TEXT,
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        PRIMARY KEY (scope, scope_id, server_id)
    )""",
    """CREATE TABLE memory_search_terms (
        workspace_id TEXT NOT NULL,
        knowledge_revision_id TEXT NOT NULL
            REFERENCES project_knowledge_revisions(knowledge_revision_id),
        token_kind TEXT NOT NULL,
        token TEXT NOT NULL CHECK (length(token) BETWEEN 1 AND 128),
        weight_band TEXT NOT NULL,
        PRIMARY KEY (workspace_id, knowledge_revision_id, token_kind, token)
    )""",
    """CREATE TABLE memory_selection_items (
        selection_id TEXT NOT NULL REFERENCES memory_selections(selection_id),
        workspace_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL CHECK (ordinal >= 1),
        record_kind TEXT NOT NULL,
        record_id TEXT NOT NULL REFERENCES project_knowledge_heads(knowledge_id),
        record_revision_id TEXT NOT NULL
            REFERENCES project_knowledge_revisions(knowledge_revision_id),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        reason_json TEXT NOT NULL CHECK (length(reason_json) BETWEEN 2 AND 2048),
        reason_bytes INTEGER NOT NULL CHECK (reason_bytes BETWEEN 2 AND 2048),
        estimated_chars INTEGER NOT NULL CHECK (estimated_chars >= 0),
        rendered_content_digest TEXT NOT NULL CHECK (length(rendered_content_digest) = 64),
        PRIMARY KEY (selection_id, ordinal),
        UNIQUE (selection_id, record_revision_id),
        CHECK (reason_bytes = length(reason_json))
    )""",
    """CREATE TABLE memory_selections (
        selection_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        query_digest TEXT NOT NULL CHECK (length(query_digest) = 64),
        source_memory_revision INTEGER NOT NULL CHECK (source_memory_revision >= 0),
        item_count INTEGER NOT NULL CHECK (item_count BETWEEN 0 AND 12),
        omitted_count INTEGER NOT NULL CHECK (omitted_count >= 0),
        rendered_chars INTEGER NOT NULL CHECK (rendered_chars BETWEEN 0 AND 6144),
        selection_digest TEXT NOT NULL CHECK (length(selection_digest) = 64),
        created_at_unix INTEGER NOT NULL,
        UNIQUE (workspace_id, selection_id)
    )""",
    """CREATE TABLE memory_workspace_state (
        workspace_id TEXT PRIMARY KEY,
        memory_revision INTEGER NOT NULL DEFAULT 0 CHECK (memory_revision >= 0),
        row_version INTEGER NOT NULL DEFAULT 1 CHECK (row_version >= 1),
        updated_at_unix INTEGER NOT NULL
    )""",
    """CREATE TABLE permission_snapshots (
        permission_snapshot_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        task_run_id TEXT NOT NULL REFERENCES task_runs(task_run_id),
        turn_id TEXT NOT NULL REFERENCES turns(turn_id),
        agent_run_id TEXT NOT NULL UNIQUE REFERENCES agent_runs(agent_run_id),
        access_scope TEXT NOT NULL,
        approval_mode TEXT NOT NULL,
        process_isolation TEXT NOT NULL,
        workspace_root_digest TEXT NOT NULL CHECK (length(workspace_root_digest) = 64),
        workspace_read_only INTEGER NOT NULL CHECK (workspace_read_only IN (0, 1)),
        tool_schema_digest TEXT NOT NULL CHECK (length(tool_schema_digest) = 64),
        run_policy_digest TEXT NOT NULL CHECK (length(run_policy_digest) = 64),
        permission_profile_digest TEXT NOT NULL CHECK (length(permission_profile_digest) = 64),
        policy_version TEXT NOT NULL,
        schema_version INTEGER NOT NULL,
        source_revisions_json TEXT NOT NULL,
        grant_id TEXT REFERENCES capability_grants(grant_id),
        grant_digest TEXT CHECK (grant_digest IS NULL OR length(grant_digest) = 64),
        granted_capabilities_json TEXT NOT NULL,
        capability_isolations_json TEXT NOT NULL,
        created_at_unix INTEGER NOT NULL
    , mcp_review_evidence_json TEXT NOT NULL DEFAULT '[]')""",
    """CREATE TABLE preference_evidence (
        evidence_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        job_id TEXT NOT NULL UNIQUE REFERENCES preference_review_jobs(job_id),
        turn_id TEXT NOT NULL REFERENCES turns(turn_id),
        source_kind TEXT NOT NULL,
        actor TEXT NOT NULL,
        excerpt_redacted TEXT,
        excerpt_bytes INTEGER NOT NULL CHECK (excerpt_bytes BETWEEN 0 AND 2048),
        content_digest TEXT NOT NULL CHECK (length(content_digest) = 64),
        safety_rejection_code TEXT,
        observed_at_unix INTEGER NOT NULL,
        created_at_unix INTEGER NOT NULL,
        CHECK (excerpt_redacted IS NULL OR length(excerpt_redacted) BETWEEN 1 AND 512),
        CHECK ((excerpt_redacted IS NULL AND excerpt_bytes = 0)
            OR (excerpt_redacted IS NOT NULL AND excerpt_bytes > 0)),
        CHECK (safety_rejection_code IS NULL OR excerpt_redacted IS NULL)
    )""",
    """CREATE TABLE preference_proposals (
        proposal_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        job_id TEXT NOT NULL REFERENCES preference_review_jobs(job_id),
        evidence_id TEXT NOT NULL REFERENCES preference_evidence(evidence_id),
        operation TEXT NOT NULL,
        scope TEXT NOT NULL,
        preference_id TEXT,
        operation_json TEXT NOT NULL CHECK (length(operation_json) BETWEEN 2 AND 8192),
        operation_bytes INTEGER NOT NULL CHECK (operation_bytes BETWEEN 2 AND 8192),
        operation_digest TEXT NOT NULL CHECK (length(operation_digest) = 64),
        expected_target_revision INTEGER CHECK (
            expected_target_revision IS NULL OR expected_target_revision >= 1
        ),
        expected_document_revision INTEGER NOT NULL CHECK (expected_document_revision >= 0),
        status TEXT NOT NULL,
        final_operation_json TEXT,
        final_operation_bytes INTEGER CHECK (
            final_operation_bytes IS NULL OR final_operation_bytes BETWEEN 2 AND 8192
        ),
        decision_command_id TEXT,
        decision_reason TEXT,
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        resolved_at_unix INTEGER,
        UNIQUE (workspace_id, job_id, operation_digest),
        CHECK ((final_operation_json IS NULL) = (final_operation_bytes IS NULL)),
        CHECK (resolved_at_unix IS NULL OR resolved_at_unix >= created_at_unix)
    )""",
    """CREATE TABLE preference_review_jobs (
        job_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT REFERENCES sessions(session_id),
        turn_id TEXT NOT NULL REFERENCES turns(turn_id),
        review_version INTEGER NOT NULL CHECK (review_version >= 1),
        status TEXT NOT NULL,
        source_global_revision INTEGER NOT NULL CHECK (source_global_revision >= 0),
        source_workspace_revision INTEGER NOT NULL CHECK (source_workspace_revision >= 0),
        active_snapshot_json TEXT NOT NULL CHECK (length(active_snapshot_json) >= 2),
        active_snapshot_count INTEGER NOT NULL CHECK (
            active_snapshot_count BETWEEN 0 AND 256
        ),
        active_snapshot_bytes INTEGER NOT NULL CHECK (
            active_snapshot_bytes BETWEEN 2 AND 196608
        ),
        active_snapshot_digest TEXT NOT NULL CHECK (length(active_snapshot_digest) = 64),
        reviewer_provider_id TEXT,
        reviewer_model_id TEXT,
        reviewer_prompt_version TEXT NOT NULL CHECK (
            length(reviewer_prompt_version) BETWEEN 1 AND 64
        ),
        reviewer_schema_version TEXT NOT NULL CHECK (
            length(reviewer_schema_version) BETWEEN 1 AND 64
        ),
        lease_id TEXT UNIQUE,
        lease_expires_at_unix INTEGER,
        attempt_count INTEGER NOT NULL CHECK (attempt_count BETWEEN 0 AND 3),
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        started_at_unix INTEGER,
        completed_at_unix INTEGER,
        failure_code TEXT,
        UNIQUE (workspace_id, turn_id, review_version),
        CHECK (completed_at_unix IS NULL OR completed_at_unix >= created_at_unix)
    )""",
    """CREATE TABLE preference_write_batches (
        batch_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        command_id TEXT NOT NULL,
        operations_json TEXT NOT NULL CHECK (length(operations_json) BETWEEN 2 AND 196608),
        operations_bytes INTEGER NOT NULL CHECK (
            operations_bytes BETWEEN 2 AND 196608
        ),
        allocated_add_ids_json TEXT NOT NULL CHECK (length(allocated_add_ids_json) BETWEEN 2 AND 4096),
        proposal_ids_json TEXT NOT NULL CHECK (length(proposal_ids_json) BETWEEN 2 AND 8192),
        expected_document_revision INTEGER NOT NULL CHECK (expected_document_revision >= 0),
        before_document_revision INTEGER NOT NULL CHECK (before_document_revision >= 0),
        before_document_digest TEXT NOT NULL CHECK (length(before_document_digest) = 64),
        after_document_revision INTEGER NOT NULL CHECK (after_document_revision >= 0),
        after_document_digest TEXT NOT NULL CHECK (length(after_document_digest) = 64),
        before_document_json TEXT,
        after_document_json TEXT,
        status TEXT NOT NULL,
        recovery_code TEXT,
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        prepared_at_unix INTEGER,
        applied_at_unix INTEGER,
        finalized_at_unix INTEGER,
        UNIQUE (workspace_id, command_id),
        CHECK (before_document_json IS NULL OR length(before_document_json) BETWEEN 2 AND 196608),
        CHECK (after_document_json IS NULL OR length(after_document_json) BETWEEN 2 AND 196608),
        CHECK (finalized_at_unix IS NULL OR finalized_at_unix >= created_at_unix)
    )""",
    """CREATE TABLE project_knowledge_heads (
        knowledge_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        semantic_key TEXT NOT NULL CHECK (length(semantic_key) BETWEEN 1 AND 128),
        category TEXT NOT NULL,
        status TEXT NOT NULL,
        current_revision_id TEXT REFERENCES project_knowledge_revisions(knowledge_revision_id),
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        UNIQUE (workspace_id, semantic_key),
        CHECK (updated_at_unix >= created_at_unix)
    )""",
    """CREATE TABLE project_knowledge_revisions (
        evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        knowledge_revision_id TEXT PRIMARY KEY,
        knowledge_id TEXT NOT NULL REFERENCES project_knowledge_heads(knowledge_id),
        workspace_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        statement TEXT NOT NULL CHECK (length(statement) BETWEEN 1 AND 4096),
        statement_digest TEXT NOT NULL CHECK (length(statement_digest) = 64),
        source_candidate_id TEXT REFERENCES learning_candidates(candidate_id),
        source_decision_id TEXT REFERENCES learning_candidate_decisions(decision_id),
        supersedes_revision_id TEXT REFERENCES project_knowledge_revisions(knowledge_revision_id),
        sensitivity TEXT NOT NULL,
        valid_from_unix INTEGER,
        valid_until_unix INTEGER,
        created_at_unix INTEGER NOT NULL,
        last_confirmed_at_unix INTEGER NOT NULL,
        UNIQUE (knowledge_id, revision),
        CHECK (source_candidate_id IS NOT NULL OR source_decision_id IS NOT NULL),
        CHECK (
            valid_until_unix IS NULL OR valid_from_unix IS NULL
            OR valid_until_unix > valid_from_unix
        ),
        CHECK (last_confirmed_at_unix >= created_at_unix)
    )""",
    """CREATE TABLE promotion_operations (
        operation_id TEXT PRIMARY KEY,
        command_id TEXT NOT NULL,
        request_digest TEXT NOT NULL CHECK (length(request_digest) = 64),
        workspace_id TEXT NOT NULL,
        candidate_id TEXT NOT NULL REFERENCES learning_candidates(candidate_id),
        candidate_row_version INTEGER NOT NULL CHECK (candidate_row_version >= 1),
        target TEXT NOT NULL CHECK (length(target) BETWEEN 1 AND 64),
        scope TEXT NOT NULL,
        path TEXT NOT NULL CHECK (length(path) BETWEEN 1 AND 256),
        prepared_change_json TEXT NOT NULL CHECK (length(prepared_change_json) BETWEEN 2 AND 8192),
        prepared_change_digest TEXT NOT NULL CHECK (length(prepared_change_digest) = 64),
        state TEXT NOT NULL,
        before_revision INTEGER CHECK (before_revision IS NULL OR before_revision >= 0),
        before_digest TEXT CHECK (before_digest IS NULL OR length(before_digest) = 64),
        after_digest TEXT CHECK (after_digest IS NULL OR length(after_digest) = 64),
        applied_revision INTEGER CHECK (applied_revision IS NULL OR applied_revision >= 1),
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        failure_code TEXT,
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        prepared_at_unix INTEGER,
        finalized_at_unix INTEGER,
        UNIQUE (workspace_id, command_id),
        CHECK (updated_at_unix >= created_at_unix)
    )""",
    """CREATE TABLE recovery_reports (
        report_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        turn_id TEXT,
        agent_run_id TEXT,
        status TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        payload_bytes INTEGER NOT NULL CHECK (payload_bytes >= 0),
        created_at_unix INTEGER NOT NULL,
        resolved_at_unix INTEGER
    )""",
    """CREATE TABLE runtime_control_queue (
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        position INTEGER NOT NULL CHECK (position >= 1),
        kind TEXT NOT NULL,
        client_message_id TEXT NOT NULL,
        text TEXT NOT NULL CHECK (length(text) BETWEEN 1 AND 4096),
        status TEXT NOT NULL,
        created_at_unix INTEGER NOT NULL,
        consumed_at_unix INTEGER,
        PRIMARY KEY (session_id, position),
        UNIQUE (session_id, client_message_id)
    )""",
    "CREATE TABLE session_scope_revisions (session_id TEXT NOT NULL REFERENCES sessions(session_id), scope TEXT NOT NULL CHECK(length(scope)<=128), revision INTEGER NOT NULL CHECK(revision>=1), PRIMARY KEY(session_id, scope))",
    """CREATE TABLE sessions (
        metadata_json TEXT, settings_json TEXT, control_json TEXT,
        session_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        lifecycle TEXT NOT NULL,
        health TEXT NOT NULL,
        current_task_run_id TEXT,
        conversation_position INTEGER NOT NULL CHECK (conversation_position >= 0),
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL
    , parent_session_id TEXT REFERENCES sessions(session_id), parent_cut_record_id TEXT, parent_cut_position INTEGER
        CHECK (parent_cut_position IS NULL OR parent_cut_position >= 1), parent_checkpoint_id TEXT
        REFERENCES context_checkpoints(checkpoint_id), fork_reason TEXT)""",
    """CREATE TABLE skill_catalog_operations (
        operation_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        skill_id TEXT NOT NULL,
        version_id TEXT,
        operation TEXT NOT NULL,
        disposition TEXT NOT NULL,
        evidence_digest TEXT NOT NULL,
        reason TEXT,
        created_at_unix INTEGER NOT NULL
    )""",
    """CREATE TABLE skill_definitions (
        scope TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        skill_id TEXT NOT NULL,
        name TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        availability TEXT NOT NULL,
        conflict_status TEXT NOT NULL,
        effective_trust TEXT NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        PRIMARY KEY (scope, scope_id, skill_id)
    )""",
    """CREATE TABLE skill_draft_validations (
        validation_id TEXT PRIMARY KEY,
        draft_id TEXT NOT NULL REFERENCES skill_drafts(draft_id),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        validator_version TEXT NOT NULL CHECK (length(validator_version) BETWEEN 1 AND 64),
        valid INTEGER NOT NULL CHECK (valid IN (0, 1)),
        report_json TEXT NOT NULL CHECK (length(report_json) BETWEEN 2 AND 32768),
        report_bytes INTEGER NOT NULL CHECK (report_bytes BETWEEN 2 AND 32768),
        report_digest TEXT NOT NULL CHECK (length(report_digest) = 64),
        created_at_unix INTEGER NOT NULL
    )""",
    """CREATE TABLE skill_drafts (
        draft_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        candidate_id TEXT NOT NULL REFERENCES learning_candidates(candidate_id),
        root_draft_id TEXT NOT NULL,
        parent_draft_id TEXT REFERENCES skill_drafts(draft_id),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        status TEXT NOT NULL,
        skill_id TEXT NOT NULL,
        name TEXT NOT NULL,
        display_version TEXT,
        scope_id TEXT NOT NULL,
        candidate_fingerprint TEXT NOT NULL CHECK (length(candidate_fingerprint) = 64),
        evidence_refs_json TEXT NOT NULL,
        package_ref TEXT NOT NULL,
        tree_digest TEXT NOT NULL CHECK (length(tree_digest) = 64),
        file_count INTEGER NOT NULL CHECK (file_count BETWEEN 0 AND 4096),
        total_bytes INTEGER NOT NULL CHECK (total_bytes BETWEEN 0 AND 16777216),
        validation_id TEXT,
        accepted_version_id TEXT REFERENCES skill_versions(version_id),
        acceptance_command_id TEXT,
        rejection_reason TEXT,
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        UNIQUE (root_draft_id, revision),
        UNIQUE (candidate_id, revision)
    )""",
    """CREATE TABLE skill_usage (
        usage_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        agent_run_id TEXT NOT NULL REFERENCES agent_runs(agent_run_id),
        task_run_id TEXT REFERENCES task_runs(task_run_id),
        selection_id TEXT,
        skill_id TEXT NOT NULL,
        version_id TEXT NOT NULL REFERENCES skill_versions(version_id),
        activation_reason TEXT NOT NULL,
        status TEXT NOT NULL,
        user_correction INTEGER NOT NULL CHECK (user_correction IN (0, 1)),
        input_tokens INTEGER NOT NULL CHECK (input_tokens BETWEEN 0 AND 1000000000),
        output_tokens INTEGER NOT NULL CHECK (output_tokens BETWEEN 0 AND 1000000000),
        duration_ms INTEGER NOT NULL CHECK (duration_ms BETWEEN 0 AND 1000000000),
        tool_call_count INTEGER NOT NULL CHECK (tool_call_count BETWEEN 0 AND 1000000000),
        artifact_refs_json TEXT NOT NULL,
        facts_digest TEXT NOT NULL CHECK (length(facts_digest) = 64),
        created_at_unix INTEGER NOT NULL,
        UNIQUE (agent_run_id, skill_id, version_id, created_at_unix)
    )""",
    """CREATE TABLE skill_versions (
        version_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        skill_id TEXT NOT NULL,
        display_version TEXT,
        tree_digest TEXT NOT NULL,
        file_count INTEGER NOT NULL CHECK (file_count >= 0),
        total_bytes INTEGER NOT NULL CHECK (total_bytes >= 0),
        source_kind TEXT NOT NULL,
        provenance TEXT NOT NULL,
        evidence_refs_json TEXT NOT NULL,
        effective_trust TEXT NOT NULL,
        installed_at_unix INTEGER NOT NULL,
        FOREIGN KEY (scope, scope_id, skill_id)
            REFERENCES skill_definitions (scope, scope_id, skill_id)
    )""",
    """CREATE TABLE task_outcomes (
        outcome_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        task_run_id TEXT NOT NULL REFERENCES task_runs(task_run_id),
        version INTEGER NOT NULL CHECK (version >= 1),
        trigger TEXT NOT NULL,
        task_status TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        payload_bytes INTEGER NOT NULL CHECK (payload_bytes >= 0),
        created_at_unix INTEGER NOT NULL, artifact_refs_json TEXT NOT NULL DEFAULT '[]',
        UNIQUE (task_run_id, version)
    )""",
    """CREATE TABLE task_run_transitions (
        transition_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        task_run_id TEXT NOT NULL REFERENCES task_runs(task_run_id),
        from_status TEXT,
        to_status TEXT NOT NULL,
        reason TEXT NOT NULL,
        turn_id TEXT REFERENCES turns(turn_id),
        command_id TEXT,
        attempt INTEGER NOT NULL CHECK (attempt >= 1),
        created_at_unix INTEGER NOT NULL
    )""",
    """CREATE TABLE task_runs (
        timing_json TEXT,
        task_run_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        workspace_id TEXT NOT NULL,
        status TEXT NOT NULL,
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        attempt INTEGER NOT NULL CHECK (attempt >= 1),
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        accepted_at_unix INTEGER,
        closed_at_unix INTEGER
    , purpose TEXT NOT NULL DEFAULT 'user')""",
    """CREATE TABLE tool_executions (
        mcp_artifact_links_json TEXT NOT NULL DEFAULT '[]',
        tool_execution_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        task_run_id TEXT NOT NULL REFERENCES task_runs(task_run_id),
        turn_id TEXT NOT NULL REFERENCES turns(turn_id),
        agent_run_id TEXT NOT NULL REFERENCES agent_runs(agent_run_id),
        assistant_record_id TEXT REFERENCES conversation_records(record_id),
        call_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL CHECK (ordinal >= 1),
        tool_name TEXT NOT NULL,
        state TEXT NOT NULL,
        disposition TEXT NOT NULL,
        row_version INTEGER NOT NULL CHECK (row_version >= 1),
        retry_of_execution_id TEXT REFERENCES tool_executions(tool_execution_id),
        approval_id TEXT,
        intent_json TEXT NOT NULL,
        intent_hash TEXT NOT NULL CHECK (length(intent_hash) = 64),
        schema_digest TEXT NOT NULL CHECK (length(schema_digest) = 64),
        permission_context_digest TEXT NOT NULL
            CHECK (length(permission_context_digest) = 64),
        result_envelope_json TEXT,
        facts_json TEXT,
        error_code TEXT,
        error_detail TEXT,
        created_at_unix INTEGER NOT NULL,
        executing_at_unix INTEGER,
        handler_completed_at_unix INTEGER,
        closed_at_unix INTEGER, artifact_refs_json TEXT NOT NULL DEFAULT '[]', permission_snapshot_id TEXT
        REFERENCES permission_snapshots(permission_snapshot_id), grant_id TEXT
        REFERENCES capability_grants(grant_id), isolation TEXT, cancel_requested_at_unix INTEGER, cancel_request_reason TEXT,
        UNIQUE (assistant_record_id, ordinal)
    )""",
    """CREATE TABLE turns (
        turn_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        task_run_id TEXT NOT NULL REFERENCES task_runs(task_run_id),
        client_message_id TEXT NOT NULL,
        created_at_unix INTEGER NOT NULL,
        UNIQUE (session_id, client_message_id)
    )""",
    """CREATE TABLE workflow_artifact_bindings (
        workflow_run_id TEXT NOT NULL REFERENCES workflow_runs(workflow_run_id),
        node_run_id TEXT NOT NULL DEFAULT '',
        direction TEXT NOT NULL,
        name TEXT NOT NULL,
        artifact_id TEXT NOT NULL REFERENCES artifacts(artifact_id),
        body_json TEXT NOT NULL CHECK(length(body_json)<=2048),
        PRIMARY KEY(workflow_run_id, node_run_id, direction, name)
    )""",
    """CREATE TABLE workflow_definition_heads (
        workspace_id TEXT NOT NULL,
        workflow_definition_id TEXT NOT NULL,
        workflow_revision_id TEXT NOT NULL,
        body_json TEXT NOT NULL CHECK(length(body_json)<=2048),
        PRIMARY KEY(workspace_id, workflow_definition_id),
        FOREIGN KEY(workspace_id, workflow_definition_id, workflow_revision_id)
          REFERENCES workflow_revisions(workspace_id, workflow_definition_id, workflow_revision_id)
    )""",
    """CREATE TABLE workflow_draft_versions (
        workspace_id TEXT NOT NULL,
        draft_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version>=1),
        command_id TEXT NOT NULL,
        body_json TEXT NOT NULL CHECK(length(body_json)<=524288),
        PRIMARY KEY(workspace_id,draft_id,version),
        FOREIGN KEY(workspace_id,draft_id) REFERENCES workflow_drafts(workspace_id,draft_id)
    )""",
    """CREATE TABLE workflow_drafts (
        draft_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        workflow_definition_id TEXT NOT NULL,
        status TEXT NOT NULL,
        row_version INTEGER NOT NULL CHECK(row_version >= 1),
        body_json TEXT NOT NULL CHECK(length(body_json) <= 524288),
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL
    )""",
    """CREATE TABLE workflow_node_runs (
        agent_run_id TEXT, leaf_session_id TEXT, leaf_task_run_id TEXT,
        node_run_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        workflow_run_id TEXT NOT NULL REFERENCES workflow_runs(workflow_run_id),
        node_id TEXT NOT NULL,
        attempt INTEGER NOT NULL CHECK(attempt=1),
        status TEXT NOT NULL,
        body_json TEXT NOT NULL CHECK(length(body_json)<=16384),
        UNIQUE(workflow_run_id, node_id, attempt)
    )""",
    """CREATE TABLE workflow_node_segments (
        segment_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        workflow_run_id TEXT NOT NULL REFERENCES workflow_runs(workflow_run_id),
        node_run_id TEXT NOT NULL REFERENCES workflow_node_runs(node_run_id),
        ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
        leaf_session_id TEXT REFERENCES sessions(session_id),
        leaf_task_run_id TEXT REFERENCES task_runs(task_run_id),
        agent_run_id TEXT,
        turn_id TEXT,
        status TEXT NOT NULL,
        pause_reason TEXT,
        previous_segment_id TEXT REFERENCES workflow_node_segments(segment_id),
        accepted_command_id TEXT CHECK(accepted_command_id IS NULL OR length(accepted_command_id) <= 128),
        row_version INTEGER NOT NULL CHECK(row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        body_json TEXT NOT NULL CHECK(length(body_json)<=4096),
        UNIQUE(workflow_run_id, node_run_id, ordinal)
    )""",
    """CREATE TABLE workflow_node_steers (
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        workflow_run_id TEXT NOT NULL,
        node_run_id TEXT NOT NULL,
        node_id TEXT,
        graph_revision_id TEXT NOT NULL,
        client_message_id TEXT NOT NULL,
        text TEXT NOT NULL CHECK (length(text) BETWEEN 1 AND 4096),
        status TEXT NOT NULL,
        created_at_unix INTEGER NOT NULL,
        consumed_at_unix INTEGER,
        PRIMARY KEY (session_id, client_message_id)
    )""",
    """CREATE TABLE workflow_pause_points (
        pause_point_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        owner TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        control_generation INTEGER NOT NULL CHECK(control_generation >= 1),
        command_id TEXT NOT NULL CHECK(length(command_id) BETWEEN 1 AND 128),
        reason TEXT NOT NULL,
        lifecycle TEXT NOT NULL,
        node_run_id TEXT,
        segment_id TEXT REFERENCES workflow_node_segments(segment_id),
        requested_at_unix INTEGER NOT NULL,
        suspended_at_unix INTEGER,
        resumed_at_unix INTEGER,
        continuation_segment_id TEXT,
        continuation_command_id TEXT,
        continuation_input TEXT CHECK(continuation_input IS NULL OR length(continuation_input) BETWEEN 1 AND 4096),
        cancel_command_id TEXT CHECK(cancel_command_id IS NULL OR length(cancel_command_id) <= 128),
        cancel_reason TEXT CHECK(cancel_reason IS NULL OR length(cancel_reason) <= 256),
        cancelled_at_unix INTEGER,
        row_version INTEGER NOT NULL CHECK(row_version >= 1),
        created_at_unix INTEGER NOT NULL,
        updated_at_unix INTEGER NOT NULL,
        body_json TEXT NOT NULL CHECK(length(body_json)<=16384),
        UNIQUE(workspace_id, owner, owner_id, control_generation),
        UNIQUE(workspace_id, owner, owner_id, command_id)
    )""",
    """CREATE TABLE workflow_plan_decisions (
        plan_decision_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        command_id TEXT NOT NULL,
        decision TEXT NOT NULL,
        result_id TEXT,
        body_json TEXT NOT NULL CHECK(length(body_json)<=524288),
        UNIQUE(workspace_id, command_id)
    )""",
    """CREATE TABLE workflow_planning_bindings (
        artifact_ids_json TEXT NOT NULL DEFAULT '[]', parent_run_id TEXT NOT NULL DEFAULT '',
        planning_binding_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        current_draft_id TEXT,
        status TEXT NOT NULL,
        row_version INTEGER NOT NULL CHECK(row_version>=1),
        body_json TEXT NOT NULL CHECK(length(body_json)<=524288),
        UNIQUE(workspace_id,session_id,planning_binding_id),
        FOREIGN KEY(workspace_id,current_draft_id)
          REFERENCES workflow_drafts(workspace_id,draft_id)
    )""",
    """CREATE TABLE workflow_planning_events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        body_json TEXT NOT NULL CHECK(length(body_json)<=2048)
    )""",
    """CREATE TABLE workflow_planning_operations (
        planning_operation_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        planning_binding_id TEXT NOT NULL,
        command_id TEXT NOT NULL,
        status TEXT NOT NULL,
        row_version INTEGER NOT NULL CHECK(row_version>=1),
        result_draft_id TEXT,
        result_draft_version INTEGER,
        body_json TEXT NOT NULL CHECK(length(body_json)<=524288),
        UNIQUE(workspace_id,command_id),
        FOREIGN KEY(workspace_id,session_id,planning_binding_id)
          REFERENCES workflow_planning_bindings(workspace_id,session_id,planning_binding_id),
        FOREIGN KEY(workspace_id,result_draft_id,result_draft_version)
          REFERENCES workflow_draft_versions(workspace_id,draft_id,version)
    )""",
    """CREATE TABLE workflow_planning_request_outcomes (
        workspace_id TEXT NOT NULL,
        planning_operation_id TEXT NOT NULL REFERENCES workflow_planning_operations(planning_operation_id),
        layer TEXT NOT NULL,
        attempt INTEGER NOT NULL CHECK(attempt>=1),
        request_sequence INTEGER NOT NULL CHECK(request_sequence>=1),
        outcome TEXT NOT NULL,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        reason TEXT CHECK(reason IS NULL OR length(reason)<=256),
        revision INTEGER NOT NULL CHECK(revision>=1),
        body_json TEXT CHECK(body_json IS NULL OR length(body_json)<=8192),
        PRIMARY KEY(workspace_id,planning_operation_id,layer,attempt,request_sequence,revision)
    )""",
    """CREATE TABLE workflow_planning_requests (
        planning_operation_id TEXT NOT NULL REFERENCES workflow_planning_operations(planning_operation_id),
        attempt INTEGER NOT NULL CHECK(attempt BETWEEN 0 AND 2),
        body_json TEXT NOT NULL CHECK(length(body_json)<=8192),
        PRIMARY KEY(planning_operation_id,attempt)
    )""",
    """CREATE TABLE workflow_publications (
        diagnostics_json TEXT,
        workspace_id TEXT NOT NULL, command_id TEXT NOT NULL, request_hash TEXT NOT NULL,
        workflow_revision_id TEXT NOT NULL REFERENCES workflow_revisions(workflow_revision_id),
        PRIMARY KEY(workspace_id, command_id)
    )""",
    """CREATE TABLE workflow_replan_proposals (
        proposal_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        workflow_run_id TEXT NOT NULL REFERENCES workflow_runs(workflow_run_id),
        row_version INTEGER NOT NULL,
        body_json TEXT NOT NULL CHECK(length(body_json) <= 524288)
    )""",
    """CREATE TABLE workflow_replan_signals (
        signal_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        workflow_run_id TEXT NOT NULL REFERENCES workflow_runs(workflow_run_id),
        node_run_id TEXT NOT NULL UNIQUE REFERENCES workflow_node_runs(node_run_id),
        consumed_by TEXT,
        body_json TEXT NOT NULL CHECK(length(body_json) <= 32768)
    )""",
    """CREATE TABLE workflow_revision_nodes (
        workflow_revision_id TEXT NOT NULL REFERENCES workflow_revisions(workflow_revision_id),
        node_id TEXT NOT NULL,
        agent_definition_version_id TEXT NOT NULL REFERENCES agent_definition_versions(version_id),
        PRIMARY KEY(workflow_revision_id, node_id)
    )""",
    """CREATE TABLE workflow_revision_revocations (
        workflow_revision_id TEXT PRIMARY KEY REFERENCES workflow_revisions(workflow_revision_id),
        body_json TEXT NOT NULL CHECK(length(body_json)<=2048)
    )""",
    """CREATE TABLE workflow_revisions (
        workflow_revision_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        workflow_definition_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision != 0),
        content_hash TEXT NOT NULL CHECK(length(content_hash)=64),
        body_json TEXT NOT NULL CHECK(length(body_json)<=262144),
        UNIQUE(workspace_id, workflow_definition_id, revision),
        UNIQUE(workspace_id, workflow_definition_id, workflow_revision_id)
    )""",
    """CREATE TABLE workflow_run_artifact_imports (
        workflow_run_id TEXT NOT NULL REFERENCES workflow_runs(workflow_run_id),
        source_workflow_run_id TEXT NOT NULL REFERENCES workflow_runs(workflow_run_id),
        source_node_run_id TEXT NOT NULL REFERENCES workflow_node_runs(node_run_id),
        source_node_id TEXT NOT NULL,
        output_slot TEXT NOT NULL,
        artifact_id TEXT NOT NULL REFERENCES artifacts(artifact_id),
        contract_json TEXT NOT NULL CHECK(length(contract_json)<=2048),
        inherited_at_unix INTEGER NOT NULL,
        PRIMARY KEY(workflow_run_id, source_node_id, output_slot)
    )""",
    """CREATE TABLE workflow_run_execution_nodes (
        workflow_run_id TEXT NOT NULL REFERENCES workflow_runs(workflow_run_id),
        node_id TEXT NOT NULL,
        topology_ordinal INTEGER NOT NULL CHECK(topology_ordinal >= 0),
        inclusion_reason TEXT NOT NULL,
        PRIMARY KEY(workflow_run_id, node_id)
    )""",
    """CREATE TABLE workflow_runs (
        origin_session_id TEXT, origin_command_id TEXT,
        workflow_run_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        workflow_revision_id TEXT NOT NULL REFERENCES workflow_revisions(workflow_revision_id),
        root_task_run_id TEXT NOT NULL REFERENCES task_runs(task_run_id),
        status TEXT NOT NULL,
        pause_requested INTEGER NOT NULL DEFAULT 0 CHECK(pause_requested IN (0,1)),
        run_relation TEXT NOT NULL DEFAULT 'initial',
        lineage_budget_root_run_id TEXT NOT NULL REFERENCES workflow_runs(workflow_run_id),
        parent_run_id TEXT REFERENCES workflow_runs(workflow_run_id),
        body_json TEXT NOT NULL CHECK(length(body_json)<=16384)
    )""",
    """CREATE TABLE workflow_task_plan_provenance (
        workspace_id TEXT NOT NULL,
        workflow_revision_id TEXT NOT NULL REFERENCES workflow_revisions(workflow_revision_id),
        planning_binding_id TEXT NOT NULL REFERENCES workflow_planning_bindings(planning_binding_id),
        plan_decision_id TEXT NOT NULL REFERENCES workflow_plan_decisions(plan_decision_id),
        origin TEXT NOT NULL,
        body_json TEXT NOT NULL CHECK(length(body_json)<=524288),
        PRIMARY KEY(workspace_id, workflow_revision_id)
    )""",
    """CREATE INDEX agent_run_model_requests_run
        ON agent_run_model_requests(workspace_id, agent_run_id, attempt_ordinal)""",
    """CREATE INDEX agent_run_skill_contexts_run
        ON agent_run_skill_contexts(agent_run_id)""",
    """CREATE INDEX agent_run_skill_selections_run
        ON agent_run_skill_selections(agent_run_id)""",
    """CREATE UNIQUE INDEX agent_runs_permission_snapshot
        ON agent_runs(permission_snapshot_id)
        WHERE permission_snapshot_id IS NOT NULL""",
    "CREATE INDEX agent_runs_turn ON agent_runs(turn_id)",
    """CREATE INDEX application_events_workspace_cursor
        ON application_events(workspace_id, cursor)""",
    """CREATE INDEX approvals_permission_snapshot
        ON approvals(permission_snapshot_id, grant_id)""",
    """CREATE UNIQUE INDEX artifact_node_output ON artifacts(producer_node_run_id, output_slot)
        WHERE producer_node_run_id IS NOT NULL""",
    """CREATE INDEX artifacts_workspace_scope
        ON artifacts(workspace_id, session_id, task_run_id, state)""",
    """CREATE INDEX capability_grants_workspace_run
        ON capability_grants(workspace_id, agent_run_id, task_run_id, expires_at_unix)""",
    """CREATE INDEX chat_activity_content_scan
        ON chat_activity_content(workspace_id, session_id, activity_id, revision DESC)""",
    "CREATE INDEX chat_interactions_pending ON chat_interactions(workspace_id,session_id,status,position)",
    """CREATE INDEX chat_timeline_broadcast_scan
        ON chat_timeline_entries(workspace_id, root_session_id, broadcast_state, timeline_position)""",
    """CREATE UNIQUE INDEX chat_timeline_item_identity
        ON chat_timeline_entries(workspace_id, root_session_id, item_id)""",
    """CREATE INDEX chat_timeline_session_scan
        ON chat_timeline_entries(workspace_id, root_session_id, timeline_position DESC)""",
    """CREATE UNIQUE INDEX chat_timeline_source_identity
        ON chat_timeline_entries(workspace_id, root_session_id, source_kind, source_id)""",
    """CREATE INDEX chat_timeline_source_scan
        ON chat_timeline_entries(source_kind, source_session_id, source_position)""",
    """CREATE INDEX configuration_activations_workspace_target
        ON configuration_activations(workspace_id, target, path, status, applied_revision)""",
    """CREATE INDEX context_checkpoints_scope
        ON context_checkpoints(workspace_id, session_id, task_run_id, source_end_position)""",
    """CREATE INDEX conversation_records_session
        ON conversation_records(session_id, conversation_position)""",
    """CREATE INDEX learning_candidate_decisions_candidate
        ON learning_candidate_decisions(workspace_id, candidate_id, created_at_unix, decision_id)""",
    """CREATE UNIQUE INDEX learning_candidates_active_fingerprint
        ON learning_candidates(workspace_id, fingerprint)
        WHERE status IN ('proposed', 'promoting')""",
    """CREATE INDEX learning_candidates_workspace_review
        ON learning_candidates(workspace_id, origin_review_id, created_at_unix, candidate_id)""",
    """CREATE INDEX learning_candidates_workspace_status
        ON learning_candidates(workspace_id, status, expires_at_unix, candidate_id)""",
    """CREATE INDEX learning_evidence_workspace_authority
        ON learning_evidence(workspace_id, authority, created_at_unix)""",
    """CREATE INDEX learning_evidence_workspace_source
        ON learning_evidence(workspace_id, source_kind, source_id, created_at_unix)""",
    """CREATE INDEX learning_reviews_lease
        ON learning_reviews(workspace_id, status, lease_expires_at_unix)""",
    """CREATE INDEX learning_reviews_outcome
        ON learning_reviews(workspace_id, task_outcome_id, review_version)""",
    """CREATE INDEX learning_reviews_workspace_status
        ON learning_reviews(workspace_id, status, created_at_unix, review_id)""",
    """CREATE UNIQUE INDEX learning_suppressions_active_identity
        ON learning_suppressions(
            workspace_id, candidate_type, scope,
            COALESCE(semantic_key, ''), COALESCE(fingerprint, '')
        )
        WHERE status = 'active'""",
    """CREATE INDEX learning_suppressions_lookup
        ON learning_suppressions(
            workspace_id, candidate_type, scope, semantic_key, fingerprint, status
        )""",
    """CREATE INDEX mcp_catalog_revisions_server
        ON mcp_catalog_revisions(scope, scope_id, server_id, revision)""",
    """CREATE INDEX mcp_run_launch_snapshots_run
        ON mcp_run_launch_snapshots(workspace_id, agent_run_id, server_id)""",
    """CREATE INDEX mcp_run_tool_snapshots_run
        ON mcp_run_tool_snapshots(workspace_id, agent_run_id, local_name)""",
    """CREATE INDEX mcp_servers_scope_enabled
        ON mcp_servers(scope, scope_id, enabled, server_id)""",
    """CREATE INDEX memory_search_terms_workspace_token
        ON memory_search_terms(workspace_id, token, token_kind, knowledge_revision_id)""",
    """CREATE INDEX memory_selection_items_workspace_revision
        ON memory_selection_items(workspace_id, record_revision_id, selection_id, ordinal)""",
    """CREATE INDEX memory_selections_workspace_created
        ON memory_selections(workspace_id, created_at_unix, selection_id)""",
    """CREATE INDEX permission_snapshots_workspace_run
        ON permission_snapshots(workspace_id, agent_run_id, created_at_unix)""",
    """CREATE INDEX preference_evidence_workspace_job
        ON preference_evidence(workspace_id, job_id, evidence_id)""",
    """CREATE INDEX preference_proposals_inbox
        ON preference_proposals(workspace_id, status, created_at_unix, proposal_id)""",
    """CREATE INDEX preference_proposals_job
        ON preference_proposals(workspace_id, job_id, created_at_unix, proposal_id)""",
    """CREATE INDEX preference_review_jobs_lease
        ON preference_review_jobs(workspace_id, status, lease_expires_at_unix, job_id)""",
    """CREATE INDEX preference_review_jobs_pending
        ON preference_review_jobs(workspace_id, status, created_at_unix, job_id)""",
    """CREATE INDEX preference_write_batches_recovery
        ON preference_write_batches(workspace_id, status, created_at_unix, batch_id)""",
    """CREATE INDEX project_knowledge_heads_workspace_status
        ON project_knowledge_heads(workspace_id, status, category, semantic_key, knowledge_id)""",
    """CREATE INDEX project_knowledge_revisions_history
        ON project_knowledge_revisions(workspace_id, knowledge_id, revision, created_at_unix)""",
    """CREATE INDEX project_knowledge_revisions_source
        ON project_knowledge_revisions(workspace_id, source_candidate_id, source_decision_id)""",
    """CREATE INDEX promotion_operations_workspace_state
        ON promotion_operations(workspace_id, state, updated_at_unix, operation_id)""",
    """CREATE UNIQUE INDEX recovery_reports_open_session
        ON recovery_reports(session_id) WHERE status = 'open'""",
    """CREATE INDEX recovery_reports_workspace
        ON recovery_reports(workspace_id, session_id)""",
    """CREATE INDEX runtime_control_queue_pending
        ON runtime_control_queue(workspace_id, session_id, status, kind, position)""",
    """CREATE INDEX sessions_workspace_lifecycle
        ON sessions(workspace_id, lifecycle)""",
    """CREATE INDEX skill_catalog_operations_identity
        ON skill_catalog_operations(scope, scope_id, skill_id)""",
    """CREATE INDEX skill_draft_validations_draft
        ON skill_draft_validations(draft_id, revision, created_at_unix, validation_id)""",
    """CREATE INDEX skill_drafts_candidate
        ON skill_drafts(workspace_id, candidate_id, revision)""",
    """CREATE INDEX skill_drafts_workspace_status
        ON skill_drafts(workspace_id, status, updated_at_unix, draft_id)""",
    """CREATE INDEX skill_usage_run
        ON skill_usage(workspace_id, agent_run_id, usage_id)""",
    """CREATE INDEX skill_usage_workspace_skill
        ON skill_usage(workspace_id, skill_id, version_id, created_at_unix, usage_id)""",
    "CREATE INDEX skill_versions_identity ON skill_versions(scope, scope_id, skill_id)",
    """CREATE INDEX task_outcomes_workspace_task
        ON task_outcomes(workspace_id, task_run_id, version)""",
    """CREATE INDEX task_run_transitions_task
        ON task_run_transitions(workspace_id, task_run_id, created_at_unix, transition_id)""",
    "CREATE INDEX task_runs_session ON task_runs(session_id)",
    """CREATE INDEX task_runs_workspace_status
        ON task_runs(workspace_id, status)""",
    """CREATE INDEX tool_executions_call
        ON tool_executions(agent_run_id, call_id)""",
    """CREATE INDEX tool_executions_permission_snapshot
        ON tool_executions(workspace_id, permission_snapshot_id, grant_id)""",
    """CREATE INDEX tool_executions_session
        ON tool_executions(workspace_id, session_id)""",
    """CREATE INDEX tool_executions_turn_ordinal
        ON tool_executions(turn_id, ordinal)""",
    "CREATE INDEX turns_session ON turns(session_id)",
    """CREATE UNIQUE INDEX workflow_active_root ON workflow_runs(root_task_run_id)
        WHERE status IN ('queued','running','blocked','draining','paused')""",
    PLANNING_SCOPE_INDEX,
    "CREATE UNIQUE INDEX workflow_draft_owner ON workflow_drafts(workspace_id,draft_id)",
    """CREATE INDEX workflow_drafts_workspace_updated
        ON workflow_drafts(workspace_id, updated_at_unix, draft_id)""",
    """CREATE INDEX workflow_node_segments_node
        ON workflow_node_segments(node_run_id, ordinal)""",
    """CREATE UNIQUE INDEX workflow_node_segments_single_active
        ON workflow_node_segments(node_run_id) WHERE status = 'active'""",
    """CREATE INDEX workflow_node_steers_pending
        ON workflow_node_steers(workspace_id, session_id, status, created_at_unix)""",
    """CREATE INDEX workflow_pause_points_owner
        ON workflow_pause_points(workspace_id, owner, owner_id, requested_at_unix)""",
    """CREATE INDEX workflow_planning_outcomes_operation
        ON workflow_planning_request_outcomes(workspace_id,planning_operation_id,layer,request_sequence)""",
    """CREATE INDEX workflow_replan_history
        ON workflow_replan_proposals(workspace_id, workflow_run_id)""",
    """CREATE INDEX workflow_replan_pending
        ON workflow_replan_signals(workspace_id, workflow_run_id, consumed_by)""",
    """CREATE TABLE command_receipts (
            receipt_kind TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            session_id TEXT,
            receipt_key TEXT NOT NULL,
            command_id TEXT,
            client_message_id TEXT,
            request_digest TEXT,
            payload_json TEXT NOT NULL,
            revision INTEGER,
            created_at_unix INTEGER,
            updated_at_unix INTEGER,
            PRIMARY KEY (receipt_kind, receipt_key)
        )""",
    "CREATE INDEX command_receipts_workspace_time ON command_receipts(workspace_id, created_at_unix, receipt_kind, receipt_key)",
    "CREATE INDEX command_receipts_command ON command_receipts(workspace_id, command_id, receipt_kind)",
    "CREATE INDEX command_receipts_session_scope ON command_receipts(receipt_kind, workspace_id, session_id)",
    "CREATE INDEX workflow_planning_operations_session ON workflow_planning_operations(workspace_id, session_id)",
    "CREATE INDEX workflow_plan_decisions_session ON workflow_plan_decisions(workspace_id, session_id)",
    "CREATE INDEX workflow_planning_events_session ON workflow_planning_events(workspace_id, session_id, sequence)",
    WORKFLOW_ORIGIN_INDEX,
    *WORKFLOW_V56_INDEXES,
    *CHANGE_SCHEMA,
)
