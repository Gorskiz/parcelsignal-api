"""Shared pytest fixtures: an isolated PostgreSQL schema per test.

The backend now targets PostgreSQL, so tests run against a real Postgres too —
either an external one pointed to by ``PARCELSIGNAL_TEST_DATABASE_URL`` (e.g. an
SSH tunnel to the dev DB, or a CI ``services: postgres``) or, failing that, a
throwaway ``postgis/postgis`` container started via testcontainers.

Each test gets its own ``test_<uuid>`` schema (created from ``schema.sql`` and
dropped afterwards) so tests are isolated and safe to run in parallel. The app's
``db`` pool is repointed at that schema for the duration of the test.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

import psycopg
import pytest

from parcelsignal_ingest import db

_SCHEMA_SQL = (Path(__file__).parent / "schema.sql").read_text()


@pytest.fixture(scope="session")
def base_dsn() -> Iterator[str]:
    """A libpq DSN for a Postgres the tests may create/drop schemas in.

    Uses ``PARCELSIGNAL_TEST_DATABASE_URL`` when set; otherwise spins up a
    session-scoped PostGIS container.
    """

    external = os.environ.get("PARCELSIGNAL_TEST_DATABASE_URL")
    if external:
        yield external
        return

    from testcontainers.postgres import PostgresContainer

    container = PostgresContainer(
        image="postgis/postgis:16-3.4",
        username="parcel_signal",
        password="parcel_signal_test",
        dbname="parcel_signal",
    )
    container.start()
    try:
        yield container.get_connection_url(driver=None)
    finally:
        container.stop()


class SchemaHandle:
    """Handle to the per-test schema with small seed/query conveniences."""

    def __init__(self, dsn: str, schema: str) -> None:
        self.dsn = dsn
        self.schema = schema

    def connect(self) -> "psycopg.Connection[Any]":
        return psycopg.connect(self.dsn, autocommit=True, row_factory=db.compat_row_factory)

    def seed(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert dict rows into ``table`` within the test schema."""

        if not rows:
            return
        with self.connect() as conn:
            for row in rows:
                cols = list(row.keys())
                placeholders = ", ".join(["%s"] * len(cols))
                collist = ", ".join(cols)
                conn.execute(
                    f"INSERT INTO {table} ({collist}) VALUES ({placeholders})",
                    tuple(row[c] for c in cols),
                )

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> list[Any]:
        with self.connect() as conn:
            cur = conn.execute(sql, params or ())
            return cur.fetchall() if cur.description else []


@pytest.fixture()
def pg(base_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[SchemaHandle]:
    schema = f"test_{uuid.uuid4().hex}"
    with psycopg.connect(base_dsn, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}", public')
        conn.execute(_SCHEMA_SQL)

    schema_dsn = psycopg.conninfo.make_conninfo(base_dsn, options=f"-c search_path={schema},public")
    # Point the app pool (and resolve_dsn) at the isolated schema.
    monkeypatch.setenv("PARCELSIGNAL_DATABASE_URL", schema_dsn)
    monkeypatch.setenv("PARCELSIGNAL_TEST_DATABASE_URL", schema_dsn)
    db.reset_pool()
    try:
        yield SchemaHandle(schema_dsn, schema)
    finally:
        db.reset_pool()
        with psycopg.connect(base_dsn, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@pytest.fixture()
def member_access(monkeypatch):
    """Exercise research content as a member; freemium tests exercise the real gate."""
    from parcelsignal_ingest import api
    monkeypatch.setitem(api.app.dependency_overrides, api._paid_workspace_access, lambda: {"email": "content-test@example.com", "subscription": {"active": True}})
