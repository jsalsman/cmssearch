"""Optional geographic scope for the ingest (e.g. one county), to fit small/free database tiers.

A scope is a set of 5-digit ZIP codes. It comes from either an explicit ZIP list (INGEST_ZIP5_FILTER /
--zip5) or one or more county FIPS codes (INGEST_COUNTY_FIPS / --county-fips, e.g. 06085 for Santa Clara
County, CA), resolved through the Census 2020 ZCTA-to-county relationship file. A ZCTA that straddles
counties is assigned to the county holding most of its land area. With no scope configured the ingest is
nationwide, exactly as before.
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

ZCTA_COUNTY_URL = (
    "https://www2.census.gov/geo/docs/maps-data/data/rel2020/zcta520/tab20_zcta520_county20_natl.txt"
)


@dataclass(frozen=True)
class RegionScope:
    county_fips: tuple[str, ...] = ()
    zip5s: frozenset[str] = field(default_factory=frozenset)
    label: str = ""

    @property
    def active(self) -> bool:
        return bool(self.zip5s)

    def scope_key(self) -> str:
        """Stable identity of the scope, folded into the manifest hash so changing scope forces a re-sync."""
        digest = hashlib.sha256(",".join(sorted(self.zip5s)).encode("utf-8")).hexdigest()[:16]
        return f"counties={','.join(self.county_fips)};zips={len(self.zip5s)}:{digest}"


def _parse_list(raw: str) -> list[str]:
    return [p for p in re.split(r"[\s,;]+", raw or "") if p]


def parse_county_zip5s(rel_text: str, county_fips: set[str]) -> tuple[set[str], dict[str, str]]:
    """Return (ZCTAs whose dominant county is in county_fips, county names by FIPS) from the Census file."""
    best: dict[str, tuple[int, str]] = {}
    names: dict[str, str] = {}
    reader = csv.DictReader(io.StringIO(rel_text.lstrip("﻿")), delimiter="|")
    for row in reader:
        zcta = (row.get("GEOID_ZCTA5_20") or "").strip()
        county = (row.get("GEOID_COUNTY_20") or "").strip()
        if not zcta or not county:
            continue
        try:
            land = int(row.get("AREALAND_PART") or 0)
        except ValueError:
            land = 0
        if county in county_fips:
            names[county] = (row.get("NAMELSAD_COUNTY_20") or county).strip()
        prev = best.get(zcta)
        if prev is None or land > prev[0]:
            best[zcta] = (land, county)
    return {z for z, (_, c) in best.items() if c in county_fips}, names


def resolve_region_scope(
    county_fips_raw: str,
    zip5_raw: str,
    cache_dir: Path | None = None,
    timeout_s: float = 60.0,
) -> RegionScope:
    """Build the configured scope; raises if a configured county cannot be resolved (never silently national)."""
    county_tokens = _parse_list(county_fips_raw)
    zip_tokens = _parse_list(zip5_raw)
    bad_counties = [c for c in county_tokens if not re.fullmatch(r"\d{1,5}", c)]
    # 5-digit ZIPs, ZIP+4 (trimmed), or leading-zero-stripped ZIPs such as 2114 (spreadsheet damage).
    bad_zips = [z for z in zip_tokens if not re.fullmatch(r"\d{3,5}(-\d{4})?", z)]
    if bad_counties or bad_zips:
        # Never fall back to a nationwide load because a configured filter was malformed.
        raise ValueError(f"Invalid region filter tokens: counties={bad_counties} zips={bad_zips}")
    counties = tuple(sorted({c.zfill(5) for c in county_tokens}))
    zips = {z.split("-", 1)[0].zfill(5) for z in zip_tokens}
    labels: list[str] = []

    if counties:
        text = ""
        cached = cache_dir / "tab20_zcta520_county20_natl.txt" if cache_dir else None
        if cached and cached.exists():
            text = cached.read_text(encoding="utf-8-sig")
        else:
            with httpx.Client(timeout=timeout_s, follow_redirects=True) as client:
                resp = client.get(ZCTA_COUNTY_URL)
                resp.raise_for_status()
                text = resp.text
            if cached:
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_text(text, encoding="utf-8")
        county_zips, names = parse_county_zip5s(text, set(counties))
        missing = [c for c in counties if c not in names]
        if missing or not county_zips:
            raise ValueError(f"County FIPS {missing or list(counties)} not found in the Census ZCTA-county file")
        zips |= county_zips
        labels.extend(names[c] for c in counties)

    if zips and not labels:
        labels.append(f"{len(zips)} ZIP codes")
    scope = RegionScope(county_fips=counties, zip5s=frozenset(zips), label=", ".join(labels))
    if scope.active:
        logger.info("Region scope: %s (%d ZIP codes)", scope.label, len(scope.zip5s))
    return scope
