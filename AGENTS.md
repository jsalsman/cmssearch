# AGENTS.md — Working Guide for Humans & LLMs

High-signal architecture invariants, verified pitfalls, and fast verification commands for `cmssearch`.

`cmssearch` is a static site. A Cloud Run Job turns each CMS NPD release into about 13,000 JSON files and deploys them to Cloudflare Pages; the browser does the filtering, sorting and facility search, and asks the public CMS FHIR API for clinicians. There is no database and no server code.

---

## 1. Core Invariants (Do Not Break)

1. **Cloud Run Jobs require ONLY two secrets**: `CLOUDFLARE_API_TOKEN` (`cf-api-token:latest`, needs only Cloudflare Pages: Edit) and `CLOUDFLARE_ACCOUNT_ID` (`cf-account-id:latest`). Never make another env var (`GCS_BUCKET`, `CLOUDFLARE_PAGES_PROJECT_NAME`) mandatory; everything else has a default or is discovered.
2. **Deterministic 53-bit integer IDs**: location, network and plan ids come from `stable_int_id()` in `ingest/config.py` (52 bits of SHA-256, so they stay below JavaScript's `Number.MAX_SAFE_INTEGER`). Shared links contain them, and `locationIntId()` in `web/src/directory.ts` computes the same value for CMS API results; changing the namespace or algorithm breaks both.
3. **Specialty integer IDs are append-only**: in `scripts/specialty_thesaurus.yaml`, never renumber or reuse `specialties[].id`; shared URLs (`?specialty_ids=...`) and the data files depend on them. Run `python3 scripts/build_thesaurus.py` after editing the YAML.
4. **Two ends of one format**: `ingest/static_site.py` writes the data files (formats documented at its top) and `web/src/static/store.ts` reads them. Change cell math, tokenizing or row layout in both, and bump `STATIC_FORMAT_VERSION` (and `SUPPORTED_FORMAT`) so an unchanged CMS release is redeployed.
5. **Record a deploy only after it succeeds**: `state/static_site.json` keeps the stored snapshot (`snapshot_prefix`) apart from what is live (`deployed_key`: manifest hash, snapshot and format versions and Pages branch). When the transform puts different data in the snapshot, bump `SNAPSHOT_VERSION` in `ingest/static_site.py`, or the stored snapshot is reused. A failed build or deploy is retried from the snapshot instead of downloading 2.9 GB and geocoding again.
6. **Reject incomplete releases**: `validate_manifest()` requires all 7 CMS NPD resources, and a transform with 0 locations fails before anything is exported or deployed.
7. **Memory-bounded streaming**: the CMS files expand to ~39 GB and Cloud Run's `/tmp` is in-memory `tmpfs`. Unlink each `.ndjson.zst` right after streaming it, `DROP TABLE raw_*` in DuckDB once used, and keep `DUCKDB_MEMORY_LIMIT <= 6GB` on 16 GiB (a national run peaks around 7.5 GB in all).
8. **Never publish clinician names from the bulk files**: the transform keeps only clinician ids and specialties. Rosters come from the CMS API in the visitor's browser.
9. **Cloud Build target**: build the image with `gcloud builds submit --config=cloudbuild.yaml` (`gcloud builds submit` has no `--file`). `dynamic_substitutions: true` must stay, or the default image name is rejected.

---

## 2. Hard-Won Pitfalls & Gotchas

### Cloudflare Pages
- **No Pages Functions**: calls to Functions count against the free plan's 100,000 requests/day; static files are free and unlimited. `deploy_static_pages()` runs wrangler from an empty directory so it cannot pick up a `functions/` directory or `wrangler.toml`.
- **Pages answers missing files with `index.html` and status 200**: check the content type, not just the status. Every data file, `plans.json` included, carries the release version `v`. The reader treats HTML, a different `v`, or a tile hash (`h`) mismatch as "redeployed underneath us" and reloads the index once. Wrap every multi-file read in `fresh()`, which also starts over if another read reloaded the index meanwhile.
- **Pages Free limits**: 20,000 files per site, 25 MiB per file. The builder raises the tile cap to stay under the first and fails the run rather than exceed either.
- **An SPA-only change is not deployed by itself**: the job skips a release whose `deployed_key` matches. Run it once with another `CLOUDFLARE_PAGES_BRANCH` and then normally (redeploys the stored snapshot), or use `--force` (processes the CMS files again).
- **`--sample` on Cloud Run needs `CLOUDFLARE_PAGES_BRANCH`**: sample runs keep their state locally, so a sample deployed to `main` stays live until CMS publishes a new release; the next real run sees its release recorded as deployed.

### Ingest, Manifest & Geocoding
- **CMS specialties live on the clinician**: about 99% of Practitioners list NUCC codes in `qualification`, but only about 40% of located PractitionerRoles list any. Recognize NUCC codes by shape, because the bulk files and the FHIR API use different `system` URLs for them. Skip entries with an `issuer` (state licenses) unless nothing else is listed.
- **"Individual" means a solo practice**: CMS has no such flag and files solo clinicians under organizations too, so the transform's `solo_orgs` looks for organizations with exactly one clinician in all. One clinician at a location is not enough (hospitals list single suites), and chains register each store as its own organization. CMS also marks every clinician as accepting new patients, so that filter only drops listings without clinicians.
- **CMS FHIR API**: `near` and unknown parameters are silently ignored, `name=a b` is not an AND (repeat `name=`), accents do not match, former names do match, and pages hold at most 100. Many Location names are only a street address or metro area (see `displayName()`).
- **directory.cms.gov is an Angular SPA**: `/downloads` HTML has no data links. The real manifest is `dataDownloadsManifestUrl` from `/assets/runtime-config.json` (currently `/downloads/manifest.json`), shaped `{"generated_at", "files": {"01-Organization.ndjson": {"compressed_bytes", ...}}}` with no URLs or checksums; each file is `<name>.zst` beside it. Both redirect to presigned S3 URLs that expire in 1 hour, so resolve file URLs against the requested CMS URL (never `resp.url`) so every download gets a fresh signature.
- **HTML manifest discovery traps**: CMS HTML pages include `<link rel="manifest" href="/manifest.json">` (PWA manifest). Strip `<link rel="manifest">` before searching for data manifests, match longer resource names (`08-OrganizationAffiliation`, `07-PractitionerRole`) before shorter prefixes, keep `list[ReleaseFile]` per resource for sharded releases, and `html.unescape()` + strip query strings from presigned download URLs.
- **Never poison `geocode_cache.parquet` on transient Census errors**: Only persist confirmed Census matches, confirmed Census no-matches, or PO Boxes/missing streets. When the US Census Batch Geocoder fails transiently (HTTP 5xx/timeout), use ZCTA centroids in-memory for the current run only so the next run retries Census.
- **Docker build**: the image builds the SPA and deploys it at run time, so keep `npm --prefix web ci`, the pinned `wrangler@4.14.0`, and `build_zcta.py --download --strict`.
- **Networks come from clinicians and from organizations**: CMS gives some networks (Medi-Cal among them) only through OrganizationAffiliation, per organization and without a location. They apply to every location where the organization's clinicians work (`location_orgs`), not only to those listed under it.
- **Plan and network names are messy**: over a third of CMS's networks have no locations, and many share one name. `drop_empty_networks()` leaves the empty ones out of the published `plans.json` (the snapshot's copy keeps them), and `groupByLabel()` in `web/src/data/reference.ts` combines entries with the same name and payer, so one choice can stand for several network ids. Suggestions are ranked by facilities in view (`networkCounts()` in `web/src/static/store.ts`), because clinicians who work in several states put faraway networks on local listings; that count must use the same filters as `search()`. Most plans (Humana, UnitedHealthcare, most of Aetna) name no network with providers; `plans.json` keeps their names as `unlinked` so the plan box can say so instead of showing nothing. Aetna, Kaiser and some others name networks by internal codes: `INSURERS` in `ingest/static_site.py` turns each insurer's networks into one choice with its own count file, because summing per-network counts would count shared listings repeatedly. To add an insurer, add a row there; its key appears in shared links (`?insurer=aetna`), so never rename one.

### Frontend SPA & MapLibre GL JS
- **Unwrapped longitudes & animation events**: MapLibre's `getBounds()` and `getCenter()` return unwrapped longitudes when panning past `±180°`—always wrap them into `[-180, 180]`. Pass `{ programmatic: true }` via MapLibre's `eventData` parameter rather than a mutable boolean flag (interrupted animations emit `moveend` synchronously inside `flyTo()`).
- **Dots never cover each other**: about two thirds of CMS's locations share their coordinates with others (suites, hospital departments; up to 1,653 at one point), so `layoutPins()` in `web/src/components/pinLayout.ts` packs them side by side, 1 px apart, and uses a numbered circle where they would end up over 90 m away (never from zoom 17 on). Offsets are in pixels for one view, so `mapView.ts` redoes the layout when the zoom, rotation or tilt changes. Dots are icons, not a circle layer, because only icons can be offset one by one; use `dotsAt()` and `dotLngLat()` for hit tests and popups, not the feature's own coordinates.
- **URL param & startup fault tolerance**: `Number("") === 0` (Null Island) and out-of-range `lat` crashes `new maplibregl.Map(...)`—always validate and clamp numeric URL params (`urlState.ts`), and catch per-file JSON errors inside `ReferenceDataStore.loadAll()` so a missing static file never bricks `bootstrap()`.
- **OpenFreeMap attribution & overlay layout**: `https://tiles.openfreemap.org/styles/liberty` embeds OpenFreeMap + OpenStreetMap attribution in its style JSON—do not duplicate `customAttribution`. Keep desktop `.facility-drawer` `bottom >= 38px` and `.map-floating-top` at `top: 56px; left: 14px;`; on mobile (`<= 900px`), use `100dvh`, scrollable `.sidebar`, and `position: fixed` full-screen `.facility-drawer`. The GitHub ribbon covers the page's top-left 102px triangle, so above 900px the topbar and the first field label are padded around it; below that it is hidden.
- **npm 12+ install scripts**: Platform binaries (`@esbuild/*`, and `@cloudflare/workerd-*` for `npm run preview`) install via `optionalDependencies`; if an environment blocks postinstall scripts and fails to find a binary, approve `esbuild` and `workerd` explicitly.

---

## 3. Fast Verification Loop

Run these before committing any change:

```bash
# 1. Typecheck and build the SPA, then run the Python tests
npm run typecheck
npm run build:web
python3 -m pytest ingest/tests/test_pipeline.py -v

# 2. Build the whole site from the sample release and open it at http://localhost:8788
npm run ingest:sample
npm run preview
```

`npm run ingest:sample` rewrites the tracked `web/public/data/plans.json`; restore it with `git checkout web/public/data/plans.json`. `npm --prefix web run dev` alone has no listings, because the data files only exist in a built site.

### Quick Guide to Key Files

| Task | Files to touch |
| --- | --- |
| Add a layperson term or NUCC specialty | `scripts/specialty_thesaurus.yaml` -> run `python3 scripts/build_thesaurus.py` |
| Change what is read from the CMS files | `ingest/transform.py`, `ingest/manifest.py`, `ingest/sample_data.py` |
| Change the data files, search or filters | `ingest/static_site.py`, `web/src/static/store.ts` |
| Change clinician rosters or name search | `web/src/static/cmsApi.ts`, `web/src/directory.ts` |
| Change map styling / clustering / drawer / a11y | `web/src/components/mapView.ts`, `web/src/components/facilityDrawer.ts`, `web/src/main.ts`, `web/src/style.css` |
| Change when a release is rebuilt or deployed | `ingest/main.py`, `ingest/pages_deploy.py` |
| Update social preview card / favicons | `web/public/og-preview.png`, `web/public/favicon.svg`, `web/index.html` |
| Update Cloud Build / Cloud Run Job image | `cloudbuild.yaml`, `ingest/Dockerfile`, `README.md` |
| Change progress output | `scripts/ingest_progress.py` (matches log lines of `ingest/`) |
