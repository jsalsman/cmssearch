"""Incremental address geocoding with persistent Parquet cache (GCS/local),
US Census Batch Geocoder API, and static ZCTA centroid fallback.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import time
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
_PO_BOX_RE = re.compile(r"^\s*(?:P\.?\s*O\.?\s*BOX|POST\s+OFFICE\s+BOX)\b", re.IGNORECASE)


def normalize_zip5(raw: str) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if not digits:
        return ""
    if len(digits) < 5:
        digits = digits.zfill(5)
    return digits[:5]


def normalize_address_key(address: str, city: str, state: str, zip_code: str) -> str:
    return "|".join(
        [
            " ".join(address.upper().split()),
            " ".join(city.upper().split()),
            state.strip().upper()[:2],
            normalize_zip5(zip_code),
        ]
    )


def _is_ungeocodeable_street(street: str) -> bool:
    s = street.strip()
    if not s or _PO_BOX_RE.match(s):
        return True
    # Must contain at least one digit to be a street address
    return not any(ch.isdigit() for ch in s)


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
    client: httpx.Client,
    rows: list[tuple[str, str, str, str, str]],
    max_retries: int = 3,
) -> dict[str, tuple[float, float]]:
    """Submit up to 1,000 addresses to the US Census Batch Geocoder with retry/backoff.

    Each tuple in rows is (addr_key, street, city, state, zip_code).
    Returns {addr_key: (lat, lon)} for matched addresses.
    """
    if not rows:
        return {}

    buf = io.StringIO()
    writer = csv.writer(buf)
    for idx, (_key, street, city, state, zip_code) in enumerate(rows):
        writer.writerow([str(idx), street, city, state, zip_code])

    payload_bytes = buf.getvalue().encode("utf-8")
    data = {"benchmark": "Public_AR_Current"}

    resp: httpx.Response | None = None
    for attempt in range(max_retries + 1):
        try:
            files = {"addressFile": ("addresses.csv", payload_bytes, "text/csv")}
            resp = client.post(CENSUS_BATCH_URL, data=data, files=files)
            if resp.status_code == 429 or resp.status_code >= 500:
                raise httpx.HTTPStatusError(
                    f"Transient Census HTTP {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            resp.raise_for_status()
            break
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            is_retryable = isinstance(exc, httpx.TransportError) or (
                isinstance(exc, httpx.HTTPStatusError)
                and (exc.response.status_code == 429 or exc.response.status_code >= 500)
            )
            if not is_retryable or attempt >= max_retries:
                raise
            time.sleep(min(20.0, (2.0**attempt) * 1.0))

    assert resp is not None
    matched: dict[str, tuple[float, float]] = {}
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


def _save_geocode_cache(cache: dict[str, tuple[float, float, str]], cache_file: Path, store: StateStore) -> None:
    if not cache:
        return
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


def geocode_missing_locations(
    con: duckdb.DuckDBPyConnection,
    store: StateStore,
    zcta_path: Path,
    work_dir: Path,
    census_enabled: bool = True,
    batch_size: int = 1000,
    checkpoint_every_batches: int = 10,
) -> dict[str, int]:
    """Fill missing lat/lon on raw_locations using cache -> US Census Batch Geocoder -> ZCTA fallback.

    Transient Census API failures fall back to ZCTA in-memory for the current run WITHOUT
    poisoning the persistent Parquet cache so subsequent runs retry geocoding.
    """
    missing = con.execute(
        """
        SELECT DISTINCT address, city, state, zip
        FROM raw_locations
        WHERE lat IS NULL OR lon IS NULL
        """
    ).fetchall()

    if not missing:
        return {
            "missing": 0,
            "cache_hits": 0,
            "census_matched": 0,
            "zcta_fallback": 0,
            "transient_zcta_fallback": 0,
            "unresolved": 0,
        }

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

    census_candidates: list[tuple[str, str, str, str, str]] = []
    non_street_candidates: list[tuple[str, str]] = []  # (addr_key, zip5)
    seen_keys: set[str] = set()
    cache_hits = 0

    for address, city, state, zip_code in missing:
        addr_key = normalize_address_key(address or "", city or "", state or "", zip_code or "")
        if addr_key in seen_keys:
            continue
        seen_keys.add(addr_key)
        if addr_key in cache:
            cache_hits += 1
        elif _is_ungeocodeable_street(address or "") or not census_enabled:
            non_street_candidates.append((addr_key, normalize_zip5(zip_code or "")))
        else:
            census_candidates.append(
                (addr_key, address or "", city or "", state or "", normalize_zip5(zip_code or ""))
            )

    census_matched = 0
    zcta_fallback = 0
    transient_zcta_fallback = 0
    unresolved = 0
    cache_dirty = False
    ephemeral_coords: dict[str, tuple[float, float]] = {}

    # Batch-geocode only new/changed street addresses via US Census Batch Geocoder
    if census_enabled and census_candidates:
        with httpx.Client(timeout=90.0, follow_redirects=True) as client:
            batches_processed = 0
            for start in range(0, len(census_candidates), batch_size):
                chunk = census_candidates[start : start + batch_size]
                try:
                    batch_hits = _call_census_batch_geocoder(client, chunk)
                    for addr_key, _street, _city, _state, z5 in chunk:
                        if addr_key in batch_hits:
                            lat, lon = batch_hits[addr_key]
                            cache[addr_key] = (lat, lon, "census")
                            census_matched += 1
                            cache_dirty = True
                        elif z5 in zcta_centroids:
                            # Confirmed Census no-match -> persist ZCTA centroid fallback
                            lat, lon = zcta_centroids[z5]
                            cache[addr_key] = (lat, lon, "zcta")
                            zcta_fallback += 1
                            cache_dirty = True
                        else:
                            unresolved += 1
                except Exception as exc:
                    # Transient API failure -> use ZCTA in-memory ONLY; do NOT poison persistent cache
                    logger.warning(
                        "US Census Batch Geocoder transiently unavailable for chunk %d (%s); "
                        "using ephemeral ZCTA fallback without caching.",
                        start,
                        exc,
                    )
                    for addr_key, _street, _city, _state, z5 in chunk:
                        if z5 in zcta_centroids:
                            ephemeral_coords[addr_key] = zcta_centroids[z5]
                            transient_zcta_fallback += 1
                        else:
                            unresolved += 1

                batches_processed += 1
                if cache_dirty and checkpoint_every_batches > 0 and batches_processed % checkpoint_every_batches == 0:
                    _save_geocode_cache(cache, cache_file, store)
                    cache_dirty = False

    # Resolve non-street / PO-Box / offline-mode candidates via ZCTA centroid
    for addr_key, z5 in non_street_candidates:
        if z5 in zcta_centroids:
            lat, lon = zcta_centroids[z5]
            if census_enabled:
                # PO-Box / missing street will never geocode via Census; safe to cache
                cache[addr_key] = (lat, lon, "zcta")
                cache_dirty = True
            else:
                # Offline/sample mode: cache for sample runs too
                cache[addr_key] = (lat, lon, "zcta")
                cache_dirty = True
            zcta_fallback += 1
        else:
            unresolved += 1

    # Apply deduplicated resolved coordinates back into DuckDB raw_locations
    resolved_by_key: dict[str, tuple[float, float]] = {}
    for addr_key in seen_keys:
        if addr_key in cache:
            lat, lon, _src = cache[addr_key]
            resolved_by_key[addr_key] = (lat, lon)
        elif addr_key in ephemeral_coords:
            resolved_by_key[addr_key] = ephemeral_coords[addr_key]

    if resolved_by_key:
        arrow_resolved = pa.table(
            {
                "addr_key": pa.array(list(resolved_by_key.keys()), type=pa.string()),
                "lat": pa.array([v[0] for v in resolved_by_key.values()], type=pa.float64()),
                "lon": pa.array([v[1] for v in resolved_by_key.values()], type=pa.float64()),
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
        _save_geocode_cache(cache, cache_file, store)

    stats = {
        "missing": len(missing),
        "cache_hits": cache_hits,
        "census_matched": census_matched,
        "zcta_fallback": zcta_fallback,
        "transient_zcta_fallback": transient_zcta_fallback,
        "unresolved": unresolved,
    }
    logger.info("Geocoding summary: %s", stats)
    return stats
