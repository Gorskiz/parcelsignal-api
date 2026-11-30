"""Collector-owned project identities, observations, and semantic change history."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from .hrm_arcgis import _parse_arcgis_date
from .project_provenance import record_source_url

# Preserve these changes in observations without presenting them as project
# activity. Historical events use the same exclusion in digest preparation.
ALERT_METADATA_FIELDS = ['pids', 'address_key', 'classification_version',
                         'classification_evidence', 'categories', 'trade_tags']


def initialize(conn):
    with conn.transaction():
        conn.execute((Path(__file__).parent / 'migrations/001_projects.sql').read_text())
        from .project_relationships import initialize as initialize_relationships
        initialize_relationships(conn)


def text(value):
    return str(value).strip() if value is not None else ''


def integer(value):
    try:
        result=int(float(text(value).replace(',', '').replace('$', '')))
        return result if -(2**63)<=result<2**63 else None
    except (ValueError, OverflowError):
        return None


def number(value):
    import math
    try:
        result=float(text(value).replace(',',''))
        return (int(result) if result.is_integer() else result) if math.isfinite(result) else None
    except ValueError:
        return None


def pids(value):
    # Never concatenate a published list of PIDs into one parcel identifier.
    return sorted({v.zfill(8) for v in re.split(r'[;,\s/|]+', text(value)) if re.fullmatch(r'\d{1,8}',v) and int(v)})


def stage(status):
    s = text(status).lower()
    if s.startswith('not '):
        return 'unknown'
    for needles, result in [(['withdraw','cancel','denied','refused'], 'inactive'),
                            (['expired'], 'expired'),
                            # "Incomplete" contains "complete": preserve pending
                            # applications before testing terminal completion.
                            (['incomplete'], 'submitted'), (['complet','closed'], 'completed'),
                            (['issued'], 'issued'), (['approved','recordation'], 'approved'),
                            (['review','revision','finding','hearing','meeting','ready for'], 'review'),
                            (['submit'], 'submitted')]:
        if any(n in s for n in needles):
            return result
    return 'unknown'


def normalize(attrs: dict, *, jurisdiction: str, kind: str) -> dict[str, Any]:
    fields = {k.lower(): v for k, v in attrs.items()}
    def get(*names):
        return next((fields[n.lower()] for n in names if fields.get(n.lower()) not in (None, '')), None)
    def date(*names):
        parsed = _parse_arcgis_date(get(*names))
        return parsed.isoformat() if parsed else None
    status = text(get('Permit_Status','App_Status','Status','ApplicationStatus'))
    publisher_id = text(get('Permit_Number','PermitNumber','Planning_App_Num','Application_Number','ApplicationNumber')) or None
    address = text(get('Location','Civic_Address','CivicAddress','Address','Site_Address')) or ' '.join(filter(None,[text(get('Civic_Number','CivicNumber','Civic#')), text(get('Street_Name','StreetName','Street'))]))
    result = dict(publisher_id=publisher_id, jurisdiction=jurisdiction, kind=kind,
        pids=pids(get('PID','PIDs','Parcel_ID')), address=address,
        community=text(get('Community','CommunityName','Municipality','CITY')),
        status=status, stage=stage(status),
        submitted_date=date('Date_of_Submission','Submitted_Date','SubmissionDate','ApplicationDate'),
        issued_date=date('Date_of_Permit_Issuance','Issued_Date','DateOfPermit','IssueDate'),
        approved_date=date('Approved_Date','Approval_D'), completed_date=date('Completed_Date'),
        description=text(get('Work_Description','Proposed_Activity_Description','Description','ProjectDescription')),
        work_type=text(get('Work_Type','Primary_Work_Scope','PermitType','Application_Type','ApplicationType','ProjectType')),
        occupancy_type=text(get('Occupancy_Type','Permit_Name')),
        estimated_project_value=integer(get('Estimated_Project_Value','ESTIMATED_VALUE_OF_PROJECT','EstimatedValue')),
        existing_units=integer(get('Existing_Residential_Units')),
        net_new_units=integer(get('Net_New_Units')),
        total_end_units=integer(get('Total_End_Residential_Units')),
        footprint_area=number(get('Building_Footprint_Area')),
        footprint_area_unit='source_units_unverified',
        contractor=text(get('Contractor','ContractorName')) or None,
        building_id=text(get('Building_ID','BuildingID')) or None,
        unit_identifier=text(get('Unit_Number','Suite_Number','Unit','Apartment')) or None)
    siblings=attrs.get('__source_rows') or []
    if siblings:
        published=set(result['pids'])
        for sibling in siblings:
            values={k.lower():v for k,v in sibling.items()}
            published.update(pids(values.get('pid') or values.get('pids') or values.get('parcel_id')))
        result['pids']=sorted(published)
    from .project_search import classify
    from .research import address_key
    result['address_key']=address_key(result['address'])
    result.update(classify(result))
    return result


def identity(data, source_id, record_key):
    components = [data['jurisdiction'], data['kind'], data['publisher_id'].upper()] if data['publisher_id'] else [source_id, record_key]
    return 'project_' + hashlib.sha256(json.dumps(components).encode()).hexdigest()[:24]


def repair_classifications(conn, *, apply=False):
    """Reclassify retained source evidence without generating customer activity.

    Original observations, event history and publisher freshness stay intact.
    Version-only changes need no backfill: the next collection records them
    silently through ALERT_METADATA_FIELDS.
    """
    from .project_search import classify
    now=datetime.now(UTC)
    counts=dict(applied=apply,projects=0,source_records=0,events_created=0)
    def corrected(data):
        classification=classify(data)
        if all(data.get(k)==v for k,v in classification.items() if k!='classification_version'):
            return None
        result={**data,**classification}
        return result,hashlib.sha256(json.dumps(result,sort_keys=True).encode()).hexdigest()
    with conn.transaction():
        conn.execute('SELECT pg_advisory_xact_lock(781943061)')
        with conn.cursor(name='classification_sources') as cursor:
            cursor.execute('''SELECT r.*,o.data,o.raw_attributes,o.source_url FROM project_source_records r
                JOIN project_observations o USING(observation_id) ORDER BY r.source_id,r.source_record_key''')
            while rows:=cursor.fetchmany(250):
                for row in rows:
                    change=corrected(row['data'])
                    if change is None: continue
                    counts['source_records']+=1
                    if not apply: continue
                    data,semantic=change
                    raw={**row['raw_attributes'],'__parcelsignal_correction':{
                        'reason':'classification_v2','previous_observation_id':row['observation_id']}}
                    observation=conn.execute('''INSERT INTO project_observations
                        (project_id,source_id,source_record_key,observed_at,semantic_hash,data,raw_attributes,source_url,baseline)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,true) RETURNING observation_id''',
                        (row['project_id'],row['source_id'],row['source_record_key'],now,semantic,Jsonb(data),Jsonb(raw),row['source_url'])).fetchone()[0]
                    conn.execute('''UPDATE project_source_records SET semantic_hash=%s,observation_id=%s
                        WHERE source_id=%s AND source_record_key=%s''',
                        (semantic,observation,row['source_id'],row['source_record_key']))
        with conn.cursor(name='classification_projects') as cursor:
            cursor.execute('SELECT project_id,source_id,data FROM projects ORDER BY project_id')
            while rows:=cursor.fetchmany(250):
                for row in rows:
                    change=corrected(row['data'])
                    if change is None: continue
                    counts['projects']+=1
                    if not apply: continue
                    data,semantic=change
                    conn.execute('UPDATE projects SET data=%s,semantic_hash=%s,revision=revision+1 WHERE project_id=%s',
                                 (Jsonb(data),semantic,row['project_id']))
    return counts


def repair_incomplete_stages(conn, *, apply=False):
    """Correct normalization only; preserve publisher freshness and alert history.

    Repair both canonical data and latest per-source hashes so the next unchanged
    collection is a semantic no-op. Original observations remain immutable.
    """
    now = datetime.now(UTC)
    with conn.transaction():
        conn.execute('SELECT pg_advisory_xact_lock(781943061)')
        rows = conn.execute('''SELECT r.*,o.data,o.raw_attributes,o.source_url
            FROM project_source_records r JOIN project_observations o USING(observation_id)
            WHERE o.data->>'stage'='completed' AND lower(o.data->>'status') LIKE '%%incomplete%%'
            ORDER BY r.source_id,r.source_record_key FOR UPDATE OF r''').fetchall()
        canonical = conn.execute('''SELECT project_id,data FROM projects
            WHERE data->>'stage'='completed' AND lower(data->>'status') LIKE '%%incomplete%%'
            ORDER BY project_id FOR UPDATE''').fetchall()
        if {r['project_id'] for r in canonical} - {r['project_id'] for r in rows}:
            raise ValueError('Affected canonical project lacks source observation; repair aborted')
        if not apply:
            return dict(applied=False,projects=len(canonical),source_records=len(rows))
        for row in rows:
            data = {**row['data'], 'stage': stage(row['data']['status'])}
            semantic = hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
            raw = {**row['raw_attributes'], '__parcelsignal_correction': {
                'reason':'incomplete_stage_normalization', 'previous_observation_id':row['observation_id']}}
            observation = conn.execute('''INSERT INTO project_observations
                (project_id,source_id,source_record_key,observed_at,semantic_hash,data,raw_attributes,source_url,baseline)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,true) RETURNING observation_id''',
                (row['project_id'],row['source_id'],row['source_record_key'],now,semantic,Jsonb(data),Jsonb(raw),row['source_url'])).fetchone()[0]
            conn.execute('''UPDATE project_source_records SET semantic_hash=%s,observation_id=%s
                WHERE source_id=%s AND source_record_key=%s''',
                (semantic,observation,row['source_id'],row['source_record_key']))
        for row in canonical:
            data = {**row['data'], 'stage': stage(row['data']['status'])}
            semantic = hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
            conn.execute('UPDATE projects SET data=%s,semantic_hash=%s,revision=revision+1 WHERE project_id=%s',
                         (Jsonb(data),semantic,row['project_id']))
    return dict(applied=True,projects=len(canonical),source_records=len(rows),events_created=0)


def publish_snapshot(conn, source: dict, records: list[dict], *, observed_at=None, baseline=False):
    """Publish a completely fetched/validated snapshot atomically; no removal inference.

    The initial snapshot of each source is always a baseline. Low-priority history
    cannot overwrite live observations. A reversion is a new event, not discarded
    because its hash once existed in history.
    """
    now = observed_at or datetime.now(UTC)
    source_id = source['source_id']
    with conn.transaction():
        # Serialize all collectors and baseline/checkpoint readers at publication.
        conn.execute('SELECT pg_advisory_xact_lock(781943061)')
        conn.execute('''INSERT INTO project_sources(source_id,jurisdiction,kind,url,priority,cadence)
            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(source_id) DO NOTHING''',
            (source_id, source['jurisdiction'], source['kind'], source['url'], source.get('priority',20), source.get('cadence','daily')))
        previous = conn.execute('SELECT last_success_at FROM project_sources WHERE source_id=%s FOR UPDATE',(source_id,)).fetchone()
        is_baseline = baseline or not previous[0]
        changed = 0
        seen = set()
        for record in records:
            key = str(record['key'])
            if key in seen:
                raise ValueError(f'Duplicate publisher row: {source_id}/{key}')
            seen.add(key)
            data = normalize(record['attributes'], jurisdiction=source['jurisdiction'], kind=source['kind'])
            project_id = identity(data, source_id, key)
            semantic = hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
            old_record = conn.execute('SELECT semantic_hash FROM project_source_records WHERE source_id=%s AND source_record_key=%s',(source_id,key)).fetchone()
            if old_record and old_record[0] == semantic:
                conn.execute('UPDATE project_source_records SET last_seen_at=%s WHERE source_id=%s AND source_record_key=%s',(now,source_id,key))
                conn.execute('UPDATE projects SET last_seen_at=%s WHERE project_id=%s',(now,project_id))
                continue
            old = conn.execute('SELECT data,semantic_hash,priority FROM projects WHERE project_id=%s FOR UPDATE',(project_id,)).fetchone()
            fields = sorted(k for k in data if not old or old['data'].get(k) != data[k])
            activity = bool(set(fields).difference(ALERT_METADATA_FIELDS))
            priority = source.get('priority',20)
            wins = not old or priority >= old['priority']
            if not old:
                conn.execute('''INSERT INTO projects(project_id,jurisdiction,kind,publisher_id,source_id,priority,data,semantic_hash,first_seen_at,last_seen_at,changed_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                (project_id,data['jurisdiction'],data['kind'],data['publisher_id'],source_id,priority,Jsonb(data),semantic,now,now,now))
            elif wins:
                conn.execute('''UPDATE projects SET source_id=%s,priority=%s,data=%s,semantic_hash=%s,last_seen_at=%s,
                changed_at=CASE WHEN %s THEN %s ELSE changed_at END,
                revision=revision+CASE WHEN semantic_hash<>%s THEN 1 ELSE 0 END WHERE project_id=%s''',
                (source_id,priority,Jsonb(data),semantic,now,activity,now,semantic,project_id))
            observation = conn.execute('''INSERT INTO project_observations(project_id,source_id,source_record_key,observed_at,semantic_hash,data,raw_attributes,source_url,baseline)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING observation_id''',
                (project_id,source_id,key,now,semantic,Jsonb(data),Jsonb(record['attributes']),record_source_url(source['url'],record['attributes']) or source['url'],is_baseline)).fetchone()[0]
            conn.execute('''INSERT INTO project_source_records VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT(source_id,source_record_key) DO UPDATE SET project_id=excluded.project_id,semantic_hash=excluded.semantic_hash,observation_id=excluded.observation_id,last_seen_at=excluded.last_seen_at''',
                (source_id,key,project_id,semantic,observation,now))
            if wins:
                from .project_relationships import record as record_relationships
                record_relationships(conn,project_id,data,observation,now)
            if wins and (not old or old['semantic_hash'] != semantic):
                changed += 1
                if not is_baseline:
                    if old and not activity:
                        continue
                    conn.execute('''INSERT INTO project_events(project_id,observation_id,kind,occurred_at,changed_fields,before_data,after_data)
                        VALUES (%s,%s,%s,%s,%s,%s,%s)''',
                        (project_id,observation,'changed' if old else 'new',now,fields,Jsonb(old['data']) if old else None,Jsonb(data)))
        conn.execute('''UPDATE project_sources SET last_attempt_at=%s,last_success_at=%s,record_count=%s,status='healthy',last_error=NULL WHERE source_id=%s''', (now,now,len(records),source_id))
    return dict(source_id=source_id,records=len(records),changed=changed,baseline=is_baseline)
