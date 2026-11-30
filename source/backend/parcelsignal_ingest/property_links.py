"""Bounded PID/account evidence. No transitive closure or ownership inference."""
from __future__ import annotations
from typing import Any

SOURCE = 'hrm_parcel_accounts'
# Keep identical in indexes and predicates. The feed sometimes publishes numeric IDs.
def source_id(name: str) -> str:
    return f"CASE WHEN attributes_json::jsonb->>'{name}' ~ '^[0-9]{{1,8}}$' THEN lpad(attributes_json::jsonb->>'{name}',8,'0') END"


def exists(con: Any, table: str) -> bool:
    return con.execute('SELECT to_regclass(%s)', (table,)).fetchone()[0] is not None


def initialize(con: Any) -> None:
    if exists(con, 'cross_source_records'):
        for name in ('AAN', 'PID'):
            con.execute(f"CREATE INDEX IF NOT EXISTS idx_identifier_hrm_{name.lower()} ON cross_source_records (({source_id(name)})) WHERE dataset_id='{SOURCE}'")
    if exists(con, 'nsprd_spatial_pid_bridge'):
        con.execute('CREATE INDEX IF NOT EXISTS idx_identifier_spatial_aan ON nsprd_spatial_pid_bridge(aan)')


def source_accounts(con: Any, candidates: list[str]) -> set[str]:
    if not exists(con, 'cross_source_records'):
        return set()
    return {r[0] for r in con.execute(f"SELECT {source_id('AAN')} FROM cross_source_records WHERE dataset_id='{SOURCE}' AND {source_id('PID')} = ANY(%s)", (candidates,)).fetchall() if r[0]}


def search_clause(con: Any, query: str, columns: set[str] | None = None) -> tuple[str, list[Any]]:
    from .property_search import parse_identifier, property_search_clause
    clause, params = property_search_clause(query, columns)
    identifier = parse_identifier(query)
    if identifier is None or identifier[0] == 'aan' or not identifier[1] or (columns is not None and 'aan' not in columns):
        return clause, params
    candidates = identifier[1]
    placeholders = ','.join('%s' for _ in candidates)
    linked_aans = source_accounts(con, candidates)
    for table in ('spatial_pid_aan_bridge', 'nsprd_spatial_pid_bridge'):
        if exists(con, table):
            linked_aans.update(r[0] for r in con.execute(f"SELECT aan FROM {table} WHERE pid IN ({placeholders}) AND NULLIF(aan,'') IS NOT NULL", candidates).fetchall())
    if linked_aans:
        clause = f"({clause} OR aan = ANY(%s))"
        params.append(sorted(linked_aans))
    return clause, params


def links(con: Any, aan: str, offset: int = 0, limit: int = 25) -> dict[str, Any] | None:
    subject = con.execute('SELECT * FROM property_intelligence WHERE aan=%s LIMIT 1', (aan,)).fetchone()
    if subject is None:
        return None
    subject = dict(subject)
    pids = set(filter(None, [subject.get('pid')]))
    # The source can publish several PIDs for an account; do not collapse to its primary PID.
    source_ready = exists(con, 'cross_source_records')
    source_rows = []
    if source_ready:
        source_rows = [dict(r) for r in con.execute(f"SELECT record_key, {source_id('AAN')} AS aan, {source_id('PID')} AS pid, fetched_at FROM cross_source_records WHERE dataset_id='{SOURCE}' AND {source_id('AAN')}=%s", (aan,)).fetchall()]
        pids.update(r['pid'] for r in source_rows if r['pid'])
    for table in ('spatial_pid_aan_bridge', 'nsprd_spatial_pid_bridge'):
        if exists(con, table):
            pids.update(r['pid'] for r in con.execute(f"SELECT pid FROM {table} WHERE aan=%s", (aan,)).fetchall() if r['pid'])
    edges = {}
    def add(a, p, basis, source, reference=None, observed=None, method=None):
        if not a or not p:
            return
        key = (a, p, basis)
        edge = edges.setdefault(key, dict(aan=a, pid=p, basis=basis, evidence=[]))
        evidence = dict(source=source, reference=reference, observed_at=observed, method=method)
        if evidence not in edge['evidence']:
            edge['evidence'].append(evidence)
    if source_ready and pids:
        source_rows += [dict(r) for r in con.execute(f"SELECT record_key, {source_id('AAN')} AS aan, {source_id('PID')} AS pid, fetched_at FROM cross_source_records WHERE dataset_id='{SOURCE}' AND {source_id('PID')} = ANY(%s)", (sorted(pids),)).fetchall()]
    for r in source_rows:
        add(r['aan'], r['pid'], 'source_recorded', SOURCE, r['record_key'], r['fetched_at'], 'Identifiers published together in the municipal parcel/account record')
    for table in ('spatial_pid_aan_bridge', 'nsprd_spatial_pid_bridge'):
        if exists(con, table):
            for r in con.execute(f"SELECT * FROM {table} WHERE aan=%s OR pid=ANY(%s)", (aan, sorted(pids))).fetchall():
                r = dict(r)
                add(r['aan'], r['pid'], 'spatial_inferred', table, r.get('source_objectid'), r.get('matched_at'), r.get('method') or 'Assessment point within parcel boundary; not a publisher-confirmed account link')
    # Stored associations are useful, but enrichment labels alone cannot prove the publisher supplied the pair.
    stored = con.execute('SELECT * FROM property_intelligence WHERE aan=%s OR pid=ANY(%s)', (aan, sorted(pids))).fetchall()
    for row in stored:
        r = dict(row); a, p = r.get('aan'), r.get('pid')
        if not a or not p or any((a,p,b) in edges for b in ('source_recorded','spatial_inferred')):
            continue
        inferred = 'nsprd_spatial_pid_bridge' in str(r.get('enrichment_sources') or '').split(',')
        add(a, p, 'spatial_inferred' if inferred else 'stored_unverified', 'property_intelligence', a, method='Spatial enrichment' if inferred else 'Stored primary association; original linking method is not established')
    records = sorted(edges.values(), key=lambda e: (e['basis'] != 'source_recorded', e['aan'] != aan, e['aan'], e['pid'], e['basis']))
    page = records[offset:offset+limit]
    accounts = sorted({e['aan'] for e in page})
    properties = {r['aan']:dict(r) for r in con.execute('SELECT * FROM property_intelligence WHERE aan=ANY(%s)', (accounts,)).fetchall()} if accounts else {}
    for e in page:
        e['property'] = properties.get(e['aan'])
        e['multiple_accounts'] = len({x['aan'] for x in records if x['pid'] == e['pid']}) > 1
    return dict(aan=aan, total=len(records), offset=offset, limit=limit, results=page,
                note='Current observed links only; coverage is incomplete. Multiple accounts may refer to one parcel. Spatial matches are inferred, not confirmed. These links do not establish ownership or membership in a sale.')
