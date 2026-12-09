-- 006_create_contract_evaluations.sql
-- 계약평가 목록과 향후 AI 채점 작업의 기준 레코드

CREATE TABLE IF NOT EXISTS contract_evaluations (
    id BIGSERIAL PRIMARY KEY,
    evaluation_id VARCHAR(30) NOT NULL UNIQUE,
    evaluation_number VARCHAR(100),
    contract_name TEXT NOT NULL,
    contract_start_date DATE,
    contract_end_date DATE,
    evaluator_id VARCHAR(100),
    evaluator_name VARCHAR(100),
    evaluator_dept_id VARCHAR(100),
    evaluator_dept_name VARCHAR(200),
    status VARCHAR(30) NOT NULL DEFAULT 'draft',
    created_by VARCHAR(100),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    CONSTRAINT chk_contract_evaluation_dates
        CHECK (
            contract_start_date IS NULL
            OR contract_end_date IS NULL
            OR contract_start_date <= contract_end_date
        )
);

CREATE INDEX IF NOT EXISTS idx_contract_evaluations_created_at
    ON contract_evaluations(created_at DESC);

CREATE INDEX IF NOT EXISTS idx_contract_evaluations_search
    ON contract_evaluations(evaluation_number, contract_start_date, contract_end_date);

CREATE INDEX IF NOT EXISTS idx_contract_evaluations_evaluator
    ON contract_evaluations(evaluator_id, evaluator_name);

CREATE INDEX IF NOT EXISTS idx_contract_evaluations_active
    ON contract_evaluations(is_deleted, status);
