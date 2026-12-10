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
4. **Update `release_meta` LAST & track Pages deploy separately**: In `ingest/diff_and_sync.py`, `release_meta` (`release_date`, `manifest_hash`) is updated as the final SQL statement of D1 sync with `pages_deployed_hash = ''`, and `pages_deployed_hash` is set only after `deploy_cloudflare_pages()` succeeds so a failed Pages deploy automatically resumes on the next retry.
5. **Never use `INSERT OR REPLACE` on tables with FK children**: `INSERT OR REPLACE` deletes the parent row first, cascading `ON DELETE CASCADE` / `ON DELETE SET NULL` to `location_specialties`, `location_networks`, `location_practitioners`, and `locations.org_id`. Always use `INSERT ... ON CONFLICT (...) DO UPDATE SET ...` (or `DO NOTHING` for pure junctions), and keep `PRAGMA foreign_keys = ON` during local SQLite sync so tests match remote D1.
6. **FTS5 virtual table updates require delete-before-insert**: Do not use `INSERT OR REPLACE` on `name_fts`. Always `DELETE FROM name_fts WHERE rowid IN (...)` before `INSERT INTO name_fts (rowid, ...)`.
7. **Reject incomplete manifests & reconcile snapshot-less/interrupted runs**: Validate all 7 required CMS NPD resources (`validate_manifest()`) before transforming so partial upstream responses cannot wipe D1. Persist snapshots to immutable `snapshots/<manifest_hash>/` prefixes (never overwrite `snapshots/latest` in place), set `release_meta.sync_in_progress = 1` before remote D1 mutations, and reconcile stale PKs (including `locations_rtree` and `name_fts` directly) whenever a prior snapshot is absent, drifted, or interrupted.
8. **Memory-bounded streaming & D1 limits**: Production CMS NPD files expand to ~39 GB uncompressed and Cloud Run `/tmp` is in-memory `tmpfs`. Unlink each `.ndjson.zst` immediately after streaming, drop `raw_*` staging tables in DuckDB, stream Parquet diffs via `.fetchmany()` into byte-bounded SQL statements (`<= 45 KB`, strictly `< 100 KB` D1 cap), and keep D1 API rate `<= 3.5 req/s` honoring `Retry-After`.
9. **Cloud Build target**: Always build the Cloud Run Job image via `gcloud builds submit --config=cloudbuild.yaml` (not `--file=ingest/Dockerfile`, which `gcloud builds submit` does not support).

---

## 2. Hard-Won Pitfalls & Gotchas

- **`wrangler pages dev` `--d1=DB` pitfall**: Do **not** pass `--d1=DB` on the CLI when running `wrangler pages dev`. Passing `--d1=DB` overrides `wrangler.toml` with an anonymous `local-DB` SQLite file instead of the `cmssearch` database migrated by `wrangler d1 migrations apply cmssearch --local`. Always run `npm run dev:pages` (`wrangler pages dev web/dist --port 8788`), which reads `[[d1_databases]]` from `wrangler.toml`.
- **`EXPLAIN QUERY PLAN` discipline on `/api/bbox`**: Keep `locations_rtree` as the driving spatial lookup and filter specialties/networks via correlated `EXISTS` probes (`location_specialties`, `location_networks`). Both covering indexes (`sqlite_autoindex_*` and `idx_location_*`) keep D1 rows read minimal. Re-verify with `wrangler d1 execute cmssearch --local --command "EXPLAIN QUERY PLAN ..."` whenever changing SQL in `functions/api/bbox.ts`.
- **OpenFreeMap attribution duplication**: `https://tiles.openfreemap.org/styles/liberty` already embeds OpenFreeMap + OpenStreetMap attribution in its style JSON. Do not add duplicate `customAttribution` to MapLibre's `AttributionControl`.
- **Map overlay clearance**: Keep `.facility-drawer` `bottom >= 38px` (clears MapLibre attribution) and `.map-floating-top` anchored left below `.map-legend` (`top: 56px; left: 14px;`) so opening the drawer never overlaps the "Search this area" button.
- **Docker build must include `functions/`**: `ingest/Dockerfile` deploys Cloudflare Pages via `wrangler pages deploy` from `/app`. Keep `COPY functions/ ./functions/` and `COPY wrangler.toml ./wrangler.toml` in the runtime image so `/api/*` Pages Functions deploy alongside `web/dist`.
- **npm 12+ install scripts**: Platform binaries (`@esbuild/*`, `@cloudflare/workerd-*`) install via optionalDependencies; if an environment blocks postinstall scripts and fails to find a binary, approve `esbuild` and `workerd` explicitly.

---

## 3. Fast Verification Loop

Run these before committing any change:

```bash
# 1. Reference data + local D1 migration + sample ingest
npm run refdata
npm run db:migrate:local
npm run ingest:sample

# 2. Typecheck Functions + SPA, build Vite bundle, run Python pipeline + query-plan tests
npm run typecheck
npm run build:web
python3 -m pytest ingest/tests/test_pipeline.py -v
```

### Quick Guide to Key Files

| Task | Files to touch |
| --- | --- |
| Add a layperson term or NUCC specialty | `scripts/specialty_thesaurus.yaml` -> run `python3 scripts/build_thesaurus.py` |
| Change D1 schema or indexes | `migrations/0001_init.sql` (or new `0002_*.sql`), `ingest/transform.py`, `ingest/diff_and_sync.py` |
| Modify API filtering / caching | `functions/api/*.ts`, `functions/_lib/cache.ts`, `functions/_lib/geo.ts` |
| Change map styling / clustering / drawer | `web/src/components/mapView.ts`, `web/src/components/facilityDrawer.ts`, `web/src/style.css` |
| Update social preview card / favicons | `web/public/og-preview.png`, `web/public/favicon.svg`, `web/index.html` |
