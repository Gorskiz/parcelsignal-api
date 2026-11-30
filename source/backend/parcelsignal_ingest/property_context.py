"""Bounded, indexed parcel evidence with honest geographic matching semantics."""
from __future__ import annotations
from datetime import datetime, UTC
import re
from urllib.parse import urlencode
from .open_data_catalog import DATASETS


def normalize_pid(value):
    text=str(value or '').strip()
    return text.zfill(8) if re.fullmatch(r'\d{1,8}',text) and int(text)>0 else None


def display_fields(dataset, attrs):
    folded={k.lower():v for k,v in attrs.items()}
    fields=[]
    for key,label in dataset['fields']:
        value=folded.get(key.lower())
        if value in (None,'',-9999,'-9999',-999,'-999'):
            continue
        if ('date' in key.lower() or key in ('DATE','MODDATE')) and isinstance(value,(int,float)):
            try:
                value=datetime.fromtimestamp(value/1000,UTC).date().isoformat()
            except (ValueError,OverflowError,OSError):
                continue
        fields.append(dict(label=label,value=value))
    return fields


def record_url(dataset, key, oid_field):
    if dataset['id'] == 'federal_contaminated_sites_ns':
        return dataset['landing_url']
    if 'socrata_id' in dataset:
        return dataset['url']+'?'+urlencode({'$where':":id='"+str(key).replace("'","''")+"'"})
    if not oid_field or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',oid_field) or not re.fullmatch(r'\d+',str(key)):
        return dataset['landing_url']
    return dataset['url']+'/query?'+urlencode(dict(where=f'{oid_field}={key}',outFields='*',returnGeometry='true',outSR='4326',f='pjson'))


def catalog(con):
    rows=con.execute('SELECT dataset_id,status,fetched_count,completed_at,object_id_field FROM cross_source_datasets WHERE dataset_id=ANY(%s)',([d['id'] for d in DATASETS],)).fetchall()
    metadata={r['dataset_id']:dict(r) for r in rows}
    return [dict(dataset_id=d['id'],name=d['name'],group=d['group'],note=d['note'],radius_m=d['radius_m'],vintage=d['vintage'],source_url=d['landing_url'],license_url=d['licence_url'],license_name=d['licence'],**{k:v for k,v in metadata.get(d['id'],{}).items() if k not in ('dataset_id','object_id_field')}) for d in DATASETS],metadata


def parcel_context(con,pid):
    layers,metadata=catalog(con)
    if not con.execute("SELECT EXISTS(SELECT 1 FROM pg_tables WHERE schemaname=current_schema() AND tablename='property_context_shapes')").fetchone()[0]:
        return dict(pid=pid,status='not_available',layers=[dict(x,status='not_screened',records=[],match_count=0) for x in layers])
    municipal = ''
    if con.execute("SELECT EXISTS(SELECT 1 FROM pg_tables WHERE schemaname=current_schema() AND tablename='property_intelligence')").fetchone()[0]:
        row=con.execute('SELECT municipal_unit FROM property_intelligence WHERE pid=%s LIMIT 1',(pid,)).fetchone()
        municipal=str(row['municipal_unit'] or '') if row else ''
    parcel=None
    if con.execute("SELECT EXISTS(SELECT 1 FROM pg_tables WHERE schemaname=current_schema() AND tablename='nsprd_parcels')").fetchone()[0]:
        parcel=con.execute('SELECT ST_AsEWKT(ST_UnaryUnion(ST_Collect(geom))) AS geom FROM nsprd_parcels WHERE pid=%s',(pid,)).fetchone()
        if not parcel or not parcel['geom']:
            parcel=None
    for d,layer in zip(DATASETS,layers):
        info=metadata.get(d['id'])
        layer['records']=[];layer['match_count']=0
        if not info or info['status'] not in ('complete','completed'):
            layer['status']='not_screened';continue
        layer['coverage_basis']='Published source geography; no match is not a clearance'
        if d['id'].startswith('hrm_') and municipal and 'HALIFAX' not in municipal.upper():
            layer['status']='outside_coverage';continue
        if d['id']=='hrm_halifax_water_permits':
            matches=con.execute('''SELECT record_key,attributes,0 AS distance_m,count(*) OVER() AS total
                FROM property_context_records WHERE dataset_id=%s AND pid=%s ORDER BY record_key DESC LIMIT 5''',(d['id'],pid)).fetchall()
            relation='Published PID match'
        elif not parcel:
            layer['status']='not_screened';continue
        elif d['radius_m']:
            matches=con.execute('''SELECT record_key,attributes,distance_m,count(*) OVER() AS total FROM (
                SELECT s.record_key,r.attributes,min(ST_Distance(s.metric,ST_Transform(ST_GeomFromEWKT(%s),26920))) AS distance_m
                FROM property_context_shapes s JOIN property_context_records r USING(dataset_id,record_key)
                WHERE s.dataset_id=%s AND ST_DWithin(s.metric,ST_Transform(ST_GeomFromEWKT(%s),26920),%s)
                GROUP BY s.record_key,r.attributes) matches ORDER BY distance_m,record_key LIMIT 5''',(parcel['geom'],d['id'],parcel['geom'],d['radius_m'])).fetchall()
            relation='Nearby context (location uncertainty applies)' if d['id']=='ns_water_well_logs' else 'Nearby context'
        else:
            matches=con.execute('''SELECT record_key,attributes,parcel_overlap_pct,0 AS distance_m,count(*) OVER() AS total FROM (
                SELECT s.record_key,r.attributes,100*ST_Area(ST_Intersection(ST_UnaryUnion(ST_Collect(s.metric)),ST_Transform(ST_GeomFromEWKT(%s),26920)))/NULLIF(ST_Area(ST_Transform(ST_GeomFromEWKT(%s),26920)),0) AS parcel_overlap_pct FROM property_context_shapes s
                JOIN property_context_records r USING(dataset_id,record_key)
                WHERE s.dataset_id=%s AND ST_Intersects(s.geom,ST_GeomFromEWKT(%s))
                GROUP BY s.record_key,r.attributes) matches
                ORDER BY record_key LIMIT 5''',(parcel['geom'],parcel['geom'],d['id'],parcel['geom'])).fetchall()
            relation='Mapped parcel overlap'
        layer['status']='matched' if matches else 'no_matches'
        layer['match_count']=matches[0]['total'] if matches else 0
        layer['records']=[dict(id=r['record_key'],relation=relation,parcel_overlap_pct=round(float(dict(r).get('parcel_overlap_pct') or 0),2) if not d['radius_m'] and d['id']!='hrm_halifax_water_permits' else None,distance_m=round(float(r['distance_m'])),fields=display_fields(d,r['attributes']),url=record_url(d,r['record_key'],info['object_id_field']),link_label='Open federal inventory' if d['id']=='federal_contaminated_sites_ns' else 'Open official record') for r in matches]
    return dict(pid=pid,status='available',distance_note='Distances are straight-line distances from the mapped parcel boundary. Nearby records are not property facts.',layers=layers)
