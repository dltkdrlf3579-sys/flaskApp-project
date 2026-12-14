import json
from collections import Counter
from datetime import timedelta

from db_connection import get_db_connection


def period_dates(days, unit, today):
    selected = {}
    for day in sorted(days):
        if day > today:
            continue
        if unit == 'week':
            if day.weekday() > 4:
                continue
            key = day - timedelta(days=day.weekday())
        elif unit == 'month':
            key = (day.year, day.month)
        elif unit == 'quarter':
            key = (day.year, (day.month - 1) // 3)
        elif unit == 'year':
            key = day.year
        elif unit == 'day':
            key = day
        else:
            raise ValueError('Invalid trend period')
        selected[key] = day
    return list(selected.values())[-30:]


def save_daily(source, captured, rows):
    with get_db_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS navigator_daily_snapshot (
                source TEXT NOT NULL, snapshot_day DATE NOT NULL,
                captured_at TIMESTAMPTZ NOT NULL, metrics JSONB NOT NULL,
                PRIMARY KEY (source, snapshot_day)
            )
        """)
        conn.execute("""
            INSERT INTO navigator_daily_snapshot (source, snapshot_day, captured_at, metrics)
            VALUES (%s, %s, %s, %s::jsonb)
            ON CONFLICT (source, snapshot_day) DO UPDATE
            SET captured_at = EXCLUDED.captured_at, metrics = EXCLUDED.metrics
            WHERE navigator_daily_snapshot.captured_at < EXCLUDED.captured_at
        """, (source, captured.date(), captured, json.dumps(rows, ensure_ascii=False)))


def summarize(rows, work_id, use_roster):
    roster = set()
    partners = set()
    counts = Counter()
    for row in rows:
        if row['work'].casefold() == 'contract_evaluation':
            roster.update(row['numbers'])
        if not work_id or row['work'] == work_id:
            partners.update(row['numbers'])
            counts.update(row['counts'])
    if use_roster:
        partners.intersection_update(roster)
    return {'partners': len(partners), 'counts': dict(counts)}


def read_trend(settings, unit, today, work_id, visible):
    source = settings['source']
    use_roster = any(work['id'].casefold() == 'contract_evaluation' for work in settings['works'])
    with get_db_connection() as conn:
        days = conn.execute(
            'SELECT snapshot_day FROM navigator_daily_snapshot WHERE source = %s', (source,)
        ).fetchall()
        dates = period_dates([row['snapshot_day'] for row in days], unit, today)
        if not dates:
            return []
        placeholders = ', '.join(['%s'] * len(dates))
        records = conn.execute(f"""
            SELECT snapshot_day, metrics FROM navigator_daily_snapshot
            WHERE source = %s AND snapshot_day IN ({placeholders}) ORDER BY snapshot_day
        """, (source, *dates))
        return [{'date': row['snapshot_day'].isoformat(),
                 **summarize(visible(row['metrics']), work_id, use_roster)}
                for row in records.fetchall()]
