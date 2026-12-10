"""CMS National Provider Directory (NPD) manifest discovery, checksum verification, and diff check."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from ingest.storage import StateStore

logger = logging.getLogger(__name__)

REQUIRED_RESOURCES = [
    "01-Organization",
    "02-Location",
    "04-HealthcareService",
    "05-InsurancePlan",
    "06-Practitioner",
    "07-PractitionerRole",
    "08-OrganizationAffiliation",
]

# Match longer resource names before shorter prefixes (e.g. OrganizationAffiliation before Organization,
# PractitionerRole before Practitioner) so separated filenames never misclassify.
_MATCH_ORDER = sorted(
    REQUIRED_RESOURCES,
    key=lambda key: len(key.split("-", 1)[1]),
    reverse=True,
)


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
    files: dict[str, list[ReleaseFile]] = field(default_factory=dict)
    raw_manifest: dict[str, Any] = field(default_factory=dict)

    def iter_files(self, key: str) -> list[ReleaseFile]:
        raw = self.files.get(key)
        if not raw:
            return []
        if isinstance(raw, ReleaseFile):  # backwards-compatible guard
            return [raw]
        return list(raw)

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "release_date": self.release_date,
            "manifest_hash": self.manifest_hash,
            "files": {
                k: [
                    {
                        "name": f.name,
                        "url": f.url,
                        "checksum": f.checksum,
                        "size_bytes": f.size_bytes,
                    }
                    for f in self.iter_files(k)
                ]
                for k in sorted(self.files.keys())
            },
        }


def _safe_filename_from_url(url: str, fallback: str) -> str:
    parsed = urlparse(url)
    base = parsed.path.rsplit("/", 1)[-1].strip()
    if not base:
        return fallback
    return re.sub(r"[^A-Za-z0-9._-]", "_", base)


def _canonical_resource_key(filename: str) -> str | None:
    lower = filename.lower()
    # First check explicit numbered prefixes
    for prefix in _MATCH_ORDER:
        if prefix.lower() in lower:
            return prefix
    # Then check normalized alphabetic resource names (longest first)
    collapsed = re.sub(r"[^a-z]", "", lower)
    for prefix in _MATCH_ORDER:
        resource_name = prefix.split("-", 1)[1].lower()
        if resource_name in collapsed:
            return prefix
    return None


def compute_manifest_hash(
    release_date: str,
    files: dict[str, list[ReleaseFile]] | dict[str, ReleaseFile],
) -> str:
    normalized: dict[str, list[dict[str, Any]]] = {}
    for k in sorted(files.keys()):
        val = files[k]
        items = [val] if isinstance(val, ReleaseFile) else list(val)
        normalized[k] = sorted(
            [
                {
                    "name": f.name,
                    "checksum": f.checksum,
                    "size_bytes": f.size_bytes,
                    "url": f.url,
                }
                for f in items
            ],
            key=lambda x: (x["name"], x["url"]),
        )
    payload = {"release_date": release_date, "files": normalized}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_manifest_json(data: dict[str, Any], base_url: str) -> ReleaseManifest:
    """Parse CMS NPD manifest JSON across common schema shapes, preserving sharded multi-file resources."""
    release_date = str(
        data.get("release_date")
        or data.get("releaseDate")
        or data.get("release")
        or data.get("published_at")
        or data.get("date")
        or data.get("generated_at")
        or ""
    ).strip()

    raw_entries: list[dict[str, Any]] = []
    for candidate_key in ("files", "resources", "artifacts", "output"):
        val = data.get(candidate_key)
        if isinstance(val, list):
            raw_entries = [x for x in val if isinstance(x, dict)]
            break
        if isinstance(val, dict):
            for k, v in val.items():
                if isinstance(v, list):
                    for item in v:
                        if isinstance(item, dict):
                            raw_entries.append({"name": k, **item})
                elif isinstance(v, dict):
                    raw_entries.append({"name": k, **v})
                else:
                    raw_entries.append({"name": k, "url": str(v)})
            break

    files: dict[str, list[ReleaseFile]] = {}
    seen_urls: set[tuple[str, str]] = set()
    for entry in raw_entries:
        raw_name = str(entry.get("filename") or entry.get("name") or entry.get("file") or entry.get("type") or "")
        raw_url = html.unescape(str(entry.get("url") or entry.get("download_url") or entry.get("href") or "")).strip()
        if not raw_url and raw_name.lower().endswith(".ndjson"):
            # directory.cms.gov manifest shape: {"files": {"01-Organization.ndjson": {...sizes}}} with each
            # file served as "<name>.zst" next to manifest.json (the SPA derives download links the same way).
            raw_url = f"{raw_name}.zst"
        elif not raw_url and raw_name.lower().endswith(".ndjson.zst"):
            raw_url = raw_name
        resolved_url = urljoin(base_url, raw_url) if raw_url else ""
        key = _canonical_resource_key(raw_name or _safe_filename_from_url(resolved_url, ""))
        if not key:
            continue

        file_name = (
            _safe_filename_from_url(resolved_url, f"{key}.ndjson.zst")
            if resolved_url
            else (re.sub(r"[^A-Za-z0-9._-]", "_", raw_name) or f"{key}.ndjson.zst")
        )
        dedup_key = (key, resolved_url or file_name)
        if dedup_key in seen_urls:
            continue
        seen_urls.add(dedup_key)

        checksum = str(
            entry.get("sha256")
            or entry.get("checksum")
            or entry.get("etag")
            or entry.get("md5")
            or ""
        ).strip()
        size_bytes = int(
            entry.get("compressed_size")
            or entry.get("compressed_bytes")
            or entry.get("size_bytes")
            or entry.get("size")
            or 0
        )
        files.setdefault(key, []).append(
            ReleaseFile(
                name=file_name,
                url=resolved_url,
                checksum=checksum,
                size_bytes=size_bytes,
            )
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


def _discover_candidate_manifest_urls(page_html: str, page_url: str) -> list[str]:
    """Find candidate JSON manifest URLs in HTML, excluding PWA <link rel="manifest"> tags."""
    # Strip <link ... rel="manifest" ...> tags so web app manifests are never mistaken for CMS NPD data manifests
    cleaned = re.sub(
        r'<link\b[^>]*\brel=["\']manifest["\'][^>]*>',
        "",
        page_html,
        flags=re.IGNORECASE,
    )
    candidates: list[str] = []
    patterns = [
        r'href=["\']([^"\']*manifest[^"\']*\.json(?:\?[^"\']*)?)["\']',
        r'["\'](https?://[^"\']*manifest[^"\']*\.json(?:\?[^"\']*)?)["\']',
        r'href=["\']([^"\']*\.json(?:\?[^"\']*)?)["\']',
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, cleaned, re.IGNORECASE):
            raw = html.unescape(match.group(1)).strip()
            resolved = urljoin(page_url, raw)
            # Ignore generic root /manifest.json or site.webmanifest
            path_lower = urlparse(resolved).path.lower()
            if path_lower in ("/manifest.json", "/site.webmanifest", "/asset-manifest.json"):
                continue
            if resolved not in candidates:
                candidates.append(resolved)
    return candidates


def _spa_manifest_candidates(client: httpx.Client, page_url: str, requested_url: str) -> list[str]:
    """Manifest URLs for the directory.cms.gov Angular SPA, whose downloads HTML contains no data links.

    The SPA reads dataDownloadsManifestUrl from /assets/runtime-config.json (currently /downloads/manifest.json).
    """
    candidates: list[str] = []
    try:
        cfg_resp = client.get(urljoin(page_url, "/assets/runtime-config.json"), headers={"Accept": "application/json"})
        if cfg_resp.status_code == 200 and "json" in cfg_resp.headers.get("content-type", "").lower():
            configured = str((cfg_resp.json() or {}).get("dataDownloadsManifestUrl") or "").strip()
            if configured:
                candidates.append(urljoin(page_url, configured))
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.debug("No usable SPA runtime config at %s: %s", page_url, exc)
    conventional = requested_url.rstrip("/") + "/manifest.json"
    if conventional not in candidates:
        candidates.append(conventional)
    return candidates


def validate_manifest(manifest: ReleaseManifest) -> None:
    """Reject incomplete manifests missing required CMS NPD resource files or download locations."""
    missing = [key for key in REQUIRED_RESOURCES if not manifest.iter_files(key)]
    if missing:
        raise ValueError(
            f"Incomplete CMS NPD manifest (release_date={manifest.release_date!r}): "
            f"missing required resources: {', '.join(missing)}"
        )
    unusable: list[str] = []
    for key in REQUIRED_RESOURCES:
        for f in manifest.iter_files(key):
            if not f.url and not (f.local_path and f.local_path.exists()):
                unusable.append(f"{key} ({f.name})")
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
            # Resolve relative file links against the URL we asked for, not a redirect target: CMS redirects
            # manifest.json and each .zst to short-lived presigned S3 URLs, so file URLs must stay on
            # directory.cms.gov to get a fresh signature at download time.
            manifest = parse_manifest_json(resp.json(), target_url)
            validate_manifest(manifest)
            return manifest

        # Try candidate JSON manifests: the SPA's runtime config, the conventional <downloads>/manifest.json,
        # then JSON links in the downloads HTML, falling through on non-NPD JSONs
        candidates = _spa_manifest_candidates(client, str(resp.url), target_url)
        for found in _discover_candidate_manifest_urls(resp.text, str(resp.url)):
            if found not in candidates:
                candidates.append(found)
        for candidate_url in candidates:
            try:
                m_resp = client.get(candidate_url, headers={"Accept": "application/json"})
                m_resp.raise_for_status()
                parsed = parse_manifest_json(m_resp.json(), candidate_url)
                validate_manifest(parsed)
                return parsed
            except Exception as exc:
                logger.debug("Skipping candidate manifest URL %s: %s", candidate_url, exc)
                continue

        # Fallback: scrape direct .ndjson.zst links from downloads HTML page
        raw_links = re.findall(
            r'href=["\']([^"\']*\.ndjson\.zst(?:\?[^"\']*)?)["\']',
            resp.text,
            re.IGNORECASE,
        )
        date_match = re.search(
            r"Release date[^0-9]*(\d{2}/\d{2}/\d{2,4}|\d{4}-\d{2}-\d{2})",
            resp.text,
            re.IGNORECASE,
        )
        release_date = date_match.group(1) if date_match else "unknown"
        entries = []
        for raw_link in raw_links:
            unescaped = html.unescape(raw_link).strip()
            resolved = urljoin(str(resp.url), unescaped)
            entries.append({"name": _safe_filename_from_url(resolved, "file.ndjson.zst"), "url": resolved})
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


def download_release_file(rel_file: ReleaseFile, dest_dir: Path, max_retries: int = 4) -> Path:
    """Stream-download a compressed .ndjson.zst file with retry + atomic .part rename and SHA-256 verification."""
    if rel_file.local_path and rel_file.local_path.exists():
        return rel_file.local_path

    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / rel_file.name
    part_path = dest_dir / f"{rel_file.name}.part"

    for attempt in range(max_retries + 1):
        hasher = hashlib.sha256()
        try:
            with httpx.Client(timeout=httpx.Timeout(30.0, read=300.0), follow_redirects=True) as client:
                with client.stream("GET", rel_file.url) as resp:
                    resp.raise_for_status()
                    with part_path.open("wb") as out_fh:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                            out_fh.write(chunk)
                            hasher.update(chunk)

            if rel_file.checksum and len(rel_file.checksum) == 64:
                actual = hasher.hexdigest().lower()
                expected = rel_file.checksum.lower()
                if actual != expected:
                    part_path.unlink(missing_ok=True)
                    raise ValueError(
                        f"Checksum mismatch for {rel_file.name}: expected {expected}, got {actual}"
                    )

            part_path.replace(target)
            rel_file.local_path = target
            return target
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            part_path.unlink(missing_ok=True)
            is_retryable = isinstance(exc, httpx.TransportError) or (
                isinstance(exc, httpx.HTTPStatusError)
                and (exc.response.status_code == 429 or exc.response.status_code >= 500)
            )
            if not is_retryable or attempt >= max_retries:
                raise
            wait_s = min(30.0, (2.0**attempt) * 1.5)
            logger.warning(
                "Download failed for %s (attempt %d/%d): %s; retrying in %.1fs",
                rel_file.name,
                attempt + 1,
                max_retries,
                exc,
                wait_s,
            )
            time.sleep(wait_s)
    raise RuntimeError(f"Failed to download {rel_file.name}")
