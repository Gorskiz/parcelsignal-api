"""Public coverage check: how much data ParcelSignal holds for a parcel, without the data.

The homepage and signup flow let anyone enter a PID or civic address and see
data depth — counts, availability flags, and municipal coverage — so nobody
subscribes expecting HRM-grade coverage in a municipality where only the
province-wide layers (PVSC assessments, sales, NSPRD boundaries) exist. The
payload deliberately carries no assessed values, sale prices, or sale dates.
"""

from __future__ import annotations

from datetime import date, timedelta
from math import cos, radians
from typing import Any

from . import db
from .property_search import parse_identifier, property_search_clause
from .comparables import (
    _FIELD_ALIASES,
    _class_search_terms,
    _class_token,
    _clean_text,
    _coalesced_expr,
    _float_or_none,
    _int_or_none,
    _numeric_expr,
    _pg_num,
    _table_columns,
    MIN_RESALE_PRICE,
)
from .provenance import MUNICIPAL_LAYER_LABELS, PROVINCE_WIDE_LAYERS, _MUNICIPAL_COVERAGE, coverage_for
from .sources import DISCLAIMER_TEXT

COMPARABLE_RADIUS_KM = 10.0
COMPARABLE_WINDOW_MONTHS = 36
# Counts above the cap read as "plenty" without turning the public endpoint
# into a bulk market-statistics feed.
COMPARABLE_COUNT_CAP = 250

_MUNICIPALITY_DISPLAY = {
    "HALIFAX": "Halifax Regional Municipality",
    "CAPE BRETON": "Cape Breton Regional Municipality",
    "KINGS": "Kings County",
    "EAST HANTS": "East Hants",
    "CUMBERLAND": "Cumberland County",
    "ANNAPOLIS": "Annapolis County",
}


def coverage_summary_payload() -> dict[str, Any]:
    """Region-level coverage disclosure for the homepage and signup pages."""

    return {
        "province": "Nova Scotia",
        "province_wide": list(PROVINCE_WIDE_LAYERS),
        "municipal": [
            {
                "municipality": _MUNICIPALITY_DISPLAY.get(key, key.title()),
                "layers": [MUNICIPAL_LAYER_LABELS[layer] for layer in layers],
            }
            for key, layers in _MUNICIPAL_COVERAGE.items()
        ],
        "notes": [
            "ParcelSignal covers Nova Scotia only. Assessments, sales history, and parcel boundaries are province-wide; municipal layers such as permits, zoning, and planning applications exist only where listed above.",
            "Permit and development coverage is deepest in Halifax Regional Municipality.",
        ],
        "source": {"mode": "static", "disclaimer": DISCLAIMER_TEXT},
    }


def coverage_suggestions(q: str, limit: int = 5) -> dict[str, Any]:
    """Public autocomplete contains identity fields only, never research values."""
    if not db.database_ready():
        return {"results": []}
    with db.connection() as con:
        columns = _table_columns(con, "property_intelligence")
        if not columns:
            return {"results": []}
        clause, params = property_search_clause(_clean_text(q), columns)
        names = ("aan", "pid", "civic_address", "community", "municipal_unit")
        projection = ','.join(name if name in columns else f"NULL AS {name}" for name in names)
        rows = con.execute(f"SELECT {projection} FROM property_intelligence WHERE {clause} "
            "ORDER BY civic_address,aan LIMIT %s", [*params, max(1, min(limit, 5))]).fetchall()
    return {"results": [dict(id=row['aan'], pid=row['pid'], address=row['civic_address'],
        community=row['community'], municipality=row['municipal_unit']) for row in rows]}


def check_coverage(q: str) -> dict[str, Any]:
    """Resolve a PID/AAN/civic address and report data depth without data values."""

    query = _clean_text(q)
    if not query:
        return {"status": "empty", "note": "Enter a PID or civic address to check coverage."}
    if not db.database_ready():
        return {
            "status": "unavailable",
            "note": "Coverage cannot be checked right now. Please try again shortly.",
        }

    with db.connection() as con:
        columns = _table_columns(con, "property_intelligence")
        if not columns:
            return {"status": "unavailable", "note": "Parcel coverage is temporarily unavailable. Please try again shortly."}
        row, ambiguous_count = _resolve_parcel(con, columns, query)
        if row is None and ambiguous_count > 1:
            return {
                "status": "ambiguous",
                "match_count": ambiguous_count,
                "note": f"{ambiguous_count} Nova Scotia parcels match that text. Add a street number or pick a suggestion to check one parcel.",
            }
        if row is None:
            return {
                "status": "not_found",
                "note": (
                    "No Nova Scotia parcel matches that PID or address. ParcelSignal only covers Nova Scotia — "
                    "if this property is outside the province, we have no data on it."
                ),
            }
        raw = dict(row)
        comparable_count = _count_recent_comparables(con, columns, raw)

    return _coverage_payload(raw, comparable_count)


def _resolve_parcel(con: Any, columns: set[str], query: str) -> tuple[Any, int]:
    """Exact identity first, then an unambiguous match using autocomplete's rules."""

    lookup_columns = [name for name in ("aan", "pid", "civic_address") if name in columns]
    stripped = "".join(ch for ch in query if not ch.isspace())
    identifier = parse_identifier(query)
    numeric = identifier is not None or stripped.replace("-", "").isdigit()
    if lookup_columns and not numeric:
        where = " OR ".join(f"UPPER({name}) = UPPER(%s)" for name in lookup_columns)
        matches = con.execute(
            f"SELECT * FROM property_intelligence WHERE {where} LIMIT 2",
            [query] * len(lookup_columns),
        ).fetchall()
        if matches:
            return (matches[0], 1) if len(matches) == 1 else (None, len(matches))

    # Identifier-shaped input: retry with digits / zero-padded digits, the same
    # fallback parcel detail uses. Never applied to text so "10 Maple St" cannot
    # resolve to PID 00000010.
    if numeric:
        digits = stripped.replace("-", "")
        kind, candidates = identifier if identifier is not None else (None, list(dict.fromkeys((digits.zfill(8), digits))))
        if not candidates:
            return None, 0
        identifiers = [name for name in ("pid", "aan") if name in columns and (kind is None or name == kind)]
        if identifiers:
            placeholders = ','.join('%s' for _ in candidates)
            where = ' OR '.join(f"{name} IN ({placeholders})" for name in identifiers)
            matches = con.execute(f"SELECT * FROM property_intelligence WHERE {where} LIMIT 2",
                candidates * len(identifiers)).fetchall()
            if matches:
                return (matches[0], 1) if len(matches) == 1 else (None, len(matches))
        return None, 0

    if "civic_address" not in columns or len(query) < 4:
        return None, 0
    clause, params = property_search_clause(query, columns)
    matches = con.execute(
        f"SELECT * FROM property_intelligence WHERE {clause} LIMIT 2", params
    ).fetchall()
    if len(matches) == 1:
        return matches[0], 1
    return None, len(matches)


def _count_recent_comparables(con: Any, columns: set[str], raw: dict[str, Any]) -> int:
    """Count validity-clean recent sales of the same property class near the parcel.

    Mirrors the resale evidence gate in comparables._query_candidate_rows so the
    teaser number reflects what the Comparable Finder would actually work with.
    """

    where_parts: list[str] = []
    params: list[Any] = []

    # The subject's own sale is not comparable evidence for itself.
    for name in ("pid", "aan"):
        identifier = _clean_text(raw.get(name))
        if identifier and name in columns:
            where_parts.append(f"COALESCE({name}, '') <> %s")
            params.append(identifier)

    class_token = _class_token(raw.get("inferred_property_class"))
    if class_token:
        class_expr = _coalesced_expr(columns, _FIELD_ALIASES["property_type"])
        class_terms = _class_search_terms(class_token)
        where_parts.append("(" + " OR ".join(f"LOWER({class_expr}) LIKE %s" for _ in class_terms) + ")")
        params.extend([f"%{term}%" for term in class_terms])

    lat = _float_or_none(raw.get("lat"))
    lon = _float_or_none(raw.get("lon"))
    if lat is not None and lon is not None and "lat" in columns and "lon" in columns:
        lat_delta = COMPARABLE_RADIUS_KM / 111.0
        lon_delta = COMPARABLE_RADIUS_KM / max(20.0, 111.0 * cos(radians(lat)))
        where_parts.append(f"({_pg_num('lat')} BETWEEN %s AND %s AND {_pg_num('lon')} BETWEEN %s AND %s)")
        params.extend([lat - lat_delta, lat + lat_delta, lon - lon_delta, lon + lon_delta])
    else:
        municipality = _clean_text(raw.get("municipal_unit") or raw.get("county"))
        if municipality:
            muni_expr = _coalesced_expr(columns, _FIELD_ALIASES["municipality"])
            where_parts.append(f"{muni_expr} ILIKE %s")
            params.append(f"%{municipality}%")

    today = date.today()
    cutoff = (today - timedelta(days=round(COMPARABLE_WINDOW_MONTHS * 30.44))).isoformat()
    sale_date_expr = _coalesced_expr(columns, _FIELD_ALIASES["latest_sale_date"])
    sale_price_expr = _numeric_expr(columns, _FIELD_ALIASES["latest_sale_price"])
    where_parts.append(f"({sale_date_expr} BETWEEN %s AND %s AND COALESCE({sale_price_expr}, 0) >= %s)")
    params.extend([cutoff, today.isoformat(), float(MIN_RESALE_PRICE)])
    if "latest_sale_validity" in columns:
        where_parts.append("COALESCE(latest_sale_validity, '') = ''")

    sql = (
        "SELECT COUNT(*) AS n FROM ("
        f"SELECT 1 FROM property_intelligence WHERE {' AND '.join(where_parts)} LIMIT %s"
        ") capped"
    )
    row = con.execute(sql, [*params, COMPARABLE_COUNT_CAP + 1]).fetchone()
    return int(dict(row).get("n") or 0) if row is not None else 0


def _coverage_payload(raw: dict[str, Any], comparable_count: int) -> dict[str, Any]:
    coverage = coverage_for(raw.get("municipal_unit"), raw.get("county"))
    covered_labels = set(coverage.get("municipal_covered") or [])
    permits_covered = MUNICIPAL_LAYER_LABELS["permits"] in covered_labels
    planning_covered = MUNICIPAL_LAYER_LABELS["planning_applications"] in covered_labels
    zoning_covered = MUNICIPAL_LAYER_LABELS["zoning"] in covered_labels

    sales_history_count = _int_or_none(raw.get("sales_count")) or 0
    permit_count = _int_or_none(raw.get("permit_count")) or 0
    planning_count = _int_or_none(raw.get("planning_app_count")) or 0
    has_assessment = _float_or_none(raw.get("assessed_value") or raw.get("taxable_assessed_value")) is not None
    has_building_details = any(
        _clean_text(raw.get(column))
        for column in (
            "residential_year_built",
            "residential_sqft",
            "residential_living_units",
            "bedrooms",
            "commercial_total_sqft",
        )
    )
    has_zoning = bool(_clean_text(raw.get("zoning_code") or raw.get("zoning_name")))

    capped = comparable_count > COMPARABLE_COUNT_CAP
    comparable_reported = COMPARABLE_COUNT_CAP if capped else comparable_count

    return {
        "status": "found",
        "parcel": {
            "pid": _clean_text(raw.get("pid")) or None,
            "civic_address": _clean_text(raw.get("civic_address")) or None,
            "community": _clean_text(raw.get("community")) or None,
            "municipal_unit": _clean_text(raw.get("municipal_unit")) or None,
            "county": _clean_text(raw.get("county")) or None,
        },
        "data": {
            "assessment_on_file": has_assessment,
            "building_details_on_file": has_building_details,
            "sales_history_count": sales_history_count,
            "comparable_sales": {
                "count": comparable_reported,
                "capped": capped,
                "radius_km": COMPARABLE_RADIUS_KM,
                "window_months": COMPARABLE_WINDOW_MONTHS,
                "property_class": _clean_text(raw.get("inferred_property_class")) or None,
            },
            "permits": {"covered": permits_covered, "count": permit_count if permits_covered else None},
            "planning_applications": {"covered": planning_covered, "count": planning_count if planning_covered else None},
            "zoning": {"covered": zoning_covered, "on_file": has_zoning},
        },
        "coverage": coverage,
        "tier": _tier(comparable_count, permits_covered, sales_history_count),
        "source": {
            "mode": "postgres",
            "note": "Coverage counts summarize records on file; underlying values require a workspace account. Verify against official source records before reliance.",
            "disclaimer": DISCLAIMER_TEXT,
        },
    }


def _tier(comparable_count: int, permits_covered: bool, sales_history_count: int) -> dict[str, str]:
    if comparable_count >= 25 and permits_covered:
        return {
            "level": "strong",
            "summary": "Strong coverage: this parcel sits in our deepest data area, with substantial comparable evidence and municipal permit records.",
        }
    if comparable_count >= 25:
        return {
            "level": "moderate",
            "summary": "Good comparable evidence from province-wide sales data, but municipal permit and planning coverage is limited here.",
        }
    if comparable_count >= 5 or sales_history_count > 0:
        return {
            "level": "limited",
            "summary": "Some data on file, but comparable evidence is thin in this area. Expect gaps — check the layer detail below before relying on ParcelSignal here.",
        }
    return {
        "level": "minimal",
        "summary": "Very little evidence on file for this area beyond base assessment records. ParcelSignal is likely not yet useful for this property — we would rather tell you now than after you subscribe.",
    }
