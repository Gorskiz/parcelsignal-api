"""Small, complete parcel tiles, independent of research/viewport result limits."""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageDraw

from . import db

TTL_SECONDS = 3600
MAX_CACHE_BYTES = 64 * 1024 * 1024
_cache: OrderedDict[tuple[str, int, int, int], tuple[float, bytes]] = OrderedDict()
_lock = threading.Lock()
# A bounded set of locks coalesces simultaneous requests for the same tile.
_tile_locks = [threading.Lock() for _ in range(64)]
_refresh_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="parcel-overview")
_refreshing: set[str] = set()


def _refresh_overview(z: int, x: int, y: int, key: str) -> None:
    try:
        parcel_overview(z, x, y, refresh=True)
    finally:
        with _lock:
            _refreshing.discard(key)


def parcel_overview(z: int, x: int, y: int, *, refresh: bool = False) -> bytes:
    """Overview raster paints the entire fabric, without a feature download cap.

    Only outlines at this scale: property colours/selection are meaningful once
    individual lots occupy several pixels, where the vector layer takes over.
    Persist these small images across deploys; they contain no account data.
    """
    west, south, east, north = tile_bounds(z, x, y)
    image = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    if east < -67 or west > -59 or north < 43 or south > 47.5:
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()
    namespace = hashlib.sha256(db.resolve_dsn().encode()).hexdigest()[:16]
    root = os.environ.get("PARCELSIGNAL_MAP_TILE_DIR")
    if not root and os.environ.get("PARCELSIGNAL_REPORT_DIR"):
        root = str(Path(os.environ["PARCELSIGNAL_REPORT_DIR"]).parent / "map-tiles")
    path = Path(root) / f"overview-v1-{namespace}-{z}-{x}-{y}.png" if root else None
    with _tile_locks[hash((namespace, z, x, y)) % len(_tile_locks)]:
        if path and path.exists() and not refresh:
            # An expired overview is still useful: serve it immediately while
            # refreshing in the background instead of stalling a map pan.
            if time.time() - path.stat().st_mtime >= 86400:
                with _lock:
                    if str(path) not in _refreshing and len(_refreshing) < 64:
                        _refreshing.add(str(path))
                        _refresh_pool.submit(_refresh_overview, z, x, y, str(path))
            return path.read_bytes()
        if not (east < -67 or west > -59 or north < 43 or south > 47.5):
            with db.connection() as con:
                rows = con.execute("""
                    WITH bounds AS (SELECT ST_TileEnvelope(%s, %s, %s) AS mercator),
                    pixels AS (
                        SELECT ST_AsMVTGeom(
                            ST_Transform(ST_SimplifyPreserveTopology(geom, %s), 3857),
                            bounds.mercator, 512, 4, true) AS geom
                        FROM nsprd_parcels CROSS JOIN bounds
                        WHERE geom && ST_Expand(ST_MakeEnvelope(%s,%s,%s,%s,4326), %s)
                    )
                    SELECT ST_AsGeoJSON(geom, 0) AS geometry FROM pixels
                    WHERE geom IS NOT NULL AND NOT ST_IsEmpty(geom) AND ST_Dimension(geom) = 2
                """, (z, x, y, (east - west) / 1024,
                      west, south, east, north, (east - west) / 64)).fetchall()
            draw = ImageDraw.Draw(image)
            for row in rows:
                if not row["geometry"]:
                    continue
                geometry = json.loads(row["geometry"])
                if geometry["type"] not in {"Polygon", "MultiPolygon"}:
                    continue
                polygons = geometry["coordinates"] if geometry["type"] == "MultiPolygon" else [geometry["coordinates"]]
                for polygon in polygons:
                    for ring in polygon:
                        if len(ring) >= 2:
                            draw.line([tuple(point) for point in ring], fill=(64, 89, 75, 145), width=1)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG", optimize=True)
        payload = buffer.getvalue()
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(f".{threading.get_ident()}.tmp")
            temp.write_bytes(payload)
            temp.replace(path)
        return payload


def tile_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    n = 2 ** z
    latitude = lambda row: math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / n))))
    return x / n * 360 - 180, latitude(y + 1), (x + 1) / n * 360 - 180, latitude(y)


def _number(column: str) -> str:
    # Match the numeric coordinate expression index used by the map API.
    return f"(CASE WHEN ({column}) ~ '^-?[0-9]*\\.?[0-9]+$' THEN ({column})::numeric ELSE 0 END)"


def _refresh_vector(z: int, x: int, y: int, key: str) -> None:
    try:
        parcel_tile(z, x, y, refresh=True)
    finally:
        with _lock:
            _refreshing.discard(key)


def parcel_tile(z: int, x: int, y: int, *, refresh: bool = False) -> bytes:
    west, south, east, north = tile_bounds(z, x, y)
    if east < -67 or west > -59 or north < 43 or south > 47.5:
        return b""
    # Separate test schemas and database targets without exposing a DSN in cache keys.
    # Format and optional publication revision prevent incompatible artifacts
    # being reused. TTL still refreshes changing assessment/permit enrichment.
    revision = os.environ.get("PARCELSIGNAL_MAP_TILE_REVISION", "")
    namespace = hashlib.sha256((db.resolve_dsn() + "|vector-v3|" + revision).encode()).hexdigest()
    root = os.environ.get("PARCELSIGNAL_MAP_TILE_DIR")
    if not root and os.environ.get("PARCELSIGNAL_REPORT_DIR"):
        root = str(Path(os.environ["PARCELSIGNAL_REPORT_DIR"]).parent / "map-tiles")
    path = Path(root) / f"vector-v3-{namespace[:16]}-{z}-{x}-{y}.pbf" if root else None
    key = (namespace, z, x, y)
    with _tile_locks[hash(key) % len(_tile_locks)]:
        if path and path.exists() and not refresh:
            # A persisted tile is safe to serve across process restarts. Keep
            # stale tiles usable while a bounded background job refreshes them.
            if time.time() - path.stat().st_mtime >= TTL_SECONDS:
                with _lock:
                    if str(path) not in _refreshing and len(_refreshing) < 64:
                        _refreshing.add(str(path))
                        _refresh_pool.submit(_refresh_vector, z, x, y, str(path))
            return path.read_bytes()
        now = time.monotonic()
        with _lock:
            cached = _cache.get(key)
            if cached and now - cached[0] < TTL_SECONDS and not refresh:
                _cache.move_to_end(key)
                return cached[1]
        with db.connection() as con:
            has_bridge = con.execute("SELECT EXISTS(SELECT 1 FROM pg_tables WHERE schemaname=current_schema() AND tablename='nsprd_spatial_pid_bridge')").fetchone()[0]
            bridge_join = ("LEFT JOIN nsprd_spatial_pid_bridge bridge ON bridge.pid = p.pid"
                           if has_bridge else "LEFT JOIN (SELECT NULL::text AS aan) bridge ON true")
            # Use the source GIST index before transforming/clipping. No LIMIT or
            # area ranking: urban and rural parcels share the same coverage.
            # MVT removes geometry smaller than its screen resolution naturally.
            row = con.execute(f"""
                WITH bounds AS (
                    SELECT ST_TileEnvelope(%s, %s, %s) AS mercator,
                           ST_Expand(ST_MakeEnvelope(%s, %s, %s, %s, 4326), %s) AS geographic
                ), polygons AS MATERIALIZED (
                    SELECT p.objectid, p.pid, p.geom AS source_geom,
                           ST_AsMVTGeom(ST_Transform(ST_SimplifyPreserveTopology(p.geom, %s), 3857),
                                        b.mercator, 4096, 64, true) AS geom
                    FROM nsprd_parcels p CROSS JOIN bounds b
                    WHERE p.geom && b.geographic
                ), features AS (
                    SELECT p.objectid, p.pid, p.geom,
                           COALESCE(NULLIF(i.assessed_value, ''), i.taxable_assessed_value,
                                    NULLIF(s.assessed_value, ''), s.taxable_assessed_value) AS assessed,
                           COALESCE(i.permit_count, s.permit_count) AS permits,
                           COALESCE(NULLIF(i.residential_living_units, ''), NULLIF(i.commercial_living_units, ''),
                                    NULLIF(s.residential_living_units, ''), s.commercial_living_units) AS units,
                           COALESCE(i.inferred_property_class, s.inferred_property_class) AS class,
                           COALESCE(i.latest_permit_date, s.latest_permit_date) AS recent
                    FROM polygons p
                    LEFT JOIN LATERAL (
                        SELECT aan, assessed_value, taxable_assessed_value, permit_count, residential_living_units,
                               commercial_living_units, inferred_property_class, latest_permit_date
                        FROM property_intelligence WHERE pid = p.pid LIMIT 1
                    ) i ON true
                    {bridge_join}
                    LEFT JOIN LATERAL (
                        SELECT * FROM (
                        SELECT assessed_value, taxable_assessed_value, permit_count, residential_living_units,
                               commercial_living_units, inferred_property_class, latest_permit_date
                        FROM property_intelligence
                        WHERE i.aan IS NULL AND aan = NULLIF(bridge.aan, '')
                        UNION ALL
                        SELECT assessed_value, taxable_assessed_value, permit_count, residential_living_units,
                               commercial_living_units, inferred_property_class, latest_permit_date
                        FROM property_intelligence
                        WHERE i.aan IS NULL AND COALESCE(bridge.aan, '') = ''
                          AND NULLIF(lat, '') IS NOT NULL AND NULLIF(lon, '') IS NOT NULL
                          AND {_number('lat')} BETWEEN ST_YMin(p.source_geom)::numeric AND ST_YMax(p.source_geom)::numeric
                          AND {_number('lon')} BETWEEN ST_XMin(p.source_geom)::numeric AND ST_XMax(p.source_geom)::numeric
                          AND ST_Covers(p.source_geom, ST_SetSRID(ST_MakePoint(
                              {_number('lon')}, {_number('lat')}), 4326))
                        ) candidates
                        ORDER BY {_number('residential_living_units')} DESC,
                                 {_number('permit_count')} DESC, {_number('assessed_value')} DESC
                        LIMIT 1
                    ) s ON true
                    WHERE p.geom IS NOT NULL
                )
                SELECT ST_AsMVT(features, 'parcels', 4096, 'geom', 'objectid') AS tile FROM features
            """, (z, x, y, west, south, east, north, (east - west) / 64,
                  (east - west) / 4096 / 2)).fetchone()
            payload = bytes(row["tile"] or b"")
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(f".{threading.get_ident()}.tmp")
            temp.write_bytes(payload)
            temp.replace(path)
            return payload
        with _lock:
            _cache[key] = (time.monotonic(), payload)
            _cache.move_to_end(key)
            size = sum(len(value[1]) for value in _cache.values())
            while (size > MAX_CACHE_BYTES or len(_cache) > 1024) and _cache:
                _, (_, removed) = _cache.popitem(last=False)
                size -= len(removed)
        return payload
