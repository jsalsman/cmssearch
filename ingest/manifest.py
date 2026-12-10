"""CMS National Provider Directory (NPD) manifest discovery, checksum verification, and diff check."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

from ingest.storage import StateStore

REQUIRED_RESOURCES = [
    "01-Organization",
    "02-Location",
    "04-HealthcareService",
    "05-InsurancePlan",
    "06-Practitioner",
    "07-PractitionerRole",
    "08-OrganizationAffiliation",
]


@dataclass
class ReleaseFile:
    name: str
    url: str
    checksum: str = ""
    size_bytes: int = 0
    local_path: Path | None = None


@dataclass
class ReleaseManifest:
    release_date: str
    manifest_hash: str
    files: dict[str, ReleaseFile] = field(default_factory=dict)
    raw_manifest: dict[str, Any] = field(default_factory=dict)

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "release_date": self.release_date,
            "manifest_hash": self.manifest_hash,
            "files": {
                k: {
                    "name": f.name,
                    "url": f.url,
                    "checksum": f.checksum,
                    "size_bytes": f.size_bytes,
                }
                for k, f in sorted(self.files.items())
            },
        }


def _canonical_resource_key(filename: str) -> str | None:
    lower = filename.lower()
    for prefix in REQUIRED_RESOURCES:
        if prefix.lower() in lower:
            return prefix
        resource_name = prefix.split("-", 1)[1].lower()
        if re.search(rf"(^|[^a-z]){re.escape(resource_name)}([^a-z]|$)", lower):
            return prefix
    return None


def compute_manifest_hash(release_date: str, files: dict[str, ReleaseFile]) -> str:
    payload = {
        "release_date": release_date,
        "files": {
            k: {"name": f.name, "checksum": f.checksum, "size_bytes": f.size_bytes, "url": f.url}
            for k, f in sorted(files.items())
        },
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_manifest_json(data: dict[str, Any], base_url: str) -> ReleaseManifest:
    """Parse CMS NPD manifest JSON across common schema shapes."""
    release_date = str(
        data.get("release_date")
        or data.get("releaseDate")
        or data.get("release")
        or data.get("published_at")
        or data.get("date")
        or ""
    ).strip()

    raw_entries: list[dict[str, Any]] = []
    for candidate_key in ("files", "resources", "artifacts", "output"):
        val = data.get(candidate_key)
        if isinstance(val, list):
            raw_entries = [x for x in val if isinstance(x, dict)]
            break
        if isinstance(val, dict):
            raw_entries = [{"name": k, **(v if isinstance(v, dict) else {"url": v})} for k, v in val.items()]
            break

    files: dict[str, ReleaseFile] = {}
    for entry in raw_entries:
        name = str(entry.get("filename") or entry.get("name") or entry.get("file") or entry.get("type") or "")
        url = str(entry.get("url") or entry.get("download_url") or entry.get("href") or "")
        if not name and url:
            name = url.rsplit("/", 1)[-1]
        key = _canonical_resource_key(name or url)
        if not key:
            continue
        resolved_url = urljoin(base_url, url) if url else ""
        checksum = str(
            entry.get("sha256")
            or entry.get("checksum")
            or entry.get("etag")
            or entry.get("md5")
            or ""
        ).strip()
        size_bytes = int(entry.get("compressed_size") or entry.get("size_bytes") or entry.get("size") or 0)
        files[key] = ReleaseFile(
            name=name or f"{key}.ndjson.zst",
            url=resolved_url,
            checksum=checksum,
            size_bytes=size_bytes,
        )

    if not release_date:
        release_date = "unknown"
    manifest_hash = compute_manifest_hash(release_date, files)
    return ReleaseManifest(
        release_date=release_date,
        manifest_hash=manifest_hash,
        files=files,
        raw_manifest=data,
    )


def _discover_manifest_url_from_html(html: str, page_url: str) -> str | None:
    patterns = [
        r'href=["\']([^"\']*manifest[^"\']*\.json[^"\']*)["\']',
        r'["\'](https?://[^"\']*manifest[^"\']*\.json[^"\']*)["\']',
        r'href=["\']([^"\']*\.json)["\']',
    ]
    for pattern in patterns:
        match = re.search(pattern, html, re.IGNORECASE)
        if match:
            return urljoin(page_url, match.group(1))
    return None


def validate_manifest(manifest: ReleaseManifest) -> None:
    """Reject incomplete manifests missing required CMS NPD resource files or download locations."""
    missing = [key for key in REQUIRED_RESOURCES if key not in manifest.files]
    if missing:
        raise ValueError(
            f"Incomplete CMS NPD manifest (release_date={manifest.release_date!r}): "
            f"missing required resources: {', '.join(missing)}"
        )
    unusable = [
        key
        for key in REQUIRED_RESOURCES
        if not manifest.files[key].url and not (manifest.files[key].local_path and manifest.files[key].local_path.exists())
    ]
    if unusable:
        raise ValueError(
            f"Incomplete CMS NPD manifest (release_date={manifest.release_date!r}): "
            f"missing download URL/path for: {', '.join(unusable)}"
        )


def fetch_cms_manifest(downloads_url: str, manifest_url: str = "") -> ReleaseManifest:
    """Fetch the CMS NPD manifest JSON from explicit manifest_url or by discovering it from downloads_url."""
    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        target_url = manifest_url or downloads_url
        resp = client.get(target_url, headers={"Accept": "application/json, text/html"})
        resp.raise_for_status()

        content_type = resp.headers.get("content-type", "").lower()
        if "json" in content_type or resp.text.lstrip().startswith("{"):
            manifest = parse_manifest_json(resp.json(), str(resp.url))
            validate_manifest(manifest)
            return manifest

        discovered = _discover_manifest_url_from_html(resp.text, str(resp.url))
        if discovered:
            m_resp = client.get(discovered, headers={"Accept": "application/json"})
            m_resp.raise_for_status()
            manifest = parse_manifest_json(m_resp.json(), str(m_resp.url))
            validate_manifest(manifest)
            return manifest

        # Fallback: scrape direct .ndjson.zst links from downloads HTML page
        links = re.findall(r'href=["\']([^"\']*\.ndjson\.zst[^"\']*)["\']', resp.text, re.IGNORECASE)
        date_match = re.search(r"Release date[^0-9]*(\d{2}/\d{2}/\d{2,4}|\d{4}-\d{2}-\d{2})", resp.text, re.IGNORECASE)
        release_date = date_match.group(1) if date_match else "unknown"
        entries = [{"name": link.rsplit("/", 1)[-1], "url": urljoin(str(resp.url), link)} for link in links]
        manifest = parse_manifest_json({"release_date": release_date, "files": entries}, str(resp.url))
        validate_manifest(manifest)
        return manifest


def has_release_changed(manifest: ReleaseManifest, store: StateStore) -> bool:
    """Return True if the manifest release_date or any file checksum differs from last successful run."""
    previous = store.read_json("state/last_manifest.json")
    if not previous:
        return True
    if previous.get("release_date") != manifest.release_date:
        return True
    if previous.get("manifest_hash") != manifest.manifest_hash:
        return True
    return False


def download_release_file(rel_file: ReleaseFile, dest_dir: Path) -> Path:
    """Stream-download a compressed .ndjson.zst file to disk and verify checksum if SHA-256 is present."""
    if rel_file.local_path and rel_file.local_path.exists():
        return rel_file.local_path

    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / rel_file.name
    hasher = hashlib.sha256()

    with httpx.Client(timeout=httpx.Timeout(30.0, read=300.0), follow_redirects=True) as client:
        with client.stream("GET", rel_file.url) as resp:
            resp.raise_for_status()
            with target.open("wb") as out_fh:
                for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                    out_fh.write(chunk)
                    hasher.update(chunk)

    if rel_file.checksum and len(rel_file.checksum) == 64:
        actual = hasher.hexdigest().lower()
        expected = rel_file.checksum.lower()
        if actual != expected:
            target.unlink(missing_ok=True)
            raise ValueError(f"Checksum mismatch for {rel_file.name}: expected {expected}, got {actual}")

    rel_file.local_path = target
    return target
