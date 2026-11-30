"""Friendly source labels, per-source freshness, and municipal coverage disclosure.

property_intelligence rows carry machine tokens in enrichment_sources (for
example ``hrm_tax`` or ``kings_zoning``). This module turns those tokens into
customer-readable labels, attaches an "as of" harvest date per source, and
states which enrichment layers ParcelSignal actually ingests for a given
municipality so thin records read as coverage gaps rather than data-poor
parcels.
"""

from __future__ import annotations

import re
import time
from typing import Any

from . import db

SOURCE_LABELS = {
    "pvsc": "PVSC assessment roll",
    "ns_civic": "NS civic address points",
    "hrm_parcel": "HRM parcel accounts",
    "hrm_civic": "HRM civic addresses",
    "hrm_tax": "HRM tax billing",
    "hrm_permit": "HRM building permits",
    "cbrm_permit": "CBRM building permits",
    "nsprd_spatial_pid_bridge": "NSPRD parcel boundary linkage",
    "property_intelligence": "ParcelSignal fused record",
    "user_mls": "User-supplied MLS data",
}

_ACRONYMS = {"hrm": "HRM", "cbrm": "CBRM", "ns": "NS", "nsprd": "NSPRD", "pvsc": "PVSC", "pid": "PID", "aan": "AAN"}

# enrichment token -> cross_source_datasets dataset_id prefixes that feed it
_TOKEN_DATASET_PREFIXES = {
    "pvsc": ("pvsc_",),
    "ns_civic": ("ns_civic_points",),
    "hrm_parcel": ("hrm_parcel_accounts",),
    "hrm_civic": ("hrm_civic_addresses",),
    "hrm_tax": ("hrm_tax_bill_info",),
    "cbrm_permit": ("cbrm_permits",),
}

MUNICIPAL_LAYER_LABELS = {
    "permits": "Building permits",
    "tax": "Municipal tax billing",
    "civic_addresses": "Civic addresses",
    "zoning": "Zoning boundaries",
    "planning_applications": "Planning applications",
    "development_agreements": "Development agreements",
    "land_use": "Land-use designations",
    "rental_registry": "Residential rental registry",
    "hazard_screening": "Flood, heritage, and hazard overlays",
}

# Which municipal enrichment layers each municipality actually has ingested.
# Keys are matched as substrings of the upper-cased municipal_unit/county.
# Zoning is only claimed where the live database actually carries the
# parcel-linked join (check `SELECT zoning_source, count(*) FROM
# property_intelligence ... GROUP BY 1` after a rebuild before flipping a
# claim here).
_MUNICIPAL_COVERAGE = {
    "HALIFAX": ("permits", "tax", "civic_addresses", "zoning", "planning_applications", "rental_registry", "hazard_screening"),
    "CAPE BRETON": ("permits", "civic_addresses", "zoning"),
    "KINGS": ("zoning", "development_agreements", "hazard_screening"),
    "EAST HANTS": ("zoning", "planning_applications", "development_agreements", "land_use"),
    "CUMBERLAND": ("zoning",),
    "ANNAPOLIS": ("zoning",),
}

PROVINCE_WIDE_LAYERS = (
    "PVSC assessed values, characteristics, and sales history",
    "NSPRD parcel boundaries",
    "NS civic address points",
)

_FRESHNESS_TTL_SECONDS = 60.0
_freshness_cache: dict[str, tuple[float, dict[str, str]]] = {}

# Sources whose upstream is not a harvested cross_source dataset (or whose
# dataset row would resolve to an unhelpful machine endpoint).
_STATIC_SOURCE_URLS = {
    "cmhc_rental_market_survey": "https://www.cmhc-schl.gc.ca/professionals/housing-markets-data-and-research/housing-data/data-tables/rental-market-report-data-tables",
    "nsprd_spatial_pid_bridge": "https://geonova.novascotia.ca/geodata",
    "pvsc": "https://www.thedatazone.ca/",
    "hrm_permit": "https://data-hrm.hub.arcgis.com/",
    "hrm_open_data": "https://data-hrm.hub.arcgis.com/",
    "nova_scotia_open_data": "https://data.novascotia.ca/",
}

_SOCRATA_RESOURCE_RE = re.compile(r"^(https?://[^/]+)/resource/([a-z0-9]{4}-[a-z0-9]{4})\.json", re.IGNORECASE)

_source_url_cache: dict[str, tuple[float, dict[str, str]]] = {}


def _human_source_url(service_url: Any) -> str | None:
    url = str(service_url or "").strip()
    if not url:
        return None
    match = _SOCRATA_RESOURCE_RE.match(url)
    if match:
        return f"{match.group(1)}/d/{match.group(2)}"
    return url.split("?", 1)[0]


def dataset_source_urls() -> dict[str, str]:
    """Human-viewable source page per dataset id / enrichment source token.

    Socrata resource endpoints become the dataset landing page
    (https://host/d/<4x4>); ArcGIS REST layer URLs are browsable as-is.
    Enrichment tokens resolve through the same dataset prefixes used for
    freshness so provenance rows can link out too.
    """

    now = time.monotonic()
    cached = _source_url_cache.get("_")
    if cached and (now - cached[0]) < _FRESHNESS_TTL_SECONDS:
        return cached[1]
    if not db.database_ready():
        return cached[1] if cached else dict(_STATIC_SOURCE_URLS)

    urls: dict[str, str] = dict(_STATIC_SOURCE_URLS)
    rows: list[Any] = []
    with db.connection() as con:
        try:
            rows = con.execute("SELECT dataset_id, service_url FROM cross_source_datasets").fetchall()
        except Exception:
            rows = []
    for row in rows:
        human = _human_source_url(row[1])
        if human:
            urls.setdefault(str(row[0]), human)
    for token, prefixes in _TOKEN_DATASET_PREFIXES.items():
        if token in urls:
            continue
        candidates = sorted(
            url for dataset_id, url in urls.items() if any(dataset_id.startswith(prefix) for prefix in prefixes)
        )
        if candidates:
            urls[token] = candidates[0]
    _source_url_cache["_"] = (now, urls)
    return urls


def source_label(token: str) -> str:
    token = str(token or "").strip()
    if token in SOURCE_LABELS:
        return SOURCE_LABELS[token]
    words = [part for part in token.split("_") if part]
    return " ".join(_ACRONYMS.get(word, word.capitalize()) for word in words) or token


def dataset_freshness() -> dict[str, str]:
    """Successful download timestamp per enrichment source token / dataset id.

    Cached with a short TTL so parcel-detail requests stay cheap without going
    stale for long after a harvest.
    """

    now = time.monotonic()
    cached = _freshness_cache.get("_")
    if cached and (now - cached[0]) < _FRESHNESS_TTL_SECONDS:
        return cached[1]
    if not db.database_ready():
        return cached[1] if cached else {}

    freshness: dict[str, str] = {}
    with db.connection() as con:
        try:
            dataset_updated = {
                str(row[0]): str(row[1] or (row[2] if row[3] in ('completed', 'complete') else '') or "")
                for row in con.execute("SELECT dataset_id, completed_at, updated_at, status FROM cross_source_datasets").fetchall()
            }
        except Exception:
            dataset_updated = {}
        for dataset_id, updated in dataset_updated.items():
            if updated:
                freshness[dataset_id] = updated
        for token, prefixes in _TOKEN_DATASET_PREFIXES.items():
            stamps = [
                updated
                for dataset_id, updated in dataset_updated.items()
                if updated and any(dataset_id.startswith(prefix) for prefix in prefixes)
            ]
            if stamps:
                # A composite source must not look newer than its oldest feed.
                freshness[token] = min(stamps)
        try:
            row = con.execute("SELECT MAX(fetched_at) FROM raw_payload_pages WHERE status = 'succeeded'").fetchone()
            if row and row[0]:
                freshness["hrm_permit"] = str(row[0])
        except Exception:
            pass
        try:
            row = con.execute("SELECT MAX(matched_at) FROM spatial_pid_aan_bridge").fetchone()
            if row and row[0]:
                freshness["nsprd_spatial_pid_bridge"] = str(row[0])
        except Exception:
            pass

    _freshness_cache["_"] = (now, freshness)
    return freshness


def coverage_for(municipal_unit: Any, county: Any = None) -> dict[str, Any]:
    """State which enrichment layers ParcelSignal ingests for this municipality."""

    haystack = f"{municipal_unit or ''} {county or ''}".upper()
    matched = next((key for key in _MUNICIPAL_COVERAGE if key in haystack), None)
    covered_keys = _MUNICIPAL_COVERAGE.get(matched, ())
    covered = [MUNICIPAL_LAYER_LABELS[key] for key in covered_keys]
    not_covered = [label for key, label in MUNICIPAL_LAYER_LABELS.items() if key not in covered_keys]

    notes: list[str] = []
    if "permits" not in covered_keys:
        notes.append(
            "Building permit coverage is not yet available for this municipality; "
            "a zero permit count reflects a coverage gap, not an absence of activity."
        )
    if not covered_keys:
        notes.append(
            "Only province-wide sources (PVSC assessments, sales, NSPRD boundaries, civic addresses) "
            "cover this parcel; municipal permit, tax, zoning, and planning coverage is not yet available here."
        )

    return {
        "municipality_match": matched,
        "province_wide": list(PROVINCE_WIDE_LAYERS),
        "municipal_covered": covered,
        "municipal_not_covered": not_covered,
        "notes": notes,
    }
