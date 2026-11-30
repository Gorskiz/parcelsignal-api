"""PostgreSQL-backed ingestion storage for raw pages, checkpoints, and normalized permits."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, date, datetime
from typing import Any, Iterable, Mapping, Self, TYPE_CHECKING

from . import db

if TYPE_CHECKING:  # pragma: no cover
    import psycopg
    from psycopg_pool import ConnectionPool


class IngestionStorage:
    """Small repository layer for durable ingestion state, backed by PostgreSQL.

    Connections are checked out of the shared autocommit pool in :mod:`db`. Tables
    are provisioned externally (production migration; test schema fixture); the
    idempotent :meth:`initialize_schema` remains available for bootstrapping an
    empty database.
    """

    def __init__(self, connection: "psycopg.Connection[Any]") -> None:
        self.connection = connection
        self._pool: "ConnectionPool | None" = None

    @classmethod
    def connect(cls) -> Self:
        pool = db.get_pool()
        storage = cls(pool.getconn())
        storage._pool = pool
        return storage

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        # Pool connections are autocommit; just return the connection to the pool.
        if self._pool is not None:
            self._pool.putconn(self.connection)

    def initialize_schema(self) -> None:
        # psycopg runs a multi-statement DDL script in a single execute (no params).
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS ingestion_runs (
                run_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL CHECK (mode IN ('backfill', 'monthly')),
                source_ids_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'planned',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ingestion_tasks (
                task_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES ingestion_runs(run_id) ON DELETE CASCADE,
                source_id TEXT NOT NULL,
                layer TEXT NOT NULL,
                window_start TEXT NOT NULL,
                window_end TEXT NOT NULL,
                mode TEXT NOT NULL CHECK (mode IN ('backfill', 'monthly')),
                status TEXT NOT NULL DEFAULT 'planned',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (run_id, source_id, layer, window_start, window_end, mode)
            );

            CREATE TABLE IF NOT EXISTS raw_payload_pages (
                raw_payload_page_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES ingestion_tasks(task_id) ON DELETE CASCADE,
                source_id TEXT NOT NULL,
                layer TEXT NOT NULL,
                window_start TEXT NOT NULL,
                window_end TEXT NOT NULL,
                result_offset INTEGER NOT NULL,
                result_record_count INTEGER NOT NULL,
                record_count INTEGER NOT NULL,
                checksum_sha256 TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                error_message TEXT,
                fetched_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (task_id, result_offset)
            );

            CREATE INDEX IF NOT EXISTS idx_raw_payload_pages_resume
            ON raw_payload_pages(task_id, status, result_offset);

            CREATE TABLE IF NOT EXISTS normalized_permits (
                normalized_permit_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                layer TEXT NOT NULL,
                permit_id TEXT NOT NULL,
                parcel_id TEXT,
                civic_address TEXT,
                municipality TEXT,
                issued_date TEXT,
                permit_type TEXT,
                permit_value INTEGER,
                status TEXT,
                raw_payload_page_id TEXT NOT NULL REFERENCES raw_payload_pages(raw_payload_page_id),
                normalized_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (source_id, layer, permit_id)
            );

            CREATE INDEX IF NOT EXISTS idx_normalized_permits_source_layer_date
            ON normalized_permits(source_id, layer, issued_date);

            CREATE INDEX IF NOT EXISTS idx_normalized_permits_parcel
            ON normalized_permits(parcel_id)
            WHERE parcel_id IS NOT NULL AND parcel_id != '';

            CREATE INDEX IF NOT EXISTS idx_normalized_permits_address
            ON normalized_permits(civic_address)
            WHERE civic_address IS NOT NULL AND civic_address != '';

            CREATE INDEX IF NOT EXISTS idx_normalized_permits_source_status_date
            ON normalized_permits(source_id, status, issued_date);
            """
        )
        self.connection.commit()

    def table_names(self) -> set[str]:
        rows = self.connection.execute(
            "SELECT table_name AS name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'"
        ).fetchall()
        return {str(row["name"]) for row in rows}

    def count_rows(self, table_name: str) -> int:
        if table_name not in {"ingestion_runs", "ingestion_tasks", "raw_payload_pages", "normalized_permits"}:
            raise ValueError(f"Unsupported table name: {table_name}")
        row = self.connection.execute(f"SELECT COUNT(*) AS count FROM {table_name}").fetchone()
        return int(row["count"])

    def create_run(self, *, mode: str, source_ids: Iterable[str], status: str = "planned") -> str:
        run_id = _new_id("run")
        now = _now()
        self.connection.execute(
            """
            INSERT INTO ingestion_runs (run_id, mode, source_ids_json, status, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (run_id, mode, _canonical_json(list(source_ids)), status, now, now),
        )
        self.connection.commit()
        return run_id

    def create_task(
        self,
        *,
        run_id: str,
        source_id: str,
        layer: str,
        window_start: date,
        window_end: date,
        mode: str,
        status: str = "planned",
    ) -> str:
        task_id = _new_id("task")
        now = _now()
        self.connection.execute(
            """
            INSERT INTO ingestion_tasks (
                task_id, run_id, source_id, layer, window_start, window_end, mode, status, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (task_id, run_id, source_id, layer, window_start.isoformat(), window_end.isoformat(), mode, status, now, now),
        )
        self.connection.commit()
        return task_id

    def find_latest_task(
        self,
        *,
        source_id: str,
        layer: str,
        window_start: date,
        window_end: date,
        mode: str,
    ) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT *
            FROM ingestion_tasks
            WHERE source_id = %s AND layer = %s AND window_start = %s AND window_end = %s AND mode = %s
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (source_id, layer, window_start.isoformat(), window_end.isoformat(), mode),
        ).fetchone()
        return dict(row) if row else None

    def update_run_status(self, *, run_id: str, status: str) -> None:
        self.connection.execute(
            "UPDATE ingestion_runs SET status = %s, updated_at = %s WHERE run_id = %s",
            (status, _now(), run_id),
        )
        self.connection.commit()

    def update_task_status(self, *, task_id: str, status: str) -> None:
        self.connection.execute(
            "UPDATE ingestion_tasks SET status = %s, updated_at = %s WHERE task_id = %s",
            (status, _now(), task_id),
        )
        self.connection.commit()

    def upsert_raw_payload_page(
        self,
        *,
        task_id: str,
        source_id: str,
        layer: str,
        window_start: date,
        window_end: date,
        result_offset: int,
        result_record_count: int,
        record_count: int,
        payload: Mapping[str, Any],
        status: str,
        fetched_at: datetime,
        error_message: str | None = None,
    ) -> str:
        payload_json = _canonical_json(payload)
        checksum = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        existing = self.connection.execute(
            "SELECT raw_payload_page_id, created_at FROM raw_payload_pages WHERE task_id = %s AND result_offset = %s",
            (task_id, result_offset),
        ).fetchone()
        raw_payload_page_id = str(existing["raw_payload_page_id"]) if existing else _new_id("rawpage")
        created_at = str(existing["created_at"]) if existing else _now()
        updated_at = _now()
        self.connection.execute(
            """
            INSERT INTO raw_payload_pages (
                raw_payload_page_id, task_id, source_id, layer, window_start, window_end,
                result_offset, result_record_count, record_count, checksum_sha256, payload_json,
                status, error_message, fetched_at, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(task_id, result_offset) DO UPDATE SET
                result_record_count = excluded.result_record_count,
                record_count = excluded.record_count,
                checksum_sha256 = excluded.checksum_sha256,
                payload_json = excluded.payload_json,
                status = excluded.status,
                error_message = excluded.error_message,
                fetched_at = excluded.fetched_at,
                updated_at = excluded.updated_at
            """,
            (
                raw_payload_page_id,
                task_id,
                source_id,
                layer,
                window_start.isoformat(),
                window_end.isoformat(),
                int(result_offset),
                int(result_record_count),
                int(record_count),
                checksum,
                payload_json,
                status,
                error_message,
                _dt(fetched_at),
                created_at,
                updated_at,
            ),
        )
        self.connection.commit()
        return raw_payload_page_id

    def last_successful_offset(self, *, task_id: str) -> int | None:
        row = self.connection.execute(
            """
            SELECT MAX(result_offset) AS result_offset
            FROM raw_payload_pages
            WHERE task_id = %s AND status = 'succeeded'
            """,
            (task_id,),
        ).fetchone()
        return None if row["result_offset"] is None else int(row["result_offset"])

    def get_raw_payload_page(self, raw_payload_page_id: str) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT * FROM raw_payload_pages WHERE raw_payload_page_id = %s",
            (raw_payload_page_id,),
        ).fetchone()
        if row is None:
            raise KeyError(raw_payload_page_id)
        data = dict(row)
        data["payload_json"] = json.loads(data["payload_json"])
        return data

    def upsert_normalized_permit(
        self,
        *,
        source_id: str,
        layer: str,
        permit_id: str,
        parcel_id: str | None,
        civic_address: str | None,
        municipality: str | None,
        issued_date: date | None,
        permit_type: str | None,
        permit_value: int | None,
        status: str | None,
        raw_payload_page_id: str,
        normalized_at: datetime,
    ) -> str:
        existing = self.connection.execute(
            """
            SELECT normalized_permit_id, created_at FROM normalized_permits
            WHERE source_id = %s AND layer = %s AND permit_id = %s
            """,
            (source_id, layer, permit_id),
        ).fetchone()
        normalized_permit_id = str(existing["normalized_permit_id"]) if existing else _new_id("permit")
        created_at = str(existing["created_at"]) if existing else _now()
        updated_at = _now()
        self.connection.execute(
            """
            INSERT INTO normalized_permits (
                normalized_permit_id, source_id, layer, permit_id, parcel_id, civic_address,
                municipality, issued_date, permit_type, permit_value, status,
                raw_payload_page_id, normalized_at, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(source_id, layer, permit_id) DO UPDATE SET
                parcel_id = excluded.parcel_id,
                civic_address = excluded.civic_address,
                municipality = excluded.municipality,
                issued_date = excluded.issued_date,
                permit_type = excluded.permit_type,
                permit_value = excluded.permit_value,
                status = excluded.status,
                raw_payload_page_id = excluded.raw_payload_page_id,
                normalized_at = excluded.normalized_at,
                updated_at = excluded.updated_at
            """,
            (
                normalized_permit_id,
                source_id,
                layer,
                permit_id,
                parcel_id,
                civic_address,
                municipality,
                issued_date.isoformat() if issued_date else None,
                permit_type,
                permit_value,
                status,
                raw_payload_page_id,
                _dt(normalized_at),
                created_at,
                updated_at,
            ),
        )
        self.connection.commit()
        return normalized_permit_id

    def get_normalized_permit(self, *, source_id: str, layer: str, permit_id: str) -> dict[str, Any]:
        row = self.connection.execute(
            """
            SELECT * FROM normalized_permits
            WHERE source_id = %s AND layer = %s AND permit_id = %s
            """,
            (source_id, layer, permit_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"{source_id}/{layer}/{permit_id}")
        return dict(row)

    def market_snapshot(self) -> dict[str, Any]:
        latest_page = self.connection.execute(
            "SELECT MAX(fetched_at) AS latest_fetched_at FROM raw_payload_pages WHERE status = 'succeeded'"
        ).fetchone()
        return {
            "permit_count": self.count_rows("normalized_permits"),
            "raw_page_count": self.count_rows("raw_payload_pages"),
            "latest_fetched_at": latest_page["latest_fetched_at"],
        }

    def ingestion_status(self) -> dict[str, Any]:
        counts = {
            "runs": self.count_rows("ingestion_runs"),
            "tasks": self.count_rows("ingestion_tasks"),
            "raw_pages": self.count_rows("raw_payload_pages"),
            "permits": self.count_rows("normalized_permits"),
        }
        rows = self.connection.execute(
            """
            SELECT
                task_id,
                run_id,
                source_id,
                layer,
                window_start,
                window_end,
                mode,
                status,
                (
                    SELECT MAX(result_offset)
                    FROM raw_payload_pages p
                    WHERE p.task_id = t.task_id AND p.status = 'succeeded'
                ) AS latest_successful_offset,
                (
                    SELECT COUNT(*)
                    FROM raw_payload_pages p
                    WHERE p.task_id = t.task_id AND p.status = 'succeeded'
                ) AS successful_pages
            FROM ingestion_tasks t
            ORDER BY updated_at DESC
            """
        ).fetchall()
        latest_run = self.connection.execute(
            "SELECT run_id, mode, status, created_at, updated_at FROM ingestion_runs ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        return {
            "counts": counts,
            "latest_run": dict(latest_run) if latest_run else None,
            "tasks": [dict(row) for row in rows],
        }


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _dt(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
