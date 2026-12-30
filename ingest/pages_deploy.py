"""Publish refreshed static SPA + Pages Functions (including plans.json & release_meta.json) to Cloudflare Pages."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import httpx

from ingest.config import IngestConfig, REPO_ROOT
from ingest.manifest import ReleaseManifest

logger = logging.getLogger(__name__)


def ensure_pages_project_and_d1_binding(config: IngestConfig) -> None:
    """Create the Cloudflare Pages project if it does not exist and bind DB -> cmssearch D1."""
    base = (
        f"https://api.cloudflare.com/client/v4/accounts/"
        f"{config.cloudflare_account_id}/pages/projects"
    )
    headers = {
        "Authorization": f"Bearer {config.cloudflare_api_token}",
        "Content-Type": "application/json",
    }
    project = config.cloudflare_pages_project_name

    with httpx.Client(timeout=30.0) as client:
        get_resp = client.get(f"{base}/{project}", headers=headers)
        if get_resp.status_code == 404:
            logger.info("Cloudflare Pages project '%s' not found; creating it...", project)
            create_payload: dict[str, Any] = {
                "name": project,
                "production_branch": config.pages_branch,
            }
            if config.cloudflare_d1_database_id:
                d1_cfg = {"DB": {"id": config.cloudflare_d1_database_id}}
                create_payload["deployment_configs"] = {
                    "production": {"d1_databases": d1_cfg},
                    "preview": {"d1_databases": d1_cfg},
                }
            create_resp = client.post(base, headers=headers, json=create_payload)
            create_resp.raise_for_status()
            logger.info("Created Cloudflare Pages project '%s'.", project)
            return

        get_resp.raise_for_status()
        if config.cloudflare_d1_database_id:
            d1_cfg = {"DB": {"id": config.cloudflare_d1_database_id}}
            patch_resp = client.patch(
                f"{base}/{project}",
                headers=headers,
                json={
                    "deployment_configs": {
                        "production": {"d1_databases": d1_cfg},
                        "preview": {"d1_databases": d1_cfg},
                    }
                },
            )
            if not patch_resp.is_success:
                raise RuntimeError(
                    f"Failed to configure D1 binding DB -> {config.cloudflare_d1_database_id} "
                    f"on Cloudflare Pages project '{project}' (HTTP {patch_resp.status_code}): "
                    f"{patch_resp.text[:400]}"
                )
            logger.info(
                "Ensured Cloudflare Pages project '%s' D1 binding DB -> %s",
                project,
                config.cloudflare_d1_database_id,
            )


@contextmanager
def _temporary_wrangler_toml(config: IngestConfig) -> Iterator[None]:
    """Temporarily populate wrangler.toml with resolved project/DB values during deploy, restoring afterwards."""
    wrangler_path = REPO_ROOT / "wrangler.toml"
    if not wrangler_path.exists() or not config.cloudflare_d1_database_id:
        yield
        return

    original = wrangler_path.read_text(encoding="utf-8")
    updated = re.sub(
        r'^name\s*=\s*"[^"]*"',
        f'name = "{config.cloudflare_pages_project_name}"',
        original,
        count=1,
        flags=re.MULTILINE,
    )
    updated = re.sub(
        r'database_name\s*=\s*"[^"]*"',
        f'database_name = "{config.cloudflare_d1_database_name}"',
        updated,
        count=1,
    )
    updated = re.sub(
        r'database_id\s*=\s*"[^"]*"',
        f'database_id = "{config.cloudflare_d1_database_id}"',
        updated,
        count=1,
    )
    try:
        if updated != original:
            wrangler_path.write_text(updated, encoding="utf-8")
        yield
    finally:
        if updated != original:
            wrangler_path.write_text(original, encoding="utf-8")


def prepare_pages_bundle(config: IngestConfig, manifest: ReleaseManifest) -> Path:
    """Ensure built SPA output directory contains the newly generated plans.json and release_meta.json."""
    dist_dir = config.web_dist_dir
    if not dist_dir.exists():
        raise FileNotFoundError(
            f"Built SPA directory not found at {dist_dir}. "
            "Build the frontend (`npm run build:web`) before deploying to Cloudflare Pages."
        )

    data_dir = dist_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    if config.plans_web_out.exists():
        shutil.copy2(config.plans_web_out, data_dir / "plans.json")

    meta_payload = {
        "release_date": manifest.release_date,
        "manifest_hash": manifest.manifest_hash,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (data_dir / "release_meta.json").write_text(
        json.dumps(meta_payload, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    return dist_dir


def _run_wrangler_deploy(config: IngestConfig, manifest: ReleaseManifest, dist_dir: Path, cwd: Path) -> dict[str, Any]:
    wrangler_bin = shutil.which("wrangler") or shutil.which("npx")
    if not wrangler_bin:
        raise RuntimeError("Neither `wrangler` nor `npx` found in PATH for Cloudflare Pages deploy.")

    cmd = (
        [wrangler_bin]
        if wrangler_bin.endswith("wrangler")
        else [wrangler_bin, "wrangler"]
    ) + [
        "pages",
        "deploy",
        str(dist_dir),
        f"--project-name={config.cloudflare_pages_project_name}",
        f"--branch={config.pages_branch}",
        f"--commit-message=CMS NPD release {manifest.release_date}",
    ]

    env = os.environ.copy()
    env["CLOUDFLARE_ACCOUNT_ID"] = config.cloudflare_account_id
    env["CLOUDFLARE_API_TOKEN"] = config.cloudflare_api_token
    result = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, check=False)

    if result.returncode != 0:
        raise RuntimeError(
            f"wrangler pages deploy failed (exit {result.returncode}):\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )

    logger.info("Cloudflare Pages deployment succeeded:\n%s", result.stdout.strip())
    return {
        "skipped": False,
        "project": config.cloudflare_pages_project_name,
        "branch": config.pages_branch,
        "stdout": result.stdout.strip(),
    }


def _require_cloudflare_credentials(config: IngestConfig) -> None:
    if not (config.cloudflare_account_id and config.cloudflare_api_token):
        raise ValueError(
            "CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN are required to deploy to Cloudflare Pages "
            "(or pass --skip-pages-deploy)."
        )


def deploy_static_pages(config: IngestConfig, manifest: ReleaseManifest, dist_dir: Path) -> dict[str, Any]:
    """Deploy a prebuilt static site WITHOUT Pages Functions or a D1 binding.

    wrangler picks up functions/ and wrangler.toml from its working directory, so it runs from an empty one.
    functions/_middleware.ts would otherwise run on every request, static files included, and count each one
    against the Workers Free limit of 100,000 requests/day; pure static requests are free and unlimited.
    """
    if config.skip_pages_deploy:
        logger.info("Skipping Cloudflare Pages deployment (--skip-pages-deploy); static site is at %s", dist_dir)
        return {"skipped": True}
    _require_cloudflare_credentials(config)
    ensure_pages_project_and_d1_binding(config)
    logger.info(
        "Deploying static site (no Functions, no database) to Cloudflare Pages project '%s' (branch=%s)...",
        config.cloudflare_pages_project_name,
        config.pages_branch,
    )
    cwd = config.work_dir / "static_deploy_cwd"
    shutil.rmtree(cwd, ignore_errors=True)
    cwd.mkdir(parents=True)
    return _run_wrangler_deploy(config, manifest, dist_dir.resolve(), cwd)


def deploy_cloudflare_pages(config: IngestConfig, manifest: ReleaseManifest) -> dict[str, Any]:
    """Deploy the updated static site + Pages Functions to Cloudflare Pages using wrangler pages deploy.

    Requires only CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN (project defaults to 'cmssearch').
    """
    if config.skip_pages_deploy:
        logger.info("Skipping Cloudflare Pages deployment (--skip-pages-deploy).")
        return {"skipped": True}

    _require_cloudflare_credentials(config)
    ensure_pages_project_and_d1_binding(config)
    dist_dir = prepare_pages_bundle(config, manifest)

    logger.info(
        "Deploying refreshed static bundle + Pages Functions to Cloudflare Pages project '%s' (branch=%s)...",
        config.cloudflare_pages_project_name,
        config.pages_branch,
    )
    with _temporary_wrangler_toml(config):
        return _run_wrangler_deploy(config, manifest, dist_dir, REPO_ROOT)
