"""Durable ingestion workers for ParcelSignal source adapters."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Any

from .hrm_arcgis import (
    DEFAULT_BULK_PAGE_SIZE,
    DEFAULT_BULK_THROTTLE_SECONDS,
    HrmArcGISClient,
    HrmArcGISError,
    build_bulk_arcgis_query_params,
    cap_bulk_page_size,
    normalize_arcgis_feature,
)
from .sources import DISCLAIMER_TEXT, HRM_OPEN_DATA
from .storage import IngestionStorage


def ingest_hrm_permit_window(
    *,
    layer: str,
    start: date,
    end: date,
    storage: IngestionStorage,
    page_size: int = DEFAULT_BULK_PAGE_SIZE,
    throttle_seconds: float = DEFAULT_BULK_THROTTLE_SECONDS,
    resume: bool = False,
    client: HrmArcGISClient | None = None,
    mode: str = "monthly",
) -> dict[str, Any]:
    """Fetch, persist raw HRM ArcGIS pages, then normalize permits.

    Tests pass a fake client/session. Production CLI uses the default client only
    when an operator explicitly invokes ingestion.
    """

    arcgis = client or HrmArcGISClient(timeout=60.0)
    bounded_page_size = cap_bulk_page_size(page_size)
    task = storage.find_latest_task(
        source_id=HRM_OPEN_DATA.source_id,
        layer=layer,
        window_start=start,
        window_end=end,
        mode=mode,
    ) if resume else None

    if task:
        task_id = str(task["task_id"])
        run_id = str(task["run_id"])
    else:
        run_id = storage.create_run(mode=mode, source_ids=(HRM_OPEN_DATA.source_id,), status="running")
        task_id = storage.create_task(
            run_id=run_id,
            source_id=HRM_OPEN_DATA.source_id,
            layer=layer,
            window_start=start,
            window_end=end,
            mode=mode,
            status="running",
        )

    storage.update_run_status(run_id=run_id, status="running")
    storage.update_task_status(task_id=task_id, status="running")

    last_offset = storage.last_successful_offset(task_id=task_id) if resume else None
    offset = 0 if last_offset is None else last_offset + bounded_page_size
    external_fetches = 0
    page_count = 0
    raw_record_count = 0
    normalized_count = 0
    persisted_page_ids: list[str] = []

    try:
        while True:
            params = build_bulk_arcgis_query_params(start=start, end=end, page_size=bounded_page_size, offset=offset)
            fetched_at = datetime.now(UTC)
            payload = arcgis.query_layer(layer, params, http_method="POST")
            external_fetches += 1
            page_count += 1
            features = payload.get("features") or []
            if not isinstance(features, list):
                raise HrmArcGISError(f"HRM ArcGIS returned non-list features for layer {layer}")

            raw_page_id = storage.upsert_raw_payload_page(
                task_id=task_id,
                source_id=HRM_OPEN_DATA.source_id,
                layer=layer,
                window_start=start,
                window_end=end,
                result_offset=offset,
                result_record_count=bounded_page_size,
                record_count=len(features),
                payload=payload,
                status="succeeded",
                fetched_at=fetched_at,
            )
            persisted_page_ids.append(raw_page_id)
            raw_record_count += len(features)

            for feature in features:
                normalized = normalize_arcgis_feature(layer=layer, feature=feature, fetched_at=fetched_at)["normalized"]
                storage.upsert_normalized_permit(
                    source_id=HRM_OPEN_DATA.source_id,
                    layer=layer,
                    permit_id=normalized.permit_id,
                    parcel_id=normalized.parcel_id,
                    civic_address=normalized.civic_address,
                    municipality=normalized.municipality,
                    issued_date=normalized.issued_date,
                    permit_type=normalized.permit_type,
                    permit_value=normalized.permit_value,
                    status=normalized.status,
                    raw_payload_page_id=raw_page_id,
                    normalized_at=normalized.normalized_at,
                )
                normalized_count += 1

            # Page while the server signals more (exceededTransferLimit). The
            # old `short page OR no-flag` terminator stopped after page 1 when a
            # server whose page cap is below our requested size returned short
            # pages with the flag still set. Advance by the actual returned
            # count so a below-cap page doesn't skip records.
            got = len(features)
            offset += got
            if got == 0 or not payload.get("exceededTransferLimit", False):
                break

            if throttle_seconds > 0:
                arcgis.sleep(throttle_seconds)
    except Exception:
        storage.update_task_status(task_id=task_id, status="failed")
        storage.update_run_status(run_id=run_id, status="failed")
        raise

    storage.update_task_status(task_id=task_id, status="succeeded")
    storage.update_run_status(run_id=run_id, status="succeeded")

    return {
        "source": {
            **asdict(HRM_OPEN_DATA),
            "disclaimer": DISCLAIMER_TEXT,
        },
        "persistence": "postgres",
        "db_task_id": task_id,
        "run_id": run_id,
        "resume": resume,
        "start_offset": 0 if last_offset is None else last_offset + bounded_page_size,
        "external_fetches": external_fetches,
        "page_count": page_count,
        "page_size": bounded_page_size,
        "throttle_seconds": throttle_seconds,
        "layer": layer,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "raw_record_count": raw_record_count,
        "normalized_permit_count": normalized_count,
        "raw_payload_page_ids": persisted_page_ids,
    }
