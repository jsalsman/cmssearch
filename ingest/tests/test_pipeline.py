"""End-to-end tests for the CMS NPD ingest, diffing, geocoding, and D1 SQLite query plans."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from ingest.config import REPO_ROOT
from ingest.main import parse_args, run_pipeline
from scripts.build_thesaurus import build_thesaurus
from scripts.build_zcta import build_zcta


def _init_sqlite_from_migration(db_path: Path) -> None:
    schema_sql = (REPO_ROOT / "migrations" / "0001_init.sql").read_text(encoding="utf-8")
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(schema_sql)
    finally:
        con.close()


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

    prev_snap = state_dir / "snapshots" / "latest"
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

    prev_snap = state_dir / "snapshots" / "latest"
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
        files={"01-Organization": ReleaseFile(name="01-Organization.ndjson.zst", url="https://example.invalid/org.zst")},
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


def test_interrupted_sync_marker_forces_full_reconciliation(tmp_path: Path, monkeypatch) -> None:
    """If sync_in_progress=1 was left by an interrupted A->B sync while manifest_hash still shows A, C reconciles against D1."""
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "interrupted_sync.sqlite"
    _init_sqlite_from_migration(db_path)

    monkeypatch.setenv("LOCAL_STATE_DIR", str(state_dir))
    monkeypatch.setenv("INGEST_WORK_DIR", str(work_dir))

    args_a = parse_args(["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-01"])
    assert run_pipeline(args_a) == 0

    # Simulate partial B write committed BEFORE crash (manifest_hash still equals A, but sync_in_progress=1)
    con = sqlite3.connect(str(db_path))
    try:
        with con:
            con.execute("INSERT INTO organizations (id, name, type) VALUES ('org-partial-b', 'Partial B Org', 'prov');")
            con.execute(
                "INSERT INTO locations (id, fhir_id, name, address, city, state, zip, phone, lat, lon, org_id) "
                "VALUES (888888888, 'loc-partial-b', 'Partial B Clinic', '2 Main St', 'Boston', 'MA', '02114', '', 42.36, -71.06, 'org-partial-b');"
            )
            con.execute("INSERT INTO locations_rtree (id, min_lat, max_lat, min_lon, max_lon) VALUES (888888888, 42.36, 42.36, -71.06, -71.06);")
            con.execute("UPDATE release_meta SET sync_in_progress = 1 WHERE id = 1;")
    finally:
        con.close()

    # Release C arrives (or even retrying A!): sync_in_progress=1 must invalidate snapshot A and purge Partial B
    args_c = parse_args(["--sample", "--skip-pages-deploy", "--local-d1-sqlite", str(db_path), "--release-date", "2026-12-09"])
    assert run_pipeline(args_c) == 0

    con = sqlite3.connect(str(db_path))
    try:
        assert con.execute("SELECT COUNT(*) FROM locations WHERE id = 888888888").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM locations_rtree WHERE id = 888888888").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM organizations WHERE id = 'org-partial-b'").fetchone()[0] == 0
        row = con.execute("SELECT release_date, sync_in_progress FROM release_meta WHERE id = 1").fetchone()
        assert row == ("2026-12-09", 0)
    finally:
        con.close()



