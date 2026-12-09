-- Keep the submitted versions for each run even after attachments are replaced.
ALTER TABLE contract_evaluation_jobs
    ADD COLUMN IF NOT EXISTS request_key VARCHAR(100),
    ADD COLUMN IF NOT EXISTS input_revision INTEGER,
    ADD COLUMN IF NOT EXISTS execution_mode VARCHAR(20),
    ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS image_api_calls INTEGER NOT NULL DEFAULT 0;

CREATE UNIQUE INDEX IF NOT EXISTS uq_contract_evaluation_request
    ON contract_evaluation_jobs(evaluation_id, request_key) WHERE request_key IS NOT NULL;

-- Multiple users can press Run on the same input while the one active run is processing.
CREATE TABLE IF NOT EXISTS contract_evaluation_run_requests (
    evaluation_id VARCHAR(30) NOT NULL REFERENCES contract_evaluations(evaluation_id),
    request_key VARCHAR(100) NOT NULL,
    job_id BIGINT NOT NULL REFERENCES contract_evaluation_jobs(id) ON DELETE CASCADE,
    PRIMARY KEY (evaluation_id, request_key)
);

CREATE TABLE IF NOT EXISTS contract_evaluation_run_settings (
    job_id BIGINT PRIMARY KEY REFERENCES contract_evaluation_jobs(id) ON DELETE CASCADE,
    evaluation JSONB NOT NULL,
    settings JSONB NOT NULL
);

CREATE TABLE IF NOT EXISTS contract_evaluation_job_inputs (
    job_id BIGINT NOT NULL REFERENCES contract_evaluation_jobs(id) ON DELETE CASCADE,
    attachment_id INTEGER NOT NULL REFERENCES attachments(id) ON DELETE RESTRICT,
    file_name TEXT NOT NULL,
    file_path TEXT NOT NULL,
    mime_type TEXT,
    description TEXT,
    PRIMARY KEY (job_id, attachment_id)
);
ALTER TABLE contract_evaluation_job_inputs ADD COLUMN IF NOT EXISTS file_sha256 VARCHAR(64);

CREATE TABLE IF NOT EXISTS contract_evaluation_api_calls (
    quota_key BIGINT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS idx_contract_evaluation_api_calls_window
    ON contract_evaluation_api_calls(quota_key, started_at);

CREATE TABLE IF NOT EXISTS contract_evaluation_notification_outbox (
    job_id BIGINT PRIMARY KEY REFERENCES contract_evaluation_jobs(id) ON DELETE CASCADE,
    recipient TEXT,
    status VARCHAR(30) NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    claim_token VARCHAR(32),
    next_attempt_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_contract_evaluation_notifications_due
    ON contract_evaluation_notification_outbox(next_attempt_at)
    WHERE status IN ('pending', 'sending');

CREATE TABLE IF NOT EXISTS contract_evaluation_worker_heartbeat (
    worker_kind TEXT PRIMARY KEY,
    last_seen_at TIMESTAMPTZ NOT NULL
);
