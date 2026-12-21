import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

_MIGRATION_1 = """
CREATE TABLE IF NOT EXISTS operations (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operation_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS operation_events_operation_id
ON operation_events(operation_id, id);

CREATE TRIGGER IF NOT EXISTS operation_events_no_update
BEFORE UPDATE ON operation_events
BEGIN
    SELECT RAISE(ABORT, 'operation events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS operation_events_no_delete
BEFORE DELETE ON operation_events
BEGIN
    SELECT RAISE(ABORT, 'operation events are append-only');
END;
"""

_MIGRATION_2 = """
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    approved INTEGER NOT NULL,
    is_current INTEGER NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS plans_operation_id
ON plans(operation_id, created_at, id);

CREATE UNIQUE INDEX IF NOT EXISTS plans_single_current
ON plans(operation_id) WHERE is_current = 1;

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    task_id TEXT,
    risk_class TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE INDEX IF NOT EXISTS approvals_operation_id
ON approvals(operation_id, status, id);

CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    requirement TEXT,
    task_id TEXT,
    gate_id TEXT,
    finding_id TEXT,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    path TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS artifacts_operation_id
ON artifacts(operation_id, id);

CREATE INDEX IF NOT EXISTS artifacts_task_requirement
ON artifacts(operation_id, task_id, requirement);

CREATE INDEX IF NOT EXISTS artifacts_gate_requirement
ON artifacts(operation_id, gate_id, requirement);

CREATE INDEX IF NOT EXISTS artifacts_finding_id
ON artifacts(finding_id);

CREATE TRIGGER IF NOT EXISTS artifacts_no_update
BEFORE UPDATE ON artifacts
BEGIN
    SELECT RAISE(ABORT, 'artifacts are immutable');
END;

CREATE TRIGGER IF NOT EXISTS artifacts_no_delete
BEFORE DELETE ON artifacts
BEGIN
    SELECT RAISE(ABORT, 'artifacts are immutable');
END;

CREATE TABLE IF NOT EXISTS findings (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    severity TEXT NOT NULL,
    status TEXT NOT NULL,
    duplicate_of TEXT,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS findings_operation_id
ON findings(operation_id, status, id);
"""

_MIGRATION_3 = """
CREATE TABLE IF NOT EXISTS operation_snapshots (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS operation_snapshots_operation_id
ON operation_snapshots(operation_id, created_at, id);

CREATE TRIGGER IF NOT EXISTS operation_snapshots_no_update
BEFORE UPDATE ON operation_snapshots
BEGIN
    SELECT RAISE(ABORT, 'operation snapshots are immutable');
END;

CREATE TRIGGER IF NOT EXISTS operation_snapshots_no_delete
BEFORE DELETE ON operation_snapshots
BEGIN
    SELECT RAISE(ABORT, 'operation snapshots are immutable');
END;

CREATE TABLE IF NOT EXISTS recovery_actions (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    task_id TEXT,
    action_type TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS recovery_actions_operation_id
ON recovery_actions(operation_id, id);

CREATE INDEX IF NOT EXISTS recovery_actions_operation_status
ON recovery_actions(operation_id, status, id);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_MIGRATION_4 = """
CREATE TABLE IF NOT EXISTS tool_runs (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    task_id TEXT,
    tool_id TEXT NOT NULL,
    tool_version INTEGER NOT NULL,
    status TEXT NOT NULL,
    recovery_action_id TEXT,
    approval_id TEXT,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS tool_runs_operation_id
ON tool_runs(operation_id, created_at, id);

CREATE INDEX IF NOT EXISTS tool_runs_operation_status
ON tool_runs(operation_id, status, id);

CREATE INDEX IF NOT EXISTS tool_runs_tool
ON tool_runs(tool_id, tool_version);

CREATE INDEX IF NOT EXISTS tool_runs_recovery_action
ON tool_runs(recovery_action_id);
"""

_MIGRATION_5 = """
CREATE TABLE IF NOT EXISTS secret_entries (
    id TEXT PRIMARY KEY,
    operation_id TEXT,
    name TEXT NOT NULL,
    ciphertext BLOB NOT NULL,
    nonce BLOB NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    UNIQUE(operation_id, name)
);

CREATE INDEX IF NOT EXISTS secret_entries_operation_id
ON secret_entries(operation_id, name);
"""

_MIGRATION_6 = """
CREATE TABLE IF NOT EXISTS mcp_servers (
    id TEXT PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    transport TEXT NOT NULL,
    command TEXT,
    url TEXT,
    trust_level TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL
);
"""

_MIGRATION_7 = """
CREATE TABLE IF NOT EXISTS model_endpoints (
    id TEXT PRIMARY KEY,
    api_family TEXT NOT NULL,
    base_url TEXT NOT NULL,
    secret_name TEXT,
    display_name TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL
);
"""

_MIGRATION_8 = """
CREATE TABLE IF NOT EXISTS agent_runs (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL,
    parent_run_id TEXT,
    depth INTEGER NOT NULL,
    status TEXT NOT NULL,
    model_route TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS agent_runs_operation_id
ON agent_runs(operation_id, created_at, id);
"""

_MIGRATION_9 = """
CREATE TABLE IF NOT EXISTS program_rules (
    operation_id TEXT PRIMARY KEY REFERENCES operations(id) ON DELETE CASCADE,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS asset_ledger_entries (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(operation_id, kind, value)
);

CREATE TRIGGER IF NOT EXISTS asset_ledger_entries_no_update
BEFORE UPDATE ON asset_ledger_entries
BEGIN
    SELECT RAISE(ABORT, 'asset ledger entries are immutable');
END;

CREATE TRIGGER IF NOT EXISTS asset_ledger_entries_no_delete
BEFORE DELETE ON asset_ledger_entries
BEGIN
    SELECT RAISE(ABORT, 'asset ledger entries are immutable');
END;

CREATE TABLE IF NOT EXISTS asset_retirements (
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    retired_at TEXT NOT NULL,
    PRIMARY KEY (operation_id, kind, value)
);

CREATE TRIGGER IF NOT EXISTS asset_retirements_no_update
BEFORE UPDATE ON asset_retirements
BEGIN
    SELECT RAISE(ABORT, 'asset retirements are immutable');
END;

CREATE TRIGGER IF NOT EXISTS asset_retirements_no_delete
BEFORE DELETE ON asset_retirements
BEGIN
    SELECT RAISE(ABORT, 'asset retirements are immutable');
END;

CREATE TABLE IF NOT EXISTS finding_fingerprints (
    finding_id TEXT PRIMARY KEY REFERENCES findings(id) ON DELETE CASCADE,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    asset TEXT NOT NULL,
    category TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS finding_fingerprints_lookup
ON finding_fingerprints(operation_id, fingerprint);

CREATE TRIGGER IF NOT EXISTS finding_fingerprints_no_update
BEFORE UPDATE ON finding_fingerprints
BEGIN
    SELECT RAISE(ABORT, 'finding fingerprints are immutable');
END;

CREATE TRIGGER IF NOT EXISTS finding_fingerprints_no_delete
BEFORE DELETE ON finding_fingerprints
BEGIN
    SELECT RAISE(ABORT, 'finding fingerprints are immutable');
END;

CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    format TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    path TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS reports_no_update
BEFORE UPDATE ON reports
BEGIN
    SELECT RAISE(ABORT, 'reports are immutable');
END;

CREATE TRIGGER IF NOT EXISTS reports_no_delete
BEFORE DELETE ON reports
BEGIN
    SELECT RAISE(ABORT, 'reports are immutable');
END;
"""

_MIGRATION_10 = """
CREATE TABLE IF NOT EXISTS ctf_challenges (
    operation_id TEXT PRIMARY KEY REFERENCES operations(id) ON DELETE CASCADE,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hypotheses (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS hypotheses_operation
ON hypotheses(operation_id, status);

CREATE TABLE IF NOT EXISTS flag_ledger (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(operation_id, name)
);

CREATE TRIGGER IF NOT EXISTS flag_ledger_no_update
BEFORE UPDATE ON flag_ledger
BEGIN
    SELECT RAISE(ABORT, 'flag ledger entries are immutable');
END;

CREATE TRIGGER IF NOT EXISTS flag_ledger_no_delete
BEFORE DELETE ON flag_ledger
BEGIN
    SELECT RAISE(ABORT, 'flag ledger entries are immutable');
END;

CREATE TABLE IF NOT EXISTS ctf_writeups (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    format TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    path TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS ctf_writeups_no_update
BEFORE UPDATE ON ctf_writeups
BEGIN
    SELECT RAISE(ABORT, 'ctf writeups are immutable');
END;

CREATE TRIGGER IF NOT EXISTS ctf_writeups_no_delete
BEFORE DELETE ON ctf_writeups
BEGIN
    SELECT RAISE(ABORT, 'ctf writeups are immutable');
END;
"""

_MIGRATION_11 = """
CREATE TABLE IF NOT EXISTS red_team_roe (
    operation_id TEXT PRIMARY KEY REFERENCES operations(id) ON DELETE CASCADE,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attack_steps (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS attack_steps_operation
ON attack_steps(operation_id, status);

CREATE TABLE IF NOT EXISTS checkpoints (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS debriefs (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    format TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    path TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS debriefs_no_update
BEFORE UPDATE ON debriefs
BEGIN
    SELECT RAISE(ABORT, 'debriefs are immutable');
END;

CREATE TRIGGER IF NOT EXISTS debriefs_no_delete
BEFORE DELETE ON debriefs
BEGIN
    SELECT RAISE(ABORT, 'debriefs are immutable');
END;
"""

_MIGRATION_12 = """
CREATE TABLE IF NOT EXISTS plan_scenarios (
    operation_id TEXT PRIMARY KEY REFERENCES operations(id) ON DELETE CASCADE,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS test_cases (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS test_cases_operation
ON test_cases(operation_id, status);

CREATE TABLE IF NOT EXISTS runbooks (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    format TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    path TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS runbooks_no_update
BEFORE UPDATE ON runbooks
BEGIN
    SELECT RAISE(ABORT, 'runbooks are immutable');
END;

CREATE TRIGGER IF NOT EXISTS runbooks_no_delete
BEFORE DELETE ON runbooks
BEGIN
    SELECT RAISE(ABORT, 'runbooks are immutable');
END;
"""

_MIGRATION_13 = """
CREATE TABLE IF NOT EXISTS swarm_runs (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    workers INTEGER NOT NULL,
    task_ids TEXT NOT NULL,
    model_route TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS swarm_runs_operation_id
ON swarm_runs(operation_id, created_at, id);

ALTER TABLE agent_runs ADD COLUMN swarm_id TEXT;

ALTER TABLE agent_runs ADD COLUMN specialization TEXT NOT NULL DEFAULT 'general';

CREATE INDEX IF NOT EXISTS agent_runs_swarm_id
ON agent_runs(swarm_id);
"""

_MIGRATION_14 = """
CREATE TABLE IF NOT EXISTS campaign_memory (
    id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags TEXT NOT NULL,
    retention_days INTEGER,
    version INTEGER NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS campaign_memory_workspace
ON campaign_memory(workspace, updated_at, id);

CREATE TABLE IF NOT EXISTS custom_playbooks (
    name TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    data TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS custom_playbooks_no_update
BEFORE UPDATE ON custom_playbooks
BEGIN
    SELECT RAISE(ABORT, 'custom playbooks are immutable');
END;

CREATE TRIGGER IF NOT EXISTS custom_playbooks_no_delete
BEFORE DELETE ON custom_playbooks
BEGIN
    SELECT RAISE(ABORT, 'custom playbooks are immutable');
END;

CREATE TABLE IF NOT EXISTS skills (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    body TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    trusted INTEGER NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(name, version)
);

CREATE TRIGGER IF NOT EXISTS skills_no_update
BEFORE UPDATE ON skills
BEGIN
    SELECT RAISE(ABORT, 'skills are immutable');
END;

CREATE TRIGGER IF NOT EXISTS skills_no_delete
BEFORE DELETE ON skills
BEGIN
    SELECT RAISE(ABORT, 'skills are immutable');
END;

ALTER TABLE agent_runs ADD COLUMN workspace TEXT;

ALTER TABLE agent_runs ADD COLUMN skills TEXT NOT NULL DEFAULT '[]';
"""

_MIGRATION_15 = """
CREATE TABLE IF NOT EXISTS custom_models (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    context_limit INTEGER NOT NULL,
    max_output_tokens INTEGER NOT NULL,
    capabilities TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS custom_models_provider_id
ON custom_models(provider_id, id);
"""

_MIGRATION_16 = """
ALTER TABLE model_endpoints ADD COLUMN verify_tls INTEGER NOT NULL DEFAULT 1;
"""

_MIGRATION_17 = """
CREATE TABLE IF NOT EXISTS goals (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS goals_operation_state
ON goals(operation_id, state, created_at);
"""

_MIGRATION_18 = """
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    truncated INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS chat_messages_operation_id
ON chat_messages(operation_id, id);
"""

_MIGRATION_19 = """
CREATE TABLE IF NOT EXISTS exploration_nodes (
    id             TEXT PRIMARY KEY,
    operation_id   TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    task_id        TEXT NOT NULL,
    kind           TEXT NOT NULL,
    state          TEXT NOT NULL,
    payload        TEXT NOT NULL DEFAULT '{}',
    priority       INTEGER NOT NULL DEFAULT 0,
    blocked_reason TEXT,
    delete_reason  TEXT,
    created_by     TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    completed_at   TEXT
);

CREATE INDEX IF NOT EXISTS exploration_nodes_task
ON exploration_nodes(task_id, kind, state);

CREATE INDEX IF NOT EXISTS exploration_nodes_operation
ON exploration_nodes(operation_id, created_at);

CREATE TABLE IF NOT EXISTS exploration_edges (
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    src_id       TEXT NOT NULL REFERENCES exploration_nodes(id) ON DELETE CASCADE,
    dst_id       TEXT NOT NULL REFERENCES exploration_nodes(id) ON DELETE CASCADE,
    rel          TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (operation_id, src_id, rel, dst_id),
    CHECK (src_id <> dst_id)
);

CREATE INDEX IF NOT EXISTS exploration_edges_src ON exploration_edges(src_id, rel);
CREATE INDEX IF NOT EXISTS exploration_edges_dst ON exploration_edges(dst_id, rel);
"""

_MIGRATION_20 = """
CREATE TABLE IF NOT EXISTS lessons (
    id         TEXT PRIMARY KEY,
    workspace  TEXT NOT NULL,
    kind       TEXT NOT NULL,
    cue        TEXT NOT NULL,
    action     TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'candidate',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS lessons_identity ON lessons(workspace, kind, cue);

CREATE TABLE IF NOT EXISTS lesson_evidence (
    lesson_id   TEXT NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
    source_kind TEXT NOT NULL,
    source_id   TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (lesson_id, source_kind, source_id)
);
"""

_MIGRATION_21 = """
CREATE TABLE IF NOT EXISTS task_constraints (
    id           TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    task_id      TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('allow', 'deny')),
    text         TEXT NOT NULL,
    created_by   TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS task_constraints_task ON task_constraints(task_id, kind);
"""

_MIGRATION_22 = """
CREATE TABLE IF NOT EXISTS skill_gaps (
    skill        TEXT NOT NULL,
    workspace    TEXT NOT NULL,
    misses       INTEGER NOT NULL DEFAULT 0,
    last_seen    TEXT NOT NULL,
    PRIMARY KEY (skill, workspace)
);
"""

_MIGRATION_23 = """
CREATE TABLE IF NOT EXISTS traffic_pairs (
    id           TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    method       TEXT NOT NULL,
    url          TEXT NOT NULL,
    status       INTEGER NOT NULL,
    request_body TEXT NOT NULL,
    response_body TEXT NOT NULL,
    truncated    INTEGER NOT NULL DEFAULT 0,
    sha256       TEXT NOT NULL,
    created_by   TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS traffic_pairs_operation
ON traffic_pairs(operation_id, created_at);

CREATE TABLE IF NOT EXISTS finding_traffic (
    finding_id TEXT NOT NULL REFERENCES findings(id) ON DELETE CASCADE,
    traffic_id TEXT NOT NULL REFERENCES traffic_pairs(id) ON DELETE CASCADE,
    role       TEXT NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (finding_id, traffic_id)
);
"""

_MIGRATION_24 = """
CREATE TABLE IF NOT EXISTS finding_retests (
    id           TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    finding_id   TEXT NOT NULL REFERENCES findings(id) ON DELETE CASCADE,
    verdict      TEXT,
    summary      TEXT NOT NULL DEFAULT '',
    evidence     TEXT NOT NULL DEFAULT '',
    control      TEXT NOT NULL DEFAULT '',
    created_by   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    finished_at  TEXT
);

CREATE INDEX IF NOT EXISTS finding_retests_finding
ON finding_retests(finding_id, created_at);
"""

_MIGRATION_25 = """
ALTER TABLE finding_retests ADD COLUMN control_pair TEXT NOT NULL DEFAULT '';
"""

_MIGRATION_26 = """
CREATE TABLE IF NOT EXISTS access_sessions (
    id                TEXT PRIMARY KEY,
    subject           TEXT NOT NULL,
    email             TEXT NOT NULL DEFAULT '',
    display           TEXT NOT NULL DEFAULT '',
    role              TEXT NOT NULL,
    issuer            TEXT NOT NULL DEFAULT '',
    access_expires_at TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    ended_at          TEXT
);

CREATE TABLE IF NOT EXISTS role_mappings (
    claim_value TEXT PRIMARY KEY,
    role        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
"""

_MIGRATION_27 = """
CREATE TABLE IF NOT EXISTS operation_members (
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    subject      TEXT NOT NULL,
    label        TEXT NOT NULL DEFAULT '',
    level        TEXT NOT NULL DEFAULT 'member',
    added_by     TEXT NOT NULL DEFAULT '',
    added_at     TEXT NOT NULL,
    PRIMARY KEY (operation_id, subject)
);

CREATE TABLE IF NOT EXISTS operation_notes (
    id           TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    target_kind  TEXT NOT NULL,
    target_id    TEXT NOT NULL,
    body         TEXT NOT NULL,
    author       TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS operation_notes_target
ON operation_notes(operation_id, target_kind, target_id);
"""

_MIGRATION_28 = """
CREATE TABLE IF NOT EXISTS operation_role_policies (
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    path         TEXT NOT NULL,
    role         TEXT NOT NULL,
    PRIMARY KEY (operation_id, path)
);
"""

_MIGRATION_29 = """
CREATE TABLE IF NOT EXISTS agent_questions (
    id           TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    run_id       TEXT NOT NULL,
    call_id      TEXT NOT NULL,
    payload      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',
    answer       TEXT NOT NULL DEFAULT '',
    asked_at     TEXT NOT NULL,
    answered_at  TEXT NOT NULL DEFAULT '',
    answered_by  TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS agent_questions_by_operation
    ON agent_questions (operation_id, status, asked_at);
"""

_MIGRATION_30 = """
CREATE TABLE IF NOT EXISTS plugins (
    name        TEXT PRIMARY KEY,
    version     TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    author      TEXT NOT NULL DEFAULT '',
    installed_at TEXT NOT NULL,
    installed_by TEXT NOT NULL DEFAULT 'operator'
);

CREATE TABLE IF NOT EXISTS plugin_files (
    plugin_name TEXT NOT NULL REFERENCES plugins(name) ON DELETE CASCADE,
    path        TEXT NOT NULL,
    kind        TEXT NOT NULL,
    sha256      TEXT NOT NULL,
    PRIMARY KEY (plugin_name, path)
);

CREATE TABLE IF NOT EXISTS plugin_assets (
    plugin_name TEXT NOT NULL REFERENCES plugins(name) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    ident       TEXT NOT NULL,
    PRIMARY KEY (plugin_name, kind, ident)
);
"""

_MIGRATION_31 = """
-- custom playbooks stay immutable in content, but a plugin removal has to be
-- able to drop the row it installed
DROP TRIGGER IF EXISTS custom_playbooks_no_delete;
"""


_MIGRATION_32 = """
-- per-step resume points for an interrupted agent run
CREATE TABLE IF NOT EXISTS run_checkpoints (
    run_id      TEXT PRIMARY KEY REFERENCES agent_runs(id) ON DELETE CASCADE,
    operation_id TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    steps       TEXT NOT NULL,
    next_index  INTEGER NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS run_checkpoints_operation
ON run_checkpoints(operation_id);
"""

_MIGRATION_33 = """
-- agent-distilled procedural skills; mutable (status + fitness evolve), unlike
-- the operator `skills` table, so no immutability triggers here.
CREATE TABLE IF NOT EXISTS learned_skills (
    id                    TEXT PRIMARY KEY,
    workspace             TEXT NOT NULL,
    kind                  TEXT NOT NULL,
    title                 TEXT NOT NULL,
    cue                   TEXT NOT NULL,
    body                  TEXT NOT NULL,
    status                TEXT NOT NULL DEFAULT 'shadow',
    reuses                INTEGER NOT NULL DEFAULT 0,
    findings_after_reuse  INTEGER NOT NULL DEFAULT 0,
    median_invalid_actions REAL NOT NULL DEFAULT 0.0,
    source_operation_id   TEXT NOT NULL,
    source_run_id         TEXT,
    evidence              TEXT NOT NULL DEFAULT '[]',
    sha256                TEXT NOT NULL,
    created_by            TEXT NOT NULL,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS learned_skills_workspace
ON learned_skills(workspace, status, id);

CREATE UNIQUE INDEX IF NOT EXISTS learned_skills_identity
ON learned_skills(workspace, sha256);
"""

_MIGRATION_34 = """
CREATE TABLE IF NOT EXISTS skill_nodes (
    id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    status TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS skill_nodes_workspace
ON skill_nodes(workspace, status, id);

CREATE TABLE IF NOT EXISTS skill_edges (
    id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    source_id TEXT NOT NULL REFERENCES skill_nodes(id) ON DELETE CASCADE,
    target_id TEXT NOT NULL REFERENCES skill_nodes(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    weight REAL NOT NULL CHECK(weight >= 0 AND weight <= 1),
    success_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    last_used_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(workspace, source_id, target_id, kind)
);

CREATE INDEX IF NOT EXISTS skill_edges_workspace
ON skill_edges(workspace, source_id, target_id, kind);

CREATE TABLE IF NOT EXISTS skill_outcomes (
    id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    run_id TEXT NOT NULL,
    skill_id TEXT NOT NULL REFERENCES skill_nodes(id) ON DELETE CASCADE,
    success INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(workspace, run_id, skill_id)
);

CREATE INDEX IF NOT EXISTS skill_outcomes_workspace
ON skill_outcomes(workspace, run_id, skill_id);
"""

_MIGRATION_35 = """
UPDATE custom_models
SET context_limit = 1000000
WHERE context_limit = 32768 AND provider_id != 'ollama';
"""

_MIGRATION_36 = """
ALTER TABLE traffic_pairs ADD COLUMN source_run_id TEXT;
ALTER TABLE finding_retests ADD COLUMN verification_refs TEXT NOT NULL DEFAULT '[]';
ALTER TABLE finding_retests ADD COLUMN control_refs TEXT NOT NULL DEFAULT '[]';
ALTER TABLE finding_retests ADD COLUMN cleanup_refs TEXT NOT NULL DEFAULT '[]';
ALTER TABLE finding_retests ADD COLUMN proof_status TEXT NOT NULL DEFAULT 'legacy_unverified';
ALTER TABLE finding_retests ADD COLUMN override_reason TEXT NOT NULL DEFAULT '';
"""


_MIGRATION_37 = """
CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    task_id TEXT,
    intent_id TEXT,
    run_id TEXT NOT NULL REFERENCES tool_runs(id),
    tool_id TEXT NOT NULL,
    tool_version INTEGER NOT NULL,
    asset_refs TEXT NOT NULL,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    confidence REAL NOT NULL CHECK(confidence >= 0 AND confidence <= 1),
    raw_artifact_id TEXT REFERENCES artifacts(id),
    artifact_ids TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    duplicate_of TEXT REFERENCES observations(id),
    created_at TEXT NOT NULL,
    parser_version TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS observations_operation_created
ON observations(operation_id, created_at, id);

CREATE INDEX IF NOT EXISTS observations_operation_fingerprint
ON observations(operation_id, fingerprint);

CREATE INDEX IF NOT EXISTS observations_task_intent
ON observations(task_id, intent_id);

CREATE TRIGGER IF NOT EXISTS observations_no_update
BEFORE UPDATE ON observations
BEGIN
    SELECT RAISE(ABORT, 'observations are append-only');
END;

CREATE TRIGGER IF NOT EXISTS observations_no_delete
BEFORE DELETE ON observations
BEGIN
    SELECT RAISE(ABORT, 'observations are append-only');
END;
"""


_MIGRATION_38 = """
CREATE TABLE IF NOT EXISTS surface_nodes (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    stable_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    revision INTEGER NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(operation_id, stable_key)
);

CREATE INDEX IF NOT EXISTS surface_nodes_operation_kind
ON surface_nodes(operation_id, kind, status, id);

CREATE TABLE IF NOT EXISTS surface_node_revisions (
    node_id TEXT NOT NULL REFERENCES surface_nodes(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(node_id, revision)
);

CREATE TRIGGER IF NOT EXISTS surface_node_revisions_no_update
BEFORE UPDATE ON surface_node_revisions
BEGIN
    SELECT RAISE(ABORT, 'surface node revisions are append-only');
END;

CREATE TRIGGER IF NOT EXISTS surface_node_revisions_no_delete
BEFORE DELETE ON surface_node_revisions
BEGIN
    SELECT RAISE(ABORT, 'surface node revisions are append-only');
END;

CREATE TABLE IF NOT EXISTS surface_edges (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    stable_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    revision INTEGER NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(operation_id, stable_key)
);

CREATE INDEX IF NOT EXISTS surface_edges_operation_kind
ON surface_edges(operation_id, kind, status, id);

CREATE INDEX IF NOT EXISTS surface_edges_endpoints
ON surface_edges(operation_id, stable_key);

CREATE TABLE IF NOT EXISTS surface_edge_revisions (
    edge_id TEXT NOT NULL REFERENCES surface_edges(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(edge_id, revision)
);

CREATE TRIGGER IF NOT EXISTS surface_edge_revisions_no_update
BEFORE UPDATE ON surface_edge_revisions
BEGIN
    SELECT RAISE(ABORT, 'surface edge revisions are append-only');
END;

CREATE TRIGGER IF NOT EXISTS surface_edge_revisions_no_delete
BEFORE DELETE ON surface_edge_revisions
BEGIN
    SELECT RAISE(ABORT, 'surface edge revisions are append-only');
END;

CREATE TABLE IF NOT EXISTS surface_invalidations (
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(operation_id, source_id)
);
"""


_MIGRATION_39 = """
CREATE TABLE IF NOT EXISTS web_sessions (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS web_sessions_operation_name
ON web_sessions(operation_id, name, status, id);
"""


_MIGRATION_40 = """
CREATE TABLE IF NOT EXISTS research_requests (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    observation_id TEXT NOT NULL REFERENCES observations(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    product TEXT NOT NULL,
    version TEXT NOT NULL,
    confidence REAL NOT NULL,
    asset_refs TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(operation_id, fingerprint)
);

CREATE INDEX IF NOT EXISTS research_requests_operation_status
ON research_requests(operation_id, status, created_at, id);

CREATE TABLE IF NOT EXISTS research_cache (
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    source TEXT NOT NULL,
    response_json TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    PRIMARY KEY(operation_id, fingerprint, source)
);
"""


_MIGRATION_41 = """
CREATE TABLE IF NOT EXISTS model_budget_reservations (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    model_id TEXT NOT NULL,
    status TEXT NOT NULL,
    reserved_calls INTEGER NOT NULL,
    reserved_tokens INTEGER NOT NULL,
    reserved_cost_usd REAL NOT NULL,
    actual_calls INTEGER NOT NULL DEFAULT 0,
    actual_tokens INTEGER NOT NULL DEFAULT 0,
    actual_cost_usd REAL NOT NULL DEFAULT 0,
    external_outcome TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS model_budget_reservations_operation_status
ON model_budget_reservations(operation_id, status, created_at, id);
"""


_MIGRATION_42 = """
CREATE TABLE IF NOT EXISTS fuzz_campaigns (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS fuzz_campaigns_operation_status
ON fuzz_campaigns(operation_id, status, created_at, id);

CREATE TABLE IF NOT EXISTS fuzz_requests (
    id TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL REFERENCES fuzz_campaigns(id) ON DELETE CASCADE,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    run_id TEXT REFERENCES tool_runs(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(campaign_id, fingerprint),
    UNIQUE(campaign_id, ordinal)
);

CREATE INDEX IF NOT EXISTS fuzz_requests_campaign_status
ON fuzz_requests(campaign_id, status, ordinal, id);

CREATE INDEX IF NOT EXISTS fuzz_requests_operation_run
ON fuzz_requests(operation_id, run_id);
"""


_MIGRATION_43 = """
CREATE TABLE IF NOT EXISTS binary_fuzz_jobs (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    build_artifact_id TEXT NOT NULL,
    build_sha256 TEXT NOT NULL,
    engine TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS binary_fuzz_jobs_operation_build
ON binary_fuzz_jobs(operation_id, build_sha256, created_at, id);

CREATE TABLE IF NOT EXISTS binary_fuzz_crashes (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES binary_fuzz_jobs(id) ON DELETE CASCADE,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    build_sha256 TEXT NOT NULL,
    raw_artifact_id TEXT NOT NULL,
    group_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    duplicate_of TEXT,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(job_id, raw_artifact_id)
);

CREATE INDEX IF NOT EXISTS binary_fuzz_crashes_job_group
ON binary_fuzz_crashes(job_id, group_fingerprint, created_at, id);

CREATE INDEX IF NOT EXISTS binary_fuzz_crashes_operation_status
ON binary_fuzz_crashes(operation_id, status, created_at, id);
"""


_MIGRATION_44 = """
CREATE TABLE IF NOT EXISTS telemetry_plans (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    step_id TEXT NOT NULL REFERENCES attack_steps(id) ON DELETE CASCADE,
    attack_run_id TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS telemetry_plans_operation_step
ON telemetry_plans(operation_id, step_id, created_at, id);

CREATE TRIGGER IF NOT EXISTS telemetry_plans_no_update
BEFORE UPDATE ON telemetry_plans
BEGIN
    SELECT RAISE(ABORT, 'telemetry plans are immutable');
END;

CREATE TRIGGER IF NOT EXISTS telemetry_plans_no_delete
BEFORE DELETE ON telemetry_plans
BEGIN
    SELECT RAISE(ABORT, 'telemetry plans are immutable');
END;

CREATE TABLE IF NOT EXISTS telemetry_imports (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES telemetry_plans(id) ON DELETE CASCADE,
    source_artifact_id TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    event_set_sha256 TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(plan_id, event_set_sha256, parser_version)
);

CREATE INDEX IF NOT EXISTS telemetry_imports_operation_plan
ON telemetry_imports(operation_id, plan_id, created_at, id);

CREATE TRIGGER IF NOT EXISTS telemetry_imports_no_update
BEFORE UPDATE ON telemetry_imports
BEGIN
    SELECT RAISE(ABORT, 'telemetry imports are immutable');
END;

CREATE TRIGGER IF NOT EXISTS telemetry_imports_no_delete
BEFORE DELETE ON telemetry_imports
BEGIN
    SELECT RAISE(ABORT, 'telemetry imports are immutable');
END;

CREATE TABLE IF NOT EXISTS telemetry_source_aliases (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES telemetry_plans(id) ON DELETE CASCADE,
    import_id TEXT NOT NULL REFERENCES telemetry_imports(id) ON DELETE CASCADE,
    source_artifact_id TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    event_set_sha256 TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(plan_id, import_id, source_artifact_id)
);

CREATE INDEX IF NOT EXISTS telemetry_aliases_operation_import
ON telemetry_source_aliases(operation_id, import_id, created_at, id);

CREATE TRIGGER IF NOT EXISTS telemetry_aliases_no_update
BEFORE UPDATE ON telemetry_source_aliases
BEGIN
    SELECT RAISE(ABORT, 'telemetry source aliases are immutable');
END;

CREATE TRIGGER IF NOT EXISTS telemetry_aliases_no_delete
BEFORE DELETE ON telemetry_source_aliases
BEGIN
    SELECT RAISE(ABORT, 'telemetry source aliases are immutable');
END;

CREATE TABLE IF NOT EXISTS telemetry_outcomes (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES telemetry_plans(id) ON DELETE CASCADE,
    import_id TEXT NOT NULL REFERENCES telemetry_imports(id) ON DELETE CASCADE,
    step_id TEXT NOT NULL REFERENCES attack_steps(id) ON DELETE CASCADE,
    attack_run_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    result_artifact_id TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(plan_id, import_id)
);

CREATE INDEX IF NOT EXISTS telemetry_outcomes_operation_step
ON telemetry_outcomes(operation_id, step_id, created_at, id);

CREATE TRIGGER IF NOT EXISTS telemetry_outcomes_no_update
BEFORE UPDATE ON telemetry_outcomes
BEGIN
    SELECT RAISE(ABORT, 'telemetry outcomes are immutable');
END;

CREATE TRIGGER IF NOT EXISTS telemetry_outcomes_no_delete
BEFORE DELETE ON telemetry_outcomes
BEGIN
    SELECT RAISE(ABORT, 'telemetry outcomes are immutable');
END;
"""


_MIGRATION_45 = """
ALTER TABLE finding_retests
ADD COLUMN cleanup_verification_refs TEXT NOT NULL DEFAULT '[]';

CREATE TABLE IF NOT EXISTS vault_redaction_history (
    id TEXT PRIMARY KEY,
    operation_id TEXT REFERENCES operations(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    ciphertext BLOB NOT NULL,
    nonce BLOB NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS report_documents (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    sha256 TEXT NOT NULL UNIQUE,
    evidence_fingerprint TEXT NOT NULL,
    scope_fingerprint TEXT NOT NULL,
    redaction_fingerprint TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS report_documents_operation
ON report_documents(operation_id, created_at, id);

CREATE TABLE IF NOT EXISTS report_signoffs (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    document_id TEXT NOT NULL REFERENCES report_documents(id) ON DELETE CASCADE,
    document_sha256 TEXT NOT NULL,
    evidence_fingerprint TEXT NOT NULL,
    scope_fingerprint TEXT NOT NULL,
    redaction_fingerprint TEXT NOT NULL,
    actor TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(document_id, document_sha256, actor)
);
CREATE INDEX IF NOT EXISTS report_signoffs_document
ON report_signoffs(document_id, created_at, id);

CREATE TABLE IF NOT EXISTS report_exports (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    document_id TEXT NOT NULL REFERENCES report_documents(id) ON DELETE CASCADE,
    manifest_sha256 TEXT NOT NULL,
    actor TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(document_id, manifest_sha256)
);

CREATE TABLE IF NOT EXISTS report_request_templates (
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    source_run_id TEXT NOT NULL REFERENCES tool_runs(id) ON DELETE CASCADE,
    template_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(operation_id, source_run_id, template_id, version)
);
CREATE INDEX IF NOT EXISTS report_templates_lookup
ON report_request_templates(operation_id, session_id, template_id, version);

CREATE TABLE IF NOT EXISTS report_verification_plans (
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    plan_fingerprint TEXT NOT NULL,
    verification_id TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(operation_id, plan_fingerprint)
);

CREATE TRIGGER IF NOT EXISTS report_documents_no_update
BEFORE UPDATE ON report_documents BEGIN SELECT RAISE(ABORT, 'report documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS report_documents_no_delete
BEFORE DELETE ON report_documents BEGIN SELECT RAISE(ABORT, 'report documents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS report_signoffs_no_update
BEFORE UPDATE ON report_signoffs BEGIN SELECT RAISE(ABORT, 'report signoffs are immutable'); END;
CREATE TRIGGER IF NOT EXISTS report_signoffs_no_delete
BEFORE DELETE ON report_signoffs BEGIN SELECT RAISE(ABORT, 'report signoffs are immutable'); END;
CREATE TRIGGER IF NOT EXISTS report_exports_no_update
BEFORE UPDATE ON report_exports BEGIN SELECT RAISE(ABORT, 'report exports are immutable'); END;
CREATE TRIGGER IF NOT EXISTS report_exports_no_delete
BEFORE DELETE ON report_exports BEGIN SELECT RAISE(ABORT, 'report exports are immutable'); END;
CREATE TRIGGER IF NOT EXISTS report_templates_no_update
BEFORE UPDATE ON report_request_templates
BEGIN SELECT RAISE(ABORT, 'request templates are immutable'); END;
CREATE TRIGGER IF NOT EXISTS report_templates_no_delete
BEFORE DELETE ON report_request_templates
BEGIN SELECT RAISE(ABORT, 'request templates are immutable'); END;
CREATE TRIGGER IF NOT EXISTS report_plans_no_update
BEFORE UPDATE ON report_verification_plans
BEGIN SELECT RAISE(ABORT, 'verification plans are immutable'); END;
CREATE TRIGGER IF NOT EXISTS report_plans_no_delete
BEFORE DELETE ON report_verification_plans
BEGIN SELECT RAISE(ABORT, 'verification plans are immutable'); END;
"""


_MIGRATION_46 = """
ALTER TABLE findings ADD COLUMN dedup_key TEXT NOT NULL DEFAULT '';
ALTER TABLE learned_skills ADD COLUMN false_positives_after_reuse INTEGER NOT NULL DEFAULT 0;

CREATE UNIQUE INDEX IF NOT EXISTS findings_operation_dedup
ON findings(operation_id, dedup_key)
WHERE dedup_key <> '';

CREATE TABLE IF NOT EXISTS learned_skill_outcomes (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    event_key TEXT NOT NULL,
    finding_id TEXT NOT NULL REFERENCES findings(id) ON DELETE CASCADE,
    skill_id TEXT NOT NULL REFERENCES learned_skills(id) ON DELETE CASCADE,
    outcome TEXT NOT NULL CHECK(outcome IN ('positive', 'negative')),
    created_at TEXT NOT NULL,
    UNIQUE(operation_id, finding_id, skill_id)
);
CREATE INDEX IF NOT EXISTS learned_skill_outcomes_finding
ON learned_skill_outcomes(operation_id, finding_id, skill_id);
"""


_MIGRATION_48 = """
ALTER TABLE operation_exploration ADD COLUMN scheduler_mode TEXT NOT NULL
    DEFAULT 'shadow' CHECK(scheduler_mode IN ('shadow', 'ranked'));
"""


_MIGRATION_49 = """
ALTER TABLE exploration_nodes RENAME COLUMN planner_round_id TO master_round_id;
"""


_MIGRATION_47 = """
CREATE TABLE IF NOT EXISTS operation_exploration (
    operation_id TEXT PRIMARY KEY REFERENCES operations(id) ON DELETE CASCADE,
    exploration_mode TEXT NOT NULL CHECK(exploration_mode IN ('legacy', 'shadow', 'engine')),
    writer_epoch INTEGER NOT NULL CHECK(writer_epoch >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

INSERT INTO operation_exploration(
    operation_id, exploration_mode, writer_epoch, created_at, updated_at
)
SELECT id, 'legacy', 1, created_at, updated_at FROM operations;

ALTER TABLE exploration_nodes ADD COLUMN dedup_key TEXT NOT NULL DEFAULT '';
ALTER TABLE exploration_nodes ADD COLUMN writer_epoch INTEGER NOT NULL DEFAULT 0;
ALTER TABLE exploration_nodes ADD COLUMN planner_round_id TEXT NOT NULL DEFAULT '';
ALTER TABLE exploration_nodes ADD COLUMN lease_owner TEXT NOT NULL DEFAULT '';
ALTER TABLE exploration_nodes ADD COLUMN lease_token TEXT NOT NULL DEFAULT '';
ALTER TABLE exploration_nodes ADD COLUMN lease_expires_at TEXT;
ALTER TABLE exploration_nodes ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0;

CREATE UNIQUE INDEX IF NOT EXISTS exploration_nodes_active_dedup
ON exploration_nodes(operation_id, task_id, dedup_key)
WHERE dedup_key <> '' AND state IN ('open', 'running', 'paused');
CREATE INDEX IF NOT EXISTS exploration_nodes_claim
ON exploration_nodes(operation_id, writer_epoch, state, priority, created_at, id);
CREATE INDEX IF NOT EXISTS exploration_nodes_leases
ON exploration_nodes(operation_id, state, lease_expires_at);

CREATE TABLE IF NOT EXISTS intent_checkpoints (
    intent_id TEXT PRIMARY KEY REFERENCES exploration_nodes(id) ON DELETE CASCADE,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    attempt INTEGER NOT NULL CHECK(attempt >= 1),
    writer_epoch INTEGER NOT NULL CHECK(writer_epoch >= 1),
    version INTEGER NOT NULL CHECK(version >= 1),
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS intent_checkpoints_operation
ON intent_checkpoints(operation_id, updated_at, intent_id);

CREATE TABLE IF NOT EXISTS planning_progress (
    operation_id TEXT PRIMARY KEY REFERENCES operations(id) ON DELETE CASCADE,
    state TEXT NOT NULL CHECK(state IN (
        'active', 'waiting', 'stalled', 'needs_attention', 'completed'
    )),
    fingerprint TEXT NOT NULL DEFAULT '',
    next_wake_at TEXT,
    writer_epoch INTEGER NOT NULL CHECK(writer_epoch >= 1),
    round_number INTEGER NOT NULL DEFAULT 0,
    round_id TEXT,
    round_owner TEXT,
    round_token TEXT,
    round_lease_expires_at TEXT,
    data TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS planning_progress_wake
ON planning_progress(next_wake_at, operation_id);
"""


_MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, _MIGRATION_1),
    (2, _MIGRATION_2),
    (3, _MIGRATION_3),
    (4, _MIGRATION_4),
    (5, _MIGRATION_5),
    (6, _MIGRATION_6),
    (7, _MIGRATION_7),
    (8, _MIGRATION_8),
    (9, _MIGRATION_9),
    (10, _MIGRATION_10),
    (11, _MIGRATION_11),
    (12, _MIGRATION_12),
    (13, _MIGRATION_13),
    (14, _MIGRATION_14),
    (15, _MIGRATION_15),
    (16, _MIGRATION_16),
    (17, _MIGRATION_17),
    (18, _MIGRATION_18),
    (19, _MIGRATION_19),
    (20, _MIGRATION_20),
    (21, _MIGRATION_21),
    (22, _MIGRATION_22),
    (23, _MIGRATION_23),
    (24, _MIGRATION_24),
    (25, _MIGRATION_25),
    (26, _MIGRATION_26),
    (27, _MIGRATION_27),
    (28, _MIGRATION_28),
    (29, _MIGRATION_29),
    (30, _MIGRATION_30),
    (31, _MIGRATION_31),
    (32, _MIGRATION_32),
    (33, _MIGRATION_33),
    (34, _MIGRATION_34),
    (35, _MIGRATION_35),
    (36, _MIGRATION_36),
    (37, _MIGRATION_37),
    (38, _MIGRATION_38),
    (39, _MIGRATION_39),
    (40, _MIGRATION_40),
    (41, _MIGRATION_41),
    (42, _MIGRATION_42),
    (43, _MIGRATION_43),
    (44, _MIGRATION_44),
    (45, _MIGRATION_45),
    (46, _MIGRATION_46),
    (47, _MIGRATION_47),
    (48, _MIGRATION_48),
    (49, _MIGRATION_49),
)


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        # Nested service calls join the active transaction only on the same
        # thread. Other threads still get independent SQLite connections.
        self._transaction_state = threading.local()
        # Optional passive observer attached by the TUI performance collector;
        # it sees statement text only and never changes query execution.
        self.query_observer: Callable[[str], None] | None = None

    def backup(self, destination: str | Path) -> Path:
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as source:
            target_connection = sqlite3.connect(target)
            try:
                source.backup(target_connection)
            finally:
                target_connection.close()
        return target

    def pre_migration_backup(self, target_version: int) -> Path:
        """Keep a copy of the current database before migrating it forward.

        The copy is written beside the database (not into the data directory)
        so a restore is a plain file rename by the operator.
        """
        destination = self.path.with_name(f"{self.path.name}.pre-v{target_version}.bak")
        return self.backup(destination)

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            applied = {
                row["version"]
                for row in connection.execute("SELECT version FROM schema_migrations")
            }
            pending = [
                (version, script) for version, script in _MIGRATIONS if version not in applied
            ]
            if not pending:
                return
            if applied and self.path.exists():
                self.pre_migration_backup(pending[0][0])
            for version, script in pending:
                self._apply_migration(connection, version, script)

    @staticmethod
    def _apply_migration(connection: sqlite3.Connection, version: int, script: str) -> None:
        """Run one migration and record it in the same transaction.

        ``executescript`` implicitly commits a pending transaction, so the
        BEGIN/COMMIT and the version row travel inside the script text: a
        failure halfway leaves neither schema changes nor a version row.
        """
        statement = (
            "BEGIN IMMEDIATE;\n"
            f"{script}\n"
            f"INSERT INTO schema_migrations(version) VALUES ({version});\n"
            "COMMIT;"
        )
        try:
            connection.executescript(statement)
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        shared = getattr(self._transaction_state, "connection", None)
        if shared is not None:
            # A repository called inside FinalizationService shares the outer
            # unit of work instead of opening an independent autocommit channel.
            yield shared
            return
        connection = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        observer = self.query_observer
        if observer is not None:
            connection.set_trace_callback(observer)
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        shared = getattr(self._transaction_state, "connection", None)
        if shared is not None:
            depth = getattr(self._transaction_state, "depth", 1)
            savepoint = f"samurai_sp_{depth}"
            self._transaction_state.depth = depth + 1
            try:
                shared.execute(f"SAVEPOINT {savepoint}")
                yield shared
            except BaseException:
                shared.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                shared.execute(f"RELEASE SAVEPOINT {savepoint}")
                raise
            else:
                shared.execute(f"RELEASE SAVEPOINT {savepoint}")
            finally:
                self._transaction_state.depth = depth
            return

        with self.connect() as connection:
            self._transaction_state.connection = connection
            self._transaction_state.depth = 1
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
            except BaseException:
                connection.rollback()
                raise
            else:
                connection.commit()
            finally:
                self._transaction_state.connection = None
                self._transaction_state.depth = 0
