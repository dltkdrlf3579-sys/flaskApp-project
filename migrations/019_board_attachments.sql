-- Run once before switching the portal. This block is atomic and safe to repeat.
DO $migration$
DECLARE
    entry record;
    required text;
    missing text[];
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('portal:attachment-schema', 0));
    FOR entry IN SELECT * FROM (VALUES
        ('accident_attachments', 'accident_number'),
        ('safety_instruction_attachments', 'issue_number'),
        ('follow_sop_attachments', 'work_req_no'),
        ('full_process_attachments', 'fullprocess_number'),
        ('change_request_attachments', 'request_number'),
        ('safe_workplace_attachments', 'safeplace_no'),
        ('subcontract_approval_attachments', 'approval_number'),
        ('subcontract_report_attachments', 'report_number')
    ) AS boards(tbl, key_name)
    LOOP
        EXECUTE format('CREATE TABLE IF NOT EXISTS %I (
            id SERIAL PRIMARY KEY, %I TEXT NOT NULL, file_name TEXT NOT NULL, file_path TEXT NOT NULL
        )', entry.tbl, entry.key_name);
        missing := ARRAY[]::text[];
        FOREACH required IN ARRAY ARRAY['id', entry.key_name, 'file_name', 'file_path']
        LOOP
            IF NOT EXISTS (
                SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass(entry.tbl)
                  AND attname = required AND attnum > 0 AND NOT attisdropped
            ) THEN
                missing := array_append(missing, required);
            END IF;
        END LOOP;
        IF cardinality(missing) > 0 THEN
            RAISE EXCEPTION 'Attachment table % is missing required columns %', entry.tbl, missing;
        END IF;
        EXECUTE format('ALTER TABLE %I
            ADD COLUMN IF NOT EXISTS file_size BIGINT,
            ADD COLUMN IF NOT EXISTS description TEXT,
            ADD COLUMN IF NOT EXISTS mime_type TEXT,
            ADD COLUMN IF NOT EXISTS uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            ADD COLUMN IF NOT EXISTS uploaded_by TEXT DEFAULT ''system'',
            ADD COLUMN IF NOT EXISTS is_deleted INTEGER DEFAULT 0', entry.tbl);
        EXECUTE format('CREATE INDEX IF NOT EXISTS %I ON %I (%I)',
                       'idx_' || entry.tbl || '_' || entry.key_name, entry.tbl, entry.key_name);
    END LOOP;
    CREATE TABLE IF NOT EXISTS board_attachment_cleanup (
        id BIGSERIAL PRIMARY KEY, source_table text NOT NULL, file_path text NOT NULL,
        created_at timestamp DEFAULT CURRENT_TIMESTAMP
    );
END
$migration$;
