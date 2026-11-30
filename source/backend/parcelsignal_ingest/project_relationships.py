"""Explicit many-to-many project/parcel/civic/assessment evidence."""
from __future__ import annotations

import json
from datetime import UTC,datetime
from pathlib import Path

from psycopg.types.json import Jsonb

from .research import address_key


def initialize(conn):
    conn.execute((Path(__file__).parent/'migrations/003_project_relationships.sql').read_text())


def record(conn,project_id,data,observation_id,now):
    # Historical versions retain their original PID/address lists in observations.
    conn.execute("DELETE FROM project_relationships WHERE project_id=%s AND entity_type IN ('parcel','civic','assessment','building')",(project_id,))
    for pid in data['pids']:
        conn.execute('''INSERT INTO project_relationships VALUES (%s,'parcel',%s,'publisher_pid','published',%s,%s,%s)''',
            (project_id,pid,Jsonb(dict(source_pids=data['pids'],multi_parcel=len(data['pids'])>1)),observation_id,now))
    if data.get('building_id'):
        key=json.dumps([data['jurisdiction'],data['building_id']])
        conn.execute("INSERT INTO project_relationships VALUES (%s,'building',%s,'publisher_building_id','published',%s,%s,%s)",
            (project_id,key,Jsonb(dict(building_id=data['building_id'],unit_identifier=data.get('unit_identifier'))),observation_id,now))
    if data['address']:
        # Municipality is part of civic identity; unit strings are not stripped.
        key=json.dumps([data['jurisdiction'],address_key(data['address']),data['community'].upper(),data.get('unit_identifier')])
        conn.execute("INSERT INTO project_relationships VALUES (%s,'civic',%s,'publisher_address','published',%s,%s,%s)",
            (project_id,key,Jsonb(dict(address=data['address'],community=data['community'],jurisdiction=data['jurisdiction'])),observation_id,now))


def reconcile(conn):
    """Rebuild only assessment links; published PIDs remain authoritative.

    No FK to the replaced property table. A PID may have many assessment accounts,
    and an application may have many PIDs. Address-only candidates stay unresolved.
    """
    now=datetime.now(UTC)
    with conn.transaction():
        conn.execute('SELECT pg_advisory_xact_lock(781943061)')
        conn.execute("DELETE FROM project_relationships WHERE entity_type='assessment'")
        exists=conn.execute("SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='property_intelligence')").fetchone()[0]
        if exists:
            bridge=conn.execute("SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='spatial_pid_aan_bridge')").fetchone()[0]
            nsprd=conn.execute("SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='nsprd_spatial_pid_bridge')").fetchone()[0]
            bridge_join="LEFT JOIN spatial_pid_aan_bridge b ON b.aan=p.aan AND b.pid=r.entity_key" if bridge else ""
            if nsprd:
                bridge_join += " LEFT JOIN nsprd_spatial_pid_bridge n ON n.aan=p.aan AND n.pid=r.entity_key"
            inferred=' OR '.join((["b.aan IS NOT NULL"] if bridge else []) + (["n.aan IS NOT NULL"] if nsprd else [])) or 'FALSE'
            method=f"CASE WHEN {inferred} THEN 'published_pid_via_spatial_assessment_bridge' ELSE 'published_pid_to_assessment' END"
            confidence=f"CASE WHEN {inferred} THEN 'candidate' ELSE 'exact' END"
            bridge_evidence=",'spatial_bridge_method',b.method,'spatial_bridge_confidence',b.confidence" if bridge else ""
            if nsprd:
                source_cases="WHEN b.aan IS NOT NULL THEN 'spatial_pid_aan_bridge' " if bridge else ""
                bridge_evidence += f",'spatial_bridge_source',CASE {source_cases}WHEN n.aan IS NOT NULL THEN 'nsprd_spatial_pid_bridge' END,'nsprd_bridge_matched_at',n.matched_at"
            conn.execute(f'''INSERT INTO project_relationships(project_id,entity_type,entity_key,method,confidence,evidence,observation_id,recorded_at)
                SELECT DISTINCT r.project_id,'assessment',p.aan,{method},{confidence},
                  jsonb_build_object('pid',r.entity_key,'aan',p.aan,'civic_address',p.civic_address,'assessment_year',p.pvsc_tax_year{bridge_evidence}),r.observation_id,%s
                FROM project_relationships r JOIN property_intelligence p
                 ON lpad(trim(p.pid),8,'0')=r.entity_key
                {bridge_join}
                WHERE r.entity_type='parcel' AND r.confidence='published' AND trim(p.pid) ~ '^[0-9]{{1,8}}$'
                ON CONFLICT DO NOTHING''',(now,))
        counts=conn.execute('''SELECT count(DISTINCT project_id) FILTER(WHERE entity_type='parcel'),
            count(DISTINCT project_id) FILTER(WHERE entity_type='assessment') FROM project_relationships''').fetchone()
        total=conn.execute('SELECT count(*) FROM projects').fetchone()[0]
        metrics=conn.execute("SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='build_metrics')").fetchone()[0]
        stamp=conn.execute('SELECT max(recorded_at) FROM build_metrics').fetchone()[0] if metrics else None
        conn.execute('''INSERT INTO project_link_runs(completed_at,projects_with_pid,projects_with_assessment,unresolved_projects,assessment_build)
          VALUES (%s,%s,%s,%s,%s)''',(now,counts[0],counts[1],total-counts[1],stamp))
    return dict(projects=total,projects_with_published_pid=counts[0],projects_with_assessment=counts[1],unresolved_projects=total-counts[1],
                note='Coverage measures linkage, not audited accuracy. Unmatched addresses remain unresolved.')


def for_property(conn,pid,aan=None):
    from .project_search import search,ProjectFilters
    return dict(projects=search(ProjectFilters(kind=None,pid=pid),conn)['results'],
        assessment_relationships=[dict(r) for r in conn.execute("SELECT * FROM project_relationships WHERE entity_type='assessment' AND entity_key=%s ORDER BY project_id",(aan or '',)).fetchall()],
        note='Published PID links can include multi-parcel applications; assessment records describe the current assessment build.')
