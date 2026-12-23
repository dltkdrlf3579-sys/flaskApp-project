"""Read one dynamic board's layout using one connection, with no per-row lookups."""

from db.schema import quote_identifier
from utils.board_layout import order_value, sort_columns, sort_sections


class BoardLayoutMixin:
    def fetch_layout(self):
        sections_table = quote_identifier(self.section_table)
        columns_table = quote_identifier(self.column_table)
        with self.connection() as conn:
            # Count even disabled/deleted keys as present. Never recreate a
            # section that an administrator intentionally hid.
            rows = conn.execute(f"SELECT * FROM {sections_table} ORDER BY section_order").fetchall()
            present = {row["section_key"] for row in rows}
            missing = [entry for entry in self.default_sections if entry[0] not in present]
            if missing:
                values = ", ".join(["(%s, %s, %s, 1, 0)"] * len(missing))
                conn.execute(
                    f"""INSERT INTO {sections_table}
                            (section_key, section_name, section_order, is_active, is_deleted)
                        VALUES {values} ON CONFLICT (section_key) DO NOTHING""",
                    tuple(value for entry in missing for value in entry),
                )
                conn.commit()
                # Another first request might have inserted one of the defaults.
                rows = conn.execute(f"SELECT * FROM {sections_table} ORDER BY section_order").fetchall()
            sections = sort_sections(
                dict(row) for row in rows
                if row["is_active"] in (None, 1) and row["is_deleted"] in (None, 0)
            )
            columns = conn.execute(
                f"""SELECT * FROM {columns_table}
                    WHERE COALESCE(is_active, 1) = 1 AND COALESCE(is_deleted, 0) = 0
                    ORDER BY column_order"""
            ).fetchall()
        order = {s["section_key"]: order_value(s["section_order"]) for s in sections}
        return sections, sort_columns((dict(row) for row in columns), order)
