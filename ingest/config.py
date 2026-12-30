"""Configuration and environment helpers for the CMS NPD ingest pipeline."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ingest.region import RegionScope

REPO_ROOT = Path(__file__).resolve().parent.parent


def stable_int_id(namespace: str, raw_id: str) -> int:
    """Derive a deterministic positive 53-bit integer ID safe for SQLite R*Tree and JS Number."""
    digest = hashlib.sha256(f"{namespace}:{raw_id}".encode("utf-8")).digest()
    # 52 bits -> range [1, 2^52], strictly positive and well below JS MAX_SAFE_INTEGER (2^53 - 1)
    val = int.from_bytes(digest[:7], "big") & ((1 << 52) - 1)
    return val if val > 0 else 1


@dataclass
class IngestConfig:
    # Cloudflare credentials (only CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN are required)
    cloudflare_account_id: str = ""
    cloudflare_api_token: str = ""
    cloudflare_d1_database_id: str = ""
    cloudflare_d1_database_name: str = "cmssearch"
    cloudflare_pages_project_name: str = "cmssearch"

    # CMS NPD source
    cms_downloads_url: str = "https://directory.cms.gov/downloads"
    cms_manifest_url: str = ""

    # GCS / local state storage
    gcs_bucket: str = ""
    gcs_prefix: str = "cmssearch-npd"
    local_state_dir: Path = REPO_ROOT / "ingest" / ".local_state"
    work_dir: Path = REPO_ROOT / "ingest" / ".sample_work"

    # Reference & output paths
    specialty_lookup_path: Path = REPO_ROOT / "ingest" / "data" / "specialty_lookup.json"
    zcta_path: Path = REPO_ROOT / "web" / "public" / "data" / "zcta.json"
    plans_web_out: Path = REPO_ROOT / "web" / "public" / "data" / "plans.json"
    web_dist_dir: Path = REPO_ROOT / "web" / "dist"

    # DuckDB resource bounds (tuned for 16 GiB Cloud Run Job where /tmp is tmpfs)
    duckdb_memory_limit: str = "6GB"
    duckdb_threads: int = 4

    # Batching & geocoding (<= 3.5 req/s respects Cloudflare's 1,200 req / 5 min account cap)
    d1_batch_size: int = 200
    d1_max_statement_bytes: int = 45_000
    d1_requests_per_second: float = 3.5
    # Stop a remote D1 sync cleanly (exit 0, resumable) once D1 reports this many rows written in the
    # run; 0 = unlimited. Set ~90000 on Workers Free (100k rows written/day, index entries included).
    d1_rows_written_budget: int = 0
    # Split a full load (no trusted prior snapshot) into this many cumulative pieces, one per run;
    # later runs finish pending pieces before any normal update. 1 = load everything in one run.
    initial_load_pieces: int = 1
    census_geocoder_enabled: bool = True
    census_batch_size: int = 1000

    # Optional geographic scope (empty = nationwide). County FIPS codes and/or explicit 5-digit ZIPs.
    region_county_fips: str = ""
    region_zip5: str = ""
    # Resolved at runtime by ingest.region.resolve_region_scope(); None or inactive = nationwide.
    region_scope: "RegionScope | None" = None

    # "d1" = Cloudflare D1 + Pages Functions; "static" = whole directory as static files, no database.
    site_mode: str = "d1"

    # Runtime flags
    sample_mode: bool = False
    skip_pages_deploy: bool = False
    local_d1: bool = False
    local_d1_sqlite_path: Path | None = None
    force: bool = False
    pages_branch: str = "main"

    @classmethod
    def from_env(cls) -> "IngestConfig":
        return cls(
            cloudflare_account_id=os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip(),
            cloudflare_api_token=os.environ.get("CLOUDFLARE_API_TOKEN", "").strip(),
            cloudflare_d1_database_id=os.environ.get("CLOUDFLARE_D1_DATABASE_ID", "").strip(),
            cloudflare_d1_database_name=os.environ.get("CLOUDFLARE_D1_DATABASE_NAME", "cmssearch").strip(),
            cloudflare_pages_project_name=os.environ.get("CLOUDFLARE_PAGES_PROJECT_NAME", "cmssearch").strip(),
            cms_downloads_url=os.environ.get(
                "CMS_NPD_DOWNLOADS_URL", "https://directory.cms.gov/downloads"
            ).strip(),
            cms_manifest_url=os.environ.get("CMS_NPD_MANIFEST_URL", "").strip(),
            gcs_bucket=os.environ.get("GCS_BUCKET", "").strip(),
            gcs_prefix=os.environ.get("GCS_PREFIX", "cmssearch-npd").strip().strip("/"),
            local_state_dir=Path(
                os.environ.get("LOCAL_STATE_DIR", str(REPO_ROOT / "ingest" / ".local_state"))
            ),
            work_dir=Path(
                os.environ.get("INGEST_WORK_DIR", str(REPO_ROOT / "ingest" / ".sample_work"))
            ),
            duckdb_memory_limit=os.environ.get("DUCKDB_MEMORY_LIMIT", "6GB").strip(),
            duckdb_threads=int(os.environ.get("DUCKDB_THREADS", "4")),
            d1_batch_size=int(os.environ.get("D1_BATCH_SIZE", "200")),
            d1_max_statement_bytes=int(os.environ.get("D1_MAX_STATEMENT_BYTES", "45000")),
            d1_requests_per_second=float(os.environ.get("D1_REQUESTS_PER_SECOND", "3.5")),
            d1_rows_written_budget=int(os.environ.get("D1_ROWS_WRITTEN_BUDGET", "0") or 0),
            initial_load_pieces=max(1, int(os.environ.get("INGEST_INITIAL_LOAD_PIECES", "1") or 1)),
            census_geocoder_enabled=os.environ.get("CENSUS_GEOCODER_ENABLED", "true").lower()
            not in ("0", "false", "no"),
            pages_branch=os.environ.get("CLOUDFLARE_PAGES_BRANCH", "main").strip(),
            region_county_fips=os.environ.get("INGEST_COUNTY_FIPS", "").strip(),
            region_zip5=os.environ.get("INGEST_ZIP5_FILTER", "").strip(),
            site_mode=os.environ.get("SITE_MODE", "").strip().lower() or "d1",
        )
