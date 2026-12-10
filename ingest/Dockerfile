# Multi-stage Dockerfile for Google Cloud Run Job: CMS NPD Periodic Diff Ingest + Pages Deploy
# Build from repository root:
#   gcloud builds submit --config=cloudbuild.yaml --substitutions=_IMAGE_URI="${IMAGE_URI}" .
#   # or locally:
#   docker build -f ingest/Dockerfile -t cmssearch-ingest .

# Stage 1: Build static Vite SPA bundle (including OG preview card, favicons, and static data)
FROM node:22-bookworm-slim AS web-builder
WORKDIR /app

COPY package.json ./
COPY web/package.json web/package-lock.json ./web/
RUN npm --prefix web ci

COPY web/ ./web/
RUN npm --prefix web run build

# Stage 2: Runtime container (Python 3.12 + DuckDB + Wrangler for Cloudflare Pages + Functions deploy)
FROM python:3.12-slim AS runtime

# Keep DuckDB memory_limit conservative (6GB on 16GiB Cloud Run) because /tmp is in-memory tmpfs
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DUCKDB_MEMORY_LIMIT=6GB \
    DUCKDB_THREADS=4 \
    INGEST_WORK_DIR=/tmp/cmssearch-work \
    CLOUDFLARE_D1_DATABASE_NAME=cmssearch \
    CLOUDFLARE_PAGES_PROJECT_NAME=cmssearch

# Install Node.js 22 and pinned Wrangler for Cloudflare Pages deployment
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      gnupg \
    && mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
       | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" \
       > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update && apt-get install -y --no-install-recommends nodejs \
    && npm install -g wrangler@4.14.0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY ingest/requirements.txt ./ingest/requirements.txt
RUN pip install --no-cache-dir -r ingest/requirements.txt

COPY scripts/ ./scripts/
COPY ingest/ ./ingest/
COPY migrations/ ./migrations/
COPY functions/ ./functions/
COPY wrangler.toml ./wrangler.toml
COPY --from=web-builder /app/web/dist ./web/dist
COPY web/public/data/ ./web/public/data/

# Rebuild specialty lookup & full US Census ZCTA centroids inside the image
RUN python3 scripts/build_thesaurus.py \
    && python3 scripts/build_zcta.py --download --strict \
    && mkdir -p web/dist/data \
    && cp web/public/data/zcta.json web/dist/data/zcta.json \
    && cp web/public/data/specialties.json web/dist/data/specialties.json

ENTRYPOINT ["python3", "-m", "ingest.main"]
