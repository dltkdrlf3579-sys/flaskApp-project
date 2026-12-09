-- 007_create_contract_evaluation_ai.sql
-- 계약평가 AI 백그라운드 작업, 파일별 추출/분류, 항목별 채점 결과

CREATE TABLE IF NOT EXISTS contract_evaluation_jobs (
    id BIGSERIAL PRIMARY KEY,
    evaluation_id VARCHAR(30) NOT NULL
        REFERENCES contract_evaluations(evaluation_id) ON DELETE CASCADE,
    attempt INTEGER NOT NULL DEFAULT 1,
    status VARCHAR(30) NOT NULL DEFAULT 'queued',
    stage VARCHAR(30) NOT NULL DEFAULT 'queued',
    progress_current INTEGER NOT NULL DEFAULT 0,
    progress_total INTEGER NOT NULL DEFAULT 0,
    progress_message TEXT,
    requested_by VARCHAR(100),
    worker_id VARCHAR(100),
    error_message TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    finished_at TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (evaluation_id, attempt)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_contract_evaluation_active_job
    ON contract_evaluation_jobs(evaluation_id)
    WHERE status IN ('queued', 'running');

CREATE INDEX IF NOT EXISTS idx_contract_evaluation_jobs_queue
    ON contract_evaluation_jobs(status, created_at, id);

CREATE INDEX IF NOT EXISTS idx_contract_evaluation_jobs_evaluation
    ON contract_evaluation_jobs(evaluation_id, id DESC);

CREATE TABLE IF NOT EXISTS contract_evaluation_documents (
    id BIGSERIAL PRIMARY KEY,
    job_id BIGINT NOT NULL
        REFERENCES contract_evaluation_jobs(id) ON DELETE CASCADE,
    evaluation_id VARCHAR(30) NOT NULL
        REFERENCES contract_evaluations(evaluation_id) ON DELETE CASCADE,
    attachment_id INTEGER NOT NULL
        REFERENCES attachments(id) ON DELETE CASCADE,
    file_name TEXT NOT NULL,
    file_path TEXT NOT NULL,
    file_sha256 VARCHAR(64),
    extraction_status VARCHAR(30) NOT NULL DEFAULT 'pending',
    extracted_text_path TEXT,
    extracted_char_count INTEGER NOT NULL DEFAULT 0,
    classification_status VARCHAR(30) NOT NULL DEFAULT 'pending',
    classification_result JSONB NOT NULL DEFAULT '{}'::jsonb,
    matched_items JSONB NOT NULL DEFAULT '[]'::jsonb,
    error_message TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (job_id, attachment_id)
);

CREATE INDEX IF NOT EXISTS idx_contract_evaluation_documents_job
    ON contract_evaluation_documents(job_id, attachment_id);

CREATE INDEX IF NOT EXISTS idx_contract_evaluation_documents_evaluation
    ON contract_evaluation_documents(evaluation_id, id);

CREATE TABLE IF NOT EXISTS contract_evaluation_item_results (
    id BIGSERIAL PRIMARY KEY,
    job_id BIGINT NOT NULL
        REFERENCES contract_evaluation_jobs(id) ON DELETE CASCADE,
    evaluation_id VARCHAR(30) NOT NULL
        REFERENCES contract_evaluations(evaluation_id) ON DELETE CASCADE,
    item_id VARCHAR(100) NOT NULL,
    item_name TEXT NOT NULL,
    max_score NUMERIC(10, 2),
    score NUMERIC(10, 2),
    status VARCHAR(30) NOT NULL,
    reason TEXT,
    evidence JSONB NOT NULL DEFAULT '[]'::jsonb,
    satisfied_requirements JSONB NOT NULL DEFAULT '[]'::jsonb,
    missing_requirements JSONB NOT NULL DEFAULT '[]'::jsonb,
    confidence NUMERIC(5, 4),
    prompt_version VARCHAR(100),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (job_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_contract_evaluation_item_results_job
    ON contract_evaluation_item_results(job_id, item_id);

CREATE INDEX IF NOT EXISTS idx_contract_evaluation_item_results_evaluation
    ON contract_evaluation_item_results(evaluation_id, id);
