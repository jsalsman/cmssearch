#!/usr/bin/env python3
"""Poll Cloud Run Job logs for a cmssearch ingest execution; print progress and an ETA every N seconds.

Usage:
    python3 scripts/ingest_progress.py                      # newest execution of cmssearch-npd-ingest
    python3 scripts/ingest_progress.py cmssearch-npd-ingest-abc12 --interval 20 --save logs/container.log

Needs GCP_PROJECT_ID and GCP_REGION (or --project/--region) and an authenticated gcloud. Stdlib only.

The ETA is phase-based. Phases not yet reached use the rough priors below; the current phase uses its
observed rate (resources ingested, Census batches, D1 API calls), so the estimate tightens as the run
proceeds. The D1 call count is estimated from the transform's table counts and ROW_BYTES.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

JOB = "cmssearch-npd-ingest"

# Share of download+ingest time per CMS NPD resource, proportional to uncompressed size in the
# 2026-12-09 directory.cms.gov manifest (parsing dominates; 03-Endpoint is not ingested).
RESOURCE_WEIGHTS = {
    "01-Organization": 0.101,
    "02-Location": 0.037,
    "04-HealthcareService": 0.009,
    "05-InsurancePlan": 0.001,
    "06-Practitioner": 0.415,
    "07-PractitionerRole": 0.376,
    "08-OrganizationAffiliation": 0.061,
}

# Rough SQL-literal bytes per upserted row; used only to estimate the number of D1 API calls.
ROW_BYTES = {
    "organizations": 100,
    "locations": 300,
    "practitioners": 130,
    "location_practitioners": 60,
    "specialties": 60,
    "location_specialties": 30,
    "insurance_plans": 150,
    "networks": 120,
    "plan_networks": 30,
    "location_networks": 30,
    "name_fts_source": 400,
    "_rtree": 90,
}
# Mirrors ingest defaults: D1_BATCH_SIZE rows/statement, 45 KB statements, 60 KB / 20 statements per call.
D1_BATCH_ROWS, D1_STMT_BYTES, D1_CALL_BYTES, D1_CALL_STMTS = 200, 45_000, 60_000, 20

PRIOR = {
    "ingest_s": 60 * 60,  # all 7 downloads (~3.1 GB) + DuckDB stream ingest (~41 GB uncompressed)
    "geocode_fraction": 0.14,  # 2026-12-09 release: 376k of 2.69M Location records lack a position
    "geocode_batch_s": 20.0,  # seconds per 1,000-address Census batch
    "export_s": 5 * 60,  # geocode summary -> Parquet export / plans.json
    "d1_calls": 60_000,  # used until table counts are known
    "d1_calls_per_s": 2.5,
    "finish_s": 5 * 60,  # snapshot upload to GCS + Pages deploy
}
PHASES = ["ingest", "geocode", "export", "d1", "finish"]
PHASE_LABEL = {
    "start": "starting",
    "ingest": "download + ingest",
    "geocode": "geocoding",
    "export": "export snapshot",
    "d1": "D1 sync",
    "finish": "snapshot upload + site build + Pages deploy",
    "done": "done",
}

RE_INGESTED = re.compile(r"Stream-ingested (\S+): (\d+) projected rows")
RE_TABLE_COUNTS = re.compile(r"Transform complete\. Table counts: (\{.*\})")


def parse_ts(raw: str) -> datetime:
    s = raw.strip().replace("+00:00", "").rstrip("Z")
    if "." in s:
        head, frac = s.split(".", 1)
        s = f"{head}.{(frac + '000000')[:6]}"
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def fmt_dur(seconds: float | None) -> str:
    if seconds is None or seconds != seconds:
        return "?"
    seconds = max(0, int(seconds))
    return str(timedelta(seconds=seconds))


def gcloud_json(args: list[str]) -> object:
    out = subprocess.run(["gcloud", *args, "--format=json"], check=True, capture_output=True, text=True).stdout
    return json.loads(out or "null")


def estimate_d1_calls(counts: dict[str, int]) -> int:
    total = 0
    for tbl, rows in counts.items():
        b = ROW_BYTES.get(tbl, 100)
        per_stmt = max(1, min(D1_BATCH_ROWS, D1_STMT_BYTES // b))
        if tbl == "name_fts_source":  # FTS batches go out as their own atomic DELETE+INSERT call
            total += math.ceil(rows / per_stmt)
            continue
        per_call = max(1, min(D1_CALL_STMTS, D1_CALL_BYTES // (per_stmt * b)))
        total += math.ceil(rows / (per_stmt * per_call))
    locs = counts.get("locations", 0)
    rt_stmt = max(1, min(D1_BATCH_ROWS, D1_STMT_BYTES // ROW_BYTES["_rtree"]))
    total += math.ceil(locs / (rt_stmt * max(1, D1_CALL_BYTES // (rt_stmt * ROW_BYTES["_rtree"]))))
    return total


@dataclass
class State:
    attempt: int = 0
    phase: str = "start"
    started: dict[str, datetime] = field(default_factory=dict)
    resources_done: dict[str, int] = field(default_factory=dict)
    location_rows: int | None = None
    census_calls: int = 0
    table_counts: dict[str, int] | None = None
    d1_calls: int = 0
    d1_skipped: bool = False
    static: bool = False  # SITE_MODE=static: no D1 phase
    failed: bool = False
    manifest_checked: bool = False

    def enter(self, phase: str, ts: datetime) -> None:
        self.phase = phase
        self.started.setdefault(phase, ts)

    def feed(self, line: str, ts: datetime) -> None:
        if "Site mode: static" in line:
            self.static = self.d1_skipped = True
        elif "Checking CMS NPD manifest" in line or "Running in --sample mode" in line:
            self.manifest_checked = True
        elif "Manifest release_date=" in line:
            self.enter("ingest", ts)
        elif m := RE_INGESTED.search(line):
            self.enter("ingest", ts)
            self.resources_done[m.group(1)] = int(m.group(2))
            if m.group(1) == "02-Location":
                self.location_rows = int(m.group(2))
            if len(self.resources_done) == len(RESOURCE_WEIGHTS):
                self.enter("geocode", ts)
        elif "geocoding.geo.census.gov" in line and "HTTP Request" in line:
            self.enter("geocode", ts)
            self.census_calls += 1
        elif "Geocoding summary:" in line:
            self.enter("export", ts)
        elif m := RE_TABLE_COUNTS.search(line):
            try:
                self.table_counts = {str(k): int(v) for k, v in ast.literal_eval(m.group(1)).items()}
            except (ValueError, SyntaxError):
                pass
            self.enter("finish" if self.static else "d1", ts)
        elif "Rebuilding the static site from stored snapshot" in line:
            self.enter("finish", ts)
        elif "D1 already holds release" in line:
            self.d1_skipped = True
            self.enter("finish", ts)
        elif self.phase == "d1" and "HTTP Request: POST" in line and "/d1/database/" in line:
            self.d1_calls += 1
        elif "D1 sync complete" in line or "Resuming Cloudflare Pages deployment only" in line:
            self.enter("finish", ts)
        elif (
            "Ingest run succeeded" in line
            or "Static site run succeeded" in line
            or "already synced and deployed; exiting" in line
            or "is already deployed; exiting" in line
        ):
            self.enter("done", ts)
        elif "Traceback (most recent call last)" in line or "Container called exit(1)" in line:
            self.failed = True

    # ---- ETA ----
    def _geocode_batches_est(self) -> int:
        rows = self.location_rows or 50_000
        return max(1, math.ceil(rows * PRIOR["geocode_fraction"] / 1000))

    def _d1_calls_est(self) -> int:
        return estimate_d1_calls(self.table_counts) if self.table_counts else PRIOR["d1_calls"]

    def remaining(self, phase: str, now: datetime) -> float:
        current = phase == self.phase
        t_in = (now - self.started[phase]).total_seconds() if current and phase in self.started else 0.0
        if phase == "ingest":
            done_w = sum(RESOURCE_WEIGHTS.get(k, 0.0) for k in self.resources_done)
            if current and done_w > 0:
                return t_in / done_w * (1 - done_w)
            return max(60.0, PRIOR["ingest_s"] - t_in)
        if phase == "geocode":
            est = max(self._geocode_batches_est(), self.census_calls + 1)
            per = t_in / self.census_calls if current and self.census_calls >= 3 else PRIOR["geocode_batch_s"]
            return (est - self.census_calls) * per
        if phase == "export":
            return max(30.0, PRIOR["export_s"] - t_in)
        if phase == "d1":
            if self.d1_skipped:
                return 0.0
            est = max(self._d1_calls_est(), self.d1_calls + 1)
            rate = self.d1_calls / t_in if current and self.d1_calls >= 20 and t_in > 0 else PRIOR["d1_calls_per_s"]
            return (est - self.d1_calls) / rate
        if phase == "finish":
            return max(30.0, PRIOR["finish_s"] - t_in)
        return 0.0

    def eta_seconds(self, now: datetime) -> float | None:
        if self.phase == "done":
            return 0.0
        if self.failed:
            return None
        start_idx = PHASES.index(self.phase) if self.phase in PHASES else 0
        return sum(self.remaining(p, now) for p in PHASES[start_idx:])

    def detail(self) -> str:
        if self.failed:
            return "attempt failed (see traceback above); waiting for retry or completion"
        if self.phase == "start":
            return "checking CMS manifest" if self.manifest_checked else "starting up"
        if self.phase == "ingest":
            pending = [k for k in RESOURCE_WEIGHTS if k not in self.resources_done]
            return f"{len(self.resources_done)}/{len(RESOURCE_WEIGHTS)} resources; now {pending[0] if pending else '-'}"
        if self.phase == "geocode":
            return f"Census batches {self.census_calls}/<= ~{self._geocode_batches_est()}"
        if self.phase == "d1":
            est = self._d1_calls_est()
            pct = 100.0 * self.d1_calls / est if est else 0.0
            return f"D1 calls {self.d1_calls}/~{est} ({min(pct, 99.9):.1f}%)"
        return ""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("execution", nargs="?", help="execution name (default: newest execution of the job)")
    ap.add_argument("--project", default=os.environ.get("GCP_PROJECT_ID"))
    ap.add_argument("--region", default=os.environ.get("GCP_REGION"))
    ap.add_argument("--job", default=JOB)
    ap.add_argument("--interval", type=float, default=20.0)
    ap.add_argument("--save", help="append every container log line to this file")
    args = ap.parse_args()
    if not args.project or not args.region:
        ap.error("set GCP_PROJECT_ID and GCP_REGION or pass --project/--region")
    loc = [f"--project={args.project}", f"--region={args.region}"]

    name = args.execution
    if not name:
        rows = gcloud_json(
            ["run", "jobs", "executions", "list", f"--job={args.job}", *loc,
             "--sort-by=~metadata.creationTimestamp", "--limit=1"]
        )
        if not rows:
            print("No executions found.", file=sys.stderr)
            return 1
        name = rows[0]["metadata"]["name"]
    print(f"Watching execution {name} (every {args.interval:.0f}s; Ctrl-C to stop watching)")

    save = open(args.save, "a", encoding="utf-8") if args.save else None
    seen: set[str] = set()
    state = State()
    since: datetime | None = None
    run_start: datetime | None = None
    base_filter = (
        'resource.type="cloud_run_job" AND '
        f'labels."run.googleapis.com/execution_name"="{name}"'
    )

    try:
        while True:
            desc = gcloud_json(["run", "jobs", "executions", "describe", name, *loc]) or {}
            status = desc.get("status", {}) if isinstance(desc, dict) else {}
            if run_start is None and status.get("startTime"):
                run_start = parse_ts(status["startTime"])

            # Pull new log entries (re-read a 2-minute overlap for late-arriving entries; dedupe by insertId)
            while True:
                flt = base_filter
                if since is not None:
                    flt += f' AND timestamp>="{(since - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}"'
                entries = gcloud_json(
                    ["logging", "read", flt, f"--project={args.project}", "--order=asc", "--limit=2000"]
                ) or []
                fresh = [e for e in entries if e.get("insertId") not in seen]
                for e in fresh:
                    seen.add(e.get("insertId", ""))
                    ts = parse_ts(e["timestamp"])
                    since = ts if since is None or ts > since else since
                    attempt = int((e.get("labels") or {}).get("run.googleapis.com/task_attempt", "0") or 0)
                    if attempt > state.attempt:
                        if state.phase != "start" or state.failed or state.manifest_checked:
                            print(f"--- task retry: attempt {attempt} started; resetting progress ---")
                        state = State(attempt=attempt)
                    elif attempt < state.attempt:
                        continue
                    text = e.get("textPayload") or json.dumps(e.get("jsonPayload") or "")
                    for line in text.splitlines():
                        state.feed(line, ts)
                        if save:
                            save.write(f"{e['timestamp']} {line}\n")
                        noisy = "httpx: HTTP Request" in line and " 200 OK" in line
                        if not noisy and line.strip():
                            print(f"  | {line[:300]}")
                if save:
                    save.flush()
                if len(entries) < 2000 or not fresh:
                    break

            now = datetime.now(timezone.utc)
            done = bool(status.get("completionTime"))
            end = parse_ts(status["completionTime"]) if done else now
            elapsed = (end - run_start).total_seconds() if run_start else None
            succeeded = int(status.get("succeededCount") or 0) > 0
            failed_n = int(status.get("failedCount") or 0)
            label = PHASE_LABEL.get(state.phase, state.phase)
            idx = PHASES.index(state.phase) + 1 if state.phase in PHASES else (len(PHASES) if state.phase == "done" else 0)
            eta = state.eta_seconds(now)
            eta_txt = (
                f"ETA {fmt_dur(eta)} (~{(datetime.now() + timedelta(seconds=eta)).strftime('%H:%M')} local)"
                if eta is not None and not done else ""
            )
            detail = state.detail()
            print(
                f"[{datetime.now():%H:%M:%S}] attempt {state.attempt} | elapsed {fmt_dur(elapsed)} | "
                f"phase {idx}/{len(PHASES)} {label}" + (f" | {detail}" if detail else "") + (f" | {eta_txt}" if eta_txt else ""),
                flush=True,
            )
            if done:
                verdict = "SUCCEEDED" if succeeded else f"FAILED (failedCount={failed_n})"
                print(f"Execution {name} finished: {verdict} after {fmt_dur(elapsed)}")
                if state.table_counts and state.phase == "done" and not state.static:
                    print(f"(D1 call estimate was ~{estimate_d1_calls(state.table_counts)}; actual counted {state.d1_calls})")
                return 0 if succeeded else 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nStopped watching (the Cloud Run execution keeps running).")
        return 130
    finally:
        if save:
            save.close()


if __name__ == "__main__":
    sys.exit(main())
