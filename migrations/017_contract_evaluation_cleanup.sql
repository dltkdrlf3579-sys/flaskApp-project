-- One retry record per post (attachment_id=0) or individually removed attachment.
-- Retain the most recent failure after recovery, without file names or document content.
CREATE TABLE IF NOT EXISTS contract_evaluation_cleanup (
    evaluation_id VARCHAR(30) NOT NULL REFERENCES contract_evaluations(evaluation_id) ON DELETE CASCADE,
    attachment_id BIGINT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 1,
    last_error TEXT NOT NULL,
    last_failed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    resolved_at TIMESTAMPTZ,
    PRIMARY KEY (evaluation_id, attachment_id)
);
