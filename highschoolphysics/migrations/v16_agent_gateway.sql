-- Scoped Agent workflow jobs and grouped Decision Inbox rules.
CREATE TABLE IF NOT EXISTS agent_workflow_jobs (
    id TEXT PRIMARY KEY,
    school_id TEXT NOT NULL REFERENCES schools(id),
    actor_id TEXT NOT NULL REFERENCES users(id),
    agent_token_id TEXT REFERENCES question_bank_agent_tokens(id),
    title TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'routine' CHECK(mode IN ('routine','formal')),
    grade TEXT NOT NULL DEFAULT '',
    scheduled_at TEXT NOT NULL DEFAULT '',
    class_ids_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'created' CHECK(status IN (
        'created','ingesting','reviewing_paper','tagging',
        'assessment_ready','grading','awaiting_decisions',
        'ready_to_publish','published','failed'
    )),
    paper_task_id TEXT,
    answers_task_id TEXT,
    paper_id TEXT,
    assessment_id TEXT,
    state_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_agent_jobs_school_actor
    ON agent_workflow_jobs(school_id, actor_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS agent_decision_rules (
    id TEXT PRIMARY KEY,
    school_id TEXT NOT NULL REFERENCES schools(id),
    assessment_id TEXT NOT NULL REFERENCES assessment_sessions(id) ON DELETE CASCADE,
    snapshot_id TEXT NOT NULL REFERENCES question_version_snapshots(id) ON DELETE CASCADE,
    rule_key TEXT NOT NULL,
    rule_type TEXT NOT NULL CHECK(rule_type IN ('reading_tolerance','rubric_deduction','choice_multi_mark','custom')),
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL DEFAULT '[]',
    items_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','applied','dismissed')),
    applied_option_json TEXT,
    applied_by TEXT REFERENCES users(id),
    applied_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(assessment_id, rule_key)
);
CREATE INDEX IF NOT EXISTS idx_agent_decision_rules_assess
    ON agent_decision_rules(assessment_id, status, created_at);
