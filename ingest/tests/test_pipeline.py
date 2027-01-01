"""End-to-end tests for the CMS NPD ingest, geocoding, and static site build."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ingest.config import REPO_ROOT, IngestConfig
from ingest.main import parse_args, run_pipeline
from scripts.build_thesaurus import build_thesaurus
from scripts.build_zcta import build_zcta


@pytest.fixture
def site_env(tmp_path: Path, monkeypatch) -> Path:
    """Keep a pipeline run inside tmp_path: state, work files, plans.json and a stand-in for the built SPA."""
    dist = tmp_path / "dist"
    (dist / "data").mkdir(parents=True)
    (dist / "index.html").write_text("<html></html>")
    monkeypatch.setenv("LOCAL_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("INGEST_WORK_DIR", str(tmp_path / "work"))
    real_from_env = IngestConfig.from_env

    def from_env() -> IngestConfig:
        config = real_from_env()
        config.web_dist_dir, config.plans_web_out = dist, tmp_path / "plans.json"
        return config

    monkeypatch.setattr(IngestConfig, "from_env", from_env)
    return tmp_path


def test_reference_builders(tmp_path: Path) -> None:
    zcta_out = tmp_path / "zcta.json"
    z_res = build_zcta(out_path=zcta_out)
    assert z_res["count"] >= 100
    z_data = json.loads(zcta_out.read_text(encoding="utf-8"))
    assert "02114" in z_data
    assert z_data["02114"][2] == "Boston"

    web_spec = tmp_path / "specialties.json"
    ingest_spec = tmp_path / "specialty_lookup.json"
    s_res = build_thesaurus(web_out=web_spec, ingest_out=ingest_spec)
    assert s_res["specialties_count"] >= 50
    assert s_res["concepts_count"] >= 20
    bundle = json.loads(web_spec.read_text(encoding="utf-8"))
    eye_concepts = [c for c in bundle["concepts"] if "eye doctor" in c["synonyms"]]
    assert len(eye_concepts) == 1
    assert set(eye_concepts[0]["specialty_ids"]) == {6, 7}


def test_incomplete_manifest_rejected_before_transform(tmp_path: Path) -> None:
    """Incomplete or empty manifests must fail fast before writing snapshots or replacing the site."""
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


def test_region_scope_rejects_malformed_filters() -> None:
    """A malformed filter must fail loudly rather than resolve to an inactive (nationwide) scope."""
    from ingest.region import resolve_region_scope

    scope = resolve_region_scope("", "94043-1234, 2114")
    assert scope.active and scope.zip5s == frozenset({"94043", "02114"})
    for bad in ("Mountain View", "94043x", "940431234"):
        with pytest.raises(ValueError):
            resolve_region_scope("", bad)
    with pytest.raises(ValueError):
        resolve_region_scope("Santa Clara", "")


def _undelta(deltas: list[int]) -> list[int]:
    out, acc = [], 0
    for d in deltas:
        acc += d
        out.append(acc)
    return out


def test_static_site_files_match_snapshot(site_env: Path, tmp_path: Path, monkeypatch) -> None:
    """The site publishes every listing, each index file agrees with the tiles, and a failed deploy is resumed."""
    import duckdb

    import ingest.main as main_mod
    from ingest.static_site import build_static_data, tokenize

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

    args = parse_args(["--sample"])
    with pytest.raises(RuntimeError, match="simulated deploy failure"):
        run_pipeline(args)
    assert run_pipeline(args) == 0  # rebuilt and deployed from the stored snapshot
    assert run_pipeline(args) == 0  # already deployed: nothing to do
    assert len(transforms) == 1 and len(deploys) == 2

    state = json.loads((tmp_path / "state" / "state" / "static_site.json").read_text())
    snapshot = tmp_path / "state" / state["snapshot_prefix"]
    assert not (snapshot / "practitioners.parquet").exists()  # no clinician names are stored or published

    site = deploys[-1]
    assert (site / "index.html").exists() and (site / "data" / "plans.json").exists()
    assert "/data/s/*" in (site / "_headers").read_text()
    # plans.json names the networks in the tiles, so it has to be recognizable as the same release
    plans = json.loads((site / "data" / "plans.json").read_text())
    plans_v = plans["v"]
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

    # The transform itself: inactive records left out, missing coordinates from the ZIP's center, networks of an
    # OrganizationAffiliation reaching the location it names (MGH) or all of the organization's locations (BWH)
    assert len(want_ids) == 20  # 21 in the sample, one of them inactive
    assert rows("SELECT COUNT(*) FROM '@organizations.parquet' WHERE id = 'org-inactive'") == [(0,)]
    assert rows("SELECT COUNT(*) FROM '@locations.parquet' WHERE fhir_id = 'loc-closed'") == [(0,)]
    ((lat, lon),) = rows("SELECT lat, lon FROM '@locations.parquet' WHERE fhir_id = 'loc-cambridge-dental'")
    assert 42.3 < lat < 42.4 and -71.2 < lon < -71.0
    linked = rows(
        """
        SELECT l.fhir_id, n.fhir_id FROM '@location_networks.parquet' ln
        JOIN '@locations.parquet' l ON l.id = ln.location_id JOIN '@networks.parquet' n ON n.id = ln.network_id
        """
    )
    assert {("loc-mgh-main", "net-cigna-oap"), ("loc-bwh-main", "net-medicare-all")} <= set(linked)
    assert rows("SELECT practitioner_count FROM '@locations.parquet' WHERE fhir_id = 'loc-mgh-main'") == [(3,)]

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


def test_individual_listings_are_solo_practices(site_env: Path, tmp_path: Path) -> None:
    """One clinician at the location is not enough: the organization has to have only that one as well."""
    import duckdb

    assert run_pipeline(parse_args(["--sample", "--skip-pages-deploy"])) == 0
    state = json.loads((tmp_path / "state" / "state" / "static_site.json").read_text())
    path = tmp_path / "state" / state["snapshot_prefix"] / "locations.parquet"
    found = dict(duckdb.sql(f"SELECT fhir_id, provider_type FROM '{path}' WHERE practitioner_count = 1").fetchall())
    assert found["loc-austin-derm"] == "individual"
    assert found["loc-chelsea-bh"] == found["loc-brookline-bh"] == "individual"  # one clinician with two offices
    assert found["loc-nyu-tisch"] == "organization"  # has another clinician, listed without a location
    assert found["loc-sf-peds"] == "organization"  # same name as another organization in the state
    assert found["loc-seattle-urgent"] == "organization"  # urgent care
    assert found["loc-gw-hosp"] == "organization"  # a hospital, even if CMS lists one clinician
    several = duckdb.sql(f"SELECT DISTINCT provider_type FROM '{path}' WHERE practitioner_count <> 1").fetchall()
    assert several == [("organization",)]


def test_organization_networks_apply_where_its_clinicians_work(site_env: Path, tmp_path: Path) -> None:
    """CMS gives some networks, such as Medi-Cal, only per organization, and a location is listed under just one."""
    import duckdb

    assert run_pipeline(parse_args(["--sample", "--skip-pages-deploy"])) == 0
    state = json.loads((tmp_path / "state" / "state" / "static_site.json").read_text())
    path = tmp_path / "state" / state["snapshot_prefix"]
    found = duckdb.sql(
        f"""
        SELECT l.fhir_id FROM '{path}/location_networks.parquet' ln
        JOIN '{path}/locations.parquet' l ON l.id = ln.location_id
        JOIN '{path}/networks.parquet' n ON n.id = ln.network_id
        WHERE n.fhir_id = 'net-bcbs-hmo'
        """
    ).fetchall()
    locations = {row[0] for row in found}
    assert "loc-ucsf-main" in locations  # listed under UCSF
    assert "loc-sf-peds" not in locations  # another organization with the same name


@pytest.mark.parametrize(
    ("name", "solo"),
    [
        ("BONSALLS SHOES INC", False),
        ("KIDS KORNER MEDICAL SUPPLY", False),
        ("GOLDEN STATE URGENT CARE PROVIDERS", False),
        ("SOUTH VALLEY MULTI SPECIALTY MEDICAL GROUP INC", False),
        ("TEXAS MULTISPECIALTY CLINICS", False),
        ("CHERRY CREEK TRANSPORTATION LLC", False),
        ("WENDY WONG DDS", True),
        ("SARIEH MEDICAL GROUP INC", True),
        ("CORNER OPTICAL", True),
    ],
)
def test_names_that_rule_out_a_solo_practice(name: str, solo: bool) -> None:
    import duckdb

    from ingest.transform import NOT_A_SOLO_PRACTICE

    assert duckdb.execute("SELECT NOT REGEXP_MATCHES(?, ?)", [name, NOT_A_SOLO_PRACTICE]).fetchone() == (solo,)


def test_roles_without_a_location_still_count_for_the_organization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Also when they name networks; and they are written in batches like all other rows."""
    from ingest import transform

    def role(n: int, **more: Any) -> dict[str, Any]:
        return {"practitioner": {"reference": f"Practitioner/p{n}"}, "organization": {"reference": "Organization/o"}, **more}

    network = {"url": transform.NETWORK_REF_EXT, "valueReference": {"reference": "Organization/net"}}
    roles = [role(n) for n in range(6)] + [role(6, extension=[network])]
    flushed: list[tuple[str, list[dict[str, Any]]]] = []

    def flush(con: Any, table: str, rows: list[dict[str, Any]], schema: Any) -> None:
        flushed.append((table, list(rows)))
        rows.clear()

    monkeypatch.setattr(transform, "stream_ndjson_zst", lambda path: iter(roles))
    monkeypatch.setattr(transform, "_flush_arrow", flush)
    transform._ingest_practitioner_roles(None, Path("unused"), batch_size=2)
    batches = [rows for table, rows in flushed if table == "raw_roles"]
    assert max(len(rows) for rows in batches) == 2
    assert [r["practitioner_id"] for rows in batches for r in rows] == [f"p{n}" for n in range(7)]
    assert [r["practitioner_id"] for table, rows in flushed if table == "raw_prac_networks" for r in rows] == ["p6"]


def test_insurer_networks_become_one_choice(site_env: Path, tmp_path: Path) -> None:
    """Networks CMS lists by code are marked, and a listing in several of an insurer's networks counts once."""
    import duckdb

    from ingest.static_site import build_static_data, group_insurers

    code = "aetna network plannet-network-" + "0f" * 16
    kaiser = "kaiser permanente network 03ae730d-dff4-4d58-b028-3f02494c35d6"
    plans = {
        "plans": [],
        "networks": [
            {"id": 1, "name": code, "payer": ""},
            {"id": 2, "name": "Los Angeles", "payer": "AETNA BETTER HEALTH OF TEXAS INC."},
            {"id": 3, "name": kaiser, "payer": ""},
            {"id": 4, "name": "Aetnaville PPO", "payer": "Other"},
            {"id": 5, "name": "Independence PPO Medicare", "payer": "QCC INSURANCE COMPANY"},
            {"id": 6, "name": "Amerihealth HMO Medicare", "payer": ""},
            {"id": 7, "name": "Network FLDS6378", "payer": "AMERIHEALTH CARITAS FLORIDA, INC."},
        ],
    }
    assert run_pipeline(parse_args(["--sample", "--skip-pages-deploy"])) == 0
    state = json.loads((tmp_path / "state" / "state" / "static_site.json").read_text())
    snapshot = tmp_path / "state" / state["snapshot_prefix"]
    con = duckdb.connect()
    locations = [r[0] for r in con.execute(f"SELECT id FROM '{snapshot}/locations.parquet' ORDER BY id").fetchall()]
    links = [(loc, net) for loc in locations[:6] for net in (1, 2)] + [(locations[7], 2), (locations[8], 4)]
    con.execute("CREATE TABLE ln (location_id BIGINT, network_id BIGINT)")
    con.executemany("INSERT INTO ln VALUES (?, ?)", links)
    con.execute("CREATE TABLE nets (id BIGINT, fhir_id VARCHAR, name VARCHAR, payer_name VARCHAR)")
    con.executemany("INSERT INTO nets VALUES (?, '', ?, ?)", [(n["id"], n["name"], n["payer"]) for n in plans["networks"]])
    con.execute(f"COPY ln TO '{snapshot}/location_networks.parquet'")
    con.execute(f"COPY nets TO '{snapshot}/networks.parquet'")
    build_static_data(snapshot, tmp_path / "data", "2026-12-02", "h", tile_cap=5)

    def listed(name: str) -> int:
        return sum(json.loads((tmp_path / "data" / "s" / "nt" / f"{name}.json").read_text())["n"])

    assert (listed("1"), listed("2"), listed("aetna"), listed("kaiser")) == (6, 7, 7, 0)
    assert json.loads((tmp_path / "data" / "s" / "nt" / "aetna.json").read_text())["ids"] == [1, 2]

    grouped = group_insurers(plans, tmp_path / "data")
    assert [(i["key"], i["name"], i["facilities"]) for i in grouped["insurers"]] == [
        ("aetna", "Aetna", 7),
        ("amerihealth", "AmeriHealth", 0),
        ("independence", "Independence Blue Cross", 0),
        ("kaiser", "Kaiser Permanente", 0),
    ]
    assert [(n["payer"], n.get("insurer"), n.get("coded")) for n in grouped["networks"]] == [
        ("Aetna", "aetna", True),
        ("Aetna", "aetna", None),
        ("Kaiser Permanente", "kaiser", True),
        ("Other", None, None),
        ("Independence Blue Cross", "independence", None),
        ("AmeriHealth", "amerihealth", None),
        ("AMERIHEALTH CARITAS FLORIDA, INC.", None, None),  # a different company
    ]


def test_plan_search_leaves_out_networks_without_locations(tmp_path: Path) -> None:
    """A plan or network no location belongs to could only ever return an empty map."""
    import duckdb

    from ingest.static_site import drop_empty_networks

    duckdb.sql("SELECT 1 AS location_id, 10 AS network_id").write_parquet(str(tmp_path / "location_networks.parquet"))
    plans = {
        "release_date": "2026-12-10",
        "networks": [{"id": 10, "name": "Used"}, {"id": 11, "name": "Empty"}],
        "plans": [
            {"id": 1, "name": "Both", "payer": "A", "network_ids": [10, 11]},
            {"id": 2, "name": "Empty only", "payer": "B", "network_ids": [11]},
            {"id": 3, "name": "None", "payer": "A", "network_ids": []},
            {"id": 4, "name": "None", "payer": "A", "network_ids": []},
            {"id": 5, "name": "Both", "payer": "A", "network_ids": []},
        ],
    }
    kept = drop_empty_networks(plans, tmp_path)
    assert [n["id"] for n in kept["networks"]] == [10]
    assert [(p["id"], p["network_ids"]) for p in kept["plans"]] == [(1, [10])]
    assert kept["release_date"] == "2026-12-10"
    # The site explains why these can't be chosen; one that can be is not among them
    assert kept["unlinked"] == [["A", ["None"]], ["B", ["Empty only"]]]


def test_preview_branch_and_production_deploy_separately(site_env: Path, monkeypatch) -> None:
    """A release previewed on another branch still goes to production, and --force redeploys a published one."""
    import ingest.main as main_mod

    deploys: list[str] = []
    monkeypatch.setattr(
        main_mod,
        "deploy_static_pages",
        lambda config, manifest, dist_dir: deploys.append(config.pages_branch) or {"skipped": False},
    )

    def run(*extra: str) -> list[str]:
        deploys.clear()
        assert run_pipeline(parse_args(["--sample", *extra])) == 0
        return list(deploys)

    monkeypatch.setenv("CLOUDFLARE_PAGES_BRANCH", "preview")
    assert run() == ["preview"]
    monkeypatch.delenv("CLOUDFLARE_PAGES_BRANCH")
    assert run() == ["main"]
    assert run() == []
    assert run("--force") == ["main"]
    assert run("--release-date", "2026-12-09") == ["main"]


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


def test_practitioner_qualification_specialties() -> None:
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


def test_deploy_runs_from_an_empty_directory(tmp_path: Path, monkeypatch) -> None:
    """wrangler must not pick up a functions/ directory or wrangler.toml: Functions calls are limited, files are not."""
    import subprocess

    from ingest import pages_deploy
    from ingest.sample_data import generate_sample_release

    calls: list[tuple[list[str], Path]] = []

    def fake_run(cmd, cwd, **_kw):
        calls.append((cmd, Path(cwd)))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(pages_deploy.subprocess, "run", fake_run)
    monkeypatch.setattr(pages_deploy.shutil, "which", lambda _name: "/usr/bin/wrangler")
    monkeypatch.setattr(pages_deploy, "ensure_pages_project", lambda _c: None)
    config = IngestConfig(cloudflare_account_id="a", cloudflare_api_token="t", work_dir=tmp_path / "work")
    dist = tmp_path / "dist"
    dist.mkdir()
    pages_deploy.deploy_static_pages(config, generate_sample_release(tmp_path / "s"), dist)
    (cmd, cwd), = calls
    assert cmd[cmd.index("deploy") + 1] == str(dist) and list(cwd.iterdir()) == []
