#!/usr/bin/env python3
"""CMS National Provider Directory (NPD) ingest job entrypoint: publish the directory as a static site.

Run modes:
  Production (Google Cloud Run Job — requires ONLY CLOUDFLARE_ACCOUNT_ID & CLOUDFLARE_API_TOKEN):
    python3 -m ingest.main

  Local sample test (needs `npm run build:web` first; writes the site to ingest/.sample_work/static_dist):
    python3 -m ingest.main --sample --skip-pages-deploy
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import shutil
import sys
from typing import Any

from ingest.config import IngestConfig
from ingest.manifest import ReleaseManifest, fetch_cms_manifest, validate_manifest
from ingest.pages_deploy import deploy_static_pages
from ingest.region import resolve_region_scope
from ingest.sample_data import generate_sample_release
from ingest.static_site import SNAPSHOT_VERSION, STATIC_FORMAT_VERSION, build_static_dist
from ingest.storage import auto_detect_state_store
from ingest.transform import run_transform

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("ingest.main")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="CMS NPD ingest and static site pipeline for Google Cloud Run Jobs."
    )
    parser.add_argument(
        "--sample",
        action="store_true",
        help="Generate and ingest a local FHIR US NDH sample release instead of downloading 2.9 GB from CMS.",
    )
    parser.add_argument(
        "--skip-pages-deploy",
        action="store_true",
        help="Skip publishing the updated site to Cloudflare Pages.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rebuild from the CMS files and redeploy even if this release is already published.",
    )
    parser.add_argument(
        "--county-fips",
        default=None,
        help="Limit the ingest to these county FIPS codes, comma-separated (e.g. 06085 = Santa Clara County, CA). "
        "Overrides INGEST_COUNTY_FIPS; pass an empty string for nationwide.",
    )
    parser.add_argument(
        "--zip5",
        default=None,
        help="Limit the ingest to these 5-digit ZIP codes, comma-separated. Overrides INGEST_ZIP5_FILTER.",
    )
    parser.add_argument(
        "--release-date",
        type=str,
        default="2026-12-02",
        help="Release date label used in --sample mode (default: 2026-12-02).",
    )
    return parser.parse_args(argv)


STATIC_STATE_PATH = "state/static_site.json"


def _load_manifest(args: argparse.Namespace, config: IngestConfig) -> ReleaseManifest:
    """Discover (or generate, in sample mode) and validate the release; fold any region scope into its hash."""
    if config.sample_mode:
        sample_dir = config.work_dir / "sample_ndjson"
        logger.info("Running in --sample mode (release_date=%s)...", args.release_date)
        manifest = generate_sample_release(sample_dir, release_date=args.release_date)
    else:
        logger.info("Checking CMS NPD manifest at %s...", config.cms_manifest_url or config.cms_downloads_url)
        manifest = fetch_cms_manifest(
            downloads_url=config.cms_downloads_url,
            manifest_url=config.cms_manifest_url,
        )
    validate_manifest(manifest)
    if config.region_scope.active:
        # A different scope is a different dataset: fold it into the hash so it is rebuilt and redeployed.
        manifest.manifest_hash = hashlib.sha256(
            f"{manifest.manifest_hash}|{config.region_scope.scope_key()}".encode("utf-8")
        ).hexdigest()

    logger.info(
        "Manifest release_date=%s hash=%s resources=%d",
        manifest.release_date,
        manifest.manifest_hash[:12],
        len(manifest.files),
    )
    return manifest


def _publish_site(args: argparse.Namespace, config: IngestConfig, store: Any) -> int:
    """Build the directory as static files and deploy it, unless this release is already live.

    state/static_site.json records the stored snapshot separately from the deployed release, so a failed
    build or deploy is retried from the snapshot instead of downloading and geocoding again.
    """
    manifest = _load_manifest(args, config)
    state = store.read_json(STATIC_STATE_PATH) or {}
    # The branch is part of the key, so a release previewed on another branch still deploys to production.
    snapshot_key = f"{manifest.manifest_hash}-v{SNAPSHOT_VERSION}"
    release_key = f"{snapshot_key}|format={STATIC_FORMAT_VERSION}|branch={config.pages_branch}"
    if not config.force and state.get("deployed_key") == release_key:
        logger.info(
            "Static site for CMS NPD release %s (%s) is already deployed; exiting with status 0.",
            manifest.release_date,
            manifest.manifest_hash[:12],
        )
        return 0

    prefix = f"static_snapshots/{snapshot_key}"
    old_prefix = str(state.get("snapshot_prefix") or "")
    snapshot_dir = config.work_dir / "new_snapshot"
    shutil.rmtree(snapshot_dir, ignore_errors=True)
    transform_summary: dict[str, Any] = {"resumed_skip": True}
    resumed = False
    if not config.force and old_prefix == prefix:
        files = store.download_directory(prefix, snapshot_dir)
        resumed = any(p.suffix == ".parquet" for p in files) and store.download_file(
            f"{prefix}/plans.json", config.plans_web_out
        )
    if resumed:
        logger.info("Rebuilding the static site from stored snapshot %s.", prefix)
    else:
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        transform_summary = run_transform(manifest=manifest, config=config, store=store, snapshot_dir=snapshot_dir)
        store.upload_directory(snapshot_dir, prefix)
        store.upload_file(config.plans_web_out, f"{prefix}/plans.json")
        state["snapshot_prefix"] = prefix
        store.write_json(STATIC_STATE_PATH, state)
        if old_prefix.startswith("static_snapshots/") and old_prefix != prefix:
            store.delete_directory(old_prefix)

    dist_dir = config.work_dir / "static_dist"
    build_summary = build_static_dist(
        config.web_dist_dir,
        config.plans_web_out,
        dist_dir,
        snapshot_dir=snapshot_dir,
        release_date=manifest.release_date,
        manifest_hash=manifest.manifest_hash,
        memory_limit=config.duckdb_memory_limit,
        threads=config.duckdb_threads,
        temp_dir=config.work_dir / "duckdb_static_tmp",
    )
    pages_summary = deploy_static_pages(config=config, manifest=manifest, dist_dir=dist_dir)
    if not pages_summary.get("skipped", False):
        state["deployed_key"] = release_key
        state["release_date"] = manifest.release_date
        store.write_json(STATIC_STATE_PATH, state)
    logger.info(
        "Static site run succeeded:\n%s",
        json.dumps(
            {
                "release_date": manifest.release_date,
                "manifest_hash": manifest.manifest_hash,
                "transform": transform_summary,
                "static_site": build_summary,
                "pages_deploy": pages_summary,
            },
            indent=2,
        ),
    )
    return 0


def run_pipeline(args: argparse.Namespace) -> int:
    config = IngestConfig.from_env()
    config.sample_mode = bool(args.sample)
    config.skip_pages_deploy = bool(args.skip_pages_deploy)
    config.force = bool(args.force)
    if args.county_fips is not None:
        config.region_county_fips = args.county_fips.strip()
    if args.zip5 is not None:
        config.region_zip5 = args.zip5.strip()
    config.region_scope = resolve_region_scope(
        config.region_county_fips, config.region_zip5, cache_dir=config.work_dir / "region"
    )

    store = auto_detect_state_store(
        gcs_bucket="" if config.sample_mode else config.gcs_bucket,
        gcs_prefix=config.gcs_prefix,
        local_dir=config.local_state_dir,
        enable_gcp_autodiscovery=not config.sample_mode,
    )

    return _publish_site(args, config, store)


def main() -> None:
    sys.exit(run_pipeline(parse_args()))


if __name__ == "__main__":
    main()
