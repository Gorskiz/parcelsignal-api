#!/usr/bin/env python3
"""Harvest province-wide Nova Scotia Open Data vectors into ParcelSignal SQLite.

This complements PVSC/datazONE by adding civic address, roads, municipal boundaries,
tax rates, Crown land, heritage, planning, topographic, transport, and environmental
context under the Nova Scotia Open Government Licence.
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
LOG_PATH = DB_PATH.parent / "ns_open_data_harvest.jsonl"
DOMAIN = "https://data.novascotia.ca"
PAGE_SIZE = 50000
USER_AGENT = "ParcelSignal/0.1 ns-open-data-harvest contact=operator-triggered"
LICENCE = "Nova Scotia Open Government Licence"
LICENCE_URL = "https://novascotia.ca/opendata/licence.asp"

DATASETS: list[dict[str, Any]] = [
    {"id": "ns_civic_points", "socrata_id": "tntn-er5g", "name": "Nova Scotia Civic Address File - Civic Points", "priority": 610, "key_fields": ["pntid"]},
    {"id": "ns_addressable_roads", "socrata_id": "xtdd-axm7", "name": "Nova Scotia Civic Address File - Addressable Roads", "priority": 620, "key_fields": ["segid"]},
    {"id": "ns_community_boundaries", "socrata_id": "a89z-tinp", "name": "NSCAF Community Boundaries", "priority": 630, "key_fields": ["objectid", "gsa_key"]},
    {"id": "ns_municipality_boundaries", "socrata_id": "7bqh-hssn", "name": "Municipality Boundaries", "priority": 640, "key_fields": ["objectid", "name"]},
    {"id": "ns_village_boundaries", "socrata_id": "23hp-7dde", "name": "Village Boundaries", "priority": 650, "key_fields": ["objectid", "name"]},
    {"id": "ns_municipal_property_tax_rates", "socrata_id": "ure8-3w7m", "name": "Municipal Property Tax Rates", "priority": 660, "key_fields": ["area", "area_type", "year"]},
    {"id": "ns_uniform_assessment", "socrata_id": "kuu2-92bp", "name": "Uniform Assessment", "priority": 670, "key_fields": ["region", "region_type", "year"]},
    {"id": "ns_crown_land", "socrata_id": "3nka-59nz", "name": "Crown Land", "priority": 710, "key_fields": ["dnr_id", "pgpi"]},
    {"id": "ns_surplus_crown_real_property", "socrata_id": "2kw3-tjdw", "name": "Surplus Crown Property Disposal - Real Property", "priority": 720, "key_fields": []},
    {"id": "ns_provincial_heritage_properties", "socrata_id": "7pnv-7sdm", "name": "Registered Heritage Properties", "priority": 730, "key_fields": ["unique_identifier_file_no", "pid"]},
    {"id": "ns_land_use_planning_comprehensiveness", "socrata_id": "m3zv-87rm", "name": "Municipal Land Use Planning Comprehensiveness", "priority": 740, "key_fields": ["municipality_name"]},
    {"id": "ns_agricultural_land_protection", "socrata_id": "y8ky-5igs", "name": "Agricultural Land Protection", "priority": 750, "key_fields": ["municipality"]},
    {"id": "ns_topo_buildings_point", "socrata_id": "n7be-bzwb", "name": "Nova Scotia Topographic DataBase - Buildings Point Layer", "priority": 810, "key_fields": []},
    {"id": "ns_topo_buildings_poly", "socrata_id": "t5xr-fjkr", "name": "Nova Scotia Topographic DataBase - Buildings Poly Layer", "priority": 820, "key_fields": []},
    {"id": "ns_road_network", "socrata_id": "484g-adjn", "name": "Nova Scotia Road Network", "priority": 830, "key_fields": ["roadsegid", "ids", "segid"]},
    {"id": "ns_traffic_volume_sections", "socrata_id": "vg5n-eehf", "name": "Traffic Volume Sections", "priority": 840, "key_fields": ["section_id", "anum"]},
    {"id": "ns_protected_areas", "socrata_id": "ticv-5du5", "name": "The Nova Scotia Protected Areas System", "priority": 910, "key_fields": ["objectid", "pro_name"]},
    {"id": "ns_old_growth_forest", "socrata_id": "wanf-acts", "name": "Old Growth Forest Policy Layer", "priority": 920, "key_fields": []},
    {"id": "ns_ecological_land_classification_2015", "socrata_id": "q6zd-39t3", "name": "Ecological Land Classification (ELC) - 2015", "priority": 930, "key_fields": []},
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


def record_key(dataset: dict[str, Any], row: dict[str, Any], index: int) -> str:
    if (dataset['id'] == 'ns_civic_points' or dataset.get('publisher_row_id')) and row.get(':id'):
        # Apartment units share PNTID; the publisher's row ID preserves each
        # distinct civic-address record, including its unit number.
        return str(row[':id'])
    parts = [str(row.get(k, "")).strip() for k in dataset.get("key_fields", []) if row.get(k) not in (None, "")]
    if parts:
        return ":".join(parts)
    return f"row:{index}:{checksum(row)[:16]}"


def upsert_dataset(con: sqlite3.Connection, dataset: dict[str, Any], fields: list[dict[str, Any]], count: int) -> None:
    t = now()
    service_url = f"{DOMAIN}/resource/{dataset['socrata_id']}.json"
    payload_fields = {"fields": fields, "licence": LICENCE, "licence_url": LICENCE_URL}
    existing = con.execute("SELECT dataset_id FROM cross_source_datasets WHERE dataset_id=?", (dataset["id"],)).fetchone()
    if existing:
        con.execute(
            """
            UPDATE cross_source_datasets
            SET source_id='nova_scotia_open_data', name=?, service_url=?, kind='socrata_dataset', priority=?,
                object_id_field=?, fields_json=?, source_count=?, updated_at=?, last_error=NULL,
                status=CASE WHEN status='completed' AND fetched_count >= ? THEN 'completed' ELSE 'running' END
            WHERE dataset_id=?
            """,
            (dataset["name"], service_url, dataset["priority"], ",".join(dataset.get("key_fields", [])), canonical(payload_fields), count, t, count, dataset["id"]),
        )
    else:
        con.execute(
            """
            INSERT INTO cross_source_datasets (dataset_id, source_id, name, service_url, kind, priority, object_id_field, fields_json,
              source_count, fetched_count, last_offset, status, first_seen_at, updated_at)
            VALUES (?, 'nova_scotia_open_data', ?, ?, 'socrata_dataset', ?, ?, ?, ?, 0, 0, 'running', ?, ?)
            """,
            (dataset["id"], dataset["name"], service_url, dataset["priority"], ",".join(dataset.get("key_fields", [])), canonical(payload_fields), count, t, t),
        )
    con.commit()


def harvest_dataset(con: sqlite3.Connection, session: requests.Session, dataset: dict[str, Any], *, force: bool = False, max_pages: int | None = None) -> dict[str, Any]:
    sid = dataset["socrata_id"]
    meta = get_json(session, f"{DOMAIN}/api/views/{sid}", {})
    fields = [{"fieldName": c.get("fieldName"), "name": c.get("name"), "type": c.get("dataTypeName")} for c in meta.get("columns", []) if c.get("fieldName")]
    count_payload = get_json(session, f"{DOMAIN}/resource/{sid}.json", {"$select": "count(*)"})
    count = int(count_payload[0]["count"])
    upsert_dataset(con, dataset, fields, count)
    if force:
        con.execute("DELETE FROM cross_source_records WHERE dataset_id=?", (dataset["id"],))
        con.execute("UPDATE cross_source_datasets SET fetched_count=0, last_offset=0, status='running', completed_at=NULL WHERE dataset_id=?", (dataset["id"],))
        con.commit()
    state = con.execute("SELECT * FROM cross_source_datasets WHERE dataset_id=?", (dataset["id"],)).fetchone()
    if not force and state and state["status"] == "completed" and int(state["fetched_count"] or 0) >= count:
        return {"dataset_id": dataset["id"], "skipped": True, "count": count}
    offset = 0 if force else int(state["last_offset"] or 0)
    pages = 0
    emit({"event": "dataset_start", "dataset_id": dataset["id"], "socrata_id": sid, "count": count, "offset": offset})
    while offset < count:
        if max_pages is not None and pages >= max_pages:
            break
        params = {"$limit": PAGE_SIZE, "$offset": offset, "$order": ":id"}
        if dataset['id'] == 'ns_civic_points' or dataset.get('publisher_row_id'):
            params['$select'] = '*, :id'
        rows = get_json(session, f"{DOMAIN}/resource/{sid}.json", params)
        if not rows:
            break
        t = now()
        with con:
            for i, row in enumerate(rows, start=offset):
                geom = row.pop("the_geom", None) or row.pop("georeference", None)
                if dataset["id"] == "ns_provincial_heritage_properties":
                    # Keep compatibility with the old register while using official coordinates.
                    row["property"] = row.get("property_name", "")
                    if row.get("latitude") is not None and row.get("longitude") is not None:
                        geom = {"type": "Point", "coordinates": [float(row["longitude"]), float(row["latitude"])]}
                key = record_key(dataset, row, i)
                con.execute(
                    """
                    INSERT INTO cross_source_records (dataset_id, record_key, attributes_json, geometry_json, checksum_sha256, fetched_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dataset_id, record_key) DO UPDATE SET
                      attributes_json=excluded.attributes_json, geometry_json=excluded.geometry_json,
                      checksum_sha256=excluded.checksum_sha256, fetched_at=excluded.fetched_at, updated_at=excluded.updated_at
                    """,
                    (dataset["id"], key, canonical(row), canonical(geom) if geom is not None else None, checksum({"attributes": row, "geometry": geom}), t, t),
                )
        offset += len(rows)
        pages += 1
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
    return {"dataset_id": dataset["id"], "pages": pages, "source_count": count, "last_offset": offset}


def summary(con: sqlite3.Connection) -> dict[str, Any]:
    rows = con.execute(
        """
        SELECT dataset_id, name, status, source_count, fetched_count, last_offset, updated_at, completed_at, last_error
        FROM cross_source_datasets
        WHERE source_id='nova_scotia_open_data'
        ORDER BY priority, dataset_id
        """
    ).fetchall()
    return {"datasets": [dict(r) for r in rows], "dataset_count": len(rows), "record_count": con.execute("SELECT COUNT(*) AS c FROM cross_source_records WHERE dataset_id LIKE 'ns_%'").fetchone()["c"]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db-path", default=str(DB_PATH))
    ap.add_argument("--dataset", action="append")
    ap.add_argument("--max-pages", type=int, default=None)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()
    con = connect(Path(args.db_path))
    if args.status:
        print(json.dumps(summary(con), indent=2, default=str))
        return 0
    requested = set(args.dataset or [])
    selected = [d for d in sorted(DATASETS, key=lambda x: (x["priority"], x["id"])) if not requested or d["id"] in requested or d["socrata_id"] in requested]
    session = requests.Session(); session.headers.update({"User-Agent": USER_AGENT})
    emit({"event": "run_start", "datasets": [d["id"] for d in selected]})
    failures = []
    for d in selected:
        try:
            emit({"event": "dataset_done", **harvest_dataset(con, session, d, force=args.force, max_pages=args.max_pages)})
        except Exception as exc:
            msg = str(exc)
            failures.append({"dataset_id": d["id"], "error": msg})
            con.execute("UPDATE cross_source_datasets SET status='failed', last_error=?, updated_at=? WHERE dataset_id=?", (msg[-2000:], now(), d["id"]))
            con.commit()
            emit({"event": "dataset_failed", "dataset_id": d["id"], "error": msg[-2000:]})
    emit({"event": "run_done", "failures": failures, "ns_open_data_record_count": con.execute("SELECT COUNT(*) c FROM cross_source_records WHERE dataset_id LIKE 'ns_%'").fetchone()["c"]})
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
