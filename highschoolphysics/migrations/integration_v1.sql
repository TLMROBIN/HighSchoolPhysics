ALTER TABLE student_bank_trials ADD COLUMN source TEXT NOT NULL DEFAULT 'legacy'
 CHECK(source IN ('legacy','bank','similar','self','studyagent','edusimu'));
ALTER TABLE student_bank_trials ADD COLUMN purpose TEXT NOT NULL DEFAULT 'legacy'
 CHECK(purpose IN ('legacy','learn','verify'));
ALTER TABLE student_bank_trials ADD COLUMN exposed_at_ms INTEGER CHECK(exposed_at_ms>=0);
ALTER TABLE student_bank_trials ADD COLUMN skipped_at_ms INTEGER CHECK(skipped_at_ms IS NULL OR (exposed_at_ms IS NOT NULL AND skipped_at_ms>=exposed_at_ms AND submitted_at IS NULL));
ALTER TABLE student_bank_trials ADD COLUMN exposure_key TEXT;
ALTER TABLE student_bank_trials ADD COLUMN practice_meta TEXT;
ALTER TABLE student_bank_trials ADD COLUMN practice_wrong_id TEXT REFERENCES student_personal_wrongs(id);
CREATE INDEX IF NOT EXISTS idx_practice_exposure ON student_bank_trials
 (school_id,student_id,exposed_at_ms,exposure_key);
CREATE INDEX IF NOT EXISTS idx_practice_version ON student_bank_trials
 (student_id,question_id,question_version,revision_id,child_key);
CREATE TABLE IF NOT EXISTS practice_requests(
 student_id TEXT NOT NULL REFERENCES users(id), request_id TEXT NOT NULL,
 body_hash TEXT NOT NULL, operation TEXT NOT NULL CHECK(operation IN ('next','reveal','submit')),
 trial_id TEXT REFERENCES student_bank_trials(id), created_ms INTEGER NOT NULL,
 PRIMARY KEY(student_id,request_id));
-- A
CREATE TABLE IF NOT EXISTS integration_nonce(
 caller TEXT NOT NULL, nonce TEXT NOT NULL, expires_ms BIGINT NOT NULL,
 PRIMARY KEY(caller,nonce));
CREATE TABLE IF NOT EXISTS integration_preference(
 user_key TEXT PRIMARY KEY NOT NULL, auto_expand INTEGER NOT NULL DEFAULT 0 CHECK(auto_expand IN (0,1)));
CREATE TABLE IF NOT EXISTS integration_nav(
 nav_id TEXT PRIMARY KEY NOT NULL, user_key TEXT NOT NULL, request_id TEXT NOT NULL,
 identity_json TEXT NOT NULL,
 input_hash TEXT NOT NULL, path TEXT NOT NULL, parent_id TEXT, target_key TEXT NOT NULL,
 create_json TEXT, issued_ms BIGINT NOT NULL, expires_ms BIGINT NOT NULL,
 UNIQUE(user_key,request_id));
CREATE TABLE IF NOT EXISTS integration_handoff(
 ticket_hash TEXT PRIMARY KEY NOT NULL, source_app TEXT NOT NULL, request_id TEXT NOT NULL,
 body_hash TEXT NOT NULL, user_key TEXT NOT NULL, nav_id TEXT NOT NULL UNIQUE,
 payload_json TEXT, issued_ms BIGINT NOT NULL, expires_ms BIGINT NOT NULL,
 proof_hash TEXT, epoch_hash TEXT, proof_expires_ms BIGINT,
 consume_hash TEXT, identity_json TEXT NOT NULL,
 consumed_ms BIGINT, consume_id TEXT, result_json TEXT, return_path TEXT,
 nav_expires_ms BIGINT NOT NULL, UNIQUE(source_app,request_id),
 CHECK(expires_ms=issued_ms+300000),
 CHECK((proof_hash IS NULL AND epoch_hash IS NULL AND proof_expires_ms IS NULL)
    OR (proof_hash IS NOT NULL AND epoch_hash IS NOT NULL AND proof_expires_ms IS NOT NULL
      AND length(proof_hash)=64 AND length(epoch_hash)=64 AND proof_expires_ms=issued_ms+120000
      AND consumed_ms IS NULL)),
 CHECK((consumed_ms IS NULL AND consume_id IS NULL AND consume_hash IS NULL AND result_json IS NULL)
    OR (consumed_ms IS NOT NULL AND consume_id IS NOT NULL AND consume_id=nav_id
      AND consume_hash IS NOT NULL AND payload_json IS NULL)));
CREATE TABLE IF NOT EXISTS integration_flow(
 resume_hash TEXT PRIMARY KEY NOT NULL, browser_hash TEXT NOT NULL, state_hash TEXT UNIQUE,
 target_hash TEXT NOT NULL,
 flow_json TEXT NOT NULL, silent_used INTEGER NOT NULL DEFAULT 0 CHECK(silent_used IN (0,1)),
 interactive_used INTEGER NOT NULL DEFAULT 0 CHECK(interactive_used IN (0,1)),
 expires_ms BIGINT NOT NULL, used_ms BIGINT, UNIQUE(browser_hash,target_hash));
CREATE INDEX IF NOT EXISTS idx_flow_expiry ON integration_flow(expires_ms);
CREATE INDEX IF NOT EXISTS idx_ticket_expiry ON integration_handoff(expires_ms);
-- B
CREATE TABLE IF NOT EXISTS integration_feed(
 school_id TEXT NOT NULL, seq BIGINT NOT NULL, resource_id TEXT NOT NULL,
 change_json TEXT NOT NULL, PRIMARY KEY(school_id,seq));
CREATE INDEX IF NOT EXISTS idx_feed_latest ON integration_feed(school_id,resource_id,seq);
-- E
CREATE TABLE IF NOT EXISTS integration_shown(
 event_id TEXT PRIMARY KEY NOT NULL, revision INTEGER NOT NULL CHECK(revision>0),
 user_key TEXT NOT NULL, hint_id TEXT NOT NULL, question_id TEXT NOT NULL,
 version TEXT NOT NULL, child_key TEXT NOT NULL, day TEXT, receipt_json TEXT NOT NULL,
 evidence_json TEXT, received_ms BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_shown_lookup ON integration_shown
 (user_key,question_id,version,child_key,day,hint_id);
CREATE TABLE IF NOT EXISTS integration_base_purpose(
 kind TEXT NOT NULL CHECK(kind IN ('trial','exam_redo','personal_redo')),
 record_id TEXT NOT NULL, purpose TEXT NOT NULL CHECK(purpose IN ('learn','verify')),
 PRIMARY KEY(kind,record_id));
-- Hash of the verified login channel pair. Existing session source values are unchanged.
ALTER TABLE auth_sessions ADD COLUMN integration_binding TEXT;
