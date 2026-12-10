"""Incremental address geocoding with persistent Parquet cache (GCS/local),
US Census Batch Geocoder API, and static ZCTA centroid fallback.
"""

from __future__ import annotations

import csv
import io
import json
import logging
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pyarrow as pa
import pyarrow.parquet as pq

from ingest.storage import StateStore

logger = logging.getLogger(__name__)

CENSUS_BATCH_URL = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
CACHE_REL_PATH = "cache/geocode_cache.parquet"


def normalize_address_key(address: str, city: str, state: str, zip_code: str) -> str:
    return "|".join(
        [
            " ".join(address.upper().split()),
            " ".join(city.upper().split()),
            state.strip().upper()[:2],
            "".join(ch for ch in zip_code if ch.isdigit())[:5],
        ]
    )


def _load_zcta_centroids(zcta_path: Path) -> dict[str, tuple[float, float]]:
    if not zcta_path.exists():
        return {}
    raw: dict[str, list[Any]] = json.loads(zcta_path.read_text(encoding="utf-8"))
    out: dict[str, tuple[float, float]] = {}
    for zip_code, vals in raw.items():
        if isinstance(vals, list) and len(vals) >= 2:
            out[zip_code] = (float(vals[0]), float(vals[1]))
    return out


def _call_census_batch_geocoder(
    rows: list[tuple[str, str, str, str, str]],
    timeout_seconds: float = 90.0,
) -> dict[str, tuple[float, float]]:
    """Submit up to 1,000 addresses to the US Census Batch Geocoder.

    Each tuple in rows is (addr_key, street, city, state, zip_code).
    Returns {addr_key: (lat, lon)} for matched addresses.
    """
    if not rows:
        return {}

    buf = io.StringIO()
    writer = csv.writer(buf)
    for idx, (_key, street, city, state, zip_code) in enumerate(rows):
        writer.writerow([str(idx), street, city, state, zip_code])

    matched: dict[str, tuple[float, float]] = {}
    files = {"addressFile": ("addresses.csv", buf.getvalue().encode("utf-8"), "text/csv")}
    data = {"benchmark": "Public_AR_Current"}

    with httpx.Client(timeout=timeout_seconds, follow_redirects=True) as client:
        resp = client.post(CENSUS_BATCH_URL, data=data, files=files)
        resp.raise_for_status()

    reader = csv.reader(io.StringIO(resp.text))
    for parts in reader:
        # Format: id, input_address, match_indicator, match_type, matched_address, "lon,lat", tiger_id, side
        if len(parts) < 6:
            continue
        if parts[2].strip().lower() != "match":
            continue
        try:
            row_idx = int(parts[0].strip())
            lon_str, lat_str = parts[5].strip().split(",")
            lat = round(float(lat_str), 6)
            lon = round(float(lon_str), 6)
            if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                matched[rows[row_idx][0]] = (lat, lon)
        except (ValueError, IndexError):
            continue

    return matched


def geocode_missing_locations(
    con: duckdb.DuckDBPyConnection,
    store: StateStore,
    zcta_path: Path,
    work_dir: Path,
    census_enabled: bool = True,
    batch_size: int = 1000,
) -> dict[str, int]:
    """Fill missing lat/lon on raw_locations using cache -> US Census Batch Geocoder -> ZCTA fallback."""
    missing = con.execute(
        """
        SELECT DISTINCT address, city, state, zip
        FROM raw_locations
        WHERE lat IS NULL OR lon IS NULL
        """
    ).fetchall()

    if not missing:
        return {"missing": 0, "cache_hits": 0, "census_matched": 0, "zcta_fallback": 0, "unresolved": 0}

    cache_file = work_dir / "geocode_cache.parquet"
    cache: dict[str, tuple[float, float, str]] = {}
    if store.download_file(CACHE_REL_PATH, cache_file):
        tbl = pq.read_table(cache_file)
        for key, lat, lon, source in zip(
            tbl["addr_key"].to_pylist(),
            tbl["lat"].to_pylist(),
            tbl["lon"].to_pylist(),
            tbl["source"].to_pylist(),
            strict=False,
        ):
            if key and lat is not None and lon is not None:
                cache[str(key)] = (float(lat), float(lon), str(source or "cache"))

    zcta_centroids = _load_zcta_centroids(zcta_path)

    to_geocode: list[tuple[str, str, str, str, str]] = []
    seen_keys: set[str] = set()
    cache_hits = 0

    for address, city, state, zip_code in missing:
        addr_key = normalize_address_key(address or "", city or "", state or "", zip_code or "")
        if addr_key in seen_keys:
            continue
        seen_keys.add(addr_key)
        if addr_key in cache:
            cache_hits += 1
        else:
            to_geocode.append((addr_key, address or "", city or "", state or "", zip_code or ""))

    census_matched = 0
    zcta_fallback = 0
    unresolved = 0
    cache_dirty = False

    # Batch-geocode only new/changed uncached addresses via US Census Batch Geocoder
    census_results: dict[str, tuple[float, float]] = {}
    if census_enabled and to_geocode:
        for start in range(0, len(to_geocode), batch_size):
            chunk = to_geocode[start : start + batch_size]
            try:
                batch_hits = _call_census_batch_geocoder(chunk)
                census_results.update(batch_hits)
            except Exception as exc:
                logger.warning("US Census Batch Geocoder unavailable for chunk %d: %s", start, exc)

    for addr_key, _street, _city, _state, zip_code in to_geocode:
        if addr_key in census_results:
            lat, lon = census_results[addr_key]
            cache[addr_key] = (lat, lon, "census")
            census_matched += 1
            cache_dirty = True
            continue

        z5 = "".join(ch for ch in zip_code if ch.isdigit())[:5]
        if z5 in zcta_centroids:
            lat, lon = zcta_centroids[z5]
            cache[addr_key] = (lat, lon, "zcta")
            zcta_fallback += 1
            cache_dirty = True
        else:
            unresolved += 1

    # Apply resolved coordinates back into DuckDB raw_locations
    resolved_rows: list[tuple[str, float, float]] = []
    for address, city, state, zip_code in missing:
        addr_key = normalize_address_key(address or "", city or "", state or "", zip_code or "")
        if addr_key in cache:
            lat, lon, _src = cache[addr_key]
            resolved_rows.append((addr_key, lat, lon))

    if resolved_rows:
        arrow_resolved = pa.table(
            {
                "addr_key": pa.array([r[0] for r in resolved_rows], type=pa.string()),
                "lat": pa.array([r[1] for r in resolved_rows], type=pa.float64()),
                "lon": pa.array([r[2] for r in resolved_rows], type=pa.float64()),
            }
        )
        con.register("_geo_resolved", arrow_resolved)
        con.execute(
            """
            UPDATE raw_locations AS l
            SET lat = g.lat, lon = g.lon
            FROM _geo_resolved AS g
            WHERE l.addr_key = g.addr_key
              AND (l.lat IS NULL OR l.lon IS NULL)
            """
        )
        con.unregister("_geo_resolved")

    if cache_dirty and cache:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_table = pa.table(
            {
                "addr_key": pa.array(list(cache.keys()), type=pa.string()),
                "lat": pa.array([v[0] for v in cache.values()], type=pa.float64()),
                "lon": pa.array([v[1] for v in cache.values()], type=pa.float64()),
                "source": pa.array([v[2] for v in cache.values()], type=pa.string()),
            }
        )
        pq.write_table(cache_table, cache_file, compression="zstd")
        store.upload_file(cache_file, CACHE_REL_PATH)

    stats = {
        "missing": len(missing),
        "cache_hits": cache_hits,
        "census_matched": census_matched,
        "zcta_fallback": zcta_fallback,
        "unresolved": unresolved,
    }
    logger.info("Geocoding summary: %s", stats)
    return stats
