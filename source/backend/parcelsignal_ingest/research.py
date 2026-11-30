"""Deterministic, source-preserving property research shared by screen and exports."""
from __future__ import annotations
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, UTC
import hashlib
import json
import re

CAP_NOTE = 'CAP is generally removed in the year following a sale; qualifying family purchases may be excepted. Verify eligibility and the applicable roll with PVSC.'
CAP_URL = 'https://www.pvsc.ca/understand-your-assessment/capped-assessment-program'


def pid_key(value):
    text = re.sub(r'\s+', '', str(value or ''))
    return text.zfill(8) if re.fullmatch(r'\d{1,8}', text) and int(text) else None


def address_key(value):
    tokens = re.sub(r'[^A-Z0-9 ]', ' ', str(value or '').split(',')[0].upper()).split()
    aliases = {'CRESCENT':'CRES', 'ROAD':'RD', 'STREET':'ST', 'AVENUE':'AVE', 'DRIVE':'DR', 'COURT':'CT', 'BOULEVARD':'BLVD', 'LANE':'LN', 'HIGHWAY':'HWY', 'SAINT':'ST'}
    return ' '.join(aliases.get(t, t) for t in tokens)


def permit_relationship(record, pid, address):
    published_pids = record.get('pids') or []
    if published_pids:
        if pid_key(pid) in [pid_key(value) for value in published_pids]:
            return 'Published PID match (multi-parcel project)' if len(published_pids)>1 else 'Published PID match'
        return None
    raw_pid = str(record.get('pid') or '').strip()
    recorded = pid_key(raw_pid) or raw_pid.upper()
    if recorded:
        return 'Published PID match' if recorded == (pid_key(pid) or str(pid or '').strip().upper()) else None
    if address_key(address) and address_key(record.get('address')) == address_key(address):
        return 'Exact civic address; PID unavailable'
    return None


def permit_events(records, pid, address):
    matched = []
    for record in records:
        relation = permit_relationship(record, pid, address)
        if relation:
            matched.append(dict(record, relationship=relation))
    return merge_permit_events(matched)


def merge_permit_events(records):
    events = {}
    for record in records:
        relation = record['relationship']
        number = str(record.get('permit_number') or '').strip()
        # Row identifiers are never represented as permit numbers. Without a
        # publisher event identifier, keep independent observations separate.
        jurisdiction = record.get('jurisdiction') or ('HRM' if str(record.get('source') or '').startswith('hrm') else 'CBRM' if str(record.get('source') or '').startswith('cbrm') else str(record.get('municipality') or '').upper())
        key = ('permit', jurisdiction, number.upper()) if number else ('observation', record.get('source'), record.get('source_layer'), record.get('id'))
        lineage = {k:record.get(k) for k in ('id','source','source_layer','source_url','updated_at','issued_date','status')}
        if key in events:
            events[key]['observations'].append(lineage)
            for field, value in record.items():
                if events[key].get(field) in (None, '') and value not in (None, ''):
                    events[key][field] = value
        else:
            events[key] = dict(record, relationship=relation, source_record_id=record.get('id'), observations=[lineage])
    return sorted(events.values(), key=lambda r: str(r.get('issued_date') or ''), reverse=True)


def grouped_sales(sales, year):
    groups = {}
    for sale in sales:
        row = dict(sale)
        identifier = row.get('transaction_id')
        terms = (row.get('sale_date'), row.get('sale_price'), row.get('parcels_in_sale'))
        key = ('transaction', row.get('source_dataset'), identifier, *terms) if identifier else ('observed', *terms)
        raw_flags = row.get('validity_flags') or []
        flags = list(raw_flags) if isinstance(raw_flags, list) else [f for f in str(raw_flags).split(',') if f]
        if key in groups:
            groups[key]['observations'].append(row)
            groups[key]['validity_flags'] = list(dict.fromkeys([*groups[key]['validity_flags'], *flags]))
        else:
            if row.get('sale_price') == 0 and 'nominal_or_zero' not in flags:
                flags.append('nominal_or_zero')
            if (row.get('parcels_in_sale') or 0) > 1 and 'multi_parcel' not in flags:
                flags.append('multi_parcel')
            if year and str(row.get('sale_date') or '')[:4].isdigit() and int(str(row['sale_date'])[:4]) < int(year):
                flags.append('sale_predates_current_improvements')
            groups[key] = dict(row, observations=[row], validity_flags=flags, historic_characteristics='Not established by current assessment records')
    for row in groups.values():
        row['observation_count'] = len(row['observations'])
        row['identity_status'] = 'Publisher transaction identifier' if row.get('transaction_id') else ('Repeated observations; transaction identity unresolved' if row['observation_count'] > 1 else 'Observed transfer; transaction identity unverified')
        if row['observation_count'] > 1 and not row.get('transaction_id'):
            row['validity_flags'].append('repeated_observations_unresolved')
    return sorted(groups.values(), key=lambda r:str(r.get('sale_date') or ''), reverse=True)


def screening_status(item):
    status = item.get('status')
    if status in ('flagged','matched'): return 'matched'
    detail = str(item.get('detail') or '').lower()
    if 'outside' in detail: return 'outside_coverage'
    # Limited study extents do not establish clearance beyond those extents.
    if status == 'screened_clear' and any(x in detail for x in ('limited','study areas','southwest','south-west','antigonish','truro','pictou','bedford')):
        return 'coverage_unconfirmed'
    if status in ('screened_clear','no_matches'): return 'no_match_in_published_coverage'
    if status in ('not_screened','not_available'): return 'not_checked'
    return status or 'not_checked'


def build_snapshot(detail, context=None, boundary=None, build_stamp=None):
    result = deepcopy(detail)
    p = result['property']; a = result.get('assessment', {}); b = result.get('building', {})
    result['context'] = context or {'status':'unavailable','layers':[]}
    result['boundary'] = boundary
    result['sales_history'] = grouped_sales(result.get('sales_history', []), p.get('yearBuilt'))
    result['sales_observation_count'] = sum(x['observation_count'] for x in result['sales_history'])
    result['salesTotal'] = len(result['sales_history'])
    result['sales']['sales_count'] = len(result['sales_history'])
    result['sales']['count_basis'] = 'Distinct observed date/price/parcel groups; unresolved repeats retained in lineage'
    p['salesCount'] = len(result['sales_history'])
    p['permitCount'] = len(result.get('permits', []))
    result.setdefault('development', {})['permit_count'] = p['permitCount']
    result['development']['related_permit_records'] = p['permitCount']
    for item in result.get('risk_screening', []): item['status'] = screening_status(item)
    needs = []
    def add(code, title, action, evidence):
        needs.append(dict(code=code, title=title, action=action, evidence=evidence))
    if result.get('possible_permits'): add('permit_relationship','Possible permit relationships need review','Check the published PID and civic relationship; these observations are excluded from subject counts.',str(len(result['possible_permits']))+' unresolved observations')
    early = [s for s in result['sales_history'] if 'sale_predates_current_improvements' in s['validity_flags']]
    if early: add('historic_asset','Sale predates current improvements','Confirm the improvements and condition at transfer before using this sale.', ', '.join(str(s.get('sale_date')) for s in early))
    if not result['sales_history'] and p.get('latestSaleDate'): add('history_unavailable','Full sale history unavailable','Verify the latest summary transfer and obtain its transaction history.',str(p['latestSaleDate']))
    repeated = [s for s in result['sales_history'] if s['observation_count'] > 1 and not s.get('transaction_id')]
    if repeated: add('sale_identity','Repeated sales observations','Verify transaction identity in the registry. Repeated observations are grouped, not asserted to be duplicate transactions.',str(sum(s['observation_count'] for s in repeated))+' observations')
    if any((s.get('parcels_in_sale') or 0)>1 for s in result['sales_history']): add('multi_parcel','Multi-parcel transfer','Establish the allocation to the subject parcel.', 'Published parcel count')
    dwellings = b.get('dwellings') or []
    signatures = defaultdict(list)
    for d in dwellings: signatures[json.dumps({k:v for k,v in d.items() if k not in ('dwellingIndex','source_record_id','source_dataset','building_id','observations')},sort_keys=True,default=str)].append(d)
    if (len(dwellings)>1 and any(not d.get('building_id') for d in dwellings)) or any(len(v)>1 and len({d.get('building_id') for d in v}) != len(v) for v in signatures.values()):
        b['units']['available'] = False
        b['units']['confidence'] = 'Multiple dwelling observations; building identity unresolved'
        b['units']['unavailable_reason'] = 'Do not sum repeated dwelling observations until building identities are verified.'
        p['unitsAvailable'] = False
        add('building_identity','Dwelling identity needs reconciliation','Check source dwelling/building identifiers before aggregating units or area.',str(len(dwellings))+' dwelling observations on this assessment account')
    if not p.get('bldArea'): add('area_missing','Building area unavailable','Obtain and verify the relevant living/leasable area.', 'Current assessment account')
    layers = result['context'].get('layers', [])
    for layer in layers:
        if not layer.get('radius_m') and layer.get('match_count',0)>1 and ('far' in layer.get('dataset_id','') or 'floor' in layer.get('dataset_id','')):
            add('overlapping_controls','Multiple planning controls intersect','Review every mapped portion and applicable plan; no maximum FAR is assumed.',layer['name'])
    gaps = [r.get('label',r.get('layer')) for r in result.get('risk_screening',[]) if r['status'] in ('outside_coverage','not_checked','coverage_unconfirmed','unavailable')]
    gaps += [l['name'] for l in layers if l.get('status') in ('not_checked','not_screened','outside_coverage','unavailable')]
    if not layers: gaps.append('Additional public records unavailable')
    if gaps: add('coverage','Screening coverage needs verification','Use official mapping or further investigation for checks without confirmed coverage.', '; '.join(gaps))
    taxyear = result.get('tax',{}).get('latest_tax_year')
    if taxyear and str(taxyear)!=str(a.get('tax_year')): add('tax_year','Assessment and tax records have different years','Confirm current taxable values and applicable municipal rates.',f'Assessment {a.get("tax_year")}; tax record {taxyear}')
    if p.get('estimatedAnnualTax') and not p.get('taxRateYear'): add('tax_rate','Tax estimate has no verified rate year','Obtain the applicable rate and billed charges before relying on the estimate.',f'Base rate {p.get("taxRateUsed")} per $100')
    result['verification'] = needs
    result['cap_note'] = CAP_NOTE; result['cap_url'] = CAP_URL
    timeline = [dict(date=s.get('sale_date'),kind='Sale',label=f'${s.get("sale_price"):,}' if s.get('sale_price') is not None else 'Price unavailable',status=s['identity_status'],flags=s['validity_flags']) for s in result['sales_history']]
    if p.get('yearBuilt'): timeline.append(dict(date=str(p['yearBuilt']),kind='Current building record',label='Year built as currently recorded; completion not established by permits',status='Assessment characteristic',flags=[]))
    timeline += [dict(date=r.get('issued_date'),kind='Permit',label=r.get('type') or r.get('permit_number') or 'Permit observation',status=r.get('status'),flags=[],id=r.get('permit_number'),relationship=r.get('relationship')) for r in result.get('permits', [])]
    result['timeline'] = sorted(timeline,key=lambda r:str(r.get('date') or ''),reverse=True)
    p['lastUpdated'] = max((str(x) for x in (p.get('latestSaleDate'),p.get('latestPermitDate'),str(a.get('tax_year') or '')) if x), default='Unknown')
    result['dates'] = dict(assessment_year=a.get('tax_year'),tax_record_year=taxyear,latest_transfer=p.get('latestSaleDate'),latest_permit=p.get('latestPermitDate'),published_build=build_stamp)
    result['snapshot_id'] = 'PS-'+hashlib.sha256(json.dumps(result,sort_keys=True,default=str,separators=(',',':')).encode()).hexdigest()[:16]
    result['generated_at'] = datetime.now(UTC).isoformat()
    result['schema_version'] = 1
    return result
