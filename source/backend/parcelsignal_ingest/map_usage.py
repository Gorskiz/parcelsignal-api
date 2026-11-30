"""Anonymous first-party map events and owner-only aggregate reporting."""
from __future__ import annotations

import os
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from . import db

HALIFAX = ZoneInfo('America/Halifax')


class UsageEvent(BaseModel):
    model_config = ConfigDict(extra='forbid')
    event_id: UUID
    visitor_id: UUID
    session_id: UUID
    name: Literal['map_visit', 'search', 'property_click']
    source: Literal['map', 'location', 'boundary', 'result', 'filters'] = 'map'
    result_count: int | None = Field(default=None, ge=0, le=300)


class EventBatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    events: list[UsageEvent] = Field(min_length=1, max_length=2)


class Exclusion(BaseModel):
    model_config = ConfigDict(extra='forbid')
    visitor_id: UUID


def owner_emails() -> set[str]:
    return {s.strip().lower() for s in os.environ.get('PARCELSIGNAL_USAGE_OWNER_EMAILS', '').split(',') if s.strip()}


def internal_email(email: str) -> bool:
    configured = os.environ.get('PARCELSIGNAL_USAGE_INTERNAL_EMAILS', '') + ',' + os.environ.get('PARCELSIGNAL_TEST_ACCOUNT_EMAIL', '')
    return email.strip().lower() in owner_emails() | {s.strip().lower() for s in configured.split(',') if s.strip()}


def ensure_schema(con):
    if not con.execute("SELECT to_regclass(format('%I.map_usage_events', current_schema()))").fetchone()[0]:
        # Serialize first-use bootstrap across concurrent requests.
        with con.transaction():
            con.execute('SELECT pg_advisory_xact_lock(76329301)')
            con.execute((Path(__file__).parent / 'migrations/008_map_usage.sql').read_text())


def exclude(visitor_id: UUID):
    with db.connection() as con:
        ensure_schema(con)
        with con.transaction():
            con.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (str(visitor_id),))
            con.execute('INSERT INTO map_usage_exclusions (visitor_id) VALUES (%s) ON CONFLICT DO NOTHING', (visitor_id,))
            con.execute('DELETE FROM map_usage_events WHERE visitor_id=%s', (visitor_id,))


def record(events: list[UsageEvent], *, now: datetime | None = None):
    stamp = now or datetime.now(UTC)
    with db.connection() as con:
        ensure_schema(con)
        with con.transaction():
            for visitor in sorted({str(e.visitor_id) for e in events}):
                con.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (visitor,))
            for e in events:
                con.execute('''INSERT INTO map_usage_events (event_id, visitor_id, session_id, name, source, result_count, occurred_at)
                    SELECT %s,%s,%s,%s,%s,%s,%s WHERE NOT EXISTS (SELECT 1 FROM map_usage_exclusions WHERE visitor_id=%s)
                    ON CONFLICT (event_id) DO NOTHING''', (e.event_id, e.visitor_id, e.session_id, e.name, e.source, e.result_count, stamp, e.visitor_id))


def summary(*, now: datetime | None = None):
    stamp = now or datetime.now(UTC)
    today = stamp.astimezone(HALIFAX).date()
    start = datetime.combine(today - timedelta(days=6), time.min, HALIFAX)
    previous = datetime.combine(today - timedelta(days=13), time.min, HALIFAX)
    with db.connection() as con:
        ensure_schema(con)
        # Retention is also enforced by the scheduled cleanup command.
        con.execute('DELETE FROM map_usage_events WHERE occurred_at < %s', (stamp - timedelta(days=90),))
        con.execute('DELETE FROM map_usage_exclusions WHERE created_at < %s', (stamp - timedelta(days=180),))

        def aggregate(begin, end):
            return dict(con.execute('''SELECT count(DISTINCT visitor_id) AS visitors,
                count(DISTINCT session_id) AS sessions,
                count(DISTINCT visitor_id) FILTER (WHERE name IN ('search','property_click')) AS engaged_visitors,
                count(*) FILTER (WHERE name='search') AS searches,
                count(*) FILTER (WHERE name='property_click') AS property_clicks,
                count(DISTINCT visitor_id) FILTER (WHERE EXISTS (
                  SELECT 1 FROM map_usage_events earlier WHERE earlier.visitor_id=e.visitor_id
                  AND (earlier.occurred_at AT TIME ZONE 'America/Halifax')::date < (e.occurred_at AT TIME ZONE 'America/Halifax')::date
                )) AS returning_visitors
                FROM map_usage_events e WHERE occurred_at >= %s AND occurred_at <= %s''', (begin, end)).fetchone())

        current = aggregate(start, stamp)
        prior = aggregate(previous, start - timedelta(microseconds=1))
        daily = [dict(r) for r in con.execute('''SELECT to_char(d.day,'YYYY-MM-DD') AS date,
            count(DISTINCT e.visitor_id) AS visitors,
            count(DISTINCT e.visitor_id) FILTER (WHERE name IN ('search','property_click')) AS engaged_visitors,
            count(*) FILTER (WHERE name='search') AS searches,
            count(*) FILTER (WHERE name='property_click') AS property_clicks
            FROM generate_series(%s::date,%s::date,interval '1 day') d(day)
            LEFT JOIN map_usage_events e ON (e.occurred_at AT TIME ZONE 'America/Halifax')::date=d.day::date AND e.occurred_at <= %s
            GROUP BY d.day ORDER BY d.day''', (start.date(), today, stamp)).fetchall()]
        first = con.execute('SELECT min(occurred_at) FROM map_usage_events').fetchone()[0]
    return {'current': current, 'previous': prior, 'daily': daily, 'timezone': 'America/Halifax', 'as_of': stamp.isoformat(),
            'first_event_at': first.isoformat() if first else None, 'period_start': start.date().isoformat(), 'period_end': today.isoformat()}


def cleanup():
    with db.connection() as con:
        ensure_schema(con)
        con.execute("DELETE FROM map_usage_events WHERE occurred_at < now() - interval '90 days'")
        con.execute("DELETE FROM map_usage_exclusions WHERE created_at < now() - interval '180 days'")


if __name__ == '__main__':
    cleanup()
