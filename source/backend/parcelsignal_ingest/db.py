"""PostgreSQL access layer for ParcelSignal.

Replaces the previous per-call ``sqlite3.connect`` pattern with a single
autocommit connection pool. Query helpers stay synchronous so the existing
FastAPI handlers can keep offloading them via ``run_in_threadpool``.

Connection target is a DSN in ``PARCELSIGNAL_DATABASE_URL`` (e.g.
``postgresql://parcel:password@localhost:5432/parcel``). The pool is
autocommit so the many read-only helpers that never call ``commit()`` do not
leave connections ``idle in transaction``; write paths that need atomicity use
``with conn.transaction(): ...`` explicitly.
"""

from __future__ import annotations

import os
import re
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Sequence

import psycopg
from psycopg import conninfo as _conninfo
from psycopg_pool import ConnectionPool

_ENV_DSN = "PARCELSIGNAL_DATABASE_URL"
_ENV_TEST_DSN = "PARCELSIGNAL_TEST_DATABASE_URL"


class CompatRow:
    """A row that mimics ``sqlite3.Row``.

    Supports integer/slice indexing *and* string-key lookup, ``keys()`` (so
    ``dict(row)`` works), value iteration, ``len()`` and ``in``. This lets the
    ported call sites keep both ``row[0]`` and ``row["col"]`` access unchanged.
    """

    __slots__ = ("_cols", "_index", "_vals")

    def __init__(self, cols: tuple[str, ...], index: dict[str, int], vals: tuple[Any, ...]) -> None:
        self._cols = cols
        self._index = index
        self._vals = vals

    def __getitem__(self, key: "int | slice | str") -> Any:
        if isinstance(key, (int, slice)):
            return self._vals[key]
        try:
            return self._vals[self._index[key]]
        except KeyError:  # sqlite3.Row raises IndexError for an unknown key
            raise IndexError(f"No item with key {key!r}") from None

    def keys(self) -> list[str]:
        return list(self._cols)

    def get(self, key: str, default: Any = None) -> Any:
        idx = self._index.get(key)
        return default if idx is None else self._vals[idx]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._vals)

    def __len__(self) -> int:
        return len(self._vals)

    def __contains__(self, key: str) -> bool:
        return key in self._index

    def __repr__(self) -> str:
        return f"CompatRow({dict(zip(self._cols, self._vals))!r})"


def compat_row_factory(cursor: "psycopg.Cursor[Any]"):
    """psycopg row factory producing :class:`CompatRow` instances."""

    desc = cursor.description
    if desc is None:  # non-SELECT statements have no result columns
        return lambda values: values
    cols = tuple(d.name for d in desc)
    index = {name: i for i, name in enumerate(cols)}

    def make(values: Sequence[Any]) -> CompatRow:
        return CompatRow(cols, index, tuple(values))

    return make


def resolve_dsn() -> str:
    dsn = os.environ.get(_ENV_DSN) or os.environ.get(_ENV_TEST_DSN)
    if not dsn:
        raise RuntimeError(
            f"{_ENV_DSN} is not set. ParcelSignal now requires PostgreSQL; the "
            "SQLite backend (PARCELSIGNAL_DB_PATH) has been retired."
        )
    return dsn


_pool: ConnectionPool | None = None
_pool_dsn: str | None = None
_pool_lock = threading.Lock()


def get_pool() -> ConnectionPool:
    """Return the process-wide pool, creating it on first use.

    The pool is keyed on the resolved DSN so tests that repoint
    ``PARCELSIGNAL_TEST_DATABASE_URL`` (schema-per-test) transparently rebuild
    it via :func:`reset_pool`.
    """

    global _pool, _pool_dsn
    dsn = resolve_dsn()
    with _pool_lock:
        if _pool is None or _pool_dsn != dsn:
            if _pool is not None:
                _pool.close()
            pool = ConnectionPool(
                conninfo=dsn,
                min_size=int(os.environ.get("PARCELSIGNAL_DB_POOL_MIN", "1")),
                max_size=int(os.environ.get("PARCELSIGNAL_DB_POOL_MAX", "10")),
                kwargs={"autocommit": True, "row_factory": compat_row_factory},
                open=False,
            )
            pool.open()
            _pool = pool
            _pool_dsn = dsn
        return _pool


def reset_pool() -> None:
    """Dispose of the current pool (used by the test harness between schemas)."""

    global _pool, _pool_dsn
    with _pool_lock:
        if _pool is not None:
            _pool.close()
        _pool = None
        _pool_dsn = None


@contextmanager
def connection() -> "Iterator[psycopg.Connection[Any]]":
    """Check an autocommit connection out of the pool for the block's duration."""

    with get_pool().connection() as conn:
        yield conn


def database_ready() -> bool:
    """Connectivity probe that replaces the old ``db_path.exists()`` gates."""

    try:
        with connection() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


def database_label() -> str:
    """Redacted ``host:port/dbname`` for the runtime-status endpoint (no password)."""

    try:
        parts = _conninfo.conninfo_to_dict(resolve_dsn())
    except Exception:
        return "unconfigured"
    return f"{parts.get('host', '?')}:{parts.get('port', '5432')}/{parts.get('dbname', '?')}"


# --- placeholder translation ------------------------------------------------
# psycopg uses ``%s`` placeholders and treats a bare ``%`` in the query text as
# the start of a placeholder. Trivial statements written with SQLite's ``?`` are
# translated here; any query mixing ``?`` with a literal ``%`` is rejected so it
# gets hand-authored (``%%`` + ``%s``) instead of silently mistranslated.
_BARE_PCT = re.compile(r"%(?![%s(])")


def q(sql: str) -> str:
    """Translate ``?`` placeholders to ``%s`` for psycopg.

    Raises if the statement also contains a bare literal ``%`` — those queries
    must be written directly in psycopg form.
    """

    if "?" in sql and _BARE_PCT.search(sql):
        raise ValueError(
            "Query mixes '?' placeholders with a literal '%'; hand-author it for "
            "psycopg using %s placeholders and %% for literal percents."
        )
    return sql.replace("?", "%s")
