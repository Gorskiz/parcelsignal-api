"""Typed ingestion data contracts for future storage and worker code."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import Enum
from typing import Any, Literal


class IngestionTaskStatus(str, Enum):
    PLANNED = "planned"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class SourceRecord:
    source_id: str
    external_id: str
    source_url: str | None
    observed_at: datetime
    source_updated_at: datetime | None = None


@dataclass(frozen=True)
class IngestionTask:
    task_id: str
    source_id: str
    window_start: date
    window_end: date
    mode: Literal["backfill", "monthly"]
    status: IngestionTaskStatus = IngestionTaskStatus.PLANNED
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class IngestionRun:
    run_id: str
    mode: Literal["backfill", "monthly"]
    source_ids: tuple[str, ...]
    tasks: tuple[IngestionTask, ...]
    status: IngestionTaskStatus = IngestionTaskStatus.PLANNED
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class RawPayloadMetadata:
    payload_id: str
    source_id: str
    external_id: str | None
    content_type: str
    checksum_sha256: str
    storage_uri: str
    fetched_at: datetime
    record_count: int | None = None


@dataclass(frozen=True)
class NormalizedPropertyRecord:
    parcel_id: str
    pid: str | None
    civic_address: str | None
    municipality: str | None
    assessment_value: int | None
    land_area_sq_m: float | None
    geometry_wkt: str | None
    source_ids: tuple[str, ...]
    normalized_at: datetime


@dataclass(frozen=True)
class NormalizedSaleRecord:
    sale_id: str
    parcel_id: str
    sale_date: date | None
    sale_price: int | None
    instrument_number: str | None
    source_ids: tuple[str, ...]
    normalized_at: datetime


@dataclass(frozen=True)
class NormalizedPermitRecord:
    permit_id: str
    parcel_id: str | None
    civic_address: str | None
    municipality: str | None
    issued_date: date | None
    permit_type: str | None
    permit_value: int | None
    status: str | None
    source_ids: tuple[str, ...]
    normalized_at: datetime


@dataclass(frozen=True)
class NormalizedComparableRecord:
    comparable_id: str
    subject_parcel_id: str
    comparable_parcel_id: str
    score: float
    factors: dict[str, Any]
    source_ids: tuple[str, ...]
    generated_at: datetime
