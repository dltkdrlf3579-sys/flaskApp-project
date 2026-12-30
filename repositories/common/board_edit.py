"""Shared PostgreSQL edit primitives. The repository owns the transaction."""

import json

from db.schema import quote_identifier, visible_column_names


def board_columns(conn, cache, table, identifier):
    """Only a successful, nonempty lookup can outlive the current request."""
    key = table.lower()
    if key in cache:
        return cache[key]
    names = sorted(visible_column_names(conn, key))
    if not names:
        raise RuntimeError(f"Cannot resolve columns for {table}")
    # A table may be visible before all its required columns are restored.
    # Allow callers to inspect it, but never retain an incomplete layout.
    payload = "detailed_content" if key.endswith("_details") else "custom_data"
    if identifier in names and payload in names:
        cache[key] = names
    return names


def require_columns(columns, table, *required):
    missing = set(required).difference(columns)
    if missing:
        raise RuntimeError(f"{table} missing required columns: {sorted(missing)}")


def edit_post(conn, table, columns, key, identifier, custom_data, actor, *,
              detail_table, detail_columns, content, fallback_creator=False):
    """Lock the current row before merging. A missing parent is never inserted."""
    require_columns(columns, table, key, "custom_data")
    require_columns(detail_columns, detail_table, key, "detailed_content")
    active = " AND COALESCE(is_deleted::text, '0') IN ('0', 'false')" if "is_deleted" in columns else ""
    pk = quote_identifier(key)
    parent = quote_identifier(table)
    row = conn.execute(
        f"SELECT custom_data FROM {parent} WHERE {pk} = %s{active} FOR UPDATE",
        (identifier,),
    ).fetchone()
    if not row:
        return False

    fields, params = [], []
    if custom_data:
        original = row["custom_data"]
        if isinstance(original, str):
            original = json.loads(original) if original.strip() else {}
        if original is not None and not isinstance(original, dict):
            raise RuntimeError("Unexpected stored board field format")
        # Only top-level fields are patched. Submitting [] or "" intentionally clears a field.
        fields.append("custom_data = %s")
        params.append(json.dumps({**(original or {}), **custom_data}, ensure_ascii=False))
    if "updated_at" in columns:
        fields.append("updated_at = CURRENT_TIMESTAMP")
    if actor and "updated_by" in columns:
        fields.append("updated_by = %s")
        params.append(actor)
    elif actor and fallback_creator and "created_by" in columns:
        fields.append("created_by = %s")
        params.append(actor)
    if fields:
        changed = conn.execute(
            f"UPDATE {parent} SET {', '.join(fields)} WHERE {pk} = %s{active}",
            [*params, identifier],
        ).rowcount
        if changed != 1:
            raise RuntimeError("Unexpected board update count")
    if content is None:
        return True

    # Some older posts have no detail yet, and some detail tables have no timestamp.
    child = quote_identifier(detail_table)
    stamp = ", updated_at = CURRENT_TIMESTAMP" if "updated_at" in detail_columns else ""
    changed = conn.execute(
        f"UPDATE {child} SET detailed_content = %s{stamp} WHERE {pk} = %s",
        (content, identifier),
    ).rowcount
    if changed == 0:
        changed = conn.execute(
            f"INSERT INTO {child} ({pk}, detailed_content) VALUES (%s, %s)",
            (identifier, content),
        ).rowcount
    if changed != 1:
        raise RuntimeError("Unexpected detail update count")
    return True


def detail_content(data, default=None):
    """An omitted editor must not replace a saved body. A blank editor clears it."""
    value = data.get("detailed_content")
    if value is None:
        value = next((data[k] for k in ("detail_content", "detailedContent", "content")
                      if data.get(k) not in (None, "")), default)
    if isinstance(value, (tuple, list)):
        value = value[0] if value else ""
    return None if value is None else str(value)
