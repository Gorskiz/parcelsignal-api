"""One validated query contract for workspace searches, exports, alerts, and APIs."""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from psycopg.types.json import Jsonb

from . import db
from .project_provenance import PROJECT_PROVENANCE_JOIN, project_source_url, published_fields

CATEGORIES = {
 'secondary_suite': r'\b(secondary|garden|backyard|in[- ]law)\s+(suite|unit)\b',
 'commercial_fitout': r'\b(fit[- ]?outs?|tenant improvements?|leasehold improvements?|restaurant|retail|commercial renovation)\b',
 'demolition': r'\b(demoli\w*)\b',
 'multi_unit': r'\b(multi[- ]?(unit|family)|apartment|condominium|townhouse|duplex)\b',
 'deck_accessory': r'\b(deck|shed|garage|accessory)\b',
 'new_construction': r'\b(new construction|new building|new dwelling)\b',
 'renovation': r'\b(renovat\w*|alteration\w*|addition)\b',
}
TRADES = {
 'electrical':r'\b(electrical|rewir\w*|solar|photovoltaic)\b',
 'plumbing':r'\b(plumbing|repipe|water service)\b',
 'hvac':r'\b(hvac|heat pump|furnace|ventilation|mechanical)\b',
 'roofing':r'\b(roof\w*)\b', 'demolition':r'\b(demoli\w*)\b',
 'carpentry':r'\b(deck|framing|garage|shed)\b',
 'solar':r'\b(solar|photovoltaic)\b',
 'fire_protection':r'\b(sprinkler|fire protection)\b',
}


def classify(data):
    import re
    scope=' '.join(str(data.get(k) or '') for k in ['description','work_type','occupancy_type']).lower()
    # Negation is local: a later positive clause can still establish work scope.
    negative_prefix=re.compile(r'\b(?:no|without|excluding)\s+(?:(?:new|additional|changes?\s+to)\s+)?(?:(?:[a-z-]+\s*[,/]\s*|[a-z-]+\s+(?:and|or)\s+)){0,5}$')
    unchanged_suffix=re.compile(r'^\s+(?:(?:is|are|will\s+remain|to\s+remain|remains?)\s+)?(?:existing|unchanged|not\s+(?:included|required|proposed))\b')
    clauses=re.split(r'[.;\n]|\b(?:but|however)\b',scope)
    def positive_match(pattern):
        for clause in clauses:
            for match in re.finditer(pattern,clause):
                if not negative_prefix.search(clause[:match.start()]) and not unchanged_suffix.search(clause[match.end():]):
                    return match.group(0)
        return None
    evidence={name:match for name,pattern in CATEGORIES.items() if (match:=positive_match(pattern))}
    # Published occupancy and unit counts are useful evidence too. Do not require
    # an applicant to use the exact phrase "commercial renovation" or "apartment".
    commercial=positive_match(r'\b(commercial|office|retail|restaurant)\b')
    renovation=positive_match(r'\b(renovat\w*|fit[- ]?outs?|tenant improvements?|leasehold improvements?)\b')
    if commercial and renovation:
        evidence['commercial_fitout']=f'{commercial} / {renovation}'
    units=max(int(data.get('net_new_units') or 0),int(data.get('total_end_units') or 0))
    if units>=3:
        evidence['multi_unit']=f'{units} reported residential units'
    trade_evidence={name:match for name,pattern in TRADES.items() if (match:=positive_match(pattern))}
    evidence.update(trade_evidence)
    return dict(categories=[k for k in CATEGORIES if k in evidence],
                trade_tags=[k for k in TRADES if k in trade_evidence],classification_evidence=evidence,
                classification_version=2)


PermitType = Literal['DEVONLY','BLAST','LOTGRADE','GRADEALT','DEV-ROW','BPRES','BPCOM','BP','DECK','DEMO','OCCUPY','SOLAR','MOBILE','SIGN','POOL','FENCE','WATER','WP','LLC','GP']


class ProjectFilters(BaseModel):
    model_config=ConfigDict(extra='forbid')
    kind: Literal['permit','planning'] | None = 'permit'
    # Retain the scalar field for existing saved alerts and API clients.
    permit_type: PermitType | None = None
    permit_types: list[PermitType] = Field(default_factory=list, max_length=20)
    q: str | None = Field(None,max_length=120)
    jurisdiction: str | None = Field(None,max_length=80)
    community: str | None = Field(None,max_length=120)
    status: str | None = Field(None,max_length=80)
    stage: Literal['submitted','review','approved','issued','completed','expired','inactive','unknown'] | None = None
    pid: str | None = Field(None,pattern=r'^\d{1,8}$')
    address: str | None = Field(None,max_length=200)
    category: str | None = Field(None,max_length=60)
    trade: str | None = Field(None,max_length=60)
    min_units: int = Field(0,ge=0,le=100000)
    min_value: int | None = Field(None,ge=0,le=10000000000)
    max_value: int | None = Field(None,ge=0,le=10000000000)
    issued_after: date | None = None
    submitted_after: date | None = None
    changed_after: date | None = None
    limit: int = Field(50,ge=1,le=200)
    offset: int = Field(0,ge=0,le=1000000)

    @model_validator(mode='after')
    def ranges(self):
        if self.min_value is not None and self.max_value is not None and self.min_value>self.max_value:
            raise ValueError('Minimum value must not exceed maximum value')
        self.permit_types = sorted(set(self.permit_types))
        if (self.permit_type or self.permit_types) and self.kind == 'planning':
            raise ValueError('Permit type applies to permit records, not planning applications')
        return self


def ready(conn):
    exists=conn.execute("SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='project_sources')").fetchone()[0]
    return exists and bool(conn.execute('SELECT 1 FROM project_sources WHERE last_success_at IS NOT NULL LIMIT 1').fetchone())


def canonical_address_key_sql(data):
    """Read older stored keys using the current street abbreviation rules."""
    return f"btrim(replace(replace(' ' || COALESCE({data}->>'address_key','') || ' ', ' HIGHWAY ', ' HWY '), ' SAINT ', ' ST '))"


def where(filters,alias='p', *, data_column='data', fulltext=True):
    parts=[]; params=[]
    data=f'{alias}.{data_column}'
    for name in ['kind','jurisdiction']:
        value=getattr(filters,name)
        if value:
            parts.append(f"{alias}.{name}=%s" if data_column=="data" else f"{data}->>'{name}'=%s"); params.append(value)
    permit_types = sorted(set(filters.permit_types + ([filters.permit_type] if filters.permit_type else [])))
    if permit_types:
        # Match the entire HRM prefix; BP must not include BPRES/BPCOM, and
        # DEV-ROW must keep both parts. Use the same data columns for alerts.
        parts.append(f"({data}->>'kind'='permit' AND {data}->>'jurisdiction'='HRM' AND upper(btrim({data}->>'publisher_id')) ~ %s)")
        prefix = '|'.join(permit_types)
        params.append(f'^({prefix})-[0-9]{{4}}-[0-9]+$')
    for name in ['community','status']:
        value=getattr(filters,name)
        if value:
            parts.append(f"{data}->>'{name}' ILIKE %s"); params.append('%'+value+'%')
    if filters.address:
        from .research import address_key
        parts.append(f"{canonical_address_key_sql(data)}=%s"); params.append(address_key(filters.address))
    if filters.stage:
        parts.append(f"{data}->>'stage'=%s"); params.append(filters.stage)
    if filters.pid:
        parts.append(f"{data} @> %s"); params.append(Jsonb({"pids":[filters.pid.zfill(8)]}))
    for name,field in [('category','categories'),('trade','trade_tags')]:
        value=getattr(filters,name)
        if value:
            parts.append(f"{data}->'{field}' ? %s"); params.append(value)
    if filters.min_units:
        parts.append(f"GREATEST(COALESCE(({data}->>'net_new_units')::bigint,0),COALESCE(({data}->>'total_end_units')::bigint,0)) >= %s"); params.append(filters.min_units)
    for name,op in [('min_value','>='),('max_value','<=')]:
        value=getattr(filters,name)
        if value is not None:
            parts.append(f"({data}->>'estimated_project_value')::bigint {op} %s"); params.append(value)
    for name in ['issued_after','submitted_after']:
        value=getattr(filters,name)
        if value:
            field=name.replace('_after','_date')
            parts.append(f"{data}->>'{field}' >= %s"); params.append(value.isoformat())
    if filters.changed_after and data_column=='data':
        parts.append(f'{alias}.changed_at >= %s'); params.append(filters.changed_after)
    if filters.q:
        text="concat_ws(' ',"+','.join(f"{data}->>'{k}'" for k in ['description','address','community','publisher_id','pids'])+')'
        if fulltext:
            parts.append(f"({alias}.search_vector @@ websearch_to_tsquery('simple',%s) OR {text} ILIKE %s)")
            params.extend([filters.q,'%'+filters.q+'%'])
        else:
            parts.append(f"(to_tsvector('simple',{text}) @@ websearch_to_tsquery('simple',%s) OR {text} ILIKE %s)"); params.extend([filters.q,'%'+filters.q+'%'])
    return ' AND '.join(parts) or 'TRUE', params


def serialize(row):
    data=dict(row['data'])
    return dict(data,project_id=row['project_id'],permit_number=data['publisher_id'] or '',pid=(data['pids'][0] if len(data['pids'])==1 else ''),
        source_dataset=row['source_id'],source_record_key=data['publisher_id'] or row['project_id'],
        source_fetched_at=row['last_seen_at'].isoformat(),first_seen_at=row['first_seen_at'].isoformat(),changed_at=row['changed_at'].isoformat(),
        source_url=project_source_url(row),published_fields=published_fields(row.get('source_attributes')),revision=row['revision'])


def freshness(conn):
    rows=conn.execute('''SELECT *, CASE WHEN cadence='daily' THEN interval '36 hours'
          WHEN cadence='weekly' THEN interval '8 days' ELSE interval '45 days' END AS stale_after
          FROM project_sources ORDER BY source_id''').fetchall()
    from datetime import UTC,datetime
    now=datetime.now(UTC)
    return [dict(source_id=r['source_id'],jurisdiction=r['jurisdiction'],kind=r['kind'],cadence=r['cadence'],
                 status=r['status'],record_count=r['record_count'],last_success_at=r['last_success_at'].isoformat() if r['last_success_at'] else None,
                 stale=not r['last_success_at'] or now-r['last_success_at']>r['stale_after']) for r in rows]


def search(filters: ProjectFilters,conn=None):
    if conn is None:
        with db.connection() as con:
            return search(filters,con)
    clause,params=where(filters)
    total=conn.execute(f'SELECT count(*) FROM projects p WHERE {clause}',params).fetchone()[0]
    rows=conn.execute(f'''SELECT p.*,COALESCE(provenance.source_url,s.url) AS source_url,provenance.raw_attributes AS source_attributes FROM projects p {PROJECT_PROVENANCE_JOIN}
        WHERE {clause} ORDER BY COALESCE(p.data->>'issued_date',p.data->>'submitted_date',p.data->>'approved_date') DESC NULLS LAST,p.changed_at DESC,p.project_id LIMIT %s OFFSET %s''',[*params,filters.limit,filters.offset]).fetchall()
    sources=freshness(conn)
    return dict(count=len(rows),total_matches=total,results=[serialize(r) for r in rows],filters=filters.model_dump(mode='json'),
                next_offset=filters.offset+len(rows) if filters.offset+len(rows)<total else None,
                source=dict(mode='postgres',datasets=[r['source_id'] for r in sources],freshness=sources,
                note='Permit and planning collection dates are independent of the assessment build. Values and dates are publisher-reported; verify against the official source.'))


def all_results(filters, conn=None):
    """Read one consistent result set without re-sorting it for every page.

    A server cursor sorts once and fetches bounded batches. Calling search()
    repeatedly here performed a count, sort and freshness scan for each 200
    rows, turning full-data summaries and exports into minutes of DB work.
    Interactive pagination still uses search(); exports ignore limit/offset.
    Reuse a caller's connection rather than holding it while claiming another.
    """
    if conn is None:
        with db.connection() as con:
            return all_results(filters, con)
    clause, params = where(filters)
    with conn.transaction():
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        with conn.cursor(name='project_all_results') as cursor:
            cursor.execute(f'''SELECT p.*,COALESCE(provenance.source_url,s.url) AS source_url,provenance.raw_attributes AS source_attributes
                FROM projects p {PROJECT_PROVENANCE_JOIN}
                WHERE {clause}
                ORDER BY COALESCE(p.data->>'issued_date',p.data->>'submitted_date',p.data->>'approved_date')
                    DESC NULLS LAST,p.changed_at DESC,p.project_id''', params)
            results = []
            while rows := cursor.fetchmany(500):
                results.extend(serialize(row) for row in rows)
            return results
