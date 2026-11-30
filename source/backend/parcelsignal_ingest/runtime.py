"""PostgreSQL runtime inspection and index hardening helpers."""

from __future__ import annotations

from typing import Any, Iterable, TYPE_CHECKING

from . import db

if TYPE_CHECKING:  # pragma: no cover
    import psycopg

CORE_TABLES = (
    "ingestion_runs",
    "ingestion_tasks",
    "raw_payload_pages",
    "normalized_permits",
    "property_intelligence",
    "cross_source_records",
)

KEY_INDEXES = {
    "normalized_permits": (
        "idx_normalized_permits_source_layer_date",
        "idx_normalized_permits_parcel",
        "idx_normalized_permits_address",
        "idx_normalized_permits_source_status_date",
    ),
    "property_intelligence": (
        "idx_property_intelligence_aan",
        "idx_property_intelligence_pid",
        "idx_property_intelligence_address",
        "idx_property_intelligence_municipal",
        "idx_property_intelligence_community",
        "idx_property_intelligence_class",
        "idx_property_intelligence_lat_lon",
        "idx_property_intelligence_permits",
        "idx_property_intelligence_units",
    ),
    "cross_source_records": (
        "idx_cross_source_records_dataset",
        "idx_cross_source_records_dataset_fetched",
        "idx_cross_source_records_hrm_issued_date",
        "idx_cross_source_records_hrm_units",
        "idx_cross_source_records_hrm_value",
        "idx_cross_source_records_hrm_status",
    ),
}

HRM_TABLE_INDEX_COLUMNS = (
    ("permit_number", ("permit_number", "PERMIT_NUMBER", "Permit_Number")),
    ("pid", ("pid", "PID", "parcel_id", "Parcel_ID")),
    ("issued_date", ("issued_date", "ISSUED_DATE", "Issued_Date", "Date_of_Permit_Issuance")),
    ("status", ("status", "STATUS", "Permit_Status")),
    ("updated", ("updated_at", "fetched_at", "last_edited_date")),
)

# HRM permit indexes on cross_source_records are expression indexes over the huge
# table, so they are built CONCURRENTLY to avoid blocking writes.
_HRM_PARTIAL = "WHERE dataset_id LIKE 'hrm_%permit%'"


def _json_text(field: str) -> str:
    """JSON string value from the TEXT attributes_json column."""

    return f"(attributes_json::jsonb ->> '{field}')"


def _json_num(field: str) -> str:
    """Numeric value from attributes_json, tolerant of dirty/non-numeric text.

    Mirrors the guarded-cast pattern already used by the production expression
    indexes (strip non-numeric chars, treat empty as 0) so a cast never aborts.
    """

    return (
        "COALESCE(NULLIF(regexp_replace(" + _json_text(field) + ", '[^0-9.-]', '', 'g'), ''), '0')::numeric"
    )


def _col_num(column: str) -> str:
    """Tolerant numeric cast of a free-text property_intelligence column."""

    return f"COALESCE(NULLIF(regexp_replace({column}, '[^0-9.-]', '', 'g'), ''), '0')::numeric"


def ensure_runtime_indexes() -> dict[str, Any]:
    """Create production query indexes for whichever runtime tables are present."""

    if not db.database_ready():
        return {"database": db.database_label(), "created_or_verified": [], "skipped": [], "errors": [{"database": "unreachable"}]}

    created_or_verified: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    with db.connection() as con:
        for spec in _index_specs(con):
            table = str(spec["table"])
            index = str(spec["name"])
            columns = tuple(str(column) for column in spec.get("columns", ()))
            if not _table_exists(con, table):
                skipped.append({"index": index, "table": table, "reason": "table_missing"})
                continue
            available = _table_columns(con, table)
            missing = [column for column in columns if column not in available]
            if missing:
                skipped.append({"index": index, "table": table, "reason": f"missing_columns:{','.join(missing)}"})
                continue
            try:
                con.execute(str(spec["sql"]))
                created_or_verified.append({"index": index, "table": table})
            except Exception as exc:  # noqa: BLE001 - report and continue
                errors.append({"index": index, "table": table, "error": str(exc)})
    return {
        "database": db.database_label(),
        "created_or_verified": created_or_verified,
        "skipped": skipped,
        "errors": errors,
    }


def runtime_status() -> dict[str, Any]:
    """Return non-secret PostgreSQL runtime metadata for API and CLI diagnostics."""

    ready = db.database_ready()
    payload: dict[str, Any] = {
        "database": {"label": db.database_label(), "ready": ready},
        "mode": "postgres" if ready else "sample",
        "tables": {},
        "key_indexes": {},
        "source_modes": _source_modes(ready, {}),
    }
    if not ready:
        payload["note"] = "PostgreSQL database is not reachable."
        return payload

    with db.connection() as con:
        table_names = _table_names(con)
        for table in CORE_TABLES:
            exists = table in table_names
            payload["tables"][table] = {
                "available": exists,
                "row_count": _count_rows(con, table) if exists else 0,
                "columns": sorted(_table_columns(con, table)) if exists else [],
            }
        hrm_tables = sorted(name for name in table_names if name.startswith("hrm_") and "permit" in name)
        for table in hrm_tables:
            payload["tables"][table] = {
                "available": True,
                "row_count": _count_rows(con, table),
                "columns": sorted(_table_columns(con, table)),
            }
        indexes_by_table = _indexes_by_table(con)
        for table in sorted(set(CORE_TABLES).union(hrm_tables)):
            expected = KEY_INDEXES.get(table, ())
            present = indexes_by_table.get(table, [])
            payload["key_indexes"][table] = {
                "present": present,
                "expected": list(expected),
                "missing_expected": [name for name in expected if name not in present],
            }
        payload["source_modes"] = _source_modes(True, payload["tables"])
    return payload


def _index_specs(con: "psycopg.Connection[Any]") -> Iterable[dict[str, Any]]:
    yield from (
        {
            "name": "idx_normalized_permits_source_layer_date",
            "table": "normalized_permits",
            "columns": ("source_id", "layer", "issued_date"),
            "sql": "CREATE INDEX IF NOT EXISTS idx_normalized_permits_source_layer_date ON normalized_permits(source_id, layer, issued_date)",
        },
        {
            "name": "idx_normalized_permits_parcel",
            "table": "normalized_permits",
            "columns": ("parcel_id",),
            "sql": "CREATE INDEX IF NOT EXISTS idx_normalized_permits_parcel ON normalized_permits(parcel_id) WHERE parcel_id IS NOT NULL AND parcel_id <> ''",
        },
        {
            "name": "idx_normalized_permits_address",
            "table": "normalized_permits",
            "columns": ("civic_address",),
            "sql": "CREATE INDEX IF NOT EXISTS idx_normalized_permits_address ON normalized_permits(civic_address) WHERE civic_address IS NOT NULL AND civic_address <> ''",
        },
        {
            "name": "idx_normalized_permits_source_status_date",
            "table": "normalized_permits",
            "columns": ("source_id", "status", "issued_date"),
            "sql": "CREATE INDEX IF NOT EXISTS idx_normalized_permits_source_status_date ON normalized_permits(source_id, status, issued_date)",
        },
        {
            "name": "idx_property_intelligence_aan",
            "table": "property_intelligence",
            "columns": ("aan",),
            "sql": "CREATE INDEX IF NOT EXISTS idx_property_intelligence_aan ON property_intelligence(aan)",
        },
        {
            "name": "idx_property_intelligence_pid",
            "table": "property_intelligence",
            "columns": ("pid",),
            "sql": "CREATE INDEX IF NOT EXISTS idx_property_intelligence_pid ON property_intelligence(pid)",
        },
        {
            "name": "idx_property_intelligence_address",
            "table": "property_intelligence",
            "columns": ("civic_address",),
            "sql": "CREATE INDEX IF NOT EXISTS idx_property_intelligence_address ON property_intelligence(civic_address)",
        },
        {
            "name": "idx_property_intelligence_municipal",
            "table": "property_intelligence",
            "columns": ("municipal_unit",),
            "sql": "CREATE INDEX IF NOT EXISTS idx_property_intelligence_municipal ON property_intelligence(municipal_unit)",
        },
        {
            "name": "idx_property_intelligence_community",
            "table": "property_intelligence",
            "columns": ("community",),
            "sql": "CREATE INDEX IF NOT EXISTS idx_property_intelligence_community ON property_intelligence(community)",
        },
        {
            "name": "idx_property_intelligence_class",
            "table": "property_intelligence",
            "columns": ("inferred_property_class",),
            "sql": "CREATE INDEX IF NOT EXISTS idx_property_intelligence_class ON property_intelligence(inferred_property_class)",
        },
        {
            "name": "idx_property_intelligence_lat_lon",
            "table": "property_intelligence",
            "columns": ("lat", "lon"),
            "sql": (
                "CREATE INDEX IF NOT EXISTS idx_property_intelligence_lat_lon ON property_intelligence("
                f"({_col_num('lat')}), ({_col_num('lon')})) "
                "WHERE NULLIF(lat, '') IS NOT NULL AND NULLIF(lon, '') IS NOT NULL"
            ),
        },
        {
            "name": "idx_property_intelligence_permits",
            "table": "property_intelligence",
            "columns": ("permit_count", "permit_value_sum"),
            "sql": (
                "CREATE INDEX IF NOT EXISTS idx_property_intelligence_permits ON property_intelligence("
                f"(({_col_num('permit_count')})::bigint), ({_col_num('permit_value_sum')}))"
            ),
        },
        {
            "name": "idx_property_intelligence_units",
            "table": "property_intelligence",
            "columns": ("residential_living_units", "commercial_living_units"),
            "sql": (
                "CREATE INDEX IF NOT EXISTS idx_property_intelligence_units ON property_intelligence("
                "((COALESCE(NULLIF(regexp_replace(residential_living_units, '[^0-9.-]', '', 'g'), ''), "
                "NULLIF(regexp_replace(commercial_living_units, '[^0-9.-]', '', 'g'), ''), '0')::numeric)::bigint))"
            ),
        },
        {
            "name": "idx_cross_source_records_dataset",
            "table": "cross_source_records",
            "columns": ("dataset_id",),
            "sql": "CREATE INDEX IF NOT EXISTS idx_cross_source_records_dataset ON cross_source_records(dataset_id)",
        },
        {
            "name": "idx_cross_source_records_dataset_fetched",
            "table": "cross_source_records",
            "columns": ("dataset_id", "fetched_at"),
            "sql": "CREATE INDEX IF NOT EXISTS idx_cross_source_records_dataset_fetched ON cross_source_records(dataset_id, fetched_at)",
        },
        {
            "name": "idx_cross_source_records_hrm_issued_date",
            "table": "cross_source_records",
            "columns": ("dataset_id", "attributes_json"),
            "sql": (
                "CREATE INDEX IF NOT EXISTS idx_cross_source_records_hrm_issued_date ON cross_source_records("
                f"dataset_id, ({_json_text('Date_of_Permit_Issuance')})) {_HRM_PARTIAL}"
            ),
        },
        {
            "name": "idx_cross_source_records_hrm_units",
            "table": "cross_source_records",
            "columns": ("dataset_id", "attributes_json"),
            "sql": (
                "CREATE INDEX IF NOT EXISTS idx_cross_source_records_hrm_units ON cross_source_records("
                "dataset_id, ((COALESCE("
                "NULLIF(regexp_replace((attributes_json::jsonb ->> 'Net_New_Units'), '[^0-9.-]', '', 'g'), ''), "
                "NULLIF(regexp_replace((attributes_json::jsonb ->> 'Total_End_Residential_Units'), '[^0-9.-]', '', 'g'), ''), "
                f"'0')::numeric)::bigint)) {_HRM_PARTIAL}"
            ),
        },
        {
            "name": "idx_cross_source_records_hrm_value",
            "table": "cross_source_records",
            "columns": ("dataset_id", "attributes_json"),
            "sql": (
                "CREATE INDEX IF NOT EXISTS idx_cross_source_records_hrm_value ON cross_source_records("
                f"dataset_id, (({_json_num('Estimated_Project_Value')})::bigint)) {_HRM_PARTIAL}"
            ),
        },
        {
            "name": "idx_cross_source_records_hrm_status",
            "table": "cross_source_records",
            "columns": ("dataset_id", "attributes_json"),
            "sql": (
                "CREATE INDEX IF NOT EXISTS idx_cross_source_records_hrm_status ON cross_source_records("
                f"dataset_id, ({_json_text('Permit_Status')})) {_HRM_PARTIAL}"
            ),
        },
    )
    yield from _hrm_table_index_specs(con)


def _hrm_table_index_specs(con: "psycopg.Connection[Any]") -> Iterable[dict[str, Any]]:
    for table in sorted(name for name in _table_names(con) if name.startswith("hrm_") and "permit" in name):
        columns = _table_columns(con, table)
        for label, candidates in HRM_TABLE_INDEX_COLUMNS:
            index_columns = [column for column in candidates if column in columns]
            if not index_columns:
                continue
            column = index_columns[0]
            index_name = f"idx_{table}_{label}"
            yield {
                "name": index_name,
                "table": table,
                "columns": (column,),
                "sql": f"CREATE INDEX IF NOT EXISTS {_quote(index_name)} ON {_quote(table)}({_quote(column)})",
            }


def _source_modes(ready: bool, tables: dict[str, Any]) -> dict[str, str]:
    if not ready:
        return {"runtime": "sample", "properties": "sample", "permits": "sample"}
    return {
        "runtime": "postgres",
        "properties": "postgres" if tables.get("property_intelligence", {}).get("available") else "sample",
        "permits": "postgres" if tables.get("normalized_permits", {}).get("available") or tables.get("cross_source_records", {}).get("available") else "sample",
        "development_permits": "postgres" if tables.get("cross_source_records", {}).get("available") else "snapshot",
    }


def _table_exists(con: "psycopg.Connection[Any]", table_name: str) -> bool:
    return table_name in _table_names(con)


def _table_names(con: "psycopg.Connection[Any]") -> set[str]:
    rows = con.execute(
        "SELECT table_name AS name FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'"
    ).fetchall()
    return {str(row["name"]) for row in rows}


def _table_columns(con: "psycopg.Connection[Any]", table_name: str) -> set[str]:
    rows = con.execute(
        "SELECT column_name AS name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s",
        (table_name,),
    ).fetchall()
    return {str(row["name"]) for row in rows}


def _indexes_by_table(con: "psycopg.Connection[Any]") -> dict[str, list[str]]:
    rows = con.execute(
        """
        SELECT tablename AS tbl_name, indexname AS name
        FROM pg_indexes
        WHERE schemaname = current_schema()
        ORDER BY tablename, indexname
        """
    ).fetchall()
    indexes: dict[str, list[str]] = {}
    for row in rows:
        indexes.setdefault(str(row["tbl_name"]), []).append(str(row["name"]))
    return indexes


def _count_rows(con: "psycopg.Connection[Any]", table_name: str) -> int:
    return int(con.execute(f"SELECT COUNT(*) AS count FROM {_quote(table_name)}").fetchone()["count"])


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'
