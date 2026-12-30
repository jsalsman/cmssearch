# CMS Provider Finder (`cmssearch`)

A production-ready **Find a Doctor / Hospital** web application backed by the [CMS National Provider Directory (NPD)](https://directory.cms.gov/downloads) public use files.

- **Live site**: `https://cmssearch.pages.dev`, static files on Cloudflare Pages (free plan)
- **Coverage**: about 2.7 million locations nationwide, with organizations, specialties, insurance networks and plans
- **Ingest**: Google Cloud Run Job (Python 3.12 + DuckDB) that turns each CMS release into about 13,000 JSON files
- **Clinicians**: rosters and clinician-name search come live from the public [CMS FHIR API](https://directory.cms.gov/fhir)
- **Map**: MapLibre GL JS + OpenFreeMap Liberty vector tiles (zero API keys required)

There is no database and no server code. The map, the filters and facility search run in the visitor's browser.

---

## Architecture & Repository Layout

```text
cmssearch/
├── scripts/
│   ├── build_zcta.py             # Builds static US Census ZCTA centroids -> web/public/data/zcta.json
│   ├── specialty_thesaurus.yaml  # Git-tracked layperson/condition -> NUCC taxonomy code mappings
│   ├── build_thesaurus.py        # Builds web/public/data/specialties.json + ingest specialty lookup
│   ├── run_full_ingest.sh        # Starts a Cloud Run execution in the background
│   └── ingest_progress.py        # Follows an execution's logs and prints progress and an ETA
├── ingest/
│   ├── Dockerfile                # Multi-stage Cloud Run Job image (Python 3.12 + DuckDB + built SPA + Wrangler)
│   ├── requirements.txt          # Python dependencies
│   ├── config.py                 # Defaults, environment variables & deterministic 53-bit IDs
│   ├── storage.py                # GCS auto-discovery (`<project>-cmssearch-state`) + local fallback
│   ├── manifest.py               # CMS NPD manifest discovery and file downloads
│   ├── region.py                 # Optional limit to counties or ZIP codes
│   ├── sample_data.py            # Realistic HL7 FHIR US NDH .ndjson.zst generator for --sample mode
│   ├── geocode.py                # Persistent Parquet geocode cache + US Census Batch Geocoder + ZCTA fallback
│   ├── transform.py              # Streaming zstd NDJSON -> DuckDB normalization -> Parquet snapshot + plans.json
│   ├── static_site.py            # Snapshot -> map tiles, filter and name-search files (formats documented here)
│   ├── pages_deploy.py           # Creates the 'cmssearch' Pages project if needed & deploys the site
│   ├── main.py                   # CLI entrypoint
│   └── tests/test_pipeline.py    # End-to-end pytest suite
├── web/
│   ├── public/
│   │   ├── og-preview.png        # 1200x630 Open Graph / Twitter preview card image
│   │   ├── favicon.svg           # Vector healthcare map-pin favicon (+ PNG / Apple touch icons)
│   │   └── data/                 # Static zcta.json, specialties.json, plans.json
│   └── src/                      # Vite + TypeScript + MapLibre GL JS SPA
│       ├── directory.ts          # Everything the UI asks for: listings, details, rosters, name search
│       └── static/               # Data file reader (store.ts) and CMS FHIR API client (cmsApi.ts)
├── AGENTS.md                     # Concise architectural notes & pitfalls for humans and LLMs
└── package.json                  # Monorepo scripts
```

### How the Site Works

- Names, organizations, addresses, phones, specialties, networks and plans are in the files. A city view downloads about 1 MB; zoomed-out views show approximate totals per area.
- The results list puts locations with clinicians or specialties first, nearest first within each group. About 73% of CMS locations list neither; they stay on the map and at the end of the list.
- Clinician rosters and clinician-name search are requested from CMS by the visitor's browser. If the CMS API is down, only those parts are missing. What a visitor types in the name box is therefore sent to CMS.
- Specialties come from each clinician's role at a location or, where CMS lists none there, from the clinician's own record (`Practitioner.qualification`).
- Cloudflare Pages does not charge for or limit requests for static files. The free plan allows 20,000 files per site.

---

## 1. Initial Deployment on Google Cloud Run Jobs (Zero Extra Env Vars)

The Cloud Run Job sets up **everything** using **only** two Google Cloud Secret Manager secrets:

| Container Env Var | Secret Manager Secret | Version |
| --- | --- | --- |
| `CLOUDFLARE_API_TOKEN` | `cf-api-token` | `latest` |
| `CLOUDFLARE_ACCOUNT_ID` | `cf-account-id` | `latest` |

The Cloudflare API token needs one Account-level permission: **Cloudflare Pages: Edit**.

### What Each Run Does

1. **Check for a new release**: reads the CMS NPD manifest behind `https://directory.cms.gov/downloads`. If that release is already published, the run ends with status `0` in seconds.
2. **Transform**: streams the `.ndjson.zst` files through memory-bounded DuckDB and looks up missing coordinates with the US Census Batch Geocoder, falling back to the center of the ZIP code.
3. **Build**: writes the map tiles, filter files and name-search files, and adds them to the built SPA. Every release is rebuilt in full.
4. **Deploy**: creates the `cmssearch` Cloudflare Pages project if needed and publishes the site.

The first run takes about an hour, most of it geocoding about 371,000 addresses. Results are cached in Google Cloud Storage, so later runs only look up new addresses.

The job keeps its state, the geocode cache and the latest snapshot in `gs://<your-gcp-project-id>-cmssearch-state`, which it creates if its service account may (`roles/storage.admin`; for an existing bucket passed as `GCS_BUCKET=<your-bucket>`, `roles/storage.objectAdmin` is enough). Without a bucket the job still works, but every run downloads, geocodes and deploys everything again.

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
  --task-timeout=14400s \
  --max-retries=1 \
  --set-secrets="CLOUDFLARE_API_TOKEN=cf-api-token:latest,CLOUDFLARE_ACCOUNT_ID=cf-account-id:latest"

# 6. Trigger the initial deployment & ingest run now
gcloud run jobs execute cmssearch-npd-ingest \
  --project="$GCP_PROJECT_ID" \
  --region="$GCP_REGION" \
  --wait
```

> **Quick sanity test before the full 2.9 GB release:**
> This publishes a small sample to `https://sample.cmssearch.pages.dev` in a minute or two. Keep the branch setting: without it, the sample would replace the live site and stay there until CMS publishes a new release.
> ```bash
> gcloud run jobs execute cmssearch-npd-ingest \
>   --project="$GCP_PROJECT_ID" \
>   --region="$GCP_REGION" \
>   --args="--sample" \
>   --update-env-vars="CLOUDFLARE_PAGES_BRANCH=sample" \
>   --wait
> ```

For the long first full run, `scripts/run_full_ingest.sh` starts step 6 under `nohup` (gcloud output goes to `logs/ingest-<timestamp>.log`), and `python3 scripts/ingest_progress.py [--save logs/container.log]` polls the execution's Cloud Logging entries every 20 seconds, printing new log lines, the current phase, and a phase-based ETA.

### Option B: Deploy via Google Cloud Console UI

1. Build & push the image once using step 3 above (`cloudbuild.yaml`), or connect this GitHub repo to Cloud Build targeting `cloudbuild.yaml`.
2. Open **Cloud Run -> Jobs -> Create Job**:
   - **Container image URL**: `<region>-docker.pkg.dev/<project-id>/cmssearch/ingest:latest`
   - **Job name**: `cmssearch-npd-ingest`
   - **Capacity**: `16 GiB` memory, `4` vCPU, **Task timeout**: `14400` seconds (the first run geocodes about 371,000 addresses and takes about an hour; later ones are shorter), **Max retries**: `1`
   - **Variables & Secrets -> Reference a secret** (only these two entries):
     - `CLOUDFLARE_API_TOKEN` -> Secret `cf-api-token`, Version `latest`
     - `CLOUDFLARE_ACCOUNT_ID` -> Secret `cf-account-id`, Version `latest`
3. Click **Create** and then **Execute** to publish `https://cmssearch.pages.dev`.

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

### Preview a Release, or Publish Again

`CLOUDFLARE_PAGES_BRANCH` publishes one execution to a preview address, here `https://preview.cmssearch.pages.dev`, and leaves the live site alone:

```bash
gcloud run jobs execute cmssearch-npd-ingest \
  --project="$GCP_PROJECT_ID" \
  --region="$GCP_REGION" \
  --update-env-vars="CLOUDFLARE_PAGES_BRANCH=preview"
```

The live site is then published again by the next normal run, from the stored snapshot and without downloading anything. That is also how to publish a change to the web app before CMS has a new release: rebuild the image (step 3 above), run a preview, then run the job without the branch setting. Otherwise the job skips a release it has already published. `--args="--force"` processes the CMS files again as well.

### Optional: Limit the Site to a Region

Set `INGEST_COUNTY_FIPS` (comma-separated 5-digit county FIPS codes) or `INGEST_ZIP5_FILTER` (comma-separated ZIP codes) on the job. Counties resolve to ZIP codes through the Census 2020 ZCTA-to-county relationship file; a ZIP code that spans counties goes to the one with most of its land. Only those locations are kept and geocoded, along with the organizations, networks and plans they use, and the map opens on the region.

```bash
# Santa Clara County, CA
gcloud run jobs update cmssearch-npd-ingest \
  --project="$GCP_PROJECT_ID" \
  --region="$GCP_REGION" \
  --update-env-vars=INGEST_COUNTY_FIPS=06085
```

Changing or removing the limit republishes the site on the next run. gcloud splits `--update-env-vars` on commas, so a list needs its delimiter syntax: `--update-env-vars='^;^INGEST_ZIP5_FILTER=94301,94303'`.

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

# 3. Build the SPA
npm run build:web

# 4. Ingest the sample release and build the whole site into ingest/.sample_work/static_dist
npm run ingest:sample

# 5. Serve it on http://localhost:8788
npm run preview
```

### Tests & Typechecking

```bash
# Typecheck the SPA
npm run typecheck

# Run the ingest, geocoding and site build tests
python3 -m pytest ingest/tests/test_pipeline.py -v
```

---

## Data Attribution & Disclaimers

- **Provider Data**: [CMS National Provider Directory (NPD)](https://directory.cms.gov/downloads) public use files (HL7 FHIR US NDH). Network data in the CMS NPD preview release is partial; always confirm in-network coverage directly with the provider or insurer.
- **Map & Vector Tiles**: Map data &copy; [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors; vector tiles by [OpenFreeMap](https://openfreemap.org).

---

## License

The code is released under the [MIT License](LICENSE). Provider data and map data keep their own terms, listed above.
