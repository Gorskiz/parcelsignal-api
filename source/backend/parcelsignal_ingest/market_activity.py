"""Member-only market activity projection. Private ledger fields are allowlisted.

Never return source names/URLs, listing/class IDs, candidates, raw events, source
record IDs, brokerages, or arbitrary stored labels/reasons from the evidence file.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

STATUS = {1: 'Expired', 2: 'Sold', 3: 'Cancelled', 4: 'Withdrawn', 5: 'For Sale',
          6: 'Pending', 7: 'For Lease', 9: 'Leased', 10: 'Unknown', 11: 'Rented', -10: 'Coming Soon', -1: 'Not for sale'}
COVERAGE_NOTE = 'Observed activity may be incomplete. Missing observations do not establish that a property is off market.'


def _object_payload(raw):
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('Invalid market activity record')
    return value


def _amount(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (TypeError, ValueError):
        return None


def _date(value):
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except (ValueError, TypeError):
        return None


def _instant(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return parsed.isoformat() if parsed.tzinfo else None
    except (ValueError, TypeError):
        return None


def _status(value):
    try:
        return STATUS.get(int(value), 'Unknown')
    except (ValueError, TypeError):
        return 'Unknown'


def _event(row):
    kind = row.get('change_type')
    if kind == 'listing_status':
        old, new = _status(row.get('old_status_id')), _status(row.get('new_status_id'))
        label = f'{old} → {new}' if row.get('old_status_id') is not None else f'{new} observed'
    elif kind == 'asking_price':
        old, new = _amount(row.get('old_value')), _amount(row.get('new_value'))
        label = 'Asking price changed'
        if new:
            label += f' to ${new:,.0f}'
        if old:
            label += f' (previously ${old:,.0f})'
    elif kind == 'under_offer':
        label = 'Offer activity observed'
    elif kind == 'open_house':
        label = 'Open house activity observed'
    else:
        return None
    return {'id': hashlib.sha256(str(row.get('event_id') or json.dumps(row, sort_keys=True)).encode()).hexdigest()[:20],
            'kind': kind, 'label': label, 'date': _date(row.get('occurred_at')),
            'observed_at': _instant(row.get('first_observed_at'))}


def _price_evidence(listing, link):
    status = _status(listing.get('status_id'))
    if status not in {'Pending', 'Sold'}:
        state = 'not_applicable'
    elif not link:
        state = 'awaiting_pvsc'
    else:
        state = link.get('price_status')
        if state not in {'awaiting_pvsc', 'pvsc_matched', 'review_required'}:
            state = 'awaiting_pvsc'
        if link.get('status_id') != listing.get('status_id'):
            state = 'review_required'
    sale = link.get('linked_sale') if link else None
    if sale is None:
        sale = {}
    elif not isinstance(sale, dict):
        raise ValueError('Invalid market sale record')
    # Check invariants again at the projection boundary. Never show a candidate
    # or ask price as this listing's published transfer price.
    if state == 'pvsc_matched' and (
        link.get('match_confidence') != 'inferred' or (_amount(sale.get('sale_price')) or 0) < 10000
        or sale.get('source_dataset') != 'pvsc_parcel_sales_history_all_ns'
        or sale.get('parcels_in_sale') != 1 or sale.get('validity_flags')
        or not _date(sale.get('sale_date')) or not _instant(link.get('linked_at'))
        or not sale.get('source_record_id')
        or link.get('listing_identity') != {k: listing.get(k) for k in ('pids', 'listed_at', 'status_at', 'status_id')}
    ):
        state = 'review_required'
    labels = {'not_applicable': 'Listing status observed', 'awaiting_pvsc': 'Sale price awaiting PVSC',
              'review_required': 'Sale record match needs review', 'pvsc_matched': 'PVSC sale record matched'}
    return {'state': state, 'label': labels[state],
            'sale_price': _amount(sale.get('sale_price')) if state == 'pvsc_matched' else None,
            'sale_date': _date(sale.get('sale_date')) if state == 'pvsc_matched' else None,
            'pvsc_ingested_at': _instant(link.get('pvsc_ingested_at')) if link else None,
            'matched_at': _instant(link.get('linked_at')) if state == 'pvsc_matched' else None,
            'last_checked_at': _instant(link.get('checked_at')) if link else None,
            'match_quality': 'inferred' if state == 'pvsc_matched' else 'none',
            'registry_verified': False,
            'note': {
                'not_applicable': 'An asking price is not a completed sale price.',
                'awaiting_pvsc': 'No eligible published transfer price has been linked to this listing yet.',
                'review_required': 'The listing-to-transfer association is ambiguous or incomplete. Candidate prices are withheld.',
                'pvsc_matched': 'The association uses parcel, assessment account and dates; registry and listing transaction identity remain unverified.',
            }[state]}


def load_market_activity(pid: str):
    if not re.fullmatch(r'\d{1,8}', pid):
        raise ValueError('PID must contain 1–8 digits')
    path = os.environ.get('PARCELSIGNAL_MARKET_DB_PATH')
    if not path:
        return {'status': 'unavailable', 'listings': [], 'coverage_note': COVERAGE_NOTE}
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=0.2)) as con:
            con.row_factory = sqlite3.Row
            con.execute('PRAGMA query_only=ON')
            con.execute('BEGIN')
            rows = con.execute('''SELECT l.listing_key,l.observed_at,l.payload_json,s.payload_json AS link_json
                FROM market_listing_pids p JOIN market_listings l ON l.listing_key=p.listing_key
                LEFT JOIN market_sale_links s ON s.listing_key=l.listing_key
                WHERE p.pid=? ORDER BY l.observed_at DESC,l.listing_key LIMIT 10''', (pid.zfill(8),)).fetchall()
            results = []
            for row in rows:
                listing = _object_payload(row['payload_json'])
                link = _object_payload(row['link_json']) if row['link_json'] else None
                events = [_event(_object_payload(event[0])) for event in con.execute('''
                    SELECT payload_json FROM market_events WHERE listing_key=?
                    ORDER BY occurred_at DESC,first_observed_at DESC,event_key DESC LIMIT 12''', (row['listing_key'],))]
                results.append({'id': hashlib.sha256(row['listing_key'].encode()).hexdigest()[:20],
                                'status': _status(listing.get('status_id')),
                                'asking_price': _amount(listing.get('asking_price')),
                                'listed_at': _date(listing.get('listed_at')),
                                'status_observed_at': _date(listing.get('status_at')),
                                'last_observed_at': _instant(row['observed_at']),
                                'price_evidence': _price_evidence(listing, link),
                                'events': [event for event in events if event]})
            return {'status': 'available' if results else 'no_observations',
                    'listings': results, 'coverage_note': COVERAGE_NOTE}
    except (sqlite3.Error, ValueError, TypeError, KeyError, OSError):
        # No path, schema, SQL, credentials, or vendor detail in API failures.
        return {'status': 'unavailable', 'listings': [], 'coverage_note': COVERAGE_NOTE}
