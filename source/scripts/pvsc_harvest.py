#!/usr/bin/env python3
"""Harvest PVSC/datazONE assessment datasets into ParcelSignal SQLite.

Default scope is HRM because ParcelSignal's first product surface is Halifax/HRM.
The source licence supports commercial use with attribution/non-endorsement; raw
records are stored with Socrata dataset provenance before deriving joins.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

DB_PATH = Path(os.environ.get("PARCELSIGNAL_DB_PATH", "parcelsignal.db"))
LOG_PATH = DB_PATH.parent / "pvsc_harvest.jsonl"
DOMAIN = "https://www.thedatazone.ca"
PAGE_SIZE = 50000
USER_AGENT = "ParcelSignal/0.1 pvsc-harvest contact=operator-triggered"
HRM_WHERE = "municipal_unit='HALIFAX REGIONAL MUNICIPALITY (HRM)'"
LICENCE = "Open Data & Information Government Licence – PVSC & Participating Municipalities"
LICENCE_URL = "https://www.pvsc.ca/sites/default/files/shared/Open%20Data%20and%20Information%20Government%20Licence%20-%20PVSC%20and%20Participating%20Municipalities.pdf"

DATASETS = [
    {"id": "pvsc_commercial_building_characteristics", "socrata_id": "9ac6-zg6i", "name": "PVSC Commercial Building Characteristics", "priority": 210},
    {"id": "pvsc_residential_dwelling_characteristics", "socrata_id": "a859-xvcs", "name": "PVSC Residential Dwelling Characteristics", "priority": 220},
    {"id": "pvsc_parcel_sales_history", "socrata_id": "6a95-ppg4", "name": "PVSC Parcel Sales History", "priority": 230},
    {"id": "pvsc_assessed_value_history", "socrata_id": "bt58-qu28", "name": "PVSC Assessed/Taxable Value History", "priority": 240},
    {"id": "pvsc_parcel_land_sizes", "socrata_id": "wg22-3ric", "name": "PVSC Parcel Land Sizes", "priority": 250},
    # StatsCan Building Permit Survey extracts: province-wide monthly permit
    # activity for every reporting municipality, not just HRM/CBRM. These have
    # no AAN and no municipal_unit column, so they are always harvested
    # unscoped with dataset-specific record keys.
    {"id": "pvsc_bpd_major_construction", "socrata_id": "ccb7-58dr", "name": "StatsCan BPD Section A - Major Construction Projects", "priority": 260, "unscoped": True, "key_fields": ["municipality", "permit_number", "approval_date"]},
    {"id": "pvsc_bpd_minor_residential", "socrata_id": "cd73-9dph", "name": "StatsCan BPD Section B - Minor Residential Additions and Renovations", "priority": 270, "unscoped": True, "key_fields": ["municipality", "structure_type", "dwelling_type", "extract_date"]},
    {"id": "pvsc_bpd_minor_nonresidential", "socrata_id": "uqah-83mx", "name": "StatsCan BPD Section C - Minor Non-Residential Projects", "priority": 280, "unscoped": True, "key_fields": ["municipality", "building_use", "activity", "extract_date"]},
    {"id": "pvsc_bpd_residential_demolitions", "socrata_id": "k4b5-sybw", "name": "StatsCan BPD Section D - Residential Demolitions", "priority": 290, "unscoped": True, "key_fields": ["municipality", "extract_date"]},
]


def now() -> str:
    return datetime.now(UTC).isoformat()


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def checksum(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def emit(event: dict[str, Any]) -> None:
    event = {"ts": now(), **event}
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, default=str) + "\n")
    print(json.dumps(event, default=str), flush=True)


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=120)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS cross_source_datasets (
            dataset_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            name TEXT NOT NULL,
            service_url TEXT NOT NULL,
            kind TEXT NOT NULL,
            priority INTEGER NOT NULL,
            object_id_field TEXT,
            fields_json TEXT,
            source_count INTEGER,
            fetched_count INTEGER NOT NULL DEFAULT 0,
            last_offset INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'planned',
            last_error TEXT,
            first_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS cross_source_records (
            dataset_id TEXT NOT NULL REFERENCES cross_source_datasets(dataset_id) ON DELETE CASCADE,
            record_key TEXT NOT NULL,
            attributes_json TEXT NOT NULL,
            geometry_json TEXT,
            checksum_sha256 TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (dataset_id, record_key)
        );
        CREATE INDEX IF NOT EXISTS idx_cross_source_records_dataset ON cross_source_records(dataset_id);
        CREATE INDEX IF NOT EXISTS idx_cross_source_records_checksum ON cross_source_records(checksum_sha256);
        """
    )
    con.commit()
    return con


def get_json(session: requests.Session, url: str, params: dict[str, Any]) -> Any:
    last = None
    for attempt in range(4):
        try:
            r = session.get(url, params=params, timeout=120)
            last = f"HTTP {r.status_code}: {r.text[:400]}"
            if r.status_code in {429, 500, 502, 503, 504} and attempt < 3:
                time.sleep(2**attempt)
                continue
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            if attempt >= 3:
                raise RuntimeError(f"Socrata request failed: {url} {params}: {exc}; last={last}") from exc
            time.sleep(2**attempt)
    raise AssertionError("unreachable")


def norm_aan(value: Any) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return digits.zfill(8) if digits else ""


def record_key(dataset: dict[str, Any], row: dict[str, Any], index: int) -> str:
    key_fields = dataset.get("key_fields")
    if key_fields:
        parts = [str(row.get(k, "")).strip() for k in key_fields if row.get(k) not in (None, "")]
        # BPD sections can legitimately repeat a key tuple (e.g. several minor
        # permits aggregated per extract); append a row checksum to keep each
        # source row while still deduplicating identical re-fetches.
        return (":".join(parts) + ":" + checksum(row)[:16]) if parts else checksum(row)
    aan = norm_aan(row.get("aan") or row.get("assessment_account_number"))
    # Dataset ids are scope-suffixed (_hrm/_all_ns) by main(), so match on the
    # base id; exact comparison silently fell through to index-based keys and
    # left per-AAN tax-year history keyed by unstable page offsets.
    if dataset["id"].startswith("pvsc_assessed_value_history"):
        return f"{aan}:{row.get('tax_year', '')}" if aan else checksum(row)
    if dataset["id"].startswith("pvsc_parcel_land_sizes"):
        return aan if aan else checksum(row)
    # Sales and building/dwelling characteristics can legitimately have repeated
    # AANs for multi-unit/multi-building accounts. Preserve raw rows by adding
    # the source page index rather than collapsing to one row per AAN.
    if aan:
        return f"{aan}:{index}"
    return checksum(row)


def upsert_dataset(con: sqlite3.Connection, dataset: dict[str, Any], fields: list[dict[str, Any]], count: int, where: str) -> None:
    t = now()
    service_url = f"{DOMAIN}/resource/{dataset['socrata_id']}.json?where={where}"
    existing = con.execute("SELECT dataset_id FROM cross_source_datasets WHERE dataset_id=?", (dataset["id"],)).fetchone()
    payload_fields = {"fields": fields, "licence": LICENCE, "licence_url": LICENCE_URL, "scope_where": where}
    if existing:
        con.execute(
            """
            UPDATE cross_source_datasets
            SET source_id='pvsc_assessment_roll', name=?, service_url=?, kind='socrata_dataset', priority=?,
                object_id_field='aan', fields_json=?, source_count=?, updated_at=?, last_error=NULL,
                status=CASE WHEN status='completed' AND fetched_count >= ? THEN 'completed' ELSE 'running' END
            WHERE dataset_id=?
            """,
            (dataset["name"], service_url, dataset["priority"], canonical(payload_fields), count, t, count, dataset["id"]),
        )
    else:
        con.execute(
            """
            INSERT INTO cross_source_datasets (dataset_id, source_id, name, service_url, kind, priority, object_id_field, fields_json,
              source_count, fetched_count, last_offset, status, first_seen_at, updated_at)
            VALUES (?, 'pvsc_assessment_roll', ?, ?, 'socrata_dataset', ?, 'aan', ?, ?, 0, 0, 'running', ?, ?)
            """,
            (dataset["id"], dataset["name"], service_url, dataset["priority"], canonical(payload_fields), count, t, t),
        )
    con.commit()


def harvest_dataset(con: sqlite3.Connection, session: requests.Session, dataset: dict[str, Any], where: str, *, force: bool = False) -> dict[str, Any]:
    sid = dataset["socrata_id"]
    meta = get_json(session, f"{DOMAIN}/api/views/{sid}", {})
    fields = [{"fieldName": c.get("fieldName"), "name": c.get("name"), "type": c.get("dataTypeName")} for c in meta.get("columns", []) if c.get("fieldName")]
    count_payload = get_json(session, f"{DOMAIN}/resource/{sid}.json", {"$select": "count(*)", "$where": where})
    count = int(count_payload[0]["count"])
    upsert_dataset(con, dataset, fields, count, where)
    if force:
        con.execute("DELETE FROM cross_source_records WHERE dataset_id=?", (dataset["id"],))
        con.execute("UPDATE cross_source_datasets SET fetched_count=0, last_offset=0, status='running', completed_at=NULL WHERE dataset_id=?", (dataset["id"],))
        con.commit()
    state = con.execute("SELECT * FROM cross_source_datasets WHERE dataset_id=?", (dataset["id"],)).fetchone()
    if not force and state and state["status"] == "completed" and int(state["fetched_count"] or 0) >= count:
        return {"dataset_id": dataset["id"], "skipped": True, "count": count}
    offset = 0 if force else int(state["last_offset"] or 0)
    written = 0
    emit({"event": "dataset_start", "dataset_id": dataset["id"], "socrata_id": sid, "count": count, "offset": offset})
    while offset < count:
        rows = get_json(session, f"{DOMAIN}/resource/{sid}.json", {"$limit": PAGE_SIZE, "$offset": offset, "$where": where, "$order": ":id"})
        if not rows:
            break
        t = now()
        with con:
            for i, row in enumerate(rows, start=offset):
                key = record_key(dataset, row, i)
                js = canonical(row)
                cs = checksum(row)
                con.execute(
                    """
                    INSERT INTO cross_source_records (dataset_id, record_key, attributes_json, geometry_json, checksum_sha256, fetched_at, updated_at)
                    VALUES (?, ?, ?, NULL, ?, ?, ?)
                    ON CONFLICT(dataset_id, record_key) DO UPDATE SET
                      attributes_json=excluded.attributes_json, checksum_sha256=excluded.checksum_sha256,
                      fetched_at=excluded.fetched_at, updated_at=excluded.updated_at
                    """,
                    (dataset["id"], key, js, cs, t, t),
                )
        offset += len(rows)
        total = con.execute("SELECT COUNT(*) c FROM cross_source_records WHERE dataset_id=?", (dataset["id"],)).fetchone()["c"]
        complete = offset >= count or len(rows) < PAGE_SIZE
        con.execute(
            """
            UPDATE cross_source_datasets SET fetched_count=?, last_offset=?, status=?, updated_at=?, completed_at=CASE WHEN ? THEN ? ELSE completed_at END
            WHERE dataset_id=?
            """,
            (total, offset, "completed" if complete else "running", now(), 1 if complete else 0, now(), dataset["id"]),
        )
        con.commit()
        emit({"event": "page", "dataset_id": dataset["id"], "offset": offset, "page_records": len(rows), "records_total": total, "source_count": count})
        if complete:
            break
        time.sleep(0.2)
    return {"dataset_id": dataset["id"], "written": written, "source_count": count, "last_offset": offset}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db-path", default=str(DB_PATH))
    ap.add_argument("--all-ns", action="store_true", help="Pull all Nova Scotia rows; default is HRM only")
    ap.add_argument("--dataset", action="append")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    scope = "all_ns" if args.all_ns else "hrm"
    where = "1=1" if args.all_ns else HRM_WHERE
    con = connect(Path(args.db_path))
    session = requests.Session(); session.headers.update({"User-Agent": USER_AGENT})
    selected = []
    requested = set(args.dataset or [])
    for d in DATASETS:
        if d.get("unscoped"):
            scoped = {**d, "scope": "all_ns", "where": "1=1"}
        else:
            scoped = {**d, "id": f"{d['id']}_{scope}", "name": f"{d['name']} ({scope})", "scope": scope, "where": where}
        aliases = {d["id"], scoped["id"], d["socrata_id"]}
        if not requested or aliases & requested:
            selected.append(scoped)
    emit({"event": "run_start", "scope": scope, "datasets": [d["id"] for d in selected]})
    failures = []
    for d in selected:
        try:
            res = harvest_dataset(con, session, d, d["where"], force=args.force)
            emit({"event": "dataset_done", **res})
        except Exception as exc:
            msg = str(exc)
            failures.append({"dataset_id": d["id"], "error": msg})
            con.execute("UPDATE cross_source_datasets SET status='failed', last_error=?, updated_at=? WHERE dataset_id=?", (msg[-2000:], now(), d["id"]))
            con.commit()
            emit({"event": "dataset_failed", "dataset_id": d["id"], "error": msg[-2000:]})
    total = con.execute("SELECT COUNT(*) c FROM cross_source_records WHERE dataset_id LIKE 'pvsc_%'").fetchone()["c"]
    emit({"event": "run_done", "failures": failures, "pvsc_record_count": total})
    return 1 if failures else 0

if __name__ == "__main__":
    raise SystemExit(main())
