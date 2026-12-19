BEGIN TRANSACTION;
CREATE TABLE deploy_attempts (
    orchestrator_attempt_id TEXT PRIMARY KEY,
    deploy_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    target_head TEXT NOT NULL,
    source TEXT NOT NULL,
    execution_mode TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    probe_id TEXT,
    connection_generation TEXT NOT NULL,
    proposal_fingerprint TEXT,
    source_orchestrator_attempt_id TEXT,
    journal_attempt_id TEXT,
    manifest_identity TEXT,
    manifest_digest TEXT,
    journal_target_head TEXT,
    journal_completed_at TEXT,
    original_previous_head TEXT,
    result_status TEXT,
    result_error TEXT,
    duration_ms INTEGER,
    settled_local_head TEXT,
    settled_remote_head TEXT,
    settled_at TEXT,
    outcome TEXT NOT NULL DEFAULT 'active',
    terminal_kind TEXT,
    terminal_stage TEXT,
    terminal_reason TEXT,
    terminal_error TEXT,
    commits_json TEXT NOT NULL,
    affected_services_json TEXT NOT NULL,
    diff_stat TEXT,
    detected_at TEXT NOT NULL,
    started_at TEXT NOT NULL,
    expected_budget_sec INTEGER,
    deadline_at TEXT NOT NULL,
    completed_at TEXT
, sm_evidence TEXT, attempt_seq INTEGER, execution_started_at TEXT, late_evidence TEXT, node_protocol INTEGER, deadline_kind TEXT, closure TEXT, progress_stage TEXT, failed_stage TEXT, recovery_seen INTEGER);
CREATE TABLE deploy_events (
    deploy_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    commits_json TEXT NOT NULL,
    affected_services_json TEXT NOT NULL,
    diff_stat TEXT,
    detected_at TEXT NOT NULL,
    approved_by TEXT,
    reject_reason TEXT,
    error TEXT,
    duration_ms INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    is_self_update INTEGER NOT NULL DEFAULT 0
, target_head TEXT, deployment_kind TEXT NOT NULL DEFAULT 'legacy', expected_manifest_identity TEXT, expected_manifest_digest TEXT, postponed_until TEXT, sm_status TEXT, sm_lock TEXT, sm_tag TEXT, applied_after_close_at TEXT, applied_after_close_attempt_id TEXT, sm_belief TEXT, apply_policy TEXT);
CREATE TABLE deploy_plan_probes (
    probe_id TEXT PRIMARY KEY,
    connection_generation TEXT NOT NULL,
    deploy_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    target_head TEXT NOT NULL,
    requested_orchestrator_attempt_id TEXT,
    source_orchestrator_attempt_id TEXT,
    retry_lineage_json TEXT NOT NULL DEFAULT '[]',
    expected_manifest_identity TEXT,
    expected_manifest_digest TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    mode TEXT,
    proposal_fingerprint TEXT,
    proposal_json TEXT,
    terminal_kind TEXT,
    terminal_stage TEXT,
    terminal_reason TEXT,
    terminal_error TEXT,
    created_at TEXT NOT NULL,
    deadline_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE TABLE deploy_retry_requirements (
    deploy_id TEXT PRIMARY KEY,
    source_orchestrator_attempt_id TEXT,
    last_failed_orchestrator_attempt_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    inspection_required INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE deploy_retry_source_attempts (
    deploy_id TEXT NOT NULL,
    lineage_orchestrator_attempt_id TEXT NOT NULL,
    added_at TEXT NOT NULL,
    PRIMARY KEY (deploy_id, lineage_orchestrator_attempt_id)
);
CREATE TABLE inspection_notices (
    notice_id TEXT PRIMARY KEY,
    deploy_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    repo TEXT,
    branch TEXT,
    target_head TEXT,
    sm_status TEXT,
    event TEXT NOT NULL,
    failure_kind TEXT,
    attempt_id TEXT,
    reason TEXT,
    error TEXT,
    failed_at TEXT,
    prior_notice_count INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'unsent',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    next_attempt_at TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT
);
CREATE TABLE node_deploy_attempts (
    node_attempt_id TEXT PRIMARY KEY,
    journal_attempt_id TEXT,
    deploy_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    target_head TEXT NOT NULL,
    trigger TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'active',
    started_local_head TEXT NOT NULL,
    terminal_local_head TEXT,
    error TEXT,
    duration_ms INTEGER,
    started_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE TABLE nodes (
    node_id TEXT PRIMARY KEY,
    hostname TEXT NOT NULL,
    os TEXT NOT NULL,
    arch TEXT NOT NULL,
    haniel_version TEXT NOT NULL,
    connected INTEGER NOT NULL DEFAULT 1,
    connection_generation TEXT,
    connection_token TEXT,
    last_seen TEXT NOT NULL,
    created_at TEXT NOT NULL
, deploy_protocol INTEGER);
CREATE INDEX deploy_events_by_branch_status
ON deploy_events(node_id, repo, branch, status);
CREATE INDEX deploy_events_by_status
ON deploy_events(status);
CREATE INDEX deploy_attempts_by_deploy_outcome
ON deploy_attempts(deploy_id, outcome);
CREATE UNIQUE INDEX one_active_attempt_per_deploy
ON deploy_attempts(deploy_id) WHERE outcome = 'active';
CREATE UNIQUE INDEX one_active_attempt_per_branch
ON deploy_attempts(node_id, repo, branch) WHERE outcome = 'active';
CREATE INDEX node_deploy_attempts_by_deploy
ON node_deploy_attempts(deploy_id, completed_at);
CREATE INDEX idx_inspection_notices_due
    ON inspection_notices(state, next_attempt_at);
CREATE INDEX idx_inspection_notices_deploy
    ON inspection_notices(deploy_id, created_at);
COMMIT;
