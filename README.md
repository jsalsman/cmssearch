# CMS Provider Finder (`cmssearch`)

A production-ready **Find a Doctor / Hospital** web application backed by the [CMS National Provider Directory (NPD)](https://directory.cms.gov/downloads) public use files.

- **Live site**: `https://cmssearch.pages.dev` (Cloudflare Pages + Pages Functions)
- **Database**: Cloudflare D1 (`cmssearch`) with SQLite R*Tree spatial index + FTS5 name search
- **Ingest & Sync**: Google Cloud Run Job (Python 3.12 + DuckDB streaming `.ndjson.zst` diff pipeline)
- **Map**: MapLibre GL JS + OpenFreeMap Liberty vector tiles (zero API keys required)

---

## Architecture & Repository Layout

```text
cmssearch/
├── migrations/
│   └── 0001_init.sql             # Cloudflare D1 schema: normalized tables, R*Tree, FTS5, covering indexes
├── scripts/
│   ├── build_zcta.py             # Builds static US Census ZCTA centroids -> web/public/data/zcta.json
│   ├── specialty_thesaurus.yaml  # Git-tracked layperson/condition -> NUCC taxonomy code mappings
│   └── build_thesaurus.py        # Builds web/public/data/specialties.json + ingest lookup + D1 SQL seed
├── ingest/
│   ├── Dockerfile                # Multi-stage Cloud Run Job image (Python 3.12 + DuckDB + built SPA + Wrangler)
│   ├── requirements.txt          # Python dependencies
│   ├── config.py                 # Zero-config defaults (D1 'cmssearch', Pages 'cmssearch') & deterministic 53-bit IDs
│   ├── storage.py                # GCS auto-discovery (`<project>-cmssearch-state`) + local fallback
│   ├── manifest.py               # CMS NPD manifest JSON discovery & checksum check
│   ├── sample_data.py            # Realistic HL7 FHIR US NDH .ndjson.zst generator for --sample mode
│   ├── geocode.py                # Persistent Parquet geocode cache + US Census Batch Geocoder + ZCTA fallback
│   ├── transform.py              # Streaming zstd NDJSON -> DuckDB normalization & plans.json export
│   ├── diff_and_sync.py          # D1 auto-discovery/schema bootstrap, Parquet diffing, rate-limited D1 API sync
│   ├── pages_deploy.py           # Auto-creates/binds 'cmssearch' Pages project & deploys SPA + Pages Functions
│   ├── static_site.py            # SITE_MODE=static: quadtree tiles, filter and name-search files (no database)
│   ├── main.py                   # CLI entrypoint
│   └── tests/test_pipeline.py    # End-to-end pytest suite
├── functions/
│   ├── _lib/                     # Shared D1 types, Haversine math, release-date-keyed Cache-Control headers
│   └── api/
│       ├── bbox.ts               # GET /api/bbox (R*Tree + covering specialty/network joins + Haversine sort)
│       ├── location/[id].ts      # GET /api/location/:id (facility details, networks/plans, practitioner roster)
│       ├── search.ts             # GET /api/search (FTS5 name_fts prefix search with BM25 ranking)
│       └── meta.ts               # GET /api/meta (active CMS NPD release date from release_meta)
├── web/
│   ├── public/
│   │   ├── og-preview.png        # 1200x630 Open Graph / Twitter preview card image
│   │   ├── favicon.svg           # Vector healthcare map-pin favicon (+ PNG / Apple touch icons)
│   │   └── data/                 # Static zcta.json, specialties.json, plans.json
│   └── src/                      # Vite + TypeScript + MapLibre GL JS SPA
│       ├── directory.ts          # Picks the data source: D1 API, or static files + live CMS API
│       └── static/               # Static file reader (store.ts) and CMS FHIR API client (cmsApi.ts)
├── wrangler.toml                 # Cloudflare Pages (`cmssearch`) + D1 (`cmssearch`) configuration
├── AGENTS.md                     # Concise architectural notes & pitfalls for humans and LLMs
└── package.json                  # Monorepo scripts
```

---

## 1. Initial Deployment on Google Cloud Run Jobs (Zero Extra Env Vars)

The Cloud Run Job is designed to bootstrap **everything** from scratch using **only** your two existing Google Cloud Secret Manager secrets — no extra environment variables or manual Cloudflare setup required:

| Container Env Var | Secret Manager Secret | Version |
| --- | --- | --- |
| `CLOUDFLARE_API_TOKEN` | `cf-api-token` | `latest` |
| `CLOUDFLARE_ACCOUNT_ID` | `cf-account-id` | `latest` |

### Required Cloudflare API Token Permissions (`cf-api-token`)

Ensure your `cf-api-token` secret has these two Account-level permissions:

| Scope | Resource | Permission | Purpose |
| --- | --- | --- | --- |
| Account | **D1** | **Edit** | Auto-create/locate `cmssearch` D1 database, bootstrap schema, apply batched SQL diffs |
| Account | **Cloudflare Pages** | **Edit** | Auto-create/bind `cmssearch` Pages project and deploy `web/dist` + `functions/` to `cmssearch.pages.dev` |

### What Happens Automatically on the First Cloud Run Job Execution

1. **D1 Bootstrap**: Looks up Cloudflare D1 database `cmssearch` by name (creates it if absent) and idempotently applies `migrations/0001_init.sql`.
2. **State & Diff Check**: Checks the CMS NPD manifest at `https://directory.cms.gov/downloads`. If the Cloud Run service account has GCS access, it automatically uses (or creates) `gs://<your-gcp-project-id>-cmssearch-state` for Parquet snapshots and the geocode cache; otherwise it falls back cleanly to checking `release_meta` directly in D1 so unchanged releases still exit `0` with no extra setup.
3. **Stream & Sync**: Streams the `.ndjson.zst` files through memory-bounded DuckDB, geocodes missing addresses via US Census Batch Geocoder + ZCTA fallback, diffs against the prior snapshot, applies batched upserts/deletes to D1, and updates `release_meta` last.
4. **Cloudflare Pages Deploy**: Ensures the `cmssearch` Cloudflare Pages project exists with its `DB -> cmssearch` D1 binding configured, copies the fresh `plans.json` and `release_meta.json`, and runs `wrangler pages deploy` to publish both the SPA (including OG/Twitter card assets & favicons) and all `/api/*` Pages Functions live at `https://cmssearch.pages.dev`.

### Option A: Deploy via `gcloud` CLI

```bash
export GCP_PROJECT_ID="$(gcloud config get-value project)"
export GCP_REGION="us-central1"

# 1. Enable Cloud Run, Artifact Registry, Cloud Build, and Cloud Scheduler (one-time)
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  cloudscheduler.googleapis.com \
  secretmanager.googleapis.com \
  --project="$GCP_PROJECT_ID"

# 2. Create an Artifact Registry repository (one-time)
gcloud artifacts repositories create cmssearch \
  --repository-format=docker \
  --location="$GCP_REGION" \
  --project="$GCP_PROJECT_ID"

# 3. Build and push the container image from the repo root using cloudbuild.yaml
export IMAGE_URI="${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT_ID}/cmssearch/ingest:latest"
gcloud builds submit \
  --project="$GCP_PROJECT_ID" \
  --config=cloudbuild.yaml \
  --substitutions="_IMAGE_URI=${IMAGE_URI}" \
  .

# 4. Ensure the Cloud Run Job service account can read cf-api-token and cf-account-id
export PROJECT_NUMBER="$(gcloud projects describe "$GCP_PROJECT_ID" --format='value(projectNumber)')"
export DEFAULT_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
for SECRET in cf-api-token cf-account-id; do
  gcloud secrets add-iam-policy-binding "$SECRET" \
    --project="$GCP_PROJECT_ID" \
    --member="serviceAccount:${DEFAULT_SA}" \
    --role="roles/secretmanager.secretAccessor"
done

# 5. Deploy the Cloud Run Job with ONLY your two existing secrets
gcloud run jobs deploy cmssearch-npd-ingest \
  --project="$GCP_PROJECT_ID" \
  --region="$GCP_REGION" \
  --image="$IMAGE_URI" \
  --cpu=4 \
  --memory=16Gi \
  --task-timeout=86400s \
  --max-retries=1 \
  --set-secrets="CLOUDFLARE_API_TOKEN=cf-api-token:latest,CLOUDFLARE_ACCOUNT_ID=cf-account-id:latest"

# 6. Trigger the initial deployment & ingest run now
gcloud run jobs execute cmssearch-npd-ingest \
  --project="$GCP_PROJECT_ID" \
  --region="$GCP_REGION" \
  --wait
```

> **Quick sanity test on Cloud Run before ingesting the full 2.9 GB release:**
> You can test the full end-to-end Cloud Run -> Cloudflare D1 -> `cmssearch.pages.dev` pipeline in ~20 seconds by passing `--args="--sample,--force"` on a one-off execution:
> ```bash
> gcloud run jobs execute cmssearch-npd-ingest \
>   --region="$GCP_REGION" \
>   --args="--sample,--force" \
>   --wait
> ```
> Then execute normally (without `--args`) to ingest the full live CMS NPD release!

For the long first full run, `scripts/run_full_ingest.sh` starts step 6 under `nohup` (gcloud output goes to `logs/ingest-<timestamp>.log`), and `python3 scripts/ingest_progress.py [--save logs/container.log]` polls the execution's Cloud Logging entries every 20 seconds, printing new log lines, the current phase, and a phase-based ETA.

### Option B: Deploy via Google Cloud Console UI

1. Build & push the image once using step 3 above (`cloudbuild.yaml`), or connect this GitHub repo to Cloud Build targeting `cloudbuild.yaml`.
2. Open **Cloud Run -> Jobs -> Create Job**:
   - **Container image URL**: `<region>-docker.pkg.dev/<project-id>/cmssearch/ingest:latest`
   - **Job name**: `cmssearch-npd-ingest`
   - **Capacity**: `16 GiB` memory, `4` vCPU, **Task timeout**: `86400` seconds (the first full load geocodes ~376k addresses and inserts every row at <= 3.5 D1 requests/s; later daily runs are incremental and much shorter), **Max retries**: `1`
   - **Variables & Secrets -> Reference a secret** (only these two entries):
     - `CLOUDFLARE_API_TOKEN` -> Secret `cf-api-token`, Version `latest`
     - `CLOUDFLARE_ACCOUNT_ID` -> Secret `cf-account-id`, Version `latest`
3. Click **Create** and then **Execute** to run the initial bootstrap and publish `https://cmssearch.pages.dev`.

### Schedule Daily Manifest Checks (Cloud Scheduler)

```bash
export PROJECT_NUMBER="$(gcloud projects describe "$GCP_PROJECT_ID" --format='value(projectNumber)')"
export DEFAULT_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"

# Allow the scheduler to invoke the Cloud Run Job
gcloud run jobs add-iam-policy-binding cmssearch-npd-ingest \
  --project="$GCP_PROJECT_ID" \
  --region="$GCP_REGION" \
  --member="serviceAccount:${DEFAULT_SA}" \
  --role="roles/run.invoker"

# Check CMS NPD daily at 07:00 Eastern (exits cleanly with status 0 in seconds when unchanged)
gcloud scheduler jobs create http cmssearch-npd-daily \
  --project="$GCP_PROJECT_ID" \
  --location="$GCP_REGION" \
  --schedule="0 7 * * *" \
  --time-zone="America/New_York" \
  --uri="https://${GCP_REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${GCP_PROJECT_ID}/jobs/cmssearch-npd-ingest:run" \
  --http-method=POST \
  --oauth-service-account-email="$DEFAULT_SA"
```

*(Optional)* If you want persistent GCS Parquet diffs & geocoding cache under a custom bucket name instead of the auto-created `gs://<project-id>-cmssearch-state`, grant `roles/storage.objectAdmin` to your Cloud Run Job service account or pass `GCS_BUCKET=<your-bucket>`.

### Optional: Limit the Ingest to a Region (Fits D1's Free Tier)

The nationwide release (~2.7M locations, ~7.6M practitioners) writes far more rows than the Workers Free plan's 100,000 D1 rows written per day. To serve one area instead, set `INGEST_COUNTY_FIPS` (comma-separated 5-digit county FIPS codes) or `INGEST_ZIP5_FILTER` (comma-separated ZIPs) on the job. Counties resolve to ZIP codes through the Census 2020 ZCTA-to-county relationship file (a ZCTA spanning counties goes to the county with most of its land). Only in-scope locations are kept and geocoded, and practitioners, organizations, networks and plans are pruned to those the locations reference. The map opens on the region by default.

```bash
# Santa Clara County, CA
gcloud run jobs update cmssearch-npd-ingest \
  --project="$GCP_PROJECT_ID" \
  --region="$GCP_REGION" \
  --update-env-vars=INGEST_COUNTY_FIPS=06085
```

The scope is folded into the manifest hash, so changing it (or removing it with `--remove-env-vars=INGEST_COUNTY_FIPS`) forces a full re-sync on the next run. One-off runs can pass `--args="--county-fips,06085"` instead.

Even one county can exceed 100,000 rows written (D1 counts every index entry), so on Workers Free split the first load with `INGEST_INITIAL_LOAD_PIECES`. The first run downloads and transforms the release, saves its snapshot to GCS, and loads the first piece; each later run (the daily schedule, for example) finishes the next piece from that snapshot before it checks CMS for anything new, and the last piece completes the release. Pieces are cumulative and balanced by estimated rows written, and each holds whole locations with their practitioners, networks, map and search rows, so the site works for part of the area from the first run.

`D1_ROWS_WRITTEN_BUDGET` (about 85000) is a safety net: when a run reaches it, or D1 itself reports the free tier's daily limit, the sync pauses with what it has written, exits 0 (no Cloud Run retry), and the next run after 00:00 UTC resumes the same piece, skipping rows D1 already holds. gcloud splits `--update-env-vars` on commas, so use its `^;^` delimiter syntax for ZIP lists:

```bash
# Palo Alto + Mountain View, CA (~205k rows written): three daily pieces of ~69k on Workers Free
gcloud run jobs update cmssearch-npd-ingest \
  --project="$GCP_PROJECT_ID" \
  --region="$GCP_REGION" \
  --update-env-vars='^;^INGEST_ZIP5_FILTER=94301,94303,94304,94306,94040,94041,94043;INGEST_INITIAL_LOAD_PIECES=3;D1_ROWS_WRITTEN_BUDGET=85000'
```

---

### Optional: Nationwide Static Site (No Database, No Hosting Cost)

With `SITE_MODE=static` the job publishes the whole directory as static JSON files on Cloudflare Pages instead of loading D1. Pages does not charge for or limit static requests on the free plan, and this mode deploys no Pages Functions. About 2.7M locations come to roughly 13,000 files (the free plan allows 20,000 per site), and a city view downloads under 1 MB.

- Names, organizations, addresses, phones, specialties, networks and plans are in the files, so the map, the filters and facility search need no server. Zoomed-out views show approximate totals per area.
- The results list puts locations with clinicians or specialties first, nearest first within each group. About 73% of CMS locations list neither; they stay on the map and at the end of the list.
- Clinician rosters and clinician-name search come live from the public CMS FHIR API (`https://directory.cms.gov/fhir`), called from the visitor's browser. If it is down, only those parts are missing. What a visitor types in the name box is therefore sent to CMS.
- Specialties are also read from each clinician's own record (`Practitioner.qualification`), because most CMS roles do not list any. D1 mode still uses only the role.
- The first run geocodes about 376,000 addresses through the free Census service, which takes about two hours. Results are cached in GCS, so later runs only look up new addresses.
- To update the site, each new CMS release is rebuilt in full; there is no diff.

Try it on a preview URL first. This overrides the settings for one execution and leaves the job and the live site alone:

```bash
gcloud run jobs execute cmssearch-npd-ingest --project="$GCP_PROJECT_ID" --region="$GCP_REGION" \
  --update-env-vars="SITE_MODE=static,INGEST_ZIP5_FILTER=,CLOUDFLARE_PAGES_BRANCH=national"
```

The preview is at `https://national.cmssearch.pages.dev`. To make it the live site, switch the job over and run it again; while CMS is still on the same release, it redeploys the stored snapshot without downloading:

```bash
gcloud run jobs update cmssearch-npd-ingest --project="$GCP_PROJECT_ID" --region="$GCP_REGION" \
  --remove-env-vars=INGEST_ZIP5_FILTER,INGEST_INITIAL_LOAD_PIECES,D1_ROWS_WRITTEN_BUDGET \
  --update-env-vars=SITE_MODE=static
```

To go back, set `SITE_MODE=d1` and restore the region variables. D1 itself is never touched in static mode. Run it locally with `python3 -m ingest.main --sample --site-mode static --skip-pages-deploy` after `npm run build:web`; the site is written to `static_dist` in the work directory.

---

## 2. Local Development Quickstart

### Prerequisites

- Node.js 22+ and npm
- Python 3.12+

### Run Locally with Sample Data

```bash
# 1. Install dependencies
npm install
npm --prefix web install
python3 -m pip install -r ingest/requirements.txt

# 2. Build static reference data (ZCTA centroids + NUCC specialty thesaurus)
npm run refdata

# 3. Apply D1 schema migration locally
npm run db:migrate:local

# 4. Run sample ingest (streams sample .ndjson.zst -> DuckDB -> local D1 SQLite + web/public/data/plans.json)
npm run ingest:sample

# 5. Build the SPA
npm run build:web

# 6. Start Cloudflare Pages Functions + static SPA locally on http://localhost:8788
npm run dev:pages
```

### Tests & Typechecking

```bash
# Typecheck Cloudflare Pages Functions + Vite SPA
npm run typecheck

# Run Python ingest, diffing, geocoding, and EXPLAIN QUERY PLAN tests
python3 -m pytest ingest/tests/test_pipeline.py -v
```

---

## 3. Verify D1 Query Plans (`EXPLAIN QUERY PLAN`)

```bash
# Base bounding-box query
npx wrangler d1 execute cmssearch --local --command "
EXPLAIN QUERY PLAN
SELECT l.id, l.name, l.lat, l.lon
FROM locations_rtree rt
JOIN locations l ON l.id = rt.id
WHERE rt.min_lat >= 42.2 AND rt.max_lat <= 42.5
  AND rt.min_lon >= -71.3 AND rt.max_lon <= -70.9
LIMIT 401;
"

# Bounding-box + specialty_ids + network_ids
npx wrangler d1 execute cmssearch --local --command "
EXPLAIN QUERY PLAN
SELECT l.id, l.name, l.lat, l.lon
FROM locations_rtree rt
JOIN locations l ON l.id = rt.id
WHERE rt.min_lat >= 42.2 AND rt.max_lat <= 42.5
  AND rt.min_lon >= -71.3 AND rt.max_lon <= -70.9
  AND EXISTS (SELECT 1 FROM location_specialties ls WHERE ls.specialty_id IN (6, 7) AND ls.location_id = l.id)
  AND EXISTS (SELECT 1 FROM location_networks ln WHERE ln.network_id IN (1, 2) AND ln.location_id = l.id)
LIMIT 401;
"
```

Expected query plan stages (zero full table scans, zero temp B-trees):
- `SCAN rt VIRTUAL TABLE INDEX 2:D0B1D2B3` (`locations_rtree`)
- `SEARCH l USING INTEGER PRIMARY KEY (rowid=?)`
- `SEARCH ls EXISTS USING COVERING INDEX sqlite_autoindex_location_specialties_1 (location_id=? AND specialty_id=?)`
- `SEARCH ln EXISTS USING COVERING INDEX sqlite_autoindex_location_networks_1 (location_id=? AND network_id=?)`

---

## 4. Optional Manual Deployment via Wrangler CLI

If you want to push a frontend or API-only update from your workstation without running the Cloud Run ingest job, first ensure `database_id` in `wrangler.toml` is set to your real `cmssearch` D1 UUID (run `npx wrangler d1 list` to look it up; the committed `00000000-...` placeholder is for local Wrangler D1 only):

```bash
npx wrangler login
npm run build:web
npx wrangler pages deploy web/dist --project-name=cmssearch --branch=main
```

---

## Data Attribution & Disclaimers

- **Provider Data**: [CMS National Provider Directory (NPD)](https://directory.cms.gov/downloads) public use files (HL7 FHIR US NDH). Network data in the CMS NPD preview release is partial; always confirm in-network coverage directly with the provider or insurer.
- **Map & Vector Tiles**: Map data &copy; [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors; vector tiles by [OpenFreeMap](https://openfreemap.org).

---

## License

The code is released under the [MIT License](LICENSE). Provider data and map data keep their own terms, listed above.
