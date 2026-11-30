"""FastAPI application scaffold for ParcelSignal data services."""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import uuid
from collections import OrderedDict
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Iterable, Iterator, Literal
from urllib.parse import quote_plus, urlencode
from urllib.request import urlopen
from xml.sax.saxutils import escape

from fastapi import BackgroundTasks, Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator

from . import accounts
from . import map_usage
from . import account_email as account_mail
from . import assignments as assignment_store
from .billing import (
    BillingConfigurationError,
    billing_config_payload,
    create_beta_checkout_session,
    create_portal_session,
    load_billing_settings,
    verify_webhook,
)
from .comparables import SAMPLE_EVALUATION_RECORDS, evidence_export_root, generate_comparable_set_report, search_comparables, suggest_subjects
from .coverage import check_coverage, coverage_summary_payload, coverage_suggestions
from .development_permits import DEVELOPMENT_PERMIT_DATASETS, development_units_summary, search_development_permits
from .hrm_arcgis import HrmArcGISError, cap_preview_limit, fetch_hrm_permits_preview
from .mls_import import (
    MLS_LICENCE,
    delete_batch as delete_mls_batch,
    delete_comp as delete_mls_comp,
    import_comps as import_mls_comps,
    load_user_mls_comps,
    preview_csv as preview_mls_csv,
    set_match as set_mls_match,
)
from .planner import historical_backfill_windows, monthly_update_window
from . import db
from .property_links import search_clause as linked_property_search_clause
from .property_search import parse_identifier, property_search_clause
from .map_tiles import parcel_tile, parcel_overview
from .research import permit_events, permit_relationship, build_snapshot
from .research_exports import brief_pdf, appendix_pdf, brief_docx, comparable_packet
from .provenance import _human_source_url, coverage_for, dataset_freshness, dataset_source_urls, source_label
from .runtime import runtime_status as pg_runtime_status
from .sources import DISCLAIMER_TEXT, HRM_OPEN_DATA, source_attribution_payload
from .storage import IngestionStorage

async def _paid_workspace_access(
    authorization: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias="parcelsignal_session"),
) -> dict[str, Any]:
    """Research is a membership benefit; map endpoints remain public."""
    return await _current_subscriber(authorization, session_cookie)


app = FastAPI(title="ParcelSignal Data Engine", version="0.1.0")
# Map responses are multi-MB GeoJSON payloads that compress roughly 10x.
app.add_middleware(GZipMiddleware, minimum_size=1024)
_cors_origins = [o.strip() for o in os.environ.get("PARCELSIGNAL_CORS_ORIGINS", "http://127.0.0.1:5173").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)

# Public event ingestion is deliberately small and restricted to our site.
_usage_limits: OrderedDict[str, tuple[float, int]] = OrderedDict()
_usage_limit_lock = threading.Lock()


def _check_usage_request(request: Request, *, allow_automation: bool = False):
    if request.headers.get('origin') not in _cors_origins:
        raise HTTPException(status_code=403, detail='Site origin required')
    agent = request.headers.get('user-agent', '').lower()
    if not allow_automation and (not agent or re.search(r'bot|spider|crawler|headless|playwright|selenium|curl|python|wget', agent)):
        return False
    # Only a hash of the address is held in bounded memory, never persisted.
    address = request.headers.get('cf-connecting-ip') or (request.client.host if request.client else '')
    key = hashlib.sha256(address.encode()).hexdigest()
    now = time.monotonic()
    with _usage_limit_lock:
        started, count = _usage_limits.pop(key, (now, 0))
        if now - started >= 60:
            started, count = now, 0
        _usage_limits[key] = (started, count + 1)
        while len(_usage_limits) > 4096:
            _usage_limits.popitem(last=False)
        if count >= 120:
            raise HTTPException(status_code=429, detail='Try again later')
    return True


class CheckoutRequest(BaseModel):
    # Pay-what-you-want beta: the member picks their own monthly amount.
    amount_cents: int


class AuthRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=200)


class SignupRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=200)
    name: str = Field(default="", max_length=120)
    organization: str = Field(default="", max_length=120)


class EmailRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class TokenRequest(BaseModel):
    token: str = Field(min_length=1, max_length=200)


class ResetPasswordRequest(TokenRequest):
    password: str = Field(min_length=8, max_length=200)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=8, max_length=200)


class ProfileRequest(BaseModel):
    name: str = Field(max_length=120)
    organization: str = Field(default="", max_length=120)


class SavedSearchRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    filters: dict[str, object] = Field(default_factory=dict)
    search_type: Literal["property","permit","planning"] = "property"
    frequency: Literal["daily","weekly","monthly","manual"] = "weekly"
    alert: Literal["email","workspace only"] = "workspace only"
    changes: Literal["new_changed","new_only","changed_only"] = "new_changed"
    delivery_time: str = Field(default="09:00",pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    delivery_weekday: int = Field(default=4,ge=0,le=6)
    paused: bool = False

    @model_validator(mode="after")
    def typed_filters(self):
        if self.search_type != "property":
            from .project_search import ProjectFilters
            normalized=ProjectFilters.model_validate(dict(self.filters,kind="planning" if self.search_type=="planning" else "permit"))
            self.filters=normalized.model_dump(mode="json")
        return self


class ExportJobRequest(BaseModel):
    type: str = Field(default="properties_csv", max_length=80)
    source: str = Field(default="current workspace", max_length=120)
    filters: dict[str, object] = Field(default_factory=dict)

    @model_validator(mode="after")
    def permit_filters(self):
        if self.type.strip().lower()=="permits_csv":
            from .project_search import ProjectFilters
            self.filters=ProjectFilters.model_validate(self.filters).model_dump(mode="json")
        return self


class ComparableSearchRequest(BaseModel):
    location: str
    property_type: str
    acres: float | None = None
    space_sqft: float | None = None
    proposed_units: int | None = None
    municipality: str
    subject_mode: str | None = Field(default=None, max_length=40)
    radius_km: float | None = None
    suburban_exclude_communities: list[str] = Field(default_factory=list, max_length=50)
    limit: int = 10
    engine_mode: str | None = Field(default=None, max_length=20)
    sale_window_months: int | None = Field(default=None, ge=6, le=120)
    effective_date: date | None = None


class ComparableSetReportRequest(BaseModel):
    company_name: str = Field(min_length=1, max_length=120)
    prepared_for: str = Field(default="", max_length=120)
    prepared_by: str = Field(default="", max_length=120)
    design_cue: str = Field(default="conservative appraisal", max_length=120)
    design_preset: str | None = Field(default=None, max_length=80)
    custom_design_text: str | None = Field(default=None, max_length=500)
    selected_sections: list[str] = Field(default_factory=lambda: ["cover", "subject", "comparables", "notes", "verification"], max_length=8)
    notes: str | None = Field(default=None, max_length=1200)
    accent_color: str | None = Field(default=None, max_length=16)
    logo_data_url: str | None = Field(default=None, max_length=400_000)
    engine_mode: str | None = None
    subject: dict[str, object]
    comparables: list[dict[str, object]]


class PropertyResearchExportRequest(BaseModel):
    snapshot: dict[str, object]
    format: str = Field(pattern="^(pdf|docx|appendix|json|csv)$")
    assignment: dict[str, object] | None = None
    download_only: bool = False


class MlsPreviewRequest(BaseModel):
    csv_text: str = Field(min_length=1, max_length=2_000_000)


class MlsImportRequest(BaseModel):
    csv_text: str = Field(min_length=1, max_length=2_000_000)
    mapping: dict[str, str | None]


class MlsCompPatchRequest(BaseModel):
    # Empty PID clears the match; an AAN disambiguates accounts on one parcel.
    matched_pid: str | None = Field(default=None, max_length=40)
    matched_aan: str | None = Field(default=None, max_length=40)


TEST_ACCOUNT_EMAIL = ""
TEST_ACCOUNT_PASSWORD = ""
SESSION_COOKIE_NAME = "parcelsignal_session"
SESSION_TTL_HOURS = 30 * 24
SESSION_RENEWAL_HOURS = 7 * 24
from .permit_evidence import CROSS_SOURCE_DATASETS as PERMIT_CROSS_SOURCE_DATASETS
from .permit_evidence import normalized_record, cross_source_record, project_record, parcel_events, scoped_records, SEARCH_DATASET_GROUPS

PLANNING_CROSS_SOURCE_DATASETS = (
    "hrm_active_planning_apps",
    "hrm_planning_apps_geolocated",
    "hrm_subdivision_apps_geolocated",
)
ZONING_CROSS_SOURCE_DATASETS = (
    "annapolis_zoning",
    "cbrm_zoning",
    "hrm_zoning_boundaries",
    "kings_esa_overlay",
    "kings_urban_floodplain_overlay",
    "ns_land_use_planning_comprehensiveness",
)
HRM_PERMIT_LAYER_IDS = {"building": 0, "construction": 1, "engineering": 2, "landuse": 4}
HRM_ARCGIS_SERVICES_ROOT = "https://services2.arcgis.com/11XBiaBYA9Ep0yNJ/arcgis/rest/services"
HRM_PERMIT_ARCGIS_ROOT = f"{HRM_ARCGIS_SERVICES_ROOT}/PPLC_Permits_Geolocated/FeatureServer"
# Cross-source permit datasets map to the harvested ArcGIS service (see
# scripts/cross_source_harvest.py) plus the field holding the permit number,
# so source links resolve to the actual record instead of a catalogue search.
# hrm_building_permit publishes its application number in APNO.
PERMIT_DATASET_QUERY_TARGETS = {
    "hrm_halifax_water_permits": (f"{HRM_ARCGIS_SERVICES_ROOT}/PPLC_Issued_Halifax_Water_Permits/FeatureServer/0", "Permit_Number"),
    "west_hants_permits_2025": ("https://services6.arcgis.com/eFxoveHZtcZrTLyi/arcgis/rest/services/Final_2025_Permits_Points_/FeatureServer/0", "perm"),
    "hrm_issued_building_permits": (f"{HRM_ARCGIS_SERVICES_ROOT}/PPLC_Issued_Building_Permits/FeatureServer/0", "Permit_Number"),
    "hrm_issued_construction_permits": (f"{HRM_ARCGIS_SERVICES_ROOT}/PPLC_Issued_Construction_Permits/FeatureServer/0", "Permit_Number"),
    "hrm_issued_engineering_permits": (f"{HRM_ARCGIS_SERVICES_ROOT}/PPLC_Issued_Engineering_Permits/FeatureServer/0", "Permit_Number"),
    "hrm_issued_landuse_permits": (f"{HRM_ARCGIS_SERVICES_ROOT}/PPLC_Issued_Land_Use_Approval_Permits/FeatureServer/0", "Permit_Number"),
    "hrm_legacy_building_permits": (f"{HRM_ARCGIS_SERVICES_ROOT}/BuildingPermits/FeatureServer/0", "PERMIT_NUMBER"),
    "hrm_building_permit": (f"{HRM_ARCGIS_SERVICES_ROOT}/HRM_Building_Permit/FeatureServer/0", "APNO"),
    "cbrm_permits": ("https://gis2.cbrm.ns.ca/server/rest/services/Planning/Planning_Features/MapServer/7", "PermitNumber"),
}
NSPRD_PARCEL_POLYGON_QUERY_URL = "https://nsgiwa2.novascotia.ca/arcgis/rest/services/PLAN/PLAN_NSPRD_UT83/MapServer/0/query"
HRM_OPEN_DATA_SEARCH_URL = "https://catalogue-hrm.opendata.arcgis.com/search"
CBRM_OPEN_DATA_SEARCH_URL = "https://data-cbrm.opendata.arcgis.com/search"


def _current_schema(con: Any) -> str:
    return str(con.execute("SELECT current_schema()").fetchone()[0])


def _table_exists(con: Any, table_name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = %s",
        (table_name,),
    ).fetchone()
    return row is not None


def _dataset_has_rows(con: Any, dataset_id: str) -> bool:
    if not _table_exists(con, "cross_source_records"):
        return False
    return con.execute(
        "SELECT 1 FROM cross_source_records WHERE dataset_id = %s LIMIT 1", (dataset_id,)
    ).fetchone() is not None


# The Postgres schema is static within a schema, so this is a process-lifetime
# cache keyed on current_schema() — the per-test schema (test_<uuid>) is unique
# and seeded before its first read, so each test gets a correct, isolated view.
_schema_cache: dict[str, dict[str, set[str]]] = {}


def _db_schema(con: Any) -> dict[str, set[str]]:
    """Table -> column set for the active schema, cached for the process lifetime."""

    schema_name = _current_schema(con)
    cached = _schema_cache.get(schema_name)
    if cached is not None:
        return cached
    schema: dict[str, set[str]] = {}
    rows = con.execute(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema()"
    ).fetchall()
    for row in rows:
        table = str(row[0])
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
            continue
        schema.setdefault(table, set()).add(str(row[1]))
    _schema_cache[schema_name] = schema
    return schema


def _table_columns(con: Any, table_name: str) -> set[str]:
    rows = con.execute(
        "SELECT column_name AS name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s",
        (table_name,),
    ).fetchall()
    return {str(row["name"]) for row in rows}


def _num(expr: str) -> str:
    """Guarded tolerant numeric (::numeric) from a possibly-dirty text expr.

    Strip formatting, then cast ONLY when what remains is a well-formed number;
    otherwise fall back to 0. Stripping alone leaves stray signs/extra dots
    (e.g. "2-", "1.2-1.5", "1.2.3") that still abort a ::numeric cast, so one
    dirty free-text row would 500 the whole statement.
    """
    cleaned = f"regexp_replace(({expr})::text, '[^0-9.-]', '', 'g')"
    return f"(CASE WHEN {cleaned} ~ '^-?[0-9]*\\.?[0-9]+$' THEN {cleaned}::numeric ELSE 0 END)"


def _clean_num(expr: str) -> str:
    """Guarded ::numeric cast for pipeline-cleaned columns (hot paths only).

    property_intelligence is rebuilt by pg_sync from the curated staging DB, so
    its numeric text columns hold plain numbers or ''. A single regex guard (no
    regexp_replace) keeps one dirty row from aborting the statement while
    staying cheap enough for per-row evaluation over the whole table — and, for
    lat/lon, structurally matching idx_pi_lat_lon_num so range predicates can
    use the index. Formatted values like '$1,234' fall to 0 here; use _num for
    free-text sources.
    """
    return f"(CASE WHEN ({expr}) ~ '^-?[0-9]*\\.?[0-9]+$' THEN ({expr})::numeric ELSE 0 END)"


def _numeric_sql(columns: set[str], *names: str, default: str = "0") -> str:
    parts = [f"NULLIF({name}, '')" for name in names if name in columns]
    return f"COALESCE({', '.join(parts)}, '{default}')" if parts else default


def _text_like_clause(columns: set[str], names: tuple[str, ...]) -> str | None:
    parts = [f"COALESCE({name}, '') ILIKE %s" for name in names if name in columns]
    return f"({' OR '.join(parts)})" if parts else None


def _property_intelligence_count() -> int:
    if not db.database_ready():
        return 0
    with db.connection() as con:
        if not _table_exists(con, "property_intelligence"):
            return 0
        return int(con.execute("SELECT COUNT(*) FROM property_intelligence").fetchone()[0])


def _report_dir() -> Path:
    configured = os.environ.get("PARCELSIGNAL_REPORT_DIR")
    return Path(configured) if configured else Path(__file__).resolve().parents[1] / "data" / "reports"


def _sort_expression(columns: set[str], sort: str | None) -> str | None:
    key = str(sort or "").strip().lower()
    if key == "assessed" and {"assessed_value", "taxable_assessed_value"} & columns:
        return _num(_numeric_sql(columns, 'assessed_value', 'taxable_assessed_value'))
    if key == "latest_sale_date" and "latest_sale_date" in columns:
        return "NULLIF(latest_sale_date, '')"
    if key == "latest_sale_price" and "latest_sale_price" in columns:
        return _num(_numeric_sql(columns, 'latest_sale_price'))
    if key == "permit_count" and {"permit_count", "hrm_permit_count", "cbrm_permit_count"} & columns:
        return f"({_num(_numeric_sql(columns, 'permit_count', 'hrm_permit_count', 'cbrm_permit_count'))})::bigint"
    if key == "year_built" and {"residential_year_built", "commercial_year_built"} & columns:
        return f"({_num(_numeric_sql(columns, 'residential_year_built', 'commercial_year_built'))})::bigint"
    return None


def _property_intelligence_records(
    *,
    q: str | None,
    municipality: str | None,
    property_class: str | None,
    min_assessed: int,
    max_assessed: int | None,
    min_permits: int,
    min_units: int,
    geocoded_only: bool,
    offset: int,
    limit: int,
    sort: str | None = None,
    sort_dir: str | None = None,
) -> dict[str, object]:
    capped_limit = max(1, min(int(limit or 50), 200))
    safe_offset = max(0, int(offset or 0))
    if not db.database_ready():
        return {"count": 0, "total_matches": 0, "offset": safe_offset, "limit": capped_limit, "results": [], "source": {"mode": "sample", "note": "Property data is temporarily unavailable. Please try again shortly."}}

    with db.connection() as con:
        if not _table_exists(con, "property_intelligence"):
            return {"count": 0, "total_matches": 0, "offset": safe_offset, "limit": capped_limit, "results": [], "source": {"mode": "sample", "note": "property_intelligence table is not available."}}
        columns = _table_columns(con, "property_intelligence")
        params: list[Any] = []
        where_parts: list[str] = []
        if q and q.strip():
            clause, search_params = linked_property_search_clause(con, q, columns)
            where_parts.append(clause)
            params.extend(search_params)
        if municipality and municipality.strip() and municipality != "all":
            like = f"%{municipality.strip()}%"
            clause = _text_like_clause(columns, ("municipal_unit", "community", "county"))
            if clause:
                where_parts.append(clause)
                params.extend([like] * clause.count("%s"))
        if property_class and property_class.strip() and property_class != "all" and "inferred_property_class" in columns:
            where_parts.append("COALESCE(inferred_property_class, '') = %s")
            params.append(property_class.strip())
        assessed_expr = _numeric_sql(columns, "assessed_value", "taxable_assessed_value", "hrm_parcel_assessment")
        permit_expr = _numeric_sql(columns, "permit_count", "hrm_permit_count", "cbrm_permit_count")
        permit_value_expr = _numeric_sql(columns, "permit_value_sum")
        units_expr = _numeric_sql(columns, "residential_living_units", "commercial_living_units")
        if min_assessed > 0:
            where_parts.append(f"{_num(assessed_expr)} >= %s")
            params.append(min_assessed)
        if max_assessed is not None and max_assessed > 0:
            where_parts.append(f"{_num(assessed_expr)} <= %s")
            params.append(max_assessed)
        if min_permits > 0:
            where_parts.append(f"({_num(permit_expr)})::bigint >= %s")
            params.append(min_permits)
        if min_units > 0:
            where_parts.append(f"({_num(units_expr)})::bigint >= %s")
            params.append(min_units)
        if geocoded_only:
            if "lat" in columns and "lon" in columns:
                where_parts.extend(["NULLIF(lat, '') IS NOT NULL", "NULLIF(lon, '') IS NOT NULL"])
            else:
                where_parts.append("0 = 1")
        where = "WHERE " + " AND ".join(where_parts) if where_parts else ""
        total_matches = int(con.execute(f"SELECT COUNT(*) FROM property_intelligence {where}", params).fetchone()[0])
        default_order = (
            f"({_num(permit_expr)})::bigint DESC, "
            f"{_num(permit_value_expr)} DESC, "
            f"{_num(assessed_expr)} DESC"
        )
        sort_expr = _sort_expression(columns, sort)
        direction = "ASC" if str(sort_dir or "").strip().lower() == "asc" else "DESC"
        order_by = f"{sort_expr} {direction} NULLS LAST, {default_order}" if sort_expr else default_order
        rows = con.execute(
            f"""
            SELECT *
            FROM property_intelligence
            {where}
            ORDER BY {order_by}
            LIMIT %s OFFSET %s
            """,
            [*params, capped_limit, safe_offset],
        ).fetchall()

    results = [_property_row_to_api(dict(row)) for row in rows]
    return {
        "count": len(results),
        "total_matches": total_matches,
        "offset": safe_offset,
        "limit": capped_limit,
        "filters": {
            "q": q,
            "municipality": municipality,
            "property_class": property_class,
            "min_assessed": min_assessed,
            "max_assessed": max_assessed,
            "min_permits": min_permits,
            "min_units": min_units,
            "geocoded_only": geocoded_only,
            "sort": sort,
            "dir": sort_dir,
        },
        "results": results,
        "source": {
            "mode": "postgres",
            "note": "Verify property details against official source records before reliance.",
        },
    }


def _first_value(attrs: dict[str, Any], *names: str) -> Any:
    for name in names:
        if attrs.get(name) not in (None, ""):
            return attrs[name]
    return None


def _column_expr(columns: set[str], column: str, fallback: str = "''") -> str:
    return column if column in columns else fallback


def _select_expr(columns: set[str], column: str, fallback: str = "''") -> str:
    return f"{column} AS {column}" if column in columns else f"{fallback} AS {column}"


def _commercial_activity(*, q: str | None, min_permits: int, limit: int) -> dict[str, object]:
    capped_limit = max(1, min(int(limit or 50), 200))
    min_permits = max(0, int(min_permits or 0))
    if not db.database_ready():
        return {"count": 0, "total_matches": 0, "summary": {"permit_count": 0, "permit_value": 0, "property_count": 0}, "results": [], "source": {"mode": "sample", "note": "Property data is temporarily unavailable. Please try again shortly."}}

    with db.connection() as con:
        if not _table_exists(con, "property_intelligence"):
            return {"count": 0, "total_matches": 0, "summary": {"permit_count": 0, "permit_value": 0, "property_count": 0}, "results": [], "source": {"mode": "sample", "note": "property_intelligence table is not available."}}
        columns = _table_columns(con, "property_intelligence")
        permit_count_expr = f"({_num(_column_expr(columns, 'permit_count', '0'))})::bigint"
        permit_value_expr = _num(_column_expr(columns, 'permit_value_sum', '0'))
        class_expr = f"COALESCE({_column_expr(columns, 'inferred_property_class')}, '')"
        commercial_sqft_expr = _num(_column_expr(columns, 'commercial_total_sqft', '0'))
        commercial_units_expr = f"({_num(_column_expr(columns, 'commercial_living_units', '0'))})::bigint"
        latest_permit_expr = _column_expr(columns, "latest_permit_date")

        where_parts = [
            f"({class_expr} ILIKE '%%Commercial%%' OR {commercial_sqft_expr} > 0 OR {commercial_units_expr} > 0)",
            f"{permit_count_expr} >= %s",
        ]
        params: list[Any] = [min_permits]
        if q and q.strip():
            like = f"%{q.strip()}%"
            where_parts.append("(COALESCE(civic_address, '') ILIKE %s OR COALESCE(pid, '') ILIKE %s OR COALESCE(community, '') ILIKE %s OR COALESCE(municipal_unit, '') ILIKE %s)")
            params.extend([like, like, like, like])
        where = "WHERE " + " AND ".join(where_parts)

        total_matches = int(con.execute(f"SELECT COUNT(*) FROM property_intelligence {where}", params).fetchone()[0])
        stat_row = con.execute(
            f"""
            SELECT
                COUNT(*) AS property_count,
                SUM({permit_count_expr}) AS permit_count,
                SUM({permit_value_expr}) AS permit_value,
                MAX({latest_permit_expr}) AS latest_activity
            FROM property_intelligence
            {where}
            """,
            params,
        ).fetchone()
        rows = con.execute(
            f"""
            SELECT {_select_expr(columns, 'aan')}, {_select_expr(columns, 'pid')}, {_select_expr(columns, 'civic_address')},
                   {_select_expr(columns, 'community')}, {_select_expr(columns, 'municipal_unit')}, {_select_expr(columns, 'county')},
                   {_select_expr(columns, 'assessed_value')}, {_select_expr(columns, 'taxable_assessed_value')},
                   {_select_expr(columns, 'land_acres')}, {_select_expr(columns, 'land_square_feet')},
                   {_select_expr(columns, 'residential_living_units')}, {_select_expr(columns, 'residential_year_built')},
                   {_select_expr(columns, 'residential_sqft')}, {_select_expr(columns, 'commercial_year_built')},
                   {_select_expr(columns, 'commercial_total_sqft')}, {_select_expr(columns, 'commercial_living_units')},
                   {_select_expr(columns, 'permit_count')},
                   {_column_expr(columns, 'permit_value_sum')} AS permit_value_sum,
                   {_select_expr(columns, 'latest_permit_date')}, {_select_expr(columns, 'inferred_property_class')},
                   {_select_expr(columns, 'lat')}, {_select_expr(columns, 'lon')}, {_select_expr(columns, 'enrichment_sources', "'property_intelligence'")}
            FROM property_intelligence
            {where}
            ORDER BY {permit_count_expr} DESC, {permit_value_expr} DESC, GREATEST(COALESCE({latest_permit_expr}, ''), '') DESC
            LIMIT %s
            """,
            [*params, capped_limit],
        ).fetchall()

    results = []
    for row in rows:
        item = _property_row_to_api(dict(row))
        item["permitValue"] = _int_value(row["permit_value_sum"]) or 0
        item["latestActivity"] = row["latest_permit_date"] or None
        item["commercialSqft"] = _int_value(row["commercial_total_sqft"]) or 0
        results.append(item)

    return {
        "count": len(results),
        "total_matches": total_matches,
        "filters": {"q": q, "min_permits": min_permits, "limit": capped_limit},
        "summary": {
            "property_count": int(stat_row["property_count"] or 0) if stat_row else 0,
            "permit_count": int(stat_row["permit_count"] or 0) if stat_row else 0,
            "permit_value": int(stat_row["permit_value"] or 0) if stat_row else 0,
            "latest_activity": stat_row["latest_activity"] if stat_row else None,
        },
        "results": results,
        "source": {
            "mode": "postgres",
            "note": "Commercial activity is read from property_intelligence commercial rows with permit count, permit value, and latest activity fields where available.",
            "disclaimer": DISCLAIMER_TEXT,
        },
    }




def _address_from_attrs(attrs: dict[str, Any]) -> str:
    civic_address = _first_value(attrs, "CivicAddress", "civic_address", "FULL_CIVIC")
    if civic_address:
        return str(civic_address).strip()
    civic = _first_value(attrs, "Civic_Number", "civic_number", "Civic#")
    street = _first_value(attrs, "Street_Name", "street_name", "Street")
    return " ".join(str(part) for part in (civic, street) if part).strip()


def _permit_search_like_terms(*, pid: str, address: str) -> list[str]:
    terms: list[str] = []
    if pid:
        terms.append(f"%{pid}%")
    address_tokens = re.findall(r"[A-Za-z0-9]+", address or "")
    # Address-only permit matching is intentionally conservative: require a civic number
    # plus a street token so generic street names do not pull unrelated permits.
    if len(address_tokens) >= 2 and address_tokens[0].isdigit():
        terms.append("%" + "%".join(address_tokens[:4]) + "%")
    return terms


def _permit_date_value(value: Any) -> Any:
    if value in (None, ""):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return value
    if numeric > 10_000_000_000:  # ArcGIS epoch milliseconds.
        return datetime.fromtimestamp(numeric / 1000, tz=UTC).date().isoformat()
    return value


def _assessment_payload(row: dict[str, Any]) -> dict[str, object]:
    return {
        "assessed_value": _int_value(row.get("assessed_value")) or _int_value(row.get("taxable_assessed_value")),
        "taxable_assessed_value": _int_value(row.get("taxable_assessed_value")),
        "tax_year": row.get("pvsc_tax_year") or row.get("latest_tax_year") or row.get("commercial_tax_year"),
        "land_acres": _float_value(row.get("land_acres")),
        "land_square_feet": _int_value(row.get("land_square_feet")),
        "residential_living_units": _int_value(row.get("residential_living_units")),
        "commercial_living_units": _int_value(row.get("commercial_living_units")),
        "residential_sqft": _int_value(row.get("residential_sqft")),
        "commercial_total_sqft": _int_value(row.get("commercial_total_sqft")),
        "property_class": row.get("inferred_property_class"),
    }


# AIC guidance treats the land registry as the preferred sale-verification
# source; PVSC open-data sales are a registry echo, not a verified record.
PROPERTY_ONLINE_URL = "https://propertyonline.novascotia.ca/"
SALE_VERIFICATION_STATUS = "pvsc_registry_echo"
SALE_VERIFICATION_NOTE = (
    "PVSC open-data sale record (registry echo) — not independently verified. "
    "Verify instrument, parties, and conditions in NS Property Online (subscription) using the parcel PID before reliance."
)


def _sale_verification_payload(pid: Any) -> dict[str, object]:
    return {
        "status": SALE_VERIFICATION_STATUS,
        "note": SALE_VERIFICATION_NOTE,
        "registry_url": PROPERTY_ONLINE_URL,
        "registry_lookup_pid": str(pid or "").strip() or None,
    }


def _sales_payload(row: dict[str, Any]) -> dict[str, object]:
    return {
        "verification": _sale_verification_payload(row.get("pid")),
        "sales_count": _int_value(row.get("sales_count")),
        "latest_sale_date": row.get("latest_sale_date"),
        "latest_sale_price": _int_value(row.get("latest_sale_price")),
        "max_sale_price": _int_value(row.get("max_sale_price")),
        "latest_sale_validity": _validity_flags(row.get("latest_sale_validity")),
    }


def _pvsc_dataset_id(con: Any, base: str) -> str | None:
    if not _table_exists(con, "cross_source_datasets"):
        return None
    for suffix in ("_all_ns", "_hrm"):
        dataset_id = f"{base}{suffix}"
        if con.execute("SELECT 1 FROM cross_source_datasets WHERE dataset_id = %s LIMIT 1", (dataset_id,)).fetchone():
            return dataset_id
    return None


def _pvsc_history_rows(con: Any, dataset_base: str, aan: str) -> list[dict[str, Any]]:
    aan = str(aan or "").strip()
    if not aan or not _table_exists(con, "cross_source_records"):
        return []
    dataset_id = _pvsc_dataset_id(con, dataset_base)
    if not dataset_id:
        return []
    rows = con.execute(
        # record_key is '<aan>:<suffix>'; ';' is the next codepoint after ':' so this is an index range scan
        "SELECT attributes_json FROM cross_source_records WHERE dataset_id = %s AND record_key >= %s AND record_key < %s",
        (dataset_id, f"{aan}:", f"{aan};"),
    ).fetchall()
    return [_json_attrs(row[0]) for row in rows]


def _assessment_history(con: Any, aan: str) -> list[dict[str, object]]:
    history = []
    for attrs in _pvsc_history_rows(con, "pvsc_assessed_value_history", aan):
        year = _int_value(attrs.get("tax_year"))
        if year is None:
            continue
        history.append({
            "tax_year": year,
            "assessed_value": _int_value(attrs.get("assessed_value")),
            "taxable_assessed_value": _int_value(attrs.get("taxable_assessed_value")),
        })
    history.sort(key=lambda item: item["tax_year"], reverse=True)
    return history[:15]


def _sales_history(con: Any, aan: str) -> list[dict[str, object]]:
    history = []
    for attrs in _pvsc_history_rows(con, "pvsc_parcel_sales_history", aan):
        price = _int_value(attrs.get("sale_price"))
        sale_date = str(attrs.get("sale_date") or "")[:10] or None
        if price is None and sale_date is None:
            continue
        history.append({"sale_date": sale_date, "sale_price": price})
    history.sort(key=lambda item: item["sale_date"] or "", reverse=True)
    return history[:20]


def _property_sales_records(
    con: Any,
    schema: dict[str, set[str]],
    aan: str,
    *,
    limit: int,
    offset: int = 0,
) -> tuple[int, list[dict[str, object]]]:
    aan = str(aan or "").strip()
    columns = schema.get("property_sales", set())
    if not aan or "aan" not in columns:
        return 0, []
    select = ", ".join(
        _select_expr(columns, name, "NULL")
        for name in ("sale_date", "sale_price", "parcels_in_sale", "assessed_at_sale", "sale_to_assessed_ratio", "validity_flags", "source_record_id", "source_dataset", "transaction_id")
    )
    total = int(con.execute("SELECT COUNT(*) FROM property_sales WHERE aan = %s", (aan,)).fetchone()[0])
    rows = con.execute(
        f"""
        SELECT {select}
        FROM property_sales
        WHERE aan = %s
        ORDER BY COALESCE({_column_expr(columns, 'sale_date')}, '') DESC
        LIMIT %s OFFSET %s
        """,
        (aan, limit, offset),
    ).fetchall()
    results = [
        {
            "saleDate": str(row["sale_date"] or "")[:10] or None,
            "salePrice": _int_value(row["sale_price"]),
            "parcelsInSale": _int_value(row["parcels_in_sale"]),
            "assessedAtSale": _int_value(row["assessed_at_sale"]),
            "ratio": _float_value(row["sale_to_assessed_ratio"]),
            "validityFlags": _validity_flags(row["validity_flags"]),
            "verificationStatus": SALE_VERIFICATION_STATUS,
            "sourceRecordId": row["source_record_id"],
            "sourceDataset": row["source_dataset"],
            "transactionId": row["transaction_id"],
        }
        for row in rows
    ]
    return total, results


def _property_dwellings(con: Any, schema: dict[str, set[str]], aan: str) -> list[dict[str, object]]:
    aan = str(aan or "").strip()
    columns = schema.get("property_dwellings", set())
    if not aan or "aan" not in columns:
        return []
    select = ", ".join(
        _select_expr(columns, name, "NULL")
        for name in ("dwelling_index", "living_units", "year_built", "sqft", "style", "bedrooms", "bathrooms", "construction_grade", "garage", "finished_basement", "under_construction", "source_record_id", "source_dataset", "building_id")
    )
    rows = con.execute(
        f"""
        SELECT {select}
        FROM property_dwellings
        WHERE aan = %s
        ORDER BY ({_num(_column_expr(columns, 'dwelling_index', '0'))})::bigint
        LIMIT 50
        """,
        (aan,),
    ).fetchall()
    return [
        {
            "dwellingIndex": _int_value(row["dwelling_index"]),
            "livingUnits": _int_value(row["living_units"]),
            "yearBuilt": _int_value(row["year_built"]),
            "sqft": _int_value(row["sqft"]),
            "style": str(row["style"] or "").strip() or None,
            "bedrooms": _int_value(row["bedrooms"]),
            "bathrooms": _float_value(row["bathrooms"]),
            "constructionGrade": str(row["construction_grade"] or "").strip() or None,
            "garage": str(row["garage"] or "").strip() or None,
            "finishedBasement": str(row["finished_basement"] or "").strip() or None,
            "underConstruction": str(row["under_construction"] or "").strip() or None,
            "source_record_id": row["source_record_id"],
            "source_dataset": row["source_dataset"],
            "building_id": row["building_id"],
        }
        for row in rows
    ]


def _planning_records_from_table(con: Any, schema: dict[str, set[str]], pid: str) -> list[dict[str, object]]:
    pid = str(pid or "").strip()
    columns = schema.get("property_planning_apps", set())
    if not pid or "pid" not in columns:
        return []
    select = ", ".join(
        _select_expr(columns, name, "NULL")
        for name in ("pid", "aan", "app_num", "app_type", "status", "description", "submit_date", "approve_date", "weburl", "source_dataset")
    )
    rows = con.execute(
        f"""
        SELECT {select}
        FROM property_planning_apps
        WHERE pid = %s
        ORDER BY COALESCE({_column_expr(columns, 'submit_date')}, '') DESC,
                 COALESCE({_column_expr(columns, 'approve_date')}, '') DESC
        LIMIT 20
        """,
        (pid,),
    ).fetchall()
    records: list[dict[str, object]] = []
    for index, row in enumerate(rows):
        app_num = str(row["app_num"] or "").strip() or None
        app_type = str(row["app_type"] or "").strip() or None
        description = _repair_mojibake(str(row["description"] or "").strip()) or None
        records.append({
            "id": app_num or f"{pid}:{index}",
            "dataset": row["source_dataset"],
            "case_number": app_num or f"{pid}:{index}",
            "project_name": description or app_type,
            "description": description if description != app_type else None,
            "app_type": app_type,
            "status": row["status"],
            "pid": row["pid"],
            "location": None,
            "zone": None,
            "plan_name": None,
            "current_land_use": None,
            "proposed_land_use": None,
            "opened_date": _permit_date_value(row["submit_date"]),
            "approved_date": _permit_date_value(row["approve_date"]),
            "url": row["weburl"],
            "updated_at": row["submit_date"] or row["approve_date"],
        })
    return records


# Reference-layer caches are keyed on current_schema() and refreshed on a short
# TTL: per-test schemas stay isolated (unique name, seeded before first read) and
# production picks up a re-harvest within the TTL.
_REFERENCE_CACHE_TTL_SECONDS = 60.0
_heritage_points_cache: dict[str, tuple[float, tuple[list[tuple[float, float, str]], int]]] = {}


def _heritage_points(con: Any) -> tuple[list[tuple[float, float, str]], int]:
    """(points, register_row_count) for provincial heritage proximity screening.

    Prefer coordinates published in the current provincial register. The
    older derived geocodes are a fallback when register geometry is unavailable.
    The register row count lets the screening note disclose partial coverage.
    """

    schema = _current_schema(con)
    now = time.monotonic()
    cached = _heritage_points_cache.get(schema)
    if cached and (now - cached[0]) < _REFERENCE_CACHE_TTL_SECONDS:
        return cached[1]
    points: list[tuple[float, float, str]] = []
    register_total = 0
    if _table_exists(con, "cross_source_records"):
        row = con.execute(
            "SELECT COUNT(*) FROM cross_source_records WHERE dataset_id = 'ns_provincial_heritage_properties'"
        ).fetchone()
        register_total = int(row[0] or 0) if row else 0
        for dataset_id in ("ns_provincial_heritage_properties", "ns_provincial_heritage_properties_geocoded"):
            rows = con.execute(
                "SELECT attributes_json, geometry_json FROM cross_source_records WHERE dataset_id = %s",
                (dataset_id,),
            ).fetchall()
            for row in rows:
                geometry = _json_attrs(row[1])
                coordinates = geometry.get("coordinates")
                if not (isinstance(coordinates, list) and len(coordinates) >= 2):
                    continue
                try:
                    lon, lat = float(coordinates[0]), float(coordinates[1])
                except (TypeError, ValueError):
                    continue
                attrs = _json_attrs(row[0])
                name = str(attrs.get("property") or attrs.get("name") or "Provincial heritage property").strip()
                points.append((lat, lon, name))
            if points:
                break
    _heritage_points_cache[schema] = (now, (points, register_total))
    return points, register_total


_violation_points_cache: dict[str, tuple[float, list[tuple[float, float, dict[str, Any]]]]] = {}


def _violation_points(con: Any) -> list[tuple[float, float, dict[str, Any]]]:
    """HRM residential standards enforcement records, geocoded points."""
    schema = _current_schema(con)
    now = time.monotonic()
    cached = _violation_points_cache.get(schema)
    if cached and (now - cached[0]) < _REFERENCE_CACHE_TTL_SECONDS:
        return cached[1]
    points: list[tuple[float, float, dict[str, Any]]] = []
    if _table_exists(con, "cross_source_records"):
        rows = con.execute(
            "SELECT attributes_json, geometry_json FROM cross_source_records "
            "WHERE dataset_id = 'hrm_residential_standards_violations' AND geometry_json IS NOT NULL"
        ).fetchall()
        for row in rows:
            geometry = _json_attrs(row[1])
            try:
                lon, lat = float(geometry.get("x")), float(geometry.get("y"))
            except (TypeError, ValueError):
                continue
            points.append((lat, lon, _json_attrs(row[0])))
    _violation_points_cache[schema] = (now, points)
    return points


_rental_registry_cache: dict[str, tuple[float, dict[str, list[dict[str, Any]]]]] = {}


def _rental_registry_by_pid(con: Any) -> dict[str, list[dict[str, Any]]]:
    """HRM residential rental registry keyed by normalized (zero-padded) PID."""
    schema = _current_schema(con)
    now = time.monotonic()
    cached = _rental_registry_cache.get(schema)
    if cached and (now - cached[0]) < _REFERENCE_CACHE_TTL_SECONDS:
        return cached[1]
    mapping: dict[str, list[dict[str, Any]]] = {}
    if _table_exists(con, "cross_source_records"):
        rows = con.execute(
            "SELECT attributes_json FROM cross_source_records WHERE dataset_id = 'hrm_residential_rental_registry'"
        ).fetchall()
        for row in rows:
            attrs = _json_attrs(row[0])
            pid = re.sub(r"\D", "", str(attrs.get("PID") or ""))
            if not pid:
                continue
            mapping.setdefault(pid.zfill(8), []).append({
                "registration_number": str(attrs.get("REGISTRATION_NUMBER") or "").strip() or None,
                "address": str(attrs.get("ADDRESS") or "").strip() or None,
                "rental_unit_type": str(attrs.get("RENTAL_UNIT_TYPE") or "").strip() or None,
                "building_type": str(attrs.get("BUILDING_TYPE") or "").strip() or None,
                "registered_units": _int_value(attrs.get("REGISTERED_UNITS")),
                "number_of_floors": _int_value(attrs.get("NUMBER_OF_FLOORS")),
                "shared_facilities": str(attrs.get("SHARED_FACILITIES") or "").strip() or None,
                "registered": str(attrs.get("REGISTERED") or "").strip().upper() == "Y",
                "date_registration_issued": _permit_date_value(attrs.get("DATE_REGISTRATION_ISSUED")),
            })
    _rental_registry_cache[schema] = (now, mapping)
    return mapping


def _rental_registry_payload(con: Any, row: dict[str, Any]) -> dict[str, object]:
    municipal_text = f"{row.get('municipal_unit') or ''} {row.get('county') or ''}".upper()
    source_url = dataset_source_urls().get("hrm_residential_rental_registry")
    if "HALIFAX" not in municipal_text:
        return {
            "covered": False,
            "registrations": [],
            "note": "The residential rental registry covers Halifax Regional Municipality only; this parcel is outside that municipality.",
            "source_url": source_url,
        }
    pid = re.sub(r"\D", "", str(row.get("pid") or ""))
    registrations = _rental_registry_by_pid(con).get(pid.zfill(8), []) if pid else []
    units = [r["registered_units"] for r in registrations if r["registered_units"] is not None]
    return {
        "covered": True,
        "registrations": registrations,
        "total_registered_units": sum(units) if units else None,
        "note": (
            "Matched by PID against HRM's residential rental registry. Registration is self-reported by operators; verify against HRM records before reliance."
            if registrations
            else "No rental registrations are recorded against this PID in HRM's residential rental registry."
        ),
        "source_url": source_url,
    }


# Official legend from the layer's ArcGIS coded-value domains (Regional Plan
# Generalized Future Land Use, field DESIG / DESIG_TYPE). Every designation in
# the harvested data resolves through these.
GFLUM_DESIGNATION_LABELS = {
    "OS": "Open Space and Natural Resource",
    "UR": "Urban Reserve",
    "RC": "Rural Commuter",
    "IP": "Business / Industrial Park",
    "AG": "Agricultural",
    "US": "Urban Settlement",
    "RR": "Rural Resource",
    "HH": "Halifax Harbour",
}
GFLUM_DESIGNATION_TYPE_LABELS = {
    "PD": "Primary designation",
    "SD": "Sub-designation",
}


# Planning-context polygon layers keep their source attributes so the parcel
# panel can report what applies (plan area name, designation, height limit),
# not just hit/no-hit.
PLANNING_CONTEXT_LAYERS = (
    "hrm_community_plan_areas",
    "hrm_regional_plan_future_landuse",
    "hrm_maximum_building_heights",
)
_planning_context_cache: dict[str, tuple[float, dict[str, list[tuple[tuple[float, float, float, float], list[list[tuple[float, float]]], dict[str, Any]]]]]] = {}
_government_owned_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}


def _planning_context_polygons(con: Any) -> dict[str, list[tuple[tuple[float, float, float, float], list[list[tuple[float, float]]], dict[str, Any]]]]:
    schema = _current_schema(con)
    now = time.monotonic()
    cached = _planning_context_cache.get(schema)
    if cached and (now - cached[0]) < _REFERENCE_CACHE_TTL_SECONDS:
        return cached[1]
    layers: dict[str, list[tuple[tuple[float, float, float, float], list[list[tuple[float, float]]], dict[str, Any]]]] = {}
    if _table_exists(con, "cross_source_records"):
        for dataset_id in PLANNING_CONTEXT_LAYERS:
            polygons: list[tuple[tuple[float, float, float, float], list[list[tuple[float, float]]], dict[str, Any]]] = []
            for row in con.execute(
                "SELECT attributes_json, geometry_json FROM cross_source_records WHERE dataset_id = %s AND geometry_json IS NOT NULL",
                (dataset_id,),
            ).fetchall():
                rings = _geometry_polygon_rings(_json_attrs(row[1]))
                if not rings:
                    continue
                lons = [lon for ring in rings for lon, _lat in ring]
                lats = [lat for ring in rings for _lon, lat in ring]
                polygons.append(((min(lons), min(lats), max(lons), max(lats)), rings, _json_attrs(row[0])))
            if polygons:
                layers[dataset_id] = polygons
    _planning_context_cache[schema] = (now, layers)
    return layers


def _government_owned_by_pid(con: Any) -> dict[str, dict[str, Any]]:
    schema = _current_schema(con)
    now = time.monotonic()
    cached = _government_owned_cache.get(schema)
    if cached and (now - cached[0]) < _REFERENCE_CACHE_TTL_SECONDS:
        return cached[1]
    mapping: dict[str, dict[str, Any]] = {}
    if _table_exists(con, "cross_source_records"):
        for row in con.execute(
            "SELECT attributes_json FROM cross_source_records WHERE dataset_id = 'hrm_government_owned_properties'"
        ).fetchall():
            attrs = _json_attrs(row[0])
            pid = re.sub(r"\D", "", str(attrs.get("PID") or ""))
            if not pid:
                continue
            mapping[pid.zfill(8)] = {
                "owner": str(attrs.get("OWNER1") or "").strip() or None,
                "ownership_type": str(attrs.get("TYPE") or "").strip() or None,
            }
    _government_owned_cache[schema] = (now, mapping)
    return mapping


def _first_polygon_hit(
    polygons: list[tuple[tuple[float, float, float, float], list[list[tuple[float, float]]], dict[str, Any]]],
    lon: float,
    lat: float,
) -> dict[str, Any] | None:
    for bounds, rings, attrs in polygons:
        if bounds[0] <= lon <= bounds[2] and bounds[1] <= lat <= bounds[3] and _point_in_rings(lon, lat, rings):
            return attrs
    return None


def _planning_context_payload(con: Any, row: dict[str, Any]) -> dict[str, object]:
    municipal_text = f"{row.get('municipal_unit') or ''} {row.get('county') or ''}".upper()
    if "HALIFAX" not in municipal_text:
        return {
            "covered": False,
            "note": "Plan-area, future land use, and height-precinct layers currently cover Halifax Regional Municipality only.",
        }
    lat_value = _float_value(row.get("lat"))
    lon_value = _float_value(row.get("lon"))
    payload: dict[str, object] = {"covered": True}
    pid = re.sub(r"\D", "", str(row.get("pid") or ""))
    if pid:
        government = _government_owned_by_pid(con).get(pid.zfill(8))
        if government:
            payload["government_owned"] = government
    if lat_value is None or lon_value is None:
        payload["note"] = "This parcel has no coordinates, so plan-area, land use, and height overlays could not be checked."
        return payload
    layers = _planning_context_polygons(con)
    plan_attrs = _first_polygon_hit(layers.get("hrm_community_plan_areas", []), lon_value, lat_value)
    if plan_attrs:
        payload["community_plan"] = str(plan_attrs.get("PLAN_NAME") or "").strip() or None
    landuse_attrs = _first_polygon_hit(layers.get("hrm_regional_plan_future_landuse", []), lon_value, lat_value)
    if landuse_attrs:
        designation = str(landuse_attrs.get("DESIG") or "").strip() or None
        designation_type = str(landuse_attrs.get("DESIG_TYPE") or "").strip() or None
        payload["future_land_use"] = {
            "designation": designation,
            "designation_label": GFLUM_DESIGNATION_LABELS.get(designation or "", None),
            "designation_type": designation_type,
            "designation_type_label": GFLUM_DESIGNATION_TYPE_LABELS.get(designation_type or "", None),
        }
    height_hits = [
        attrs
        for bounds, rings, attrs in layers.get("hrm_maximum_building_heights", [])
        if bounds[0] <= lon_value <= bounds[2] and bounds[1] <= lat_value <= bounds[3] and _point_in_rings(lon_value, lat_value, rings)
    ]
    height_attrs = next((attrs for attrs in height_hits if attrs.get("MAXBLDHGT") is not None or attrs.get("MAXBLDSTRY") is not None), height_hits[0] if height_hits else None)
    if height_attrs:
        payload["max_building_height"] = {
            "height": _float_value(height_attrs.get("MAXBLDHGT")),
            "storeys": _int_value(height_attrs.get("MAXBLDSTRY")),
            "bylaw_area": str(height_attrs.get("BYLAW_AREA") or "").strip() or None,
        }
    payload["note"] = "Point-in-polygon reads of HRM plan-area, generalized future land use, and maximum-building-height layers at the parcel point. Verify against the applicable land use by-law schedule before reliance."
    source_urls = dataset_source_urls()
    payload["sources"] = [
        {"label": label, "url": source_urls[dataset_id]}
        for dataset_id, label in (
            ("hrm_community_plan_areas", "Community plan areas layer"),
            ("hrm_regional_plan_future_landuse", "Future land use layer"),
            ("hrm_maximum_building_heights", "Maximum building heights layer"),
            ("hrm_government_owned_properties", "Government-owned properties layer"),
        )
        if dataset_id in source_urls
    ]
    return payload


# Hazard/constraint polygon overlays screened per parcel point. Each layer
# reports an explicit per-parcel status so "no flags" never silently reads as
# "screened clean" for layers that were never checked.
RISK_POLYGON_LAYERS: dict[str, dict[str, str]] = {
    "kings_urban_floodplain_overlay": {
        "type": "flood",
        "label": "Urban floodplain overlay",
        "scope": "KINGS",
        "scope_label": "Kings County",
    },
    "kings_esa_overlay": {
        "type": "environmental",
        "label": "Environmentally sensitive area overlay",
        "scope": "KINGS",
        "scope_label": "Kings County",
    },
    "hrm_floodplain_overlay_zones": {
        "type": "flood",
        "label": "Floodplain overlay zone / modified floodproofing",
        "scope": "HALIFAX",
        "scope_label": "Halifax Regional Municipality",
    },
    "hrm_heritage_properties": {
        "type": "heritage",
        "label": "Registered heritage property",
        "scope": "HALIFAX",
        "scope_label": "Halifax Regional Municipality",
    },
    "hrm_heritage_conservation_districts": {
        "type": "heritage",
        "label": "Heritage conservation district (active or proposed)",
        "scope": "HALIFAX",
        "scope_label": "Halifax Regional Municipality",
    },
}

_risk_polygon_cache: dict[str, tuple[float, dict[str, list[tuple[tuple[float, float, float, float], list[list[tuple[float, float]]]]]]]] = {}


def _provincial_hazard_entries(con: Any, row: dict[str, Any]) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Per-parcel provincial hazard screening from the parcel_hazards table.

    Unlike RISK_POLYGON_LAYERS this is not a live point-in-polygon check: the
    values were precomputed by build_parcel_hazards.py as true parcel-polygon
    intersections against the NSPRD fabric, so they join here by PID.
    """
    layers = [
        ("ns_flood_risk_legacy", "Designated flood risk area (NS Flood Damage Reduction Program)"),
        ("ns_wetlands", "Provincial wetland inventory coverage"),
        ("ns_arsenic_risk", "Arsenic in well water — relative risk zone"),
        ("ns_ard_potential", "Acid rock drainage potential (bedrock)"),
        ("ns_surficial_aquifers", "Mapped surficial aquifer"),
    ]
    pid = str(row.get("pid") or "").strip()

    def all_not_screened(detail: str) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        return [], [{"layer": layer, "label": label, "status": "not_screened", "detail": detail} for layer, label in layers]

    if not _table_exists(con, "parcel_hazards"):
        return all_not_screened("Provincial hazard screening has not been built for this database yet.")
    if not pid:
        return all_not_screened("This parcel has no PID, so the precomputed provincial hazard screening could not be joined.")
    hz = con.execute(
        "SELECT flood_risk_zones, wetland_pct, wetland_types, arsenic_risk, ard_potential, surficial_aquifer_ids FROM parcel_hazards WHERE pid = %s",
        (pid,),
    ).fetchone()
    if hz is None and (
        not _table_exists(con, "nsprd_parcels")
        or con.execute("SELECT 1 FROM nsprd_parcels WHERE pid = %s LIMIT 1", (pid,)).fetchone() is None
    ):
        return all_not_screened("This PID is not in the NSPRD parcel fabric mirror, so the polygon-intersection screening could not run.")
    hz_row = dict(hz) if hz is not None else {}

    flags: list[dict[str, object]] = []
    screening: list[dict[str, object]] = []

    flood_zones = str(hz_row.get("flood_risk_zones") or "").strip()
    if flood_zones:
        flags.append({
            "type": "ns_flood_legacy",
            "label": "Designated flood risk area",
            "detail": f"The parcel intersects the {flood_zones} designated flood risk area(s) from the federal-provincial Flood Damage Reduction Program (1976-1995 mapping). Verify against current municipal flood mapping before reliance.",
        })
    screening.append({
        "layer": "ns_flood_risk_legacy",
        "label": layers[0][1],
        "status": "flagged" if flood_zones else "screened_clear",
        "detail": None if flood_zones else "FDRP mapping exists only for the Antigonish, Truro, Pictou and Bedford/Sackville study areas; parcels elsewhere have no designated flood mapping to screen against.",
    })

    wetland_pct = hz_row.get("wetland_pct")
    wetland_types = str(hz_row.get("wetland_types") or "").strip()
    if wetland_pct is not None and float(wetland_pct) > 0:
        pct_label = f"{float(wetland_pct) * 100:.1f}%"
        flags.append({
            "type": "ns_wetland",
            "label": "Mapped wetland on parcel",
            "detail": f"About {pct_label} of the parcel area intersects the provincial wetland inventory ({wetland_types or 'type unclassified'}). Wetland alteration in Nova Scotia requires approval; the inventory is photo-interpreted, so verify boundaries on the ground.",
        })
    screening.append({
        "layer": "ns_wetlands",
        "label": layers[1][1],
        "status": "flagged" if (wetland_pct is not None and float(wetland_pct) > 0) else "screened_clear",
        "detail": None,
    })

    arsenic = str(hz_row.get("arsenic_risk") or "").strip()
    if arsenic.upper().startswith("HIGH"):
        flags.append({
            "type": "ns_arsenic",
            "label": "High arsenic risk zone (well water)",
            "detail": "The parcel lies in a bedrock zone where more than 15% of sampled wells exceed the arsenic drinking-water guideline. If the property uses a drilled well, test the water.",
        })
    screening.append({
        "layer": "ns_arsenic_risk",
        "label": layers[2][1],
        "status": "flagged" if arsenic.upper().startswith("HIGH") else ("screened_clear" if arsenic else "not_screened"),
        "detail": f"Zone tier at this parcel: {arsenic}." if arsenic else "No mapped arsenic risk zone intersects this parcel.",
    })

    ard = str(hz_row.get("ard_potential") or "").strip()
    if ard.upper().startswith("HIGH"):
        flags.append({
            "type": "ns_ard",
            "label": "High acid rock drainage potential",
            "detail": "The parcel lies on bedrock mapped as high acid-rock-drainage potential (sulphide slate). Excavation can generate acidic runoff with regulatory and construction-cost implications.",
        })
    screening.append({
        "layer": "ns_ard_potential",
        "label": layers[3][1],
        "status": "flagged" if ard.upper().startswith("HIGH") else "screened_clear",
        "detail": f"Zone tier at this parcel: {ard}." if ard else "No mapped zone at this parcel (the source layer covers southwestern Nova Scotia only).",
    })

    aquifers = str(hz_row.get("surficial_aquifer_ids") or "").strip()
    screening.append({
        "layer": "ns_surficial_aquifers",
        "label": layers[4][1],
        "status": "screened_clear",
        "detail": f"Parcel overlies mapped surficial aquifer(s): {aquifers}." if aquifers else "No mapped surficial aquifer under this parcel.",
    })

    return flags, screening


def _geometry_polygon_rings(geometry: dict[str, Any]) -> list[list[tuple[float, float]]]:
    rings_out: list[list[tuple[float, float]]] = []
    raw_rings = geometry.get("rings")
    if not isinstance(raw_rings, list):
        coords = geometry.get("coordinates")
        geom_type = geometry.get("type")
        if geom_type == "Polygon" and isinstance(coords, list):
            raw_rings = coords
        elif geom_type == "MultiPolygon" and isinstance(coords, list):
            raw_rings = [ring for polygon in coords if isinstance(polygon, list) for ring in polygon]
        else:
            raw_rings = []
    for ring in raw_rings:
        points: list[tuple[float, float]] = []
        for point in ring if isinstance(ring, list) else []:
            try:
                points.append((float(point[0]), float(point[1])))
            except (TypeError, ValueError, IndexError):
                points = []
                break
        if len(points) >= 3:
            rings_out.append(points)
    return rings_out


def _point_in_rings(lon: float, lat: float, rings: list[list[tuple[float, float]]]) -> bool:
    # Even-odd rule across all rings (holes flip containment).
    inside = False
    for ring in rings:
        j = len(ring) - 1
        for i in range(len(ring)):
            xi, yi = ring[i]
            xj, yj = ring[j]
            if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
                inside = not inside
            j = i
    return inside


def _risk_polygon_layers(con: Any) -> dict[str, list[tuple[tuple[float, float, float, float], list[list[tuple[float, float]]]]]]:
    schema = _current_schema(con)
    now = time.monotonic()
    cached = _risk_polygon_cache.get(schema)
    if cached and (now - cached[0]) < _REFERENCE_CACHE_TTL_SECONDS:
        return cached[1]
    layers: dict[str, list[tuple[tuple[float, float, float, float], list[list[tuple[float, float]]]]]] = {}
    if _table_exists(con, "cross_source_records"):
        for dataset_id in RISK_POLYGON_LAYERS:
            polygons: list[tuple[tuple[float, float, float, float], list[list[tuple[float, float]]]]] = []
            for row in con.execute(
                "SELECT geometry_json FROM cross_source_records WHERE dataset_id = %s AND geometry_json IS NOT NULL",
                (dataset_id,),
            ).fetchall():
                geometry = _json_attrs(row[0])
                rings = _geometry_polygon_rings(geometry)
                if not rings:
                    continue
                lons = [lon for ring in rings for lon, _lat in ring]
                lats = [lat for ring in rings for _lon, lat in ring]
                polygons.append(((min(lons), min(lats), max(lons), max(lats)), rings))
            if polygons:
                layers[dataset_id] = polygons
    _risk_polygon_cache[schema] = (now, layers)
    return layers


def _risk_flags(con: Any, row: dict[str, Any]) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    lat_value = _float_value(row.get("lat"))
    lon_value = _float_value(row.get("lon"))
    municipal_text = f"{row.get('municipal_unit') or ''} {row.get('county') or ''}".upper()
    flags: list[dict[str, object]] = []
    screening: list[dict[str, object]] = []
    if lat_value is None or lon_value is None:
        # The precomputed provincial screening joins by PID, so it still runs
        # for parcels the geocoder never placed.
        hazard_flags, hazard_screening = _provincial_hazard_entries(con, row)
        screening = [{
            "layer": "all",
            "label": "Municipal overlay screening",
            "status": "not_screened",
            "detail": "This parcel has no coordinates, so point-based overlay screening was not possible.",
        }, *hazard_screening]
        source_urls = dataset_source_urls()
        for item in screening:
            item["source_url"] = source_urls.get(str(item["layer"]))
        return hazard_flags, screening

    polygon_layers = _risk_polygon_layers(con)
    for dataset_id, config in RISK_POLYGON_LAYERS.items():
        in_scope = config["scope"] in municipal_text
        polygons = polygon_layers.get(dataset_id)
        if not in_scope:
            screening.append({
                "layer": dataset_id,
                "label": config["label"],
                "status": "not_screened",
                "detail": f"Coverage is currently limited to {config['scope_label']}; this parcel is outside that municipality.",
            })
            continue
        if not polygons:
            screening.append({
                "layer": dataset_id,
                "label": config["label"],
                "status": "not_screened",
                "detail": "Layer is not yet harvested with geometry, so it was not checked.",
            })
            continue
        hit = any(
            bounds[0] <= lon_value <= bounds[2] and bounds[1] <= lat_value <= bounds[3] and _point_in_rings(lon_value, lat_value, rings)
            for bounds, rings in polygons
        )
        if hit:
            flags.append({
                "type": config["type"],
                "label": f"{config['label']} ({config['scope_label']})",
                "detail": "The parcel point falls inside this overlay polygon. Verify the boundary and applicable requirements against the official municipal mapping.",
            })
            screening.append({"layer": dataset_id, "label": config["label"], "status": "flagged", "detail": None})
        else:
            screening.append({"layer": dataset_id, "label": config["label"], "status": "screened_clear", "detail": None})

    # ~100 m in degrees at Nova Scotia latitudes (cos 45° ≈ 0.7 for longitude)
    lat_window = 100.0 / 111_320.0
    lon_window = lat_window / 0.7
    heritage_points, heritage_register_total = _heritage_points(con)
    heritage_hit = False
    for point_lat, point_lon, name in heritage_points:
        if abs(point_lat - lat_value) <= lat_window and abs(point_lon - lon_value) <= lon_window:
            flags.append({
                "type": "heritage",
                "label": "Provincial heritage property nearby",
                "detail": f"{name} is registered within roughly 100 m of this parcel point (using published register coordinates or legacy geocoded locations; treat proximity as approximate). Confirm designation against the official heritage register before reliance.",
            })
            heritage_hit = True
            break
    if heritage_points:
        ungeocoded = max(0, heritage_register_total - len(heritage_points))
        heritage_detail = (
            f"Screened against {len(heritage_points)} of {heritage_register_total} register entries using locations "
            "published in the provincial register, with legacy geocoded locations as a fallback; "
            f"{ungeocoded} entries without coordinates were not screened."
        ) if ungeocoded else None
    elif _dataset_has_rows(con, "ns_provincial_heritage_properties"):
        # Retained legacy registers may have no coordinates.
        heritage_detail = (
            "Coordinates are unavailable in the retained register records, so proximity screening "
            "is not possible. Check the current register via the source link."
        )
    else:
        heritage_detail = "Heritage screening is not available for this property."
    screening.append({
        "layer": "ns_provincial_heritage_properties",
        "label": "Provincial heritage properties (100 m proximity)",
        "status": "flagged" if heritage_hit else ("screened_clear" if heritage_points else "not_screened"),
        "detail": heritage_detail,
    })

    # HRM residential standards enforcement records are geocoded to the
    # property point, so a tight (~30 m) window reads as a same-parcel signal.
    if "HALIFAX" in municipal_text:
        violation_points = _violation_points(con)
        violation_lat_window = 30.0 / 111_320.0
        violation_lon_window = violation_lat_window / 0.7
        violation_hits = [
            attrs
            for point_lat, point_lon, attrs in violation_points
            if abs(point_lat - lat_value) <= violation_lat_window and abs(point_lon - lon_value) <= violation_lon_window
        ]
        for attrs in violation_hits[:3]:
            enforcement_type = str(attrs.get("ENFORCEMENT_TYPE") or "Residential standards enforcement").strip()
            enforcement_status = str(attrs.get("ENFORCEMENT_STATUS") or "status unavailable").strip()
            case_number = str(attrs.get("ENFORCEMENT_NUMBER") or attrs.get("CASEFILE_NUMBER") or "").strip()
            flags.append({
                "type": "violation",
                "label": "Residential standards enforcement record (HRM)",
                "detail": f"{enforcement_type} — {enforcement_status}{f' ({case_number})' if case_number else ''} is geocoded within roughly 30 m of this parcel point. Verify the case against HRM compliance records before reliance.",
            })
        screening.append({
            "layer": "hrm_residential_standards_violations",
            "label": "Residential standards violations (30 m proximity)",
            "status": "flagged" if violation_hits else ("screened_clear" if violation_points else "not_screened"),
            "detail": None if violation_points else "Violation layer is not yet harvested, so it was not checked.",
        })
    else:
        screening.append({
            "layer": "hrm_residential_standards_violations",
            "label": "Residential standards violations",
            "status": "not_screened",
            "detail": "Coverage is currently limited to Halifax Regional Municipality; this parcel is outside that municipality.",
        })
    hazard_flags, hazard_screening = _provincial_hazard_entries(con, row)
    flags.extend(hazard_flags)
    screening.extend(hazard_screening)
    source_urls = dataset_source_urls()
    for item in screening:
        item["source_url"] = source_urls.get(str(item["layer"]))
    return flags, screening


def _identifiers_payload(row: dict[str, Any]) -> dict[str, object]:
    aan = str(row.get("aan") or "").strip() or None
    pid = str(row.get("pid") or "").strip() or None
    return {
        "aan": aan,
        "pid": pid,
        "account_number": aan,
        "civic_address": str(row.get("civic_address") or "").strip() or None,
    }


def _location_payload(row: dict[str, Any]) -> dict[str, object]:
    lat = _float_value(row.get("lat"))
    lon = _float_value(row.get("lon"))
    civic_address = str(row.get("civic_address") or "").strip() or None
    postal_code = str(row.get("postal_code") or "").strip() or None
    community = row.get("community") or None
    municipality = row.get("municipal_unit") or None
    full_address_parts = []
    for part in (civic_address, community, municipality, postal_code):
        text = str(part or "").strip()
        if text and text not in full_address_parts:
            full_address_parts.append(text)
    return {
        "full_address": ", ".join(full_address_parts) if full_address_parts else None,
        "postal_code": postal_code,
        "community": community,
        "municipality": municipality,
        "county": row.get("county") or None,
        "province_scope": row.get("province_scope") or None,
        "coordinates": {"lat": lat, "lng": lon} if lat is not None and lon is not None else None,
    }


def _building_payload(row: dict[str, Any], planning_insights: dict[str, object] | None = None) -> dict[str, object]:
    planning_insights = planning_insights or {}
    residential_units = _int_value(row.get("residential_living_units"))
    commercial_units = _int_value(row.get("commercial_living_units"))
    planning_units = _int_value(planning_insights.get("inferred_units"))
    unit_value = residential_units if residential_units is not None else commercial_units if commercial_units is not None else planning_units
    has_pvsc_units = row.get("residential_living_units") not in (None, "") or row.get("commercial_living_units") not in (None, "")
    planning_unit_source = planning_insights.get("unit_source")
    return {
        "residential": {
            "living_units": residential_units,
            "year_built": _int_value(row.get("residential_year_built")),
            "sqft": _int_value(row.get("residential_sqft")),
            "style": row.get("residential_style") or None,
            "bedrooms": _int_value(row.get("bedrooms")),
            "bathrooms": _float_value(row.get("bathrooms")),
            "construction_grade": row.get("construction_grade") or None,
            "garage": row.get("garage") or None,
            "dwelling_count": _int_value(row.get("dwelling_count")),
            "finished_basement": str(row.get("finished_basement") or "").strip() or None,
            "under_construction": str(row.get("under_construction") or "").strip() or None,
        },
        "commercial": {
            "tax_year": row.get("commercial_tax_year") or None,
            "year_built": _int_value(row.get("commercial_year_built")),
            "total_sqft": _int_value(row.get("commercial_total_sqft")),
            "leasable_area": _int_value(row.get("commercial_leasable_area")),
            "living_units": commercial_units,
            "excess_land_value": _int_value(row.get("commercial_excess_land_value")),
        },
        "units": {
            "value": unit_value,
            "available": has_pvsc_units or planning_units is not None,
            "source": "PVSC residential dwelling characteristics" if residential_units is not None else "PVSC commercial building characteristics" if commercial_units is not None else planning_unit_source,
            "unavailable_reason": None if has_pvsc_units or planning_units is not None else "No PVSC residential/commercial unit field is linked for this parcel; review planning applications below for entitlement or project-scale clues.",
            "confidence": "official_property_field" if has_pvsc_units else "planning_application_text" if planning_units is not None else "unavailable",
        },
    }


def _tax_payload(row: dict[str, Any]) -> dict[str, object]:
    return {
        "latest_tax_year": row.get("latest_tax_year") or row.get("pvsc_tax_year") or row.get("commercial_tax_year"),
        "hrm_parcel_assessment": _int_value(row.get("hrm_parcel_assessment")),
        "hrm_residential_taxable": _int_value(row.get("hrm_residential_taxable")),
        "hrm_commercial_taxable": _int_value(row.get("hrm_commercial_taxable")),
        "hrm_resource_taxable": _int_value(row.get("hrm_resource_taxable")),
        "commercial_tax_line_count": _int_value(row.get("commercial_tax_line_count")),
        "taxable_assessed_value": _int_value(row.get("taxable_assessed_value")),
    }


def _planning_record_from_row(row: Any) -> dict[str, object]:
    attrs = _json_attrs(row["attributes_json"])
    case_number = _first_value(attrs, "CASE_NUM", "Case_Number", "APP_NUM", "PLAPID", "ApplicationNumber")
    opened = _permit_date_value(_first_value(attrs, "OPENDATE", "SDATE", "ADDDATE", "OpenDate", "SubmittedDate", "SUBMITDATE", "RECORDDATE"))
    approved = _permit_date_value(_first_value(attrs, "APRDATE", "ApprovedDate", "APPROVDATE"))
    return {
        "id": str(row["record_key"]),
        "dataset": row["dataset_id"],
        "case_number": str(case_number) if case_number not in (None, "") else str(row["record_key"]),
        "project_name": _first_value(attrs, "PROJ_NAME", "PROJECT_NAME", "ProjectName", "APP_NAME", "Description", "DESCRIPACT", "SUBCOMNAME"),
        "description": _first_value(attrs, "DESCRIPACT", "Description", "PROPLANDUSE", "CURLANDUSE"),
        "status": _first_value(attrs, "STATUS", "Status", "APPSTATUS"),
        "pid": _first_value(attrs, "PID", "pid", "Parcel_ID"),
        "location": _first_value(attrs, "LOCATION", "Location"),
        "zone": _first_value(attrs, "ZONE", "Zone", "ZONING", "LOCDESIG", "REGDESIG"),
        "plan_name": _first_value(attrs, "PLAN_NAME", "PlanName", "GSA_NAME"),
        "current_land_use": _first_value(attrs, "CURLANDUSE", "CurrentLandUse"),
        "proposed_land_use": _first_value(attrs, "PROPLANDUSE", "ProposedLandUse"),
        "opened_date": opened,
        "approved_date": approved,
        "url": _first_value(attrs, "URL", "Url", "url", "WEBURL"),
        "updated_at": row["updated_at"],
    }


def _related_planning_records(con: Any, *, pid: str, address: str) -> list[dict[str, object]]:
    if not _table_exists(con, "cross_source_records"):
        return []
    like_terms = _permit_search_like_terms(pid=pid, address=address)
    if not like_terms:
        return []
    placeholders = ",".join("%s" for _ in PLANNING_CROSS_SOURCE_DATASETS)
    like_clause = " OR ".join("attributes_json ILIKE %s" for _ in like_terms)
    rows = con.execute(
        f"""
        SELECT dataset_id, record_key, attributes_json, updated_at
        FROM cross_source_records
        WHERE dataset_id IN ({placeholders})
          AND ({like_clause})
        ORDER BY updated_at DESC
        LIMIT 20
        """,
        [*PLANNING_CROSS_SOURCE_DATASETS, *like_terms],
    ).fetchall()
    records = [_planning_record_from_row(row) for row in rows]
    return [dict(r, relationship=permit_relationship(dict(pid=r.get("pid"), address=r.get("location")), pid, address)) for r in records if permit_relationship(dict(pid=r.get("pid"), address=r.get("location")), pid, address)]


def _clean_planning_text(value: Any, *, max_length: int = 260) -> str | None:
    text = re.sub(r"\s+", " ", str(value or "").strip())
    if not text or text.lower() in {"none", "null", "—"}:
        return None
    return text if len(text) <= max_length else f"{text[:max_length - 1].rstrip()}…"


def _planning_record_text(record: dict[str, object]) -> str:
    parts = [
        record.get("case_number"),
        record.get("project_name"),
        record.get("description"),
        record.get("proposed_land_use"),
        record.get("current_land_use"),
        record.get("zone"),
        record.get("plan_name"),
        record.get("location"),
        record.get("status"),
    ]
    return " | ".join(_clean_planning_text(part, max_length=500) or "" for part in parts).lower()


def _planning_project_label(record: dict[str, object]) -> str | None:
    for key in ("description", "project_name", "proposed_land_use", "current_land_use"):
        value = _clean_planning_text(record.get(key), max_length=220)
        if value:
            return value
    return None


def _infer_units_from_planning(records: list[dict[str, object]]) -> tuple[int | None, dict[str, object] | None]:
    patterns = (
        re.compile(r"\b(?:allow(?:ing)?\s+a\s+)?(\d{1,5})\s+(?:site|sites)\b", re.I),
        re.compile(r"\b(\d{1,5})\s+(?:unit|units|door|doors|lot|lots)\b", re.I),
        re.compile(r"\b(?:create|contains|containing)\s+(\d{1,5})\s+(?:phase|phases)\b", re.I),
    )
    best: tuple[int, dict[str, object]] | None = None
    for record in records:
        text = " ".join(str(record.get(key) or "") for key in ("project_name", "description", "proposed_land_use"))
        for pattern in patterns:
            match = pattern.search(text)
            if not match:
                continue
            value = _int_value(match.group(1))
            if value is None:
                continue
            # Prefer true unit/site counts over phase counts when both exist.
            if "phase" in match.group(0).lower() and best is not None:
                continue
            if best is None or value > best[0]:
                best = (value, record)
                break
    return best if best is not None else (None, None)


def _planning_insights(planning_records: list[dict[str, object]], row: dict[str, Any]) -> dict[str, object]:
    if not planning_records:
        return {
            "available": False,
            "summary": None,
            "headline": None,
            "inferred_property_type": None,
            "inferred_units": None,
            "unit_source": None,
            "evidence": [],
        }

    primary = next((record for record in planning_records if _planning_project_label(record)), planning_records[0])
    combined = "\n".join(_planning_record_text(record) for record in planning_records)
    labels: list[str] = []
    inferred_type = None
    if re.search(r"\b(tiny shelter|shelter community|pallet homes?)\b", combined):
        inferred_type = "Residential / tiny shelter community"
        labels.append("tiny shelter community")
    elif re.search(r"\b(mobile home park|land lease community)\b", combined):
        inferred_type = "Land lease / mobile home community"
        labels.append("mobile home community")
    elif re.search(r"\bsubdivision\b", combined):
        inferred_type = "Subdivision / development land"
        labels.append("subdivision")
    elif re.search(r"\bresidential\b", combined):
        inferred_type = "Residential development"
        labels.append("residential development")
    elif re.search(r"\bcommercial\b", combined):
        inferred_type = "Commercial development"
        labels.append("commercial development")

    inferred_units, unit_record = _infer_units_from_planning(planning_records)
    if unit_record is not None:
        primary = unit_record
    if inferred_units is not None:
        labels.append(f"{inferred_units:,} units/sites indicated")

    zone = next((_clean_planning_text(record.get("zone"), max_length=80) for record in planning_records if record.get("zone")), None)
    location = next((_clean_planning_text(record.get("location"), max_length=140) for record in planning_records if record.get("location")), None)
    project_label = _planning_project_label(primary)
    status = _clean_planning_text(primary.get("status"), max_length=80)
    case_number = _clean_planning_text(primary.get("case_number"), max_length=80)
    title = " · ".join(part for part in (case_number, project_label) if part)
    context_parts = [part for part in (f"Zone {zone}" if zone else None, primary.get("plan_name"), location, status) if _clean_planning_text(part)]
    summary_bits = [title or project_label, " · ".join(str(part) for part in context_parts if part)]
    if labels:
        summary_bits.append("Signals: " + ", ".join(dict.fromkeys(labels)))
    summary = ". ".join(_clean_planning_text(part, max_length=300) or "" for part in summary_bits if part)

    evidence = []
    for record in planning_records[:4]:
        label = _planning_project_label(record)
        if not label:
            continue
        evidence.append({
            "case_number": record.get("case_number"),
            "label": label,
            "status": record.get("status"),
            "zone": record.get("zone"),
            "approved_date": record.get("approved_date"),
            "dataset": record.get("dataset"),
            "url": record.get("url"),
        })

    return {
        "available": True,
        "summary": summary or None,
        "headline": title or project_label,
        "inferred_property_type": inferred_type,
        "inferred_units": inferred_units,
        "unit_source": f"Planning application text ({unit_record.get('case_number')})" if unit_record else None,
        "evidence": evidence,
    }


def _apply_planning_insights_to_core(core: dict[str, object], row: dict[str, Any], insights: dict[str, object]) -> dict[str, object]:
    enriched = dict(core)
    inferred_type = insights.get("inferred_property_type")
    current_type = str(enriched.get("type") or "").strip().lower()
    if inferred_type and (not current_type or current_type in {"unknown", "residential"}):
        enriched["type"] = inferred_type
    if _int_value(enriched.get("units")) in (None, 0) and _int_value(insights.get("inferred_units")) is not None:
        enriched["units"] = _int_value(insights.get("inferred_units")) or 0
        enriched["unitsAvailable"] = True
        enriched["unitSource"] = insights.get("unit_source")
    if insights.get("summary"):
        enriched["planningSummary"] = insights.get("summary")
    return enriched


def _available_zoning_datasets(con: Any, row: dict[str, Any]) -> list[dict[str, object]]:
    if not _table_exists(con, "cross_source_datasets"):
        return []
    jurisdiction = " ".join(str(row.get(name) or "") for name in ("municipal_unit", "county", "community")).lower()
    dataset_ids = list(ZONING_CROSS_SOURCE_DATASETS)
    if "halifax" in jurisdiction or "hrm" in jurisdiction:
        dataset_ids = ["hrm_zoning_boundaries", "ns_land_use_planning_comprehensiveness"]
    elif "cape breton" in jurisdiction or "cbrm" in jurisdiction:
        dataset_ids = ["cbrm_zoning", "ns_land_use_planning_comprehensiveness"]
    elif "annapolis" in jurisdiction:
        dataset_ids = ["annapolis_zoning", "ns_land_use_planning_comprehensiveness"]
    elif "kings" in jurisdiction:
        dataset_ids = ["kings_esa_overlay", "kings_urban_floodplain_overlay", "ns_land_use_planning_comprehensiveness"]
    placeholders = ",".join("%s" for _ in dataset_ids)
    rows = con.execute(
        f"""
        SELECT dataset_id, name, fetched_count, updated_at
        FROM cross_source_datasets
        WHERE dataset_id IN ({placeholders})
          AND fetched_count > 0
        ORDER BY priority, dataset_id
        LIMIT 10
        """,
        dataset_ids,
    ).fetchall()
    source_urls = dataset_source_urls()
    return [
        {
            "dataset": item["dataset_id"],
            "name": item["name"],
            "record_count": int(item["fetched_count"] or 0),
            "updated_at": item["updated_at"],
            "url": source_urls.get(str(item["dataset_id"])),
        }
        for item in rows
    ]


def _zoning_planning_payload(con: Any, row: dict[str, Any], planning_records: list[dict[str, object]]) -> dict[str, object]:
    zoning_datasets = _available_zoning_datasets(con, row)
    planning_zone = next((record.get("zone") for record in planning_records if record.get("zone")), None)
    planning_plan = next((record.get("plan_name") for record in planning_records if record.get("plan_name")), None)
    return {
        "parcel_zoning": {"code": row.get("zoning_code"), "name": row.get("zoning_name"), "source": row.get("zoning_source")} if row.get("zoning_code") else {"code": planning_zone, "name": planning_plan, "source": "linked planning application"} if planning_zone else None,
        "zoning_status": "parcel_linked" if row.get("zoning_code") else "planning_record_zone" if planning_zone else "not_spatially_linked" if zoning_datasets else "unavailable",
        "zoning_note": "Zone shown from parcel-linked municipal zoning enrichment; verify against official zoning maps before relying on it." if row.get("zoning_code") else "Zone/plan shown from a PID-linked planning application; verify against official zoning maps before relying on it." if planning_zone else "Local zoning coverage is available, but no exact parcel match was found." if zoning_datasets else "Local zoning context is not available for this parcel.",
        "available_zoning_datasets": zoning_datasets,
        "planning_applications": planning_records,
        "land_use": {"code": row.get("land_use_code"), "description": row.get("land_use_description")} if row.get("land_use_code") or row.get("land_use_description") else None,
    }


def _development_summary_payload(permits: list[dict[str, object]], planning_records: list[dict[str, object]], row: dict[str, Any]) -> dict[str, object]:
    permit_values = [_int_value(permit.get("value")) or 0 for permit in permits]
    latest_dates = [permit.get("issued_date") for permit in permits]
    planning_count = _int_value(row.get("planning_app_count"))
    development_agreement_count = _int_value(row.get("development_agreement_count"))
    latest_planning = row.get("latest_planning_app_date") or _max_text(record.get("updated_at") for record in planning_records)
    return {
        "permit_count": len(permits),
        "hrm_permit_count": sum(r.get("jurisdiction") == "HRM" for r in permits),
        "cbrm_permit_count": sum(r.get("jurisdiction") == "CBRM" for r in permits),
        "permit_value_sum": sum(permit_values),
        "latest_permit_date": _max_text(latest_dates),
        "related_permit_records": len(permits),
        "planning_application_count": planning_count if planning_count is not None else len(planning_records),
        "latest_planning_update": latest_planning,
        "planning_app_types": row.get("planning_app_types"),
        "planning_app_statuses": row.get("planning_app_statuses"),
        "development_agreement_count": development_agreement_count or 0,
        "latest_development_agreement_date": row.get("latest_development_agreement_date"),
        "development_agreement_summary": row.get("development_agreement_summary"),
    }


def _repair_mojibake(value: Any) -> Any:
    """Repair harvested text that was UTF-8 mis-decoded as cp1252/latin-1 (e.g. 'â€“' for '–').

    Chars <= 0xFF round-trip via their latin-1 byte (covers control chars like
    U+009D that cp1252 leaves undefined); the rest via cp1252 (covers €, œ, ™).
    """
    if not isinstance(value, str) or not any(marker in value for marker in ("â", "Ã")):
        return value
    raw = bytearray()
    for char in value:
        code = ord(char)
        if code <= 0xFF:
            raw.append(code)
        else:
            try:
                raw.extend(char.encode("cp1252"))
            except UnicodeEncodeError:
                return value
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return value


def _permit_source_url(source: Any, permit_number: Any, layer: Any = None) -> str | None:
    raw_text = str(permit_number or "")
    permit_text = raw_text.strip()
    if not permit_text:
        return None
    source_text = str(source or "").strip().lower()
    layer_text = str(layer or "").strip().lower()
    # Some source layers (e.g. legacy HRM BuildingPermits) store permit numbers
    # space-padded to a fixed width, so an exact match on the trimmed value
    # returns nothing; ArcGIS rejects TRIM() in where clauses, so match both.
    variants = [permit_text] if raw_text == permit_text else [permit_text, raw_text]

    def _exact_where(field: str) -> str:
        escaped = [value.replace("'", "''") for value in variants]
        return " OR ".join(f"{field}='{value}'" for value in escaped)

    if source_text == "hrm_open_data" and layer_text in HRM_PERMIT_LAYER_IDS:
        layer_id = HRM_PERMIT_LAYER_IDS[layer_text]
        where = quote_plus(_exact_where("PERMIT_NUMBER"))
        return f"{HRM_PERMIT_ARCGIS_ROOT}/{layer_id}/query?f=html&where={where}&outFields=*"
    target = PERMIT_DATASET_QUERY_TARGETS.get(source_text)
    if target:
        service_url, field = target
        if field == "OBJECTID":
            where = f"OBJECTID={permit_text}" if permit_text.isdigit() else None
        else:
            where = _exact_where(field)
        if where:
            return f"{service_url}/query?f=html&where={quote_plus(where)}&outFields=*"
    if source_text.startswith("cbrm"):
        return f"{CBRM_OPEN_DATA_SEARCH_URL}?q={quote_plus(permit_text)}"
    if source_text.startswith("hrm") or source_text == "hrm_open_data":
        return f"{HRM_OPEN_DATA_SEARCH_URL}?q={quote_plus(permit_text)}"
    return f"{HRM_OPEN_DATA_SEARCH_URL}?q={quote_plus(permit_text)}"


def _permit_evidence(con: Any, *, pid: str, address: str, municipality: str = "", community: str = "") -> dict[str, object]:
    permits: list[dict[str, object]] = []
    aliases = [dict(civic_address=address, municipal_unit=municipality, community=community)]
    if pid and _table_exists(con, 'property_intelligence'):
        aliases.extend(dict(r) for r in con.execute("""SELECT civic_address,municipal_unit,community
            FROM property_intelligence WHERE pid IN (%s,%s)""", (pid, pid.zfill(8))).fetchall())
    civic_tokens = {tuple(re.findall(r"[A-Za-z0-9]+", a.get('civic_address') or '')[:2]) for a in aliases}
    civic_tokens = {t for t in civic_tokens if len(t) == 2 and t[0].isdigit()}
    # Candidate retrieval must recognize the same street aliases as final matching.
    for number, street in list(civic_tokens):
        for variants in (('HIGHWAY', 'HWY'), ('SAINT', 'ST')):
            if street.upper() in variants:
                civic_tokens.update((number, variant) for variant in variants)
    if _table_exists(con, "normalized_permits"):
        params: list[Any] = []
        parts: list[str] = []
        if pid:
            parts.append("parcel_id IN (%s, %s)")
            params.extend([pid, pid.lstrip("0") or pid])
        for tokens in civic_tokens:
            parts.append("(civic_address ILIKE %s AND NULLIF(TRIM(parcel_id), '') IS NULL)")
            params.append('%' + tokens[0] + '%' + tokens[1] + '%')
        if parts:
            rows = con.execute(
                f"""
                SELECT normalized_permit_id, source_id, layer, permit_id, parcel_id, civic_address,
                       municipality, issued_date, permit_type, permit_value, status, normalized_at
                FROM normalized_permits
                WHERE {' OR '.join(parts)}
                ORDER BY issued_date DESC, normalized_at DESC
                """,
                params,
            ).fetchall()
            for row in rows:
                record = normalized_record(dict(row))
                record['source_url'] = _permit_source_url(row['source_id'], row['permit_id'], row['layer'])
                permits.append(record)
    if _table_exists(con, "cross_source_records") :
        # Match PID tokens independently of leading zeroes; address tokens may
        # live in separate JSON fields (CBRM Civic# / Street, legacy STNO / STNAME).
        clauses = []; search_params = []
        if pid:
            clauses.append("attributes_json ILIKE %s")
            search_params.append('%' + (pid.lstrip('0') or pid) + '%')
        for tokens in civic_tokens:
            clauses.append("(attributes_json ILIKE %s AND attributes_json ILIKE %s)")
            search_params.extend(['%' + tokens[0] + '%', '%' + tokens[1] + '%'])
        rows = []
        if clauses:
            # Keep the original seven feeds in a separate query so PostgreSQL
            # can still use their partial trigram index. New feeds use the
            # dataset index, without forcing a full scan of the original feeds.
            for datasets in SEARCH_DATASET_GROUPS:
                placeholders = ','.join('%s' for _ in datasets)
                rows.extend(con.execute(f"""SELECT dataset_id, record_key, attributes_json, fetched_at
                    FROM cross_source_records WHERE dataset_id IN ({placeholders})
                    AND ({' OR '.join(clauses)}) ORDER BY fetched_at DESC""",
                    [*datasets, *search_params]).fetchall())
        for row in rows:
            try:
                attrs = dict(json.loads(row["attributes_json"]))
            except (TypeError, ValueError):
                attrs = {}
            record = cross_source_record(row['dataset_id'], row['record_key'], attrs, row['fetched_at'])
            record['source_url'] = _permit_source_url(row['dataset_id'], record.get('raw_permit_number') or record['permit_number'])
            record['description'] = _repair_mojibake(record.get('description'))
            permits.append(record)
    from .project_search import ready, where, ProjectFilters, canonical_address_key_sql
    from .project_provenance import PROJECT_PROVENANCE_JOIN
    if ready(con):
        from .research import address_key
        parts = []; params = []
        if pid and pid.isdigit():
            clause, values = where(ProjectFilters(kind='permit', pid=pid))
            parts.append('(' + clause + ')'); params.extend(values)
        keys = sorted({address_key(a.get('civic_address')) for a in aliases} - {''})
        if keys:
            parts.append(f"(p.kind='permit' AND {canonical_address_key_sql('p.data')}=ANY(%s) AND p.data->'pids'='[]'::jsonb)")
            params.append(keys)
        if parts:
            rows = con.execute(f"""SELECT p.*,COALESCE(provenance.source_url,s.url) AS source_url,provenance.raw_attributes AS source_attributes FROM projects p
                {PROJECT_PROVENANCE_JOIN} WHERE {' OR '.join(parts)}
                ORDER BY p.project_id""", params).fetchall()
            for row in rows:
                permits.append(project_record(dict(row)))
    permits.sort(key=lambda item: str(item.get("issued_date") or item.get("updated_at") or ""), reverse=True)
    from .research import address_key
    subject_stem = address_key(address).split()[:2]
    # Civic-only fallbacks must also be compatible with source jurisdiction.
    scoped = list(scoped_records(permits, municipality, community))
    possible = [dict(r, relationship="Unresolved civic / PID relationship; excluded from subject evidence") for r in scoped if not permit_relationship(r,pid,address) and len(subject_stem)==2 and address_key(r.get("address")).split()[:2]==subject_stem]
    return {"matched": parcel_events(permits, pid, address, municipality, community, aliases), "possible": possible, "lookup_limit": None}



def _related_permits(con: Any, *, pid: str, address: str) -> list[dict[str, object]]:
    return _permit_evidence(con, pid=pid, address=address)["matched"]


def _source_payload(row: dict[str, Any], permits: list[dict[str, object]], freshness: dict[str, str] | None = None) -> list[dict[str, object]]:
    freshness = freshness or {}
    source_urls = dataset_source_urls()
    names = [part.strip() for part in str(row.get("enrichment_sources") or "property_intelligence").split(",") if part.strip()]
    payload = [
        {
            "name": name,
            "label": source_label(name),
            "as_of": freshness.get(name),
            "record": (row.get("aan") if name.startswith("pvsc") else row.get("pid")) or row.get("civic_address"),
            "relationship": "Assessment account join" if name.startswith("pvsc") else "Parcel / civic context; see individual evidence",
            "url": source_urls.get(name),
        }
        for name in names
    ]
    for permit in permits:
        source = str(permit.get("source") or "").strip()
        if source and all(item["name"] != source for item in payload):
            payload.append({
                "name": source,
                "label": source_label(source),
                "as_of": freshness.get(source),
                "record": permit.get("permit_number") or permit.get("id"),
                "url": source_urls.get(source),
            })
    return payload


_cmhc_survey_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def _cmhc_survey_rows(con: Any, schema: dict[str, set[str]]) -> list[dict[str, Any]]:
    schema_name = _current_schema(con)
    now = time.monotonic()
    cached = _cmhc_survey_cache.get(schema_name)
    if cached and (now - cached[0]) < _REFERENCE_CACHE_TTL_SECONDS:
        return cached[1]
    rows: list[dict[str, Any]] = []
    if "cross_source_records" in schema:
        for record in con.execute(
            "SELECT attributes_json FROM cross_source_records WHERE dataset_id = 'cmhc_rental_market_survey'"
        ).fetchall():
            attrs = _json_attrs(record[0])
            if attrs.get("zone") and attrs.get("bedroom_type"):
                rows.append(attrs)
    _cmhc_survey_cache[schema_name] = (now, rows)
    return rows


def _income_context(con: Any, schema: dict[str, set[str]], row: dict[str, Any]) -> dict[str, object]:
    context: dict[str, object] = {
        "estimated_annual_tax": _int_value(row.get("estimated_annual_tax")),
        "tax_rate_used": _float_value(row.get("tax_rate_used")),
        "tax_rate_year": str(row.get("tax_rate_year") or "").strip() or None,
        "leasable_area": _int_value(row.get("commercial_leasable_area")),
        "rental_survey": None,
        "note": None,
    }
    survey = _cmhc_survey_rows(con, schema)
    if not survey:
        context["note"] = "CMHC rental market figures are not available for this property."
        return context
    community = str(row.get("community") or "").upper()
    municipality = str(row.get("municipal_unit") or "").upper()
    zone_match = None
    if community:
        zone_match = next((entry["zone"] for entry in survey if community in str(entry["zone"]).upper()), None)
    if zone_match is None and "HALIFAX" in municipality:
        zone_match = next((entry["zone"] for entry in survey if "CMA" in str(entry["zone"]).upper() and "HALIFAX" in str(entry["zone"]).upper()), None)
    if zone_match is None:
        context["note"] = "No CMHC survey zone matches this parcel's community; survey coverage is CMA-based."
        return context
    zone_rows = [entry for entry in survey if entry["zone"] == zone_match]
    latest_year = max(str(entry.get("year") or "") for entry in zone_rows)
    entries = [
        {
            "bedroom_type": entry.get("bedroom_type"),
            "vacancy_rate_pct": _float_value(entry.get("vacancy_rate_pct")),
            "average_rent": _int_value(entry.get("average_rent")),
            "universe": _int_value(entry.get("universe")),
        }
        for entry in zone_rows
        if str(entry.get("year") or "") == latest_year
    ]
    reference_period = f"October {latest_year}" if latest_year.isdigit() else None
    context["rental_survey"] = {
        "zone": zone_match,
        "year": latest_year,
        "reference_period": reference_period,
        "entries": entries,
        "source": "CMHC Rental Market Survey (survey aggregates — verify against CMHC publications)",
        "source_url": dataset_source_urls().get("cmhc_rental_market_survey"),
    }
    return context


def _find_property_row(con: Any, columns: set[str], property_id: str) -> Any:
    # Preserve existing literal record keys and exact civic-address links.
    if re.search(r"[A-Za-z]", property_id):
        names = [name for name in ('aan','pid','civic_address') if name in columns]
        if names:
            exact = con.execute('SELECT * FROM property_intelligence WHERE ' + ' OR '.join(f'{name}=%s' for name in names) + ' LIMIT 2', [property_id] * len(names)).fetchall()
            if len(exact) > 1:
                raise HTTPException(409, 'This identifier matches multiple assessment accounts. Select an account from property search.')
            if exact:
                return exact[0]
    identifier = parse_identifier(property_id)
    kind = None
    if identifier is not None:
        kind, candidates = identifier
        if not candidates:
            return None
        # A stored direct PID match takes precedence over a conflicting inferred bridge.
        clause, params = property_search_clause(property_id, columns)
        rows = con.execute(f"SELECT * FROM property_intelligence WHERE {clause} LIMIT 2", params).fetchall()
        direct_match = bool(rows)
        from .property_links import source_accounts
        published_accounts = source_accounts(con, candidates) if kind != 'aan' else set()
        if published_accounts:
            rows += con.execute('SELECT * FROM property_intelligence WHERE aan=ANY(%s) LIMIT 2', (sorted(published_accounts),)).fetchall()
        if len({r['aan'] for r in rows}) > 1:
            raise HTTPException(409, 'This identifier matches multiple assessment accounts. Select an account from property search.')
        if rows:
            if direct_match:
                return rows[0]
            return dict(rows[0], pid=candidates[0])
        if kind != 'aan':
            clause, params = linked_property_search_clause(con, property_id, columns)
            rows = con.execute(f"SELECT * FROM property_intelligence WHERE {clause} LIMIT 2", params).fetchall()
            if len({r['aan'] for r in rows}) > 1:
                raise HTTPException(409, 'This identifier matches multiple assessment accounts. Select an account from property search.')
            if rows:
                return _spatial_property_row(rows[0], candidates[0])
        if kind == 'aan':
            return None
        property_id = candidates[0]
    lookup_columns = [name for name in ("aan", "pid", "civic_address") if name in columns and (kind is None or name == kind)]
    if not lookup_columns:
        raise HTTPException(status_code=404, detail="No searchable property identifier columns are available.")
    where = " OR ".join(f"{name} = %s" for name in lookup_columns)
    row = con.execute(f"SELECT * FROM property_intelligence WHERE {where} LIMIT 1", [property_id] * len(lookup_columns)).fetchone()
    if row is not None:
        return row
    # The zero-pad fallback is only safe for identifier-shaped input; extracting
    # digits from an address ("10 Maple Street" -> 00000010) would return an
    # unrelated parcel instead of a 404.
    text = str(property_id or "")
    if re.search(r"[A-Za-z]", text):
        return None
    digits = re.sub(r"\D", "", text)
    if not digits:
        return None
    candidates = list(dict.fromkeys((digits.zfill(8), digits)))
    for name in (("pid",) if kind == "pid" else ("pid", "aan")):
        if name not in columns:
            continue
        for candidate in candidates:
            row = con.execute(f"SELECT * FROM property_intelligence WHERE {name} = %s LIMIT 1", (candidate,)).fetchone()
            if row is not None:
                return row
    # Map polygons can be linked to an assessment through point-in-parcel
    # matching even when the assessment's source PID is blank or different.
    # Resolve the same account for direct links, research, exports, and sales.
    if "aan" not in columns or len(digits) > 8:
        return None
    pid = digits.zfill(8)
    if _table_exists(con, _SPATIAL_BRIDGE_TABLE):
        bridge = _load_spatial_bridge(con, [pid])
        aan = bridge.get(pid)
        if aan:
            row = con.execute("SELECT * FROM property_intelligence WHERE aan = %s LIMIT 1", (aan,)).fetchone()
            if row is not None:
                return _spatial_property_row(row, pid)
        elif pid in bridge:
            return None
    # A shared URL may be opened before anyone has requested its map polygon.
    # Use the existing map matcher to populate the bridge on this cold path.
    if _table_exists(con, "nsprd_parcels"):
        parcel = con.execute(
            "SELECT ST_AsGeoJSON(ST_UnaryUnion(ST_Collect(geom))) AS geometry FROM nsprd_parcels WHERE pid = %s",
            (pid,),
        ).fetchone()
        if parcel and parcel["geometry"]:
            feature = {"properties": {"PID": pid}, "geometry": json.loads(parcel["geometry"])}
            signals = _property_signals_by_geometry([feature], set(), None, con=con)
            aan = (signals.get(pid) or {}).get("spatialBridgeAAN")
            if aan:
                row = con.execute("SELECT * FROM property_intelligence WHERE aan = %s LIMIT 1", (aan,)).fetchone()
                if row is not None:
                    return _spatial_property_row(row, pid)
    return None


def _spatial_property_row(row: Any, pid: str) -> dict[str, Any]:
    raw = dict(row)
    raw["pid"] = pid
    sources = str(raw.get("enrichment_sources") or "").split(",")
    raw["enrichment_sources"] = ",".join(dict.fromkeys(filter(None, [*sources, "nsprd_spatial_pid_bridge"])))
    return raw


def _property_detail_raw(property_id: str) -> dict[str, object]:
    if not db.database_ready():
        raise HTTPException(status_code=404, detail="Property data is temporarily unavailable. Please try again shortly.")

    with db.connection() as con:
        schema = _db_schema(con)
        if "property_intelligence" not in schema:
            raise HTTPException(status_code=404, detail="property_intelligence table is not available.")
        columns = schema["property_intelligence"]
        row = _find_property_row(con, columns, property_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Property not found.")
        raw = dict(row)
        permit_evidence = _permit_evidence(con, pid=str(raw.get("pid") or "").strip(), address=str(raw.get("civic_address") or "").strip(), municipality=str(raw.get("municipal_unit") or ""), community=str(raw.get("community") or ""))
        permits = permit_evidence["matched"]
        planning_records = []
        if "property_planning_apps" in schema:
            planning_records = _planning_records_from_table(con, schema, str(raw.get("pid") or "").strip())
        if not planning_records:
            # Address-joined fallback keeps parcels with blank/mismatched PIDs
            # covered even after the materialized table exists.
            planning_records = _related_planning_records(con, pid=str(raw.get("pid") or "").strip(), address=str(raw.get("civic_address") or "").strip())
        from .project_search import ProjectFilters,ready,search
        if ready(con) and str(raw.get("pid") or "").isdigit():
            current=search(ProjectFilters(kind="planning",pid=raw["pid"],limit=200),con)["results"]
            numbers={p["publisher_id"] for p in current if p["publisher_id"]}
            planning_records=[r for r in planning_records if r.get("case_number") not in numbers]
            planning_records.extend(dict(id=p["project_id"],dataset=p["source_dataset"],case_number=p["publisher_id"],
                project_name=p["description"] or p["work_type"],description=p["description"],app_type=p["work_type"],
                status=p["status"],pid=raw["pid"],pids=p["pids"],location=p["address"],zone=None,plan_name=None,
                current_land_use=None,proposed_land_use=None,opened_date=p["submitted_date"],approved_date=p["approved_date"],url=p["source_url"]) for p in current)
        planning_insights = _planning_insights(planning_records, raw)
        core = _apply_planning_insights_to_core(_property_row_to_api(raw), raw, planning_insights)
        zoning_planning = _zoning_planning_payload(con, raw, planning_records)
        assessment_history = _assessment_history(con, str(raw.get("aan") or ""))
        dwellings = _property_dwellings(con, schema, str(raw.get("aan") or ""))
        sales_total, property_sales = _property_sales_records(con, schema, str(raw.get("aan") or ""), limit=500)
        if property_sales:
            sales_history = [
                {
                    "sale_date": item["saleDate"],
                    "sale_price": item["salePrice"],
                    "parcels_in_sale": item["parcelsInSale"],
                    "assessed_at_sale": item["assessedAtSale"],
                    "sale_to_assessed_ratio": item["ratio"],
                    "validity_flags": item["validityFlags"],
                    "source_record_id": item.get("sourceRecordId"),
                    "source_dataset": item.get("sourceDataset"),
                    "transaction_id": item.get("transactionId"),
                }
                for item in property_sales
            ]
        else:
            sales_history = _sales_history(con, str(raw.get("aan") or ""))
            sales_total = max(sales_total, len(sales_history))
        risk_flags, risk_screening = _risk_flags(con, raw)
        income_context = _income_context(con, schema, raw)
        rental_registry = _rental_registry_payload(con, raw)
        planning_context = _planning_context_payload(con, raw)

    source_urls = dataset_source_urls()

    def _first_source_url(*dataset_ids: str) -> str | None:
        return next((source_urls[dataset_id] for dataset_id in dataset_ids if dataset_id in source_urls), None)

    municipal_text = f"{raw.get('municipal_unit') or ''} {raw.get('county') or ''}".upper()

    return {
        "property": core,
        "identifiers": _identifiers_payload(raw),
        "location": _location_payload(raw),
        "assessment": {
            **_assessment_payload(raw),
            "source_url": _first_source_url("pvsc_assessed_value_history", "pvsc_assessed_value_history_all_ns"),
        },
        "assessment_history": assessment_history,
        "tax": {
            **_tax_payload(raw),
            "source_url": _first_source_url("hrm_tax_bill_info") if "HALIFAX" in municipal_text else None,
        },
        "building": {
            **_building_payload(raw, planning_insights),
            "dwellings": dwellings,
            "source_url": _first_source_url(
                *( ("pvsc_commercial_building_characteristics_all_ns", "pvsc_commercial_building_characteristics") if not raw.get("residential_sqft") and raw.get("commercial_living_units") else ("pvsc_residential_dwelling_characteristics_all_ns", "pvsc_residential_dwelling_characteristics") )
            ),
        },
        "sales": {
            **_sales_payload(raw),
            "source_url": _first_source_url("pvsc_parcel_sales_history", "pvsc_parcel_sales_history_all_ns"),
        },
        "sales_history": sales_history,
        "salesTotal": sales_total,
        "risk_flags": risk_flags,
        "risk_screening": risk_screening,
        "income_context": income_context,
        "rental_registry": rental_registry,
        "planning_context": planning_context,
        "development": _development_summary_payload(permits, planning_records, raw),
        "zoning_planning": zoning_planning,
        "planning_insights": planning_insights,
        "permits": permits,
        "possible_permits": permit_evidence["possible"],
        "permit_lookup_limit": permit_evidence["lookup_limit"],
        "planning_applications": planning_records,
        "sources": _source_payload(raw, permits, dataset_freshness()),
        "coverage": coverage_for(raw.get("municipal_unit"), raw.get("county")),
        "source": {
            "mode": "postgres",
            "note": "Property details combine available assessment, permit, and municipal records. Verify against official source records before reliance.",
            "disclaimer": DISCLAIMER_TEXT,
        },
    }



def _property_detail_record(property_id: str) -> dict[str, object]:
    from .property_context import parcel_context
    detail = _property_detail_raw(property_id)
    context = None
    boundary = None
    with db.connection() as con:
        schema = _db_schema(con)
        if "cross_source_datasets" in schema:
            try:
                context = parcel_context(con, detail["property"]["pid"])
            except Exception:
                # Optional spatial evidence must not erase available core facts.
                context = {"status": "unavailable", "layers": [], "distance_note": "Public-record context could not be checked in this snapshot. Retry or consult official sources."}
        if "nsprd_parcels" in schema:
            row = con.execute("SELECT ST_AsGeoJSON(ST_UnaryUnion(ST_Collect(geom))) AS geometry FROM nsprd_parcels WHERE pid=%s", (detail["property"]["pid"],)).fetchone()
            if row and row["geometry"]:
                boundary = json.loads(row["geometry"])
    snapshot=build_snapshot(detail, context, boundary, _build_stamp())
    from .project_search import ready,freshness
    with db.connection() as con:
        if ready(con):
            snapshot["project_freshness"]=freshness(con)
            snapshot["project_summary_note"]="Permit and planning details use daily project observations where linked. Assessment characteristics and aggregate search/map counts retain their published property-build date."
    return snapshot


def _parcel_sales_payload(pid: str, *, limit: int, offset: int) -> dict[str, object]:
    capped_limit = max(1, min(int(limit or 50), 500))
    safe_offset = max(0, int(offset or 0))
    if not db.database_ready():
        return {"total": 0, "limit": capped_limit, "offset": safe_offset, "results": []}

    with db.connection() as con:
        schema = _db_schema(con)
        if "property_intelligence" not in schema:
            raise HTTPException(status_code=404, detail="property_intelligence table is not available.")
        row = _find_property_row(con, schema["property_intelligence"], pid)
        if row is None:
            raise HTTPException(status_code=404, detail="Property not found.")
        total, results = _property_sales_records(con, schema, str(dict(row).get("aan") or ""), limit=capped_limit, offset=safe_offset)

    return {"total": total, "limit": capped_limit, "offset": safe_offset, "results": results}


def _build_stamp() -> str | None:
    if not db.database_ready():
        return None
    with db.connection() as con:
        schema = _db_schema(con)
        if "build_metrics" not in schema or "recorded_at" not in schema.get("build_metrics", set()):
            return None
        try:
            row = con.execute("SELECT MAX(recorded_at) FROM build_metrics").fetchone()
        except Exception:
            return None
        return str(row[0]) if row and row[0] else None


def _parcel_dossier_pdf(detail: dict[str, Any], build_stamp: str | None) -> bytes:
    from io import BytesIO

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfbase import pdfmetrics
    from reportlab.platypus import KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    ink = colors.HexColor("#17241F")
    evergreen = colors.HexColor("#183F34")
    moss = colors.HexColor("#2F6B58")
    mint = colors.HexColor("#DCEDE6")
    paper = colors.HexColor("#F7F4EC")
    line = colors.HexColor("#D7DED9")
    quiet = colors.HexColor("#607069")
    amber = colors.HexColor("#A96522")

    # Helvetica is deliberately used as the dependable PDF base font. Register
    # Inter when the deployment image provides it, while keeping generation
    # deterministic in the lean backend container.
    font_name = "Helvetica"
    font_bold = "Helvetica-Bold"
    for candidate in ("/usr/share/fonts/truetype/inter/Inter-Regular.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if Path(candidate).exists():
            pdfmetrics.registerFont(TTFont("ParcelSignalSans", candidate))
            font_name = "ParcelSignalSans"
            break

    base = getSampleStyleSheet()
    styles = {
        "cover_eyebrow": ParagraphStyle("cover_eyebrow", parent=base["Normal"], fontName=font_bold, fontSize=8, leading=10, textColor=mint, spaceAfter=12, tracking=1.4),
        "cover_title": ParagraphStyle("cover_title", parent=base["Title"], fontName=font_bold, fontSize=25, leading=29, textColor=colors.white, spaceAfter=9),
        "cover_meta": ParagraphStyle("cover_meta", parent=base["Normal"], fontName=font_name, fontSize=8.5, leading=13, textColor=colors.HexColor("#DCE9E4")),
        "kicker": ParagraphStyle("kicker", parent=base["Normal"], fontName=font_bold, fontSize=7, leading=9, textColor=moss, tracking=1.1, spaceAfter=4),
        "heading": ParagraphStyle("heading", parent=base["Heading2"], fontName=font_bold, fontSize=14, leading=17, textColor=ink, spaceBefore=12, spaceAfter=7, keepWithNext=True),
        "subheading": ParagraphStyle("subheading", parent=base["Heading3"], fontName=font_bold, fontSize=9.5, leading=12, textColor=evergreen, spaceBefore=8, spaceAfter=4, keepWithNext=True),
        "body": ParagraphStyle("body", parent=base["BodyText"], fontName=font_name, fontSize=8.2, leading=11.5, textColor=ink, spaceAfter=4),
        "small": ParagraphStyle("small", parent=base["BodyText"], fontName=font_name, fontSize=7, leading=9.5, textColor=quiet, spaceAfter=3),
        "source": ParagraphStyle("source", parent=base["BodyText"], fontName=font_name, fontSize=6.7, leading=9, textColor=quiet, leftIndent=8, borderColor=line, borderWidth=0, borderPadding=0, spaceBefore=3, spaceAfter=5, splitLongWords=True),
        "warning": ParagraphStyle("warning", parent=base["BodyText"], fontName=font_name, fontSize=7.8, leading=11, textColor=colors.HexColor("#694015")),
    }

    def text(value: Any) -> str:
        return "—" if value in (None, "") else str(value)

    def money(value: Any) -> str:
        number = _int_value(value)
        return f"${number:,}" if number is not None else "—"

    def clean(value: Any) -> str:
        return escape(text(value))

    def labelize(value: Any) -> str:
        raw = re.sub(r"(?<!^)(?=[A-Z])", " ", str(value or "")).replace("_", " ").strip()
        return raw[:1].upper() + raw[1:] if raw else "Field"

    def kv_table(pairs: list[tuple[str, Any]], widths: tuple[float, float] = (1.75 * inch, 5.0 * inch)) -> Table:
        rows = [[Paragraph(escape(label), styles["small"]), Paragraph(clean(value), styles["body"])] for label, value in pairs if value not in (None, "", [], {})]
        if not rows:
            rows = [[Paragraph("Coverage", styles["small"]), Paragraph("No linked values were found.", styles["body"])]]
        table = Table(rows, colWidths=list(widths), hAlign="LEFT")
        table.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BACKGROUND", (0, 0), (0, -1), paper),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("LINEBELOW", (0, 0), (-1, -2), 0.35, line),
            ("BOX", (0, 0), (-1, -1), 0.5, line),
        ]))
        return table

    def data_table(headers: list[str], rows: list[list[Any]], widths: list[float]) -> Table:
        table_rows: list[list[Any]] = [[Paragraph(escape(header), styles["small"]) for header in headers]]
        table_rows.extend([[Paragraph(clean(value), styles["small"]) for value in row] for row in rows])
        table = Table(table_rows, colWidths=widths, repeatRows=1, hAlign="LEFT")
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), evergreen),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, paper]),
            ("GRID", (0, 0), (-1, -1), 0.35, line),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        return table

    def callout(markup: str) -> Table:
        # Paragraph borderPadding/background painting can extend beyond the
        # flowable's measured height in ReportLab, which lets later content
        # overlap the callout. A one-cell table owns its padding and therefore
        # participates correctly in pagination and vertical layout.
        table = Table([[Paragraph(markup, styles["warning"])]], colWidths=[6.75 * inch], hAlign="LEFT", spaceBefore=4, spaceAfter=7)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FFF2DD")),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#E8C38F")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        return table

    def source_line(label: str, url: Any, *, exact: bool = False, note: str | None = None) -> Paragraph:
        source_kind = "Exact online record" if exact else "Bulk download / dataset extract"
        bits = [f"<b>{escape(source_kind)}:</b> {escape(label)}"]
        if note:
            bits.append(escape(note))
        if url:
            safe_url = escape(str(url))
            bits.append(f'<link href="{safe_url}" color="#2F6B58">{safe_url}</link>')
        else:
            bits.append("No public record-specific URL was supplied by the publisher.")
        return Paragraph("<br/>".join(bits), styles["source"])

    def section(title: str, eyebrow: str = "PARCEL INTELLIGENCE") -> None:
        story.append(Paragraph(escape(eyebrow), styles["kicker"]))
        story.append(Paragraph(escape(title), styles["heading"]))

    def source_for_name(name: Any) -> str | None:
        token = str(name or "").strip()
        for item in detail.get("sources") or []:
            if str(item.get("name") or "") == token and item.get("url"):
                return str(item["url"])
        return None

    def scalar_inventory(value: Any, prefix: str = "") -> list[tuple[str, Any]]:
        rows: list[tuple[str, Any]] = []
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"source_url", "url", "weburl", "registry_url"}:
                    continue
                path = f"{prefix} / {labelize(key)}" if prefix else labelize(key)
                rows.extend(scalar_inventory(child, path))
        elif isinstance(value, list):
            for index, child in enumerate(value, start=1):
                rows.extend(scalar_inventory(child, f"{prefix} [{index}]"))
        elif value not in (None, ""):
            rows.append((prefix, value))
        return rows

    prop = detail.get("property") or {}
    identifiers = detail.get("identifiers") or {}
    location = detail.get("location") or {}
    assessment = detail.get("assessment") or {}
    tax = detail.get("tax") or {}
    building = detail.get("building") or {}
    residential = building.get("residential") or {}
    commercial = building.get("commercial") or {}
    sales = detail.get("sales") or {}

    story: list[Any] = []
    cover_box = Table([[Paragraph("PARCELSIGNAL  /  PROFESSIONAL EVIDENCE REPORT", styles["cover_eyebrow"])], [Paragraph(f"Parcel report<br/>{clean(prop.get('address'))}", styles["cover_title"])], [Paragraph("A source-first review of linked assessment, building, sales, development, planning, rental, and constraint records.", styles["cover_meta"])]], colWidths=[7.0 * inch])
    cover_box.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), evergreen), ("LEFTPADDING", (0, 0), (-1, -1), 24), ("RIGHTPADDING", (0, 0), (-1, -1), 24), ("TOPPADDING", (0, 0), (-1, 0), 22), ("BOTTOMPADDING", (0, 0), (-1, 0), 2), ("TOPPADDING", (0, 1), (-1, 1), 5), ("BOTTOMPADDING", (0, 1), (-1, 1), 8), ("TOPPADDING", (0, 2), (-1, 2), 0), ("BOTTOMPADDING", (0, 2), (-1, 2), 22)]))
    story.append(cover_box)
    story.append(Spacer(1, 12))
    meta_bits = [
        f"PID {text(identifiers.get('pid'))}",
        f"AAN {text(identifiers.get('aan'))}",
        f"Generated {datetime.now(UTC).isoformat(timespec='seconds')}",
    ]
    if build_stamp:
        meta_bits.append(f"Dataset build {build_stamp}")
    story.append(Paragraph(" · ".join(escape(bit) for bit in meta_bits), styles["small"]))
    story.append(callout("Source key: <b>Exact online record</b> links to the parcel-specific or record-specific page/query found. <b>Bulk download / dataset extract</b> means ParcelSignal matched the parcel inside a publisher download or dataset; no standalone parcel page was available from that source."))

    section("Identification and location", "SUBJECT")
    story.append(kv_table([
        ("PID", identifiers.get("pid")),
        ("AAN / account", identifiers.get("aan") or identifiers.get("account_number")),
        ("Full address", location.get("full_address") or prop.get("address")),
        ("Municipality", location.get("municipality")),
        ("Community / postal", " · ".join(filter(None, (str(location.get("community") or ""), str(location.get("postal_code") or ""))))),
        ("Class / type", prop.get("type")),
        ("Coordinates", f"{(location.get('coordinates') or {}).get('lat')}, {(location.get('coordinates') or {}).get('lng')}" if location.get("coordinates") else None),
        ("Province coverage", location.get("province_scope")),
    ]))

    section("Assessment and tax", "VALUATION")
    story.append(kv_table([
        ("Assessment tax year", assessment.get("tax_year")),
        ("Assessed value", money(assessment.get("assessed_value"))),
        ("Taxable assessed", money(assessment.get("taxable_assessed_value"))),
        ("Capped (CAP program)", "Yes — generally removed the year after sale; qualifying family purchases may be excepted" if prop.get("isCapped") else ("No" if prop.get("isCapped") is False else "—")),
        ("Estimated annual tax", money(prop.get("estimatedAnnualTax"))),
        ("Land acres", assessment.get("land_acres")),
        ("Land square feet", assessment.get("land_square_feet")),
        ("Latest tax year", tax.get("latest_tax_year")),
        ("HRM parcel assessment", money(tax.get("hrm_parcel_assessment"))),
        ("Residential taxable", money(tax.get("hrm_residential_taxable"))),
        ("Commercial taxable", money(tax.get("hrm_commercial_taxable"))),
        ("Resource taxable", money(tax.get("hrm_resource_taxable"))),
        ("Commercial tax lines", tax.get("commercial_tax_line_count")),
    ]))
    story.append(Paragraph("PVSC assessment values are mass-appraisal values, not market value. Tax estimates may exclude local area rates.", styles["small"]))
    story.append(source_line("PVSC assessed value history", assessment.get("source_url"), note="Parcel values were matched by PID/AAN within the published assessment extract."))
    if tax:
        story.append(source_line("Municipal tax billing data", tax.get("source_url"), note="Tax fields were matched to the parcel/account within the municipal dataset."))
    assessment_history = detail.get("assessment_history") or []
    if assessment_history:
        story.append(Paragraph("Assessment history", styles["subheading"]))
        story.append(data_table(["Tax year", "Assessed", "Taxable"], [[row.get("tax_year"), money(row.get("assessed_value")), money(row.get("taxable_assessed_value"))] for row in assessment_history], [1.1 * inch, 1.6 * inch, 1.6 * inch]))
        story.append(source_line("PVSC assessed value history", assessment.get("source_url"), note=f"All {len(assessment_history)} displayed annual rows came from the bulk assessment-history extract."))

    section("Building characteristics", "IMPROVEMENTS")
    story.append(kv_table([
        ("Residential units / dwellings", " / ".join(filter(None, (str(residential.get("living_units") or ""), str(residential.get("dwelling_count") or ""))))),
        ("Year built", residential.get("year_built") or commercial.get("year_built")),
        ("Living area (sqft)", residential.get("sqft") or commercial.get("total_sqft")),
        ("Style / grade", " · ".join(filter(None, (str(residential.get("style") or ""), str(residential.get("construction_grade") or ""))))),
        ("Beds / baths", " / ".join(str(v) for v in (residential.get("bedrooms"), residential.get("bathrooms")) if v is not None)),
        ("Garage / basement", " · ".join(filter(None, (str(residential.get("garage") or ""), str(residential.get("finished_basement") or ""))))),
        ("Under construction", residential.get("under_construction")),
        ("Commercial units", commercial.get("living_units")),
        ("Commercial leasable area", commercial.get("leasable_area")),
        ("Commercial excess land value", money(commercial.get("excess_land_value"))),
    ]))
    units = building.get("units") or {}
    if units.get("available") is False:
        story.append(callout(f"<b>Unit-count gap:</b> {clean(units.get('unavailable_reason'))}"))
    elif units.get("source"):
        story.append(Paragraph(f"Unit count source: {clean(units.get('source'))}; confidence: {clean(units.get('confidence'))}.", styles["small"]))
    dwellings = building.get("dwellings") or []
    if dwellings:
        story.append(Paragraph("Linked dwelling records", styles["subheading"]))
        story.append(data_table(["#", "Units", "Area", "Year", "Beds / baths", "Style / grade"], [[row.get("dwellingIndex"), row.get("livingUnits"), row.get("sqft"), row.get("yearBuilt"), " / ".join(str(v) for v in (row.get("bedrooms"), row.get("bathrooms")) if v is not None), " · ".join(filter(None, (str(row.get("style") or ""), str(row.get("constructionGrade") or ""))))] for row in dwellings], [.4 * inch, .55 * inch, .75 * inch, .6 * inch, .85 * inch, 2.4 * inch]))
    story.append(source_line("PVSC building and dwelling characteristics", building.get("source_url"), note="Characteristics were matched by assessment account inside the publisher's bulk download."))

    history = detail.get("sales_history") or []
    section("Sales history", "TRANSACTIONS")
    if history:
        rows = []
        for sale in history:
            flags = sale.get("validity_flags")
            flag_text = ", ".join(flags) if isinstance(flags, list) else str(flags or "")
            rows.append([
                text(sale.get("sale_date")),
                money(sale.get("sale_price")),
                money(sale.get("assessed_at_sale")),
                text(sale.get("sale_to_assessed_ratio")),
                flag_text or "none",
            ])
        story.append(data_table(["Sale date", "Price", "Assessed at sale", "Ratio", "Screening"], rows, [1.0 * inch, 1.0 * inch, 1.15 * inch, .6 * inch, 2.5 * inch]))
        total = _int_value(detail.get("salesTotal"))
        if total and total > len(history):
            story.append(Paragraph(f"Showing {len(history)} of {total} recorded sales in the parcel-detail response.", styles["small"]))
        story.append(callout(f"Verification status: {escape(SALE_VERIFICATION_STATUS)} — {escape(SALE_VERIFICATION_NOTE)}"))
    else:
        story.append(Paragraph("No recorded PVSC sales are linked to this account.", styles["body"]))
    story.append(source_line("PVSC parcel sales history", sales.get("source_url"), note="Sale rows were matched by assessment account inside the publisher's bulk sales download; they are not MLS records."))
    verification = sales.get("verification") or {}
    if verification.get("registry_url"):
        story.append(source_line("Property Online verification entry point", verification.get("registry_url"), exact=False, note="External verification destination; authentication and a fresh lookup may be required."))

    development = detail.get("development") or {}
    permits = detail.get("permits") or []
    section("Development and permits", "ACTIVITY")
    story.append(kv_table([(labelize(key), value) for key, value in development.items()]))
    if permits:
        for permit in permits:
            permit_title = permit.get("permit_number") or permit.get("id") or "Permit record"
            story.append(KeepTogether([
                Paragraph(f"Permit {clean(permit_title)}", styles["subheading"]),
                kv_table([("Issued", permit.get("issued_date")), ("Type / status", " · ".join(filter(None, (str(permit.get("type") or ""), str(permit.get("status") or ""))))), ("Value", money(permit.get("value"))), ("Description", permit.get("description")), ("Address / PID", " · ".join(filter(None, (str(permit.get("address") or ""), str(permit.get("pid") or ""))))), ("Updated", permit.get("updated_at"))]),
                source_line(source_label(str(permit.get("source") or "permit source")), permit.get("source_url") or source_for_name(permit.get("source")), exact=bool(permit.get("source_url")), note="Record-specific publisher query." if permit.get("source_url") else "No record-specific publisher URL was available; linked to the bulk dataset instead."),
            ]))
    else:
        story.append(Paragraph("No related permit rows were found for this parcel.", styles["body"]))

    planning = detail.get("planning_applications") or []
    section("Zoning and planning", "LAND USE")
    zoning = detail.get("zoning_planning") or {}
    parcel_zoning = zoning.get("parcel_zoning") or {}
    story.append(kv_table([("Zoning code", parcel_zoning.get("code")), ("Zoning name", parcel_zoning.get("name")), ("Zoning status", zoning.get("zoning_status")), ("Zoning note", zoning.get("zoning_note"))]))
    zoning_url = next((item.get("url") for item in zoning.get("available_zoning_datasets") or [] if item.get("dataset") == parcel_zoning.get("source")), None)
    if parcel_zoning:
        story.append(source_line(source_label(str(parcel_zoning.get("source") or "zoning dataset")), zoning_url or source_for_name(parcel_zoning.get("source")), note="Parcel zoning was matched within the published municipal layer."))
    if planning:
        for app_record in planning:
            story.append(KeepTogether([
                Paragraph(clean(app_record.get("case_number") or app_record.get("project_name") or "Planning record"), styles["subheading"]),
                kv_table([("Project", app_record.get("project_name")), ("Description", app_record.get("description")), ("Type / status", " · ".join(filter(None, (str(app_record.get("app_type") or ""), str(app_record.get("status") or ""))))), ("Submitted / opened", app_record.get("submit_date") or app_record.get("opened_date")), ("Approved", app_record.get("approved_date")), ("Zone / plan", " · ".join(filter(None, (str(app_record.get("zone") or ""), str(app_record.get("plan_name") or ""))))), ("Current / proposed use", " → ".join(filter(None, (str(app_record.get("current_land_use") or ""), str(app_record.get("proposed_land_use") or ""))))), ("Location", app_record.get("location"))]),
                source_line(source_label(str(app_record.get("dataset") or "planning source")), app_record.get("url") or source_for_name(app_record.get("dataset")), exact=bool(app_record.get("url")), note="Record-specific planning page." if app_record.get("url") else "Matched within the publisher dataset; a record-specific page was not supplied."),
            ]))
    else:
        story.append(Paragraph("No planning applications linked to this PID or address were found.", styles["body"]))
    planning_context = detail.get("planning_context") or {}
    if planning_context:
        story.append(Paragraph("Planning context", styles["subheading"]))
        story.append(kv_table(scalar_inventory({key: value for key, value in planning_context.items() if key != "sources"})))
        for source in planning_context.get("sources") or []:
            story.append(source_line(str(source.get("label") or "Planning context layer"), source.get("url"), note="Published planning layer used for the parcel context match."))

    section("Hazard and constraint screening", "DUE DILIGENCE")
    for item in detail.get("risk_screening") or []:
        status = item.get("status")
        label = {"flagged": "FLAGGED", "screened_clear": "screened — none found", "not_screened": "NOT SCREENED"}.get(str(status), str(status))
        suffix = f" — {item.get('detail')}" if item.get("detail") else ""
        story.append(Paragraph(f"<b>{clean(item.get('label'))}:</b> {escape(label)}{escape(suffix)}", styles["body"]))
        story.append(source_line(str(item.get("label") or item.get("layer") or "Constraint layer"), item.get("source_url"), note="Parcel geometry was screened against this published layer; the link opens the source layer, not a standalone parcel page."))
    for flag in detail.get("risk_flags") or []:
        story.append(callout(f"<b>Flag — {clean(flag.get('label'))}:</b> {clean(flag.get('detail'))}"))

    income = detail.get("income_context") or {}
    rental = detail.get("rental_registry") or {}
    if income or rental:
        section("Income and rental context", "OPERATIONS")
        story.append(kv_table([(labelize(key), value) for key, value in income.items() if key not in {"rental_survey", "note"}]))
        if income.get("note"):
            story.append(Paragraph(clean(income.get("note")), styles["small"]))
        survey = income.get("rental_survey") or {}
        if survey:
            survey_period = clean(survey.get("reference_period")) or clean(survey.get("year"))
            story.append(Paragraph(f"CMHC rental survey — {clean(survey.get('zone'))}, {survey_period}", styles["subheading"]))
            story.append(data_table(["Bedroom type", "Vacancy %", "Average rent", "Universe"], [[row.get("bedroom_type"), row.get("vacancy_rate_pct"), money(row.get("average_rent")), row.get("universe")] for row in survey.get("entries") or []], [1.5 * inch, 1.0 * inch, 1.2 * inch, 1.0 * inch]))
            story.append(source_line(str(survey.get("source") or "CMHC Rental Market Survey"), survey.get("source_url"), note="Annual October survey — figures reflect the reference period shown, not current-quarter rents. Area-level data from the published bulk table; not a parcel-specific observation."))
        if rental:
            story.append(Paragraph("Residential rental registry", styles["subheading"]))
            story.append(kv_table([("Covered", rental.get("covered")), ("Total registered units", rental.get("total_registered_units")), ("Coverage note", rental.get("note"))]))
            for registration in rental.get("registrations") or []:
                story.append(kv_table([(labelize(key), value) for key, value in registration.items()]))
            story.append(source_line("HRM residential rental registry", rental.get("source_url"), note="Registration rows were matched by PID inside the municipal dataset; registration is operator-reported."))

    story.append(PageBreak())
    section("Sources and provenance register", "AUDIT TRAIL")
    story.append(Paragraph("This register lists every source carried by the fused parcel record. A dataset URL is not represented as a parcel-specific page. Record-specific links appear beside the applicable permit or planning record above.", styles["body"]))
    for source in detail.get("sources") or []:
        as_of = f" · as of {str(source.get('as_of'))[:10]}" if source.get("as_of") else ""
        story.append(Paragraph(f"<b>{clean(source.get('label') or source.get('name'))}</b> — linked record key {clean(source.get('record'))}{escape(as_of)}", styles["body"]))
        story.append(source_line(str(source.get("label") or source.get("name") or "Source dataset"), source.get("url"), note="Source dataset/bulk download used in the ParcelSignal fused record."))

    coverage = detail.get("coverage") or {}
    section("Coverage and verification gaps", "LIMITATIONS")
    story.append(kv_table([("Municipality match", coverage.get("municipality_match")), ("Province-wide coverage", ", ".join(coverage.get("province_wide") or [])), ("Municipal coverage", ", ".join(coverage.get("municipal_covered") or [])), ("Municipal data not covered", ", ".join(coverage.get("municipal_not_covered") or [])), ("Coverage notes", " ".join(coverage.get("notes") or []))]))
    story.append(Paragraph(escape(detail.get("source", {}).get("note") or ""), styles["small"]))
    story.append(callout(escape(detail.get("source", {}).get("disclaimer") or DISCLAIMER_TEXT)))

    # A compact field inventory makes the export complete even as the parcel
    # payload gains new intelligence fields. It excludes URLs (already audited
    # above) and the large repeated property/source envelopes.
    inventory_payload = {key: value for key, value in detail.items() if key not in {"property", "sources", "source", "coverage"}}
    inventory = scalar_inventory(inventory_payload)
    section("Complete observed-field inventory", "APPENDIX")
    story.append(Paragraph("Machine-field appendix of every non-empty value returned for this parcel at generation time. Human-readable sections above remain the primary report.", styles["small"]))
    story.append(data_table(["Parcel detail field", "Observed value"], [[path, value] for path, value in inventory], [3.15 * inch, 3.6 * inch]))
    story.append(Spacer(1, 12))
    legal_notice = Table(
        [[Paragraph(
            "<b>LEGAL DISCLAIMER</b><br/>This report is for informational purposes only and is not legal, financial, appraisal, surveying, or planning advice. Verify material information with the applicable official source before relying on it.",
            styles["body"],
        )]],
        colWidths=[6.75 * inch],
        hAlign="LEFT",
        spaceBefore=5,
        spaceAfter=2,
    )
    legal_notice.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), paper),
        ("BOX", (0, 0), (-1, -1), 0.65, evergreen),
        ("LINEABOVE", (0, 0), (-1, 0), 2, evergreen),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
    ]))
    story.append(legal_notice)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=LETTER, title=f"Parcel report {text(identifiers.get('pid'))}", author="ParcelSignal", leftMargin=.65 * inch, rightMargin=.65 * inch, topMargin=.62 * inch, bottomMargin=.62 * inch)

    def page_frame(canvas: Any, document: Any) -> None:
        canvas.saveState()
        width, height = LETTER
        canvas.setStrokeColor(line)
        canvas.line(.65 * inch, .43 * inch, width - .65 * inch, .43 * inch)
        canvas.setFont(font_name, 6.5)
        canvas.setFillColor(quiet)
        canvas.drawString(.65 * inch, .25 * inch, f"ParcelSignal · PID {text(identifiers.get('pid'))}")
        canvas.drawRightString(width - .65 * inch, .25 * inch, f"Page {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=page_frame, onLaterPages=page_frame)
    return buffer.getvalue()


@app.post("/api/reports/property-research", dependencies=[Depends(_paid_workspace_access)])
def property_research_export(request: PropertyResearchExportRequest):
    from copy import deepcopy
    import hashlib
    snapshot = deepcopy(request.snapshot)
    if snapshot.get("schema_version") != 1 or not snapshot.get("snapshot_id") or not isinstance(snapshot.get("property"), dict):
        raise HTTPException(status_code=422, detail="A versioned research snapshot is required. Reload the property brief.")
    if snapshot.get("source", {}).get("mode") not in ("postgres", "sqlite"):
        raise HTTPException(status_code=422, detail="Only source-backed research snapshots can be exported.")
    snapshot["assignment"] = request.assignment
    # Preserve the evidence ID and distinguish assignment versions for replay.
    snapshot["packet_id"] = hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()[:20]
    stem = "research-" + snapshot["packet_id"]
    root = _report_dir(); root.mkdir(parents=True, exist_ok=True)
    (root / (stem + ".json")).write_text(json.dumps(snapshot, default=str))
    formats = {
        "pdf": (brief_pdf, "application/pdf", ".pdf"),
        "appendix": (appendix_pdf, "application/pdf", "-evidence.pdf"),
        "docx": (brief_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
        "json": (lambda s: json.dumps(s, default=str).encode(), "application/json", ".json"),
    }
    if request.format == "csv":
        import csv
        from io import StringIO
        buffer = StringIO(); writer = csv.writer(buffer); writer.writerow(["dataset", "record_id", "relationship", "distance_m", "field", "value", "downloaded", "vintage"])
        for layer in snapshot["context"]["layers"]:
            for record in layer.get("records", []):
                for field in record["fields"]:
                    value = str(field["value"])
                    if value.lstrip().startswith(("=", "+", "-", "@")): value = "'" + value
                    writer.writerow([layer["name"], record["id"], record["relation"], record["distance_m"], field["label"], value, layer.get("completed_at"), layer.get("vintage")])
        content = buffer.getvalue().encode("utf-8-sig"); media = "text/csv"; suffix = ".csv"
    else:
        render, media, suffix = formats[request.format]; content = render(snapshot)
    filename = stem + suffix
    (root / filename).write_bytes(content)
    if request.download_only:
        return {"filename": filename, "download_url": "/api/reports/download/" + filename, "snapshot_id": snapshot["snapshot_id"]}
    return Response(content=content, media_type=media, headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store", "X-Research-Snapshot": str(snapshot["snapshot_id"])})


@app.get("/api/parcels/{pid}/evidence.pdf", dependencies=[Depends(_paid_workspace_access)])
def parcel_evidence_pdf(pid: str):
    return Response(content=appendix_pdf(_property_detail_record(pid)), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{pid}-evidence.pdf"', "Cache-Control": "no-store"})


@app.get("/api/parcels/{pid}/brief.docx", dependencies=[Depends(_paid_workspace_access)])
def parcel_brief_docx(pid: str):
    return Response(content=brief_docx(_property_detail_record(pid)), media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document", headers={"Content-Disposition": f'attachment; filename="{pid}-brief.docx"', "Cache-Control": "no-store"})


@app.get("/api/parcels/{pid}/snapshot.json", dependencies=[Depends(_paid_workspace_access)])
def parcel_snapshot_json(pid: str):
    return _property_detail_record(pid)


@app.get("/api/parcels/{pid}/permits", dependencies=[Depends(_paid_workspace_access)])
def parcel_permit_events(pid: str, limit: int = 50, offset: int = 0):
    if not db.database_ready():
        raise HTTPException(status_code=503, detail="Permit records are temporarily unavailable.")
    with db.connection() as con:
        identifier = parse_identifier(pid)
        if identifier and identifier[0] != 'aan' and identifier[1]:
            # This is a parcel register, so a PID need not resolve to exactly
            # one assessment account. The evidence lookup includes all civics
            # stored on the parcel and excludes conflicting published PIDs.
            evidence = _permit_evidence(con, pid=identifier[1][0], address="")
        else:
            schema = _db_schema(con)
            row = _find_property_row(con, schema.get("property_intelligence", set()), pid)
            if row is None:
                raise HTTPException(status_code=404, detail="Property not found.")
            raw = dict(row)
            evidence = _permit_evidence(con,
                pid=str(raw.get("pid") or "").strip(),
                address=str(raw.get("civic_address") or "").strip(),
                municipality=str(raw.get("municipal_unit") or ""),
                community=str(raw.get("community") or ""))
    # Loading permits must not depend on sales, planning, or spatial report
    # generation succeeding. Use the same validated events as property research.
    rows = evidence["matched"]
    limit = max(1, min(limit, 200)); offset = max(0, offset)
    return {"total": len(rows), "limit": limit, "offset": offset, "results": rows[offset:offset+limit], "basis": "Validated unique publisher permit IDs; observations without event IDs retained separately", "lookup_limit": None}


@app.get("/api/parcels/{pid}/dossier.pdf", dependencies=[Depends(_paid_workspace_access)])
def parcel_dossier(pid: str) -> Response:
    detail = _property_detail_record(pid)
    pdf = brief_pdf(detail)
    identifier = str((detail.get("identifiers") or {}).get("pid") or pid)
    filename = f"parcel-dossier-{re.sub(r'[^A-Za-z0-9]+', '-', identifier).strip('-') or 'parcel'}.pdf"
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            # Parcel reports are generated at request time from a changing
            # evidence record. Prevent Cloudflare and browsers from keeping an
            # older report at this stable parcel URL.
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


def _parse_bbox(value: str | None) -> tuple[float, float, float, float] | None:
    if not value:
        return None
    parts = [part.strip() for part in value.split(",")]
    if len(parts) != 4:
        raise HTTPException(status_code=400, detail="bbox must be south,west,north,east")
    try:
        south, west, north, east = (float(part) for part in parts)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="bbox values must be numeric") from exc
    if south >= north or west >= east or not (-90 <= south <= 90) or not (-90 <= north <= 90) or not (-180 <= west <= 180) or not (-180 <= east <= 180):
        raise HTTPException(status_code=400, detail="bbox must be a valid south,west,north,east extent")
    return south, west, north, east


def _cluster_cell_size(zoom: int | None) -> float:
    if zoom is None:
        return 0.035
    return max(0.004, min(0.12, 0.018 * (2 ** max(0, 12 - zoom))))


def _cluster_map_points(results: list[dict[str, object]], *, zoom: int | None, limit: int) -> list[dict[str, object]]:
    if not results:
        return []
    cell_size = _cluster_cell_size(zoom)
    buckets: dict[tuple[int, int], list[dict[str, object]]] = {}
    for item in results:
        lat = float(item.get("lat") or 0)
        lng = float(item.get("lng") or 0)
        buckets.setdefault((int(lat / cell_size), int(lng / cell_size)), []).append(item)

    clustered: list[dict[str, object]] = []
    for bucket in buckets.values():
        if len(bucket) == 1:
            clustered.append(bucket[0])
            continue
        lat_values = [float(item.get("lat") or 0) for item in bucket]
        lng_values = [float(item.get("lng") or 0) for item in bucket]
        permit_total = sum(int(item.get("permitCount") or 0) for item in bucket)
        unit_total = sum(int(item.get("units") or 0) for item in bucket)
        assessed_total = sum(int(item.get("assessed") or 0) for item in bucket)
        permit_value_total = sum(int(item.get("permitValue") or 0) for item in bucket)
        top = max(bucket, key=lambda item: int(item.get("signalScore") or 0))
        clustered.append({
            **top,
            "id": f"cluster:{round(sum(lat_values) / len(lat_values), 5)}:{round(sum(lng_values) / len(lng_values), 5)}:{len(bucket)}",
            "address": f"{len(bucket)} parcels in view",
            "pid": "",
            "type": "cluster",
            "lat": sum(lat_values) / len(lat_values),
            "lng": sum(lng_values) / len(lng_values),
            "assessed": assessed_total,
            "prevAssessed": None,
            "change": None,
            "permitCount": permit_total,
            "units": unit_total,
            "permitValue": permit_value_total,
            "signalScore": min(100, int((permit_total * 8) + (permit_value_total / 1000000) + len(bucket))),
            "cluster": True,
            "clusterCount": len(bucket),
            "bounds": {
                "south": min(lat_values),
                "west": min(lng_values),
                "north": max(lat_values),
                "east": max(lng_values),
            },
        })
    clustered.sort(key=lambda item: (bool(item.get("cluster")), int(item.get("signalScore") or 0), int(item.get("permitValue") or 0)), reverse=True)
    return clustered[:limit]


def _map_points(
    *,
    q: str | None,
    municipality: str | None,
    property_class: str | None,
    layers: str | None,
    assessment_band: str | None,
    activity_after: str | None,
    min_permits: int,
    min_assessed: int,
    min_units: int,
    limit: int,
    bbox: str | None,
    zoom: int | None,
    cluster: bool,
) -> dict[str, object]:
    capped_limit = max(1, min(int(limit or 500), 2000))
    parsed_bbox = _parse_bbox(bbox)
    if not db.database_ready():
        return {"count": 0, "total_matches": 0, "results": [], "stats": {}, "source": {"mode": "sample", "note": "Property data is temporarily unavailable. Please try again shortly."}}

    lat_num = _clean_num("lat")
    lon_num = _clean_num("lon")
    with db.connection() as con:
        if not _table_exists(con, "property_intelligence"):
            return {"count": 0, "total_matches": 0, "results": [], "stats": {}, "source": {"mode": "sample", "note": "property_intelligence table is not available."}}

        where_parts = [
            "NULLIF(lat, '') IS NOT NULL",
            "NULLIF(lon, '') IS NOT NULL",
            f"{lat_num} BETWEEN 43.0 AND 47.5",
            f"{lon_num} BETWEEN -67.0 AND -59.0",
        ]
        params: list[Any] = []
        if q and q.strip():
            clause, search_params = linked_property_search_clause(con, q)
            where_parts.append(clause)
            params.extend(search_params)
        if municipality and municipality.strip() and municipality != "all":
            like = f"%{municipality.strip()}%"
            where_parts.append("(COALESCE(municipal_unit, '') ILIKE %s OR COALESCE(community, '') ILIKE %s OR COALESCE(county, '') ILIKE %s)")
            params.extend([like, like, like])
        if property_class and property_class.strip() and property_class != "all":
            where_parts.append("COALESCE(inferred_property_class, '') = %s")
            params.append(property_class.strip())
        unit_expr = "(" + _clean_num("COALESCE(NULLIF(residential_living_units, ''), NULLIF(commercial_living_units, ''), '0')") + ")::bigint"
        assessment_expr = _clean_num("COALESCE(NULLIF(assessed_value, ''), NULLIF(taxable_assessed_value, ''), '0')")
        permit_count_expr = "(" + _clean_num("COALESCE(NULLIF(permit_count, ''), '0')") + ")::bigint"
        permit_value_expr = _clean_num("COALESCE(NULLIF(permit_value_sum, ''), '0')")
        if min_permits > 0:
            where_parts.append(f"{permit_count_expr} >= %s")
            params.append(min_permits)
        if min_assessed > 0:
            where_parts.append(f"{assessment_expr} >= %s")
            params.append(min_assessed)
        if min_units > 0:
            where_parts.append(f"{unit_expr} >= %s")
            params.append(min_units)
        if assessment_band and assessment_band not in {"all", ""}:
            bands = {
                "under_500k": (None, 500000),
                "500k_1m": (500000, 1000000),
                "1m_3m": (1000000, 3000000),
                "3m_plus": (3000000, None),
            }
            if assessment_band not in bands:
                raise HTTPException(status_code=400, detail="assessment_band must be one of all, under_500k, 500k_1m, 1m_3m, 3m_plus")
            low, high = bands[assessment_band]
            if low is not None:
                where_parts.append(f"{assessment_expr} >= %s")
                params.append(low)
            if high is not None:
                where_parts.append(f"{assessment_expr} < %s")
                params.append(high)
        if activity_after:
            where_parts.append("COALESCE(latest_permit_date, '') >= %s")
            params.append(activity_after)
        layer_values = {part.strip() for part in (layers or "").split(",") if part.strip()}
        if layer_values and "all" not in layer_values and "parcels" not in layer_values:
            allowed_layers = {"permits", "high_units", "commercial", "assessment", "recent"}
            unknown_layers = layer_values - allowed_layers
            if unknown_layers:
                raise HTTPException(status_code=400, detail=f"unknown map layers: {', '.join(sorted(unknown_layers))}")
            layer_clauses: list[str] = []
            if "permits" in layer_values:
                layer_clauses.append(f"{permit_count_expr} > 0")
            if "high_units" in layer_values:
                layer_clauses.append(f"{unit_expr} >= 10")
            if "commercial" in layer_values:
                layer_clauses.append("(LOWER(COALESCE(inferred_property_class, '')) LIKE '%%commercial%%' OR LOWER(COALESCE(inferred_property_class, '')) LIKE '%%mixed%%' OR LOWER(COALESCE(inferred_property_class, '')) LIKE '%%office%%' OR LOWER(COALESCE(inferred_property_class, '')) LIKE '%%retail%%' OR LOWER(COALESCE(inferred_property_class, '')) LIKE '%%industrial%%')")
            if "assessment" in layer_values:
                layer_clauses.append(f"{assessment_expr} >= 1000000")
            if "recent" in layer_values:
                layer_clauses.append("COALESCE(latest_permit_date, '') >= COALESCE(NULLIF(%s, ''), '2025-01-01')")
                params.append(activity_after or "2025-01-01")
            if layer_clauses:
                where_parts.append("(" + " OR ".join(layer_clauses) + ")")
        if parsed_bbox:
            south, west, north, east = parsed_bbox
            # psycopg binds Python floats as float8. Without explicit numeric
            # bounds PostgreSQL casts the indexed expression to float8 too,
            # defeating idx_pi_lat_lon_num and scanning the province per pan.
            where_parts.append(f"{lat_num} BETWEEN %s::numeric AND %s::numeric")
            where_parts.append(f"{lon_num} BETWEEN %s::numeric AND %s::numeric")
            params.extend([south, north, west, east])
        where = "WHERE " + " AND ".join(where_parts)

        # total_matches comes from the stats row below; a separate COUNT(*)
        # would re-run the identical WHERE over the same rows.
        stat_row = con.execute(
            f"""
            SELECT
                COUNT(*) AS row_count,
                SUM({permit_count_expr}) AS permit_total,
                SUM({unit_expr}) AS unit_total,
                AVG({lat_num}) AS center_lat,
                AVG({lon_num}) AS center_lng,
                MAX({assessment_expr}) AS top_assessment,
                SUM(CASE WHEN {permit_count_expr} > 0 THEN 1 ELSE 0 END) AS permit_parcels,
                SUM(CASE WHEN {unit_expr} >= 10 THEN 1 ELSE 0 END) AS high_unit_projects,
                SUM(CASE WHEN LOWER(COALESCE(inferred_property_class, '')) LIKE '%%commercial%%' OR LOWER(COALESCE(inferred_property_class, '')) LIKE '%%mixed%%' OR LOWER(COALESCE(inferred_property_class, '')) LIKE '%%office%%' OR LOWER(COALESCE(inferred_property_class, '')) LIKE '%%retail%%' OR LOWER(COALESCE(inferred_property_class, '')) LIKE '%%industrial%%' THEN 1 ELSE 0 END) AS commercial_activity,
                SUM(CASE WHEN {assessment_expr} >= 1000000 THEN 1 ELSE 0 END) AS assessment_signals,
                SUM(CASE WHEN COALESCE(latest_permit_date, '') >= '2025-01-01' THEN 1 ELSE 0 END) AS recent_activity,
                SUM(CASE WHEN {assessment_expr} < 500000 THEN 1 ELSE 0 END) AS assessed_under_500k,
                SUM(CASE WHEN {assessment_expr} >= 500000 AND {assessment_expr} < 1000000 THEN 1 ELSE 0 END) AS assessed_500k_1m,
                SUM(CASE WHEN {assessment_expr} >= 1000000 AND {assessment_expr} < 3000000 THEN 1 ELSE 0 END) AS assessed_1m_3m,
                SUM(CASE WHEN {assessment_expr} >= 3000000 THEN 1 ELSE 0 END) AS assessed_3m_plus
            FROM property_intelligence
            {where}
            """,
            params,
        ).fetchone()
        class_rows = con.execute(
            f"""
            SELECT COALESCE(NULLIF(inferred_property_class, ''), 'unknown') AS class_name, COUNT(*) AS count
            FROM property_intelligence
            {where}
            GROUP BY class_name
            ORDER BY count DESC
            LIMIT 8
            """,
            params,
        ).fetchall()
        rows = con.execute(
            f"""
            SELECT aan, pid, civic_address, community, municipal_unit, county, assessed_value,
                   taxable_assessed_value, land_acres, residential_living_units, residential_sqft,
                   commercial_total_sqft, commercial_living_units, permit_count, permit_value_sum,
                   latest_permit_date, latest_sale_date, latest_sale_price, inferred_property_class,
                   lat, lon, enrichment_sources
            FROM property_intelligence
            {where}
            ORDER BY
                CASE WHEN COALESCE(civic_address, '') ~ '[A-Za-z]' THEN 1 ELSE 0 END DESC,
                ({permit_count_expr} * 100000000)
                + {permit_value_expr}
                + ({assessment_expr} / 20) DESC
            LIMIT %s
            """,
            [*params, min(5000, capped_limit * 5) if cluster else capped_limit],
        ).fetchall()
    total_matches = int(stat_row["row_count"] or 0) if stat_row else 0

    results = []
    for row in rows:
        item = _property_row_to_api(dict(row))
        item["permitValue"] = _int_value(row["permit_value_sum"]) or 0
        item["latestSaleDate"] = row["latest_sale_date"] or None
        item["latestSalePrice"] = _int_value(row["latest_sale_price"])
        item["signalScore"] = min(100, int((item["permitCount"] * 12) + (item["assessed"] / 250000) + ((item["permitValue"] or 0) / 1000000)))
        results.append(item)

    stats = {
        "row_count": int(stat_row["row_count"] or 0) if stat_row else 0,
        "permit_total": int(stat_row["permit_total"] or 0) if stat_row else 0,
        "unit_total": int(stat_row["unit_total"] or 0) if stat_row else 0,
        "center_lat": float(stat_row["center_lat"] or 44.65) if stat_row else 44.65,
        "center_lng": float(stat_row["center_lng"] or -63.57) if stat_row else -63.57,
        "top_assessment": int(stat_row["top_assessment"] or 0) if stat_row else 0,
        "classes": [{"name": row["class_name"], "count": int(row["count"])} for row in class_rows],
        "layers": {
            "parcels": int(stat_row["row_count"] or 0) if stat_row else 0,
            "permits": int(stat_row["permit_parcels"] or 0) if stat_row else 0,
            "high_units": int(stat_row["high_unit_projects"] or 0) if stat_row else 0,
            "commercial": int(stat_row["commercial_activity"] or 0) if stat_row else 0,
            "assessment": int(stat_row["assessment_signals"] or 0) if stat_row else 0,
            "recent": int(stat_row["recent_activity"] or 0) if stat_row else 0,
        },
        "assessment_bands": [
            {"name": "under_500k", "label": "Under $500K", "count": int(stat_row["assessed_under_500k"] or 0) if stat_row else 0},
            {"name": "500k_1m", "label": "$500K-$1M", "count": int(stat_row["assessed_500k_1m"] or 0) if stat_row else 0},
            {"name": "1m_3m", "label": "$1M-$3M", "count": int(stat_row["assessed_1m_3m"] or 0) if stat_row else 0},
            {"name": "3m_plus", "label": "$3M+", "count": int(stat_row["assessed_3m_plus"] or 0) if stat_row else 0},
        ],
    }
    payload_results = _cluster_map_points(results, zoom=zoom, limit=capped_limit) if cluster else results
    return {
        "count": len(payload_results),
        "total_matches": total_matches,
        "filters": {
            "q": q,
            "municipality": municipality or "all",
            "property_class": property_class or "all",
            "layers": sorted(layer_values),
            "assessment_band": assessment_band or "all",
            "activity_after": activity_after,
            "min_permits": min_permits,
            "min_assessed": min_assessed,
            "min_units": min_units,
            "limit": capped_limit,
            "bbox": bbox,
            "zoom": zoom,
            "cluster": cluster,
        },
        "stats": stats,
        "results": payload_results,
        "source": {
            "mode": "postgres",
            "note": "Map results combine PVSC, permit, tax, civic, and municipal records. Verify against official source records before reliance.",
            "disclaimer": DISCLAIMER_TEXT,
        },
    }


def _arcgis_query_geojson(params: dict[str, object]) -> dict[str, object]:
    raise HTTPException(status_code=503, detail="Live parcel geometry is disabled in this self-hosting profile.")


# The NSPRD parcel fabric changes rarely, so identical viewport queries are served from
# memory instead of re-hitting the provincial ArcGIS server on every map pan.
_NSPRD_QUERY_CACHE_TTL_SECONDS = 6 * 3600
# Each cached viewport payload can run to a few MB of GeoJSON, so this cap is
# a RAM budget (~64 × ~3MB ≈ 200MB worst case), not a hit-rate tuning knob.
_NSPRD_QUERY_CACHE_MAX_ENTRIES = 64
_nsprd_query_cache: OrderedDict[str, tuple[float, dict[str, object]]] = OrderedDict()


def _arcgis_query_geojson_cached(params: dict[str, object]) -> dict[str, object]:
    key = urlencode(sorted((str(k), str(v)) for k, v in params.items()))
    now = time.monotonic()
    cached = _nsprd_query_cache.get(key)
    if cached and now - cached[0] < _NSPRD_QUERY_CACHE_TTL_SECONDS:
        _nsprd_query_cache.move_to_end(key)
        return cached[1]
    payload = _arcgis_query_geojson(params)
    if "error" not in payload:
        _nsprd_query_cache[key] = (now, payload)
        _nsprd_query_cache.move_to_end(key)
        while len(_nsprd_query_cache) > _NSPRD_QUERY_CACHE_MAX_ENTRIES:
            _nsprd_query_cache.popitem(last=False)
    return payload



def _parcel_signal_category(record: dict[str, object]) -> str:
    if int(record.get("units") or 0) >= 10:
        return "high_units"
    if int(record.get("permitCount") or 0) > 0:
        return "permits"
    if str(record.get("type") or "").lower().find("commercial") >= 0:
        return "commercial"
    if int(record.get("assessed") or 0) >= 1000000:
        return "assessment"
    if str(record.get("latestPermitDate") or "") >= "2025-01-01":
        return "recent"
    return "record"


def _signal_from_property_row(raw: dict[str, Any]) -> dict[str, object]:
    signal = _property_row_to_api(raw)
    signal["permitValue"] = _int_value(raw.get("permit_value_sum")) or 0
    signal["latestSaleDate"] = raw.get("latest_sale_date") or None
    signal["latestSalePrice"] = _int_value(raw.get("latest_sale_price"))
    signal["signalScore"] = min(100, int((int(signal.get("permitCount") or 0) * 12) + (int(signal.get("assessed") or 0) / 250000) + ((signal.get("permitValue") or 0) / 1000000)))
    signal["signalCategory"] = _parcel_signal_category(signal)
    return signal


def _property_signals_by_pid(pids: list[str]) -> dict[str, dict[str, object]]:
    clean_pids = sorted({str(pid).strip() for pid in pids if str(pid or "").strip()})
    if not clean_pids or not db.database_ready():
        return {}
    with db.connection() as con:
        if not _table_exists(con, "property_intelligence"):
            return {}
        columns = _table_columns(con, "property_intelligence")
        if "pid" not in columns:
            return {}
        placeholders = ",".join("%s" for _ in clean_pids)
        rows = con.execute(f"SELECT * FROM property_intelligence WHERE pid IN ({placeholders})", clean_pids).fetchall()
    signals: dict[str, dict[str, object]] = {}
    for row in rows:
        raw = dict(row)
        signals[str(raw.get("pid") or "").strip()] = _signal_from_property_row(raw)
    return signals


def _geometry_points(geometry: dict[str, Any]) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    def visit(node: Any) -> None:
        if not isinstance(node, list):
            return
        if len(node) >= 2 and isinstance(node[0], (int, float)) and isinstance(node[1], (int, float)):
            points.append((float(node[0]), float(node[1])))
            return
        for child in node:
            visit(child)
    visit(geometry.get("coordinates"))
    return points


def _point_in_ring(lon: float, lat: float, ring: list[Any]) -> bool:
    inside = False
    j = len(ring) - 1
    for i, point in enumerate(ring):
        prev = ring[j]
        j = i
        if not (isinstance(point, list) and isinstance(prev, list) and len(point) >= 2 and len(prev) >= 2):
            continue
        xi, yi = float(point[0]), float(point[1])
        xj, yj = float(prev[0]), float(prev[1])
        intersects = ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi)
        if intersects:
            inside = not inside
    return inside


def _point_in_polygon_geometry(lon: float, lat: float, geometry: dict[str, Any]) -> bool:
    coords = geometry.get("coordinates")
    geom_type = geometry.get("type")
    polygons = [coords] if geom_type == "Polygon" else coords if geom_type == "MultiPolygon" else []
    if not isinstance(polygons, list):
        return False
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            continue
        outer = polygon[0]
        holes = polygon[1:]
        if isinstance(outer, list) and _point_in_ring(lon, lat, outer):
            if not any(isinstance(hole, list) and _point_in_ring(lon, lat, hole) for hole in holes):
                return True
    return False


def _feature_bounds(feature: dict[str, Any]) -> tuple[float, float, float, float] | None:
    geometry = feature.get("geometry") if isinstance(feature, dict) else None
    if not isinstance(geometry, dict):
        return None
    points = _geometry_points(geometry)
    if not points:
        return None
    lons = [point[0] for point in points]
    lats = [point[1] for point in points]
    return min(lats), min(lons), max(lats), max(lons)


def _spatial_bridge_signal(raw: dict[str, Any], pid: str) -> dict[str, object]:
    signal = _signal_from_property_row(raw)
    signal["pid"] = pid
    signal["source"] = f"{signal.get('source')},nsprd_spatial_pid_bridge"
    signal["unitSource"] = signal.get("unitSource") or "PVSC point-in-parcel spatial match"
    signal["spatialPidBridge"] = True
    signal["spatialBridgeAAN"] = raw.get("aan")
    return signal


# Point-in-polygon matches are persisted so each PID pays the ray-cast cost once,
# then resolves via an indexed lookup on every later map request. Misses are also
# recorded (empty aan) with a shorter TTL so newly ingested points get re-checked.
_SPATIAL_BRIDGE_TABLE = "nsprd_spatial_pid_bridge"
_SPATIAL_BRIDGE_MISS_TTL = timedelta(hours=24)


def _load_spatial_bridge(con: Any, pids: list[str]) -> dict[str, str]:
    """PID -> AAN ('' for a still-fresh known miss) for previously resolved parcels."""
    if not pids:
        return {}
    try:
        # The bridge table is provisioned by the schema/migration; this idempotent
        # DDL only bootstraps an otherwise-empty database.
        con.execute(
            f"CREATE TABLE IF NOT EXISTS {_SPATIAL_BRIDGE_TABLE} (pid TEXT PRIMARY KEY, aan TEXT DEFAULT '', matched_at TEXT)"
        )
        placeholders = ",".join("%s" for _ in pids)
        rows = con.execute(
            f"SELECT pid, aan, matched_at FROM {_SPATIAL_BRIDGE_TABLE} WHERE pid IN ({placeholders})", pids
        ).fetchall()
    except Exception:  # pragma: no cover - read-only database falls back to per-request matching.
        return {}
    miss_cutoff = (datetime.now(UTC) - _SPATIAL_BRIDGE_MISS_TTL).isoformat()
    bridge: dict[str, str] = {}
    for row in rows:
        pid = str(row["pid"])
        aan = str(row["aan"] or "")
        if not aan and str(row["matched_at"] or "") < miss_cutoff:
            continue
        bridge[pid] = aan
    return bridge


def _persist_spatial_bridge(con: Any, resolved: dict[str, str]) -> None:
    if not resolved:
        return
    stamp = datetime.now(UTC).isoformat()
    try:
        with con.cursor() as cur:
            cur.executemany(
                f"INSERT INTO {_SPATIAL_BRIDGE_TABLE} (pid, aan, matched_at) VALUES (%s, %s, %s) "
                "ON CONFLICT (pid) DO UPDATE SET aan = excluded.aan, matched_at = excluded.matched_at",
                [(pid, aan, stamp) for pid, aan in resolved.items()],
            )
    except Exception:  # pragma: no cover - read-only database falls back to per-request matching.
        pass


def _property_signals_by_geometry(features: list[dict[str, Any]], linked_pids: set[str], parsed_bbox: tuple[float, float, float, float] | None, *, con: Any = None) -> dict[str, dict[str, object]]:
    unlinked_features = []
    for feature in features:
        props = feature.get("properties") or {}
        pid = str(props.get("PID") or "").strip()
        if not pid or pid in linked_pids:
            continue
        feature_bounds = _feature_bounds(feature)
        if feature_bounds:
            unlinked_features.append((pid, feature, feature_bounds))
    if not unlinked_features or (con is None and not db.database_ready()):
        return {}

    geometry_signals: dict[str, dict[str, object]] = {}
    # Detail lookups already hold a connection; reuse it so concurrent cold
    # lookups cannot exhaust the pool while each waits for a second connection.
    with nullcontext(con) if con is not None else db.connection() as con:
        if not _table_exists(con, "property_intelligence"):
            return {}
        bridge = _load_spatial_bridge(con, [pid for pid, _, _ in unlinked_features])
        used_aans: set[str] = set()

        bridged_aans = sorted({aan for aan in bridge.values() if aan})
        rows_by_aan: dict[str, dict[str, Any]] = {}
        if bridged_aans:
            placeholders = ",".join("%s" for _ in bridged_aans)
            for row in con.execute(f"SELECT * FROM property_intelligence WHERE aan IN ({placeholders})", bridged_aans).fetchall():
                raw = dict(row)
                rows_by_aan[str(raw.get("aan") or "")] = raw

        pending: list[tuple[str, dict[str, Any], tuple[float, float, float, float]]] = []
        for pid, feature, feature_bounds in unlinked_features:
            if pid in bridge:
                aan = bridge[pid]
                raw = rows_by_aan.get(aan) if aan else None
                if raw and aan not in used_aans:
                    geometry_signals[pid] = _spatial_bridge_signal(raw, pid)
                    used_aans.add(aan)
                continue
            pending.append((pid, feature, feature_bounds))
        if not pending:
            return geometry_signals

        pending_bounds = [item[2] for item in pending]
        if parsed_bbox:
            south, west, north, east = parsed_bbox
        else:
            south = min(item[0] for item in pending_bounds)
            west = min(item[1] for item in pending_bounds)
            north = max(item[2] for item in pending_bounds)
            east = max(item[3] for item in pending_bounds)
        # Small pad catches source point precision sitting just outside a simplified polygon at lower zooms.
        pad = 0.0003
        params = [south - pad, north + pad, west - pad, east + pad]
        rows = con.execute(
            f"""
            SELECT *
            FROM property_intelligence
            WHERE NULLIF(lat, '') IS NOT NULL
              AND NULLIF(lon, '') IS NOT NULL
              AND {_num('lat')} BETWEEN %s AND %s
              AND {_num('lon')} BETWEEN %s AND %s
            ORDER BY
              CASE WHEN COALESCE(pid, '') = '' THEN 0 ELSE 1 END,
              {_num("COALESCE(NULLIF(assessed_value, ''), NULLIF(taxable_assessed_value, ''), '0')")} DESC
            LIMIT 8000
            """,
            params,
        ).fetchall()

        candidates = []
        for row in rows:
            raw = dict(row)
            lat_value = _float_value(raw.get("lat"))
            lon_value = _float_value(raw.get("lon"))
            if lat_value is None or lon_value is None:
                continue
            candidates.append((lon_value, lat_value, raw))

        resolved: dict[str, str] = {}
        for pid, feature, (fsouth, fwest, fnorth, feast) in pending:
            geometry = feature.get("geometry")
            if not isinstance(geometry, dict):
                continue
            best: dict[str, Any] | None = None
            best_score = -1
            for lon_value, lat_value, raw in candidates:
                if raw.get("aan") in used_aans:
                    continue
                if not (fsouth - pad <= lat_value <= fnorth + pad and fwest - pad <= lon_value <= feast + pad):
                    continue
                if not _point_in_polygon_geometry(lon_value, lat_value, geometry):
                    continue
                units = _int_value(raw.get("residential_living_units")) or _int_value(raw.get("commercial_living_units")) or 0
                permits = _int_value(raw.get("permit_count")) or 0
                assessed = _int_value(raw.get("assessed_value")) or _int_value(raw.get("taxable_assessed_value")) or 0
                score = units * 100000000 + permits * 1000000 + assessed
                if score > best_score:
                    best = raw
                    best_score = score
            if best:
                geometry_signals[pid] = _spatial_bridge_signal(best, pid)
                aan = str(best.get("aan") or "")
                resolved[pid] = aan
                if aan:
                    used_aans.add(aan)
            else:
                resolved[pid] = ""
        _persist_spatial_bridge(con, resolved)
    return geometry_signals


# NSPRD MapServer returns at most ~2000 features per query; larger budgets are paged
# with resultOffset and fetched concurrently so mid-zoom viewports fill in one round trip.
_NSPRD_PAGE_SIZE = 2000
_NSPRD_MAX_PAGES = 4


# Local PostGIS mirror of the NSPRD parcel fabric (scripts/nsprd_parcel_sync.py).
# Presence is re-checked on a TTL so a freshly harvested table is picked up
# without a restart, while the common case stays one dict lookup.
_NSPRD_LOCAL_CHECK_TTL_SECONDS = 300.0
_nsprd_local_ready_cache: dict[str, tuple[float, bool]] = {}


def _nsprd_local_ready(con: Any) -> bool:
    schema = _current_schema(con)
    now = time.monotonic()
    cached = _nsprd_local_ready_cache.get(schema)
    if cached and (now - cached[0]) < _NSPRD_LOCAL_CHECK_TTL_SECONDS:
        return cached[1]
    ready = False
    try:
        if _table_exists(con, "nsprd_parcels"):
            ready = con.execute("SELECT 1 FROM nsprd_parcels LIMIT 1").fetchone() is not None
    except Exception:
        ready = False
    _nsprd_local_ready_cache[schema] = (now, ready)
    return ready


def _local_parcel_features(
    *,
    parsed_bbox: tuple[float, float, float, float] | None,
    q: str | None,
    limit: int,
    zoom: int | None,
) -> list[dict[str, Any]] | None:
    """Viewport parcels from the local PostGIS mirror; None → use live ArcGIS."""
    if not db.database_ready():
        return None
    try:
        with db.connection() as con:
            if not _nsprd_local_ready(con):
                return None
            where_parts: list[str] = ["geom IS NOT NULL"]
            params: list[Any] = []
            if parsed_bbox:
                south, west, north, east = parsed_bbox
                where_parts.append("geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)")
                params.extend([west, south, east, north])
            if q and q.strip():
                if re.fullmatch(r"\d{8}", q.strip()):
                    where_parts.append("pid = %s")
                    params.append(q.strip())
                else:
                    where_parts.append("pid ILIKE %s")
                    params.append(f"%{q.strip()}%")
            # Same generalization ladder the live path requests through
            # maxAllowableOffset, so switching sources does not change detail;
            # zoom <= 10 gets an extra-coarse tier because parcels there are a
            # few pixels wide and vertex detail is pure payload.
            if zoom is None or zoom >= 15:
                tolerance = 0.0
            elif zoom >= 13:
                tolerance = 0.00008
            elif zoom >= 11:
                tolerance = 0.0002
            else:
                tolerance = 0.001
            geom_expr = "ST_SimplifyPreserveTopology(geom, %s)" if tolerance else "geom"
            geom_params = [tolerance] if tolerance else []
            # ~1m coordinate precision is plenty when a pixel spans 70m+.
            precision = 5 if zoom is not None and zoom <= 11 else 6
            # A viewport can hold far more parcels than the budget, so which
            # subset we return decides whether the map looks populated:
            #  - zoomed out, the largest parcels first paints the most ground
            #    (an objectid slice reads as an empty map);
            #  - mid zoom, nearest-to-centre first fills a contiguous patch
            #    around what the user is looking at, extending as they pan.
            order_params: list[Any] = []
            if parsed_bbox and zoom is not None and zoom <= 11:
                order_by = "shape_area DESC NULLS LAST"
            elif parsed_bbox:
                south, west, north, east = parsed_bbox
                order_by = "geom <-> ST_SetSRID(ST_MakePoint(%s, %s), 4326)"
                order_params = [(west + east) / 2, (south + north) / 2]
            else:
                order_by = "objectid"
            rows = con.execute(
                f"""
                SELECT objectid, pid, dxf_layer, source_id, filename, updat_date, shape_area, shape_len,
                       ST_AsGeoJSON({geom_expr}, {precision}) AS geometry_json
                FROM nsprd_parcels
                WHERE {' AND '.join(where_parts)}
                ORDER BY {order_by}
                LIMIT %s
                """,
                [*geom_params, *params, *order_params, limit],
            ).fetchall()
    except Exception:
        return None
    features: list[dict[str, Any]] = []
    for row in rows:
        try:
            geometry = json.loads(row["geometry_json"])
        except (TypeError, ValueError):
            continue
        features.append({
            "type": "Feature",
            "id": row["objectid"],
            "properties": {
                "OBJECTID": row["objectid"],
                "PID": row["pid"],
                "DXF_LAYER": row["dxf_layer"],
                "SOURCE_ID": row["source_id"],
                "FILENAME": row["filename"],
                "UPDAT_DATE": row["updat_date"],
                "SHAPE.AREA": row["shape_area"],
                "SHAPE.LEN": row["shape_len"],
            },
            "geometry": geometry,
        })
    return features


def _map_parcel_polygons(*, bbox: str | None, q: str | None, limit: int, zoom: int | None) -> dict[str, object]:
    capped_limit = max(1, min(int(limit or 500), _NSPRD_PAGE_SIZE * _NSPRD_MAX_PAGES))
    parsed_bbox = _parse_bbox(bbox)
    local_features = _local_parcel_features(parsed_bbox=parsed_bbox, q=q, limit=capped_limit, zoom=zoom)
    if local_features is not None:
        features = local_features
        source_note = {
            "mode": "nsprd_postgis_mirror",
            "name": "Nova Scotia Property Records Database parcel boundaries (local mirror)",
            "note": "Parcel boundaries are served from a local PostGIS mirror of Service Nova Scotia's NSPRD parcel polygon layer, refreshed on the data pipeline schedule and keyed by PID for province-wide ViewPoint-style parcel layout context. Verify boundaries and accounts against the official source before reliance.",
            "disclaimer": DISCLAIMER_TEXT,
        }
        return _parcel_feature_payload(features, bbox=bbox, q=q, capped_limit=capped_limit, zoom=zoom, source_note=source_note, parsed_bbox=parsed_bbox)
    where = "1=1"
    if q and q.strip():
        token = q.strip().replace("'", "''")
        where = f"PID LIKE '%{token}%'"
    page_size = min(capped_limit, _NSPRD_PAGE_SIZE)
    page_count = min(_NSPRD_MAX_PAGES, (capped_limit + page_size - 1) // page_size)
    params: dict[str, object] = {
        "f": "geojson",
        "where": where,
        "outFields": "OBJECTID,PID,UPDAT_DATE,DXF_LAYER,SOURCE_ID,FILENAME,SHAPE.AREA,SHAPE.LEN",
        "returnGeometry": "true",
        "outSR": "4326",
        "resultRecordCount": page_size,
    }
    if parsed_bbox:
        south, west, north, east = parsed_bbox
        params.update({
            "geometry": f"{west},{south},{east},{north}",
            "geometryType": "esriGeometryEnvelope",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
        })
    params["geometryPrecision"] = 6
    if zoom is not None and zoom < 15:
        params["maxAllowableOffset"] = 0.00008 if zoom >= 13 else 0.0002

    def _fetch_page(index: int) -> dict[str, object]:
        page_params = dict(params)
        if index:
            page_params["resultOffset"] = index * page_size
        return _arcgis_query_geojson_cached(page_params)

    if page_count == 1:
        payloads = [_fetch_page(0)]
    else:
        with ThreadPoolExecutor(max_workers=page_count) as pool:
            payloads = list(pool.map(_fetch_page, range(page_count)))
    features: list[dict[str, Any]] = []
    seen_feature_ids: set[object] = set()
    for page_payload in payloads:
        if "error" in page_payload:
            raise HTTPException(status_code=502, detail=str(page_payload["error"].get("message") or "HRM parcel polygon query failed."))
        page_features = page_payload.get("features") or []
        for feature in page_features:
            props = (feature.get("properties") or {}) if isinstance(feature, dict) else {}
            # Dedup guards against servers that ignore resultOffset and resend page one.
            feature_id = props.get("OBJECTID") or (str(props.get("PID") or ""), str(props.get("SOURCE_ID") or ""))
            if feature_id in seen_feature_ids:
                continue
            seen_feature_ids.add(feature_id)
            features.append(feature)
        if len(page_features) < page_size:
            break
    source_note = {
        "mode": "nsprd_arcgis_live",
        "name": "Nova Scotia Property Records Database parcel boundaries",
        "note": "Parcel boundaries are loaded live from Service Nova Scotia's NSPRD parcel polygon ArcGIS layer and keyed by PID for province-wide ViewPoint-style parcel layout context. Verify boundaries and accounts against the official source before reliance.",
        "disclaimer": DISCLAIMER_TEXT,
    }
    return _parcel_feature_payload(features, bbox=bbox, q=q, capped_limit=capped_limit, zoom=zoom, source_note=source_note, parsed_bbox=parsed_bbox)


def _parcel_feature_payload(
    features: list[dict[str, Any]],
    *,
    bbox: str | None,
    q: str | None,
    capped_limit: int,
    zoom: int | None,
    source_note: dict[str, str],
    parsed_bbox: tuple[float, float, float, float] | None,
) -> dict[str, object]:
    features = features[:capped_limit]
    pids = [str((feature.get("properties") or {}).get("PID") or "").strip() for feature in features if isinstance(feature, dict)]
    signals = _property_signals_by_pid(pids)
    spatial_signals = _property_signals_by_geometry([feature for feature in features if isinstance(feature, dict)], set(signals), parsed_bbox)
    signals.update(spatial_signals)
    enriched_features = []
    signal_counts = {"records": 0, "permits": 0, "high_units": 0, "commercial": 0, "assessment": 0, "recent": 0}
    for feature in features:
        if not isinstance(feature, dict):
            continue
        props = dict(feature.get("properties") or {})
        pid = str(props.get("PID") or "").strip()
        signal = signals.get(pid)
        if signal:
            props["PARCELSIGNAL"] = signal
            signal_counts["records"] += 1
            if signal.get("spatialPidBridge"):
                signal_counts["spatial"] = int(signal_counts.get("spatial", 0)) + 1
            if int(signal.get("permitCount") or 0) > 0:
                signal_counts["permits"] += 1
            if int(signal.get("units") or 0) >= 10:
                signal_counts["high_units"] += 1
            if "commercial" in str(signal.get("type") or "").lower():
                signal_counts["commercial"] += 1
            if int(signal.get("assessed") or 0) >= 1000000:
                signal_counts["assessment"] += 1
            if str(signal.get("latestPermitDate") or "") >= "2025-01-01":
                signal_counts["recent"] += 1
        enriched = dict(feature)
        enriched["properties"] = props
        enriched_features.append(enriched)
    return {
        "type": "FeatureCollection",
        "count": len(enriched_features),
        "signal_counts": signal_counts,
        "features": enriched_features,
        "filters": {"bbox": bbox, "q": q, "limit": capped_limit, "zoom": zoom},
        "source": source_note,
    }

def _property_row_to_api(row: dict[str, Any]) -> dict[str, object]:
    assessed = _int_value(row.get("assessed_value")) or _int_value(row.get("taxable_assessed_value")) or 0
    prev_assessed = _int_value(row.get("previous_assessed_value"))
    change_pct = round((assessed - prev_assessed) / prev_assessed * 100, 1) if prev_assessed and assessed else None
    residential_units = _int_value(row.get("residential_living_units"))
    commercial_units = _int_value(row.get("commercial_living_units"))
    units_available = row.get("residential_living_units") not in (None, "") or row.get("commercial_living_units") not in (None, "")
    units = residential_units if residential_units is not None else commercial_units if commercial_units is not None else 0
    unit_source = "PVSC residential dwelling characteristics" if residential_units is not None else "PVSC commercial building characteristics" if commercial_units is not None else None
    building_area = _int_value(row.get("residential_sqft")) or _int_value(row.get("commercial_total_sqft")) or 0
    year_built = _int_value(row.get("residential_year_built")) or _int_value(row.get("commercial_year_built")) or 0
    civic_address = str(row.get("civic_address") or "").strip()
    has_street_context = any(char.isalpha() for char in civic_address)
    display_address = civic_address if has_street_context else (f"PID {row['pid']}" if row.get("pid") else f"AAN {row.get('aan') or 'unknown'}")
    if not has_street_context and row.get("community"):
        display_address = f"{display_address} · {row.get('community')}"
    return {
        "id": row.get("aan") or row.get("pid") or row.get("civic_address") or "property",
        "aan": row.get("aan") or None,
        "address": display_address or "Address unavailable",
        "pid": row.get("pid") or "",
        "municipality": row.get("municipal_unit") or row.get("county") or "",
        "community": row.get("community") or "",
        "type": row.get("inferred_property_class") or "unknown",
        "assessed": assessed,
        "prevAssessed": prev_assessed,
        "prevTaxYear": _int_value(row.get("previous_tax_year")),
        "change": change_pct,
        "lot": _float_value(row.get("land_acres")) or 0,
        "bldArea": building_area,
        "yearBuilt": year_built,
        "lat": _float_value(row.get("lat")) or 0,
        "lng": _float_value(row.get("lon")) or 0,
        "permitCount": _int_value(row.get("permit_count")) or 0,
        "planningAppCount": _int_value(row.get("planning_app_count")) or 0,
        "developmentAgreementCount": _int_value(row.get("development_agreement_count")) or 0,
        "latestPlanningAppDate": row.get("latest_planning_app_date"),
        "latestDevelopmentAgreementDate": row.get("latest_development_agreement_date"),
        "zoningCode": row.get("zoning_code"),
        "zoningName": row.get("zoning_name"),
        "zoningSource": row.get("zoning_source"),
        "landUse": {"code": row.get("land_use_code"), "description": row.get("land_use_description")} if row.get("land_use_code") or row.get("land_use_description") else None,
        "units": units,
        "unitsAvailable": units_available,
        "unitSource": unit_source,
        "salesCount": _int_value(row.get("sales_count")),
        "latestSalePrice": _int_value(row.get("latest_sale_price")),
        "latestSaleDate": row.get("latest_sale_date") or None,
        "latestSaleValidity": _validity_flags(row.get("latest_sale_validity")) + (["sale_predates_current_improvements"] if year_built and str(row.get("latest_sale_date") or "")[:4].isdigit() and int(str(row["latest_sale_date"])[:4]) < year_built else []),
        "isCapped": _flag_value(row.get("is_capped")),
        "capGap": _int_value(row.get("cap_gap")),
        "estimatedAnnualTax": _int_value(row.get("estimated_annual_tax")),
        "taxRateUsed": _float_value(row.get("tax_rate_used")),
        "taxRateYear": str(row.get("tax_rate_year") or "").strip() or None,
        "leasableArea": _int_value(row.get("commercial_leasable_area")),
        "permitValueSum": _int_value(row.get("permit_value_sum")),
        "bedrooms": _int_value(row.get("bedrooms")),
        "bathrooms": _float_value(row.get("bathrooms")),
        "constructionGrade": str(row.get("construction_grade") or "").strip() or None,
        "postalCode": str(row.get("postal_code") or "").strip() or None,
        "lastUpdated": max((str(x) for x in (row.get("latest_sale_date"), row.get("latest_permit_date"), row.get("pvsc_tax_year")) if x), default="Unknown"),
        # Machine-readable permit date (no display sentinel) for recency logic;
        # comparing "lastUpdated" instead would treat the "2026 PVSC roll"
        # fallback as newer than any cutoff and mark every permit-less parcel
        # as "recent". None when there is no permit date.
        "latestPermitDate": row.get("latest_permit_date") or None,
        "source": row.get("enrichment_sources") or "property_intelligence",
    }


def _int_value(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(str(value).replace(",", "")))
    except ValueError:
        return None


def _float_value(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value).replace(",", ""))
    except ValueError:
        return None


def _validity_flags(value: Any) -> list[str]:
    return [part.strip() for part in str(value or "").split(",") if part.strip()]


def _flag_value(value: Any) -> bool | None:
    text = str(value if value is not None else "").strip().lower()
    if text in {"1", "true"}:
        return True
    if text in {"0", "false"}:
        return False
    return None


def _json_attrs(value: Any) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _first_value(attrs: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if attrs.get(key) not in (None, ""):
            return attrs[key]
    return None


def _date_month(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit() and len(value.strip()) > 8):
        try:
            timestamp = float(value)
            if timestamp > 10_000_000_000:
                timestamp /= 1000
            return datetime.fromtimestamp(timestamp, tz=UTC).date().isoformat()[:7]
        except (OverflowError, ValueError, OSError):
            return None
    text = str(value).strip()
    if len(text) >= 7:
        return text[:7]
    return None


def _max_text(values: Iterable[Any]) -> str | None:
    present = [str(value) for value in values if value not in (None, "")]
    return max(present) if present else None


# The overview aggregate spans every ingestion table, so computing it live is
# multiple full-table reads (property_intelligence ~650k rows, cross_source
# ~10M) — enough to make a fresh login look like a 30s hang. The figures only
# change when the refresh pipeline republishes, so we precompute them once at
# refresh time into overview_stats (see rebuild_overview_stats) and serve that
# single row here. A short in-process TTL cache avoids even that one-row read on
# every request.
_OVERVIEW_CACHE_TTL_SECONDS = 300.0
_overview_cache: dict[str, tuple[float, dict[str, object]]] = {}

_OVERVIEW_STATS_DDL = """
CREATE TABLE IF NOT EXISTS overview_stats (
    id BIGINT PRIMARY KEY,
    payload TEXT NOT NULL,
    computed_at TEXT NOT NULL
)
"""


def _read_stored_overview(con: Any) -> dict[str, object] | None:
    if not _table_exists(con, "overview_stats"):
        return None
    row = con.execute("SELECT payload FROM overview_stats WHERE id = 1").fetchone()
    if not row or not row["payload"]:
        return None
    try:
        data = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _store_overview_stats(payload: dict[str, object]) -> None:
    with db.connection() as con:
        con.execute(_OVERVIEW_STATS_DDL)
        con.execute(
            """
            INSERT INTO overview_stats (id, payload, computed_at)
            VALUES (1, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                payload = excluded.payload,
                computed_at = excluded.computed_at
            """,
            (json.dumps(payload), _now_iso()),
        )


def rebuild_overview_stats() -> dict[str, object]:
    """Recompute the dashboard overview aggregate and persist it to overview_stats.

    Invoked by the refresh pipeline after ``pg_sync publish`` so logins read one
    precomputed row instead of scanning normalized_permits / property_intelligence
    / cross_source_records live. Spending tens of seconds here is fine; the login
    path must never pay that cost."""
    if not db.database_ready():
        raise RuntimeError("database not ready; cannot rebuild overview stats")
    payload = _compute_overview_payload()
    _store_overview_stats(payload)
    _overview_cache.clear()
    return payload


def _overview_payload() -> dict[str, object]:
    if not db.database_ready():
        return _empty_overview("sample", "Workspace data is temporarily unavailable. Please try again shortly.")

    now = time.monotonic()
    with db.connection() as con:
        schema_key = _current_schema(con)
        cached = _overview_cache.get(schema_key)
        if cached and (now - cached[0]) < _OVERVIEW_CACHE_TTL_SECONDS:
            return cached[1]
        stored = _read_stored_overview(con)

    if stored is not None:
        _overview_cache[schema_key] = (now, stored)
        return stored

    # Cold path: overview_stats has not been populated yet (fresh deploy before
    # the first refresh, or an empty database). Compute the heavy aggregate once,
    # persist it so every worker serves the stored row, and cache it locally.
    payload = _compute_overview_payload()
    try:
        _store_overview_stats(payload)
    except Exception:
        pass
    _overview_cache[schema_key] = (now, payload)
    return payload


def _compute_overview_payload() -> dict[str, object]:
    """Heavy live aggregation across every ingestion table.

    Runs offline at refresh time via rebuild_overview_stats(); online it is only
    the cold-start fallback before overview_stats is first populated. Keep the
    expensive aggregate SQL confined here — it must never sit on the login hot
    path (see _overview_payload)."""
    if not db.database_ready():
        return _empty_overview("sample", "Workspace data is temporarily unavailable. Please try again shortly.")

    with db.connection() as con:
        normalized_columns = _table_columns(con, "normalized_permits")
        property_columns = _table_columns(con, "property_intelligence")
        cross_columns = _table_columns(con, "cross_source_records")
        raw_columns = _table_columns(con, "raw_payload_pages")
        run_columns = _table_columns(con, "ingestion_runs")

        permit_count = 0
        normalized_permit_count = 0
        permit_value_total = 0
        monthly: dict[str, dict[str, int]] = {}
        latest_values: list[Any] = []

        if normalized_columns:
            row = con.execute(
                """
                SELECT
                    COUNT(*) AS permit_count,
                    SUM(COALESCE(permit_value, 0)) AS permit_value_total,
                    MAX(updated_at) AS latest_updated_at,
                    MAX(normalized_at) AS latest_normalized_at
                FROM normalized_permits
                """
            ).fetchone()
            normalized_permit_count = int(row["permit_count"] or 0)
            permit_count += normalized_permit_count
            permit_value_total += int(row["permit_value_total"] or 0)
            latest_values.extend([row["latest_updated_at"], row["latest_normalized_at"]])
            if {"issued_date", "permit_value"}.issubset(normalized_columns):
                for series_row in con.execute(
                    """
                    SELECT SUBSTR(issued_date, 1, 7) AS month,
                           COUNT(*) AS permit_count,
                           SUM(COALESCE(permit_value, 0)) AS permit_value
                    FROM normalized_permits
                    WHERE issued_date IS NOT NULL AND issued_date != ''
                    GROUP BY month
                    ORDER BY month
                    """
                ).fetchall():
                    month = series_row["month"]
                    if month:
                        bucket = monthly.setdefault(str(month), {"month": str(month), "permits": 0, "units": 0, "permit_value": 0})
                        bucket["permits"] += int(series_row["permit_count"] or 0)
                        bucket["permit_value"] += int(series_row["permit_value"] or 0)

        property_count = 0
        unit_total = 0
        high_signal_properties: list[dict[str, object]] = []
        if property_columns:
            unit_sources = [column for column in ("residential_living_units", "commercial_living_units") if column in property_columns]
            unit_nulls = ", ".join(f"NULLIF({column}, '')" for column in unit_sources)
            unit_expression = "(" + _num(f"COALESCE({unit_nulls}, '0')") + ")::bigint" if unit_sources else "0"
            property_permit_value_expression = "(" + _num("COALESCE(NULLIF(permit_value_sum, ''), '0')") + ")::bigint" if "permit_value_sum" in property_columns else "0"
            latest_permit_expression = "MAX(latest_permit_date)" if "latest_permit_date" in property_columns else "NULL"
            row = con.execute(
                f"""
                SELECT
                    COUNT(*) AS property_count,
                    SUM({unit_expression}) AS unit_total,
                    SUM({property_permit_value_expression}) AS permit_value_sum,
                    {latest_permit_expression} AS latest_permit_date
                FROM property_intelligence
                """
            ).fetchone()
            property_count = int(row["property_count"] or 0)
            unit_total += int(row["unit_total"] or 0)
            if permit_value_total == 0:
                permit_value_total = int(row["permit_value_sum"] or 0)
            latest_values.append(row["latest_permit_date"])

            select_cols = [
                "aan", "pid", "civic_address", "community", "municipal_unit", "county", "assessed_value",
                "taxable_assessed_value", "land_acres", "residential_living_units", "residential_year_built",
                "residential_sqft", "commercial_year_built", "commercial_total_sqft", "commercial_living_units",
                "permit_count", "latest_permit_date", "inferred_property_class", "lat", "lon", "enrichment_sources",
            ]
            permit_value_order = "(" + _num("COALESCE(NULLIF(permit_value_sum, ''), '0')") + ")::bigint DESC," if "permit_value_sum" in property_columns else ""
            permit_count_order = "(" + _num("COALESCE(NULLIF(permit_count, ''), '0')") + ")::bigint DESC," if "permit_count" in property_columns else ""
            assessment_order = "(" + _num("COALESCE(NULLIF(assessed_value, ''), NULLIF(taxable_assessed_value, ''), '0')") + ")::bigint DESC" if {"assessed_value", "taxable_assessed_value"} & property_columns else "1 DESC"
            selected_property_columns = [col for col in select_cols if col in property_columns]
            rows = con.execute(
                f"""
                SELECT {", ".join(selected_property_columns)}
                FROM property_intelligence
                ORDER BY
                    {permit_count_order}
                    {permit_value_order}
                    {assessment_order}
                LIMIT 8
                """
            ).fetchall()
            high_signal_properties = [_property_row_to_api({column: row[column] if column in row.keys() else None for column in select_cols}) for row in rows]

        if cross_columns:
            # Use indexed freshness metadata to keep overview queries bounded.
            try:
                cross_latest = con.execute("SELECT MAX(fetched_at) AS latest_fetched_at FROM cross_source_records").fetchone()
                if cross_latest:
                    latest_values.append(cross_latest["latest_fetched_at"])
            except Exception:
                pass

        schema = _db_schema(con)
        unit_series = _merged_unit_series(
            _unit_series_from_build_metrics(con, schema),
            _unit_series_from_development_permit_records(con, schema),
        )
        for month, units in unit_series.items():
            bucket = monthly.setdefault(month, {"month": month, "permits": 0, "units": 0, "permit_value": 0})
            bucket["units"] += units

        if raw_columns:
            latest_values.append(con.execute("SELECT MAX(fetched_at) AS value FROM raw_payload_pages WHERE status = 'succeeded'").fetchone()["value"])
        if run_columns:
            latest_values.append(con.execute("SELECT MAX(updated_at) AS value FROM ingestion_runs").fetchone()["value"])
        published_build = con.execute("SELECT MAX(recorded_at) FROM build_metrics").fetchone()[0] if "recorded_at" in schema.get("build_metrics", set()) else None

    contributed = bool(permit_count or property_count or unit_total or permit_value_total or high_signal_properties)
    payload = _empty_overview(
        "postgres" if contributed else "sample",
        "Overview figures reflect the latest available source updates." if contributed else "Overview figures are not available yet.",
    )
    payload.update(
        {
            "permit_count": permit_count,
            "property_count": property_count,
            "permit_value_total": permit_value_total,
            "unit_total": unit_total,
            "monthly_series": list(sorted(monthly.values(), key=lambda item: item["month"]))[-12:],
            "high_signal_properties": high_signal_properties,
            "latest_refresh": published_build or _max_text(latest_values),
            "unit_definitions": {
                "unit_total": "Sum of PVSC residential + commercial living units across all parcels.",
                "monthly_series.units": "Residential end-units on issued HRM building permits by issue month (max of net-new and total-end per permit).",
                "monthly_series.permits": "Normalized HRM permits by issue month.",
            },
        }
    )
    return payload


def _unit_series_from_build_metrics(con: Any, schema: dict[str, set[str]]) -> dict[str, int]:
    columns = schema.get("build_metrics", set())
    if not {"metric", "value"} <= columns:
        return {}
    try:
        row = con.execute("SELECT value FROM build_metrics WHERE metric = 'unit_series_json'").fetchone()
    except Exception:
        return {}
    if not row or row[0] in (None, ""):
        return {}
    try:
        parsed = json.loads(str(row[0]))
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(month): int(units) for month, units in parsed.items() if isinstance(units, (int, float)) and len(str(month)) == 7}


def _unit_series_from_development_permit_records(con: Any, schema: dict[str, set[str]]) -> dict[str, int]:
    # Bounded to indexed HRM permit dataset IDs; this is not a full cross-source scan.
    columns = schema.get("cross_source_records", set())
    if not {"dataset_id", "attributes_json"} <= columns:
        return {}
    placeholders = ",".join("%s" for _ in DEVELOPMENT_PERMIT_DATASETS)
    net_new = _num("COALESCE((attributes_json::jsonb ->> 'Net_New_Units'), (attributes_json::jsonb ->> 'NET_NEW_UNITS'), '0')")
    total_end = _num("COALESCE((attributes_json::jsonb ->> 'Total_End_Residential_Units'), (attributes_json::jsonb ->> 'TOTAL_END_RESIDENTIAL_UNITS'), '0')")
    try:
        rows = con.execute(
            f"""
            WITH raw_permits AS (
                SELECT
                    COALESCE(
                        (attributes_json::jsonb ->> 'Date_of_Permit_Issuance'),
                        (attributes_json::jsonb ->> 'ISSUED_DATE'),
                        (attributes_json::jsonb ->> 'Issued_Date')
                    ) AS raw_issued,
                    GREATEST(({net_new})::bigint, ({total_end})::bigint) AS units
                FROM cross_source_records
                WHERE dataset_id IN ({placeholders})
            ),
            permit_units AS (
                SELECT
                    CASE
                        WHEN raw_issued ~ '^[0-9]+$'
                            THEN to_char(to_timestamp((raw_issued)::bigint / 1000), 'YYYY-MM')
                        ELSE substr(COALESCE(raw_issued, ''), 1, 7)
                    END AS month,
                    units
                FROM raw_permits
            )
            SELECT month, SUM(units) AS units
            FROM permit_units
            WHERE month IS NOT NULL AND length(month) = 7 AND units > 0
            GROUP BY month
            """,
            list(DEVELOPMENT_PERMIT_DATASETS),
        ).fetchall()
    except Exception:
        return {}
    return {str(row["month"]): int(row["units"] or 0) for row in rows if row["month"]}


def _merged_unit_series(precomputed: dict[str, int], live_permits: dict[str, int]) -> dict[str, int]:
    if not live_permits:
        return precomputed
    merged = dict(precomputed)
    for month, units in live_permits.items():
        merged[month] = max(int(merged.get(month, 0)), int(units))
    return merged


def _market_trends_payload(*, municipality: str | None, months: int) -> dict[str, object]:
    capped_months = max(3, min(int(months or 24), 120))
    normalized = re.sub(r"[^A-Z0-9]+", " ", str(municipality or "").upper()).strip()
    if not db.database_ready():
        return {
            "municipality": normalized or "ALL",
            "months": capped_months,
            "series": [],
            "source": {"mode": "sample", "note": "Market trends are temporarily unavailable. Please try again shortly."},
        }
    with db.connection() as con:
        schema = _db_schema(con)
        if "market_trends" not in schema:
            return {
                "municipality": normalized or "ALL",
                "months": capped_months,
                "series": [],
                "source": {"mode": "postgres", "note": "Market trends are not available yet."},
            }
        if normalized:
            rows = con.execute(
                """
                SELECT period, municipal_unit, sales_count, median_sale_price, median_ratio, total_sale_value
                FROM market_trends
                WHERE municipal_unit != 'ALL' AND municipal_unit ILIKE %s
                ORDER BY period DESC
                LIMIT %s
                """,
                (f"%{normalized}%", capped_months),
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT period, municipal_unit, sales_count, median_sale_price, median_ratio, total_sale_value
                FROM market_trends
                WHERE municipal_unit = 'ALL'
                ORDER BY period DESC
                LIMIT %s
                """,
                (capped_months,),
            ).fetchall()
    series = [
        {
            "period": row["period"],
            "municipality": row["municipal_unit"],
            "sales_count": _int_value(row["sales_count"]),
            "median_sale_price": _int_value(row["median_sale_price"]),
            "median_ratio": _float_value(row["median_ratio"]),
            "total_sale_value": _int_value(row["total_sale_value"]),
        }
        for row in reversed(rows)
    ]
    return {
        "municipality": normalized or "ALL",
        "months": capped_months,
        "series": series,
        "source": {
            "mode": "postgres",
            "note": "Monthly aggregates of screened PVSC sales (validity-flagged transfers excluded). Median ratio is sale price over contemporaneous assessed value. Verify against official records before reliance.",
            "disclaimer": DISCLAIMER_TEXT,
        },
    }


def _empty_overview(mode: str, note: str) -> dict[str, object]:
    return {
        "permit_count": 0,
        "property_count": 0,
        "permit_value_total": 0,
        "unit_total": 0,
        "monthly_series": [],
        "high_signal_properties": [],
        "latest_refresh": None,
        "source": {
            "mode": mode,
            "note": note,
            "disclaimer": DISCLAIMER_TEXT,
        },
    }


def _build_time_source_status(con: Any, schema: dict[str, set[str]]) -> dict[str, dict[str, Any]]:
    columns = schema.get("build_metrics", set())
    if not {"metric", "value"} <= columns:
        return {}
    try:
        row = con.execute("SELECT value FROM build_metrics WHERE metric = 'source_status_json'").fetchone()
    except Exception:
        return {}
    if not row or row[0] in (None, ""):
        return {}
    try:
        parsed = json.loads(str(row[0]))
    except (TypeError, ValueError):
        return {}
    items: Any = parsed
    if isinstance(parsed, dict) and isinstance(parsed.get("sources"), list):
        items = parsed["sources"]
    entries: dict[str, dict[str, Any]] = {}
    if isinstance(items, dict):
        for source_id, value in items.items():
            if isinstance(value, dict):
                entries[str(source_id)] = value
    elif isinstance(items, list):
        for value in items:
            if isinstance(value, dict) and value.get("source_id"):
                entries[str(value["source_id"])] = value
    return entries


def _dataset_source_counts(
    con: Any,
    schema: dict[str, set[str]],
    build_status: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    columns = schema.get("cross_source_datasets", set())
    if "dataset_id" not in columns:
        return {}
    select = ", ".join((
        _select_expr(columns, "dataset_id", "''"),
        _select_expr(columns, "source_id", "''"),
        _select_expr(columns, "fetched_count", "0"),
        _select_expr(columns, "updated_at", "NULL"),
        _select_expr(columns, "completed_at", "NULL"),
        _select_expr(columns, "status", "''"),
        _select_expr(columns, "name", "''"),
        _select_expr(columns, "service_url", "''"),
    ))
    counts: dict[str, dict[str, Any]] = {}
    for row in con.execute(f"SELECT {select} FROM cross_source_datasets").fetchall():
        source_id = str(row["source_id"] or "").strip()
        if not source_id:
            source_id = "hrm_open_data" if str(row["dataset_id"]).startswith("hrm_") else str(row["dataset_id"])
        build = (build_status or {}).get(str(row["dataset_id"]))
        # Published dataset metadata advances independently of property builds
        # (for example, weekly permits and the context publisher). Prefer it
        # over the counts captured by an earlier build.
        records = _int_value(row["fetched_count"])
        if records is None and isinstance(build, dict):
            records = _int_value(build.get("row_count", build.get("record_count")))
        completed = row["completed_at"] or (row["updated_at"] if row["status"] in ("completed", "complete") else None)
        current = counts.setdefault(source_id, {"datasets": 0, "records": 0, "latest_update": None, "warnings": [], "layers": []})
        current["datasets"] += 1
        current["records"] += records or 0
        current["latest_update"] = _max_text([current["latest_update"], completed])
        current["layers"].append({
            "dataset_id": row["dataset_id"], "name": row["name"] or row["dataset_id"],
            "record_count": records or 0, "status": row["status"],
            "latest_fetch": completed, "url": _human_source_url(row.get("service_url")),
        })
        if row["status"] not in ("completed", "complete"):
            current["warnings"].append({"dataset_id": row["dataset_id"], "name": row["name"], "status": row["status"], "last_successful_fetch": row["completed_at"]})
    return counts


def _source_status_payload() -> dict[str, object]:
    attribution = source_attribution_payload()
    if not db.database_ready():
        # Keep the full registry visible so attribution and licence links stay
        # on the page even while live counts are unavailable.
        return {
            **attribution,
            "mode": "sample",
            "database": db.database_label(),
            "latest_fetch": None,
            "latest_run": None,
            "source_statuses": [
                {
                    **source,
                    "record_count": 0,
                    "raw_page_count": 0,
                    "dataset_count": 0,
                    "permit_count": 0,
                    "property_count": 0,
                    "latest_fetch": None,
                    "status": "configured",
                }
                for source in attribution["sources"]
            ],
            "note": "Live source counts are temporarily unavailable. Please try again shortly.",
        }

    with db.connection() as con:
        schema = _db_schema(con)
        latest_run = None
        if "ingestion_runs" in schema:
            row = con.execute("SELECT run_id, mode, status, created_at, updated_at FROM ingestion_runs ORDER BY updated_at DESC LIMIT 1").fetchone()
            latest_run = dict(row) if row else None
        raw_counts: dict[str, dict[str, Any]] = {}
        if "raw_payload_pages" in schema:
            for row in con.execute(
                """
                SELECT source_id, COUNT(*) AS raw_pages, SUM(record_count) AS source_records, MAX(fetched_at) AS latest_fetch
                FROM raw_payload_pages
                WHERE status = 'succeeded'
                GROUP BY source_id
                """
            ).fetchall():
                raw_counts[row["source_id"]] = dict(row)
        permit_counts: dict[str, int] = {}
        if "normalized_permits" in schema:
            for row in con.execute("SELECT source_id, COUNT(*) AS permits FROM normalized_permits GROUP BY source_id").fetchall():
                permit_counts[row["source_id"]] = int(row["permits"] or 0)
        build_status = _build_time_source_status(con, schema)
        dataset_counts = _dataset_source_counts(con, schema, build_status)
        parcel_count = 0
        parcel_latest = None
        parcel_columns = schema.get("nsprd_parcels", set())
        if parcel_columns:
            fetched_expr = "MAX(fetched_at)" if "fetched_at" in parcel_columns else "NULL"
            row = con.execute(f"SELECT COUNT(*), {fetched_expr} FROM nsprd_parcels").fetchone()
            parcel_count = int(row[0] or 0)
            parcel_latest = row[1]
        property_count = 0
        if "property_intelligence" in schema:
            property_count = int(con.execute("SELECT COUNT(*) FROM property_intelligence").fetchone()[0])

    statuses = []
    for source in attribution["sources"]:
        source_id = str(source["source_id"])
        raw = raw_counts.get(source_id, {})
        # Published dataset counts are aggregated per publisher; derived
        # properties are disclosed separately from the underlying source rows.
        datasets = dataset_counts.get(source_id, {})
        records = int(raw.get("source_records") or 0) + int(datasets.get("records") or 0)
        if source_id == "nsprd_parcel_fabric":
            records += parcel_count
        permit_count = permit_counts.get(source_id, 0)
        statuses.append(
            {
                **source,
                "record_count": records,
                "raw_page_count": int(raw.get("raw_pages") or 0),
                "dataset_count": int(datasets.get("datasets") or 0),
                "permit_count": permit_count,
                "property_count": property_count if source_id == "pvsc_assessment_roll" else 0,
                "latest_fetch": _max_text([
                    raw.get("latest_fetch"),
                    datasets.get("latest_update"),
                    parcel_latest if source_id == "nsprd_parcel_fabric" else None,
                ]),
                "status": "live" if records or permit_count else "configured",
                "warnings": datasets.get("warnings", []),
                "datasets": sorted(datasets.get("layers", []), key=lambda layer: str(layer["name"]).casefold()),
            }
        )

    latest_fetch = _max_text(status["latest_fetch"] for status in statuses)
    return {
        **attribution,
        "mode": "postgres",
        "database": db.database_label(),
        "latest_fetch": latest_fetch,
        "latest_run": latest_run,
        "source_statuses": statuses,
        "note": "Dates show successful downloads or parcel syncs, not the age of the underlying observations. Source records are not unique properties. Expand each publisher for individual dataset dates and retained layers.",
        "refresh": _refresh_status_payload(),
    }


def _refresh_status_payload() -> dict[str, Any]:
    core = ("pvsc_assessed_value_history_all_ns", "pvsc_parcel_sales_history_all_ns", "pvsc_residential_dwelling_characteristics_all_ns", "pvsc_commercial_building_characteristics_all_ns", "pvsc_parcel_land_sizes_all_ns", "ns_civic_points")
    with db.connection() as con:
        schema = _db_schema(con)
        row = con.execute("SELECT status, attempted_at, published_at, detail FROM refresh_status WHERE id=1").fetchone() if "refresh_status" in schema else None
        build = con.execute("SELECT MAX(recorded_at) FROM build_metrics").fetchone()[0] if "recorded_at" in schema.get("build_metrics",set()) else None
        layers = con.execute("SELECT dataset_id, name, status, completed_at FROM cross_source_datasets").fetchall() if "cross_source_datasets" in schema else []
    payload = dict(row) if row else {"status": "unknown", "attempted_at": None, "published_at": None, "detail": "Publication has not been recorded"}
    payload["published_at"] = payload["published_at"] or build
    cutoff = (datetime.now(UTC)-timedelta(days=45)).isoformat()
    publication_cutoff = (datetime.now(UTC)-timedelta(days=10)).isoformat()
    by_id = {r["dataset_id"]: r for r in layers}
    stale = [key for key in core if key not in by_id or by_id[key]["status"] not in ("completed","complete") or not by_id[key]["completed_at"] or by_id[key]["completed_at"] < cutoff]
    published = payload["published_at"]
    payload["stale_core_datasets"] = stale
    payload["optional_layer_warnings"] = [{"dataset_id":r["dataset_id"],"name":r["name"],"status":r["status"],"last_successful_fetch":r["completed_at"]} for r in layers if r["status"] not in ("completed","complete","retired") and r["dataset_id"] not in core]
    overdue_run = payload["status"] == "running" and (payload["attempted_at"] or '') < (datetime.now(UTC)-timedelta(hours=8)).isoformat()
    payload["alert"] = bool(stale or not published or published < publication_cutoff or payload["status"] in ("failed","degraded") or overdue_run or payload["optional_layer_warnings"])
    payload["healthy"] = not payload["alert"]
    return payload


def _test_account_credentials() -> tuple[str, str]:
    return (
        os.environ.get("PARCELSIGNAL_TEST_ACCOUNT_EMAIL", TEST_ACCOUNT_EMAIL).strip().lower(),
        os.environ.get("PARCELSIGNAL_TEST_ACCOUNT_PASSWORD", TEST_ACCOUNT_PASSWORD),
    )


_EPHEMERAL_SESSION_SECRET: bytes | None = None


def _session_secret() -> bytes:
    configured = os.environ.get("PARCELSIGNAL_SESSION_SECRET")
    if configured:
        return configured.encode("utf-8")
    # No configured secret. Never fall back to a value derived from the test
    # account credentials: those default to hardcoded public constants, so the
    # HMAC key would be computable from source and every session token
    # forgeable. Fail closed in production; allow a random per-process secret
    # only when a dev/test opt-in is set (sessions then reset on restart).
    if os.environ.get("PARCELSIGNAL_ALLOW_EPHEMERAL_SESSION_SECRET", "").strip().lower() in {"1", "true", "yes"}:
        global _EPHEMERAL_SESSION_SECRET
        if _EPHEMERAL_SESSION_SECRET is None:
            _EPHEMERAL_SESSION_SECRET = secrets.token_bytes(32)
            logging.getLogger("parcelsignal").warning(
                "PARCELSIGNAL_SESSION_SECRET is unset; using a random per-process session "
                "secret. Sessions will not survive a restart. Do not use in production."
            )
        return _EPHEMERAL_SESSION_SECRET
    raise RuntimeError(
        "PARCELSIGNAL_SESSION_SECRET is not set. Refusing to sign sessions with a "
        "predictable fallback key. Set PARCELSIGNAL_SESSION_SECRET (production), or set "
        "PARCELSIGNAL_ALLOW_EPHEMERAL_SESSION_SECRET=1 for local development."
    )


def _account_payload(email: str | None = None) -> dict[str, Any]:
    account_email, _ = _test_account_credentials()
    return {
        "email": email or account_email,
        "name": os.environ.get("PARCELSIGNAL_TEST_ACCOUNT_NAME", "ParcelSignal Test Account"),
        "role": os.environ.get("PARCELSIGNAL_TEST_ACCOUNT_ROLE", "Preview access"),
        "workspace": os.environ.get("PARCELSIGNAL_WORKSPACE_NAME", "Early access workspace"),
        # The evaluation account is never billed; treat it as an active member.
        "subscription": {"status": "active", "active": True, "amount_cents": None, "currency": None, "current_period_end": None, "cancel_at_period_end": False},
        "is_owner": (email or account_email).lower() in map_usage.owner_emails(),
        "access": {"active": True, "type": "evaluation", "expires_at": None},
    }


def _user_account_payload(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "email": user["email"],
        "name": str(user.get("name") or "") or str(user["email"]),
        "role": "Beta member",
        "organization": user.get("organization", ""),
        "email_verified": bool(user.get("email_verified_at")),
        "session_version": int(user.get("session_version") or 0),
        "workspace": os.environ.get("PARCELSIGNAL_WORKSPACE_NAME", "ParcelSignal beta workspace"),
        "subscription": accounts.subscription_payload(user),
        "access": accounts.access_payload(user),
        "is_owner": user['email'].lower() in map_usage.owner_emails(),
    }


def _sign_session(email: str, version: int = 0) -> str:
    payload = {"email": email, "sv": version, "exp": int((datetime.now(UTC) + timedelta(hours=SESSION_TTL_HOURS)).timestamp())}
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(_session_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def _verify_session(token: str | None) -> dict[str, Any]:
    if not token or "." not in token:
        raise HTTPException(status_code=401, detail="Authentication required")
    body, sig = token.rsplit(".", 1)
    if not body.isascii() or not re.fullmatch(r"[0-9a-f]{64}", sig):
        raise HTTPException(status_code=401, detail="Invalid session")
    expected = hmac.new(_session_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=401, detail="Invalid session")
    try:
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Invalid session") from None
    if int(payload.get("exp", 0)) < int(datetime.now(UTC).timestamp()):
        raise HTTPException(status_code=401, detail="Session expired")
    email = str(payload.get("email") or "").strip().lower()
    account_email, _ = _test_account_credentials()
    if hmac.compare_digest(email.encode("utf-8"), account_email.encode("utf-8")):
        return _account_payload(email)
    user = accounts.get_user_by_email(email)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid session account")
    if int(payload.get("sv", 0)) != int(user.get("session_version") or 0):
        raise HTTPException(status_code=401, detail="Session revoked. Sign in again.")
    return _user_account_payload(user)


async def _current_account(
    authorization: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> dict[str, Any]:
    token = session_cookie
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    return await run_in_threadpool(_verify_session, token)


async def _current_subscriber(
    authorization: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> dict[str, Any]:
    """An authenticated account with an active beta membership.

    Workspace data endpoints require a paid (or evaluation) membership; a
    signed-in account without one gets a 402 the frontend routes to pricing.
    """

    account = await _current_account(authorization, session_cookie)
    subscription = account.get("subscription") or {}
    if not (subscription.get("active") or (account.get('access') or {}).get('active')):
        raise HTTPException(
            status_code=402,
            detail={"code": "subscription_required", "message": "An active beta membership is required."},
        )
    return account


async def _optional_account(
    authorization: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> dict[str, str] | None:
    """Resolve the account when a valid session is supplied, else None.

    Lets endpoints that also serve unauthenticated traffic (comparable search)
    scope in per-user MLS data only for signed-in callers.
    """

    try:
        return await _current_account(authorization, session_cookie)
    except HTTPException:
        return None


@contextmanager
def _product_db() -> "Iterator[Any]":
    # saved_searches and export_jobs are provisioned by the schema/migration; the
    # idempotent DDL below only bootstraps an otherwise-empty database.
    with db.connection() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS saved_searches (
                saved_search_id TEXT PRIMARY KEY,
                account_email TEXT NOT NULL,
                name TEXT NOT NULL,
                filters_json TEXT NOT NULL,
                frequency TEXT NOT NULL,
                alert TEXT NOT NULL,
                paused BIGINT NOT NULL DEFAULT 0,
                last_run_at TEXT,
                last_count BIGINT NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS export_jobs (
                export_job_id TEXT PRIMARY KEY,
                account_email TEXT NOT NULL,
                export_type TEXT NOT NULL,
                source TEXT NOT NULL,
                format TEXT NOT NULL,
                status TEXT NOT NULL,
                records BIGINT NOT NULL DEFAULT 0,
                size_bytes BIGINT NOT NULL DEFAULT 0,
                filename TEXT,
                file_path TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                completed_at TEXT
            )
            """
        )
        if not con.execute("SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='saved_searches' AND column_name='search_type'").fetchone():
            from .project_delivery import initialize
            initialize(con)
        yield con


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _saved_search_row(row: Any) -> dict[str, object]:
    return {
        "search_type": row.get("search_type","property"),
        "changes": row.get("changes","new_changed"),
        "delivery_time": str(row.get("delivery_time","09:00"))[:5],
        "delivery_weekday": row.get("delivery_weekday",4),
        "next_run_at": row["next_run_at"].isoformat() if row.get("next_run_at") else None,
        "id": row["saved_search_id"],
        "name": row["name"],
        "filters": json.loads(row["filters_json"]),
        "frequency": row["frequency"],
        "lastRun": row["last_run_at"],
        "alert": row["alert"],
        "count": int(row["last_count"] or 0),
        "paused": bool(row["paused"]),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _export_row(row: Any) -> dict[str, object]:
    return {
        "id": row["export_job_id"],
        "type": row["export_type"],
        "source": row["source"],
        "format": row["format"],
        "records": int(row["records"] or 0),
        "created": row["created_at"],
        "status": row["status"],
        "size": _format_size(int(row["size_bytes"] or 0)),
        "downloadUrl": f"/api/exports/{row['export_job_id']}/download" if row["status"] == "Ready" else None,
        "error": row["error_message"],
    }


def _export_dir() -> Path:
    configured = os.environ.get("PARCELSIGNAL_EXPORT_DIR") or os.environ.get("PARCELSIGNAL_REPORT_DIR")
    path = Path(configured) if configured else Path(__file__).resolve().parents[1] / "data" / "exports"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_filter_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "all":
        return None
    return text


def _safe_filter_int(filters: dict[str, object], key: str, default: int = 0) -> int:
    try:
        return int(filters.get(key) or default)
    except (TypeError, ValueError):
        return default


def _properties_for_export(filters: dict[str, object]) -> list[dict[str, object]]:
    payload = _map_points(
        q=_safe_filter_text(filters.get("q")),
        municipality=_safe_filter_text(filters.get("municipality")),
        property_class=_safe_filter_text(filters.get("property_class")),
        layers=_safe_filter_text(filters.get("layers")),
        assessment_band=_safe_filter_text(filters.get("assessment_band")),
        activity_after=_safe_filter_text(filters.get("activity_after")),
        min_permits=_safe_filter_int(filters, "min_permits"),
        min_assessed=_safe_filter_int(filters, "min_assessed"),
        min_units=_safe_filter_int(filters, "min_units"),
        limit=min(max(_safe_filter_int(filters, "limit", 200), 1), 500),
        bbox=None,
        zoom=None,
        cluster=False,
    )
    return list(payload["results"])


def _permits_for_export(filters: dict[str, object]) -> list[dict[str, object]]:
    from .project_search import ProjectFilters, ready, all_results
    if db.database_ready():
        with db.connection() as conn:
            if ready(conn):
                return all_results(ProjectFilters.model_validate(filters), conn)
    payload = search_development_permits(
        min_units=_safe_filter_int(filters, "min_units"),
        issued_after=date.fromisoformat(str(filters["issued_after"])) if filters.get("issued_after") else None,
        q=_safe_filter_text(filters.get("q")),
        community=_safe_filter_text(filters.get("community")),
        status=_safe_filter_text(filters.get("status")),
        min_value=_safe_filter_int(filters, "min_value") if filters.get("min_value") is not None else None,
        max_value=_safe_filter_int(filters, "max_value") if filters.get("max_value") is not None else None,
        limit=min(max(_safe_filter_int(filters, "limit", 200), 1), 200),
    )
    return list(payload["results"])


def _with_export_lineage(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    generated_at = _now_iso()
    dataset_build = _build_stamp()
    return [{**row, "export_generated_at": generated_at, "dataset_build": dataset_build} for row in rows]


def _write_csv(path: Path, rows: list[dict[str, object]], columns: list[str]) -> int:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            values={key:(json.dumps(value) if isinstance(value,(list,dict)) else value) for key,value in row.items()}
            values={key:("'"+value if isinstance(value,str) and value.lstrip().startswith(('=','+','-','@')) else value) for key,value in values.items()}
            writer.writerow(values)
    return len(rows)


def _write_comparable_report(path: Path, account: dict[str, str], filters: dict[str, object]) -> int:
    rows = _properties_for_export({**filters, "limit": filters.get("limit") or 12})
    lines = [
        "# ParcelSignal Comparable Review",
        "",
        f"Prepared for: {account['name']}",
        f"Workspace: {account['workspace']}",
        f"Generated: {_now_iso()}",
        "",
        "## Candidate Records",
    ]
    if rows:
        for row in rows:
            lines.append(f"- {row.get('address')} ({row.get('municipality')}): assessed {row.get('assessed')}, permits {row.get('permitCount')}")
    else:
        lines.append("No matching property records were found.")
    lines.extend(["", f"Source warning: {DISCLAIMER_TEXT}"])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(rows)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/sources")
def sources() -> dict[str, object]:
    return source_attribution_payload()


@app.get("/api/sources")
def api_sources() -> dict[str, object]:
    return source_attribution_payload()


@app.get("/ingestion/plan")
async def ingestion_plan(today: date | None = None, years: int = 10, overlap_days: int = 7) -> dict[str, object]:
    plan_date = today or date.today()
    backfill = historical_backfill_windows(today=plan_date, years=years)
    monthly = monthly_update_window(today=plan_date, overlap_days=overlap_days)
    return {
        "mode": "planning_only",
        "historical_backfill_windows": len(backfill),
        "first_backfill_window": backfill[0].__dict__,
        "last_backfill_window": backfill[-1].__dict__,
        "monthly_update_window": monthly.__dict__,
        "external_fetches": 0,
    }


@app.get("/api/metrics")
def metrics() -> dict[str, object]:
    with IngestionStorage.connect() as storage:
        snapshot = storage.market_snapshot()
    return {
        **snapshot,
        "property_count": _property_intelligence_count(),
        "source": {
            "source_id": HRM_OPEN_DATA.source_id,
            "name": HRM_OPEN_DATA.name,
            "publisher": HRM_OPEN_DATA.publisher,
            "attribution": HRM_OPEN_DATA.attribution,
            "disclaimer": DISCLAIMER_TEXT,
            "official_record_warning": HRM_OPEN_DATA.official_record_warning,
        },
    }


@app.get("/api/dashboard/overview", dependencies=[Depends(_paid_workspace_access)])
async def dashboard_overview() -> dict[str, object]:
    # Threadpool keeps the multi-table aggregate scans off the event loop; a
    # cache miss otherwise freezes every other request on the single worker.
    return await run_in_threadpool(_overview_payload)


@app.get("/api/market-snapshot")
def market_snapshot() -> dict[str, object]:
    return metrics()


@app.get("/api/market-trends", dependencies=[Depends(_paid_workspace_access)])
def market_trends(
    municipality: str | None = Query(None, max_length=80),
    months: int = Query(24, ge=3, le=120),
) -> dict[str, object]:
    return _market_trends_payload(municipality=municipality, months=months)


# StatsCan Building Permit Survey extracts (via PVSC datazONE) aggregate on a
# longer TTL than the reference layers: ~83k JSON rows parse once per window
# and the source only updates monthly.
_BPD_CACHE_TTL_SECONDS = 900.0
_bpd_activity_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_processing_times_cache: dict[str, tuple[float, dict[str, Any]]] = {}

_BPD_SOURCE_NOTE = (
    "Statistics Canada Building Permit Survey extracts published through PVSC datazONE "
    "(sections A and D). Monthly reporting by participating municipalities; coverage and "
    "timeliness vary by municipality. Verify against the issuing municipality before reliance."
)


def _month_key(value: Any) -> str | None:
    text = str(value or "")
    return text[:7] if len(text) >= 7 and text[4] == "-" else None


def _shift_month(month: str, delta: int) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    index = year * 12 + (mon - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _province_permit_activity_payload(months: int = 12) -> dict[str, object]:
    if not db.database_ready():
        return {"municipalities": [], "monthly": [], "source": {"mode": "sample", "note": "Development activity is temporarily unavailable. Please try again shortly."}}
    with db.connection() as con:
        schema_key = f"{_current_schema(con)}:{months}"
        now = time.monotonic()
        cached = _bpd_activity_cache.get(schema_key)
        if cached and (now - cached[0]) < _BPD_CACHE_TTL_SECONDS:
            return cached[1]
        if not _table_exists(con, "cross_source_records"):
            return {"municipalities": [], "monthly": [], "source": {"mode": "postgres", "note": "Cross-source records are not available yet."}}
        permits: list[tuple[str, str, float, int, int]] = []
        for row in con.execute(
            "SELECT attributes_json FROM cross_source_records WHERE dataset_id = 'pvsc_bpd_major_construction'"
        ).fetchall():
            attrs = _json_attrs(row[0])
            month = _month_key(attrs.get("approval_date"))
            municipality = str(attrs.get("municipality") or "").strip()
            if not month or not municipality:
                continue
            permits.append((
                month,
                municipality,
                _float_value(attrs.get("value_of_construction")) or 0.0,
                _int_value(attrs.get("units_created")) or 0,
                _int_value(attrs.get("units_lost")) or 0,
            ))
        if not permits:
            payload: dict[str, object] = {"municipalities": [], "monthly": [], "source": {"mode": "postgres", "note": "No Building Permit Survey rows are harvested yet."}}
            _bpd_activity_cache[schema_key] = (now, payload)
            return payload
        latest_month = max(month for month, *_ in permits)
        window_start = _shift_month(latest_month, -(months - 1))
        by_muni: dict[str, dict[str, Any]] = {}
        by_month: dict[str, dict[str, Any]] = {}
        for month, municipality, value, created, lost in permits:
            if month < window_start or month > latest_month:
                continue
            muni = by_muni.setdefault(municipality, {"municipality": municipality, "permits": 0, "value": 0.0, "units_created": 0, "units_lost": 0, "demolition_units": 0})
            muni["permits"] += 1
            muni["value"] += value
            muni["units_created"] += created
            muni["units_lost"] += lost
            monthly = by_month.setdefault(month, {"month": month, "permits": 0, "value": 0.0, "units_created": 0})
            monthly["permits"] += 1
            monthly["value"] += value
            monthly["units_created"] += created
        for row in con.execute(
            "SELECT attributes_json FROM cross_source_records WHERE dataset_id = 'pvsc_bpd_residential_demolitions'"
        ).fetchall():
            attrs = _json_attrs(row[0])
            month = _month_key(attrs.get("extract_date"))
            municipality = str(attrs.get("municipality") or "").strip()
            if not month or not municipality or month < window_start or month > latest_month:
                continue
            demolished = sum(_int_value(attrs.get(field)) or 0 for field in ("single_detached", "cottage", "semi_detached", "row", "apartment"))
            if municipality in by_muni:
                by_muni[municipality]["demolition_units"] += demolished
            elif demolished:
                by_muni[municipality] = {"municipality": municipality, "permits": 0, "value": 0.0, "units_created": 0, "units_lost": 0, "demolition_units": demolished}
        municipalities = sorted(by_muni.values(), key=lambda entry: (-entry["value"], entry["municipality"]))
        for entry in municipalities:
            entry["value"] = int(entry["value"])
        monthly_series = [
            {**entry, "value": int(entry["value"])}
            for entry in sorted(by_month.values(), key=lambda entry: entry["month"])
        ]
        payload = {
            "window": {"start": window_start, "end": latest_month, "months": months},
            "municipalities": municipalities,
            "monthly": monthly_series,
            "source": {"mode": "postgres", "note": _BPD_SOURCE_NOTE},
        }
        _bpd_activity_cache[schema_key] = (now, payload)
        return payload


def _permit_processing_times_payload() -> dict[str, object]:
    if not db.database_ready():
        return {"stages": [], "source": {"mode": "sample", "note": "Pipeline activity is temporarily unavailable. Please try again shortly."}}
    with db.connection() as con:
        schema_key = _current_schema(con)
        now = time.monotonic()
        cached = _processing_times_cache.get(schema_key)
        if cached and (now - cached[0]) < _BPD_CACHE_TTL_SECONDS:
            return cached[1]
        if not _table_exists(con, "cross_source_records"):
            return {"stages": [], "source": {"mode": "postgres", "note": "Cross-source records are not available yet."}}
        rows = con.execute(
            """
            SELECT attributes_json::json ->> 'Issuance_Stage' AS stage,
                   attributes_json::json ->> 'Jurisdictional_Breakdown' AS breakdown,
                   COUNT(*) AS records,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY (attributes_json::json ->> 'Total_Duration')::double precision) AS median_days,
                   percentile_cont(0.9) WITHIN GROUP (ORDER BY (attributes_json::json ->> 'Total_Duration')::double precision) AS p90_days
            FROM cross_source_records
            WHERE dataset_id = 'hrm_permit_processing_times'
              AND COALESCE(attributes_json::json ->> 'Total_Duration', '') ~ '^[0-9.]+$'
            GROUP BY 1, 2
            ORDER BY 1, 2
            """
        ).fetchall()
        stages = [
            {
                "stage": str(row["stage"] or "").strip() or "Unspecified",
                "breakdown": str(row["breakdown"] or "").strip() or "Unspecified",
                "records": _int_value(row["records"]),
                "median_days": round(float(row["median_days"]), 1) if row["median_days"] is not None else None,
                "p90_days": round(float(row["p90_days"]), 1) if row["p90_days"] is not None else None,
            }
            for row in rows
        ]
        payload = {
            "stages": stages,
            "source": {
                "mode": "postgres",
                "note": "HRM PPL&C permit processing durations aggregated per issuance stage; the jurisdictional breakdown splits time spent with the customer versus the municipality.",
            },
        }
        _processing_times_cache[schema_key] = (now, payload)
        return payload


@app.get("/api/permits/province-activity", dependencies=[Depends(_paid_workspace_access)])
def province_permit_activity(months: int = Query(12, ge=3, le=36)) -> dict[str, object]:
    return _province_permit_activity_payload(months=months)


@app.get("/api/permits/processing-times", dependencies=[Depends(_paid_workspace_access)])
def permit_processing_times() -> dict[str, object]:
    return _permit_processing_times_payload()


@app.get("/api/properties", dependencies=[Depends(_paid_workspace_access)])
def properties(
    q: str | None = Query(None, max_length=120),
    municipality: str | None = Query(None, max_length=120),
    community: str | None = Query(None, max_length=120),
    property_class: str | None = Query(None, max_length=80),
    min_assessed: int = Query(0, ge=0, le=1000000000),
    max_assessed: int | None = Query(None, ge=0, le=1000000000),
    min_permits: int = Query(0, ge=0, le=1000),
    min_units: int = Query(0, ge=0, le=100000),
    geocoded_only: bool = False,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    sort: str | None = Query(None, max_length=40),
    sort_dir: str | None = Query(None, alias="dir", max_length=8),
) -> dict[str, object]:
    return _property_intelligence_records(
        q=q,
        municipality=municipality or community,
        property_class=property_class,
        min_assessed=min_assessed,
        max_assessed=max_assessed,
        min_permits=min_permits,
        min_units=min_units,
        geocoded_only=geocoded_only,
        offset=offset,
        limit=limit,
        sort=sort,
        sort_dir=sort_dir,
    )


@app.get("/api/properties/{property_id}", dependencies=[Depends(_paid_workspace_access)])
def property_detail(property_id: str) -> dict[str, object]:
    return _property_detail_record(property_id)


@app.get("/api/parcels/{pid}", dependencies=[Depends(_paid_workspace_access)])
def parcel_detail(pid: str) -> dict[str, object]:
    return _property_detail_record(pid)


@app.get("/api/parcels/{pid}/market-activity", dependencies=[Depends(_paid_workspace_access)])
def parcel_market_activity(pid: str):
    from .market_activity import load_market_activity
    try:
        return load_market_activity(pid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.get("/api/context/datasets", dependencies=[Depends(_paid_workspace_access)])
def open_data_context_catalog():
    from .property_context import catalog
    with db.connection() as con:
        layers, _ = catalog(con)
    return {"datasets": layers}


@app.get("/api/parcels/{pid}/context", dependencies=[Depends(_paid_workspace_access)])
def open_data_parcel_context(pid: str):
    from .property_context import normalize_pid, parcel_context
    normalized = normalize_pid(pid)
    if not normalized:
        raise HTTPException(status_code=400, detail="An eight-digit parcel PID is required")
    with db.connection() as con:
        return parcel_context(con, normalized)


@app.get("/api/properties/{aan}/identifier-links", dependencies=[Depends(_paid_workspace_access)])
def property_identifier_links(aan: str, limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0)) -> dict:
    if not db.database_ready():
        raise HTTPException(503, 'Identifier links are temporarily unavailable.')
    from .property_links import links
    with db.connection() as con:
        result = links(con, aan, limit=limit, offset=offset)
        if result is None:
            raise HTTPException(404, 'Assessment account not found.')
        for edge in result['results']:
            if edge['property'] is not None:
                edge['property'] = _property_row_to_api(edge['property'])
        return result


@app.get("/api/properties/{aan}/sale-parcels", dependencies=[Depends(_paid_workspace_access)])
def property_sale_parcels(aan: str, sale_date: date | None = None, latest: bool = True,
                       sale_price: int | None = Query(None, ge=0),
                       source_record_id: str | None = Query(None, max_length=180),
                       limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0)) -> dict:
    if not db.database_ready():
        raise HTTPException(503, 'Sale parcel evidence is temporarily unavailable.')
    from .sale_parcels import related_parcels
    with db.connection() as con:
        row = con.execute('SELECT * FROM property_intelligence WHERE aan=%s', (aan,)).fetchone()
        if row is None:
            raise HTTPException(404, 'Property not found.')
        result = related_parcels(con, dict(row), sale_date=sale_date.isoformat() if sale_date else None,
                                 sale_price=sale_price, source_record_id=source_record_id, limit=limit, offset=offset, use_latest=latest)
    for item in result['results']:
        item['property'] = _property_row_to_api(item['property'])
    return result


@app.get("/api/parcels/{pid}/sales", dependencies=[Depends(_paid_workspace_access)])
def parcel_sales(
    pid: str,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, object]:
    return _parcel_sales_payload(pid, limit=limit, offset=offset)


@app.get("/api/map/permit-preview/{pid}")
async def map_permit_preview(pid: str, response: Response) -> dict[str, object]:
    # This public endpoint intentionally exposes only a category and year.
    # Full records remain behind the existing paid research endpoints.
    if not re.fullmatch(r"\d{8}", pid):
        raise HTTPException(status_code=400, detail="An eight-digit parcel PID is required")
    response.headers["Cache-Control"] = "no-store"

    def preview():
        from .public_permit_preview import public_permit_preview
        if not db.database_ready():
            raise HTTPException(status_code=503, detail="Permit preview temporarily unavailable")
        with db.connection() as con:
            evidence = _permit_evidence(con, pid=pid, address="")
            return public_permit_preview(evidence["matched"])

    return await run_in_threadpool(preview)


@app.get("/api/map/search")
async def map_location_search(
    q: str = Query(..., min_length=1, max_length=120),
    limit: int = Query(8, ge=1, le=20),
) -> dict[str, object]:
    """Bounded province-wide lookup without viewport statistics or grouping."""
    if len(q.strip()) < 3 and not q.strip().isdigit():
        raise HTTPException(422, 'Enter a PID/AAN number or at least three address characters.')
    def lookup() -> dict[str, object]:
        if not db.database_ready():
            raise HTTPException(status_code=503, detail="Property search is temporarily unavailable.")
        with db.connection() as con:
            clause, params = linked_property_search_clause(con, q)
            rows = con.execute(
                f"""SELECT aan, pid, civic_address, community, municipal_unit, county, assessed_value,
                           taxable_assessed_value, land_acres, residential_living_units, residential_sqft,
                           commercial_total_sqft, commercial_living_units, permit_count, permit_value_sum,
                           latest_permit_date, latest_sale_date, latest_sale_price, inferred_property_class,
                           lat, lon, enrichment_sources
                    FROM property_intelligence
                    WHERE {clause}
                      AND {_clean_num('lat')} BETWEEN 43.0 AND 47.5
                      AND {_clean_num('lon')} BETWEEN -67.0 AND -59.0
                    LIMIT %s""",
                [*params, limit],
            ).fetchall()
        results = [_signal_from_property_row(dict(row)) for row in rows]
        # Sort only the bounded suggestions. Ordering every matching property
        # first makes a community lookup sort tens of thousands of full rows.
        results.sort(key=lambda item: (str(item["address"]), str(item["id"])))
        return {"count": len(results), "results": results, "source": {"mode": "postgres"}}

    return await run_in_threadpool(lookup)


@app.get("/api/map/points")
async def map_points(
    q: str | None = Query(None, max_length=120),
    municipality: str | None = Query(None, max_length=120),
    property_class: str | None = Query(None, max_length=80),
    layers: str | None = Query(None, max_length=180),
    assessment_band: str | None = Query(None, max_length=40),
    activity_after: str | None = Query(None, max_length=20),
    min_permits: int = Query(1, ge=0, le=1000),
    min_assessed: int = Query(0, ge=0, le=1000000000),
    min_units: int = Query(0, ge=0, le=100000),
    limit: int = Query(500, ge=1, le=2000),
    bbox: str | None = Query(None, max_length=120),
    zoom: int | None = Query(None, ge=1, le=22),
    cluster: bool = Query(False),
) -> dict[str, object]:
    # Threadpool keeps the blocking DB work off the event loop so the parcel
    # polygon and point layers load in parallel instead of queueing behind each other.
    return await run_in_threadpool(
        _map_points,
        q=q,
        municipality=municipality,
        property_class=property_class,
        layers=layers,
        assessment_band=assessment_band,
        activity_after=activity_after,
        min_permits=min_permits,
        min_assessed=min_assessed,
        min_units=min_units,
        limit=limit,
        bbox=bbox,
        zoom=zoom,
        cluster=cluster,
    )


@app.get("/api/map/tiles/{z}/{x}/{y}.pbf")
async def map_parcel_tile(z: int, x: int, y: int) -> Response:
    if not 13 <= z <= 19 or not 0 <= x < 2 ** z or not 0 <= y < 2 ** z:
        raise HTTPException(status_code=400, detail="Invalid map tile coordinates.")
    try:
        tile = await run_in_threadpool(parcel_tile, z, x, y)
    except Exception as exc:
        logging.getLogger(__name__).exception("Parcel tile failed: %s/%s/%s", z, x, y)
        raise HTTPException(status_code=503, detail="Parcel tiles are temporarily unavailable.") from exc
    return Response(tile, media_type="application/vnd.mapbox-vector-tile", headers={
        "Cache-Control": "public, max-age=3600, stale-while-revalidate=86400",
        "ETag": '"' + hashlib.sha256(tile).hexdigest()[:24] + '"',
    })


@app.get("/api/map/overview/{z}/{x}/{y}.png")
async def map_overview_tile(z: int, x: int, y: int) -> Response:
    if not 6 <= z <= 12 or not 0 <= x < 2 ** z or not 0 <= y < 2 ** z:
        raise HTTPException(status_code=400, detail="Invalid overview tile coordinates.")
    try:
        tile = await run_in_threadpool(parcel_overview, z, x, y)
    except Exception as exc:
        logging.getLogger(__name__).exception("Parcel overview failed: %s/%s/%s", z, x, y)
        raise HTTPException(status_code=503, detail="Parcel overview is temporarily unavailable.") from exc
    return Response(tile, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/map/parcels")
async def map_parcels(
    bbox: str | None = Query(None, max_length=120),
    q: str | None = Query(None, max_length=80),
    limit: int = Query(500, ge=1, le=8000),
    zoom: int | None = Query(None, ge=1, le=22),
) -> dict[str, object]:
    # Threadpool keeps the blocking ArcGIS fetch and spatial matching off the event loop.
    return await run_in_threadpool(_map_parcel_polygons, bbox=bbox, q=q, limit=limit, zoom=zoom)

_HAZARD_MAP_LAYERS: dict[str, dict[str, str]] = {
    "flood": {
        "dataset_id": "ns_flood_risk_legacy",
        "name": "Designated flood risk areas (NS Flood Damage Reduction Program, 1976-1995)",
        "note": "Legacy 20/100-year designated flood areas for the Antigonish, Truro, Pictou and Bedford/Sackville study areas. Verify against current municipal flood mapping before reliance.",
        "source_url": "https://nsgiwa.novascotia.ca/arcgis/rest/services/WTR/WTR_FloodDamageReduction_UT83/MapServer",
    },
    "wetlands": {
        "dataset_id": "ns_wetlands",
        "name": "Nova Scotia Wetland Inventory",
        "note": "Photo-interpreted provincial wetland inventory. Boundaries are indicative; wetland alteration requires provincial approval.",
        "source_url": "https://nsgiwa.novascotia.ca/arcgis/rest/services/BIO/WLD_ProvLandScapeViewer_UT83/MapServer",
    },
    "arsenic": {
        "dataset_id": "ns_arsenic_risk",
        "name": "Relative risk of arsenic in bedrock well water",
        "note": "Bedrock zones ranked by the share of sampled wells exceeding the arsenic drinking-water guideline. Test individual wells before reliance.",
        "source_url": "https://nsgiwa.novascotia.ca/arcgis/rest/services/GEOL/GEOL_hg_ArsenicRiskWaterWells_h499ns_UT83/MapServer",
    },
    "ard": {
        "dataset_id": "ns_ard_potential",
        "name": "Bedrock acid rock drainage potential",
        "note": "Acid rock drainage potential of bedrock; source coverage is southwestern Nova Scotia only.",
        "source_url": "https://fletcher.novascotia.ca/arcgis/rest/services/acid_rock_drainage/acid_rock_drainage/MapServer",
    },
}


def _map_hazard_polygons(*, layer: str, bbox: str | None, zoom: int | None, limit: int) -> dict[str, object]:
    config = _HAZARD_MAP_LAYERS.get(layer)
    if config is None:
        raise HTTPException(status_code=404, detail=f"Unknown hazard layer '{layer}'.")
    parsed_bbox = _parse_bbox(bbox)
    if parsed_bbox is None:
        raise HTTPException(status_code=400, detail="A bbox query parameter is required for hazard overlays.")
    capped_limit = max(1, min(int(limit or 2000), 4000))
    empty = {
        "type": "FeatureCollection",
        "features": [],
        "count": 0,
        "layer": layer,
        "source": {
            "mode": "postgres",
            "name": config["name"],
            "note": config["note"],
            "source_url": config["source_url"],
            "disclaimer": DISCLAIMER_TEXT,
        },
    }
    if not db.database_ready():
        return empty
    # Match the parcel layer's simplification ladder so overlay and fabric
    # stay visually aligned while panning.
    tolerance = (
        0.0
        if zoom is None or zoom >= 15
        else 0.00008
        if zoom >= 13
        else 0.0003
        if zoom >= 11
        else 0.001
    )
    south, west, north, east = parsed_bbox
    with db.connection() as con:
        if not _table_exists(con, "hazard_shapes"):
            return empty
        rows = con.execute(
            """
            SELECT label,
                   ST_AsGeoJSON(CASE WHEN %s > 0 THEN ST_SimplifyPreserveTopology(geom, %s) ELSE geom END, 6) AS geometry
            FROM hazard_shapes
            WHERE dataset_id = %s
              AND geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)
            ORDER BY ST_Area(geom) DESC
            LIMIT %s
            """,
            (tolerance, tolerance, config["dataset_id"], west, south, east, north, capped_limit),
        ).fetchall()
    features = []
    for row in rows:
        geometry = json.loads(row["geometry"]) if row["geometry"] else None
        if not geometry:
            continue
        features.append({
            "type": "Feature",
            "properties": {"label": str(row["label"] or "").strip() or None, "layer": layer},
            "geometry": geometry,
        })
    return {
        "type": "FeatureCollection",
        "features": features,
        "count": len(features),
        "layer": layer,
        "truncated": len(features) >= capped_limit,
        "source": {
            "mode": "postgres",
            "name": config["name"],
            "note": config["note"],
            "source_url": config["source_url"],
            "disclaimer": DISCLAIMER_TEXT,
        },
    }


@app.get("/api/map/hazards")
async def map_hazards(
    layer: str = Query(..., max_length=24),
    bbox: str = Query(..., max_length=120),
    zoom: int | None = Query(None, ge=1, le=22),
    limit: int = Query(2000, ge=1, le=4000),
) -> dict[str, object]:
    # Threadpool keeps the PostGIS work off the event loop, matching the
    # parcel polygon endpoint.
    return await run_in_threadpool(_map_hazard_polygons, layer=layer, bbox=bbox, zoom=zoom, limit=limit)


from .project_search import ProjectFilters


@app.get("/api/public/permit-activity")
def public_permit_activity(response: Response):
    from .permit_activity import recent_activity
    try:
        payload = recent_activity()
    except (db.psycopg.Error, RuntimeError):
        # Do not turn an unavailable database into a misleading zero count.
        raise HTTPException(status_code=503, detail="Recent permit counts are temporarily unavailable")
    response.headers['Cache-Control'] = 'public, max-age=300' if payload['status'] != 'unavailable' else 'no-store'
    return payload


@app.get("/api/projects", dependencies=[Depends(_paid_workspace_access)])
async def project_search(filters: Annotated[ProjectFilters, Query()]):
    from .project_search import search, ready
    def run():
        with db.connection() as conn:
            if not ready(conn):
                raise HTTPException(status_code=503, detail="Project collection has not completed its baseline")
            return search(filters,conn)
    return await run_in_threadpool(run)


@app.get("/api/projects/{project_id}/history", dependencies=[Depends(_paid_workspace_access)])
async def project_history(project_id: str):
    def run():
        with db.connection() as con:
            from .project_search import ready
            if not ready(con) or not con.execute("SELECT 1 FROM projects WHERE project_id=%s",(project_id,)).fetchone():
                raise HTTPException(status_code=404,detail="Project not found")
            observations=con.execute("SELECT observation_id,source_id,source_record_key,observed_at,data,source_url,baseline FROM project_observations WHERE project_id=%s ORDER BY observation_id DESC LIMIT 200",(project_id,)).fetchall()
            relationships=con.execute("SELECT entity_type,entity_key,method,confidence,evidence,recorded_at FROM project_relationships WHERE project_id=%s ORDER BY entity_type,entity_key",(project_id,)).fetchall()
            return {"observations":[dict(r) for r in observations],"relationships":[dict(r) for r in relationships]}
    return await run_in_threadpool(run)


@app.get("/api/projects/freshness")
async def project_freshness():
    from .project_search import freshness,ready
    def run():
        with db.connection() as conn:
            return {"sources":freshness(conn)} if ready(conn) else {"sources":[]}
    return await run_in_threadpool(run)


@app.get("/api/development-permits", dependencies=[Depends(_paid_workspace_access)])
def development_permits(
    min_units: int = Query(100, ge=0, le=10000),
    issued_after: date | None = None,
    q: str | None = Query(None, max_length=120),
    community: str | None = Query(None, max_length=120),
    status: str | None = Query(None, max_length=80),
    min_value: int | None = Query(None, ge=0, le=10000000000),
    max_value: int | None = Query(None, ge=0, le=10000000000),
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, object]:
    return search_development_permits(
        min_units=min_units,
        issued_after=issued_after,
        q=q,
        community=community,
        status=status,
        min_value=min_value,
        max_value=max_value,
        limit=limit,
    )


def _rental_registry_rollup() -> dict[str, object] | None:
    if not db.database_ready():
        return None
    with db.connection() as con:
        mapping = _rental_registry_by_pid(con)
    registrations = [record for records in mapping.values() for record in records]
    if not registrations:
        return None
    by_type: dict[str, dict[str, Any]] = {}
    total_units = 0
    for record in registrations:
        building_type = record.get("building_type") or "Unspecified"
        units = record.get("registered_units") or 0
        total_units += units
        entry = by_type.setdefault(building_type, {"building_type": building_type, "registrations": 0, "units": 0})
        entry["registrations"] += 1
        entry["units"] += units
    return {
        "registrations": len(registrations),
        "registered_units": total_units,
        "by_building_type": sorted(by_type.values(), key=lambda entry: -entry["units"])[:8],
        "note": "HRM residential rental registry: operator-registered rentals by PID. Registration is self-reported and lags actual rental activity.",
    }


@app.get("/api/development-units/summary", dependencies=[Depends(_paid_workspace_access)])
def units_summary() -> dict[str, object]:
    # Plain def handlers run in FastAPI's worker pool. Synchronous database
    # research inside async def would block map, login and health requests.
    payload = development_units_summary()
    rental = _rental_registry_rollup()
    if rental:
        payload["rental_registry"] = rental
    return payload


@app.get("/api/commercial/sales", dependencies=[Depends(_paid_workspace_access)])
def commercial_sales(
    q: str = Query('', max_length=120), municipality: str = Query('', max_length=120),
    date_from: date | None = None, date_to: date | None = None,
    min_price: int | None = Query(None, ge=0), max_price: int | None = Query(None, ge=0),
    positive_only: bool = True, limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0),
) -> dict[str, object]:
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, 'The sale date range is reversed.')
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(422, 'The price range is reversed.')
    if not db.database_ready():
        raise HTTPException(503, 'Commercial sale search is temporarily unavailable.')
    from .commercial_sales import search_sales
    result = search_sales(q=q, municipality=municipality, date_from=date_from, date_to=date_to,
                          min_price=min_price, max_price=max_price, positive_only=positive_only,
                          limit=limit, offset=offset)
    for item in result['results']:
        item['property'] = _property_row_to_api(item['property'])
        year = item['property'].get('yearBuilt')
        sale_year = str(item['sale']['date'] or '')[:4]
        if year and sale_year.isdigit() and int(sale_year) < year:
            item['sale']['flags'].append('sale_predates_current_improvements')
    return result


@app.get("/api/commercial/activity", dependencies=[Depends(_paid_workspace_access)])
def commercial_activity(
    q: str | None = Query(None, max_length=120),
    min_permits: int = Query(1, ge=0, le=1000),
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, object]:
    return _commercial_activity(q=q, min_permits=min_permits, limit=limit)


@app.post("/api/comparables/search", dependencies=[Depends(_paid_workspace_access)])
def comparables_search(
    request: ComparableSearchRequest,
    account: dict[str, str] | None = Depends(_optional_account),
) -> dict[str, object]:
    return search_comparables(
        location=request.location,
        property_type=request.property_type,
        acres=request.acres,
        space_sqft=request.space_sqft,
        proposed_units=request.proposed_units,
        municipality=request.municipality,
        subject_mode=request.subject_mode,
        radius_km=request.radius_km,
        suburban_exclude_communities=request.suburban_exclude_communities,
        limit=request.limit,
        engine_mode=request.engine_mode,
        sale_window_months=request.sale_window_months,
        effective_date=request.effective_date,
        account_email=account["email"] if account else None,
    )


_EVIDENCE_RUN_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
_EVIDENCE_FILES = {
    "primary.csv": "text/csv",
    "rejected.csv": "text/csv",
    "evidence.json": "application/json",
}


@app.get("/api/comparables/evidence/{run_id}/{filename}", dependencies=[Depends(_paid_workspace_access)])
async def comparable_evidence_download(run_id: str, filename: str) -> FileResponse:
    safe_run = Path(run_id).name
    safe_name = Path(filename).name
    if safe_run != run_id or not _EVIDENCE_RUN_RE.fullmatch(safe_run) or safe_name not in _EVIDENCE_FILES:
        raise HTTPException(status_code=404, detail="Evidence file not found")
    path = evidence_export_root() / safe_run / safe_name
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Evidence file not found")
    return FileResponse(path, media_type=_EVIDENCE_FILES[safe_name], filename=f"{safe_run}-{safe_name}")


@app.get("/api/comparables/subject-suggest", dependencies=[Depends(_paid_workspace_access)])
def comparable_subject_suggest(q: str = Query(..., min_length=2, max_length=120), limit: int = Query(8, ge=1, le=20)) -> dict[str, object]:
    return suggest_subjects(q=q, limit=limit)


@app.get("/api/public/property-example")
async def public_property_example() -> dict[str, object]:
    """One fixed demonstration, not an unrestricted property-research endpoint."""
    raise HTTPException(status_code=404, detail="No public example configured.")


@app.get("/api/coverage-summary")
def coverage_summary() -> dict[str, object]:
    return coverage_summary_payload()


@app.get("/api/coverage-check")
async def coverage_check(q: str = Query(..., min_length=2, max_length=160)) -> dict[str, object]:
    # Public teaser: counts and coverage flags only, never underlying values.
    return await run_in_threadpool(check_coverage, q)


@app.get("/api/coverage-suggestions")
async def public_coverage_suggestions(q: str = Query(..., min_length=3, max_length=160), limit: int = Query(5, ge=1, le=5)) -> dict[str, object]:
    return await run_in_threadpool(coverage_suggestions, q, limit)


def _mls_source_envelope() -> dict[str, object]:
    return {
        "mode": "user_supplied",
        "note": (
            "User-supplied MLS data imported under the account holder's own MLS licence. "
            f"Stored separately from ParcelSignal open-data tables (licence: {MLS_LICENCE}), "
            "visible only to this account, and excluded from open-data exports."
        ),
        "disclaimer": DISCLAIMER_TEXT,
    }


@app.post("/api/mls-comps/preview")
def mls_comps_preview(request: MlsPreviewRequest, account: dict[str, Any] = Depends(_current_subscriber)) -> dict[str, object]:
    return {**preview_mls_csv(request.csv_text), "source": _mls_source_envelope()}


@app.post("/api/mls-comps/import")
def mls_comps_import(request: MlsImportRequest, account: dict[str, Any] = Depends(_current_subscriber)) -> dict[str, object]:
    if not str(request.mapping.get("address") or "").strip():
        raise HTTPException(status_code=422, detail="The address column mapping is required — every MLS comp needs a civic address.")
    outcome = import_mls_comps(account["email"], request.csv_text, request.mapping)
    return {**outcome, "source": _mls_source_envelope()}


@app.get("/api/mls-comps")
def mls_comps_list(account: dict[str, Any] = Depends(_current_subscriber)) -> dict[str, object]:
    results = load_user_mls_comps(account["email"])
    return {"count": len(results), "results": results, "source": _mls_source_envelope()}


@app.patch("/api/mls-comps/{mls_comp_id}")
def mls_comps_patch(mls_comp_id: str, request: MlsCompPatchRequest, account: dict[str, Any] = Depends(_current_subscriber)) -> dict[str, object]:
    try:
        updated = set_mls_match(account["email"], mls_comp_id, request.matched_pid, request.matched_aan)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    if updated is None:
        raise HTTPException(status_code=404, detail="MLS comp not found")
    # The comp dict carries its own "source" provenance token, so the envelope
    # is nested rather than spread over it.
    return {"result": updated, "source": _mls_source_envelope()}


@app.delete("/api/mls-comps/{mls_comp_id}")
def mls_comps_delete(mls_comp_id: str, account: dict[str, Any] = Depends(_current_subscriber)) -> dict[str, str]:
    if not delete_mls_comp(account["email"], mls_comp_id):
        raise HTTPException(status_code=404, detail="MLS comp not found")
    return {"status": "deleted"}


@app.delete("/api/mls-comps/batch/{import_batch_id}")
def mls_comps_delete_batch(import_batch_id: str, account: dict[str, Any] = Depends(_current_subscriber)) -> dict[str, object]:
    deleted = delete_mls_batch(account["email"], import_batch_id)
    if deleted == 0:
        raise HTTPException(status_code=404, detail="Import batch not found")
    return {"status": "deleted", "count": deleted}


def _sample_address_key(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


_SAMPLE_COMPARABLE_ADDRESSES = {
    re.sub(r"\D", "", str(record.get("pid") or "")).zfill(8): _sample_address_key(record.get("civic_address") or record.get("address"))
    for record in SAMPLE_EVALUATION_RECORDS
    if str(record.get("pid") or "").strip()
}


def _has_sample_provenance(row: object) -> bool:
    if not isinstance(row, dict):
        return False
    if str(row.get("mode") or "").strip().lower() == "sample":
        return True
    if str(row.get("source") or "").strip().lower() == "sample":
        return True
    sample = row.get("sample")
    if isinstance(sample, str):
        if sample.strip().lower() == "true":
            return True
    elif bool(sample):
        return True
    # PID backstop for rows with stripped provenance markers: a live parcel
    # could legitimately share a sample PID, so require the address to
    # corroborate before rejecting.
    digits = re.sub(r"\D", "", str(row.get("pid") or ""))
    sample_address = _SAMPLE_COMPARABLE_ADDRESSES.get(digits.zfill(8)) if digits else None
    if not sample_address:
        return False
    row_address = _sample_address_key(row.get("address") or row.get("civic_address"))
    return not row_address or row_address == sample_address


@app.post("/api/reports/comparable-set", dependencies=[Depends(_paid_workspace_access)])
def comparable_set_report(request: ComparableSetReportRequest) -> dict[str, object]:
    if any(_has_sample_provenance(row) for row in (request.subject, *request.comparables)):
        raise HTTPException(
            status_code=422,
            detail="Sample evaluation records cannot be included in a generated report. Re-run the comparable search against live data and remove any sample rows before generating.",
        )
    if request.engine_mode == "resale":
        subject = dict(request.subject)
        pid = str(subject.get("pid") or subject.get("location") or "")
        if re.fullmatch(r"\d{8}", pid):
            snapshot = _property_detail_record(pid)
            subject["research_snapshot"] = snapshot
        return comparable_packet(subject, request.comparables, request.notes, _report_dir(), request.company_name, request.prepared_by, request.prepared_for, request.accent_color, request.logo_data_url)
    return generate_comparable_set_report(
        company_name=request.company_name,
        prepared_for=request.prepared_for,
        prepared_by=request.prepared_by,
        design_cue=request.design_cue,
        design_preset=request.design_preset,
        custom_design_text=request.custom_design_text,
        selected_sections=request.selected_sections,
        accent_color=request.accent_color,
        logo_data_url=request.logo_data_url,
        notes=request.notes,
        subject=request.subject,
        comparables=request.comparables,
        report_dir=_report_dir(),
    )


@app.get("/api/reports/download/{filename}", dependencies=[Depends(_paid_workspace_access)])
async def report_download(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    media_types = {
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pdf": "application/pdf",
        ".html": "text/html; charset=utf-8",
        ".json": "application/json",
        ".csv": "text/csv; charset=utf-8",
    }
    suffix = Path(safe_name).suffix.lower()
    if safe_name != filename or suffix not in media_types:
        raise HTTPException(status_code=404, detail="Report not found")
    path = _report_dir() / safe_name
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Report not found")
    return FileResponse(path, media_type=media_types[suffix], filename=safe_name)


@app.get("/api/ingestion/status")
def ingestion_status() -> dict[str, object]:
    with IngestionStorage.connect() as storage:
        payload = storage.ingestion_status()
    return {**payload, "database": db.database_label()}


@app.get("/api/source-status")
def source_status() -> dict[str, object]:
    return _source_status_payload()


@app.get("/api/refresh/status")
async def refresh_status() -> dict[str, Any]:
    return await run_in_threadpool(_refresh_status_payload)


@app.get("/api/runtime/status")
async def runtime_status() -> dict[str, object]:
    return await run_in_threadpool(pg_runtime_status)


@app.get("/api/billing/config")
async def billing_config() -> dict[str, object]:
    return billing_config_payload(load_billing_settings())


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        max_age=SESSION_TTL_HOURS * 60 * 60,
        httponly=True,
        samesite="lax",
        secure=os.environ.get("PARCELSIGNAL_SECURE_COOKIES", "").lower() in {"1", "true", "yes"},
    )


_login_failures: OrderedDict[str, tuple[int, float]] = OrderedDict()


@app.post("/api/auth/login")
async def auth_login(request: AuthRequest, response: Response) -> dict[str, object]:
    account_email, account_password = _test_account_credentials()
    email = request.email.strip().lower()
    failures, blocked_until = _login_failures.get(email, (0, 0))
    if failures >= 10 and blocked_until > time.monotonic():
        raise HTTPException(status_code=429, detail="Too many failed sign-in attempts. Try again in 10 minutes.", headers={"Retry-After": "600"})
    if blocked_until <= time.monotonic(): failures = 0
    if (account_email and account_password and hmac.compare_digest(email.encode("utf-8"), account_email.encode("utf-8"))
            and hmac.compare_digest(request.password.encode("utf-8"), account_password.encode("utf-8"))):
        account = _account_payload(account_email)
    else:
        user = await run_in_threadpool(accounts.authenticate, email, request.password)
        if user is None:
            _login_failures[email] = (failures + 1, time.monotonic() + 600)
            _login_failures.move_to_end(email)
            while len(_login_failures) > 10000: _login_failures.popitem(last=False)
            raise HTTPException(status_code=401, detail="Invalid email or password")
        account = _user_account_payload(user)
    _login_failures.pop(email, None)
    token = _sign_session(account["email"], account.get("session_version", 0))
    _set_session_cookie(response, token)
    return {"status": "ok", "token": token, "account": account}


@app.post("/api/auth/signup")
async def auth_signup(request: SignupRequest, response: Response, background: BackgroundTasks) -> dict[str, object]:
    account_email, _ = _test_account_credentials()
    if request.email.strip().lower() == account_email:
        raise HTTPException(status_code=409, detail="An account already exists for this email. Sign in instead.")
    try:
        user = await run_in_threadpool(
            accounts.create_user, request.email, request.password, request.name, request.organization
        )
    except accounts.DuplicateAccountError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except accounts.AccountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    background.add_task(account_mail.dispatch)
    account = _user_account_payload(user)
    token = _sign_session(account["email"], account.get("session_version", 0))
    _set_session_cookie(response, token)
    return {"status": "ok", "token": token, "account": account}


@app.post("/api/auth/forgot-password")
async def forgot_password(request: EmailRequest, background: BackgroundTasks):
    await run_in_threadpool(account_mail.request_token, request.email, "reset")
    background.add_task(account_mail.dispatch)
    return {"status": "ok", "message": "If an account exists for that email, a password reset link will arrive shortly."}


@app.post("/api/auth/reset-password")
async def reset_password(request: ResetPasswordRequest, response: Response, background: BackgroundTasks):
    try:
        await run_in_threadpool(account_mail.consume_token, request.token, "reset", request.password)
    except accounts.AccountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    response.delete_cookie(SESSION_COOKIE_NAME)
    background.add_task(account_mail.dispatch)
    return {"status": "ok", "message": "Password updated. Sign in with your new password."}


@app.post("/api/auth/verify-email")
async def verify_email(request: TokenRequest):
    try:
        await run_in_threadpool(account_mail.consume_token, request.token, "verify")
    except accounts.AccountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"status": "ok", "message": "Email verified."}


@app.post("/api/auth/resend-verification")
async def resend_verification(background: BackgroundTasks, account: dict = Depends(_current_account)):
    await run_in_threadpool(account_mail.request_token, account["email"], "verify")
    background.add_task(account_mail.dispatch)
    return {"status": "ok", "message": "If verification is needed, a link will arrive shortly. Please allow a minute between requests."}


@app.post("/api/auth/change-password")
async def change_password(request: ChangePasswordRequest, response: Response, background: BackgroundTasks, account: dict = Depends(_current_account)):
    try:
        await run_in_threadpool(account_mail.change_password, account["email"], request.current_password, request.password)
    except accounts.AccountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    user = await run_in_threadpool(accounts.get_user_by_email, account["email"])
    updated = _user_account_payload(user)
    token = _sign_session(updated["email"], updated["session_version"])
    _set_session_cookie(response, token)
    background.add_task(account_mail.dispatch)
    return {"status": "ok", "token": token, "account": updated}


@app.patch("/api/auth/profile")
async def update_profile(request: ProfileRequest, account: dict = Depends(_current_account)):
    def update():
        with accounts._users_db() as conn:
            row = conn.execute("UPDATE users SET name=%s,organization=%s,updated_at=%s WHERE email=%s RETURNING *",
                (request.name.strip(),request.organization.strip(),accounts._now_iso(),account["email"])).fetchone()
            if not row: raise HTTPException(status_code=400, detail="Profile changes are unavailable for the preview account.")
            return _user_account_payload(dict(row))
    return {"status": "ok", "account": await run_in_threadpool(update)}


@app.get("/api/auth/me")
async def auth_me(
    response: Response,
    account: dict[str, Any] = Depends(_current_account),
    authorization: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> dict[str, object]:
    # _current_account has already checked the signature, expiry, and account.
    # Renew near expiry, including older 12-hour tokens, without rotating on
    # every refresh (which would also retrigger the SPA's session check).
    token = session_cookie
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    body = token.rsplit(".", 1)[0]
    payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    result: dict[str, object] = {"status": "ok", "account": account}
    response.headers["Cache-Control"] = "no-store"
    if int(payload["exp"]) <= int((datetime.now(UTC) + timedelta(hours=SESSION_RENEWAL_HOURS)).timestamp()):
        renewed = _sign_session(account["email"], account.get("session_version", 0))
        _set_session_cookie(response, renewed)
        result["token"] = renewed
    return result


@app.get('/api/assignments', dependencies=[Depends(_paid_workspace_access)])
async def assignment_list(account: dict[str, Any] = Depends(_current_account)):
    results = await run_in_threadpool(assignment_store.list_assignments, account['email'])
    return {'results': results, 'outcomes': assignment_store.summarize_evaluations(results)}


@app.get('/api/assignments/{assignment_id}', dependencies=[Depends(_paid_workspace_access)])
async def assignment_get(assignment_id: uuid.UUID, account: dict[str, Any] = Depends(_current_account)):
    document = await run_in_threadpool(assignment_store.get_assignment, account['email'], assignment_id)
    if document is None:
        raise HTTPException(status_code=404, detail='Assignment not found')
    return document


@app.put('/api/assignments/{assignment_id}', dependencies=[Depends(_paid_workspace_access)])
async def assignment_save(assignment_id: uuid.UUID, request: assignment_store.AssignmentSave, account: dict[str, Any] = Depends(_current_account)):
    if assignment_id != request.document.id:
        raise HTTPException(status_code=400, detail='Assignment identity does not match the URL')
    try:
        return await run_in_threadpool(assignment_store.save_assignment, account['email'], assignment_id, request)
    except assignment_store.AssignmentConflict as error:
        raise HTTPException(status_code=409, detail={'code': 'assignment_conflict', 'current': error.current}) from None
    except ValueError as error:
        raise HTTPException(status_code=413, detail=str(error)) from None


@app.post("/api/auth/logout")
async def auth_logout(response: Response) -> dict[str, str]:
    response.delete_cookie(SESSION_COOKIE_NAME, samesite="lax")
    return {"status": "ok"}


@app.get("/api/saved-searches")
def saved_searches(account: dict[str, Any] = Depends(_current_subscriber)) -> dict[str, object]:
    with _product_db() as con:
        rows = con.execute(
            "SELECT * FROM saved_searches WHERE account_email = %s ORDER BY updated_at DESC",
            (account["email"],),
        ).fetchall()
        return {"count": len(rows), "results": [_saved_search_row(row) for row in rows]}


def _save_search(request,account,search_id=None):
    from .project_delivery import baseline
    now=_now_iso()
    id=search_id or f"saved_{uuid.uuid4().hex}"
    with _product_db() as con:
        with con.transaction():
            con.execute('SELECT pg_advisory_xact_lock(781943061)')
            con.execute('SELECT pg_advisory_xact_lock(hashtextextended(current_schema() || %s,0))',(id,))
            if search_id and not con.execute("SELECT 1 FROM saved_searches WHERE saved_search_id=%s AND account_email=%s FOR UPDATE",(id,account["email"])).fetchone():
                raise HTTPException(status_code=404,detail="Saved search not found")
            if request.search_type!='property':
                from .project_search import ready
                if not ready(con):
                    raise HTTPException(status_code=503,detail="Project collection has not completed its baseline")
            last,next_at=baseline(con,request)
            if search_id:
                con.execute("""UPDATE saved_searches SET name=%s,filters_json=%s,frequency=%s,alert=%s,paused=%s,
                    search_type=%s,changes=%s,delivery_time=%s,delivery_weekday=%s,last_event_id=%s,next_run_at=%s,
                    generation=generation+1,updated_at=%s WHERE saved_search_id=%s AND account_email=%s""",
                    (request.name.strip(),json.dumps(request.filters),request.frequency,request.alert,int(request.paused),request.search_type,
                     request.changes,request.delivery_time,request.delivery_weekday,last,next_at,now,id,account["email"]))
                con.execute("UPDATE project_deliveries SET status='cancelled' WHERE saved_search_id=%s AND status IN ('pending','failed')",(id,))
            else:
                con.execute("""INSERT INTO saved_searches(saved_search_id,account_email,name,filters_json,frequency,alert,paused,
                    search_type,changes,delivery_time,delivery_weekday,last_event_id,next_run_at,created_at,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (id,account["email"],request.name.strip(),json.dumps(request.filters),request.frequency,request.alert,int(request.paused),
                     request.search_type,request.changes,request.delivery_time,request.delivery_weekday,last,next_at,now,now))
            return _saved_search_row(con.execute("SELECT * FROM saved_searches WHERE saved_search_id=%s",(id,)).fetchone())


@app.post("/api/saved-searches")
async def create_saved_search(request: SavedSearchRequest, account: dict[str, Any] = Depends(_current_subscriber)):
    return await run_in_threadpool(_save_search,request,account)


@app.put("/api/saved-searches/{saved_search_id}")
async def update_saved_search(saved_search_id: str, request: SavedSearchRequest, account: dict[str, Any] = Depends(_current_subscriber)):
    return await run_in_threadpool(_save_search,request,account,saved_search_id)


@app.delete("/api/saved-searches/{saved_search_id}")
def delete_saved_search(saved_search_id: str, account: dict[str, Any] = Depends(_current_subscriber)) -> dict[str, str]:
    with _product_db() as con:
        result = con.execute(
            "DELETE FROM saved_searches WHERE saved_search_id = %s AND account_email = %s",
            (saved_search_id, account["email"]),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Saved search not found")
        return {"status": "deleted"}


@app.post("/api/saved-searches/{saved_search_id}/run")
def run_saved_search(saved_search_id: str, account: dict[str, Any] = Depends(_current_subscriber)) -> dict[str, object]:
    with _product_db() as con:
        row = con.execute(
            "SELECT * FROM saved_searches WHERE saved_search_id = %s AND account_email = %s",
            (saved_search_id, account["email"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Saved search not found")
        filters = json.loads(row["filters_json"])
        if row.get("search_type","property")=="property":
            results = _properties_for_export(filters)
        else:
            from .project_search import search,ProjectFilters
            results = search(ProjectFilters.model_validate(filters),con)["results"]
        now = _now_iso()
        con.execute(
            "UPDATE saved_searches SET last_run_at = %s, last_count = %s, updated_at = %s WHERE saved_search_id = %s",
            (now, len(results), now, saved_search_id),
        )
        updated = con.execute("SELECT * FROM saved_searches WHERE saved_search_id = %s", (saved_search_id,)).fetchone()
        return {"savedSearch": _saved_search_row(updated), "results": results[:50]}


@app.get("/api/project-deliveries")
async def project_deliveries(account: dict[str,Any] = Depends(_current_subscriber)):
    def run():
        with _product_db() as con:
            rows=con.execute("SELECT delivery_id,saved_search_id,status,payload,created_at,attempts,last_error FROM project_deliveries WHERE account_email=%s ORDER BY created_at DESC LIMIT 50",(account["email"],)).fetchall()
            from .project_delivery import email_configured
            return {"results":[dict(r) for r in rows],"email_configured":email_configured()}
    return await run_in_threadpool(run)


@app.get("/api/exports")
def export_jobs(account: dict[str, Any] = Depends(_current_subscriber)) -> dict[str, object]:
    with _product_db() as con:
        rows = con.execute(
            "SELECT * FROM export_jobs WHERE account_email = %s ORDER BY created_at DESC",
            (account["email"],),
        ).fetchall()
        return {"count": len(rows), "results": [_export_row(row) for row in rows]}


@app.post("/api/exports")
def create_export_job(request: ExportJobRequest, account: dict[str, Any] = Depends(_current_subscriber)) -> dict[str, object]:
    export_type = request.type.strip().lower()
    if export_type not in {"properties_csv", "permits_csv", "comparable_report_md"}:
        raise HTTPException(status_code=400, detail="Unsupported export type")

    job_id = f"export_{uuid.uuid4().hex}"
    created_at = _now_iso()
    fmt = "Markdown" if export_type == "comparable_report_md" else "CSV"
    ext = "md" if export_type == "comparable_report_md" else "csv"
    filename = f"{job_id}-{export_type}.{ext}"
    path = _export_dir() / filename
    with _product_db() as con:
        con.execute(
            """
            INSERT INTO export_jobs (
                export_job_id, account_email, export_type, source, format, status, records,
                size_bytes, filename, file_path, created_at
            ) VALUES (%s, %s, %s, %s, %s, 'Processing', 0, 0, %s, %s, %s)
            """,
            (job_id, account["email"], export_type, request.source, fmt, filename, str(path), created_at),
        )
        try:
            if export_type == "properties_csv":
                records = _write_csv(
                    path,
                    _with_export_lineage(_properties_for_export(request.filters)),
                    [
                        "id", "address", "pid", "municipality", "community", "type", "assessed", "prevAssessed", "change",
                        "lot", "bldArea", "yearBuilt", "units", "zoningCode", "latestSaleDate", "latestSalePrice",
                        "salesCount", "permitCount", "permitValueSum", "estimatedAnnualTax", "isCapped", "lat", "lng",
                        "source", "lastUpdated", "export_generated_at", "dataset_build",
                    ],
                )
            elif export_type == "permits_csv":
                records = _write_csv(
                    path,
                    _with_export_lineage(_permits_for_export(request.filters)),
                    [
                        "permit_number", "pid", "pids", "address", "community", "stage", "submitted_date", "issued_date", "estimated_project_value",
                        "existing_units", "net_new_units", "total_end_units", "status", "description", "categories", "trade_tags", "source_url",
                        "source_dataset", "source_record_key", "source_fetched_at", "export_generated_at", "dataset_build",
                    ],
                )
            else:
                records = _write_comparable_report(path, account, request.filters)
            con.execute(
                """
                UPDATE export_jobs
                SET status = 'Ready', records = %s, size_bytes = %s, completed_at = %s
                WHERE export_job_id = %s
                """,
                (records, path.stat().st_size, _now_iso(), job_id),
            )
            row = con.execute("SELECT * FROM export_jobs WHERE export_job_id = %s", (job_id,)).fetchone()
            return _export_row(row)
        except Exception as exc:
            con.execute(
                "UPDATE export_jobs SET status = 'Failed', error_message = %s, completed_at = %s WHERE export_job_id = %s",
                (str(exc), _now_iso(), job_id),
            )
            raise


@app.get("/api/exports/{export_job_id}/download")
def download_export(export_job_id: str, account: dict[str, Any] = Depends(_current_subscriber)) -> Response:
    with _product_db() as con:
        row = con.execute(
            "SELECT * FROM export_jobs WHERE export_job_id = %s AND account_email = %s",
            (export_job_id, account["email"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Export not found")
        file_path = Path(row["file_path"] or "")
        if row["status"] != "Ready" or not row["file_path"] or not file_path.exists():
            raise HTTPException(status_code=409, detail="Export is not ready")
        media_type = "text/markdown" if row["format"] == "Markdown" else "text/csv"
        filename = Path(row["filename"] or file_path.name).name
        return Response(
            content=file_path.read_text(encoding="utf-8"),
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )


@app.post("/api/billing/checkout")
async def billing_checkout(request: CheckoutRequest, account: dict[str, Any] = Depends(_current_account)) -> dict[str, object]:
    email = str(account["email"])
    if not load_billing_settings().configured:
        raise HTTPException(
            status_code=503,
            detail={"code": "billing_unconfigured", "message": "Online checkout is temporarily unavailable."},
        )

    def _start_checkout() -> dict[str, str]:
        user = accounts.get_user_by_email(email)
        customer_id = str(user["stripe_customer_id"]) if user and user.get("stripe_customer_id") else None
        result = create_beta_checkout_session(email=email, amount_cents=request.amount_cents, customer_id=customer_id)
        # Remember the Stripe customer so repeat checkouts and the billing
        # portal reuse it (the evaluation account has no user row to update).
        if user is not None and not customer_id and result.get("customer_id"):
            accounts.set_stripe_customer(email, result["customer_id"])
        return {"url": result["url"], "session_id": result["session_id"]}

    try:
        return await run_in_threadpool(_start_checkout)
    except BillingConfigurationError as exc:
        raise HTTPException(status_code=503, detail={"code": "billing_unconfigured", "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"code": "invalid_amount", "message": str(exc)}) from exc


@app.post("/api/billing/portal")
async def billing_portal(account: dict[str, Any] = Depends(_current_account)) -> dict[str, object]:
    email = str(account["email"])

    def _start_portal() -> dict[str, str]:
        user = accounts.get_user_by_email(email)
        if user is None or not user.get("stripe_customer_id"):
            raise HTTPException(status_code=409, detail={"code": "no_billing_profile", "message": "No billing profile exists for this account yet."})
        return create_portal_session(customer_id=str(user["stripe_customer_id"]))

    try:
        return await run_in_threadpool(_start_portal)
    except BillingConfigurationError as exc:
        raise HTTPException(status_code=503, detail={"code": "billing_unconfigured", "message": str(exc)}) from exc


def _apply_billing_event(event: Any) -> None:
    event_type = str(event.get("type") or "")
    obj = (event.get("data") or {}).get("object") or {}
    if event_type == "checkout.session.completed":
        if str(obj.get("mode") or "") != "subscription":
            return
        metadata = obj.get("metadata") or {}
        email = metadata.get("parcelsignal_email") or (obj.get("customer_details") or {}).get("email")
        if not email:
            return
        accounts.apply_subscription_state(
            email=str(email),
            customer_id=str(obj["customer"]) if obj.get("customer") else None,
            subscription_id=str(obj["subscription"]) if obj.get("subscription") else None,
            status="active",
            amount_cents=obj.get("amount_total"),
            currency=obj.get("currency"),
        )
    elif event_type in {"customer.subscription.created", "customer.subscription.updated", "customer.subscription.deleted"}:
        customer_id = str(obj.get("customer") or "")
        metadata = obj.get("metadata") or {}
        email = metadata.get("parcelsignal_email")
        if not customer_id and not email:
            return
        status = "canceled" if event_type.endswith("deleted") else str(obj.get("status") or "")
        items = ((obj.get("items") or {}).get("data") or [])
        price = (items[0].get("price") or {}) if items else {}
        period_end = obj.get("current_period_end") or (items[0].get("current_period_end") if items else None)
        accounts.apply_subscription_state(
            email=str(email) if email else None,
            customer_id=customer_id or None,
            subscription_id=str(obj.get("id")) if obj.get("id") else None,
            status=status or None,
            amount_cents=price.get("unit_amount"),
            currency=price.get("currency"),
            current_period_end=datetime.fromtimestamp(int(period_end), UTC).isoformat() if period_end else None,
            # Newer Stripe API versions report a period-end cancellation via a
            # `cancel_at` timestamp while `cancel_at_period_end` stays false.
            cancel_at_period_end=bool(obj.get("cancel_at_period_end")) or obj.get("cancel_at") is not None,
        )
    elif event_type == "invoice.payment_failed":
        customer_id = obj.get("customer")
        if customer_id:
            accounts.apply_subscription_state(customer_id=str(customer_id), status="past_due")


@app.post("/api/billing/webhook")
async def billing_webhook(request: Request) -> dict[str, str]:
    payload = await request.body()
    signature = request.headers.get("stripe-signature")
    try:
        event = await run_in_threadpool(verify_webhook, payload, signature)
    except BillingConfigurationError as exc:
        raise HTTPException(status_code=503, detail={"code": "billing_unconfigured", "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await run_in_threadpool(_apply_billing_event, event)
    return {"status": "ok"}


@app.get("/hrm/permits/preview")
def hrm_permits_preview(layer: str, start: date, end: date, limit: int = 5) -> dict[str, object]:
    try:
        return fetch_hrm_permits_preview(layer=layer, start=start, end=end, limit=cap_preview_limit(limit))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HrmArcGISError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


class FeedbackReport(BaseModel):
    # This endpoint is unauthenticated (anyone can file feedback from the
    # widget), so bound every field: without caps a curl loop could fill the
    # local storage via reports.jsonl. Oversized payloads 422 at validation.
    category: str = Field(max_length=80)
    details: str = Field(max_length=8000)
    email: str | None = Field(default=None, max_length=254)
    screenshot: str | None = Field(default=None, max_length=3_000_000)
    session_data: dict[str, object] = Field(default_factory=dict)


@app.post("/api/feedback")
def submit_feedback(report: FeedbackReport):
    from . import owner_reports
    try:
        result = owner_reports.submit(report.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Preserve the existing host feedback relay. PostgreSQL is authoritative;
    # a relay disk failure must not discard an already accepted report.
    try:
        directory = Path(os.environ.get('PARCELSIGNAL_FEEDBACK_HISTORY', 'feedback/reports.jsonl'))
        directory.parent.mkdir(parents=True, exist_ok=True)
        session_data = report.session_data if len(json.dumps(report.session_data, default=str)) <= 8000 else {'note': 'Session context exceeded size limit'}
        entry = {'id': result['id'], 'timestamp': datetime.now(UTC).isoformat(), 'category': report.category,
                 'details': report.details, 'email': report.email, 'screenshot_size': len(report.screenshot or ''), 'session_data': session_data}
        with directory.open('a', encoding='utf-8') as history:
            history.write(json.dumps(entry, default=str) + '\n')
    except OSError:
        print('[FEEDBACK] Saved to inbox; legacy relay file unavailable.', flush=True)
    return result


def mount_static_frontend(static_dir: Path | None = None) -> None:
    configured_static_dir = os.environ.get("FRONTEND_DIST_DIR")
    root = static_dir or (Path(configured_static_dir) if configured_static_dir else None)
    if root is None:
        package_root = Path(__file__).resolve().parents[1]
        candidates = (package_root / "dist", package_root.parent / "dist")
        root = next((candidate for candidate in candidates if (candidate / "index.html").exists()), candidates[0])
    index = root / "index.html"
    if not index.exists():
        return

    assets = root / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def frontend(full_path: str) -> FileResponse:
        candidate = root / full_path
        if candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index)


from .integration_api import router as integration_router
app.include_router(integration_router(_current_subscriber,_property_detail_record))

from .owner_api import router as owner_router
app.include_router(owner_router(_current_account))


@app.post('/api/usage/events', status_code=204)
async def usage_events(payload: map_usage.EventBatch, request: Request, authorization: str | None = Header(default=None)):
    if not _check_usage_request(request):
        return Response(status_code=204)
    if authorization:
        try:
            account = await _current_account(authorization, None)
        except HTTPException:
            return Response(status_code=204)
        if map_usage.internal_email(account['email']):
            for visitor in {e.visitor_id for e in payload.events}:
                await run_in_threadpool(map_usage.exclude, visitor)
            return Response(status_code=204)
    await run_in_threadpool(map_usage.record, payload.events)
    return Response(status_code=204)


@app.post('/api/usage/exclude', status_code=204)
async def usage_exclude(payload: map_usage.Exclusion, request: Request):
    if _check_usage_request(request, allow_automation=True):
        await run_in_threadpool(map_usage.exclude, payload.visitor_id)
    return Response(status_code=204)


@app.get('/api/usage/summary')
async def usage_summary(response: Response, account: dict = Depends(_current_account)):
    if account['email'].lower() not in map_usage.owner_emails():
        raise HTTPException(status_code=403, detail='Owner access required')
    response.headers['Cache-Control'] = 'private, no-store'
    return await run_in_threadpool(map_usage.summary)


mount_static_frontend()
