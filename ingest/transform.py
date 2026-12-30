"""Streaming zstd NDJSON -> DuckDB normalization pipeline for CMS NPD FHIR US NDH files.

Memory discipline:
  - Streams each .ndjson.zst file via zstandard.ZstdDecompressor().stream_reader()
  - Projects only required fields and filters to active records on the fly
  - Flushes bounded PyArrow batches (default 50,000 rows) into DuckDB tables configured
    with explicit memory_limit and temp_directory so peak RAM stays within 8-16 GB.
"""

from __future__ import annotations

import io
import json
import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import zstandard as zstd

from ingest.config import IngestConfig, stable_int_id
from ingest.geocode import geocode_missing_locations, normalize_address_key, normalize_zip5
from ingest.manifest import ReleaseManifest, download_release_file, validate_manifest
from ingest.static_site import STATIC_SNAPSHOT_TABLES
from ingest.storage import StateStore

logger = logging.getLogger(__name__)

NEW_PATIENTS_EXT = "http://hl7.org/fhir/us/ndh/StructureDefinition/base-ext-newpatients"
NETWORK_REF_EXT = "http://hl7.org/fhir/us/ndh/StructureDefinition/base-ext-network-reference"
NUCC_CODE_RE = re.compile(r"[0-9A-Z]{9}X")
NPI_SYSTEM = "http://hl7.org/fhir/sid/us-npi"

SNAPSHOT_TABLES = [
    "organizations",
    "locations",
    "practitioners",
    "location_practitioners",
    "specialties",
    "location_specialties",
    "insurance_plans",
    "networks",
    "plan_networks",
    "location_networks",
    "name_fts_source",
]


def stream_ndjson_zst(path: Path) -> Iterator[dict[str, Any]]:
    """Stream-decompress a .ndjson.zst file line by line without loading it into memory."""
    dctx = zstd.ZstdDecompressor()
    with path.open("rb") as raw_fh:
        with dctx.stream_reader(raw_fh) as reader:
            text_stream = io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
            for line in text_stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue


def _ref_id(ref_obj: Any, expected_prefix: str | None = None) -> str:
    if not isinstance(ref_obj, dict):
        return ""
    ref = str(ref_obj.get("reference") or "").strip()
    if not ref:
        return ""
    if "/" in ref:
        prefix, rid = ref.rsplit("/", 1)
        if expected_prefix and not prefix.endswith(expected_prefix):
            return ""
        return rid.strip()
    return ref


def _extract_nucc_codes(codeable_concepts: Any) -> list[str]:
    if not isinstance(codeable_concepts, list):
        return []
    codes: list[str] = []
    for concept in codeable_concepts:
        if not isinstance(concept, dict):
            continue
        for coding in concept.get("coding") or []:
            if not isinstance(coding, dict):
                continue
            code = str(coding.get("code") or "").strip().upper()
            if code:
                codes.append(code)
    return codes


def _extract_accepting_new_patients(rec: dict[str, Any]) -> int:
    for ext in rec.get("extension") or []:
        if not isinstance(ext, dict):
            continue
        url = str(ext.get("url") or "")
        if "newpatients" in url.lower() or url == NEW_PATIENTS_EXT:
            if isinstance(ext.get("valueBoolean"), bool):
                return 1 if ext["valueBoolean"] else 0
            for sub in ext.get("extension") or []:
                if not isinstance(sub, dict):
                    continue
                if sub.get("url") == "acceptingPatients":
                    if isinstance(sub.get("valueBoolean"), bool):
                        return 1 if sub["valueBoolean"] else 0
                    cc = sub.get("valueCodeableConcept") or {}
                    for coding in cc.get("coding") or []:
                        code = str(coding.get("code") or "").strip().lower()
                        if code in ("newpt", "newpt-exist", "yes", "true", "accepting", "all"):
                            return 1
                        if code in ("no", "no-newpt", "false", "not-accepting"):
                            return 0
    return 0


def _extract_network_refs(rec: dict[str, Any]) -> list[str]:
    refs: list[str] = []
    # Direct FHIR R4/NDH `network` array (OrganizationAffiliation, InsurancePlan, or PractitionerRole)
    for net in rec.get("network") or []:
        nid = _ref_id(net)
        if nid:
            refs.append(nid)
    # NDH PractitionerRole extension `base-ext-network-reference`
    for ext in rec.get("extension") or []:
        if not isinstance(ext, dict):
            continue
        url = str(ext.get("url") or "")
        if "network" in url.lower() or url == NETWORK_REF_EXT:
            nid = _ref_id(ext.get("valueReference"))
            if nid:
                refs.append(nid)
    return list(dict.fromkeys(refs))


def _flush_arrow(con: duckdb.DuckDBPyConnection, table_name: str, rows: list[dict[str, Any]], schema: pa.Schema) -> None:
    if not rows:
        return
    columns = {field.name: [r[field.name] for r in rows] for field in schema}
    tbl = pa.table(columns, schema=schema)
    con.register("_batch_tmp", tbl)
    con.execute(f"INSERT INTO {table_name} SELECT * FROM _batch_tmp")
    con.unregister("_batch_tmp")
    rows.clear()


def _create_staging_tables(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE raw_orgs (
            id VARCHAR,
            name VARCHAR,
            org_type VARCHAR,
            is_network BOOLEAN,
            part_of_id VARCHAR
        );
        CREATE TABLE raw_locations (
            fhir_id VARCHAR,
            loc_int_id BIGINT,
            name VARCHAR,
            address VARCHAR,
            city VARCHAR,
            state VARCHAR,
            zip VARCHAR,
            phone VARCHAR,
            lat DOUBLE,
            lon DOUBLE,
            org_id VARCHAR,
            addr_key VARCHAR
        );
        CREATE TABLE raw_services (
            location_fhir_id VARCHAR,
            org_id VARCHAR,
            nucc_code VARCHAR
        );
        CREATE TABLE raw_insurance_plans (
            fhir_id VARCHAR,
            plan_int_id BIGINT,
            name VARCHAR,
            owned_by_org_id VARCHAR,
            plan_type VARCHAR
        );
        CREATE TABLE raw_plan_networks (
            plan_int_id BIGINT,
            network_fhir_id VARCHAR
        );
        CREATE TABLE raw_practitioners (
            id VARCHAR,
            npi VARCHAR,
            name VARCHAR,
            credentials VARCHAR,
            gender VARCHAR,
            languages VARCHAR
        );
        CREATE TABLE raw_roles (
            practitioner_id VARCHAR,
            org_id VARCHAR,
            location_fhir_id VARCHAR,
            accepting_new_patients INTEGER
        );
        CREATE TABLE raw_role_specialties (
            practitioner_id VARCHAR,
            location_fhir_id VARCHAR,
            nucc_code VARCHAR
        );
        CREATE TABLE raw_role_networks (
            location_fhir_id VARCHAR,
            network_fhir_id VARCHAR
        );
        CREATE TABLE raw_prac_specialties (
            practitioner_id VARCHAR,
            nucc_code VARCHAR
        );
        CREATE TABLE raw_prac_networks (
            practitioner_id VARCHAR,
            network_fhir_id VARCHAR
        );
        CREATE TABLE raw_org_affiliations (
            participating_org_id VARCHAR,
            location_fhir_id VARCHAR,
            network_fhir_id VARCHAR
        );
        """
    )


def _ingest_organizations(con: duckdb.DuckDBPyConnection, path: Path, batch_size: int = 50000) -> int:
    schema = pa.schema(
        [
            ("id", pa.string()),
            ("name", pa.string()),
            ("org_type", pa.string()),
            ("is_network", pa.bool_()),
            ("part_of_id", pa.string()),
        ]
    )
    buf: list[dict[str, Any]] = []
    count = 0
    for rec in stream_ndjson_zst(path):
        if rec.get("active") is False:
            continue
        oid = str(rec.get("id") or "").strip()
        name = str(rec.get("name") or "").strip()
        if not oid or not name:
            continue

        codes: list[str] = []
        for t in rec.get("type") or []:
            if isinstance(t, dict):
                for c in t.get("coding") or []:
                    if isinstance(c, dict) and c.get("code"):
                        codes.append(str(c["code"]).strip().lower())
                # CMS NPD types its 2,000+ insurance networks as {"text": "ntwk"} with no coding
                if not t.get("coding") and t.get("text"):
                    codes.append(str(t["text"]).strip().lower())
        profiles = [str(p).lower() for p in (rec.get("meta") or {}).get("profile") or []]
        is_network = ("ntwk" in codes) or ("network" in codes) or any("ndh-network" in p for p in profiles)
        org_type = codes[0] if codes else "prov"
        part_of_id = _ref_id(rec.get("partOf"))

        buf.append(
            {
                "id": oid,
                "name": name,
                "org_type": org_type,
                "is_network": is_network,
                "part_of_id": part_of_id,
            }
        )
        count += 1
        if len(buf) >= batch_size:
            _flush_arrow(con, "raw_orgs", buf, schema)
    _flush_arrow(con, "raw_orgs", buf, schema)
    return count


def _ingest_locations(
    con: duckdb.DuckDBPyConnection,
    path: Path,
    batch_size: int = 50000,
    zip5_scope: frozenset[str] | None = None,
) -> int:
    schema = pa.schema(
        [
            ("fhir_id", pa.string()),
            ("loc_int_id", pa.int64()),
            ("name", pa.string()),
            ("address", pa.string()),
            ("city", pa.string()),
            ("state", pa.string()),
            ("zip", pa.string()),
            ("phone", pa.string()),
            ("lat", pa.float64()),
            ("lon", pa.float64()),
            ("org_id", pa.string()),
            ("addr_key", pa.string()),
        ]
    )
    buf: list[dict[str, Any]] = []
    count = 0
    for rec in stream_ndjson_zst(path):
        status = str(rec.get("status") or "active").strip().lower()
        if status in ("inactive", "suspended"):
            continue
        lid = str(rec.get("id") or "").strip()
        if not lid:
            continue

        addr = rec.get("address") or {}
        lines = [str(x).strip() for x in (addr.get("line") or []) if str(x).strip()]
        street = ", ".join(lines)
        city = str(addr.get("city") or "").strip()
        state = str(addr.get("state") or "").strip().upper()[:2]
        raw_zip = str(addr.get("postalCode") or "").strip()
        zip5 = normalize_zip5(raw_zip)
        if zip5_scope is not None and zip5 not in zip5_scope:
            continue

        phone = ""
        for tc in rec.get("telecom") or []:
            if isinstance(tc, dict) and str(tc.get("system") or "").lower() == "phone" and tc.get("value"):
                phone = str(tc["value"]).strip()
                break

        pos = rec.get("position") or {}
        lat_raw = pos.get("latitude")
        lon_raw = pos.get("longitude")
        if lat_raw is None or lon_raw is None:
            for ext in addr.get("extension") or []:
                if isinstance(ext, dict) and "geolocation" in str(ext.get("url") or "").lower():
                    for sub in ext.get("extension") or []:
                        if isinstance(sub, dict):
                            if sub.get("url") == "latitude" and sub.get("valueDecimal") is not None:
                                lat_raw = sub.get("valueDecimal")
                            elif sub.get("url") == "longitude" and sub.get("valueDecimal") is not None:
                                lon_raw = sub.get("valueDecimal")
        lat: float | None = None
        lon: float | None = None
        if lat_raw is not None and lon_raw is not None:
            try:
                lat_f = float(lat_raw)
                lon_f = float(lon_raw)
                if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0 and not (lat_f == 0.0 and lon_f == 0.0):
                    lat, lon = lat_f, lon_f
            except (TypeError, ValueError):
                pass

        name = str(rec.get("name") or "").strip() or street or f"Location {lid}"
        org_id = _ref_id(rec.get("managingOrganization"))

        buf.append(
            {
                "fhir_id": lid,
                "loc_int_id": stable_int_id("loc", lid),
                "name": name,
                "address": street,
                "city": city,
                "state": state,
                "zip": zip5,
                "phone": phone,
                "lat": lat,
                "lon": lon,
                "org_id": org_id,
                "addr_key": normalize_address_key(street, city, state, zip5),
            }
        )
        count += 1
        if len(buf) >= batch_size:
            _flush_arrow(con, "raw_locations", buf, schema)
    _flush_arrow(con, "raw_locations", buf, schema)
    return count


def _ingest_healthcare_services(con: duckdb.DuckDBPyConnection, path: Path, batch_size: int = 50000) -> int:
    schema = pa.schema(
        [
            ("location_fhir_id", pa.string()),
            ("org_id", pa.string()),
            ("nucc_code", pa.string()),
        ]
    )
    buf: list[dict[str, Any]] = []
    count = 0
    for rec in stream_ndjson_zst(path):
        if rec.get("active") is False:
            continue
        org_id = _ref_id(rec.get("providedBy"))
        loc_ids = [_ref_id(loc) for loc in (rec.get("location") or []) if _ref_id(loc)]
        codes = _extract_nucc_codes(rec.get("specialty"))
        if not loc_ids or not codes:
            continue
        for lid in loc_ids:
            for code in codes:
                buf.append({"location_fhir_id": lid, "org_id": org_id, "nucc_code": code})
                count += 1
                if len(buf) >= batch_size:
                    _flush_arrow(con, "raw_services", buf, schema)
    _flush_arrow(con, "raw_services", buf, schema)
    return count


def _ingest_insurance_plans(con: duckdb.DuckDBPyConnection, path: Path, batch_size: int = 50000) -> int:
    plan_schema = pa.schema(
        [
            ("fhir_id", pa.string()),
            ("plan_int_id", pa.int64()),
            ("name", pa.string()),
            ("owned_by_org_id", pa.string()),
            ("plan_type", pa.string()),
        ]
    )
    pn_schema = pa.schema(
        [
            ("plan_int_id", pa.int64()),
            ("network_fhir_id", pa.string()),
        ]
    )
    plan_buf: list[dict[str, Any]] = []
    pn_buf: list[dict[str, Any]] = []
    count = 0
    for rec in stream_ndjson_zst(path):
        status = str(rec.get("status") or "active").strip().lower()
        if status in ("retired", "inactive", "draft"):
            continue
        pid = str(rec.get("id") or "").strip()
        name = str(rec.get("name") or "").strip()
        if not pid or not name:
            continue
        plan_int_id = stable_int_id("plan", pid)
        owned_by = _ref_id(rec.get("ownedBy")) or _ref_id(rec.get("administeredBy"))

        plan_type = ""
        for t in rec.get("type") or []:
            if isinstance(t, dict):
                if t.get("text"):
                    plan_type = str(t["text"]).strip()
                    break
                for c in t.get("coding") or []:
                    if isinstance(c, dict):
                        plan_type = str(c.get("display") or c.get("code") or "").strip()
                        if plan_type:
                            break
            if plan_type:
                break

        plan_buf.append(
            {
                "fhir_id": pid,
                "plan_int_id": plan_int_id,
                "name": name,
                "owned_by_org_id": owned_by,
                "plan_type": plan_type,
            }
        )
        for net_id in _extract_network_refs(rec):
            pn_buf.append({"plan_int_id": plan_int_id, "network_fhir_id": net_id})
        count += 1
        if len(plan_buf) >= batch_size:
            _flush_arrow(con, "raw_insurance_plans", plan_buf, plan_schema)
        if len(pn_buf) >= batch_size:
            _flush_arrow(con, "raw_plan_networks", pn_buf, pn_schema)
    _flush_arrow(con, "raw_insurance_plans", plan_buf, plan_schema)
    _flush_arrow(con, "raw_plan_networks", pn_buf, pn_schema)
    return count


def _ingest_practitioners(con: duckdb.DuckDBPyConnection, path: Path, batch_size: int = 50000) -> int:
    schema = pa.schema(
        [
            ("id", pa.string()),
            ("npi", pa.string()),
            ("name", pa.string()),
            ("credentials", pa.string()),
            ("gender", pa.string()),
            ("languages", pa.string()),
        ]
    )
    buf: list[dict[str, Any]] = []
    count = 0
    for rec in stream_ndjson_zst(path):
        if rec.get("active") is False:
            continue
        pid = str(rec.get("id") or "").strip()
        if not pid:
            continue

        npi = ""
        for ident in rec.get("identifier") or []:
            if isinstance(ident, dict):
                sys_url = str(ident.get("system") or "").lower()
                if "npi" in sys_url or sys_url == NPI_SYSTEM:
                    npi = str(ident.get("value") or "").strip()
                    break

        full_name = ""
        credentials = ""
        use_rank = {"official": 0, "usual": 1, "": 2, "nickname": 3, "temp": 4, "maiden": 5, "old": 6}
        ranked_names = sorted(
            [nm for nm in (rec.get("name") or []) if isinstance(nm, dict)],
            key=lambda nm: use_rank.get(str(nm.get("use") or "").strip().lower(), 3),
        )
        for nm in ranked_names:
            given = " ".join(str(x).strip() for x in (nm.get("given") or []) if str(x).strip())
            family = str(nm.get("family") or "").strip()
            text = str(nm.get("text") or "").strip()
            candidate_name = " ".join(p for p in (given, family) if p).strip() or text
            if candidate_name:
                full_name = candidate_name
                suffixes = [str(s).strip() for s in (nm.get("suffix") or []) if str(s).strip()]
                credentials = ", ".join(suffixes)
                break
        if not full_name:
            continue

        gender = str(rec.get("gender") or "").strip().lower()
        langs: list[str] = []
        for comm in rec.get("communication") or []:
            if not isinstance(comm, dict):
                continue
            if comm.get("text"):
                langs.append(str(comm["text"]).strip())
            else:
                for coding in comm.get("coding") or []:
                    if isinstance(coding, dict):
                        val = str(coding.get("display") or coding.get("code") or "").strip()
                        if val:
                            langs.append(val)
        lang_str = ", ".join(dict.fromkeys(langs))

        buf.append(
            {
                "id": pid,
                "npi": npi,
                "name": full_name,
                "credentials": credentials,
                "gender": gender,
                "languages": lang_str,
            }
        )
        count += 1
        if len(buf) >= batch_size:
            _flush_arrow(con, "raw_practitioners", buf, schema)
    _flush_arrow(con, "raw_practitioners", buf, schema)
    return count


def _qualification_nucc_codes(rec: dict[str, Any]) -> list[str]:
    """NUCC codes of a Practitioner's own specialties, else those attached to its state licenses."""
    own: list[str] = []
    licensed: list[str] = []
    for qual in rec.get("qualification") or []:
        if not isinstance(qual, dict) or not isinstance(qual.get("code"), dict):
            continue
        # Go by the code's shape: the bulk files and the FHIR API give the same codes different system URLs.
        codes = [c for c in _extract_nucc_codes([qual["code"]]) if NUCC_CODE_RE.fullmatch(c)]
        (licensed if qual.get("issuer") else own).extend(codes)
    return list(dict.fromkeys(own or licensed))


def _ingest_practitioner_specialties(con: duckdb.DuckDBPyConnection, path: Path, batch_size: int = 50000) -> int:
    """Static mode: keep each active practitioner's id (no name or other personal details) and NUCC codes."""
    text = ["id", "npi", "name", "credentials", "gender", "languages"]
    prac_schema = pa.schema([(col, pa.string()) for col in text])
    spec_schema = pa.schema([("practitioner_id", pa.string()), ("nucc_code", pa.string())])
    prac_buf: list[dict[str, Any]] = []
    spec_buf: list[dict[str, Any]] = []
    count = 0
    for rec in stream_ndjson_zst(path):
        if rec.get("active") is False:
            continue
        pid = str(rec.get("id") or "").strip()
        if not pid:
            continue
        prac_buf.append({**dict.fromkeys(text, ""), "id": pid})
        spec_buf.extend({"practitioner_id": pid, "nucc_code": code} for code in _qualification_nucc_codes(rec))
        count += 1
        if len(prac_buf) >= batch_size:
            _flush_arrow(con, "raw_practitioners", prac_buf, prac_schema)
            _flush_arrow(con, "raw_prac_specialties", spec_buf, spec_schema)
    _flush_arrow(con, "raw_practitioners", prac_buf, prac_schema)
    _flush_arrow(con, "raw_prac_specialties", spec_buf, spec_schema)
    return count


def _ingest_practitioner_roles(con: duckdb.DuckDBPyConnection, path: Path, batch_size: int = 50000) -> int:
    role_schema = pa.schema(
        [
            ("practitioner_id", pa.string()),
            ("org_id", pa.string()),
            ("location_fhir_id", pa.string()),
            ("accepting_new_patients", pa.int32()),
        ]
    )
    spec_schema = pa.schema(
        [
            ("practitioner_id", pa.string()),
            ("location_fhir_id", pa.string()),
            ("nucc_code", pa.string()),
        ]
    )
    net_schema = pa.schema(
        [
            ("location_fhir_id", pa.string()),
            ("network_fhir_id", pa.string()),
        ]
    )
    role_buf: list[dict[str, Any]] = []
    spec_buf: list[dict[str, Any]] = []
    net_buf: list[dict[str, Any]] = []
    prac_net_buf: list[dict[str, Any]] = []
    prac_net_schema = pa.schema(
        [
            ("practitioner_id", pa.string()),
            ("network_fhir_id", pa.string()),
        ]
    )
    count = 0

    for rec in stream_ndjson_zst(path):
        if rec.get("active") is False:
            continue
        prac_id = _ref_id(rec.get("practitioner"))
        org_id = _ref_id(rec.get("organization"))
        loc_ids = [_ref_id(loc) for loc in (rec.get("location") or []) if _ref_id(loc)]
        net_ids = _extract_network_refs(rec)
        if prac_id and net_ids and not loc_ids:
            # CMS NPD publishes network participation as separate practitioner+network roles with no
            # location; rolled up later to every location where the practitioner practices.
            for nid in net_ids:
                prac_net_buf.append({"practitioner_id": prac_id, "network_fhir_id": nid})
            if len(prac_net_buf) >= batch_size:
                _flush_arrow(con, "raw_prac_networks", prac_net_buf, prac_net_schema)
            continue
        if not prac_id or not loc_ids:
            continue

        accepting = _extract_accepting_new_patients(rec)
        nucc_codes = _extract_nucc_codes(rec.get("specialty")) + _extract_nucc_codes(rec.get("code"))

        for lid in loc_ids:
            role_buf.append(
                {
                    "practitioner_id": prac_id,
                    "org_id": org_id,
                    "location_fhir_id": lid,
                    "accepting_new_patients": accepting,
                }
            )
            for code in dict.fromkeys(nucc_codes):
                spec_buf.append(
                    {
                        "practitioner_id": prac_id,
                        "location_fhir_id": lid,
                        "nucc_code": code,
                    }
                )
            for nid in net_ids:
                net_buf.append({"location_fhir_id": lid, "network_fhir_id": nid})
        count += 1
        if len(role_buf) >= batch_size:
            _flush_arrow(con, "raw_roles", role_buf, role_schema)
        if len(spec_buf) >= batch_size:
            _flush_arrow(con, "raw_role_specialties", spec_buf, spec_schema)
        if len(net_buf) >= batch_size:
            _flush_arrow(con, "raw_role_networks", net_buf, net_schema)

    _flush_arrow(con, "raw_roles", role_buf, role_schema)
    _flush_arrow(con, "raw_role_specialties", spec_buf, spec_schema)
    _flush_arrow(con, "raw_role_networks", net_buf, net_schema)
    _flush_arrow(con, "raw_prac_networks", prac_net_buf, prac_net_schema)
    return count


def _ingest_org_affiliations(con: duckdb.DuckDBPyConnection, path: Path, batch_size: int = 50000) -> int:
    schema = pa.schema(
        [
            ("participating_org_id", pa.string()),
            ("location_fhir_id", pa.string()),
            ("network_fhir_id", pa.string()),
        ]
    )
    buf: list[dict[str, Any]] = []
    count = 0
    for rec in stream_ndjson_zst(path):
        if rec.get("active") is False:
            continue
        org_id = _ref_id(rec.get("participatingOrganization")) or _ref_id(rec.get("organization"))
        loc_ids = [_ref_id(loc) for loc in (rec.get("location") or []) if _ref_id(loc)]
        net_ids = _extract_network_refs(rec)
        if not net_ids:
            continue
        if loc_ids:
            for lid in loc_ids:
                for nid in net_ids:
                    buf.append(
                        {
                            "participating_org_id": org_id,
                            "location_fhir_id": lid,
                            "network_fhir_id": nid,
                        }
                    )
                    count += 1
        elif org_id:
            # No explicit location on affiliation -> roll up to all locations managed by participating_org_id
            for nid in net_ids:
                buf.append(
                    {
                        "participating_org_id": org_id,
                        "location_fhir_id": "",
                        "network_fhir_id": nid,
                    }
                )
                count += 1
        if len(buf) >= batch_size:
            _flush_arrow(con, "raw_org_affiliations", buf, schema)
    _flush_arrow(con, "raw_org_affiliations", buf, schema)
    return count


def run_transform(
    manifest: ReleaseManifest,
    config: IngestConfig,
    store: StateStore,
    snapshot_dir: Path,
) -> dict[str, Any]:
    """Stream-ingest CMS NPD files into DuckDB, geocode missing coords, normalize, and write Parquet snapshot + plans.json."""
    config.work_dir.mkdir(parents=True, exist_ok=True)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    downloads_dir = config.work_dir / "downloads"
    duckdb_temp_dir = config.work_dir / "duckdb_tmp"
    duckdb_temp_dir.mkdir(parents=True, exist_ok=True)

    # Load specialty thesaurus lookup
    if not config.specialty_lookup_path.exists():
        raise FileNotFoundError(
            f"Specialty lookup not found at {config.specialty_lookup_path}. Run scripts/build_thesaurus.py first."
        )
    specialty_lookup: dict[str, dict[str, Any]] = json.loads(
        config.specialty_lookup_path.read_text(encoding="utf-8")
    )

    con = duckdb.connect(":memory:")
    try:
        con.execute(f"SET memory_limit = '{config.duckdb_memory_limit}';")
        con.execute(f"SET threads = {int(config.duckdb_threads)};")
        con.execute("SET preserve_insertion_order = false;")
        con.execute(f"SET temp_directory = '{duckdb_temp_dir.as_posix()}';")

        _create_staging_tables(con)

        # Register specialties lookup table
        spec_tbl = pa.table(
            {
                "id": pa.array([int(v["id"]) for v in specialty_lookup.values()], type=pa.int64()),
                "nucc_code": pa.array(list(specialty_lookup.keys()), type=pa.string()),
                "display_name": pa.array([str(v["display_name"]) for v in specialty_lookup.values()], type=pa.string()),
            }
        )
        con.register("_spec_lookup", spec_tbl)
        con.execute("CREATE TABLE specialties AS SELECT id, nucc_code, display_name FROM _spec_lookup ORDER BY id;")
        con.unregister("_spec_lookup")

        # Validate all required CMS NPD resources are present before downloading or exporting
        validate_manifest(manifest)

        # Stream each required .ndjson.zst release file (supporting multi-file shards)
        # Immediately unlink downloaded remote .zst files after ingest to keep Cloud Run /tmp tmpfs tiny.
        #
        # A static site never publishes clinician names (the SPA reads rosters from the CMS API), so that mode
        # keeps only clinician ids and specialties and exports just the tables the static builder reads.
        static_mode = config.site_mode == "static"
        ingest_counts: dict[str, int] = {}
        scope = config.region_scope
        zip5_scope = scope.zip5s if scope is not None and scope.active else None

        def _ingest_scoped_locations(c: duckdb.DuckDBPyConnection, p: Path) -> int:
            return _ingest_locations(c, p, zip5_scope=zip5_scope)

        handlers = [
            ("01-Organization", _ingest_organizations),
            ("02-Location", _ingest_scoped_locations),
            ("04-HealthcareService", _ingest_healthcare_services),
            ("05-InsurancePlan", _ingest_insurance_plans),
            ("06-Practitioner", _ingest_practitioner_specialties if static_mode else _ingest_practitioners),
            ("07-PractitionerRole", _ingest_practitioner_roles),
            ("08-OrganizationAffiliation", _ingest_org_affiliations),
        ]
        for key, fn in handlers:
            total_rows = 0
            for rel_file in manifest.iter_files(key):
                was_preexisting = bool(rel_file.local_path and rel_file.local_path.exists())
                local_file = download_release_file(rel_file, downloads_dir)
                try:
                    total_rows += fn(con, local_file)
                finally:
                    if not was_preexisting and local_file.exists():
                        local_file.unlink(missing_ok=True)
                        rel_file.local_path = None
            ingest_counts[key] = total_rows
            logger.info("Stream-ingested %s: %d projected rows", key, total_rows)

        if static_mode:
            # CMS puts a clinician's NUCC codes on Practitioner.qualification nearly always but on fewer than half
            # of the roles, so use the clinician's own codes wherever the role lists none.
            con.execute(
                """
                INSERT INTO raw_role_specialties (practitioner_id, location_fhir_id, nucc_code)
                SELECT DISTINCT r.practitioner_id, r.location_fhir_id, ps.nucc_code
                FROM raw_roles r
                JOIN raw_prac_specialties ps ON ps.practitioner_id = r.practitioner_id
                WHERE NOT EXISTS (
                    SELECT 1 FROM raw_role_specialties rs
                    WHERE rs.practitioner_id = r.practitioner_id AND rs.location_fhir_id = r.location_fhir_id
                );
                DROP TABLE raw_prac_specialties;
                """
            )

        # Incremental geocoding for locations lacking position coordinates
        geo_stats = geocode_missing_locations(
            con=con,
            store=store,
            zcta_path=config.zcta_path,
            work_dir=config.work_dir,
            census_enabled=(config.census_geocoder_enabled and not config.sample_mode),
            batch_size=config.census_batch_size,
        )

        # Deduplicate raw_orgs by primary key first so downstream LEFT JOINs never multiply rows
        con.execute(
            """
            CREATE TABLE dedup_orgs AS
            SELECT id, name, org_type, is_network, part_of_id
            FROM (
                SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY name, org_type) AS rn
                FROM raw_orgs
            )
            WHERE rn = 1;
            DROP TABLE raw_orgs;
            """
        )

        # Build normalized final tables with strict PK deduplication
        con.execute(
            """
            CREATE TABLE organizations AS
            SELECT id, name, org_type AS type
            FROM dedup_orgs
            WHERE NOT is_network;
            """
        )

        # Networks (Organizations of type 'ntwk' with payer name resolved via partOf)
        raw_nets = con.execute(
            """
            WITH plan_payers AS (
                -- CMS network orgs carry no partOf; fall back to the owner of a plan that lists the network
                SELECT rpn.network_fhir_id, MIN(o.name) AS payer_name
                FROM raw_plan_networks rpn
                JOIN raw_insurance_plans ip ON ip.plan_int_id = rpn.plan_int_id
                JOIN dedup_orgs o ON o.id = ip.owned_by_org_id
                GROUP BY rpn.network_fhir_id
            )
            SELECT
                n.id AS fhir_id,
                n.name AS name,
                COALESCE(p.name, pp.payer_name, '') AS payer_name
            FROM dedup_orgs n
            LEFT JOIN dedup_orgs p ON p.id = n.part_of_id
            LEFT JOIN plan_payers pp ON pp.network_fhir_id = n.id
            WHERE n.is_network
            ORDER BY n.id;
            """
        ).fetchall()
        net_tbl = pa.table(
            {
                "id": pa.array([stable_int_id("net", r[0]) for r in raw_nets], type=pa.int64()),
                "fhir_id": pa.array([r[0] for r in raw_nets], type=pa.string()),
                "name": pa.array([r[1] for r in raw_nets], type=pa.string()),
                "payer_name": pa.array([r[2] for r in raw_nets], type=pa.string()),
            }
        )
        con.register("_nets_arrow", net_tbl)
        con.execute(
            """
            CREATE TABLE networks AS
            SELECT id, fhir_id, name, payer_name
            FROM (
                SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY fhir_id) AS rn
                FROM _nets_arrow
            )
            WHERE rn = 1;
            """
        )
        con.unregister("_nets_arrow")

        con.execute(
            """
            CREATE TABLE insurance_plans AS
            SELECT id, fhir_id, name, payer_name, plan_type
            FROM (
                SELECT
                    p.plan_int_id AS id,
                    p.fhir_id,
                    p.name,
                    COALESCE(o.name, '') AS payer_name,
                    p.plan_type,
                    ROW_NUMBER() OVER (PARTITION BY p.plan_int_id ORDER BY p.fhir_id, p.name) AS rn
                FROM raw_insurance_plans p
                LEFT JOIN dedup_orgs o ON o.id = p.owned_by_org_id
            )
            WHERE rn = 1
            ORDER BY id;
            DROP TABLE raw_insurance_plans;
            DROP TABLE dedup_orgs;
            """
        )

        con.execute(
            """
            CREATE TABLE plan_networks AS
            SELECT DISTINCT
                rpn.plan_int_id AS plan_id,
                n.id AS network_id
            FROM raw_plan_networks rpn
            JOIN insurance_plans ip ON ip.id = rpn.plan_int_id
            JOIN networks n ON n.fhir_id = rpn.network_fhir_id;
            DROP TABLE raw_plan_networks;
            """
        )

        # Deduplicate valid geocoded locations on loc_int_id (guarding against 52-bit hash collisions)
        # and backfill missing managingOrganization from raw_roles / raw_services.
        collision_cnt = con.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT loc_int_id
                FROM (SELECT DISTINCT loc_int_id, fhir_id FROM raw_locations WHERE lat IS NOT NULL AND lon IS NOT NULL)
                GROUP BY loc_int_id
                HAVING COUNT(*) > 1
            );
            """
        ).fetchone()
        if collision_cnt and int(collision_cnt[0]) > 0:
            logger.warning("Detected %d 52-bit loc_int_id hash collisions; deduplicating deterministically.", int(collision_cnt[0]))

        con.execute(
            """
            CREATE TABLE valid_locations AS
            WITH fallback_orgs AS (
                SELECT location_fhir_id, FIRST(org_id ORDER BY org_id) AS fallback_org_id
                FROM (
                    SELECT location_fhir_id, org_id FROM raw_roles WHERE org_id <> ''
                    UNION ALL
                    SELECT location_fhir_id, org_id FROM raw_services WHERE org_id <> ''
                )
                GROUP BY location_fhir_id
            ),
            dedup_locs AS (
                SELECT
                    l.loc_int_id AS id,
                    l.fhir_id,
                    l.name,
                    l.address,
                    l.city,
                    l.state,
                    l.zip,
                    l.phone,
                    ROUND(l.lat, 6) AS lat,
                    ROUND(l.lon, 6) AS lon,
                    COALESCE(NULLIF(l.org_id, ''), fo.fallback_org_id) AS raw_org_id,
                    ROW_NUMBER() OVER (PARTITION BY l.loc_int_id ORDER BY l.fhir_id, l.name) AS rn
                FROM raw_locations l
                LEFT JOIN fallback_orgs fo ON fo.location_fhir_id = l.fhir_id
                WHERE l.lat IS NOT NULL AND l.lon IS NOT NULL
            )
            SELECT
                dl.id,
                dl.fhir_id,
                dl.name,
                dl.address,
                dl.city,
                dl.state,
                dl.zip,
                dl.phone,
                dl.lat,
                dl.lon,
                CASE WHEN dl.raw_org_id IN (SELECT id FROM organizations) THEN dl.raw_org_id ELSE NULL END AS org_id
            FROM dedup_locs dl
            WHERE dl.rn = 1;
            DROP TABLE raw_locations;
            """
        )

        con.execute(
            """
            CREATE TABLE practitioners AS
            SELECT id, npi, name, credentials, gender, languages
            FROM (
                SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY name) AS rn
                FROM raw_practitioners
            )
            WHERE rn = 1;
            DROP TABLE raw_practitioners;
            """
        )

        # Location <-> Practitioner with aggregated integer specialty IDs
        con.execute(
            """
            CREATE TABLE location_practitioners AS
            WITH role_agg AS (
                SELECT
                    l.id AS location_id,
                    r.practitioner_id,
                    MAX(r.accepting_new_patients) AS accepting_new_patients
                FROM raw_roles r
                JOIN valid_locations l ON l.fhir_id = r.location_fhir_id
                JOIN practitioners p ON p.id = r.practitioner_id
                GROUP BY l.id, r.practitioner_id
            ),
            spec_agg AS (
                SELECT
                    l.id AS location_id,
                    rs.practitioner_id,
                    STRING_AGG(CAST(s.id AS VARCHAR), ',' ORDER BY s.id) AS specialty_ids
                FROM (
                    SELECT DISTINCT location_fhir_id, practitioner_id, nucc_code
                    FROM raw_role_specialties
                ) rs
                JOIN valid_locations l ON l.fhir_id = rs.location_fhir_id
                JOIN specialties s ON s.nucc_code = rs.nucc_code
                GROUP BY l.id, rs.practitioner_id
            )
            SELECT
                ra.location_id,
                ra.practitioner_id,
                COALESCE(sa.specialty_ids, '') AS specialty_ids,
                ra.accepting_new_patients
            FROM role_agg ra
            LEFT JOIN spec_agg sa
              ON sa.location_id = ra.location_id AND sa.practitioner_id = ra.practitioner_id;
            DROP TABLE raw_roles;
            """
        )

        # Roll up specialties to Location level from PractitionerRole + HealthcareService
        con.execute(
            """
            CREATE TABLE location_specialties AS
            SELECT DISTINCT location_id, specialty_id
            FROM (
                SELECT l.id AS location_id, s.id AS specialty_id
                FROM raw_role_specialties rs
                JOIN valid_locations l ON l.fhir_id = rs.location_fhir_id
                JOIN specialties s ON s.nucc_code = rs.nucc_code
                UNION ALL
                SELECT l.id AS location_id, s.id AS specialty_id
                FROM raw_services sv
                JOIN valid_locations l ON l.fhir_id = sv.location_fhir_id
                JOIN specialties s ON s.nucc_code = sv.nucc_code
            );
            DROP TABLE raw_role_specialties;
            DROP TABLE raw_services;
            """
        )

        # Roll up networks to Location level from PractitionerRole.network + OrganizationAffiliation.network
        con.execute(
            """
            CREATE TABLE location_networks AS
            SELECT DISTINCT location_id, network_id
            FROM (
                -- From PractitionerRole.network
                SELECT l.id AS location_id, n.id AS network_id
                FROM raw_role_networks rn
                JOIN valid_locations l ON l.fhir_id = rn.location_fhir_id
                JOIN networks n ON n.fhir_id = rn.network_fhir_id
                UNION ALL
                -- From practitioner-level network roles (no location) via where the practitioner practices
                SELECT lp.location_id, n.id AS network_id
                FROM raw_prac_networks pn
                JOIN location_practitioners lp ON lp.practitioner_id = pn.practitioner_id
                JOIN networks n ON n.fhir_id = pn.network_fhir_id
                UNION ALL
                -- From OrganizationAffiliation with explicit location
                SELECT l.id AS location_id, n.id AS network_id
                FROM raw_org_affiliations oa
                JOIN valid_locations l ON l.fhir_id = oa.location_fhir_id
                JOIN networks n ON n.fhir_id = oa.network_fhir_id
                WHERE oa.location_fhir_id <> ''
                UNION ALL
                -- From OrganizationAffiliation without explicit location (applies to org's locations)
                SELECT l.id AS location_id, n.id AS network_id
                FROM raw_org_affiliations oa
                JOIN valid_locations l ON l.org_id = oa.participating_org_id
                JOIN networks n ON n.fhir_id = oa.network_fhir_id
                WHERE oa.location_fhir_id = ''
            );
            DROP TABLE raw_role_networks;
            DROP TABLE raw_prac_networks;
            DROP TABLE raw_org_affiliations;
            """
        )

        # Final grouped facility-level locations table
        con.execute(
            """
            CREATE TABLE locations AS
            WITH lp_stats AS (
                SELECT
                    location_id,
                    COUNT(*) AS practitioner_count,
                    MAX(accepting_new_patients) AS accepting_new_patients
                FROM location_practitioners
                GROUP BY location_id
            ),
            primary_spec AS (
                SELECT
                    ls.location_id,
                    FIRST(s.display_name ORDER BY ls.specialty_id) AS primary_specialty
                FROM location_specialties ls
                JOIN specialties s ON s.id = ls.specialty_id
                GROUP BY ls.location_id
            )
            SELECT
                l.id,
                l.fhir_id,
                l.name,
                l.address,
                l.city,
                l.state,
                l.zip,
                l.phone,
                l.lat,
                l.lon,
                l.org_id,
                CASE
                    WHEN COALESCE(o.type, '') = 'bus' AND COALESCE(st.practitioner_count, 0) <= 1
                        THEN 'individual'
                    WHEN l.org_id IS NULL AND COALESCE(st.practitioner_count, 0) = 1
                        THEN 'individual'
                    ELSE 'organization'
                END AS provider_type,
                COALESCE(st.accepting_new_patients, 0) AS accepting_new_patients,
                CAST(COALESCE(st.practitioner_count, 0) AS INTEGER) AS practitioner_count,
                COALESCE(ps.primary_specialty, '') AS primary_specialty
            FROM valid_locations l
            LEFT JOIN organizations o ON o.id = l.org_id
            LEFT JOIN lp_stats st ON st.location_id = l.id
            LEFT JOIN primary_spec ps ON ps.location_id = l.id;
            DROP TABLE valid_locations;
            """
        )

        if zip5_scope is not None:
            # Region-scoped ingest: keep only reference rows reachable from in-scope locations, so the D1
            # write volume scales with the region instead of the nation (7.6M practitioners, 2M orgs).
            con.execute(
                """
                DELETE FROM practitioners
                WHERE id NOT IN (SELECT DISTINCT practitioner_id FROM location_practitioners);
                DELETE FROM organizations
                WHERE id NOT IN (SELECT DISTINCT org_id FROM locations WHERE org_id IS NOT NULL);
                DELETE FROM networks
                WHERE id NOT IN (SELECT DISTINCT network_id FROM location_networks);
                DELETE FROM plan_networks
                WHERE network_id NOT IN (SELECT id FROM networks);
                DELETE FROM insurance_plans
                WHERE id NOT IN (SELECT DISTINCT plan_id FROM plan_networks);
                """
            )

        if not static_mode:
            # Pre-aggregated FTS5 source table (1 row per location; practitioner_names capped at 8,000 chars
            # so no single hospital row can ever breach Cloudflare D1's hard 100 KB SQL statement limit).
            con.execute(
                """
                CREATE TABLE name_fts_source AS
                WITH prac_names AS (
                    SELECT
                        lp.location_id,
                        LEFT(
                            STRING_AGG(
                                CASE WHEN p.credentials <> '' THEN p.name || ' ' || p.credentials ELSE p.name END,
                                ' | '
                                ORDER BY p.name
                            ),
                            8000
                        ) AS practitioner_names
                    FROM location_practitioners lp
                    JOIN practitioners p ON p.id = lp.practitioner_id
                    GROUP BY lp.location_id
                )
                SELECT
                    l.id AS location_id,
                    COALESCE(o.name, '') AS org_name,
                    l.name AS location_name,
                    COALESCE(pn.practitioner_names, '') AS practitioner_names,
                    l.city,
                    l.state,
                    l.zip
                FROM locations l
                LEFT JOIN organizations o ON o.id = l.org_id
                LEFT JOIN prac_names pn ON pn.location_id = l.id;
                """
            )

        loc_total_row = con.execute("SELECT COUNT(*) FROM locations").fetchone()
        if not loc_total_row or int(loc_total_row[0]) == 0:
            raise RuntimeError(
                "Transformed CMS NPD release produced 0 valid locations; aborting before exporting snapshot."
            )

        # Export all normalized tables to Parquet snapshot directory
        table_counts: dict[str, int] = {}
        for tbl_name in STATIC_SNAPSHOT_TABLES if static_mode else SNAPSHOT_TABLES:
            out_parquet = snapshot_dir / f"{tbl_name}.parquet"
            con.execute(f"COPY {tbl_name} TO '{out_parquet.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD);")
            cnt = con.execute(f"SELECT COUNT(*) FROM {tbl_name}").fetchone()
            table_counts[tbl_name] = int(cnt[0]) if cnt else 0

        # Emit compact static plans/networks autocomplete JSON for SPA
        plans_rows = con.execute(
            """
            SELECT
                ip.id,
                ip.name,
                ip.payer_name,
                ip.plan_type,
                LIST(pn.network_id ORDER BY pn.network_id) AS network_ids
            FROM insurance_plans ip
            LEFT JOIN plan_networks pn ON pn.plan_id = ip.id
            GROUP BY ip.id, ip.name, ip.payer_name, ip.plan_type
            ORDER BY ip.payer_name, ip.name;
            """
        ).fetchall()

        networks_rows = con.execute(
            """
            SELECT id, name, payer_name
            FROM networks
            ORDER BY payer_name, name;
            """
        ).fetchall()

        plans_bundle: dict[str, Any] = {
            "version": 1,
            "release_date": manifest.release_date,
            "plans": [
                {
                    "id": int(r[0]),
                    "name": str(r[1]),
                    "payer": str(r[2] or ""),
                    "type": str(r[3] or ""),
                    "network_ids": [int(nid) for nid in (r[4] or []) if nid is not None],
                }
                for r in plans_rows
            ],
            "networks": [
                {
                    "id": int(r[0]),
                    "name": str(r[1]),
                    "payer": str(r[2] or ""),
                }
                for r in networks_rows
            ],
        }

        if zip5_scope is not None:
            # Tell the SPA where the data is, so the map opens on the region instead of the default view.
            center = con.execute("SELECT MEDIAN(lat), MEDIAN(lon), COUNT(*) FROM locations").fetchone()
            if center and center[2]:
                plans_bundle["region"] = {
                    "label": scope.label if scope is not None else "",
                    "lat": round(float(center[0]), 5),
                    "lon": round(float(center[1]), 5),
                    "zoom": 11,
                }

        config.plans_web_out.parent.mkdir(parents=True, exist_ok=True)
        config.plans_web_out.write_text(
            json.dumps(plans_bundle, separators=(",", ":"), ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        # Also copy plans.json into built web/dist/data/ if dist already exists (for Cloud Run Pages deploy)
        dist_plans = config.web_dist_dir / "data" / "plans.json"
        if config.web_dist_dir.exists():
            dist_plans.parent.mkdir(parents=True, exist_ok=True)
            dist_plans.write_text(
                json.dumps(plans_bundle, separators=(",", ":"), ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

        logger.info("Transform complete. Table counts: %s", table_counts)
        return {
            "ingest_counts": ingest_counts,
            "geocode": geo_stats,
            "table_counts": table_counts,
            "plans_count": len(plans_bundle["plans"]),
            "networks_count": len(plans_bundle["networks"]),
        }
    finally:
        con.close()
