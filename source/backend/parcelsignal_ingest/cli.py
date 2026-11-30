"""Placeholder worker CLI for ingestion planning."""

from __future__ import annotations

import argparse
import json
from datetime import date

from . import db
from .hrm_arcgis import (
    DEFAULT_BULK_PAGE_SIZE,
    DEFAULT_BULK_THROTTLE_SECONDS,
    DEFAULT_PREVIEW_RECORDS,
    PERMIT_LAYERS,
    fetch_hrm_permits_preview,
)
from .planner import build_tasks, historical_backfill_windows, monthly_update_window
from .runtime import ensure_runtime_indexes, runtime_status
from .sources import SOURCES
from .storage import IngestionStorage
from .worker import ingest_hrm_permit_window


DEFAULT_SOURCE_IDS = tuple(SOURCES.keys())


def _task_summary(tasks: object) -> str:
    return json.dumps(
        {
            "planned_tasks": len(tasks),  # type: ignore[arg-type]
            "external_fetches": 0,
            "note": "Planning only. External API fetches are intentionally disabled in this scaffold.",
        },
        indent=2,
    )


def run_backfill(args: argparse.Namespace) -> None:
    windows = historical_backfill_windows(today=args.today, years=args.years)
    tasks = build_tasks(DEFAULT_SOURCE_IDS, windows, mode="backfill")
    print(_task_summary(tasks))


def run_monthly(args: argparse.Namespace) -> None:
    window = monthly_update_window(today=args.today, overlap_days=args.overlap_days)
    tasks = build_tasks(DEFAULT_SOURCE_IDS, [window], mode="monthly")
    print(_task_summary(tasks))


def run_status(_: argparse.Namespace) -> None:
    with IngestionStorage.connect() as storage:
        payload = storage.ingestion_status()
    payload["database"] = db.database_label()
    print(json.dumps(payload, indent=2, default=str))


def run_runtime_status(args: argparse.Namespace) -> None:
    print(json.dumps(runtime_status(), indent=2, default=str))


def run_runtime_indexes(args: argparse.Namespace) -> None:
    if args.verify_only:
        payload = runtime_status()
    else:
        payload = ensure_runtime_indexes()
        payload["status"] = runtime_status()
    print(json.dumps(payload, indent=2, default=str))


def run_hrm_preview(args: argparse.Namespace) -> None:
    payload = fetch_hrm_permits_preview(layer=args.layer, start=args.start, end=args.end, limit=args.limit)
    print(json.dumps(payload, indent=2, default=str))


def run_hrm_ingest(args: argparse.Namespace) -> None:
    with IngestionStorage.connect() as storage:
        payload = ingest_hrm_permit_window(
            layer=args.layer,
            start=args.start,
            end=args.end,
            page_size=args.page_size,
            throttle_seconds=args.throttle_seconds,
            resume=args.resume,
            storage=storage,
        )
    payload["database"] = db.database_label()
    print(json.dumps(payload, indent=2, default=str))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="parcelsignal-worker")
    subcommands = parser.add_subparsers(dest="command", required=True)

    backfill = subcommands.add_parser("backfill", help="Plan a historical monthly backfill without fetching external APIs.")
    backfill.add_argument("--years", type=int, default=10)
    backfill.add_argument("--today", type=date.fromisoformat, default=date.today())
    backfill.set_defaults(func=run_backfill)

    monthly = subcommands.add_parser("monthly", help="Plan the current monthly update window without fetching external APIs.")
    monthly.add_argument("--overlap-days", type=int, default=7)
    monthly.add_argument("--today", type=date.fromisoformat, default=date.today())
    monthly.set_defaults(func=run_monthly)

    status = subcommands.add_parser("status", help="Show placeholder worker status.")
    status.set_defaults(func=run_status)

    runtime_status_cmd = subcommands.add_parser("runtime-status", help="Show SQLite runtime tables, counts, indexes, and source modes.")
    runtime_status_cmd.add_argument("--db-path", default=None)
    runtime_status_cmd.set_defaults(func=run_runtime_status)

    runtime_indexes = subcommands.add_parser("runtime-indexes", help="Create or verify idempotent SQLite runtime indexes.")
    runtime_indexes.add_argument("--db-path", default=None)
    runtime_indexes.add_argument("--verify-only", action="store_true")
    runtime_indexes.set_defaults(func=run_runtime_indexes)

    overview_stats_cmd = subcommands.add_parser(
        "refresh-overview-stats",
        help="Recompute and persist the dashboard overview aggregate (run after pg_sync publish).",
    )
    overview_stats_cmd.set_defaults(func=run_refresh_overview_stats)

    hrm_preview = subcommands.add_parser(
        "hrm-preview",
        help="Fetch a tiny operator-triggered HRM permit live preview without persisting records.",
    )
    hrm_preview.add_argument("--layer", choices=sorted(PERMIT_LAYERS), required=True)
    hrm_preview.add_argument("--start", type=date.fromisoformat, required=True)
    hrm_preview.add_argument("--end", type=date.fromisoformat, required=True)
    hrm_preview.add_argument("--limit", type=int, default=DEFAULT_PREVIEW_RECORDS)
    hrm_preview.set_defaults(func=run_hrm_preview)

    hrm_ingest = subcommands.add_parser(
        "hrm-ingest",
        help="Fetch one HRM permit window with ArcGIS POST pagination and persist it to SQLite.",
    )
    hrm_ingest.add_argument("--layer", choices=sorted(PERMIT_LAYERS), required=True)
    hrm_ingest.add_argument("--start", type=date.fromisoformat, required=True)
    hrm_ingest.add_argument("--end", type=date.fromisoformat, required=True)
    hrm_ingest.add_argument("--page-size", type=int, default=DEFAULT_BULK_PAGE_SIZE)
    hrm_ingest.add_argument("--throttle-seconds", type=float, default=DEFAULT_BULK_THROTTLE_SECONDS)
    hrm_ingest.add_argument("--db-path", default=None)
    hrm_ingest.add_argument("--resume", action="store_true")
    hrm_ingest.set_defaults(func=run_hrm_ingest)
    return parser


def run_refresh_overview_stats(args: argparse.Namespace) -> None:
    # Imported lazily: pulling in the FastAPI app is only needed for this command
    # and keeps the rest of the CLI free of that import cost / any circulars.
    from .api import rebuild_overview_stats

    payload = rebuild_overview_stats()
    print(
        json.dumps(
            {
                "ok": True,
                "property_count": payload.get("property_count"),
                "permit_count": payload.get("permit_count"),
                "permit_value_total": payload.get("permit_value_total"),
                "unit_total": payload.get("unit_total"),
                "latest_refresh": payload.get("latest_refresh"),
            },
            indent=2,
        )
    )


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
