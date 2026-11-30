"""Daily full-snapshot collection, independent of the monthly property publisher."""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import db, projects
from .hrm_arcgis import ARCGIS_BASE

SOURCES = {
    **{f'hrm_{name}':dict(source_id=f'hrm_{name}',jurisdiction='HRM',kind='permit',url=f'{ARCGIS_BASE}/PPLC_Permits_Geolocated/FeatureServer/{layer}',priority=30)
       for name,layer in [('building',0),('construction',1),('engineering',2),('landuse',4)]},
    'cbrm_permits':dict(source_id='cbrm_permits',jurisdiction='CBRM',kind='permit',snapshot_mode='rows',row_key='RowNumber',url='https://gis2.cbrm.ns.ca/server/rest/services/Planning/Planning_Features/MapServer/7',priority=30),
    'east_hants_planning':dict(source_id='east_hants_planning',jurisdiction='East Hants',kind='planning',url='https://services.arcgis.com/mrvsguor7fEXSaqM/ArcGIS/rest/services/EH_Planning_and_Development_Applications/FeatureServer/0',priority=30,cadence='weekly'),
    'hrm_planning':dict(source_id='hrm_planning',jurisdiction='HRM',kind='planning',url=f'{ARCGIS_BASE}/PPLC_Planning_Applications/FeatureServer/0',priority=30),
}


def session():
    client=requests.Session()
    client.headers['User-Agent']='ParcelSignal/1.0 public-project-intelligence'
    client.mount('https://',HTTPAdapter(max_retries=Retry(total=3,backoff_factor=1,status_forcelist=[429,500,502,503,504],allowed_methods=['GET','POST'],respect_retry_after_header=True)))
    return client


def request(client,url,params):
    response=(client.post(url,data={'f':'json',**params},timeout=(10,60)) if 'objectIds' in params
              else client.get(url,params={'f':'json',**params},timeout=(10,60)))
    response.raise_for_status()
    payload=response.json()
    if not isinstance(payload,dict) or payload.get('error'):
        raise ValueError(f'Invalid ArcGIS response from {url}: {payload.get("error") if isinstance(payload,dict) else "not an object"}')
    return payload


def fetch_snapshot(source, *, client=None, directory=None):
    """Checkpoint exact object-ID batches; reject truncation or edits mid-snapshot."""
    client=client or session()
    url=source['url']
    meta=request(client,url,{})
    if source.get('snapshot_mode')=='rows':
        # CBRM's ESRI_OID repeats across joined permit rows. RowNumber is unique.
        before=request(client,url+'/query',{'where':'1=1','returnCountOnly':'true'}).get('count')
        cap=int(meta.get('maxRecordCount') or 0)
        if not before or before>cap:
            raise ValueError('Joined source exceeds its verified full-snapshot capacity')
        page=request(client,url+'/query',dict(where='1=1',outFields='*',returnGeometry='false',resultRecordCount=cap))
        features=page.get('features') or []
        key=source['row_key']
        keys=[f.get('attributes',{}).get(key) for f in features]
        after=request(client,url+'/query',{'where':'1=1','returnCountOnly':'true'}).get('count')
        if len(features)!=before or before!=after or len(set(keys))!=before or None in keys or page.get('exceededTransferLimit'):
            raise ValueError('Incomplete or changing joined source snapshot')
        groups={}
        for feature in features:
            attrs=feature['attributes']
            normalized=projects.normalize(attrs,jurisdiction=source['jurisdiction'],kind=source['kind'])
            identity=normalized['publisher_id'] or str(attrs[key])
            groups.setdefault(identity,[]).append(attrs)
        records=[]
        for identity,rows in groups.items():
            winner=max(rows,key=lambda a:(a.get('StatusDate') or 0,a[key]))
            records.append(dict(key=identity,attributes=dict(winner,__source_rows=rows)))
        return records
    key=meta.get('objectIdField') or next((f['name'] for f in meta.get('fields',[]) if f.get('type')=='esriFieldTypeOID'),None)
    if not key:
        raise ValueError('Source has no stable object-ID field')
    edit=(meta.get('editingInfo') or {}).get('lastEditDate')
    payload=request(client,url+'/query',{'where':'1=1','returnIdsOnly':'true'})
    ids=sorted(payload.get('objectIds') or [])
    if not ids or len(ids)!=len(set(ids)):
        raise ValueError('Empty or duplicated publisher object IDs')
    stamp=dict(ids=ids,edit=edit,url=url)
    checkpoint=Path(directory)/f'{source["source_id"]}.json' if directory else None
    batches={}
    if checkpoint and checkpoint.exists():
        saved=json.loads(checkpoint.read_text())
        if saved.get('stamp')==stamp:
            batches=saved.get('batches',{})
    size=min(250,int(meta.get('maxRecordCount') or 250))
    if size < 1:
        raise ValueError('Invalid source page size')
    records=[]
    for offset in range(0,len(ids),size):
        batch=ids[offset:offset+size]
        cached=batches.get(str(offset))
        if cached is None:
            page=request(client,url+'/query',dict(objectIds=','.join(map(str,batch)),outFields='*',returnGeometry='false'))
            cached=page.get('features')
            if not isinstance(cached,list) or page.get('exceededTransferLimit'):
                raise ValueError('Truncated publisher page')
            batches[str(offset)]=cached
        received=[feature.get('attributes',{}).get(key) for feature in cached]
        if sorted(received)!=batch:
            raise ValueError('Publisher page is missing, repeated, or unexpected rows')
        for feature in cached:
            attrs=feature['attributes']
            data=projects.normalize(attrs,jurisdiction=source['jurisdiction'],kind=source['kind'])
            # ArcGIS may regenerate object IDs nightly; published application IDs remain stable.
            records.append(dict(key=data['publisher_id'] or str(attrs[key]),attributes=attrs))
        if checkpoint:
            checkpoint.parent.mkdir(parents=True,exist_ok=True)
            temporary=checkpoint.with_suffix('.tmp')
            temporary.write_text(json.dumps(dict(stamp=stamp,batches=batches)))
            temporary.replace(checkpoint)
        time.sleep(0.05)
    latest=request(client,url,{})
    if edit != (latest.get('editingInfo') or {}).get('lastEditDate'):
        raise ValueError('Publisher changed during snapshot; retry with fresh object IDs')
    return coalesce(records,source)


def coalesce(records,source):
    """A published application can have several parcel rows; retain them all."""
    groups={}
    for record in records:
        data=projects.normalize(record['attributes'],jurisdiction=source['jurisdiction'],kind=source['kind'])
        key=data['publisher_id'] or record['key']
        groups.setdefault(key,[]).append(record['attributes'])
    result=[]
    for key,rows in groups.items():
        if len(rows)==1:
            result.append(dict(key=key,attributes=rows[0]));continue
        def ordering(attrs):
            values={k.lower():v for k,v in attrs.items()}
            return str(values.get('last_edited_date') or values.get('statusdate') or ''),json.dumps(attrs,sort_keys=True)
        winner=max(rows,key=ordering)
        result.append(dict(key=key,attributes=dict(winner,__source_rows=rows)))
    return result


def collect(conn,source, *, directory=None,shadow=False,baseline=False,fetch=fetch_snapshot):
    projects.initialize(conn)
    # Session lock prevents competing snapshots of this source publishing out of order.
    locked=conn.execute('SELECT pg_try_advisory_lock(hashtextextended(current_schema() || %s,0))',(source['source_id'],)).fetchone()[0]
    if not locked:
        return dict(source_id=source['source_id'],skipped='already running')
    try:
        records=fetch(source,directory=directory)
        old=conn.execute('SELECT record_count FROM project_sources WHERE source_id=%s',(source['source_id'],)).fetchone()
        if old and old[0] and len(records)<old[0]*0.95:
            raise ValueError('Source count fell over 5%; retain last good snapshot and investigate')
        if shadow:
            return dict(source_id=source['source_id'],shadow=True,records=len(records))
        result=projects.publish_snapshot(conn,source,records,baseline=baseline)
        from .project_relationships import reconcile
        result['relationships']=reconcile(conn)
        return result
    except Exception as exc:
        if not shadow:
            conn.execute('''INSERT INTO project_sources(source_id,jurisdiction,kind,url,priority,cadence,status,last_attempt_at,last_error)
            VALUES (%s,%s,%s,%s,%s,%s,'failed',%s,%s) ON CONFLICT(source_id) DO UPDATE
            SET status='failed',last_attempt_at=excluded.last_attempt_at,last_error=excluded.last_error''',
            (source['source_id'],source['jurisdiction'],source['kind'],source['url'],source.get('priority',20),source.get('cadence','daily'),datetime.now(UTC),str(exc)[:500]))
        raise
    finally:
        conn.execute('SELECT pg_advisory_unlock(hashtextextended(current_schema() || %s,0))',(source['source_id'],))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',action='append',choices=list(SOURCES))
    parser.add_argument('--shadow',action='store_true')
    parser.add_argument('--due',action='store_true',help='Respect daily/weekly source cadence')
    parser.add_argument('--baseline',action='store_true',help='Explicit historical import; suppress alerts')
    parser.add_argument('--directory',default=os.environ.get('PARCELSIGNAL_PROJECT_CHECKPOINT_DIR'))
    args=parser.parse_args()
    failed=False
    with db.connection() as conn:
        for source_id in args.source or SOURCES:
            try:
                if args.due:
                    projects.initialize(conn)
                    previous=conn.execute('SELECT last_success_at FROM project_sources WHERE source_id=%s',(source_id,)).fetchone()
                    age=__import__('datetime').timedelta(days=7 if SOURCES[source_id].get('cadence')=='weekly' else 1)
                    if previous and previous[0]:
                        from zoneinfo import ZoneInfo
                        same_day=previous[0].astimezone(ZoneInfo('America/Halifax')).date()==datetime.now(ZoneInfo('America/Halifax')).date()
                        if (SOURCES[source_id].get('cadence')=='weekly' and datetime.now(UTC)-previous[0]<age) or (SOURCES[source_id].get('cadence')!='weekly' and same_day):
                            continue
                print(json.dumps(collect(conn,SOURCES[source_id],directory=args.directory,shadow=args.shadow,baseline=args.baseline)),flush=True)
            except Exception as exc:
                failed=True
                print(json.dumps(dict(source_id=source_id,error=str(exc))),flush=True)
    raise SystemExit(1 if failed else 0)


if __name__=='__main__':
    main()
