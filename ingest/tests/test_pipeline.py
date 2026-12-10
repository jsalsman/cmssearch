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
