"""Record-specific links to the publisher rows used by the project collector."""
import re
from urllib.parse import urlencode, urlsplit

# Read provenance from the winning source, including already-collected rows.
# A project can have several observations/mirrors; never multiply search results.
PROJECT_PROVENANCE_JOIN = '''JOIN project_sources s USING(source_id)
    LEFT JOIN LATERAL (
        SELECT o.raw_attributes, o.source_url FROM project_observations o
        WHERE o.project_id=p.project_id AND o.source_id=p.source_id
          AND o.semantic_hash=p.semantic_hash
        ORDER BY o.observation_id DESC LIMIT 1
    ) provenance ON TRUE'''


def record_source_url(url, attrs):
    """Prefer the published identifier, which survives ArcGIS object-ID rebuilds."""
    if not url or not re.search(r'/(?:MapServer|FeatureServer)/\d+/?$', urlsplit(url).path, re.I):
        return url
    fields = {k.lower(): (k, v) for k, v in (attrs or {}).items()}
    for name in ('permit_number', 'permitnumber', 'apno', 'perm',
                 'planning_app_num', 'application_number', 'applicationnumber',
                 'rownumber', 'objectid', 'fid'):
        if name not in fields:
            continue
        field, value = fields[name]
        if value is None or not str(value).strip():
            continue
        # Field names come from raw publisher attributes, but still validate them.
        if not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', field):
            continue
        escaped = str(value).replace("'", "''")
        where = f"{field}='{escaped}'" if isinstance(value, str) else f'{field}={int(value)}'
        return url.rstrip('/') + '/query?' + urlencode(dict(f='html', where=where, outFields='*', returnGeometry='false'))
    # A dataset overview is not evidence for an individual permit.
    return None


def project_source_url(row):
    return record_source_url(row.get('source_url'), row.get('source_attributes'))


def published_fields(attrs):
    """Expose scalar publisher evidence without collector metadata or geometry.

    Derive this at read time so existing observations need no re-harvest and
    presentation changes do not create false project-change alerts.
    """
    from .hrm_arcgis import _parse_arcgis_date
    labels = {'Civic#': 'Civic number', 'Residential': 'Residential indicator',
              'HeritageArea': 'Heritage area indicator', 'ESRI_OID': 'Source object ID',
              'PID': 'PID', 'APNO': 'Application number'}
    result = []
    for name, value in (attrs or {}).items():
        if name.startswith('__') or name.lower() in ('shape', 'geometry'):
            continue
        if value is not None and not isinstance(value, (str, int, float, bool)):
            continue
        label = labels.get(name) or re.sub(r'(?<=[a-z0-9])(?=[A-Z])', ' ', name.replace('_', ' ')).capitalize()
        if value is not None and ('date' in name.lower() or name.lower().endswith('dttm')):
            parsed = _parse_arcgis_date(value)
            if parsed:
                value = parsed.isoformat()
        result.append(dict(name=name, label=label, value=value))
    return result
