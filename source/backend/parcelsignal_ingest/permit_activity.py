"""Public aggregate counts for the permit-alert landing page."""
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from . import db

SOURCES = ('hrm_building', 'hrm_construction', 'hrm_engineering', 'hrm_landuse')


def recent_activity(conn=None, *, now=None):
    if conn is None:
        with db.connection() as conn:
            return recent_activity(conn, now=now)
    now = now or datetime.now(UTC)
    today = now.astimezone(ZoneInfo('America/Halifax')).date()
    start = today - timedelta(days=29)
    # One snapshot keeps the counts and their source freshness consistent.
    with conn.transaction():
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        exists = conn.execute("SELECT to_regclass('project_sources') IS NOT NULL AND to_regclass('projects') IS NOT NULL").fetchone()[0]
        sources = conn.execute('SELECT source_id,status,last_success_at FROM project_sources WHERE source_id=ANY(%s)', (list(SOURCES),)).fetchall() if exists else []
        available = len(sources) == len(SOURCES) and all(s['last_success_at'] for s in sources)
        checked = min(s['last_success_at'] for s in sources) if available else None
        stale = available and any(s['status'] != 'healthy' or now - s['last_success_at'] > timedelta(hours=36) for s in sources)
        communities = None
        if available:
            rows = conn.execute('''SELECT upper(trim(data->>'community')) AS community, count(*) AS count
                FROM projects WHERE jurisdiction='HRM' AND kind='permit'
                AND source_id=ANY(%s) AND data->>'submitted_date' BETWEEN %s AND %s
                AND upper(trim(data->>'community')) IN ('HALIFAX','DARTMOUTH')
                GROUP BY 1''', (list(SOURCES), start.isoformat(), today.isoformat())).fetchall()
            counts = {row['community']: row['count'] for row in rows}
            communities = {'Halifax': counts.get('HALIFAX', 0), 'Dartmouth': counts.get('DARTMOUTH', 0)}
    return dict(status='unavailable' if not available else 'stale' if stale else 'ready',
                days=30, start_date=start.isoformat(), end_date=today.isoformat(),
                timezone='America/Halifax', date_basis='submitted_date',
                communities=communities, total=sum(communities.values()) if available else None,
                last_checked_at=checked.isoformat() if checked else None,
                as_of=now.isoformat())
