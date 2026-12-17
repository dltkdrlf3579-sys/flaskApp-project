-- Per-job counters only. No source text, credentials, filenames or employee information.
ALTER TABLE contract_evaluation_jobs ADD COLUMN IF NOT EXISTS api_metrics JSONB;
