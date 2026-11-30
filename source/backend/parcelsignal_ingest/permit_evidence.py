"""Shared permit projections and matching for parcel research and map summaries."""
from datetime import UTC, datetime
import re

from .research import address_key, pid_key, permit_relationship, merge_permit_events

CORE_CROSS_SOURCE_DATASETS = (
    'cbrm_permits', 'hrm_building_permit', 'hrm_issued_building_permits',
    'hrm_issued_construction_permits', 'hrm_issued_engineering_permits',
    'hrm_issued_landuse_permits', 'hrm_legacy_building_permits',
)
ADDITIONAL_CROSS_SOURCE_DATASETS = ('hrm_halifax_water_permits', 'west_hants_permits_2025')
CROSS_SOURCE_DATASETS = CORE_CROSS_SOURCE_DATASETS + ADDITIONAL_CROSS_SOURCE_DATASETS
SEARCH_DATASET_GROUPS = (CORE_CROSS_SOURCE_DATASETS, ADDITIONAL_CROSS_SOURCE_DATASETS)


def first(attrs, *names):
    fields = {k.lower(): v for k, v in attrs.items()}
    return next((fields[n.lower()] for n in names if fields.get(n.lower()) not in (None, '')), None)


def date_value(value):
    if value in (None, '', 0, '0'):
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000, UTC).date().isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        return str(value)[:10]


def integer(value):
    try:
        return int(float(str(value).replace(',', '').replace('$', '')))
    except (ValueError, TypeError, OverflowError):
        return None


def published_pids(value):
    return sorted({pid_key(v) for v in re.split(r'[;,\s/|]+', str(value or '')) if pid_key(v)})


def record_pids(record):
    return record.get('pids') or published_pids(record.get('pid'))


def normalized_record(row):
    return dict(id=row.get('normalized_permit_id'), permit_number=str(row.get('permit_id') or '').strip(),
        pid=row.get('parcel_id'), pids=published_pids(row.get('parcel_id')), address=row.get('civic_address'),
        municipality=row.get('municipality'), jurisdiction='HRM', issued_date=row.get('issued_date'),
        type=row.get('permit_type'), value=row.get('permit_value'), status=row.get('status'),
        source=row.get('source_id') or 'hrm_open_data', source_layer=row.get('layer'),
        updated_at=row.get('normalized_at'), evidence_priority=20)


def cross_source_record(source, key, attrs, fetched_at=None):
    civic = first(attrs, 'CivicAddress', 'civic_address', 'FULL_CIVIC', 'civic')
    if not civic:
        civic = ' '.join(str(v).strip() for v in (
            first(attrs, 'Civic_Number', 'Civic#', 'STNO'),
            first(attrs, 'Street_Name', 'Street', 'STNAME'),
            first(attrs, 'STREET_TYPE', 'SUFFIX')) if v not in (None, ''))
    raw_pid = first(attrs, 'PID', 'Parcel_ID')
    return dict(id=key,
        permit_number=str(first(attrs, 'Permit_Number', 'PermitNumber', 'APNO', 'perm') or '').strip(),
        raw_permit_number=first(attrs, 'Permit_Number', 'PermitNumber', 'APNO', 'perm'),
        pid=raw_pid, pids=published_pids(raw_pid), address=civic,
        municipality=first(attrs, 'Community', 'Municipality', 'CommunityName', 'CITY'),
        community=first(attrs, 'Community', 'CommunityName', 'CITY'),
        jurisdiction='CBRM' if source.startswith('cbrm') else 'WEST HANTS' if source.startswith('west_hants') else 'HRM',
        issued_date=date_value(first(attrs, 'Issued_Date', 'Date_of_Permit_Issuance', 'DateOfPermit', 'ISSDTTM')),
        type=first(attrs, 'Permit_Type', 'PermitType', 'ProjectType', 'Work_Type', 'DEPTCM', 'type_1'),
        value=integer(first(attrs, 'Estimated_Project_Value', 'permit_value', 'ESTIMATED_VALUE_OF_PROJECT', 'DECLVLTN', 'value')),
        status=first(attrs, 'Permit_Status', 'status'),
        description=first(attrs, 'Work_Description', 'description', 'LONG_PROJECT_DESCRIPTION', 'SHORT_PROJECT_DESCRIPTION', 'DESCRIPT', 'puse'),
        source=source, updated_at=fetched_at,
        evidence_priority=10 if source.startswith('hrm_issued_') else 30)


def project_record(row):
    from .project_provenance import project_source_url
    data = row['data']
    return dict(data, id=row['project_id'], permit_number=data.get('publisher_id') or '',
        pid=(data.get('pids') or [''])[0], source=row['source_id'],
        type=data.get('work_type'), value=data.get('estimated_project_value'),
        updated_at=str(row.get('last_seen_at') or ''), source_url=project_source_url(row), evidence_priority=0)


def scoped_records(records, municipality='', community=''):
    for record in records:
        if not (record.get('pids') or str(record.get('pid') or '').strip()):
            # Unit-specific projects cannot be assigned to an entire property by civic alone.
            if record.get('unit_identifier'):
                continue
            jurisdiction = record.get('jurisdiction') or ('CBRM' if str(record.get('source', '')).startswith('cbrm') else 'HRM')
            muni = municipality.upper()
            municipality_patterns = {
                'HRM': r'\b(?:HALIFAX|HRM)\b',
                'CBRM': r'\b(?:CAPE BRETON|CBRM)\b',
                'WEST HANTS': r'\bWEST HANTS\b',
            }
            pattern = municipality_patterns.get(jurisdiction)
            if muni.strip() and pattern and not re.search(pattern, muni):
                continue
            if community and record.get('community') and address_key(community) != address_key(record['community']):
                continue
            key = address_key(record.get('address'))
            if not key or not key.split()[0].isdigit() or int(key.split()[0]) == 0:
                continue
        yield record


def parcel_events(records, pid, address, municipality='', community='', aliases=()):
    addresses = [dict(civic_address=address, municipal_unit=municipality, community=community), *aliases]
    ordered = sorted(records,
        key=lambda r: (r.get('evidence_priority', 20), str(r.get('source') or ''), str(r.get('id') or '')))
    matched = []
    for record in ordered:
        for alias in addresses:
            if not next(scoped_records([record], alias.get('municipal_unit') or '', alias.get('community') or ''), None):
                continue
            relation = permit_relationship(record, pid, alias.get('civic_address'))
            if relation:
                if alias.get('civic_address') != address and not record_pids(record):
                    relation = 'Exact civic address on the same parcel; PID unavailable'
                matched.append(dict(record, relationship=relation))
                break
    return merge_permit_events(matched)
