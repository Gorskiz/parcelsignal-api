"""Search helpers for development-permit intelligence surfaces."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, TYPE_CHECKING

from . import db

if TYPE_CHECKING:  # pragma: no cover
    import psycopg

# All harvested HRM permit tables, not just PPL&C issued permits — the legacy
# BuildingPermits table and HRM_Building_Permit layer hold roughly the other
# half of harvested permits. Rows lacking unit fields naturally drop out of
# unit-threshold searches; the (permit_number, pid, address) dedupe collapses
# records that exist in more than one table.
DEVELOPMENT_PERMIT_DATASETS = ("hrm_issued_building_permits", "hrm_legacy_building_permits", "hrm_building_permit")
SNAPSHOT_PATH = Path(__file__).resolve().parent / "data" / "development_permit_snapshot.json"


PROFESSIONAL_SEARCH_FIELDS = (
    "permit_number",
    "pid",
    "address",
    "community",
    "status",
    "description",
)


def search_development_permits(
    *,
    min_units: int = 100,
    issued_after: date | None = None,
    q: str | None = None,
    community: str | None = None,
    status: str | None = None,
    min_value: int | None = None,
    max_value: int | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Return high-signal development permits from persisted cross-source rows.

    This intentionally reads the raw HRM issued-building-permit harvest first:
    appraisers and developers want concrete source fields such as permit number,
    PID, address, issue date, project value, unit counts, status, and description.
    """

    capped_limit = max(1, min(int(limit), 200))
    min_units = max(0, int(min_units))
    normalized_query = q.strip().lower() if q and q.strip() else None
    normalized_community = community.strip().lower() if community and community.strip() else None
    normalized_status = status.strip().lower() if status and status.strip() else None
    min_value = max(0, int(min_value)) if min_value is not None else None
    max_value = max(0, int(max_value)) if max_value is not None else None

    from .project_search import ProjectFilters, ready, search
    if db.database_ready():
        with db.connection() as conn:
            if ready(conn):
                return search(ProjectFilters(min_units=min_units,issued_after=issued_after,q=q,community=community,status=status,min_value=min_value,max_value=max_value,limit=capped_limit),conn)

    if not db.database_ready():
        return _snapshot_payload(
            min_units=min_units,
            issued_after=issued_after,
            q=normalized_query,
            community=normalized_community,
            status=normalized_status,
            min_value=min_value,
            max_value=max_value,
            limit=capped_limit,
        )

    with db.connection() as con:
        if not _table_exists(con, "cross_source_records"):
            return _snapshot_payload(
                min_units=min_units,
                issued_after=issued_after,
                q=normalized_query,
                community=normalized_community,
                status=normalized_status,
                min_value=min_value,
                max_value=max_value,
                limit=capped_limit,
            )

        rows = _development_rows(
            con,
            min_units=min_units,
            issued_after=issued_after,
            q=normalized_query,
            community=normalized_community,
            status=normalized_status,
            min_value=min_value,
            max_value=max_value,
        )

    records: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        record = _record_from_cross_source_row(row)
        issued_date = _date_from_source(record["issued_date"])
        net_new_units = _int_or_none(record["net_new_units"])
        total_end_units = _int_or_none(record["total_end_units"])
        search_units = max(net_new_units or 0, total_end_units or 0)
        if search_units < min_units:
            continue
        if issued_after and (issued_date is None or issued_date < issued_after):
            continue
        if not _matches_filters(
            record,
            q=normalized_query,
            community=normalized_community,
            status=normalized_status,
            min_value=min_value,
            max_value=max_value,
        ):
            continue

        dedupe_key = (record["permit_number"], record["pid"], record["address"])
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        records.append(record)

    records.sort(key=lambda item: (item["issued_date"] or "", item["estimated_project_value"] or 0), reverse=True)
    return {
        "count": len(records[:capped_limit]),
        "total_matches": len(records),
        "filters": _filters_payload(
            min_units=min_units,
            issued_after=issued_after,
            q=normalized_query,
            community=normalized_community,
            status=normalized_status,
            min_value=min_value,
            max_value=max_value,
            limit=capped_limit,
        ),
        "results": records[:capped_limit],
        "source": {
            "mode": "postgres",
            "datasets": list(DEVELOPMENT_PERMIT_DATASETS),
            "note": "Searches available permit records. Verify all records against the official municipal source of record.",
        },
    }


def development_units_summary() -> dict[str, Any]:
    """Aggregate issued HRM development units by month from persisted permit rows."""

    records, source_mode = _all_development_records()
    monthly: dict[str, dict[str, int]] = {}
    top_projects: list[dict[str, Any]] = []
    total_units = 0
    total_permits = 0
    total_value = 0

    # The same permit appears in more than one overlapping HRM dataset (see
    # module docstring). Dedupe on the same key search_development_permits uses,
    # or unit/value/permit totals double-count every cross-listed permit.
    seen: set[tuple[str, str, str]] = set()
    for record in records:
        issued_date = _date_from_source(record.get("issued_date"))
        if issued_date is None:
            continue
        net_units = _int_or_none(record.get("net_new_units")) or 0
        end_units = _int_or_none(record.get("total_end_units")) or 0
        units = max(net_units, end_units, 0)
        if units <= 0:
            continue
        # Dedupe only among the records we actually aggregate, so a unit-less
        # duplicate can't shadow the unit-bearing copy of the same permit.
        dedupe_key = (
            str(record.get("permit_number") or ""),
            str(record.get("pid") or ""),
            str(record.get("address") or ""),
        )
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        value = _int_or_none(record.get("estimated_project_value")) or 0
        month = issued_date.strftime("%Y-%m")
        bucket = monthly.setdefault(month, {"month": month, "units": 0, "permits": 0, "value": 0})
        bucket["units"] += units
        bucket["permits"] += 1
        bucket["value"] += value
        total_units += units
        total_permits += 1
        total_value += value
        top_projects.append(
            {
                "permit_number": record.get("permit_number") or "",
                "pid": record.get("pid") or "",
                "address": record.get("address") or "",
                "community": record.get("community") or "",
                "issued_date": record.get("issued_date"),
                "estimated_project_value": value,
                "units": units,
                "status": record.get("status") or "",
                "description": record.get("description") or "",
            }
        )

    monthly_rows = sorted(monthly.values(), key=lambda row: row["month"])
    top_projects.sort(key=lambda row: (row["units"], row["estimated_project_value"] or 0), reverse=True)
    return {
        "summary": {
            "total_units": total_units,
            "total_permits": total_permits,
            "total_value": total_value,
            "month_count": len(monthly_rows),
        },
        "monthly": monthly_rows,
        "top_projects": top_projects[:10],
        "source": {
            "mode": source_mode,
            "datasets": list(DEVELOPMENT_PERMIT_DATASETS),
            "note": "Aggregates persisted HRM issued building permit rows with residential unit counts. Verify all records against the official municipal source of record."
            if source_mode == "postgres"
            else "Uses demonstration permit records for this preview. Verify all records against the official municipal source of record.",
        },
    }


def _empty_payload(
    *,
    min_units: int,
    issued_after: date | None,
    q: str | None,
    community: str | None,
    status: str | None,
    min_value: int | None,
    max_value: int | None,
    limit: int,
) -> dict[str, Any]:
    return {
        "count": 0,
        "total_matches": 0,
        "filters": _filters_payload(min_units=min_units, issued_after=issued_after, q=q, community=community, status=status, min_value=min_value, max_value=max_value, limit=limit),
        "results": [],
        "source": {
            "mode": "sample",
            "datasets": list(DEVELOPMENT_PERMIT_DATASETS),
            "note": "No permit records were found for this search.",
        },
    }


def _snapshot_payload(
    *,
    min_units: int,
    issued_after: date | None,
    q: str | None,
    community: str | None,
    status: str | None,
    min_value: int | None,
    max_value: int | None,
    limit: int,
) -> dict[str, Any]:
    if not SNAPSHOT_PATH.exists():
        return _empty_payload(min_units=min_units, issued_after=issued_after, q=q, community=community, status=status, min_value=min_value, max_value=max_value, limit=limit)
    try:
        snapshot = json.loads(SNAPSHOT_PATH.read_text())
    except json.JSONDecodeError:
        return _empty_payload(min_units=min_units, issued_after=issued_after, q=q, community=community, status=status, min_value=min_value, max_value=max_value, limit=limit)
    rows = snapshot.get("results") if isinstance(snapshot, dict) else None
    if not isinstance(rows, list):
        return _empty_payload(min_units=min_units, issued_after=issued_after, q=q, community=community, status=status, min_value=min_value, max_value=max_value, limit=limit)

    records: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        units = max(_int_or_none(row.get("net_new_units")) or 0, _int_or_none(row.get("total_end_units")) or 0)
        if units < min_units:
            continue
        row_date = _date_from_source(row.get("issued_date"))
        if issued_after and (row_date is None or row_date < issued_after):
            continue
        if not _matches_filters(row, q=q, community=community, status=status, min_value=min_value, max_value=max_value):
            continue
        records.append(row)

    records.sort(key=lambda item: (str(item.get("issued_date") or ""), _int_or_none(item.get("estimated_project_value")) or 0), reverse=True)
    return {
        "count": len(records[:limit]),
        "total_matches": len(records),
        "filters": _filters_payload(min_units=min_units, issued_after=issued_after, q=q, community=community, status=status, min_value=min_value, max_value=max_value, limit=limit),
        "results": records[:limit],
        "source": {
            "mode": "snapshot",
            "datasets": list(DEVELOPMENT_PERMIT_DATASETS),
            "note": "Uses demonstration permit records for this preview. Verify all records against the official municipal source of record.",
        },
    }


def _all_development_records() -> tuple[list[dict[str, Any]], str]:
    if not db.database_ready():
        return _snapshot_records(), "snapshot"

    with db.connection() as con:
        from .project_search import ProjectFilters, ready, all_results
        if ready(con):
            return all_results(ProjectFilters(jurisdiction="HRM", min_units=1), con), "postgres"
        if not _table_exists(con, "cross_source_records"):
            return _snapshot_records(), "snapshot"
        rows = _development_rows(
            con,
            min_units=0,
            issued_after=None,
            q=None,
            community=None,
            status=None,
            min_value=None,
            max_value=None,
        )
    return [_record_from_cross_source_row(row) for row in rows], "postgres"


def _j(field: str) -> str:
    """JSON string value from the TEXT attributes_json column."""

    return f"(attributes_json::jsonb ->> '{field}')"


def _jnum(field: str) -> str:
    """Tolerant numeric value from attributes_json (dirty text -> 0, never aborts).

    Cast only when the stripped value is a well-formed number; stripping alone
    leaves stray signs/extra dots (e.g. "2-", "1.2-1.5") that abort a ::numeric
    cast, which would 500 the query on a single dirty free-text row.
    """

    cleaned = "regexp_replace(" + _j(field) + ", '[^0-9.-]', '', 'g')"
    return "(CASE WHEN " + cleaned + " ~ '^-?[0-9]*\\.?[0-9]+$' THEN " + cleaned + "::numeric ELSE 0 END)"


def _development_rows(
    con: "psycopg.Connection[Any]",
    *,
    min_units: int,
    issued_after: date | None,
    q: str | None,
    community: str | None,
    status: str | None,
    min_value: int | None,
    max_value: int | None,
) -> list[Any]:
    """Use indexed cross-source predicates before Python JSON normalization."""

    where = [f"dataset_id IN ({','.join('%s' for _ in DEVELOPMENT_PERMIT_DATASETS)})"]
    params: list[Any] = list(DEVELOPMENT_PERMIT_DATASETS)
    if min_units > 0:
        where.append(f"(({_jnum('Net_New_Units')}) >= %s OR ({_jnum('Total_End_Residential_Units')}) >= %s)")
        params.extend([min_units, min_units])
    if issued_after:
        # Coalesce the same date keys the Python normalizer uses (line ~409),
        # or a legacy row whose date lives only under ISSUED_DATE/Issued_Date is
        # dropped by this pre-filter before the authoritative Python re-check
        # ever sees it. Only treat an exactly-13-digit value as epoch-ms, so an
        # 8-digit YYYYMMDD can't be misread as 1970 and an over-long digit
        # string can't overflow ::bigint and abort the query. This is only a
        # pre-filter, so erring inclusive is safe.
        raw_date = (
            f"COALESCE(NULLIF({_j('Date_of_Permit_Issuance')}, ''), "
            f"NULLIF({_j('ISSUED_DATE')}, ''), NULLIF({_j('Issued_Date')}, ''))"
        )
        where.append(
            "CASE "
            f"WHEN {raw_date} ~ '^[0-9]{{13}}$' "
            f"THEN to_char(to_timestamp(({raw_date})::bigint / 1000), 'YYYY-MM-DD') "
            f"ELSE substr(COALESCE({raw_date}, ''), 1, 10) END >= %s"
        )
        params.append(issued_after.isoformat())
    if status:
        where.append(f"LOWER(COALESCE({_j('Permit_Status')}, {_j('STATUS')}, '')) LIKE %s")
        params.append(f"%{status}%")
    if community:
        where.append(f"LOWER(COALESCE({_j('Community')}, '')) LIKE %s")
        params.append(f"%{community}%")
    if min_value is not None:
        where.append(f"({_jnum('Estimated_Project_Value')}) >= %s")
        params.append(min_value)
    if max_value is not None:
        where.append(f"({_jnum('Estimated_Project_Value')}) <= %s")
        params.append(max_value)
    if q:
        like = f"%{q}%"
        where.append(
            "("
            f"LOWER(COALESCE({_j('Permit_Number')}, {_j('PERMIT_NUMBER')}, '')) LIKE %s"
            f" OR LOWER(COALESCE({_j('PID')}, {_j('Parcel_ID')}, '')) LIKE %s"
            f" OR LOWER(COALESCE({_j('Civic_Address')}, {_j('Address')}, '')) LIKE %s"
            f" OR LOWER(COALESCE({_j('Community')}, '')) LIKE %s"
            f" OR LOWER(COALESCE({_j('Permit_Status')}, {_j('STATUS')}, '')) LIKE %s"
            f" OR LOWER(COALESCE({_j('Work_Description')}, {_j('Description')}, '')) LIKE %s"
            ")"
        )
        params.extend([like, like, like, like, like, like])
    return con.execute(
        f"""
        SELECT dataset_id, record_key, attributes_json, fetched_at, updated_at
        FROM cross_source_records
        WHERE {' AND '.join(where)}
        """,
        params,
    ).fetchall()


def _snapshot_records() -> list[dict[str, Any]]:
    if not SNAPSHOT_PATH.exists():
        return []
    try:
        snapshot = json.loads(SNAPSHOT_PATH.read_text())
    except json.JSONDecodeError:
        return []
    rows = snapshot.get("results") if isinstance(snapshot, dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _record_from_cross_source_row(row: Any) -> dict[str, Any]:
    attrs = _load_attrs(str(row["attributes_json"]))
    issued_date = _date_from_source(attrs.get("Date_of_Permit_Issuance") or attrs.get("ISSUED_DATE") or attrs.get("Issued_Date"))
    return {
        "permit_number": _text(attrs.get("Permit_Number") or attrs.get("PERMIT_NUMBER")),
        "pid": _text(attrs.get("PID") or attrs.get("Parcel_ID") or attrs.get("PARCEL_ID")),
        "address": _address(attrs),
        "community": _text(attrs.get("Community")),
        "issued_date": issued_date.isoformat() if issued_date else None,
        "estimated_project_value": _int_or_none(attrs.get("Estimated_Project_Value")),
        "existing_units": _int_or_none(attrs.get("Existing_Residential_Units")),
        "net_new_units": _int_or_none(attrs.get("Net_New_Units")),
        "total_end_units": _int_or_none(attrs.get("Total_End_Residential_Units")),
        "status": _text(attrs.get("Permit_Status") or attrs.get("STATUS")),
        "description": _clean_multiline(_text(attrs.get("Work_Description") or attrs.get("Description"))),
        "source_dataset": str(row["dataset_id"]),
        "source_record_key": str(row["record_key"]),
        "source_fetched_at": row["fetched_at"],
    }


def _table_exists(con: "psycopg.Connection[Any]", table_name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = %s",
        (table_name,),
    ).fetchone()
    return row is not None


def _filters_payload(
    *,
    min_units: int,
    issued_after: date | None,
    q: str | None,
    community: str | None,
    status: str | None,
    min_value: int | None,
    max_value: int | None,
    limit: int,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "min_units": min_units,
        "issued_after": issued_after.isoformat() if issued_after else None,
        "q": q,
        "limit": limit,
    }
    if community is not None:
        payload["community"] = community
    if status is not None:
        payload["status"] = status
    if min_value is not None:
        payload["min_value"] = min_value
    if max_value is not None:
        payload["max_value"] = max_value
    return payload


def _load_attrs(raw: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _address(attrs: dict[str, Any]) -> str:
    explicit = _text(attrs.get("Civic_Address") or attrs.get("Address"))
    if explicit:
        return explicit
    number = _text(attrs.get("Civic_Number"))
    street = _text(attrs.get("Street_Name"))
    return " ".join(part for part in (number, street) if part)


def _date_from_source(value: Any) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        # ArcGIS date fields are epoch milliseconds.
        return datetime.fromtimestamp(float(value) / 1000, tz=UTC).date()
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return datetime.fromtimestamp(float(text) / 1000, tz=UTC).date()
    for candidate in (text[:10], text):
        try:
            return date.fromisoformat(candidate)
        except ValueError:
            continue
    return None


def _int_or_none(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(str(value).replace(",", "")))
    except ValueError:
        return None


def _text(value: Any) -> str:
    if value in (None, ""):
        return ""
    return str(value).strip()


def _clean_multiline(value: str) -> str:
    return " ".join(value.split())


def _matches_query(record: dict[str, Any], query: str) -> bool:
    haystack = " ".join(str(record.get(field) or "") for field in PROFESSIONAL_SEARCH_FIELDS).lower()
    return query in haystack


def _matches_filters(
    record: dict[str, Any],
    *,
    q: str | None,
    community: str | None,
    status: str | None,
    min_value: int | None,
    max_value: int | None,
) -> bool:
    if q and not _matches_query(record, q):
        return False
    if community and community not in str(record.get("community") or "").lower():
        return False
    if status and status not in str(record.get("status") or "").lower():
        return False
    value = _int_or_none(record.get("estimated_project_value")) or 0
    if min_value is not None and value < min_value:
        return False
    if max_value is not None and value > max_value:
        return False
    return True
