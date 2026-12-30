#!/usr/bin/env python3
"""CMS National Provider Directory (NPD) periodic diff ingest job entrypoint.

Run modes:
  Production (Google Cloud Run Job — requires ONLY CLOUDFLARE_ACCOUNT_ID & CLOUDFLARE_API_TOKEN):
    python3 -m ingest.main

  Static site, no database (SITE_MODE=static or --site-mode static):
    python3 -m ingest.main --site-mode static

  Local sample test (seeds local Wrangler D1 + generates web/public/data/plans.json):
    python3 -m ingest.main --sample --skip-pages-deploy --local-d1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ingest.config import IngestConfig
from ingest.diff_and_sync import (
    CloudflareD1Client,
    D1DailyLimitReached,
    apply_diff_to_d1,
    ensure_remote_d1_schema,
    fetch_local_d1_release_meta,
    fetch_remote_d1_release_meta,
    mark_pages_deployed_in_d1,
    resolve_or_create_d1_database,
)
from ingest.manifest import ReleaseManifest, fetch_cms_manifest, has_release_changed, validate_manifest
from ingest.pages_deploy import deploy_cloudflare_pages, deploy_static_pages
from ingest.pieces import build_piece_snapshot, piece_manifest_hash
from ingest.region import resolve_region_scope
from ingest.sample_data import generate_sample_release
from ingest.static_site import STATIC_FORMAT_VERSION, build_static_dist
from ingest.storage import auto_detect_state_store
from ingest.transform import run_transform

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("ingest.main")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="CMS NPD periodic diff ingest pipeline for Google Cloud Run Jobs."
    )
    parser.add_argument(
        "--sample",
        action="store_true",
        help="Generate and ingest a local FHIR US NDH sample release instead of downloading 2.9 GB from CMS.",
    )
    parser.add_argument(
        "--site-mode",
        choices=["d1", "static"],
        default=None,
        help="d1 = Cloudflare D1 + Pages Functions (default); static = publish the directory as static files with "
        "no database. Overrides SITE_MODE.",
    )
    parser.add_argument(
        "--skip-pages-deploy",
        action="store_true",
        help="Skip publishing the updated site to Cloudflare Pages.",
    )
    parser.add_argument(
        "--local-d1",
        action="store_true",
        help="Apply diffs directly to Wrangler's local D1 SQLite file instead of the Cloudflare D1 HTTP API.",
    )
    parser.add_argument(
        "--local-d1-sqlite",
        type=Path,
        default=None,
        help="Explicit path to a local SQLite database file (implies --local-d1).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Run ingest even if the CMS manifest release date & checksums match the last successful run.",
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


PENDING_LOAD_PATH = "state/pending_load.json"


def _scope_key(config: IngestConfig) -> str:
    return config.region_scope.scope_key() if config.region_scope.active else ""


# Which kind of site each Pages branch serves. Both modes deploy to the same project, so either one's own
# "already deployed" marker is only valid while its mode is still the live one.
PAGES_MODE_PATH = "state/pages_mode.json"


def _live_site_mode(config: IngestConfig, store: Any) -> str | None:
    """Mode last deployed to this Pages branch: "" if a deploy did not finish, None if never recorded."""
    mode = (store.read_json(PAGES_MODE_PATH) or {}).get(config.pages_branch)
    return None if mode is None else str(mode)


def _d1_site_is_live(config: IngestConfig, store: Any) -> bool:
    # Deployments made before the mode was recorded were all D1 sites
    return _live_site_mode(config, store) in (None, "d1")


def _deploy_and_record_mode(
    config: IngestConfig, store: Any, mode: str, deploy: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    """Run a Pages deploy, recording the mode only once it succeeds so an interrupted switch is redone."""
    if config.skip_pages_deploy:
        return deploy()
    modes = store.read_json(PAGES_MODE_PATH) or {}
    if modes.get(config.pages_branch) != mode:
        store.write_json(PAGES_MODE_PATH, {**modes, config.pages_branch: ""})
    summary = deploy()
    if not summary.get("skipped", False):
        store.write_json(PAGES_MODE_PATH, {**modes, config.pages_branch: mode})
    return summary


def _deploy_d1_site(config: IngestConfig, manifest: ReleaseManifest, store: Any) -> dict[str, Any]:
    return _deploy_and_record_mode(
        config, store, "d1", lambda: deploy_cloudflare_pages(config=config, manifest=manifest)
    )


def _run_pending_piece(pending: dict[str, Any], full_dir: Path, config: IngestConfig, store: Any) -> int:
    """Sync the next piece of a pieced full load; the last piece completes the release normally."""
    pieces = int(pending["pieces"])
    piece = min(int(pending["next_piece"]), pieces - 1)
    manifest = ReleaseManifest(release_date=pending["release_date"], manifest_hash=pending["manifest_hash"])
    final = piece == pieces - 1
    logger.info(
        "Full D1 load piece %d of %d for release %s (%s)%s",
        piece + 1,
        pieces,
        manifest.release_date,
        manifest.manifest_hash[:12],
        " (final: whole snapshot)" if final else "",
    )
    if final:
        sync_dir, sync_manifest = full_dir, manifest
    else:
        sync_dir = build_piece_snapshot(
            full_dir,
            config.work_dir / "piece_snapshot",
            piece,
            pieces,
            memory_limit=config.duckdb_memory_limit,
            temp_dir=config.work_dir / "duckdb_piece_tmp",
        )
        sync_manifest = ReleaseManifest(
            release_date=manifest.release_date,
            manifest_hash=piece_manifest_hash(manifest.manifest_hash, piece, pieces),
        )
    try:
        sync_summary = apply_diff_to_d1(
            new_snapshot_dir=sync_dir, prev_snapshot_dir=None, manifest=sync_manifest, config=config
        )
    except D1DailyLimitReached as exc:
        logger.warning(
            "Piece %d of %d paused at D1's daily write allowance (%s); the next run resumes it.",
            piece + 1,
            pieces,
            exc,
        )
        return 0

    if not final:
        pages_summary: dict[str, Any] = {"skipped": True, "reason": "already deployed for this load"}
        if not pending.get("pages_deployed") or not _d1_site_is_live(config, store):
            # Publish this release's plans.json / region view now; D1 fills in over the next runs.
            # Advance the piece only after this succeeds, so a failed deploy is retried next run.
            pages_summary = _deploy_d1_site(config, manifest, store)
        pending["pages_deployed"] = True
        pending["next_piece"] = piece + 1
        store.write_json(PENDING_LOAD_PATH, pending)
        logger.info(
            "Piece %d of %d synced; %d piece(s) left for the next run(s).\n%s",
            piece + 1,
            pieces,
            pieces - piece - 1,
            json.dumps({"d1_sync": sync_summary, "pages_deploy": pages_summary}, indent=2, default=str),
        )
        return 0

    d1_state = manifest.to_state_dict()
    d1_state["snapshot_prefix"] = pending["snapshot_prefix"]
    store.write_json("state/d1_manifest.json", d1_state)
    store.delete(PENDING_LOAD_PATH)
    pages_summary = _deploy_d1_site(config, manifest, store)
    if not pages_summary.get("skipped", False):
        mark_pages_deployed_in_d1(manifest=manifest, config=config)
    store.write_json("state/last_manifest.json", d1_state)
    logger.info(
        "Full D1 load complete (%d pieces) for release %s (%s).\n%s",
        pieces,
        manifest.release_date,
        manifest.manifest_hash[:12],
        json.dumps({"d1_sync": sync_summary, "pages_deploy": pages_summary}, indent=2, default=str),
    )
    return 0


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
        # A different scope is a different dataset: fold it into the hash so D1/Pages/snapshots re-sync.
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


def _run_static_pipeline(args: argparse.Namespace, config: IngestConfig, store: Any) -> int:
    """Publish the whole directory as static files; never reads or writes D1.

    state/static_site.json records the stored snapshot separately from the deployed release, so a failed
    build or deploy is retried from the snapshot instead of downloading and geocoding again.
    """
    logger.info("Site mode: static (no database).")
    manifest = _load_manifest(args, config)
    state = store.read_json(STATIC_STATE_PATH) or {}
    # The branch is part of the key, so a release previewed on another branch still deploys to production.
    release_key = f"{manifest.manifest_hash}|format={STATIC_FORMAT_VERSION}|branch={config.pages_branch}"
    if (
        not config.force
        and state.get("deployed_key") == release_key
        and _live_site_mode(config, store) == "static"
    ):
        logger.info(
            "Static site for CMS NPD release %s (%s) is already deployed; exiting with status 0.",
            manifest.release_date,
            manifest.manifest_hash[:12],
        )
        return 0

    prefix = f"static_snapshots/{manifest.manifest_hash}"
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
    pages_summary = _deploy_and_record_mode(
        config,
        store,
        "static",
        lambda: deploy_static_pages(config=config, manifest=manifest, dist_dir=dist_dir),
    )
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
    config.local_d1 = bool(args.local_d1 or args.local_d1_sqlite is not None)
    config.local_d1_sqlite_path = args.local_d1_sqlite
    config.force = bool(args.force)
    if args.site_mode is not None:
        config.site_mode = args.site_mode
    if config.site_mode not in ("d1", "static"):
        raise ValueError(f"SITE_MODE must be 'd1' or 'static', not {config.site_mode!r}")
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

    if config.site_mode == "static":
        return _run_static_pipeline(args, config, store)

    # 1. Auto-discover (or create) Cloudflare D1 database 'cmssearch' & bootstrap schema when remote
    d1_meta: dict[str, Any] | None = None
    if config.local_d1:
        d1_meta = fetch_local_d1_release_meta(config.local_d1_sqlite_path)
    else:
        config.cloudflare_d1_database_id = resolve_or_create_d1_database(
            account_id=config.cloudflare_account_id,
            api_token=config.cloudflare_api_token,
            database_name=config.cloudflare_d1_database_name,
            explicit_id=config.cloudflare_d1_database_id,
        )
        bootstrap_client = CloudflareD1Client(
            account_id=config.cloudflare_account_id,
            api_token=config.cloudflare_api_token,
            database_id=config.cloudflare_d1_database_id,
            requests_per_second=config.d1_requests_per_second,
        )
        try:
            ensure_remote_d1_schema(bootstrap_client)
            d1_meta = fetch_remote_d1_release_meta(bootstrap_client)
        finally:
            bootstrap_client.close()

    # 1b. A pieced full load still in progress takes priority over checking CMS for a new release.
    pending = store.read_json(PENDING_LOAD_PATH)
    if pending and pending.get("manifest_hash"):
        if config.force or pending.get("scope_key", "") != _scope_key(config):
            logger.warning("Discarding pending pieced load (--force or region scope changed).")
            store.delete(PENDING_LOAD_PATH)
        else:
            full_dir = config.work_dir / "new_snapshot"
            if full_dir.exists():
                shutil.rmtree(full_dir)
            files = store.download_directory(str(pending["snapshot_prefix"]), full_dir)
            if any(p.suffix == ".parquet" for p in files):
                store.download_file(f"{pending['snapshot_prefix']}/plans.json", config.plans_web_out)
                return _run_pending_piece(pending, full_dir, config, store)
            logger.warning("Pending load snapshot %s is missing; starting a new load.", pending["snapshot_prefix"])
            store.delete(PENDING_LOAD_PATH)

    # 2. Manifest discovery / sample generation (strictly validated before any transform or sync)
    manifest = _load_manifest(args, config)

    # 3. Distinguish D1 sync completion vs full pipeline (D1 + immutable snapshot + Pages deploy)
    d1_sync_interrupted = bool(d1_meta and d1_meta.get("sync_in_progress"))
    d1_already_synced = bool(
        d1_meta
        and not d1_sync_interrupted
        and d1_meta.get("release_date") == manifest.release_date
        and d1_meta.get("manifest_hash") == manifest.manifest_hash
    )
    pages_already_deployed = config.skip_pages_deploy or bool(
        d1_meta
        and d1_meta.get("pages_deployed_hash") == manifest.manifest_hash
        and _d1_site_is_live(config, store)
    )
    d1_snapshot_state = store.read_json("state/d1_manifest.json")
    snapshot_already_persisted = bool(
        d1_snapshot_state and d1_snapshot_state.get("manifest_hash") == manifest.manifest_hash
    )
    store_up_to_date = (not has_release_changed(manifest, store)) and snapshot_already_persisted

    if not config.force and d1_already_synced and pages_already_deployed and (store_up_to_date or not store.is_gcs):
        logger.info(
            "CMS NPD release %s (%s) already synced and deployed; exiting with status 0.",
            manifest.release_date,
            manifest.manifest_hash[:12],
        )
        return 0

    immutable_snapshot_prefix = f"snapshots/{manifest.manifest_hash}"
    plans_rel_path = f"{immutable_snapshot_prefix}/plans.json"

    # Fast path: D1 & immutable snapshot already succeeded, only Pages deploy needs to resume
    can_resume_pages_only = (
        not config.force
        and d1_already_synced
        and snapshot_already_persisted
        and not pages_already_deployed
        and store.download_file(plans_rel_path, config.plans_web_out)
    )

    transform_summary: dict[str, Any]
    sync_summary: dict[str, Any]
    d1_paused = False

    if can_resume_pages_only:
        logger.info(
            "Resuming Cloudflare Pages deployment only for release %s (%s) using stored plans.json.",
            manifest.release_date,
            manifest.manifest_hash[:12],
        )
        transform_summary = {"resumed_skip": True}
        sync_summary = {"resumed_skip": True, "release_date": manifest.release_date}
    else:
        # 4. Stream-decompress .ndjson.zst -> DuckDB -> geocode -> write new Parquet snapshot + plans.json
        #    (Run BEFORE downloading prev_snapshot so /tmp tmpfs never holds downloads + both snapshots at once.)
        new_snapshot_dir = config.work_dir / "new_snapshot"
        if new_snapshot_dir.exists():
            shutil.rmtree(new_snapshot_dir)
        transform_summary = run_transform(
            manifest=manifest,
            config=config,
            store=store,
            snapshot_dir=new_snapshot_dir,
        )

        # 5. Apply D1 diff unless D1 already completed cleanly for this exact manifest
        if d1_already_synced and not config.force:
            logger.info(
                "D1 already holds release %s (%s); skipping redundant D1 sync.",
                manifest.release_date,
                manifest.manifest_hash[:12],
            )
            sync_summary = {"resumed_skip": True, "release_date": manifest.release_date}
        else:
            # Download prior immutable Parquet snapshot ONLY if D1 had a clean prior sync (sync_in_progress == 0)
            # AND state/d1_manifest.json matches D1's manifest_hash (never fall back to last_manifest.json).
            prev_snapshot_dir = config.work_dir / "prev_snapshot"
            if prev_snapshot_dir.exists():
                shutil.rmtree(prev_snapshot_dir)

            prev_snapshot_hash = (
                str(d1_snapshot_state.get("manifest_hash") or "") if d1_snapshot_state else ""
            )
            prev_snapshot_prefix = (
                str(d1_snapshot_state.get("snapshot_prefix") or "") if d1_snapshot_state else ""
            )
            d1_hash = str(d1_meta.get("manifest_hash") or "") if d1_meta else ""

            has_prev_snapshot = False
            if d1_sync_interrupted:
                logger.warning(
                    "Previous D1 sync was interrupted (sync_in_progress=1); "
                    "invalidating prior snapshot trust and forcing full D1 reconciliation."
                )
            elif d1_hash and prev_snapshot_hash == d1_hash and prev_snapshot_prefix:
                prev_files = store.download_directory(prev_snapshot_prefix, prev_snapshot_dir)
                has_prev_snapshot = len(prev_files) > 0
                logger.info(
                    "Prior immutable snapshot loaded (%s, verified match with D1): %d files",
                    prev_snapshot_prefix,
                    len(prev_files),
                )
            elif d1_hash:
                logger.info(
                    "Prior snapshot hash (%s) does not match D1 manifest_hash (%s); "
                    "falling back to full D1 reconciliation.",
                    prev_snapshot_hash[:12] or "none",
                    d1_hash[:12],
                )
            else:
                logger.info("No existing D1 release_meta found; running initial load.")

            if not has_prev_snapshot and config.initial_load_pieces > 1:
                # Persist the snapshot (but not d1_manifest.json, which would vouch for D1) so the
                # remaining pieces resume from it without re-downloading or re-transforming CMS data.
                store.upload_directory(new_snapshot_dir, immutable_snapshot_prefix)
                if config.plans_web_out.exists():
                    store.upload_file(config.plans_web_out, plans_rel_path)
                pending_state = {
                    "release_date": manifest.release_date,
                    "manifest_hash": manifest.manifest_hash,
                    "snapshot_prefix": immutable_snapshot_prefix,
                    "scope_key": _scope_key(config),
                    "pieces": config.initial_load_pieces,
                    "next_piece": 0,
                }
                store.write_json(PENDING_LOAD_PATH, pending_state)
                return _run_pending_piece(pending_state, new_snapshot_dir, config, store)

            try:
                sync_summary = apply_diff_to_d1(
                    new_snapshot_dir=new_snapshot_dir,
                    prev_snapshot_dir=prev_snapshot_dir if has_prev_snapshot else None,
                    manifest=manifest,
                    config=config,
                )
            except D1DailyLimitReached as exc:
                # Not a failure: rows already written stay, sync_in_progress stays 1, and the next run
                # reconciles against D1 while skipping rows it already holds verbatim.
                d1_paused = True
                sync_summary = {"paused": str(exc)}
            if prev_snapshot_dir.exists():
                shutil.rmtree(prev_snapshot_dir)

        # 6. Persist immutable snapshot + plans.json + state/d1_manifest.json (even if resuming after snapshot upload failure)
        if d1_paused:
            pass  # D1 is incomplete for this manifest; persist nothing that would vouch for it.
        elif not snapshot_already_persisted or config.force or not d1_already_synced:
            store.upload_directory(new_snapshot_dir, immutable_snapshot_prefix)
            if config.plans_web_out.exists():
                store.upload_file(config.plans_web_out, plans_rel_path)
            d1_state = manifest.to_state_dict()
            d1_state["snapshot_prefix"] = immutable_snapshot_prefix
            store.write_json("state/d1_manifest.json", d1_state)

    # 7. Publish refreshed static SPA + Pages Functions (including updated plans.json) to Cloudflare Pages
    pages_summary = _deploy_d1_site(config, manifest, store)

    if d1_paused:
        # Pages now serves this region's plans.json/map center over the partially loaded D1.
        logger.warning(
            "D1 load for release %s (%s) is partial (daily write allowance reached). Pages deploy: %s. "
            "Run the job again after 00:00 UTC (or let the daily schedule do it) to continue; exiting 0 so "
            "Cloud Run does not retry into the same limit.",
            manifest.release_date,
            manifest.manifest_hash[:12],
            "skipped" if pages_summary.get("skipped", False) else "done",
        )
        return 0

    # 8. Mark Pages deployment completed in D1 only when Pages actually deployed
    if not pages_summary.get("skipped", False):
        mark_pages_deployed_in_d1(manifest=manifest, config=config)

    # 9. Record full end-to-end completion state after both D1 and Pages succeed
    final_state = manifest.to_state_dict()
    final_state["snapshot_prefix"] = immutable_snapshot_prefix
    store.write_json("state/last_manifest.json", final_state)

    report = {
        "release_date": manifest.release_date,
        "manifest_hash": manifest.manifest_hash,
        "transform": transform_summary,
        "d1_sync": sync_summary,
        "pages_deploy": pages_summary,
    }
    logger.info("Ingest run succeeded:\n%s", json.dumps(report, indent=2))
    return 0


def main() -> None:
    args = parse_args()
    try:
        sys.exit(run_pipeline(args))
    except D1DailyLimitReached as exc:
        # Hit outside the sync itself (schema bootstrap, release_meta read/write): nothing to retry today.
        logger.warning("Cloudflare D1 daily limit reached (%s); run again after 00:00 UTC.", exc)
        sys.exit(0)


if __name__ == "__main__":
    main()
