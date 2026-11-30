"""Conservative live-preview adapter for HRM ArcGIS Open Data."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Any, Callable, Mapping

import requests

from .models import NormalizedPermitRecord, RawPayloadMetadata
from .sources import DISCLAIMER_TEXT, HRM_OPEN_DATA


ARCGIS_BASE = "https://services2.arcgis.com/11XBiaBYA9Ep0yNJ/arcgis/rest/services"
PERMIT_SERVICE = "PPLC_Permits_Geolocated/FeatureServer"
SUBDIVISION_SERVICE = "PPLC_Subdivision_Applications_Geolocated/FeatureServer/0"
PARCEL_POLYGONS_SERVICE = "HRM_Parcel_Polygon_with_Accounts/FeatureServer/0"
ZONING_BOUNDARIES_SERVICE = "ZoningBoundaries/FeatureServer/0"
SUBDIVISION_QUERY_URL = f"{ARCGIS_BASE}/{SUBDIVISION_SERVICE}/query"
PARCEL_POLYGONS_QUERY_URL = f"{ARCGIS_BASE}/{PARCEL_POLYGONS_SERVICE}/query"
ZONING_BOUNDARIES_QUERY_URL = f"{ARCGIS_BASE}/{ZONING_BOUNDARIES_SERVICE}/query"

PERMIT_LAYERS: Mapping[str, int] = {
    "building": 0,
    "construction": 1,
    "engineering": 2,
    "landuse": 4,
}

DEFAULT_PREVIEW_RECORDS = 5
MAX_PREVIEW_RECORDS = 25
DEFAULT_BULK_PAGE_SIZE = 2000
MAX_BULK_PAGE_SIZE = 2000
DEFAULT_BULK_THROTTLE_SECONDS = 0.20
DEFAULT_TIMEOUT_SECONDS = 15.0
USER_AGENT = "ParcelSignal/0.1 live-preview contact=operator-triggered"
DATE_FIELD = "DATE_OF_PERMIT_ISSUANCE"
RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
LIVE_PREVIEW_WARNING = "Live preview only; records are fetched on demand and are not persisted."
BULK_INGEST_WARNING = "Bulk HRM permit window fetch; persistence/checkpoint storage is not configured yet."


class HrmArcGISError(RuntimeError):
    """Raised when an HRM ArcGIS request fails with useful operator context."""


def cap_preview_limit(limit: int | None) -> int:
    if limit is None:
        return DEFAULT_PREVIEW_RECORDS
    return max(1, min(int(limit), MAX_PREVIEW_RECORDS))


def cap_bulk_page_size(page_size: int | None) -> int:
    if page_size is None:
        return DEFAULT_BULK_PAGE_SIZE
    return max(1, min(int(page_size), MAX_BULK_PAGE_SIZE))


def permit_layer_url(layer: str) -> str:
    if layer not in PERMIT_LAYERS:
        allowed = ", ".join(sorted(PERMIT_LAYERS))
        raise ValueError(f"Unsupported HRM permit layer {layer!r}; expected one of: {allowed}")
    return f"{ARCGIS_BASE}/{PERMIT_SERVICE}/{PERMIT_LAYERS[layer]}/query"


def build_arcgis_query_params(
    start: date,
    end: date,
    limit: int | None = DEFAULT_PREVIEW_RECORDS,
    *,
    offset: int = 0,
    date_field: str = DATE_FIELD,
    out_fields: str = "*",
) -> dict[str, object]:
    """Build a tiny, bounded ArcGIS query for a half-open date window."""

    if end <= start:
        raise ValueError("end must be after start")

    bounded_limit = cap_preview_limit(limit)
    where = f"{date_field} >= DATE '{start.isoformat()}' AND {date_field} < DATE '{end.isoformat()}'"
    return {
        "f": "json",
        "where": where,
        "outFields": out_fields,
        "orderByFields": f"{date_field} ASC, OBJECTID ASC",
        "resultRecordCount": bounded_limit,
        "resultOffset": max(0, int(offset)),
        "returnGeometry": "false",
    }


def build_bulk_arcgis_query_params(
    start: date,
    end: date,
    page_size: int | None = DEFAULT_BULK_PAGE_SIZE,
    *,
    offset: int = 0,
    date_field: str = DATE_FIELD,
    out_fields: str = "*",
) -> dict[str, object]:
    """Build production-style HRM ArcGIS params for a paged bulk permit pull."""

    if end <= start:
        raise ValueError("end must be after start")

    bounded_page_size = cap_bulk_page_size(page_size)
    where = f"{date_field} >= DATE '{start.isoformat()}' AND {date_field} < DATE '{end.isoformat()}'"
    return {
        "f": "json",
        "where": where,
        "outFields": out_fields,
        "orderByFields": "OBJECTID ASC",
        "resultRecordCount": bounded_page_size,
        "resultOffset": max(0, int(offset)),
        "returnGeometry": "false",
    }


class HrmArcGISClient:
    def __init__(
        self,
        *,
        session: Any | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = 2,
        backoff_seconds: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.session = session or requests.Session()
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.sleep = sleep

    def query_layer(self, layer: str, params: Mapping[str, object], *, http_method: str = "GET") -> dict[str, Any]:
        url = permit_layer_url(layer)
        last_status: int | None = None
        last_text = ""
        method = http_method.upper()
        if method not in {"GET", "POST"}:
            raise ValueError("http_method must be GET or POST")

        for attempt in range(self.max_retries + 1):
            try:
                if method == "POST":
                    response = self.session.post(
                        url,
                        data=dict(params),
                        headers={"User-Agent": USER_AGENT},
                        timeout=self.timeout,
                    )
                else:
                    response = self.session.get(
                        url,
                        params=dict(params),
                        headers={"User-Agent": USER_AGENT},
                        timeout=self.timeout,
                    )
            except requests.RequestException as exc:
                if attempt >= self.max_retries:
                    raise HrmArcGISError(f"HRM ArcGIS request failed for layer {layer}: {exc}") from exc
                self.sleep(self.backoff_seconds * (2**attempt))
                continue

            last_status = getattr(response, "status_code", None)
            last_text = getattr(response, "text", "")
            if last_status in RETRY_STATUS_CODES and attempt < self.max_retries:
                self.sleep(self.backoff_seconds * (2**attempt))
                continue

            if last_status and last_status >= 400:
                raise HrmArcGISError(f"HRM ArcGIS request failed for layer {layer}: HTTP {last_status} {last_text}")

            try:
                payload = response.json()
            except ValueError as exc:
                raise HrmArcGISError(f"HRM ArcGIS returned invalid JSON for layer {layer}") from exc

            if isinstance(payload, dict) and payload.get("error"):
                raise HrmArcGISError(f"HRM ArcGIS error for layer {layer}: {payload['error']}")
            if not isinstance(payload, dict):
                raise HrmArcGISError(f"HRM ArcGIS returned unexpected payload for layer {layer}")
            return payload

        raise HrmArcGISError(f"HRM ArcGIS request failed for layer {layer}: HTTP {last_status} {last_text}")


def normalize_arcgis_feature(
    *,
    layer: str,
    feature: Mapping[str, Any],
    fetched_at: datetime | None = None,
) -> dict[str, object]:
    fetched_at = fetched_at or datetime.now(UTC)
    attributes = dict(feature.get("attributes") or {})
    checksum = _checksum(attributes)
    external_id = _first_value(attributes, "PERMIT_NUMBER", "PERMIT_NUM", "PERMIT_ID", "APPLICATION_NUMBER", "OBJECTID")
    permit_id = str(external_id) if external_id is not None and str(external_id).strip() else f"hrm-{layer}-{checksum[:12]}"

    civic = _civic_address(attributes)
    normalized = NormalizedPermitRecord(
        permit_id=permit_id,
        parcel_id=_normalize_pid(_first_value(attributes, "PID", "PARCEL_ID", "PARCELID")),
        civic_address=civic,
        municipality=_clean_string(_first_value(attributes, "COMMUNITY", "MUNICIPALITY", "AREA")),
        issued_date=_parse_arcgis_date(_first_value(attributes, DATE_FIELD, "ISSUED_DATE")),
        permit_type=_clean_string(_first_value(attributes, "WORK_TYPE", "PRIMARY_WORK_SCOPE", "PERMIT_TYPE", "TYPE")),
        permit_value=_parse_int(_first_value(attributes, "ESTIMATED_PROJECT_VALUE", "PROJECT_VALUE", "PERMIT_VALUE", "VALUE")),
        status=_clean_string(_first_value(attributes, "PERMIT_STATUS", "STATUS")),
        source_ids=(HRM_OPEN_DATA.source_id,),
        normalized_at=fetched_at,
    )
    metadata = RawPayloadMetadata(
        payload_id=f"sha256:{checksum}",
        source_id=HRM_OPEN_DATA.source_id,
        external_id=permit_id,
        content_type="application/json",
        checksum_sha256=checksum,
        storage_uri=f"preview://hrm_open_data/permits/{layer}/{permit_id}",
        fetched_at=fetched_at,
        record_count=1,
    )

    return {
        "normalized": normalized,
        "raw_payload_metadata": metadata,
        "preview_payload": {
            "layer": layer,
            "raw_attributes": attributes,
        },
    }


def fetch_hrm_permits_preview(
    *,
    layer: str,
    start: date,
    end: date,
    limit: int = DEFAULT_PREVIEW_RECORDS,
    client: HrmArcGISClient | None = None,
) -> dict[str, object]:
    bounded_limit = cap_preview_limit(limit)
    params = build_arcgis_query_params(start=start, end=end, limit=bounded_limit)
    payload = (client or HrmArcGISClient()).query_layer(layer, params)
    features = payload.get("features") or []
    fetched_at = datetime.now(UTC)
    records = [serialize_preview_record(normalize_arcgis_feature(layer=layer, feature=feature, fetched_at=fetched_at)) for feature in features]

    return {
        "source": {
            "source_id": HRM_OPEN_DATA.source_id,
            "name": HRM_OPEN_DATA.name,
            "publisher": HRM_OPEN_DATA.publisher,
            "homepage_url": HRM_OPEN_DATA.homepage_url,
            "attribution": HRM_OPEN_DATA.attribution,
            "disclaimer": DISCLAIMER_TEXT,
            "official_record_warning": HRM_OPEN_DATA.official_record_warning,
        },
        "planning_only": False,
        "external_fetches": 1,
        "layer": layer,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "requested_limit": bounded_limit,
        "raw_record_count": len(features),
        "records": records,
        "warning": LIVE_PREVIEW_WARNING,
    }


def fetch_hrm_permits_window(
    *,
    layer: str,
    start: date,
    end: date,
    page_size: int = DEFAULT_BULK_PAGE_SIZE,
    throttle_seconds: float = DEFAULT_BULK_THROTTLE_SECONDS,
    client: HrmArcGISClient | None = None,
) -> dict[str, object]:
    """Fetch one HRM permit date window using ArcGIS 2000-record POST pagination.

    This is the next logic step between preview and durable ingestion: it performs
    the production-shaped paged pull but deliberately reports persistence as not
    configured until database/raw-payload checkpoint storage lands.
    """

    arcgis = client or HrmArcGISClient(timeout=60.0)
    bounded_page_size = cap_bulk_page_size(page_size)
    offset = 0
    external_fetches = 0
    page_count = 0
    raw_record_count = 0
    records: list[dict[str, object]] = []
    fetched_at = datetime.now(UTC)

    while True:
        params = build_bulk_arcgis_query_params(start=start, end=end, page_size=bounded_page_size, offset=offset)
        payload = arcgis.query_layer(layer, params, http_method="POST")
        external_fetches += 1
        page_count += 1
        features = payload.get("features") or []
        if not isinstance(features, list):
            raise HrmArcGISError(f"HRM ArcGIS returned non-list features for layer {layer}")

        raw_record_count += len(features)
        records.extend(
            serialize_preview_record(normalize_arcgis_feature(layer=layer, feature=feature, fetched_at=fetched_at))
            for feature in features
        )

        # Page while the server signals more (exceededTransferLimit). The old
        # `short page OR no-flag` terminator stopped after page 1 when a server
        # whose page cap is below our requested size returned short pages with
        # the flag still set. Advance by the actual returned count so a
        # below-cap page doesn't skip records.
        got = len(features)
        offset += got
        if got == 0 or not payload.get("exceededTransferLimit", False):
            break

        if throttle_seconds > 0:
            arcgis.sleep(throttle_seconds)

    return {
        "source": {
            "source_id": HRM_OPEN_DATA.source_id,
            "name": HRM_OPEN_DATA.name,
            "publisher": HRM_OPEN_DATA.publisher,
            "homepage_url": HRM_OPEN_DATA.homepage_url,
            "attribution": HRM_OPEN_DATA.attribution,
            "disclaimer": DISCLAIMER_TEXT,
            "official_record_warning": HRM_OPEN_DATA.official_record_warning,
        },
        "planning_only": False,
        "persistence": "not_configured",
        "external_fetches": external_fetches,
        "page_count": page_count,
        "page_size": bounded_page_size,
        "throttle_seconds": throttle_seconds,
        "layer": layer,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "raw_record_count": raw_record_count,
        "records": records,
        "warning": BULK_INGEST_WARNING,
    }


def serialize_preview_record(record: Mapping[str, object]) -> dict[str, object]:
    normalized = record["normalized"]
    metadata = record["raw_payload_metadata"]
    return {
        "normalized": _jsonable_dataclass(normalized),
        "raw_payload_metadata": _jsonable_dataclass(metadata),
        "preview_payload": record["preview_payload"],
    }


def _checksum(payload: Mapping[str, Any]) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _jsonable_dataclass(value: object) -> dict[str, object]:
    data = asdict(value)  # type: ignore[arg-type]
    return {key: _jsonable(item) for key, item in data.items()}


def _jsonable(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, tuple):
        return list(value)
    return value


def _first_value(attributes: Mapping[str, Any], *names: str) -> Any:
    lower_index = {key.lower(): key for key in attributes}
    for name in names:
        key = lower_index.get(name.lower())
        if key is not None and attributes[key] not in (None, ""):
            return attributes[key]
    return None


def _clean_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_pid(value: Any) -> str | None:
    if value is None:
        return None
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    if not digits:
        return None
    return digits.zfill(8)


def _civic_address(attributes: Mapping[str, Any]) -> str | None:
    combined = _clean_string(_first_value(attributes, "CIVIC_ADDRESS", "ADDRESS", "FULL_ADDRESS"))
    if combined:
        return combined
    parts = [
        _clean_string(_first_value(attributes, "CIVIC_NUMBER", "STREET_NUMBER")),
        _clean_string(_first_value(attributes, "STREET_NAME", "STREET")),
    ]
    address = " ".join(part for part in parts if part)
    return address or None


def _parse_arcgis_date(value: Any) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            return datetime.fromtimestamp(int(value) / 1000, tz=UTC).date()
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError, OSError):
        return None


def _parse_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(str(value).replace(",", "")))
    except (TypeError, ValueError):
        return None
