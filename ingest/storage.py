"""Unified state/snapshot/cache storage backend supporting Google Cloud Storage and local disk."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any


class StateStore:
    """Stores manifest state, geocode cache, and Parquet snapshots in GCS or local filesystem."""

    def __init__(self, gcs_bucket: str = "", gcs_prefix: str = "cmssearch-npd", local_dir: Path | None = None) -> None:
        self.gcs_bucket = gcs_bucket.removeprefix("gs://").strip("/")
        self.gcs_prefix = gcs_prefix.strip("/")
        self.local_dir = local_dir or Path(".local_state")
        self._gcs_client = None
        if not self.gcs_bucket:
            self.local_dir.mkdir(parents=True, exist_ok=True)

    @property
    def is_gcs(self) -> bool:
        return bool(self.gcs_bucket)

    def _bucket(self):  # type: ignore[no-untyped-def]
        if self._gcs_client is None:
            from google.cloud import storage

            self._gcs_client = storage.Client()
        return self._gcs_client.bucket(self.gcs_bucket)

    def _blob_name(self, rel_path: str) -> str:
        rel = rel_path.lstrip("/")
        return f"{self.gcs_prefix}/{rel}" if self.gcs_prefix else rel

    def exists(self, rel_path: str) -> bool:
        if self.is_gcs:
            return bool(self._bucket().blob(self._blob_name(rel_path)).exists())
        return (self.local_dir / rel_path).exists()

    def read_json(self, rel_path: str) -> dict[str, Any] | None:
        if not self.exists(rel_path):
            return None
        if self.is_gcs:
            raw = self._bucket().blob(self._blob_name(rel_path)).download_as_text(encoding="utf-8")
            return json.loads(raw)
        return json.loads((self.local_dir / rel_path).read_text(encoding="utf-8"))

    def write_json(self, rel_path: str, payload: dict[str, Any]) -> None:
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        if self.is_gcs:
            self._bucket().blob(self._blob_name(rel_path)).upload_from_string(
                text, content_type="application/json"
            )
            return
        target = self.local_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def delete(self, rel_path: str) -> None:
        if self.is_gcs:
            blob = self._bucket().blob(self._blob_name(rel_path))
            if blob.exists():
                blob.delete()
            return
        (self.local_dir / rel_path).unlink(missing_ok=True)

    def delete_directory(self, rel_prefix: str) -> None:
        if not rel_prefix.strip("/"):
            raise ValueError("Refusing to delete the whole state store")
        if self.is_gcs:
            for blob in self._bucket().list_blobs(prefix=self._blob_name(rel_prefix).rstrip("/") + "/"):
                blob.delete()
            return
        shutil.rmtree(self.local_dir / rel_prefix, ignore_errors=True)

    def download_file(self, rel_path: str, dest_path: Path) -> bool:
        if not self.exists(rel_path):
            return False
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if self.is_gcs:
            self._bucket().blob(self._blob_name(rel_path)).download_to_filename(str(dest_path))
        else:
            shutil.copy2(self.local_dir / rel_path, dest_path)
        return True

    def upload_file(self, src_path: Path, rel_path: str) -> None:
        if self.is_gcs:
            self._bucket().blob(self._blob_name(rel_path)).upload_from_filename(str(src_path))
            return
        target = self.local_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, target)

    def download_directory(self, rel_prefix: str, dest_dir: Path) -> list[Path]:
        dest_dir.mkdir(parents=True, exist_ok=True)
        downloaded: list[Path] = []
        if self.is_gcs:
            prefix = self._blob_name(rel_prefix).rstrip("/") + "/"
            for blob in self._bucket().list_blobs(prefix=prefix):
                name = blob.name[len(prefix) :]
                if not name or name.endswith("/"):
                    continue
                target = dest_dir / name
                target.parent.mkdir(parents=True, exist_ok=True)
                blob.download_to_filename(str(target))
                downloaded.append(target)
            return downloaded

        src_dir = self.local_dir / rel_prefix
        if not src_dir.exists():
            return downloaded
        for src_file in sorted(src_dir.rglob("*")):
            if src_file.is_file():
                rel = src_file.relative_to(src_dir)
                target = dest_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, target)
                downloaded.append(target)
        return downloaded

    def upload_directory(self, src_dir: Path, rel_prefix: str) -> int:
        count = 0
        for src_file in sorted(src_dir.rglob("*")):
            if src_file.is_file():
                rel = src_file.relative_to(src_dir).as_posix()
                self.upload_file(src_file, f"{rel_prefix.rstrip('/')}/{rel}")
                count += 1
        return count


def auto_detect_state_store(
    gcs_bucket: str = "",
    gcs_prefix: str = "cmssearch-npd",
    local_dir: Path | None = None,
    enable_gcp_autodiscovery: bool = True,
) -> StateStore:
    """Create a StateStore using explicit GCS_BUCKET, auto-provisioned GCP project bucket, or local disk.

    When running on Google Cloud Run Jobs with only Cloudflare secrets configured (no GCS_BUCKET env var),
    attempts to use or create `<gcp_project_id>-cmssearch-state` if the service account has GCS permissions,
    and otherwise gracefully falls back to local ephemeral storage (while D1 `release_meta` still prevents
    duplicate ingest runs).
    """
    import logging
    import os

    logger = logging.getLogger(__name__)
    if gcs_bucket.strip():
        return StateStore(gcs_bucket=gcs_bucket, gcs_prefix=gcs_prefix, local_dir=local_dir)

    on_gcp = bool(os.environ.get("CLOUD_RUN_JOB") or os.environ.get("K_SERVICE"))
    if enable_gcp_autodiscovery and on_gcp:
        try:
            import google.auth
            from google.cloud import storage

            _creds, project_id = google.auth.default()
            if project_id:
                candidate = f"{project_id}-cmssearch-state".lower().replace("_", "-")
                client = storage.Client(project=project_id)
                bucket = client.bucket(candidate)
                if not bucket.exists():
                    logger.info("Creating default GCS state bucket gs://%s...", candidate)
                    bucket = client.create_bucket(candidate, location="US")
                logger.info("Using auto-discovered GCS state bucket gs://%s", candidate)
                return StateStore(gcs_bucket=candidate, gcs_prefix=gcs_prefix, local_dir=local_dir)
        except Exception as exc:
            logger.info(
                "No GCS_BUCKET set and default GCS bucket unavailable (%s); "
                "using ephemeral local state with D1 release_meta check.",
                exc,
            )

    return StateStore(gcs_bucket="", gcs_prefix=gcs_prefix, local_dir=local_dir)

