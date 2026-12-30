"""End-to-end tests for the CMS NPD ingest, diffing, geocoding, and D1 SQLite query plans."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ingest.config import REPO_ROOT
from ingest.main import parse_args, run_pipeline
from scripts.build_thesaurus import build_thesaurus
from scripts.build_zcta import build_zcta


def _init_sqlite_from_migration(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        for mig in sorted((REPO_ROOT / "migrations").glob("*.sql")):
            con.executescript(mig.read_text(encoding="utf-8"))
    finally:
        con.close()


def _latest_snapshot_dir(state_dir: Path) -> Path:
    d1_state = json.loads((state_dir / "state" / "d1_manifest.json").read_text(encoding="utf-8"))
    return state_dir / d1_state["snapshot_prefix"]


def test_reference_builders(tmp_path: Path) -> None:
    zcta_out = tmp_path / "zcta.json"
    z_res = build_zcta(out_path=zcta_out)
    assert z_res["count"] >= 100
    z_data = json.loads(zcta_out.read_text(encoding="utf-8"))
    assert "02114" in z_data
    assert z_data["02114"][2] == "Boston"

    web_spec = tmp_path / "specialties.json"
    ingest_spec = tmp_path / "specialty_lookup.json"
    sql_spec = tmp_path / "specialties_seed.sql"
    s_res = build_thesaurus(web_out=web_spec, ingest_out=ingest_spec, sql_out=sql_spec)
    assert s_res["specialties_count"] >= 50
    assert s_res["concepts_count"] >= 20
    bundle = json.loads(web_spec.read_text(encoding="utf-8"))
    eye_concepts = [c for c in bundle["concepts"] if "eye doctor" in c["synonyms"]]
    assert len(eye_concepts) == 1
    assert set(eye_concepts[0]["specialty_ids"]) == {6, 7}


def test_sample_ingest_diff_and_query_plans(tmp_path: Path, monkeypatch) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "test_d1.sqlite"
    _init_sqlite_from_migration(db_path)

    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(work_dir))

    # 1. Initial sample ingest
    args = parse_args(
        [
            "--sample",
            "--skip-pages-deploy",
            "--local-d1-sqlite",
            str(db_path),
            "--release-date",
            "2026-12-02",
        ]
    )
    assert run_pipeline(args) == 0

    con = sqlite3.connect(str(db_path))
    try:
        loc_count = con.execute("SELECT COUNT(*) FROM locations").fetchone()[0]
        rtree_count = con.execute("SELECT COUNT(*) FROM locations_rtree").fetchone()[0]
        fts_count = con.execute("SELECT COUNT(*) FROM name_fts").fetchone()[0]
        assert loc_count == 20  # 21 raw minus 1 inactive
        assert rtree_count == 20
        assert fts_count == 20

        # Inactive org & inactive location were excluded
        assert con.execute("SELECT COUNT(*) FROM organizations WHERE id = 'org-inactive'").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM locations WHERE fhir_id = 'loc-closed'").fetchone()[0] == 0

        # Missing coordinates resolved via ZCTA fallback
        cambridge = con.execute(
            "SELECT lat, lon FROM locations WHERE fhir_id = 'loc-cambridge-dental'"
        ).fetchone()
        assert cambridge is not None and 42.3 < cambridge[0] < 42.4 and -71.2 < cambridge[1] < -71.0

        # OrganizationAffiliation network rolled up to location_networks (MGH -> net-cigna-oap)
        mgh_cigna = con.execute(
            """
            SELECT COUNT(*)
            FROM location_networks ln
            JOIN locations l ON l.id = ln.location_id
            JOIN networks n ON n.id = ln.network_id
            WHERE l.fhir_id = 'loc-mgh-main' AND n.fhir_id = 'net-cigna-oap'
            """
        ).fetchone()[0]
        assert mgh_cigna == 1

        # Org-level OrganizationAffiliation without explicit location rolled up to BWH
        bwh_medicare = con.execute(
            """
            SELECT COUNT(*)
            FROM location_networks ln
            JOIN locations l ON l.id = ln.location_id
            JOIN networks n ON n.id = ln.network_id
            WHERE l.fhir_id = 'loc-bwh-main' AND n.fhir_id = 'net-medicare-all'
            """
        ).fetchone()[0]
        assert bwh_medicare == 1

        # Release metadata updated
        meta = con.execute("SELECT release_date FROM release_meta WHERE id = 1").fetchone()
        assert meta == ("2026-12-02",)

        # Verify EXPLAIN QUERY PLAN uses R*Tree + covering indexes
        plan_base = " ".join(
            r[3]
            for r in con.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT l.id, l.name
                FROM locations_rtree rt
                JOIN locations l ON l.id = rt.id
                WHERE rt.min_lat >= 42.0 AND rt.max_lat <= 42.5
                  AND rt.min_lon >= -71.3 AND rt.max_lon <= -70.9
                """
            ).fetchall()
        )
        assert "VIRTUAL TABLE INDEX" in plan_base
        assert "INTEGER PRIMARY KEY" in plan_base

        plan_spec_net = " ".join(
            r[3]
            for r in con.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT l.id, l.name
                FROM locations_rtree rt
                JOIN locations l ON l.id = rt.id
                WHERE rt.min_lat >= 42.0 AND rt.max_lat <= 42.5
                  AND rt.min_lon >= -71.3 AND rt.max_lon <= -70.9
                  AND EXISTS (
                    SELECT 1 FROM location_specialties ls
                    WHERE ls.specialty_id IN (6, 7) AND ls.location_id = l.id
                  )
                  AND EXISTS (
                    SELECT 1 FROM location_networks ln
                    WHERE ln.network_id IN (1, 2) AND ln.location_id = l.id
                  )
                """
            ).fetchall()
        )
        assert "VIRTUAL TABLE INDEX" in plan_spec_net
        assert "COVERING INDEX" in plan_spec_net
    finally:
        con.close()

    # 2. Second run with same release_date & checksums exits early with status 0 (no-op)
    assert run_pipeline(args) == 0

    # 3. Third run with new release_date diffs cleanly against previous Parquet snapshot
    args_v2 = parse_args(
        [
            "--sample",
            "--skip-pages-deploy",
            "--local-d1-sqlite",
            str(db_path),
            "--release-date",
            "2026-12-09",
        ]
    )
    assert run_pipeline(args_v2) == 0
    con = sqlite3.connect(str(db_path))
    try:
        meta2 = con.execute("SELECT release_date FROM release_meta WHERE id = 1").fetchone()
        assert meta2 == ("2026-12-09",)
    finally:
        con.close()


def test_parent_updates_preserve_foreign_key_children(tmp_path: Path, monkeypatch) -> None:
    """Updating an organization name or location phone must NOT cascade-delete child junctions or null org_id."""
    import duckdb

    from ingest.config import IngestConfig
    from ingest.diff_and_sync import apply_diff_to_d1
    from ingest.manifest import ReleaseManifest

    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "fk_test.sqlite"
    _init_sqlite_from_migration(db_path)

    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(work_dir))

    args_v1 = parse_args(
        ["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-02"]
    )
    assert run_pipeline(args_v1) == 0

    prev_snap = _latest_snapshot_dir(state_dir)
    new_snap = tmp_path / "mutated_snap"
    new_snap.mkdir()
    for p in prev_snap.glob("*.parquet"):
        (new_snap / p.name).write_bytes(p.read_bytes())

    # Mutate ONLY parent tables (rename org-mgh, change loc-mgh-main phone) leaving junctions unchanged
    dcon = duckdb.connect(":memory:")
    try:
        dcon.execute(
            f"COPY (SELECT id, CASE WHEN id='org-mgh' THEN 'Mass General Renamed' ELSE name END AS name, type "
            f"FROM read_parquet('{(prev_snap / 'organizations.parquet').as_posix()}')) "
            f"TO '{(new_snap / 'organizations.parquet').as_posix()}' (FORMAT PARQUET);"
        )
        dcon.execute(
            f"COPY (SELECT id, fhir_id, name, address, city, state, zip, "
            f"CASE WHEN fhir_id='loc-mgh-main' THEN '(617) 726-9999' ELSE phone END AS phone, "
            f"lat, lon, org_id, provider_type, accepting_new_patients, practitioner_count, primary_specialty "
            f"FROM read_parquet('{(prev_snap / 'locations.parquet').as_posix()}')) "
            f"TO '{(new_snap / 'locations.parquet').as_posix()}' (FORMAT PARQUET);"
        )
    finally:
        dcon.close()

    cfg = IngestConfig.from_env()
    cfg.local_d1 = True
    cfg.local_d1_sqlite_path = db_path
    manifest_v2 = ReleaseManifest(release_date="2026-12-09", manifest_hash="mutated-hash-v2")
    summary = apply_diff_to_d1(new_snap, prev_snap, manifest_v2, cfg)

    assert summary["tables"]["organizations"]["upserts"] == 1
    assert summary["tables"]["locations"]["upserts"] == 1
    assert summary["tables"]["location_specialties"]["upserts"] == 0
    assert summary["tables"]["location_networks"]["upserts"] == 0
    assert summary["tables"]["location_practitioners"]["upserts"] == 0

    con = sqlite3.connect(str(db_path))
    try:
        mgh = con.execute(
            "SELECT id, phone, org_id FROM locations WHERE fhir_id = 'loc-mgh-main'"
        ).fetchone()
        assert mgh is not None
        loc_id, phone, org_id = mgh
        assert phone == "(617) 726-9999"
        assert org_id == "org-mgh"
        assert con.execute("SELECT COUNT(*) FROM location_specialties WHERE location_id = ?", (loc_id,)).fetchone()[0] == 6
        assert con.execute("SELECT COUNT(*) FROM location_networks WHERE location_id = ?", (loc_id,)).fetchone()[0] == 6
        assert con.execute("SELECT COUNT(*) FROM location_practitioners WHERE location_id = ?", (loc_id,)).fetchone()[0] == 3
    finally:
        con.close()


def test_reconcile_without_prior_snapshot_deletes_removed_rows(tmp_path: Path, monkeypatch) -> None:
    """Without a prior Parquet snapshot (ephemeral Cloud Run without GCS), removed locations/junctions are purged from D1."""
    import duckdb

    from ingest.config import IngestConfig
    from ingest.diff_and_sync import apply_diff_to_d1
    from ingest.manifest import ReleaseManifest

    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "reconcile_test.sqlite"
    _init_sqlite_from_migration(db_path)

    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(work_dir))

    args_v1 = parse_args(
        ["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-02"]
    )
    assert run_pipeline(args_v1) == 0

    prev_snap = _latest_snapshot_dir(state_dir)
    new_snap = tmp_path / "pruned_snap"
    new_snap.mkdir()
    for p in prev_snap.glob("*.parquet"):
        (new_snap / p.name).write_bytes(p.read_bytes())

    # Remove loc-boston-eye from v2 snapshot (locations + junctions + fts)
    dcon = duckdb.connect(":memory:")
    try:
        removed_id = dcon.execute(
            f"SELECT id FROM read_parquet('{(prev_snap / 'locations.parquet').as_posix()}') WHERE fhir_id='loc-boston-eye'"
        ).fetchone()[0]
        dcon.execute(
            f"COPY (SELECT * FROM read_parquet('{(prev_snap / 'locations.parquet').as_posix()}') WHERE id <> {removed_id}) "
            f"TO '{(new_snap / 'locations.parquet').as_posix()}' (FORMAT PARQUET);"
        )
        for jtbl in ("location_practitioners", "location_specialties", "location_networks", "name_fts_source"):
            dcon.execute(
                f"COPY (SELECT * FROM read_parquet('{(prev_snap / f'{jtbl}.parquet').as_posix()}') WHERE location_id <> {removed_id}) "
                f"TO '{(new_snap / f'{jtbl}.parquet').as_posix()}' (FORMAT PARQUET);"
            )
    finally:
        dcon.close()

    # Pass prev_snapshot_dir=None to simulate Cloud Run without persistent GCS
    cfg = IngestConfig.from_env()
    cfg.local_d1 = True
    cfg.local_d1_sqlite_path = db_path
    manifest_v2 = ReleaseManifest(release_date="2026-12-09", manifest_hash="reconcile-v2")
    summary = apply_diff_to_d1(new_snap, None, manifest_v2, cfg)

    assert summary["reconciled_from_d1"] is True
    assert summary["tables"]["locations"]["deletes"] == 1

    con = sqlite3.connect(str(db_path))
    try:
        assert con.execute("SELECT COUNT(*) FROM locations").fetchone()[0] == 19
        assert con.execute("SELECT COUNT(*) FROM locations_rtree").fetchone()[0] == 19
        assert con.execute("SELECT COUNT(*) FROM name_fts").fetchone()[0] == 19
        assert con.execute("SELECT COUNT(*) FROM locations WHERE fhir_id = 'loc-boston-eye'").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM name_fts WHERE name_fts MATCH '\"Beacon\"*'").fetchone()[0] == 0
    finally:
        con.close()


def test_resume_pages_deploy_after_partial_failure(tmp_path: Path, monkeypatch) -> None:
    """If D1 sync succeeds but Pages deployment fails, the next run resumes deployment instead of exiting early."""
    import pytest

    import ingest.main as main_mod

    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "resume_test.sqlite"
    _init_sqlite_from_migration(db_path)

    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(work_dir))

    deploy_calls = {"count": 0}

    def flaky_deploy(config, manifest):
        deploy_calls["count"] += 1
        if deploy_calls["count"] == 1:
            raise RuntimeError("Transient Cloudflare Pages 502 error")
        return {"skipped": False, "project": config.cloudflare_pages_project_name}

    monkeypatch.setattr(main_mod, "deploy_cloudflare_pages", flaky_deploy)

    args = parse_args(["--sample", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-02"])

    # Run 1: D1 sync succeeds, Pages deploy raises
    with pytest.raises(RuntimeError, match="Transient Cloudflare Pages 502"):
        run_pipeline(args)
    assert deploy_calls["count"] == 1

    # Verify D1 has release_date set, but pages_deployed_hash is still empty
    con = sqlite3.connect(str(db_path))
    try:
        row = con.execute("SELECT release_date, manifest_hash, pages_deployed_hash FROM release_meta WHERE id = 1").fetchone()
        assert row is not None and row[0] == "2026-12-02" and row[2] == ""
    finally:
        con.close()

    # Run 2: Retry MUST NOT exit early; resumes Pages deploy and records pages_deployed_hash
    assert run_pipeline(args) == 0
    assert deploy_calls["count"] == 2

    con = sqlite3.connect(str(db_path))
    try:
        row = con.execute("SELECT release_date, manifest_hash, pages_deployed_hash FROM release_meta WHERE id = 1").fetchone()
        assert row is not None and row[2] == row[1]
    finally:
        con.close()

    # Run 3: Now fully complete -> exits early without calling Pages deploy again
    assert run_pipeline(args) == 0
    assert deploy_calls["count"] == 2


def test_incomplete_manifest_rejected_before_transform(tmp_path: Path) -> None:
    """Incomplete or empty manifests must fail fast before writing snapshots or wiping D1."""
    import pytest

    from ingest.config import IngestConfig
    from ingest.manifest import ReleaseFile, ReleaseManifest, validate_manifest
    from ingest.storage import StateStore
    from ingest.transform import run_transform

    empty_manifest = ReleaseManifest(release_date="2026-12-02", manifest_hash="empty", files={})
    with pytest.raises(ValueError, match="Incomplete CMS NPD manifest"):
        validate_manifest(empty_manifest)

    partial_manifest = ReleaseManifest(
        release_date="2026-12-02",
        manifest_hash="partial",
        files={"01-Organization": [ReleaseFile(name="01-Organization.ndjson.zst", url="https://example.invalid/org.zst")]},
    )
    cfg = IngestConfig.from_env()
    cfg.work_dir = tmp_path / "work"
    store = StateStore(local_dir=tmp_path / "state")
    with pytest.raises(ValueError, match="02-Location"):
        run_transform(partial_manifest, cfg, store, tmp_path / "snap")


def test_stale_snapshot_mismatch_falls_back_to_reconciliation(tmp_path: Path, monkeypatch) -> None:
    """If D1 holds release B while persisted snapshot still has release A, release C reconciles against D1."""
    import ingest.main as main_mod
    from ingest.sample_data import generate_sample_release

    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "drift_test.sqlite"
    _init_sqlite_from_migration(db_path)

    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(work_dir))

    # Release A completes cleanly
    args_a = parse_args(["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-01"])
    assert run_pipeline(args_a) == 0

    # Simulate D1 advancing to release B (with an extra phantom row in D1) while state files still point to A
    con = sqlite3.connect(str(db_path))
    try:
        with con:
            con.execute("INSERT INTO organizations (id, name, type) VALUES ('org-phantom-b', 'Phantom B Clinic', 'prov');")
            con.execute(
                "INSERT INTO locations (id, fhir_id, name, address, city, state, zip, phone, lat, lon, org_id) "
                "VALUES (999999999, 'loc-phantom-b', 'Phantom B Location', '1 Main St', 'Boston', 'MA', '02114', '', 42.36, -71.06, 'org-phantom-b');"
            )
            con.execute("INSERT INTO locations_rtree (id, min_lat, max_lat, min_lon, max_lon) VALUES (999999999, 42.36, 42.36, -71.06, -71.06);")
            con.execute(
                "INSERT INTO name_fts (rowid, location_id, org_name, location_name, practitioner_names, city, state, zip) "
                "VALUES (999999999, 999999999, 'Phantom B Clinic', 'Phantom B Location', '', 'Boston', 'MA', '02114');"
            )
            con.execute("UPDATE release_meta SET release_date='2026-12-05', manifest_hash='hash-release-b', pages_deployed_hash='' WHERE id = 1;")
    finally:
        con.close()

    # Release C arrives: snapshot hash (A) != D1 hash (B), so main.py must reconcile against D1 and purge Phantom B!
    args_c = parse_args(["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-09"])
    monkeypatch.setattr(main_mod, "generate_sample_release", generate_sample_release)
    assert run_pipeline(args_c) == 0

    con = sqlite3.connect(str(db_path))
    try:
        assert con.execute("SELECT COUNT(*) FROM locations WHERE id = 999999999").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM locations_rtree WHERE id = 999999999").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM name_fts WHERE rowid = 999999999").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM organizations WHERE id = 'org-phantom-b'").fetchone()[0] == 0
        assert con.execute("SELECT release_date FROM release_meta WHERE id = 1").fetchone() == ("2026-12-09",)
    finally:
        con.close()


def test_specialties_seed_sql_preserves_location_specialties_with_fk_on(tmp_path: Path, monkeypatch) -> None:
    """Re-applying generated specialties_seed.sql with foreign keys enabled must not cascade-delete location_specialties."""
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "seed_fk.sqlite"
    _init_sqlite_from_migration(db_path)

    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(work_dir))

    args = parse_args(["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path)])
    assert run_pipeline(args) == 0

    seed_sql = (REPO_ROOT / "ingest" / "data" / "specialties_seed.sql").read_text(encoding="utf-8")
    assert "INSERT OR REPLACE" not in seed_sql
    assert "ON CONFLICT (id) DO UPDATE" in seed_sql

    con = sqlite3.connect(str(db_path))
    try:
        before = con.execute("SELECT COUNT(*) FROM location_specialties").fetchone()[0]
        assert before == 43
        con.execute("PRAGMA foreign_keys = ON;")
        con.executescript(seed_sql)
        after = con.execute("SELECT COUNT(*) FROM location_specialties").fetchone()[0]
        assert after == before
    finally:
        con.close()


def test_interrupted_sync_and_ghost_fts_rtree_reconciliation(tmp_path: Path, monkeypatch) -> None:
    """Interrupted sync (sync_in_progress=1) purges partial rows AND orphaned ghost FTS/R*Tree entries directly."""
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "interrupted_sync.sqlite"
    _init_sqlite_from_migration(db_path)

    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(work_dir))

    args_a = parse_args(["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-01"])
    assert run_pipeline(args_a) == 0

    # Simulate partial B write + an orphaned ghost FTS5/R*Tree row whose parent location was already deleted
    con = sqlite3.connect(str(db_path))
    try:
        with con:
            con.execute("INSERT INTO organizations (id, name, type) VALUES ('org-partial-b', 'Partial B Org', 'prov');")
            con.execute(
                "INSERT INTO locations (id, fhir_id, name, address, city, state, zip, phone, lat, lon, org_id) "
                "VALUES (888888888, 'loc-partial-b', 'Partial B Clinic', '2 Main St', 'Boston', 'MA', '02114', '', 42.36, -71.06, 'org-partial-b');"
            )
            con.execute("INSERT INTO locations_rtree (id, min_lat, max_lat, min_lon, max_lon) VALUES (888888888, 42.36, 42.36, -71.06, -71.06);")
            # Orphaned ghost row (777777777 is NOT in locations, only in name_fts and locations_rtree)
            con.execute("INSERT INTO locations_rtree (id, min_lat, max_lat, min_lon, max_lon) VALUES (777777777, 42.35, 42.35, -71.05, -71.05);")
            con.execute(
                "INSERT INTO name_fts (rowid, location_id, org_name, location_name, practitioner_names, city, state, zip) "
                "VALUES (777777777, 777777777, 'Ghost Org', 'Ghost Clinic', '', 'Boston', 'MA', '02114');"
            )
            con.execute("UPDATE release_meta SET sync_in_progress = 1 WHERE id = 1;")
    finally:
        con.close()

    args_c = parse_args(["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-09"])
    assert run_pipeline(args_c) == 0

    con = sqlite3.connect(str(db_path))
    try:
        assert con.execute("SELECT COUNT(*) FROM locations WHERE id = 888888888").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM locations_rtree WHERE id IN (888888888, 777777777)").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM name_fts WHERE rowid = 777777777").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM organizations WHERE id = 'org-partial-b'").fetchone()[0] == 0
        row = con.execute("SELECT release_date, sync_in_progress FROM release_meta WHERE id = 1").fetchone()
        assert row == ("2026-12-09", 0)
    finally:
        con.close()


def test_manifest_html_ignores_pwa_and_supports_shards_and_prefixes() -> None:
    """Verify PWA <link rel='manifest'> is ignored, separated names match longest resource, and shards aren't overwritten."""
    from ingest.manifest import (
        _canonical_resource_key,
        _discover_candidate_manifest_urls,
        parse_manifest_json,
        validate_manifest,
    )

    # Prefix ordering check
    assert _canonical_resource_key("organization_affiliation.ndjson.zst") == "08-OrganizationAffiliation"
    assert _canonical_resource_key("practitioner-role-part2.ndjson.zst") == "07-PractitionerRole"
    assert _canonical_resource_key("organization.ndjson.zst") == "01-Organization"

    # PWA manifest exclusion
    html_page = """
    <html><head>
      <link rel="manifest" href="/manifest.json" />
      <a href="/downloads/release-manifest.json?v=1&amp;sig=abc">Open manifest JSON</a>
    </head></html>
    """
    candidates = _discover_candidate_manifest_urls(html_page, "https://directory.cms.gov/downloads")
    assert all(not c.endswith("/manifest.json") for c in candidates)
    assert "https://directory.cms.gov/downloads/release-manifest.json?v=1&sig=abc" in candidates

    # Multi-shard preservation + presigned URL query stripping
    raw = {
        "release_date": "2026-12-02",
        "files": [
            {"url": "https://cdn.example/01-Organization.ndjson.zst?sig=1&amp;exp=9"},
            {"url": "https://cdn.example/02-Location.ndjson.zst?sig=2"},
            {"url": "https://cdn.example/04-HealthcareService.ndjson.zst?sig=4"},
            {"url": "https://cdn.example/05-InsurancePlan.ndjson.zst?sig=5"},
            {"url": "https://cdn.example/06-Practitioner.ndjson.zst?sig=6"},
            {"url": "https://cdn.example/07-PractitionerRole-part1.ndjson.zst?sig=7a"},
            {"url": "https://cdn.example/07-PractitionerRole-part2.ndjson.zst?sig=7b"},
            {"url": "https://cdn.example/08-OrganizationAffiliation.ndjson.zst?sig=8"},
        ],
    }
    manifest = parse_manifest_json(raw, "https://directory.cms.gov/downloads")
    validate_manifest(manifest)
    assert len(manifest.iter_files("07-PractitionerRole")) == 2
    assert manifest.iter_files("01-Organization")[0].name == "01-Organization.ndjson.zst"
    assert "&amp;" not in manifest.iter_files("01-Organization")[0].url


def test_d1_byte_budget_and_atomic_fts_batches() -> None:
    """Byte-budgeted statement builders must stay under D1's 100KB limit and pair FTS5 DELETE+INSERT."""
    from ingest.diff_and_sync import (
        D1_HARD_STATEMENT_CAP_BYTES,
        _iter_atomic_fts_upsert_batches,
        _iter_byte_bounded_upserts,
        TABLE_SPECS,
    )

    org_spec = next(s for s in TABLE_SPECS if s.name == "organizations")
    wide_rows = [(f"org-{i}", "A" * 5000, "prov") for i in range(15)]
    stmts = list(_iter_byte_bounded_upserts(org_spec, iter(wide_rows), max_rows=200, max_bytes=20_000))
    assert len(stmts) >= 4
    for sql, _cnt in stmts:
        assert len(sql.encode("utf-8")) <= 20_000
        assert len(sql.encode("utf-8")) < D1_HARD_STATEMENT_CAP_BYTES

    fts_rows = [(i + 1, "Hospital", f"Loc {i}", "Dr. Name | " * 400, "Boston", "MA", "02114") for i in range(6)]
    groups = list(_iter_atomic_fts_upsert_batches(iter(fts_rows), max_rows=200, max_bytes=15_000))
    assert len(groups) >= 2
    for group, _cnt in groups:
        assert len(group) == 2
        assert group[0].startswith("DELETE FROM name_fts WHERE rowid IN")
        assert group[1].startswith("INSERT INTO name_fts")
        assert len(group[1].encode("utf-8")) < D1_HARD_STATEMENT_CAP_BYTES


def test_d1_client_retry_after_and_no_4xx_retry(monkeypatch) -> None:
    """CloudflareD1Client honors Retry-After on 429, checks per-statement success, and does not retry HTTP 400."""
    import httpx
    import pytest

    from ingest.diff_and_sync import CloudflareD1Client

    sleeps: list[float] = []
    monkeypatch.setattr("ingest.diff_and_sync.time.sleep", lambda s: sleeps.append(s))

    req = httpx.Request("POST", "https://api.cloudflare.com/client/v4/accounts/acc/d1/database/db/query")
    responses = [
        httpx.Response(429, headers={"Retry-After": "3"}, text="rate limited", request=req),
        httpx.Response(200, json={"success": True, "result": [{"success": True, "results": []}]}, request=req),
    ]
    calls = {"n": 0}

    client = CloudflareD1Client("acc", "tok", "db", requests_per_second=100.0, max_retries=3)
    try:
        def fake_post(url, headers=None, json=None):
            calls["n"] += 1
            return responses.pop(0)

        monkeypatch.setattr(client._client, "post", fake_post)
        client.execute_sql("SELECT 1;")
        assert calls["n"] == 2
        assert any(abs(s - 3.0) < 0.01 for s in sleeps)

        # Permanent HTTP 400 must fail immediately on attempt 1 without retrying
        calls["n"] = 0
        monkeypatch.setattr(
            client._client,
            "post",
            lambda url, headers=None, json=None: (
                calls.__setitem__("n", calls["n"] + 1)
                or httpx.Response(400, text="bad sql", request=req)
            ),
        )
        with pytest.raises(httpx.HTTPStatusError):
            client.execute_sql("BAD SQL")
        assert calls["n"] == 1
    finally:
        client.close()


def test_geocoder_transient_census_error_does_not_poison_cache(tmp_path: Path, monkeypatch) -> None:
    """Transient Census API failures must use ephemeral ZCTA coords without caching 'zcta' permanently."""
    import duckdb
    import pyarrow.parquet as pq

    import ingest.geocode as geo_mod
    from ingest.storage import StateStore

    con = duckdb.connect(":memory:")
    try:
        con.execute(
            """
            CREATE TABLE raw_locations (
                address VARCHAR, city VARCHAR, state VARCHAR, zip VARCHAR,
                lat DOUBLE, lon DOUBLE, addr_key VARCHAR
            );
            """
        )
        key = geo_mod.normalize_address_key("55 Fruit St", "Boston", "MA", "02114")
        con.execute(
            "INSERT INTO raw_locations VALUES ('55 Fruit St', 'Boston', 'MA', '02114', NULL, NULL, ?)",
            [key],
        )

        def failing_census(client, chunk):
            raise RuntimeError("503 Service Unavailable")

        monkeypatch.setattr(geo_mod, "_call_census_batch_geocoder", failing_census)

        store = StateStore(local_dir=tmp_path / "state")
        stats = geo_mod.geocode_missing_locations(
            con=con,
            store=store,
            zcta_path=REPO_ROOT / "web" / "public" / "data" / "zcta.json",
            work_dir=tmp_path / "work",
            census_enabled=True,
        )
        assert stats["transient_zcta_fallback"] == 1
        assert stats["zcta_fallback"] == 0
        # Coordinates resolved in-memory for this run...
        row = con.execute("SELECT lat, lon FROM raw_locations").fetchone()
        assert row is not None and 42.3 < row[0] < 42.4
        # ...but NOT persisted into geocode_cache.parquet!
        cache_path = tmp_path / "state" / "cache" / "geocode_cache.parquet"
        assert not cache_path.exists() or len(pq.read_table(cache_path)) == 0
    finally:
        con.close()






def test_fetch_cms_manifest_from_spa_runtime_config(monkeypatch) -> None:
    """directory.cms.gov serves an Angular SPA: discover manifest.json via runtime config, keep file URLs on CMS."""
    import httpx

    import ingest.manifest as man

    spa_html = '<!doctype html><html><head><link rel="manifest" href="/manifest.json"></head><body><npdp-root></npdp-root></body></html>'
    files = {
        f"{key}.ndjson": {"compressed_bytes": 1000 + i, "original_bytes": 9000, "compression_ratio_pct": 90.0}
        for i, key in enumerate(man.REQUIRED_RESOURCES + ["03-Endpoint"])
    }
    manifest_body = {"compression_algorithm": "zstd", "generated_at": "2026-12-09", "files": files}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://directory.cms.gov/downloads":
            return httpx.Response(200, text=spa_html, headers={"content-type": "text/html"})
        if url == "https://directory.cms.gov/assets/runtime-config.json":
            return httpx.Response(200, json={"dataDownloadsManifestUrl": "/downloads/manifest.json"})
        if url == "https://directory.cms.gov/downloads/manifest.json":
            return httpx.Response(302, headers={"location": "https://bulk.s3.amazonaws.com/manifest.json?X-Amz-Signature=abc"})
        if url.startswith("https://bulk.s3.amazonaws.com/manifest.json"):
            return httpx.Response(200, json=manifest_body)
        return httpx.Response(404, text="not found")

    real_client = httpx.Client
    monkeypatch.setattr(
        man.httpx, "Client", lambda *a, **kw: real_client(*a, **{**kw, "transport": httpx.MockTransport(handler)})
    )

    m = man.fetch_cms_manifest("https://directory.cms.gov/downloads")
    assert m.release_date == "2026-12-09"
    assert set(m.files) == set(man.REQUIRED_RESOURCES)
    org = m.iter_files("01-Organization")[0]
    assert org.url == "https://directory.cms.gov/downloads/01-Organization.ndjson.zst"
    assert org.name == "01-Organization.ndjson.zst"
    assert org.size_bytes == 1000
    # A size change in any file must change the manifest hash (no per-file dates or checksums in this shape)
    files["02-Location.ndjson"]["compressed_bytes"] += 1
    assert man.fetch_cms_manifest("https://directory.cms.gov/downloads").manifest_hash != m.manifest_hash


def test_region_scope_parses_dominant_county_and_filters_transform(tmp_path: Path) -> None:
    """A ZIP/county scope keeps only in-scope locations and prunes national reference rows to what they use."""
    from ingest.config import IngestConfig
    from ingest.region import RegionScope, parse_county_zip5s
    from ingest.sample_data import generate_sample_release
    from ingest.storage import StateStore
    from ingest.transform import run_transform

    rel = (
        "OID_ZCTA5_20|GEOID_ZCTA5_20|NAMELSAD_ZCTA5_20|GEOID_COUNTY_20|NAMELSAD_COUNTY_20|AREALAND_PART\n"
        "1|95112|ZCTA5 95112|06085|Santa Clara County|9000\n"
        "2|94303|ZCTA5 94303|06081|San Mateo County|4000\n"
        "2|94303|ZCTA5 94303|06085|Santa Clara County|6000\n"
        "3|94025|ZCTA5 94025|06081|San Mateo County|8000\n"
        "3|94025|ZCTA5 94025|06085|Santa Clara County|10\n"
    )
    zips, names = parse_county_zip5s(rel, {"06085"})
    assert zips == {"95112", "94303"}  # 94025 is mostly San Mateo, so it stays out
    assert names == {"06085": "Santa Clara County"}

    manifest = generate_sample_release(tmp_path / "sample", release_date="2026-12-02")
    cfg = IngestConfig.from_env()
    cfg.sample_mode = True
    cfg.work_dir = tmp_path / "work"
    cfg.plans_web_out = tmp_path / "plans.json"
    cfg.web_dist_dir = tmp_path / "no-dist"
    cfg.region_scope = RegionScope(zip5s=frozenset({"02114"}), label="Beacon Hill test")
    store = StateStore(local_dir=tmp_path / "state")
    summary = run_transform(manifest, cfg, store, tmp_path / "snap")

    import duckdb

    con = duckdb.connect()
    try:
        snap = (tmp_path / "snap").as_posix()
        zips_seen = {r[0] for r in con.execute(f"SELECT DISTINCT zip FROM '{snap}/locations.parquet'").fetchall()}
        assert zips_seen == {"02114"}
        loc_ids = {r[0] for r in con.execute(f"SELECT fhir_id FROM '{snap}/locations.parquet'").fetchall()}
        assert loc_ids == {"loc-mgh-main", "loc-mgh-heart", "loc-boston-eye"}
        orphan_pracs = con.execute(
            f"SELECT COUNT(*) FROM '{snap}/practitioners.parquet' p "
            f"WHERE p.id NOT IN (SELECT practitioner_id FROM '{snap}/location_practitioners.parquet')"
        ).fetchone()[0]
        assert orphan_pracs == 0
        orgs = {r[0] for r in con.execute(f"SELECT id FROM '{snap}/organizations.parquet'").fetchall()}
        assert orgs <= {"org-mgh", "org-boston-eye"} and orgs
        orphan_nets = con.execute(
            f"SELECT COUNT(*) FROM '{snap}/networks.parquet' n "
            f"WHERE n.id NOT IN (SELECT network_id FROM '{snap}/location_networks.parquet')"
        ).fetchone()[0]
        assert orphan_nets == 0
    finally:
        con.close()
    assert summary["table_counts"]["locations"] == 3

    plans = json.loads((tmp_path / "plans.json").read_text(encoding="utf-8"))
    assert plans["region"]["label"] == "Beacon Hill test"
    assert 42.3 < plans["region"]["lat"] < 42.4 and -71.1 < plans["region"]["lon"] < -71.0


def test_cms_network_shapes_roll_up_to_locations(tmp_path: Path) -> None:
    """CMS NPD types networks as {"text": "ntwk"} and publishes practitioner network membership as roles with
    no location; both must still yield networks, plans and location_networks rows."""
    import duckdb
    import zstandard as zstd

    from ingest.config import IngestConfig
    from ingest.region import RegionScope
    from ingest.sample_data import NETWORK_REF_EXT, generate_sample_release
    from ingest.storage import StateStore
    from ingest.transform import run_transform

    manifest = generate_sample_release(tmp_path / "sample", release_date="2026-12-02")

    def append(key: str, records: list[dict]) -> None:
        path = manifest.iter_files(key)[0].local_path
        raw = zstd.ZstdDecompressor().stream_reader(path.open("rb")).read().decode("utf-8")
        raw = raw.rstrip("\n") + "\n" + "".join(json.dumps(r) + "\n" for r in records)
        path.write_bytes(zstd.ZstdCompressor().compress(raw.encode("utf-8")))

    append("01-Organization", [
        {"resourceType": "Organization", "id": "net-cms-text", "active": True,
         "type": [{"text": "ntwk"}], "name": "CMS Text-Typed Network"},
    ])
    append("05-InsurancePlan", [
        {"resourceType": "InsurancePlan", "id": "plan-cms", "status": "unknown", "name": "CMS Shape Plan",
         "ownedBy": {"reference": "Organization/payer-aetna"},
         "network": [{"reference": "Organization/net-cms-text"}]},
    ])
    append("07-PractitionerRole", [
        {"resourceType": "PractitionerRole", "id": "role-net-only", "active": True,
         "practitioner": {"reference": "Practitioner/prac-01"},
         "extension": [{"url": NETWORK_REF_EXT, "valueReference": {"reference": "Organization/net-cms-text"}}]},
    ])

    cfg = IngestConfig.from_env()
    cfg.sample_mode = True
    cfg.work_dir = tmp_path / "work"
    cfg.plans_web_out = tmp_path / "plans.json"
    cfg.web_dist_dir = tmp_path / "no-dist"
    cfg.region_scope = RegionScope(zip5s=frozenset({"02114"}), label="test")
    run_transform(manifest, cfg, StateStore(local_dir=tmp_path / "state"), tmp_path / "snap")

    snap = (tmp_path / "snap").as_posix()
    con = duckdb.connect()
    try:
        net = con.execute(
            f"SELECT id, payer_name FROM '{snap}/networks.parquet' WHERE fhir_id = 'net-cms-text'"
        ).fetchone()
        assert net is not None and net[1] == "Aetna"
        linked = con.execute(
            f"SELECT COUNT(*) FROM '{snap}/location_networks.parquet' ln "
            f"JOIN '{snap}/locations.parquet' l ON l.id = ln.location_id "
            f"WHERE l.fhir_id = 'loc-mgh-main' AND ln.network_id = {net[0]}"
        ).fetchone()[0]
        assert linked == 1
        assert con.execute(
            f"SELECT COUNT(*) FROM '{snap}/insurance_plans.parquet' WHERE fhir_id = 'plan-cms'"
        ).fetchone()[0] == 1
    finally:
        con.close()


def test_d1_client_write_budget_and_daily_limit_error(monkeypatch) -> None:
    """rows_written is summed from D1 meta; the budget and Cloudflare's free-tier daily-limit error
    both raise D1DailyLimitReached at once (no retry loop)."""
    import httpx
    import pytest

    from ingest.diff_and_sync import CloudflareD1Client, D1DailyLimitReached

    monkeypatch.setattr("ingest.diff_and_sync.time.sleep", lambda s: None)
    req = httpx.Request("POST", "https://api.cloudflare.com/client/v4/accounts/acc/d1/database/db/query")
    calls = {"n": 0}

    client = CloudflareD1Client("acc", "tok", "db", requests_per_second=100.0, max_retries=3, rows_written_budget=10)
    try:
        def ok(url, headers=None, json=None):
            calls["n"] += 1
            return httpx.Response(
                200,
                json={"success": True, "result": [{"success": True, "results": [], "meta": {"rows_written": 6}}]},
                request=req,
            )

        monkeypatch.setattr(client._client, "post", ok)
        client.execute_sql("INSERT 1;")
        client.execute_sql("INSERT 2;")
        assert client.rows_written == 12
        with pytest.raises(D1DailyLimitReached):
            client.execute_sql("INSERT 3;")
        assert calls["n"] == 2

        client.rows_written_budget = 0
        limit_body = {
            "success": False,
            "errors": [{"code": 7500, "message": "Your account has exceeded D1's free tier daily row write limit."}],
        }
        for status in (429, 400):
            calls["n"] = 0
            monkeypatch.setattr(
                client._client,
                "post",
                lambda url, headers=None, json=None, status=status: (
                    calls.__setitem__("n", calls["n"] + 1) or httpx.Response(status, json=limit_body, request=req)
                ),
            )
            with pytest.raises(D1DailyLimitReached):
                client.execute_sql("INSERT 4;")
            assert calls["n"] == 1
    finally:
        client.close()


def test_resumed_reconcile_skips_rows_d1_already_holds(tmp_path: Path, monkeypatch) -> None:
    """A rerun after a paused sync (sync_in_progress=1, no trusted snapshot) rewrites nothing that already matches."""
    from ingest.config import IngestConfig
    from ingest.diff_and_sync import apply_diff_to_d1
    from ingest.manifest import ReleaseManifest

    state_dir = tmp_path / "state"
    db_path = tmp_path / "resume.sqlite"
    _init_sqlite_from_migration(db_path)
    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(tmp_path / "work"))
    args = parse_args(["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-02"])
    assert run_pipeline(args) == 0
    snap = _latest_snapshot_dir(state_dir)

    con = sqlite3.connect(str(db_path))
    try:
        with con:
            con.execute("CREATE TABLE _writes (n INTEGER);")
            for tbl in ("organizations", "locations", "practitioners", "location_practitioners", "networks"):
                con.execute(
                    f"CREATE TRIGGER _w_{tbl} AFTER UPDATE ON {tbl} BEGIN INSERT INTO _writes VALUES (1); END;"
                )
            # One genuinely changed row must still be written.
            con.execute("UPDATE locations SET name = 'Stale Name' WHERE fhir_id = 'loc-boston-eye';")
            # A stale R*Tree point only 5e-5 degrees off must still be rewritten (not float32 slack).
            con.execute(
                "UPDATE locations_rtree SET min_lat = min_lat + 5e-5, max_lat = max_lat + 5e-5 "
                "WHERE id = (SELECT id FROM locations WHERE fhir_id = 'loc-boston-eye');"
            )
            con.execute("DELETE FROM _writes;")
            con.execute("UPDATE release_meta SET sync_in_progress = 1 WHERE id = 1;")
    finally:
        con.close()

    cfg = IngestConfig.from_env()
    cfg.local_d1 = True
    cfg.local_d1_sqlite_path = db_path
    summary = apply_diff_to_d1(snap, None, ReleaseManifest(release_date="2026-12-02", manifest_hash="same"), cfg)
    assert summary["locations_rtree"]["upserts"] == 1
    assert summary["name_fts"]["upserts"] == 0

    con = sqlite3.connect(str(db_path))
    try:
        assert con.execute("SELECT COUNT(*) FROM _writes").fetchone()[0] == 1
        assert con.execute(
            "SELECT name FROM locations WHERE fhir_id = 'loc-boston-eye'"
        ).fetchone()[0] != "Stale Name"
        assert con.execute("SELECT sync_in_progress FROM release_meta WHERE id = 1").fetchone()[0] == 0
    finally:
        con.close()


def test_paused_d1_sync_exits_zero_without_vouching_for_snapshot(tmp_path: Path, monkeypatch) -> None:
    """Reaching the daily D1 allowance ends the run with 0 (no Cloud Run retry) and records no completion state."""
    import ingest.main as main_mod
    from ingest.diff_and_sync import D1DailyLimitReached

    state_dir = tmp_path / "state"
    db_path = tmp_path / "paused.sqlite"
    _init_sqlite_from_migration(db_path)
    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(tmp_path / "work"))

    def paused(**_kwargs):
        raise D1DailyLimitReached("budget")

    monkeypatch.setattr(main_mod, "apply_diff_to_d1", paused)
    args = parse_args(["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-02"])
    assert run_pipeline(args) == 0
    assert not (state_dir / "state" / "d1_manifest.json").exists()
    assert not (state_dir / "state" / "last_manifest.json").exists()


def test_region_scope_rejects_malformed_filters() -> None:
    """A malformed filter must fail loudly rather than resolve to an inactive (nationwide) scope."""
    import pytest

    from ingest.region import resolve_region_scope

    scope = resolve_region_scope("", "94043-1234, 2114")
    assert scope.active and scope.zip5s == frozenset({"94043", "02114"})
    for bad in ("Mountain View", "94043x", "940431234"):
        with pytest.raises(ValueError):
            resolve_region_scope("", bad)
    with pytest.raises(ValueError):
        resolve_region_scope("Santa Clara", "")


def test_pieced_initial_load_spans_runs_then_completes(tmp_path: Path, monkeypatch) -> None:
    """INGEST_INITIAL_LOAD_PIECES=3: three runs load cumulative thirds (each self-consistent), the last
    one completes the release, and a fourth run sees nothing left to do."""
    state_dir = tmp_path / "state"
    db_path = tmp_path / "pieces.sqlite"
    _init_sqlite_from_migration(db_path)
    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("INGEST_INITIAL_LOAD_PIECES", "3")
    args = parse_args(["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-02"])
    pending_path = state_dir / "state" / "pending_load.json"

    def counts() -> tuple[int, int, int, str, int]:
        con = sqlite3.connect(str(db_path))
        try:
            return (
                con.execute("SELECT COUNT(*) FROM locations").fetchone()[0],
                con.execute("SELECT COUNT(*) FROM locations_rtree").fetchone()[0],
                con.execute("SELECT COUNT(*) FROM name_fts").fetchone()[0],
                con.execute("SELECT manifest_hash FROM release_meta WHERE id = 1").fetchone()[0],
                con.execute("PRAGMA foreign_key_check").fetchall().__len__(),
            )
        finally:
            con.close()

    seen_locations: list[int] = []
    seen_hash_prefixes: set[str] = set()
    for run in range(3):
        assert run_pipeline(args) == 0
        locs, rtree, fts, mhash, fk_violations = counts()
        assert locs == rtree == fts and fk_violations == 0
        seen_locations.append(locs)
        seen_hash_prefixes.add(mhash[:12])
        if run < 2:
            assert json.loads(pending_path.read_text())["next_piece"] == run + 1
    assert not pending_path.exists()
    assert seen_locations[0] < seen_locations[1] < seen_locations[2] == 20
    assert len(seen_hash_prefixes) == 3  # each piece busts the edge cache
    d1_state = json.loads((state_dir / "state" / "d1_manifest.json").read_text())
    assert d1_state["manifest_hash"] == counts()[3]

    # Nothing pending and D1 matches the release: the next run is a no-op.
    assert run_pipeline(args) == 0
    assert counts()[0] == 20


def test_pieced_load_retries_failed_first_pages_deploy(tmp_path: Path, monkeypatch) -> None:
    """A Pages deploy failure after piece 1 must not advance the piece; the next run redeploys it."""
    import pytest

    import ingest.main as main_mod

    state_dir = tmp_path / "state"
    db_path = tmp_path / "pieces_pages.sqlite"
    _init_sqlite_from_migration(db_path)
    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("INGEST_INITIAL_LOAD_PIECES", "3")
    args = parse_args(["--sample", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-02"])
    pending_path = state_dir / "state" / "pending_load.json"

    def boom(**_kwargs):
        raise RuntimeError("pages down")

    monkeypatch.setattr(main_mod, "deploy_cloudflare_pages", boom)
    with pytest.raises(RuntimeError):
        run_pipeline(args)
    pending = json.loads(pending_path.read_text())
    assert pending["next_piece"] == 0 and not pending.get("pages_deployed")

    deploys: list[str] = []
    monkeypatch.setattr(
        main_mod, "deploy_cloudflare_pages", lambda **kw: deploys.append(kw["manifest"].manifest_hash) or {}
    )
    monkeypatch.setattr(main_mod, "mark_pages_deployed_in_d1", lambda **_kw: None)
    assert run_pipeline(args) == 0
    pending = json.loads(pending_path.read_text())
    assert pending["next_piece"] == 1 and pending["pages_deployed"] is True
    assert run_pipeline(args) == 0  # piece 2: no redeploy
    assert run_pipeline(args) == 0  # piece 3: final deploy
    assert len(deploys) == 2 and not pending_path.exists()


def _undelta(deltas: list[int]) -> list[int]:
    out, acc = [], 0
    for d in deltas:
        acc += d
        out.append(acc)
    return out


def test_static_site_files_match_snapshot(tmp_path: Path, monkeypatch) -> None:
    """Static mode publishes every listing without touching D1, and each index file agrees with the tiles."""
    import duckdb

    import ingest.main as main_mod
    from ingest.static_site import build_static_data, tokenize

    state_dir, work_dir, dist = tmp_path / "state", tmp_path / "work", tmp_path / "dist"
    (dist / "data").mkdir(parents=True)
    (dist / "index.html").write_text("<html></html>")
    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(work_dir))
    monkeypatch.setattr(main_mod.IngestConfig, "web_dist_dir", dist)
    monkeypatch.setattr(main_mod.IngestConfig, "plans_web_out", tmp_path / "plans.json")

    def no_d1(*_a, **_kw):
        raise AssertionError("static mode must not use D1")

    monkeypatch.setattr(main_mod, "apply_diff_to_d1", no_d1)
    monkeypatch.setattr(main_mod, "resolve_or_create_d1_database", no_d1)

    deploys: list[Path] = []

    def flaky_deploy(config, manifest, dist_dir):
        deploys.append(dist_dir)
        if len(deploys) == 1:
            raise RuntimeError("simulated deploy failure")
        return {"skipped": False}

    monkeypatch.setattr(main_mod, "deploy_static_pages", flaky_deploy)
    transforms: list[int] = []
    real_transform = main_mod.run_transform
    monkeypatch.setattr(main_mod, "run_transform", lambda **kw: transforms.append(1) or real_transform(**kw))

    args = parse_args(["--sample", "--site-mode", "static"])
    with pytest.raises(RuntimeError, match="simulated deploy failure"):
        run_pipeline(args)
    assert run_pipeline(args) == 0  # rebuilt and deployed from the stored snapshot
    assert run_pipeline(args) == 0  # already deployed: nothing to do
    assert len(transforms) == 1 and len(deploys) == 2

    state = json.loads((state_dir / "state" / "static_site.json").read_text())
    snapshot = state_dir / state["snapshot_prefix"]
    assert not (snapshot / "practitioners.parquet").exists()  # no clinician names are stored or published

    site = deploys[-1]
    assert (site / "index.html").exists() and (site / "data" / "plans.json").exists()
    assert "/data/s/*" in (site / "_headers").read_text()
    # plans.json names the networks in the tiles, so it has to be recognizable as the same release
    plans_v = json.loads((site / "data" / "plans.json").read_text())["v"]
    assert plans_v == json.loads((site / "data" / "static_index.json").read_text())["v"]

    # Small tiles exercise the quadtree; every file must agree with the snapshot
    data = tmp_path / "data"
    build_static_data(snapshot, data, "2026-12-02", "h", tile_cap=5)
    index = json.loads((data / "static_index.json").read_text())
    assert len(index["tiles"]) > 3 and max(index["counts"]) <= 5
    con = duckdb.connect()

    def rows(sql: str) -> list[tuple]:
        return con.execute(sql.replace("@", f"{snapshot.as_posix()}/")).fetchall()

    want_specs: dict[int, set[int]] = {}
    for loc, spec in rows("SELECT location_id, specialty_id FROM '@location_specialties.parquet'"):
        want_specs.setdefault(loc, set()).add(spec)
    want_nets: dict[int, set[int]] = {}
    for loc, net in rows("SELECT location_id, network_id FROM '@location_networks.parquet'"):
        want_nets.setdefault(loc, set()).add(net)
    want_ids = {r[0] for r in rows("SELECT id FROM '@locations.parquet'")}
    net_ids = json.loads((data / "s/networks.json").read_text())["ids"]

    listings: list[list] = []
    tile_of: list[int] = []
    for i, key in enumerate(index["tiles"]):
        tile = json.loads((data / f"s/t/{key}.json").read_text())
        nets = json.loads((data / f"s/n/{key}.json").read_text())
        # Every file carries the release version, so a page left open across a redeploy never mixes two releases
        assert tile["v"] == nets["v"] == index["v"]
        assert index["flag_counts"][4 * i : 4 * i + 4] == [sum(r[11] == f for r in tile["r"]) for f in range(4)]
        assert tile["h"] == nets["h"] and len(tile["r"]) == index["counts"][i] == len(nets["i"])
        z, x, y = map(int, key.split("-"))
        for row, set_idx in zip(tile["r"], nets["i"], strict=True):
            lat, lon = row[8], row[9]
            assert x / 2**z * 360 - 180 - 1e-4 <= lon <= (x + 1) / 2**z * 360 - 180 + 1e-4
            assert y / 2**z * 180 - 90 - 1e-4 <= lat <= (y + 1) / 2**z * 180 - 90 + 1e-4
            assert set(row[13]) == want_specs.get(row[0], set())
            assert {net_ids[k] for k in nets["s"][set_idx]} == want_nets.get(row[0], set())
            listings.append(row)
            tile_of.append(i)
    assert {r[0] for r in listings} == want_ids and len(listings) == len(want_ids) == index["count"]

    # Specialty counts per tile, and name postings pointing at the right listings
    for spec in {s for specs in want_specs.values() for s in specs}:
        body = json.loads((data / f"s/sp/{spec}.json").read_text())
        got = {t: body["n"][4 * k : 4 * k + 4] for k, t in enumerate(_undelta(body["t"]))}
        want: dict[int, list[int]] = {}
        for row, tile_idx in zip(listings, tile_of, strict=True):
            if spec in row[13]:
                want.setdefault(tile_idx, [0, 0, 0, 0])[row[11]] += 1
        assert got == want
    for token in tokenize(f"{listings[0][2]} {listings[0][10]}"):
        shard = token[:3] if token[:2] in index["name_split"] else token[:2]
        postings = json.loads((data / f"s/q/{shard}.json").read_text())["t"][token]
        expected = [i for i, r in enumerate(listings) if token in tokenize(f"{r[2]} {r[10]} {r[4]}")]
        assert _undelta(postings) == expected


def test_switching_site_modes_redeploys_an_unchanged_release(tmp_path: Path, monkeypatch) -> None:
    """Both modes deploy to one Pages project, so each must redeploy after the other replaced its site."""
    import ingest.main as main_mod

    dist, db_path = tmp_path / "dist", tmp_path / "modes.sqlite"
    dist.mkdir()
    (dist / "index.html").write_text("<html></html>")
    _init_sqlite_from_migration(db_path)
    monkeypatch.setenv("LOCAL_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("INGEST_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setattr(main_mod.IngestConfig, "web_dist_dir", dist)
    monkeypatch.setattr(main_mod.IngestConfig, "plans_web_out", tmp_path / "plans.json")
    deploys: list[tuple[str, str]] = []
    fail = {"next": False}

    def deployer(mode: str):
        def deploy(config, manifest, **_kw):
            deploys.append((mode, config.pages_branch))
            if fail["next"]:
                fail["next"] = False
                raise RuntimeError("simulated deploy failure")
            return {"skipped": False}

        return deploy

    monkeypatch.setattr(main_mod, "deploy_cloudflare_pages", deployer("d1"))
    monkeypatch.setattr(main_mod, "deploy_static_pages", deployer("static"))

    def run(mode: str) -> list[tuple[str, str]]:
        deploys.clear()
        assert run_pipeline(parse_args(["--sample", "--site-mode", mode, "--local-d1-sqlite", str(db_path)])) == 0
        return list(deploys)

    assert run("d1") == [("d1", "main")]
    # Sites deployed before the mode was recorded are D1 sites and need no redeploy
    (tmp_path / "state" / "state" / "pages_mode.json").unlink(missing_ok=True)
    assert run("d1") == []

    # A preview on another branch leaves the production branch alone
    monkeypatch.setenv("CLOUDFLARE_PAGES_BRANCH", "national")
    assert run("static") == [("static", "national")]
    monkeypatch.delenv("CLOUDFLARE_PAGES_BRANCH")
    assert run("d1") == []

    # Same release throughout: every switch redeploys once, then settles
    for mode in ("static", "d1", "static"):
        assert run(mode) == [(mode, "main")]
        assert run(mode) == []

    # A switch that failed part-way may or may not have replaced the site, so going back redeploys too
    fail["next"] = True
    with pytest.raises(RuntimeError, match="simulated deploy failure"):
        run("d1")
    assert run("static") == [("static", "main")]


def test_static_site_names_zips_from_listings(tmp_path: Path) -> None:
    import duckdb

    from ingest.static_site import fill_zip_places

    duckdb.connect().execute(
        f"""
        COPY (SELECT * FROM (VALUES ('90012', 'LOS ANGELES', 'CA'), ('90012', 'Los Angeles', 'CA'),
                                    ('90012', 'Pasadena', 'CA'), ('02114', 'Elsewhere', 'NY')) t(zip, city, state))
        TO '{(tmp_path / "locations.parquet").as_posix()}' (FORMAT PARQUET)
        """
    )
    zcta = tmp_path / "zcta.json"
    zcta.write_text(json.dumps({"90012": [34.06, -118.24, "", ""], "02114": [42.36, -71.07, "Boston", "MA"]}))
    assert fill_zip_places(zcta, tmp_path) == 1
    assert json.loads(zcta.read_text()) == {
        "90012": [34.06, -118.24, "Los Angeles", "CA"],
        "02114": [42.36, -71.07, "Boston", "MA"],
    }


def test_static_mode_uses_practitioner_qualification_specialties() -> None:
    from ingest.static_site import tokenize
    from ingest.transform import _qualification_nucc_codes

    # The bulk files' system URL; the FHIR API uses http://nucc.org/provider-taxonomy for the same codes
    nucc = "http://hl7.org/fhir/us/ndh/ValueSet/HealthcareIndividualTaxonomyVS"

    def qual(code: str, system: str = nucc, licensed: bool = False) -> dict:
        q: dict = {"code": {"coding": [{"system": system, "code": code}]}}
        return {**q, "issuer": {"reference": "Organization/State-CA"}} if licensed else q

    # State-license entries can carry unrelated codes, so they only count when nothing else is listed
    assert _qualification_nucc_codes(
        {"qualification": [qual("207R00000X"), qual("225100000X", licensed=True), qual("MD", system="v2-0360")]}
    ) == ["207R00000X"]
    assert _qualification_nucc_codes({"qualification": [qual("225100000X", licensed=True)]}) == ["225100000X"]
    assert _qualification_nucc_codes({"qualification": [qual("208D00000X", "http://nucc.org/provider-taxonomy")]}) == [
        "208D00000X"
    ]
    assert _qualification_nucc_codes({}) == []
    assert tokenize("Clínica São José, St. #5") == {"clinica", "sao", "jose", "st"}


def test_static_deploy_runs_without_functions_or_wrangler_config(tmp_path: Path, monkeypatch) -> None:
    """wrangler must not see functions/ or wrangler.toml, or every static request would count as a Functions call."""
    import subprocess

    from ingest import pages_deploy
    from ingest.config import IngestConfig
    from ingest.sample_data import generate_sample_release

    calls: list[tuple[list[str], Path]] = []

    def fake_run(cmd, cwd, **_kw):
        calls.append((cmd, Path(cwd)))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(pages_deploy.subprocess, "run", fake_run)
    monkeypatch.setattr(pages_deploy.shutil, "which", lambda _name: "/usr/bin/wrangler")
    monkeypatch.setattr(pages_deploy, "ensure_pages_project_and_d1_binding", lambda _c: None)
    config = IngestConfig(cloudflare_account_id="a", cloudflare_api_token="t", work_dir=tmp_path / "work")
    dist = tmp_path / "dist"
    dist.mkdir()
    pages_deploy.deploy_static_pages(config, generate_sample_release(tmp_path / "s"), dist)
    (cmd, cwd), = calls
    assert cmd[cmd.index("deploy") + 1] == str(dist) and list(cwd.iterdir()) == []
