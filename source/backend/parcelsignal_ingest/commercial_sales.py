"""Commercial sale observations, grouped without claiming verified deal identity."""
from __future__ import annotations

from datetime import date
from typing import Any

from . import db
from .property_links import search_clause


def search_sales(*, q: str = '', municipality: str = '', date_from: date | None = None,
                 date_to: date | None = None, min_price: int | None = None,
                 max_price: int | None = None, positive_only: bool = True,
                 limit: int = 25, offset: int = 0) -> dict[str, Any]:
    """Search every recorded sale, never filtering on the latest-transfer summary."""
    property_where = ["inferred_property_class = 'commercial'"]
    params: list[Any] = []
    if q.strip():
        with db.connection() as lookup_con:
            clause, values = search_clause(lookup_con, q)
        property_where.append(clause)
        params.extend(values)
    if municipality.strip():
        property_where.append("(municipal_unit ILIKE %s OR community ILIKE %s)")
        params.extend([f'%{municipality.strip()}%'] * 2)
    sale_where = []
    for value, clause in [(date_from, 's.sale_date >= %s'), (date_to, 's.sale_date <= %s'),
                          (min_price, 's.sale_price >= %s'), (max_price, 's.sale_price <= %s')]:
        if value is not None:
            sale_where.append(clause)
            params.append(value.isoformat() if isinstance(value, date) else value)
    if positive_only:
        sale_where.append('s.sale_price > 0')
    cte = f"""WITH properties AS (
      SELECT aan FROM property_intelligence WHERE {' AND '.join(property_where)}
    ), grouped AS (
      SELECT s.aan,s.sale_date,s.sale_price,s.parcels_in_sale,NULLIF(s.transaction_id,'') transaction_id,
        CASE WHEN NULLIF(s.transaction_id,'') IS NOT NULL THEN NULLIF(s.source_dataset,'') END transaction_source,
        count(*) observation_count,array_agg(DISTINCT s.validity_flags) flags,
        array_remove(array_agg(DISTINCT s.source_record_id),NULL) source_record_ids,
        array_remove(array_agg(DISTINCT s.source_dataset),NULL) source_datasets
      FROM property_sales s JOIN properties p ON p.aan=s.aan
      {'WHERE ' + ' AND '.join(sale_where) if sale_where else ''}
      GROUP BY s.aan,s.sale_date,s.sale_price,s.parcels_in_sale,NULLIF(s.transaction_id,''),
        CASE WHEN NULLIF(s.transaction_id,'') IS NOT NULL THEN NULLIF(s.source_dataset,'') END
    )"""
    with db.connection() as con:
        total = con.execute(cte + ' SELECT count(*) FROM grouped', params).fetchone()[0]
        order = 'sale_date DESC NULLS LAST,sale_price DESC NULLS LAST,aan,parcels_in_sale NULLS LAST,transaction_id NULLS LAST,transaction_source NULLS LAST'
        rows = con.execute(cte + f""", paged AS (
          SELECT * FROM grouped ORDER BY {order} LIMIT %s OFFSET %s
        ) SELECT g.*,row_to_json(p) property FROM paged g
          JOIN property_intelligence p ON p.aan=g.aan
          ORDER BY g.sale_date DESC NULLS LAST,g.sale_price DESC NULLS LAST,g.aan,
            g.parcels_in_sale NULLS LAST,g.transaction_id NULLS LAST,g.transaction_source NULLS LAST
        """, [*params, limit, offset]).fetchall()
    results = []
    for row in rows:
        flags = sorted({flag.strip() for group in row['flags'] if group for flag in group.split(',') if flag.strip()})
        if row['sale_price'] == 0 and 'nominal_price' not in flags:
            flags.append('nominal_price')
        if (row['parcels_in_sale'] or 0) > 1 and 'multi_parcel' not in flags:
            flags.append('multi_parcel')
        if row['observation_count'] > 1 and not row['transaction_id']:
            flags.append('repeated_observations_unresolved')
        results.append(dict(property=row['property'], sale=dict(
            date=row['sale_date'] or None, price=row['sale_price'], parcels=row['parcels_in_sale'],
            transactionId=row['transaction_id'] or None, flags=flags,
            observationCount=row['observation_count'], sourceRecordIds=row['source_record_ids'],
            sourceDatasets=row['source_datasets'], identityStatus='Publisher transaction identifier'
            if row['transaction_id'] else 'Observed transfer; transaction identity unverified')))
    return dict(count=len(results), total_matches=total, offset=offset, limit=limit, results=results,
                source=dict(mode='postgres', note='Commercial classification reflects the current assessment account. Sale prices are recorded observations, not verified transaction terms or allocated parcel values.'))
