-- Read-only. Run twice in autocommit mode, 60 seconds apart, comparing the same job_id.
-- API timestamps cover all jobs on this DB and only indicate request admission.
WITH latest AS (
    SELECT DISTINCT ON (j.evaluation_id) j.*
    FROM contract_evaluation_jobs j
    JOIN contract_evaluations e ON e.evaluation_id = j.evaluation_id
    WHERE e.is_deleted = 0
    ORDER BY j.evaluation_id, j.id DESC
), jobs AS (
    SELECT * FROM latest
    ORDER BY (status IN ('running','queued')) DESC, id DESC LIMIT 10
)
SELECT j.evaluation_id, j.id AS job_id, j.execution_mode, j.status, j.stage,
       j.progress_message, j.progress_current, j.progress_total,
       date_trunc('second', clock_timestamp()::timestamp - j.heartbeat_at) AS heartbeat_age,
       date_trunc('second', clock_timestamp()::timestamp - j.updated_at) AS progress_age,
       d.complete_files, d.partial_files, d.failed_files,
       (SELECT count(*) FROM contract_evaluation_job_inputs i WHERE i.job_id = j.id) AS total_files,
       d.last_file_saved_at,
       (SELECT count(*) FROM contract_evaluation_item_results r
         WHERE r.job_id = j.id AND r.status = 'scored') AS scored_items,
       (SELECT count(*) FROM contract_evaluation_api_calls
         WHERE started_at >= clock_timestamp() - interval '60 seconds') AS db_requests_60s,
       j.error_message
FROM jobs j
CROSS JOIN LATERAL (
    SELECT count(*) FILTER (WHERE extraction_status = 'completed') AS complete_files,
           count(*) FILTER (WHERE extraction_status = 'partial') AS partial_files,
           count(*) FILTER (WHERE extraction_status = 'failed') AS failed_files,
           max(updated_at) AS last_file_saved_at
    FROM contract_evaluation_documents WHERE job_id = j.id
) d
ORDER BY (j.status IN ('running','queued')) DESC, j.id DESC;
