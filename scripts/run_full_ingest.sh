#!/usr/bin/env bash
# Start the full CMS NPD ingest Cloud Run Job execution in the background (nohup),
# logging gcloud's stdout/stderr to logs/ingest-<timestamp>.log.
#
# Usage:
#   scripts/run_full_ingest.sh                     # normal full run
#   scripts/run_full_ingest.sh --args="--force"    # extra flags are passed to `gcloud run jobs execute`
#
# Then watch progress with:
#   python3 scripts/ingest_progress.py
set -euo pipefail

: "${GCP_PROJECT_ID:?set GCP_PROJECT_ID}"
: "${GCP_REGION:?set GCP_REGION}"
JOB="${JOB:-cmssearch-npd-ingest}"

cd "$(dirname "$0")/.."
mkdir -p logs
ts="$(date +%Y%m%d-%H%M%S)"
log="logs/ingest-${ts}.log"

nohup gcloud run jobs execute "$JOB" \
  --project="$GCP_PROJECT_ID" \
  --region="$GCP_REGION" \
  --wait \
  "$@" >"$log" 2>&1 </dev/null &

pid=$!
echo "$pid" > logs/ingest.pid
ln -sfn "$(basename "$log")" logs/ingest-latest.log
echo "Started gcloud (pid $pid); output -> $log"
echo "Progress: python3 scripts/ingest_progress.py"
echo "Note: killing pid $pid only stops the local waiter, not the Cloud Run execution."
