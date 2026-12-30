"""Daily master refresh. Keep separate checkpoints for independent data sources."""
import logging
import threading
from contextvars import ContextVar
from time import monotonic

from timezone_config import get_korean_time

_sources = (
    ("partners", "PARTNERS_QUERY"),
    ("accidents", "ACCIDENTS_QUERY"),
    ("employees", "EMPLOYEE_QUERY"),
    ("departments", "DEPARTMENT_QUERY"),
    ("buildings", "BUILDING_QUERY"),
    ("contractors", "CONTRACTOR_QUERY"),
    ("divisions", "DIVISION_QUERY"),
)
_metrics = ContextVar("sync_metrics", default=None)


class DailyMasterSync:
    def __init__(self):
        self.lock = threading.Lock()
        self.completed_day = None

    def run(self, sync, force=False):
        if not self.lock.acquire(blocking=not force):
            return {"success": False, "busy": True, "failed": []}
        try:
            today = get_korean_time().date()
            if not force and self.completed_day == today:
                return {"success": True, "updated": [], "failed": []}
            self.completed_day = None
            started = monotonic()
            logging.info("[MASTER SYNC] Checking targets date=%s force=%s", today, force)
            result = sync(force=force)
            if result["success"]:
                self.completed_day = today
            logging.log(logging.INFO if result["success"] else logging.WARNING,
                        "[MASTER SYNC] date=%s elapsed=%.2fs result=%s",
                        today, monotonic() - started, result)
            return result
        finally:
            self.lock.release()


def count_rows(**counts):
    stats = _metrics.get()
    if stats is not None:
        stats.update(counts)


def refresh(conn, manager, force=False):
    # Session lock spans the independent commits. Never retain it on a pooled connection.
    if not conn.execute("SELECT pg_try_advisory_lock(hashtextextended('portal:master-daily',0)) AS ok").fetchone()["ok"]:
        return {"success": False, "busy": True, "failed": []}
    try:
        return _refresh_locked(conn, manager, force)
    finally:
        conn.rollback()
        conn.execute("SELECT pg_advisory_unlock(hashtextextended('portal:master-daily',0))")


def _refresh_locked(conn, manager, force):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS master_sync_targets (
            name TEXT PRIMARY KEY, last_attempt TIMESTAMP NOT NULL, last_success TIMESTAMP,
            succeeded BOOLEAN NOT NULL, fetched BIGINT, applied BIGINT, error_kind TEXT
        )
    """)
    now = get_korean_time().replace(tzinfo=None)
    states = {row["name"]: row for row in conn.execute("SELECT * FROM master_sync_targets").fetchall()}
    conn.commit()
    pending = []
    for name, key in _sources:
        section = "LOCAL_DATA_QUERIES" if name == "employees" else "MASTER_DATA_QUERIES"
        if not manager.config.has_option(section, key):
            continue
        last = states.get(name)
        if not force and last and last["succeeded"] and last["last_success"] and last["last_success"].date() == now.date():
            continue
        pending.append(name)
    result = {"success": True, "updated": [], "failed": []}
    if not pending:
        return result
    manager.init_local_tables()
    for name in pending:
        stats = {"fetched": None, "applied": 0}
        token = _metrics.set(stats)
        try:
            ok = bool(getattr(manager, f"sync_{name}_from_external_db")())
            error = None if ok else "not_applied"
        except Exception as exc:
            ok, error = False, type(exc).__name__
        finally:
            _metrics.reset(token)
        done = get_korean_time().replace(tzinfo=None)
        conn.execute("""
            INSERT INTO master_sync_targets(name, last_attempt, last_success, succeeded, fetched, applied, error_kind)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (name) DO UPDATE SET last_attempt = excluded.last_attempt,
                last_success = COALESCE(excluded.last_success, master_sync_targets.last_success),
                succeeded = excluded.succeeded, fetched = excluded.fetched,
                applied = excluded.applied, error_kind = excluded.error_kind
        """, (name, done, done if ok else None, ok, stats["fetched"], stats["applied"] if ok else 0, error))
        result["updated" if ok else "failed"].append(name)
        logging.log(logging.INFO if ok else logging.ERROR, "master sync target=%s ok=%s fetched=%s applied=%s error=%s",
                    name, ok, stats["fetched"], stats["applied"] if ok else 0, error)
        if name == pending[-1] and not result["failed"]:
            conn.execute("""INSERT INTO master_sync_state(id, last_master_sync) VALUES (1, %s)
                            ON CONFLICT (id) DO UPDATE SET last_master_sync=excluded.last_master_sync""", (done,))
        conn.commit()
    result["success"] = not result["failed"]
    return result


def replace_partners(conn, rows, received, min_percent):
    """Validate a complete snapshot before switching. Caller owns the transaction."""
    if not 0 <= min_percent <= 100:
        raise ValueError("PARTNER_SYNC_MIN_PERCENT must be between 0 and 100")
    unique = {}
    for row in rows:
        if row[0] in unique and unique[row[0]] != row:
            raise ValueError("Conflicting partner records")
        unique[row[0]] = row
    if not unique or len(unique) * 100 < received * min_percent:
        raise ValueError("Insufficient valid partner records")
    fields = ("business_number,company_name,partner_class,business_type_major,business_type_minor,"
              "hazard_work_flag,representative,address,average_age,annual_revenue,transaction_count,permanent_workers")
    conn.execute(f"CREATE TEMP TABLE incoming_partners ON COMMIT DROP AS SELECT {fields} FROM partners_cache WITH NO DATA")
    conn.cursor().executemany(f"INSERT INTO incoming_partners ({fields}) VALUES ({','.join(['%s'] * 12)})",
                             list(unique.values()))
    conn.execute("LOCK TABLE partners_cache IN SHARE ROW EXCLUSIVE MODE")
    previous = conn.execute("SELECT count(*) AS n FROM partners_cache").fetchone()["n"]
    if len(unique) * 100 < previous * min_percent:
        raise ValueError("Partner snapshot smaller than configured minimum")
    conn.execute("""CREATE TEMP TABLE previous_partner_flags ON COMMIT DROP AS
                    SELECT business_number, is_deleted FROM partners_cache""")
    conn.execute("DELETE FROM partners_cache")
    conn.execute(f"""INSERT INTO partners_cache ({fields},is_deleted)
                     SELECT incoming.*, COALESCE(previous.is_deleted,0) FROM incoming_partners incoming
                     LEFT JOIN previous_partner_flags previous USING (business_number)""")
    return len(unique)
