ALTER TABLE contract_evaluations
    ADD COLUMN IF NOT EXISTS company_name TEXT,
    ADD COLUMN IF NOT EXISTS business_number TEXT;
