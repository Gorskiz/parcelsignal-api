"""User-supplied MLS comp imports.

Users (appraisers/agents) export comps from their own MLS system (NSAR uses
Paragon, but column layouts vary) and import them here. Imported rows live in
the ``user_mls_comps`` table — never in the open-data tables — carry the
``user_mls`` provenance token and "user-supplied MLS" licence class, and are
scoped to the importing account. They are matched against property_intelligence
by PID/civic address so ParcelSignal assessment/permit/zoning context can be
merged in at read time, but the MLS-supplied sale evidence always wins.
"""

from __future__ import annotations

import csv
import io
import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from . import db
from .property_search import property_search_clause
from .comparables import (
    _FIELD_ALIASES,
    _clean_text,
    _coalesced_expr,
    _float_or_none,
    _int_or_none,
    _normalize_db_row,
    _normalize_pid,
    _normalized_lookup_text,
    _parse_date,
    _table_columns,
    _table_exists,
)

MLS_SOURCE_TOKEN = "user_mls"
MLS_LICENCE = "user-supplied MLS"

MAX_IMPORT_ROWS = 500
PREVIEW_SAMPLE_ROWS = 5
MAX_CANDIDATES_STORED = 5

# Target field -> header synonyms (normalized with _normalized_lookup_text
# before comparison, so "MLS® #" and "mls number" both collapse to "mls...").
# Covers Paragon/NSAR export headers plus generic spreadsheet names. Address is
# the only required field.
MLS_TARGET_FIELDS: dict[str, tuple[str, ...]] = {
    "mls_number": ("mls® #", "mls #", "mls#", "mls number", "mls no", "mls", "ml #", "ml number", "listing id", "listing number"),
    "address": ("address", "civic address", "street address", "property address", "full address", "location address"),
    "community": ("city", "community", "area", "town", "sub area", "subdivision", "location"),
    "pid": ("pid", "pid #", "parcel id", "parcel identifier"),
    "list_price": ("list price", "listing price", "lp", "current price", "orig price", "original price", "asking price"),
    "sold_price": ("sold price", "sale price", "sp", "close price", "closing price", "selling price", "sold for"),
    "sold_date": ("sold date", "sale date", "close date", "closing date", "settled date", "date sold"),
    "days_on_market": ("dom", "cdom", "adom", "days on market", "market days", "days on mkt"),
    "bedrooms": ("bedrooms", "beds", "br", "bdrms", "total bedrooms", "beds total"),
    "bathrooms": ("bathrooms", "baths", "ba", "total baths", "baths total", "full baths"),
    "square_footage": ("sqft", "sq ft", "square feet", "square footage", "tla", "total living area", "living area", "above grade sqft", "finished area"),
    "year_built": ("year built", "yr built", "yr blt", "built", "year blt"),
    "agent_remarks": ("remarks", "agent remarks", "public remarks", "realtor remarks", "comments", "description"),
}

MLS_NUMERIC_INT_FIELDS = {"list_price", "sold_price", "days_on_market", "bedrooms", "year_built"}
MLS_NUMERIC_FLOAT_FIELDS = {"bathrooms", "square_footage"}

MATCH_CONFIDENCE_ORDER = ("high", "medium", "low", "none")

_USER_MLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_mls_comps (
    mls_comp_id TEXT PRIMARY KEY,
    account_email TEXT NOT NULL,
    import_batch_id TEXT NOT NULL,
    mls_number TEXT,
    address TEXT NOT NULL,
    community TEXT,
    pid TEXT,
    list_price INTEGER,
    sold_price INTEGER,
    sold_date TEXT,
    days_on_market INTEGER,
    bedrooms INTEGER,
    bathrooms REAL,
    square_footage REAL,
    year_built INTEGER,
    agent_remarks TEXT,
    matched_pid TEXT,
    matched_aan TEXT,
    match_confidence TEXT NOT NULL DEFAULT 'none',
    match_method TEXT NOT NULL DEFAULT 'unmatched',
    match_candidates_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_mls_comps_account
ON user_mls_comps (account_email);
"""

# Street-suffix canonicalization mirroring scripts/build_property_intelligence.py
# norm_text so "123 Main Street" and "123 MAIN ST" compare equal.
_ADDRESS_TOKEN_REPLACEMENTS = {
    "street": "st",
    "road": "rd",
    "avenue": "ave",
    "av": "ave",
    "drive": "dr",
    "lane": "ln",
    "highway": "hwy",
    "boulevard": "blvd",
    "crescent": "cres",
    "cr": "cres",
    "court": "crt",
    "ct": "crt",
    "terrace": "terr",
    "ter": "terr",
    "saint": "st",
}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------
# CSV parsing and header mapping


def parse_csv_text(csv_text: str) -> dict[str, Any]:
    """Parse pasted/uploaded CSV text into headers + row dicts.

    Sniffs the delimiter (Paragon can export tab-delimited), strips a UTF-8
    BOM, skips fully-empty rows, and caps the row count at MAX_IMPORT_ROWS.
    """

    text = csv_text.lstrip("﻿").strip()
    if not text:
        return {"headers": [], "rows": [], "delimiter": ",", "row_count": 0, "truncated": False}
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    raw_rows = [row for row in reader if any(_clean_text(cell) for cell in row)]
    if not raw_rows:
        return {"headers": [], "rows": [], "delimiter": delimiter, "row_count": 0, "truncated": False}
    headers = []
    for position, cell in enumerate(raw_rows[0]):
        base = _clean_text(cell) or f"column_{position + 1}"
        header, suffix = base, 2
        while header in headers:
            header = f"{base} ({suffix})"
            suffix += 1
        headers.append(header)
    data_rows = raw_rows[1:]
    truncated = len(data_rows) > MAX_IMPORT_ROWS
    rows = [
        {headers[position]: _clean_text(cell) for position, cell in enumerate(row) if position < len(headers)}
        for row in data_rows[:MAX_IMPORT_ROWS]
    ]
    return {
        "headers": headers,
        "rows": rows,
        "delimiter": delimiter,
        "row_count": len(rows),
        "truncated": truncated,
    }


def suggest_mapping(headers: list[str]) -> dict[str, str | None]:
    """Suggest a target-field -> CSV-header mapping from header names."""

    normalized_headers = [(header, _normalized_lookup_text(header)) for header in headers]
    used: set[str] = set()
    mapping: dict[str, str | None] = {}
    for field, synonyms in MLS_TARGET_FIELDS.items():
        normalized_synonyms = [_normalized_lookup_text(synonym) for synonym in synonyms]
        chosen: str | None = None
        for header, normalized in normalized_headers:
            if header in used or not normalized:
                continue
            if normalized in normalized_synonyms:
                chosen = header
                break
        if chosen is None:
            for header, normalized in normalized_headers:
                if header in used or not normalized:
                    continue
                if any(len(synonym) >= 4 and synonym in normalized for synonym in normalized_synonyms):
                    chosen = header
                    break
        if chosen is not None:
            used.add(chosen)
        mapping[field] = chosen
    return mapping


def _parse_money(value: Any) -> int | None:
    text = re.sub(r"[^0-9.\-]", "", str(value or ""))
    if not text or text in {"-", "."}:
        return None
    try:
        return int(round(float(text)))
    except (ValueError, OverflowError):
        return None


def _parse_iso_date(value: Any) -> str | None:
    parsed = _parse_date(value)
    return parsed.isoformat() if parsed else None


def normalize_rows(raw_rows: list[dict[str, str]], mapping: dict[str, str | None]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply a confirmed header mapping and coerce values.

    Returns (rows, skipped); rows missing an address are skipped with a reason
    rather than silently dropped.
    """

    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for position, raw in enumerate(raw_rows):
        record: dict[str, Any] = {}
        for field in MLS_TARGET_FIELDS:
            header = mapping.get(field)
            value = _clean_text(raw.get(header)) if header else ""
            if not value:
                record[field] = None
            elif field in {"list_price", "sold_price"}:
                record[field] = _parse_money(value)
            elif field == "sold_date":
                record[field] = _parse_iso_date(value)
            elif field in MLS_NUMERIC_INT_FIELDS:
                record[field] = _int_or_none(re.sub(r"[^0-9.\-]", "", value))
            elif field in MLS_NUMERIC_FLOAT_FIELDS:
                record[field] = _float_or_none(re.sub(r"[^0-9.\-]", "", value))
            else:
                record[field] = value
        if record.get("pid"):
            record["pid"] = _normalize_pid(record["pid"])
        if not _clean_text(record.get("address")):
            skipped.append({"row": position + 1, "reason": "missing address", "values": raw})
            continue
        rows.append(record)
    return rows, skipped


# ---------------------------------------------------------------------------
# Matching against property_intelligence


def _normalize_address(value: Any) -> str:
    tokens = re.sub(r"[^a-z0-9]+", " ", _clean_text(value).lower()).split()
    canonical = [_ADDRESS_TOKEN_REPLACEMENTS.get(token, token) for token in tokens]
    return " ".join(canonical)


def _addresses_agree(import_address: str, record_address: str) -> bool:
    imported = _normalize_address(import_address.split(',')[0])
    recorded = _normalize_address(record_address.split(',')[0])
    if not imported or not recorded:
        return False
    # Ignore comma-separated locality tails, but require the full civic address.
    # A street extension or direction is part of the property's identity.
    return imported == recorded


def _community_agrees(row: dict[str, Any], record: dict[str, Any]) -> bool:
    community = _normalized_lookup_text(row.get("community"))
    if not community:
        return False
    municipality = _clean_text(record.get("municipality"))
    short_municipality = re.sub(r'\([^)]*\)', '', municipality)
    short_municipality = re.sub(
        r'\b(?:municipality|municipal|muni|regional|county|district|town|city|of|the)\b',
        '', short_municipality, flags=re.I)
    names = {
        _normalized_lookup_text(record.get("community")),
        _normalized_lookup_text(municipality),
        _normalized_lookup_text(short_municipality),
    }
    return community in names


def _candidate_summary(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "pid": _normalize_pid(record.get("pid")),
        "aan": _clean_text(record.get("id")),
        "civic_address": record.get("address") or "",
        "community": record.get("community") or "",
        "municipality": record.get("municipality") or "",
    }


def _match_outcome(record: dict[str, Any] | None, confidence: str, method: str, candidates: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "matched_pid": _normalize_pid(record.get("pid")) if record else "",
        "matched_aan": _clean_text(record.get("id")) if record else "",
        "match_confidence": confidence,
        "match_method": method,
        "candidates": candidates or ([_candidate_summary(record)] if record else []),
    }


def _pi_rows(con: Any, columns: set[str], where: str, params: list[Any], limit: int) -> list[dict[str, Any]]:
    cursor = con.execute(
        f"SELECT * FROM property_intelligence WHERE {where} LIMIT %s",
        [*params, limit],
    )
    names = [description[0] for description in cursor.description]
    return [_normalize_db_row(dict(zip(names, tuple(row)))) for row in cursor.fetchall()]


def match_row(con: Any, columns: set[str], row: dict[str, Any]) -> dict[str, Any]:
    """Match one imported comp against property_intelligence.

    Tiers: PID exact > civic address + community > civic address alone >
    ambiguous (candidates surfaced for the user to pick) > unmatched.
    """

    pid = _normalize_pid(row.get("pid"))
    if pid:
        pid_expr = _coalesced_expr(columns, _FIELD_ALIASES["pid"])
        candidates = _pi_rows(con, columns, f"{pid_expr} IN (%s, %s)", [pid, pid.lstrip("0") or pid], MAX_CANDIDATES_STORED + 1)
        if len(candidates) == 1:
            return _match_outcome(candidates[0], "high", "pid_exact")
        if candidates:
            corroborated = [candidate for candidate in candidates
                if _addresses_agree(_clean_text(row.get("address")), candidate.get("address") or "")]
            if len(candidates) <= MAX_CANDIDATES_STORED and len(corroborated) == 1:
                return _match_outcome(corroborated[0], "high", "pid_exact")
            return _match_outcome(None, "low", "pid_ambiguous",
                candidates=[_candidate_summary(candidate) for candidate in candidates[:MAX_CANDIDATES_STORED]])

    address = _clean_text(row.get("address"))
    if not address:
        return _match_outcome(None, "none", "unmatched")
    address_expr = _coalesced_expr(columns, _FIELD_ALIASES["address"])
    number_match = re.match(r"\s*(\d+)", address)
    if number_match:
        like = f"{number_match.group(1)}%"
    else:
        first_word = re.sub(r"[^A-Za-z0-9]", "", address.split(",")[0].split()[0]) if address.split() else ""
        if not first_word:
            return _match_outcome(None, "none", "unmatched")
        like = f"%{first_word}%"
    if "civic_address" in columns:
        civic = address.split(',')[0]
        variants = {civic, re.sub(r'\bsaint\b', 'St', civic, flags=re.I),
                    re.sub(r'\bst\b', 'Saint', civic, flags=re.I)}
        clauses, params = [], []
        for variant in sorted(variants):
            part, values = property_search_clause(variant, columns)
            clauses.append(f"({part})")
            params.extend(values)
        clause = ' OR '.join(clauses)
    else:
        clause, params = f"{address_expr} ILIKE %s", [like]
    raw_candidates = _pi_rows(con, columns, clause, params, 41)
    candidates = [
        candidate
        for candidate in raw_candidates
        if _addresses_agree(address, candidate.get("address") or "")
        # Civic agreement cannot override a conflicting supplied parcel ID.
        and (not pid or _normalize_pid(candidate.get("pid")) in ("", pid))
    ]
    if _clean_text(row.get("community")):
        candidates = [candidate for candidate in candidates if _community_agrees(row, candidate)
            or not (_clean_text(candidate.get("community")) or _clean_text(candidate.get("municipality")))]
    if not candidates:
        return _match_outcome(None, "none", "unmatched")
    if len(raw_candidates) > 40:
        return _match_outcome(None, "low", "address_ambiguous",
            candidates=[_candidate_summary(candidate) for candidate in candidates[:MAX_CANDIDATES_STORED]])
    if len(candidates) == 1:
        record = candidates[0]
        if _community_agrees(row, record):
            return _match_outcome(record, "high", "address_exact")
        return _match_outcome(record, "medium", "address_only")
    corroborated = [candidate for candidate in candidates if _community_agrees(row, candidate)]
    if len(corroborated) == 1:
        return _match_outcome(corroborated[0], "high", "address_exact")
    pool = corroborated or candidates
    return _match_outcome(
        None,
        "low",
        "address_ambiguous",
        candidates=[_candidate_summary(candidate) for candidate in pool[:MAX_CANDIDATES_STORED]],
    )


def _pi_records_by_pid(con: Any, pids: set[str]) -> dict[str, dict[str, Any]]:
    pids = {pid for pid in pids if pid}
    if not pids or not _table_exists(con, "property_intelligence"):
        return {}
    columns = _table_columns(con, "property_intelligence")
    pid_expr = _coalesced_expr(columns, _FIELD_ALIASES["pid"])
    variants = sorted({variant for pid in pids for variant in (pid, pid.lstrip("0") or pid)})
    placeholders = ", ".join("%s" for _ in variants)
    cursor = con.execute(f"SELECT * FROM property_intelligence WHERE {pid_expr} IN ({placeholders})", variants)
    names = [description[0] for description in cursor.description]
    records: dict[str, dict[str, Any]] = {}
    ambiguous = set()
    for row in cursor.fetchall():
        record = _normalize_db_row(dict(zip(names, tuple(row))))
        key = _normalize_pid(record.get("pid"))
        if key:
            if key in records:
                ambiguous.add(key)
            records[key] = record
    return {key: record for key, record in records.items() if key not in ambiguous}


# ---------------------------------------------------------------------------
# Storage, enrichment-at-read, and CRUD


def _comp_from_stored(stored: Any, enrichment: dict[str, Any] | None) -> dict[str, Any]:
    """Build a comp dict shaped like _normalize_db_row output, MLS fields first.

    MLS-supplied sale evidence, beds/baths/sqft, and year built win over the
    matched property_intelligence values; the assessment-side sale stays in
    raw_attributes for transparency.
    """

    row = dict(stored)
    base = enrichment or {}
    has_imported_sale = bool(row.get("sold_date")) or row.get("sold_price") is not None
    candidates: list[dict[str, Any]] = []
    if row.get("match_candidates_json"):
        try:
            parsed = json.loads(str(row["match_candidates_json"]))
            if isinstance(parsed, list):
                candidates = parsed
        except json.JSONDecodeError:
            pass
    mls_fields = [field for field in MLS_TARGET_FIELDS if row.get(field) not in (None, "")]
    raw_attributes = {"import_batch_id": row.get("import_batch_id")}
    if base:
        raw_attributes.update(
            {
                "assessment_latest_sale_date": base.get("latest_sale_date"),
                "assessment_latest_sale_price": base.get("latest_sale_price"),
                "matched_civic_address": base.get("address"),
            }
        )
    return {
        "id": row.get("mls_comp_id"),
        "address": row.get("address") or base.get("address") or "",
        "pid": row.get("matched_pid") or _normalize_pid(row.get("pid")) or base.get("pid") or "",
        "municipality": base.get("municipality") or "",
        "community": row.get("community") or base.get("community") or "",
        "property_type": base.get("property_type") or "Unknown",
        "acres": base.get("acres"),
        "space_sqft": _float_or_none(row["square_footage"]) if row.get("square_footage") is not None else base.get("space_sqft"),
        "units": base.get("units"),
        "assessed_value": base.get("assessed_value"),
        "permit_count": base.get("permit_count"),
        "permit_value_sum": base.get("permit_value_sum"),
        "latest_permit_date": base.get("latest_permit_date"),
        "latest_sale_date": (row.get("sold_date") or None) if has_imported_sale else base.get("latest_sale_date"),
        "latest_sale_price": row.get("sold_price") if has_imported_sale else base.get("latest_sale_price"),
        "latest_sale_validity": "" if has_imported_sale else base.get("latest_sale_validity") or "",
        "sales_count": base.get("sales_count"),
        "max_sale_price": base.get("max_sale_price"),
        "year_built": _int_or_none(row["year_built"]) if row.get("year_built") is not None else base.get("year_built"),
        "bedrooms": _int_or_none(row["bedrooms"]) if row.get("bedrooms") is not None else base.get("bedrooms"),
        "bathrooms": _float_or_none(row["bathrooms"]) if row.get("bathrooms") is not None else base.get("bathrooms"),
        "construction_grade": base.get("construction_grade"),
        "style": base.get("style"),
        "garage": base.get("garage"),
        "lat": base.get("lat"),
        "lon": base.get("lon"),
        "permit_signal": base.get("permit_signal"),
        "zoning": base.get("zoning"),
        "zoning_name": base.get("zoning_name"),
        "source": MLS_SOURCE_TOKEN,
        "source_fields": mls_fields,
        "licence": MLS_LICENCE,
        "mls_number": row.get("mls_number") or "",
        "list_price": _int_or_none(row.get("list_price")),
        "sold_price": _int_or_none(row.get("sold_price")),
        "sold_date": row.get("sold_date"),
        "days_on_market": _int_or_none(row.get("days_on_market")),
        "agent_remarks": row.get("agent_remarks") or "",
        "match_confidence": row.get("match_confidence") or "none",
        "match_method": row.get("match_method") or "unmatched",
        "match_candidates": candidates,
        "matched_pid": row.get("matched_pid") or "",
        "matched_aan": row.get("matched_aan") or "",
        "import_batch_id": row.get("import_batch_id"),
        "created_at": row.get("created_at"),
        "raw_attributes": raw_attributes,
    }


def _enrich_stored_rows(con: Any, stored_rows: list[Any]) -> list[dict[str, Any]]:
    accounts = {_clean_text(row["matched_aan"]) for row in stored_rows if row["matched_aan"]}
    by_account = {}
    if accounts and _table_exists(con, "property_intelligence"):
        columns = _table_columns(con, "property_intelligence")
        account_expr = _coalesced_expr(columns, _FIELD_ALIASES["id"])
        by_account = {record["id"]: record for record in _pi_rows(
            con, columns, f"{account_expr}=ANY(%s)", [sorted(accounts)], len(accounts))}
    # Legacy parcel-only matches can still be enriched. A stored account match
    # must never borrow another account's assessment when its row disappears.
    matched_pids = {_normalize_pid(row["matched_pid"]) for row in stored_rows if row["matched_pid"] and not row["matched_aan"]}
    by_pid = _pi_records_by_pid(con, matched_pids)
    return [_comp_from_stored(row, by_account.get(_clean_text(row["matched_aan"]))
        if row["matched_aan"] else by_pid.get(_normalize_pid(row["matched_pid"]))) for row in stored_rows]


def import_comps(account_email: str, csv_text: str, mapping: dict[str, str | None]) -> dict[str, Any]:
    """Parse, match, and store an MLS CSV import for one account."""

    parsed = parse_csv_text(csv_text)
    rows, skipped = normalize_rows(parsed["rows"], mapping)
    batch_id = _new_id("mlsimp")
    now = _now()
    with db.connection() as con, con.transaction():
        pi_available = _table_exists(con, "property_intelligence")
        pi_columns = _table_columns(con, "property_intelligence") if pi_available else set()
        stored_ids: list[str] = []
        for row in rows:
            match = (
                match_row(con, pi_columns, row)
                if pi_available
                else _match_outcome(None, "none", "unmatched")
            )
            comp_id = _new_id("mls")
            con.execute(
                """
                INSERT INTO user_mls_comps (
                    mls_comp_id, account_email, import_batch_id, mls_number, address, community, pid,
                    list_price, sold_price, sold_date, days_on_market, bedrooms, bathrooms,
                    square_footage, year_built, agent_remarks, matched_pid, matched_aan,
                    match_confidence, match_method, match_candidates_json, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    comp_id,
                    account_email,
                    batch_id,
                    row.get("mls_number"),
                    row.get("address"),
                    row.get("community"),
                    row.get("pid"),
                    row.get("list_price"),
                    row.get("sold_price"),
                    row.get("sold_date"),
                    row.get("days_on_market"),
                    row.get("bedrooms"),
                    row.get("bathrooms"),
                    row.get("square_footage"),
                    row.get("year_built"),
                    row.get("agent_remarks"),
                    match["matched_pid"] or None,
                    match["matched_aan"] or None,
                    match["match_confidence"],
                    match["match_method"],
                    json.dumps(match["candidates"]) if match["candidates"] else None,
                    now,
                    now,
                ),
            )
            stored_ids.append(comp_id)
        placeholders = ", ".join("%s" for _ in stored_ids) or "''"
        stored_rows = con.execute(
            f"SELECT * FROM user_mls_comps WHERE account_email = %s AND mls_comp_id IN ({placeholders})",
            [account_email, *stored_ids],
        ).fetchall()
        results = _enrich_stored_rows(con, stored_rows)
    return {
        "import_batch_id": batch_id,
        "count": len(results),
        "skipped": skipped,
        "truncated": parsed["truncated"],
        "results": results,
    }


def load_user_mls_comps(account_email: str) -> list[dict[str, Any]]:
    """All of one account's imported comps, enriched from property_intelligence.

    Enrichment is re-derived at read time so assessment/permit/zoning context
    stays current with the fused open-data tables.
    """

    account = _clean_text(account_email)
    if not account or not db.database_ready():
        return []
    with db.connection() as con:
        stored_rows = con.execute(
            "SELECT * FROM user_mls_comps WHERE account_email = %s ORDER BY created_at DESC, mls_comp_id",
            (account,),
        ).fetchall()
        return _enrich_stored_rows(con, stored_rows)


def set_match(account_email: str, mls_comp_id: str, matched_pid: str | None, matched_aan: str | None = None) -> dict[str, Any] | None:
    """Confirm or clear an imported comp's parcel match. Returns the re-enriched
    comp, or None when the comp does not belong to this account."""

    with db.connection() as con:
        owned = con.execute(
            "SELECT * FROM user_mls_comps WHERE mls_comp_id = %s AND account_email = %s",
            (mls_comp_id, account_email),
        ).fetchone()
        if owned is None:
            return None
        pid = _normalize_pid(matched_pid)
        aan = _clean_text(matched_aan)
        if aan:
            rows = _pi_rows(con, _table_columns(con, 'property_intelligence'), 'aan = %s', [aan], 1)
            if not rows:
                raise ValueError('The selected assessment account is unavailable. Choose another match.')
            record = rows[0]
            account_pid = _normalize_pid(record.get('pid'))
            if pid and pid != account_pid:
                raise ValueError('The selected assessment account does not match this PID.')
            pid = account_pid
        else:
            record = _pi_records_by_pid(con, {pid}).get(pid) if pid else None
        if pid or aan:
            con.execute(
                """
                UPDATE user_mls_comps
                SET matched_pid = %s, matched_aan = %s, match_confidence = 'high',
                    match_method = 'user_confirmed', match_candidates_json = NULL, updated_at = %s
                WHERE mls_comp_id = %s AND account_email = %s
                """,
                (pid, _clean_text(record.get("id")) if record else None, _now(), mls_comp_id, account_email),
            )
        else:
            con.execute(
                """
                UPDATE user_mls_comps
                SET matched_pid = NULL, matched_aan = NULL, match_confidence = 'none',
                    match_method = 'user_cleared', match_candidates_json = NULL, updated_at = %s
                WHERE mls_comp_id = %s AND account_email = %s
                """,
                (_now(), mls_comp_id, account_email),
            )
        updated = con.execute(
            "SELECT * FROM user_mls_comps WHERE mls_comp_id = %s AND account_email = %s",
            (mls_comp_id, account_email),
        ).fetchone()
        return _enrich_stored_rows(con, [updated])[0]


def delete_comp(account_email: str, mls_comp_id: str) -> bool:
    with db.connection() as con:
        cursor = con.execute(
            "DELETE FROM user_mls_comps WHERE mls_comp_id = %s AND account_email = %s",
            (mls_comp_id, account_email),
        )
        return cursor.rowcount > 0


def delete_batch(account_email: str, import_batch_id: str) -> int:
    with db.connection() as con:
        cursor = con.execute(
            "DELETE FROM user_mls_comps WHERE import_batch_id = %s AND account_email = %s",
            (import_batch_id, account_email),
        )
        return cursor.rowcount


def preview_csv(csv_text: str) -> dict[str, Any]:
    """Preview payload for the mapping/confirm step."""

    parsed = parse_csv_text(csv_text)
    return {
        "headers": parsed["headers"],
        "suggested_mapping": suggest_mapping(parsed["headers"]),
        "sample_rows": parsed["rows"][:PREVIEW_SAMPLE_ROWS],
        "row_count": parsed["row_count"],
        "delimiter": parsed["delimiter"],
        "truncated": parsed["truncated"],
        "target_fields": list(MLS_TARGET_FIELDS.keys()),
    }
