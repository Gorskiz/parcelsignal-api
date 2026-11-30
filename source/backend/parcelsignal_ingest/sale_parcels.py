"""Source-qualified links between recorded multi-parcel sale observations."""
from __future__ import annotations
from typing import Any


def related_parcels(con: Any, property_row: dict, *, sale_date: str | None = None,
                    sale_price: int | None = None, source_record_id: str | None = None,
                    offset: int = 0, limit: int = 25, use_latest: bool = True) -> dict:
    aan = property_row['aan']
    if source_record_id:
        anchors = con.execute('SELECT * FROM property_sales WHERE aan=%s AND source_record_id=%s', (aan, source_record_id)).fetchall()
    else:
        if use_latest and sale_date is None and sale_price is None:
            sale_date = property_row.get('latest_sale_date')
            raw_price = property_row.get('latest_sale_price')
            sale_price = int(raw_price) if raw_price not in (None, '') else None
        anchors = con.execute('''SELECT * FROM property_sales WHERE aan=%s
            AND sale_date IS NOT DISTINCT FROM %s AND sale_price IS NOT DISTINCT FROM %s''', (aan, sale_date, sale_price)).fetchall()
    result = dict(subject_aan=aan, results=[], total_accounts=0, offset=offset, limit=limit,
                  basis='unavailable', declared_parcels=None, sale_date=sale_date, sale_price=sale_price,
                  note='The source does not supply a complete parcel list. Current primary PIDs identify assessment accounts today, not necessarily the parcels as transferred.')
    if not anchors:
        result['message'] = 'No matching sale observation was found for this property.'
        return result
    dates_prices = {(r['sale_date'], r['sale_price'], r['parcels_in_sale']) for r in anchors}
    if len(dates_prices) != 1:
        result['message'] = 'This reference matches conflicting sale observations. Review the source history before linking parcels.'
        return result
    sale_date, sale_price, parcel_count = next(iter(dates_prices))
    result.update(sale_date=sale_date, sale_price=sale_price, declared_parcels=parcel_count)
    if not parcel_count or parcel_count <= 1:
        result['message'] = 'This observation does not report a multi-parcel transfer.'
        return result
    identities = {(r['source_dataset'], r['transaction_id']) for r in anchors if r['source_dataset'] and r['transaction_id']}
    if len(identities) > 1:
        result['message'] = 'Several publisher transaction IDs match. Choose a specific source observation from the sale history.'
        return result
    if identities:
        dataset, transaction = next(iter(identities))
        clause = 's.source_dataset=%s AND s.transaction_id=%s'
        values = [dataset, transaction]
        result.update(basis='publisher_transaction_id', message='These accounts share a publisher transaction ID. This does not independently verify the transaction terms or establish a complete parcel list.')
    else:
        nominal = any('nominal' in str(r.get('validity_flags') or '') for r in anchors)
        if not sale_date or sale_price is None or sale_price <= 1 or nominal:
            result['message'] = 'Other parcels cannot be identified reliably from a nominal, zero-price or unpriced transfer without a publisher transaction ID.'
            return result
        datasets = sorted({r['source_dataset'] for r in anchors if r['source_dataset']})
        if not datasets:
            result['message'] = 'The source dataset is unavailable; matching parcels cannot be linked reliably.'
            return result
        clause = '''s.sale_date=%s AND s.sale_price=%s AND s.parcels_in_sale=%s
            AND s.source_dataset=ANY(%s) AND NULLIF(s.transaction_id,'') IS NULL'''
        values = [sale_date, sale_price, parcel_count, datasets]
        result.update(basis='matching_observations', message='Possible related parcels only: the date, price, reported parcel count and source match. Shared transaction identity is not established; coincidental matches and missing parcels are possible.')
    where = f'''{clause} AND s.aan<>%s
        AND (NULLIF(p.pid,'') IS NULL OR NULLIF(p.pid,'') IS DISTINCT FROM NULLIF(%s,''))'''
    values.extend([aan, property_row.get('pid')])
    result['total_accounts'] = con.execute(f'''SELECT count(DISTINCT s.aan)
        FROM property_sales s JOIN property_intelligence p ON p.aan=s.aan WHERE {where}''', values).fetchone()[0]
    rows = con.execute(f'''WITH peers AS (
        SELECT s.aan,jsonb_agg(DISTINCT jsonb_build_object(
            'date',s.sale_date,'price',s.sale_price,'parcels',s.parcels_in_sale,
            'sourceRecordId',s.source_record_id,'sourceDataset',s.source_dataset,
            'transactionId',s.transaction_id,'flags',s.validity_flags)) evidence
        FROM property_sales s JOIN property_intelligence p ON p.aan=s.aan
        WHERE {where} GROUP BY s.aan ORDER BY s.aan LIMIT %s OFFSET %s
    ) SELECT row_to_json(p) property,peers.evidence FROM peers
        JOIN property_intelligence p ON p.aan=peers.aan ORDER BY peers.aan''', [*values, limit, offset]).fetchall()
    result['results'] = [dict(property=r['property'], evidence=r['evidence']) for r in rows]
    return result
