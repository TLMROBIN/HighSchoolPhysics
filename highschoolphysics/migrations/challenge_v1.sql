CREATE TABLE IF NOT EXISTS challenge_attempts (
    id TEXT PRIMARY KEY,
    school_id TEXT NOT NULL REFERENCES schools(id),
    student_id TEXT NOT NULL REFERENCES users(id),
    question_id TEXT NOT NULL REFERENCES questions(id),
    version_key TEXT NOT NULL,
    frozen TEXT NOT NULL,
    family TEXT NOT NULL,
    context TEXT NOT NULL,
    predecessor TEXT REFERENCES challenge_attempts(id),
    replay_of TEXT REFERENCES challenge_book_entries(id),
    state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','submitted','skipped','seen','expired','withdrawn')),
    revision INTEGER NOT NULL DEFAULT 1,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    submitted_at TEXT,
    revealed_at TEXT,
    answer TEXT,
    outcome TEXT CHECK(outcome IN ('correct','wrong')),
    evidence TEXT,
    confidence TEXT NOT NULL DEFAULT 'unset',
    confidence_revision INTEGER NOT NULL DEFAULT 0,
    book_decision TEXT NOT NULL DEFAULT 'unset',
    book_revision INTEGER NOT NULL DEFAULT 0,
    CHECK((state='submitted')=(submitted_at IS NOT NULL AND answer IS NOT NULL AND outcome IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS challenge_open ON challenge_attempts(school_id,student_id) WHERE state='open';
CREATE UNIQUE INDEX IF NOT EXISTS challenge_successor ON challenge_attempts(school_id,student_id,predecessor) WHERE predecessor IS NOT NULL;
CREATE INDEX IF NOT EXISTS challenge_history ON challenge_attempts(school_id,student_id,opened_at DESC,id DESC);
CREATE TABLE IF NOT EXISTS challenge_book_entries (
    id TEXT PRIMARY KEY,
    school_id TEXT NOT NULL REFERENCES schools(id),
    student_id TEXT NOT NULL REFERENCES users(id),
    version_key TEXT NOT NULL,
    attempt_id TEXT NOT NULL REFERENCES challenge_attempts(id),
    added_at TEXT NOT NULL,
    removed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS challenge_book_active ON challenge_book_entries(school_id,student_id,version_key) WHERE removed_at IS NULL;
CREATE INDEX IF NOT EXISTS challenge_book_order ON challenge_book_entries(school_id,student_id,added_at DESC,id DESC);
CREATE TABLE IF NOT EXISTS challenge_requests (
    school_id TEXT NOT NULL REFERENCES schools(id),
    student_id TEXT NOT NULL REFERENCES users(id),
    request_id TEXT NOT NULL,
    signature TEXT NOT NULL,
    receipt TEXT NOT NULL,
    PRIMARY KEY(school_id,student_id,request_id)
);
