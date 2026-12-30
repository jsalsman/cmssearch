"""Publish the static site to Cloudflare Pages."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx

from ingest.config import IngestConfig
from ingest.manifest import ReleaseManifest

logger = logging.getLogger(__name__)


def ensure_pages_project(config: IngestConfig) -> None:
    """Create the Cloudflare Pages project if it does not exist."""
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
            # Always "main": the first deploy may be a preview (CLOUDFLARE_PAGES_BRANCH), which must stay one
            create_resp = client.post(base, headers=headers, json={"name": project, "production_branch": "main"})
            create_resp.raise_for_status()
            logger.info("Created Cloudflare Pages project '%s'.", project)
            return
        get_resp.raise_for_status()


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
    """Deploy a prebuilt static site.

    wrangler picks up a functions/ directory and wrangler.toml from its working directory, so it runs from an empty
    one: Pages Functions would count requests against the free plan's daily limit; static requests are unlimited.
    """
    if config.skip_pages_deploy:
        logger.info("Skipping Cloudflare Pages deployment (--skip-pages-deploy); static site is at %s", dist_dir)
        return {"skipped": True}
    _require_cloudflare_credentials(config)
    ensure_pages_project(config)
    logger.info(
        "Deploying static site to Cloudflare Pages project '%s' (branch=%s)...",
        config.cloudflare_pages_project_name,
        config.pages_branch,
    )
    cwd = config.work_dir / "static_deploy_cwd"
    shutil.rmtree(cwd, ignore_errors=True)
    cwd.mkdir(parents=True)
    return _run_wrangler_deploy(config, manifest, dist_dir.resolve(), cwd)
