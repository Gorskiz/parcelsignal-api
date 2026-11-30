"""Migrate, reconcile links, and baseline historical permit records."""
from __future__ import annotations
import argparse,json
from . import db,projects,project_relationships,integration_api

HISTORY={
 'hrm_legacy_building_permits':('HRM','permit'),
 'hrm_issued_building_permits':('HRM','permit'),
 'hrm_issued_construction_permits':('HRM','permit'),
 'hrm_issued_engineering_permits':('HRM','permit'),
 'hrm_issued_landuse_permits':('HRM','permit'),
}


def migrate(conn):
    from . import property_links
    property_links.initialize(conn)
    projects.initialize(conn)
    # Product bootstrap keeps existing property saved searches intact.
    from .api import _product_db
    with _product_db(): pass
    integration_api.initialize(conn)
    from . import accounts
    with accounts._users_db(): pass
    from . import map_usage
    map_usage.ensure_schema(conn)
    from . import owner_admin, owner_reports
    owner_admin.initialize(conn)
    owner_reports.import_legacy()


def history(conn):
    """Published history is a baseline, with lower priority than the live collector."""
    results=[]
    for dataset,(jurisdiction,kind) in HISTORY.items():
        rows=conn.execute('SELECT record_key,attributes_json FROM cross_source_records WHERE dataset_id=%s ORDER BY record_key',(dataset,)).fetchall()
        if not rows: continue
        records=[dict(key=r[0],attributes=json.loads(r[1])) for r in rows]
        source=dict(source_id='history_'+dataset,jurisdiction=jurisdiction,kind=kind,url='https://catalogue-hrm.opendata.arcgis.com/',priority=1,cadence='monthly')
        results.append(projects.publish_snapshot(conn,source,records,baseline=True))
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['migrate','reconcile','history','repair-incomplete-stages','repair-classifications'])
    parser.add_argument('--apply',action='store_true',help='Apply a normalization repair; otherwise preview counts')
    args=parser.parse_args()
    with db.connection() as conn:
        if args.command=='repair-classifications': result=projects.repair_classifications(conn,apply=args.apply)
        elif args.command=='repair-incomplete-stages': result=projects.repair_incomplete_stages(conn,apply=args.apply)
        elif args.command=='migrate': migrate(conn);result={'migrated':True}
        elif args.command=='reconcile':
            from .project_search import ready
            result=project_relationships.reconcile(conn) if ready(conn) else {'skipped':'No project baseline'}
        else: migrate(conn);result={'baselines':history(conn),'relationships':project_relationships.reconcile(conn)}
    print(json.dumps(result,default=str))


if __name__=='__main__': main()
