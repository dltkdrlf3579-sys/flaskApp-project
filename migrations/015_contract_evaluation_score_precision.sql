-- Preserve fractional scores from the Excel risk and SOP conversions.
ALTER TABLE contract_evaluation_item_results ALTER COLUMN score TYPE NUMERIC;
