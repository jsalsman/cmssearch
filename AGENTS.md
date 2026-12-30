# AGENTS.md — Working Guide for Humans & LLMs

High-signal architecture invariants, verified pitfalls, and fast verification commands for `cmssearch`.

---

## 1. Core Invariants (Do Not Break)

1. **Cloud Run Jobs require ONLY two secrets**: `CLOUDFLARE_API_TOKEN` (`cf-api-token:latest`) and `CLOUDFLARE_ACCOUNT_ID` (`cf-account-id:latest`). Never make additional env vars (`CLOUDFLARE_D1_DATABASE_ID`, `GCS_BUCKET`, `CLOUDFLARE_PAGES_PROJECT_NAME`) mandatory. Everything else defaults to `cmssearch` or auto-discovers via API/metadata with graceful fallbacks.
2. **Deterministic 53-bit integer IDs**: `locations.id`, `networks.id`, and `insurance_plans.id` are derived via `stable_int_id()` in `ingest/config.py` (52 bits of SHA-256). Reasons:
   - SQLite `rtree` virtual table requires an integer primary key (`locations_rtree.id = locations.id`).
   - 52 bits stays strictly positive and safely inside JavaScript `Number.MAX_SAFE_INTEGER` (2^53 - 1) for JSON/URL serialization.
   - Changing the hash namespace or algorithm invalidates deep links and forces full table re-writes on the next Parquet diff.
3. **Specialty integer IDs are append-only**: In `scripts/specialty_thesaurus.yaml`, never renumber or reuse existing `specialties[].id` integers—D1 `location_specialties` and shared URLs (`?specialty_ids=...`) depend on them. Always run `python3 scripts/build_thesaurus.py` after editing the YAML.
4. **Update `release_meta` LAST & track Pages deploy separately**: In `ingest/diff_and_sync.py`, `release_meta` (`release_date`, `manifest_hash`, `sync_in_progress = 0`) is updated as the final SQL statement of D1 sync with `pages_deployed_hash = ''`, and `pages_deployed_hash` is set only after `deploy_cloudflare_pages()` succeeds so a failed Pages deploy resumes cleanly on retry (using `snapshots/<manifest_hash>/plans.json` without re-downloading 2.9 GB).
5. **Never use `INSERT OR REPLACE` on tables with FK children**: `INSERT OR REPLACE` deletes the parent row first, cascading `ON DELETE CASCADE` / `ON DELETE SET NULL` to `location_specialties`, `location_networks`, `location_practitioners`, and `locations.org_id`. Always use `INSERT ... ON CONFLICT (...) DO UPDATE SET ...` (or `DO NOTHING` for pure junctions)—including in generated SQL seeds (`scripts/build_thesaurus.py`)—and keep `PRAGMA foreign_keys = ON` during local SQLite sync so tests match remote D1.
6. **FTS5 updates must be atomic delete-before-insert**: Never use `INSERT OR REPLACE` on `name_fts`, and never split a batch's `DELETE FROM name_fts` and `INSERT INTO name_fts` across separate HTTP requests (timeout retries would fail with `UNIQUE constraint failed: name_fts.rowid`). Delete stale `name_fts` and `locations_rtree` rows *before* deleting `locations`.
7. **Reject incomplete manifests & reconcile drifted/interrupted runs**: Validate all 7 required CMS NPD resources (`validate_manifest()`) and reject 0-location transforms before exporting snapshots. Persist snapshots to immutable `snapshots/<manifest_hash>/` prefixes (never overwrite `snapshots/latest` in place), write `sync_in_progress = 1` (with `release_date = 'unseeded'`, never `''`) before remote D1 mutations, and reconcile stale PKs—including `locations_rtree` and `name_fts` directly—whenever a prior snapshot is absent, mismatched with D1, or interrupted.
8. **Memory-bounded streaming & Cloudflare D1 hard limits**: Production CMS NPD files expand to ~39 GB uncompressed and Cloud Run `/tmp` is in-memory `tmpfs`. Unlink each `.ndjson.zst` immediately after streaming, `DROP TABLE raw_*` in DuckDB, defer downloading `prev_snapshot` until after DuckDB transform closes, keep `DUCKDB_MEMORY_LIMIT <= 6GB` on 16 GiB Cloud Run, cap `name_fts_source.practitioner_names` at 8,000 chars, stream diffs via `.fetchmany()` into byte-bounded SQL statements (`<= 45 KB`, strictly `< 100 KB` D1 cap), and keep D1 API rate `<= 3.5 req/s` honoring `Retry-After` without retrying permanent 4xx errors.
9. **Cloud Build target**: Always build the Cloud Run Job image via `gcloud builds submit --config=cloudbuild.yaml` (not `--file=ingest/Dockerfile`, which `gcloud builds submit` does not support).

---

## 2. Hard-Won Pitfalls & Gotchas

### Cloudflare D1 & Pages Functions
- **`wrangler pages dev` `--d1=DB` pitfall**: Do **not** pass `--d1=DB` on the CLI when running `wrangler pages dev`. Passing `--d1=DB` overrides `wrangler.toml` with an anonymous `local-DB` SQLite file instead of the `cmssearch` database migrated by `wrangler d1 migrations apply cmssearch --local`. Always run `npm run dev:pages` (`wrangler pages dev web/dist --port 8788`).
- **`Cache-Control: s-maxage` alone does NOT cache Pages Functions**: Cloudflare's CDN does not automatically cache extensionless JSON responses from dynamic Pages Functions. Always wrap read handlers in `withEdgeCache()` (`functions/_lib/cache.ts`), which uses `caches.default.match/put`, supports `If-None-Match` -> `304`, keys `ETag`/`_cv` to `manifest_hash` (not `release_date` alone), and never caches `""` or `"unseeded"`.
- **SQLite index & FK deletion traps**: Composite `PRIMARY KEY (a, b)` already creates a covering autoindex on `(a, b)`—never add redundant `CREATE INDEX ... (a, b)`. Conversely, every FK child column referenced by parent deletes with `foreign_keys = ON` MUST have a leading index (e.g., `idx_location_practitioners_prac(practitioner_id)` in `migrations/0002_index_cleanup.sql`), or every deleted parent full-scans the junction table.
- **`EXPLAIN QUERY PLAN` & R*Tree discipline on `/api/bbox`**:
  - SQLite `rtree` stores 32-bit floats, so always use overlap predicates (`rt.max_lat >= south AND rt.min_lat <= north`), not `min_lat >= south AND max_lat <= north`.
  - Handle antimeridian wrap (`west > east`) via two `UNION ALL` range branches (`[west, 180]` and `[-180, east]`)—an `OR` predicate disables R*Tree longitude indexing.
  - Pass variable-length ID arrays (`specialty_ids`, `network_ids`) via `json_each(?)` (1 bound parameter per list) rather than `IN (?, ?, ...)` so queries stay strictly under D1's 100-bound-parameter-per-query limit even across `UNION ALL` branches.
  - Bound `radius_miles <= 100`, skip SQL distance `ORDER BY` when unbounded over wide viewports (`> 3°`), filter on exact unrounded Haversine distance *before* rounding and computing `truncated`, and re-verify with `wrangler d1 execute cmssearch --local --command "EXPLAIN QUERY PLAN ..."` after any SQL change.
- **Keep `/api/location/:id` and `/api/search` bounded**: Always `LIMIT` practitioners and cap plans *per network* (`ROW_NUMBER() OVER (PARTITION BY network_id ...)`) with exact `total_plan_count` in `/api/location/:id` (large campuses can have 3,000+ clinicians / 10,000+ plan join rows), require `>= 3` chars for single-token FTS5 prefix queries in `/api/search`, fold diacritics (`NFD`) when matching `matched_practitioners`, and keep `functions/_middleware.ts` as the JSON `500` (`no-store`) error boundary.

### Static Site Mode (`SITE_MODE=static`)
- **Two ends of one format**: `ingest/static_site.py` writes the files and `web/src/static/store.ts` reads them. Change cell math, tokenizing or row layout in both, and bump `STATIC_FORMAT_VERSION` (and `SUPPORTED_FORMAT`) so an unchanged CMS release is redeployed.
- **Never deploy it with Functions**: `functions/_middleware.ts` matches every path, so each static request would count against the free 100,000 requests/day. `deploy_static_pages()` runs wrangler from an empty directory to keep `functions/` and `wrangler.toml` out.
- **Both modes share one Pages project**: `state/pages_mode.json` records which mode each branch serves. Each mode's own "already deployed" marker counts only while that mode is live; deploy through `_deploy_and_record_mode()`.
- **Pages answers missing files with `index.html` and status 200**: check the content type, not just the status. Every data file, `plans.json` included, carries the release version `v`. The reader treats HTML, a different `v`, or a tile hash (`h`) mismatch as "redeployed underneath us" and reloads the index once. Wrap every multi-file read in `fresh()`, which also starts over if another read reloaded the index meanwhile.
- **Pages Free limits**: 20,000 files per site, 25 MiB per file. The builder raises the tile cap to stay under the first and fails the run rather than exceed either.
- **CMS specialties live on the clinician**: about 99% of Practitioners list NUCC codes in `qualification`, but only about 40% of located PractitionerRoles list any. Recognize NUCC codes by shape, because the bulk files and the FHIR API use different `system` URLs for them. Skip entries with an `issuer` (state licenses) unless nothing else is listed.
- **CMS FHIR API**: `near` and unknown parameters are silently ignored, `name=a b` is not an AND (repeat `name=`), accents do not match, former names do match, and pages hold at most 100. Many Location names are only a street address or metro area (see `displayName()`).

### Ingest, Manifest & Geocoding
- **directory.cms.gov is an Angular SPA**: `/downloads` HTML has no data links. The real manifest is `dataDownloadsManifestUrl` from `/assets/runtime-config.json` (currently `/downloads/manifest.json`), shaped `{"generated_at", "files": {"01-Organization.ndjson": {"compressed_bytes", ...}}}` with no URLs or checksums; each file is `<name>.zst` beside it. Both redirect to presigned S3 URLs that expire in 1 hour, so resolve file URLs against the requested CMS URL (never `resp.url`) so every download gets a fresh signature.
- **HTML manifest discovery traps**: CMS HTML pages include `<link rel="manifest" href="/manifest.json">` (PWA manifest). Strip `<link rel="manifest">` before searching for data manifests, match longer resource names (`08-OrganizationAffiliation`, `07-PractitionerRole`) before shorter prefixes, keep `list[ReleaseFile]` per resource for sharded releases, and `html.unescape()` + strip query strings from presigned download URLs.
- **Never poison `geocode_cache.parquet` on transient Census errors**: Only persist confirmed Census matches, confirmed Census no-matches, or PO Boxes/missing streets. When the US Census Batch Geocoder fails transiently (HTTP 5xx/timeout), use ZCTA centroids in-memory for the current run only so the next run retries Census.
- **Docker build & `wrangler.toml`**: `ingest/Dockerfile` deploys Cloudflare Pages via `wrangler pages deploy` from `/app`—keep `COPY functions/ ./functions/`, `COPY wrangler.toml ./wrangler.toml`, `npm --prefix web ci`, pinned `wrangler@4.14.0`, and `build_zcta.py --download --strict`. Never leave `wrangler.toml` mutated in place after deploy (`pages_deploy.py` restores it in a `finally` block).

### Frontend SPA & MapLibre GL JS
- **Unwrapped longitudes & animation events**: MapLibre's `getBounds()` and `getCenter()` return unwrapped longitudes when panning past `±180°`—always wrap them into `[-180, 180]`. Pass `{ programmatic: true }` via MapLibre's `eventData` parameter rather than a mutable boolean flag (interrupted animations emit `moveend` synchronously inside `flyTo()`).
- **URL param & startup fault tolerance**: `Number("") === 0` (Null Island) and out-of-range `lat` crashes `new maplibregl.Map(...)`—always validate and clamp numeric URL params (`urlState.ts`), and catch per-file JSON errors inside `ReferenceDataStore.loadAll()` so a missing static file never bricks `bootstrap()`.
- **OpenFreeMap attribution & overlay layout**: `https://tiles.openfreemap.org/styles/liberty` embeds OpenFreeMap + OpenStreetMap attribution in its style JSON—do not duplicate `customAttribution`. Keep desktop `.facility-drawer` `bottom >= 38px` and `.map-floating-top` at `top: 56px; left: 14px;`; on mobile (`<= 900px`), use `100dvh`, scrollable `.sidebar`, and `position: fixed` full-screen `.facility-drawer`.
- **npm 12+ install scripts**: Platform binaries (`@esbuild/*`, `@cloudflare/workerd-*`) install via `optionalDependencies`; if an environment blocks postinstall scripts and fails to find a binary, approve `esbuild` and `workerd` explicitly.

---

## 3. Fast Verification Loop

Run these before committing any change:

```bash
# 1. Reference data + local D1 migrations + sample ingest
npm run refdata
npm run db:migrate:local
npm run ingest:sample

# 2. Typecheck Functions + SPA, build Vite bundle, run Python pipeline + unit tests
npm run typecheck
npm run build:web
python3 -m pytest ingest/tests/test_pipeline.py -v
```

### Quick Guide to Key Files

| Task | Files to touch |
| --- | --- |
| Add a layperson term or NUCC specialty | `scripts/specialty_thesaurus.yaml` -> run `python3 scripts/build_thesaurus.py` |
| Change D1 schema or indexes | `migrations/0001_init.sql` (or new `0003_*.sql`), `ingest/transform.py`, `ingest/diff_and_sync.py` |
| Modify API filtering / caching / error handling | `functions/api/*.ts`, `functions/_middleware.ts`, `functions/_lib/cache.ts`, `functions/_lib/geo.ts` |
| Change map styling / clustering / drawer / a11y | `web/src/components/mapView.ts`, `web/src/components/facilityDrawer.ts`, `web/src/main.ts`, `web/src/style.css` |
| Change the database-free site | `ingest/static_site.py`, `web/src/static/store.ts`, `web/src/static/cmsApi.ts`, `web/src/directory.ts` |
| Update social preview card / favicons | `web/public/og-preview.png`, `web/public/favicon.svg`, `web/index.html` |
| Update Cloud Build / Cloud Run Job image | `cloudbuild.yaml`, `ingest/Dockerfile`, `README.md` |
