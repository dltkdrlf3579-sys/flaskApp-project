ALTER TABLE ai_training_materials
    ADD COLUMN IF NOT EXISTS updated_by_name TEXT,
    ADD COLUMN IF NOT EXISTS updated_department_id TEXT,
    ADD COLUMN IF NOT EXISTS updated_department_name TEXT;

ALTER TABLE ai_training_material_files
    ADD COLUMN IF NOT EXISTS uploaded_by TEXT,
    ADD COLUMN IF NOT EXISTS uploaded_by_name TEXT,
    ADD COLUMN IF NOT EXISTS uploaded_department_id TEXT,
    ADD COLUMN IF NOT EXISTS uploaded_department_name TEXT;
