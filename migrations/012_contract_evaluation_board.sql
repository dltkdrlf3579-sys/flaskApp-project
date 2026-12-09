ALTER TABLE contract_evaluations
    ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS edit_revision INTEGER NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS modified_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS client_request_key UUID;

ALTER TABLE attachments ADD COLUMN IF NOT EXISTS file_sha256 VARCHAR(64);

CREATE UNIQUE INDEX IF NOT EXISTS uq_contract_evaluation_create_request
    ON contract_evaluations (created_by, client_request_key)
    WHERE client_request_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS contract_evaluation_edit_requests (
    evaluation_id VARCHAR(30) NOT NULL REFERENCES contract_evaluations(evaluation_id),
    owner_id TEXT NOT NULL,
    request_key UUID NOT NULL,
    PRIMARY KEY (evaluation_id, owner_id, request_key)
);

CREATE TABLE IF NOT EXISTS contract_evaluation_pending_uploads (
    id UUID PRIMARY KEY,
    owner_id TEXT NOT NULL,
    file_name TEXT NOT NULL,
    file_path TEXT NOT NULL UNIQUE,
    mime_type TEXT NOT NULL,
    file_size BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE contract_evaluation_pending_uploads ADD COLUMN IF NOT EXISTS file_sha256 VARCHAR(64);

CREATE INDEX IF NOT EXISTS idx_contract_pending_uploaded
    ON contract_evaluation_pending_uploads(created_at);
