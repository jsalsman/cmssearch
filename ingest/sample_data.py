"""Generate a realistic HL7 FHIR US NDH sample release (.ndjson.zst) for local testing (--sample).

Covers all 7 ingested CMS NPD public use files:
  - 01-Organization.ndjson.zst (hospitals, clinics, payer organizations, and 'ntwk' Network resources)
  - 02-Location.ndjson.zst (facilities across Boston, NYC, DC, Chicago, Austin, SF, Seattle;
    includes both geocoded locations and locations missing coordinates to exercise geocoder/ZCTA fallback)
  - 04-HealthcareService.ndjson.zst
  - 05-InsurancePlan.ndjson.zst (Medicare Advantage, ACA Marketplace, Commercial PPO/HMO/EPO plans)
  - 06-Practitioner.ndjson.zst (doctors, NPs, PAs, optometrists, dentists, therapists)
  - 07-PractitionerRole.ndjson.zst (active + inactive roles, NUCC taxonomies, networks, new-patient flags)
  - 08-OrganizationAffiliation.ndjson.zst (facility/org network affiliations)
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import zstandard as zstd

from ingest.manifest import ReleaseFile, ReleaseManifest, compute_manifest_hash

NEW_PATIENTS_EXT = "http://hl7.org/fhir/us/ndh/StructureDefinition/base-ext-newpatients"
NETWORK_REF_EXT = "http://hl7.org/fhir/us/ndh/StructureDefinition/base-ext-network-reference"
NUCC_SYSTEM = "http://nucc.org/provider-taxonomy"
NPI_SYSTEM = "http://hl7.org/fhir/sid/us-npi"


def _write_ndjson_zst(path: Path, records: list[dict[str, Any]]) -> tuple[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    compressor = zstd.ZstdCompressor(level=3)
    raw_lines = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records).encode("utf-8")
    compressed = compressor.compress(raw_lines)
    path.write_bytes(compressed)
    checksum = hashlib.sha256(compressed).hexdigest()
    return checksum, len(compressed)


def _org(org_id: str, name: str, org_type: str, part_of: str | None = None) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "resourceType": "Organization",
        "id": org_id,
        "active": True,
        "name": name,
        "type": [
            {
                "coding": [
                    {
                        "system": "http://terminology.hl7.org/CodeSystem/organization-type",
                        "code": org_type,
                    }
                ]
            }
        ],
    }
    if part_of:
        rec["partOf"] = {"reference": f"Organization/{part_of}"}
    return rec


def _loc(
    loc_id: str,
    name: str,
    address: str,
    city: str,
    state: str,
    zip_code: str,
    phone: str,
    org_id: str,
    lat: float | None,
    lon: float | None,
    status: str = "active",
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "resourceType": "Location",
        "id": loc_id,
        "status": status,
        "name": name,
        "telecom": [{"system": "phone", "value": phone}],
        "address": {
            "line": [address],
            "city": city,
            "state": state,
            "postalCode": zip_code,
        },
        "managingOrganization": {"reference": f"Organization/{org_id}"},
    }
    if lat is not None and lon is not None:
        rec["position"] = {"latitude": lat, "longitude": lon}
    return rec


def _prac(
    prac_id: str,
    npi: str,
    given: str,
    family: str,
    suffix: str,
    gender: str,
    languages: list[str],
) -> dict[str, Any]:
    return {
        "resourceType": "Practitioner",
        "id": prac_id,
        "active": True,
        "identifier": [{"system": NPI_SYSTEM, "value": npi}],
        "name": [
            {
                "use": "official",
                "family": family,
                "given": [given],
                "suffix": [suffix] if suffix else [],
            }
        ],
        "gender": gender,
        "communication": [{"text": lang} for lang in languages],
    }


def _role(
    role_id: str,
    prac_id: str,
    org_id: str,
    loc_id: str,
    nucc_codes: list[str],
    accepting: bool,
    network_ids: list[str],
    active: bool = True,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "resourceType": "PractitionerRole",
        "id": role_id,
        "active": active,
        "practitioner": {"reference": f"Practitioner/{prac_id}"},
        "organization": {"reference": f"Organization/{org_id}"},
        "location": [{"reference": f"Location/{loc_id}"}],
        "specialty": [
            {"coding": [{"system": NUCC_SYSTEM, "code": code}]} for code in nucc_codes
        ],
        "extension": [
            {
                "url": NEW_PATIENTS_EXT,
                "extension": [
                    {
                        "url": "acceptingPatients",
                        "valueCodeableConcept": {
                            "coding": [{"code": "newpt" if accepting else "no"}]
                        },
                    }
                ],
            }
        ],
    }
    for net_id in network_ids:
        rec["extension"].append(
            {
                "url": NETWORK_REF_EXT,
                "valueReference": {"reference": f"Organization/{net_id}"},
            }
        )
    return rec


def generate_sample_release(dest_dir: Path, release_date: str = "2026-12-02") -> ReleaseManifest:
    """Create compressed .ndjson.zst sample files and return a ReleaseManifest pointing to them."""
    dest_dir.mkdir(parents=True, exist_ok=True)

    organizations: list[dict[str, Any]] = [
        # Clinical Organizations (hospitals, health systems, clinics, individual practices)
        _org("org-mgh", "Massachusetts General Hospital", "prov"),
        _org("org-bwh", "Brigham and Women's Hospital", "prov"),
        _org("org-boston-eye", "Beacon Hill Eye & Vision Institute", "prov"),
        _org("org-charles-pcp", "Charles River Family Medicine", "prov"),
        _org("org-cambridge-dental", "Harvard Square Dental Group", "prov"),
        _org("org-nyu", "NYU Langone Health", "prov"),
        _org("org-mt-sinai", "Mount Sinai Heart & Vascular Center", "prov"),
        _org("org-chelsea-bh", "Chelsea Behavioral Health Associates", "prov"),
        _org("org-gw-hosp", "George Washington University Hospital", "prov"),
        _org("org-dc-fqhc", "Capital Community Health Center", "prov"),
        _org("org-nw-memorial", "Northwestern Memorial Hospital", "prov"),
        _org("org-chicago-ortho", "Lakefront Orthopedics & Sports Medicine", "prov"),
        _org("org-austin-med", "Dell Seton Medical Center", "prov"),
        _org("org-austin-derm", "Dr. Maya Patel Dermatology", "bus"),
        _org("org-ucsf", "UCSF Medical Center at Parnassus", "prov"),
        _org("org-sf-peds", "Golden Gate Pediatrics", "prov"),
        _org("org-sf-peds-2", "GOLDEN GATE PEDIATRICS", "prov"),
        _org("org-uw-med", "UW Medical Center - Montlake", "prov"),
        _org("org-seattle-urgent", "Emerald City Urgent Care", "prov"),
        # Inactive org (should be filtered out)
        {
            "resourceType": "Organization",
            "id": "org-inactive",
            "active": False,
            "name": "Closed Historical Clinic",
            "type": [{"coding": [{"code": "prov"}]}],
        },
        # Payer organizations
        _org("payer-bcbs", "Blue Cross Blue Shield", "pay"),
        _org("payer-uhc", "UnitedHealthcare", "pay"),
        _org("payer-aetna", "Aetna", "pay"),
        _org("payer-cigna", "Cigna Healthcare", "pay"),
        _org("payer-medicare", "CMS Medicare Advantage", "pay"),
        # Network organizations (FHIR US NDH stores Networks as Organization type 'ntwk')
        _org("net-bcbs-ppo", "BlueCard National PPO Network", "ntwk", part_of="payer-bcbs"),
        _org("net-bcbs-hmo", "Blue Value HMO Network", "ntwk", part_of="payer-bcbs"),
        _org("net-uhc-choice", "UnitedHealthcare Choice Plus Network", "ntwk", part_of="payer-uhc"),
        _org("net-uhc-ma", "UHC Medicare Advantage National Network", "ntwk", part_of="payer-uhc"),
        _org("net-aetna-open", "Aetna Open Choice PPO Network", "ntwk", part_of="payer-aetna"),
        _org("net-cigna-oap", "Cigna Open Access Plus Network", "ntwk", part_of="payer-cigna"),
        _org("net-medicare-all", "Original Medicare Participating Network", "ntwk", part_of="payer-medicare"),
    ]

    locations: list[dict[str, Any]] = [
        # Boston Metro (primary demo area)
        _loc("loc-mgh-main", "Massachusetts General Hospital - Main Campus", "55 Fruit St", "Boston", "MA", "02114", "(617) 726-2000", "org-mgh", 42.3631, -71.0686),
        _loc("loc-mgh-heart", "MGH Corrigan Minehan Heart Center", "55 Fruit St, Yawkey Bldg", "Boston", "MA", "02114", "(617) 726-8200", "org-mgh", 42.3618, -71.0672),
        _loc("loc-bwh-main", "Brigham and Women's Hospital", "75 Francis St", "Boston", "MA", "02115", "(617) 732-5500", "org-bwh", 42.3360, -71.1072),
        _loc("loc-boston-eye", "Beacon Hill Eye & Vision Institute", "142 Charles St", "Boston", "MA", "02114", "(617) 555-0142", "org-boston-eye", 42.3596, -71.0709),
        _loc("loc-charles-pcp", "Charles River Family Medicine", "285 Newbury St, Suite 300", "Boston", "MA", "02115", "(617) 555-0188", "org-charles-pcp", 42.3490, -71.0840),
        # Intentionally missing position coordinates -> exercises ZCTA centroid fallback!
        _loc("loc-cambridge-dental", "Harvard Square Dental Group", "1380 Massachusetts Ave", "Cambridge", "MA", "02138", "(617) 555-0211", "org-cambridge-dental", None, None),
        _loc("loc-brookline-bh", "Coolidge Corner Psychiatry & Therapy", "1318 Beacon St", "Brookline", "MA", "02445", "(617) 555-0244", "org-chelsea-bh", 42.3422, -71.1214),
        # New York Metro
        _loc("loc-nyu-tisch", "NYU Langone Tisch Hospital", "550 First Ave", "New York", "NY", "10016", "(212) 263-7300", "org-nyu", 40.7421, -73.9740),
        _loc("loc-mt-sinai-heart", "Mount Sinai Heart Center", "1190 Fifth Ave", "New York", "NY", "10029", "(212) 241-6500", "org-mt-sinai", 40.7903, -73.9524),
        _loc("loc-chelsea-bh", "Chelsea Behavioral Health Associates", "215 W 23rd St", "New York", "NY", "10011", "(212) 555-0194", "org-chelsea-bh", 40.7445, -73.9963),
        # Washington DC
        _loc("loc-gw-hosp", "George Washington University Hospital", "900 23rd St NW", "Washington", "DC", "20037", "(202) 715-4000", "org-gw-hosp", 38.9012, -77.0504),
        _loc("loc-dc-fqhc", "Capital Community Health Center", "1400 U St NW", "Washington", "DC", "20009", "(202) 555-0167", "org-dc-fqhc", 38.9171, -77.0321),
        # Chicago
        _loc("loc-nw-memorial", "Northwestern Memorial Hospital", "251 E Huron St", "Chicago", "IL", "60611", "(312) 926-2000", "org-nw-memorial", 41.8949, -71.0686 if False else -87.6213),
        _loc("loc-chicago-ortho", "Lakefront Orthopedics & Sports Medicine", "676 N St Clair St", "Chicago", "IL", "60611", "(312) 555-0133", "org-chicago-ortho", 41.8940, -87.6227),
        # Austin
        _loc("loc-austin-med", "Dell Seton Medical Center", "1500 Red River St", "Austin", "TX", "78701", "(512) 324-7000", "org-austin-med", 30.2756, -97.7347),
        # Individual practice missing lat/lon -> exercises ZCTA fallback
        _loc("loc-austin-derm", "Dr. Maya Patel Dermatology", "3000 N IH-35, Ste 210", "Austin", "TX", "78705", "(512) 555-0175", "org-austin-derm", None, None),
        # San Francisco
        _loc("loc-ucsf-main", "UCSF Medical Center at Parnassus", "505 Parnassus Ave", "San Francisco", "CA", "94143", "(415) 476-1000", "org-ucsf", 37.7631, -122.4586),
        _loc("loc-sf-peds", "Golden Gate Pediatrics", "2351 Clay St", "San Francisco", "CA", "94115", "(415) 555-0155", "org-sf-peds", 37.7908, -122.4316),
        # Seattle
        _loc("loc-uw-med", "UW Medical Center - Montlake", "1959 NE Pacific St", "Seattle", "WA", "98195", "(206) 598-3300", "org-uw-med", 47.6499, -122.3075),
        _loc("loc-seattle-urgent", "Emerald City Urgent Care", "1101 Madison St", "Seattle", "WA", "98104", "(206) 555-0181", "org-seattle-urgent", 47.6085, -122.3237),
        # Inactive location (should be filtered out)
        _loc("loc-closed", "Closed Walk-In Clinic", "100 Old St", "Boston", "MA", "02114", "(617) 555-9999", "org-mgh", 42.3600, -71.0600, status="inactive"),
    ]

    healthcare_services: list[dict[str, Any]] = [
        {
            "resourceType": "HealthcareService",
            "id": "svc-mgh-hosp",
            "active": True,
            "providedBy": {"reference": "Organization/org-mgh"},
            "location": [{"reference": "Location/loc-mgh-main"}],
            "specialty": [
                {"coding": [{"system": NUCC_SYSTEM, "code": "282N00000X"}]},
                {"coding": [{"system": NUCC_SYSTEM, "code": "207P00000X"}]},
            ],
        },
        {
            "resourceType": "HealthcareService",
            "id": "svc-bwh-hosp",
            "active": True,
            "providedBy": {"reference": "Organization/org-bwh"},
            "location": [{"reference": "Location/loc-bwh-main"}],
            "specialty": [
                {"coding": [{"system": NUCC_SYSTEM, "code": "282N00000X"}]},
                {"coding": [{"system": NUCC_SYSTEM, "code": "207V00000X"}]},
            ],
        },
        {
            "resourceType": "HealthcareService",
            "id": "svc-seattle-uc",
            "active": True,
            "providedBy": {"reference": "Organization/org-seattle-urgent"},
            "location": [{"reference": "Location/loc-seattle-urgent"}],
            "specialty": [{"coding": [{"system": NUCC_SYSTEM, "code": "261QU0200X"}]}],
        },
        {
            "resourceType": "HealthcareService",
            "id": "svc-dc-fqhc",
            "active": True,
            "providedBy": {"reference": "Organization/org-dc-fqhc"},
            "location": [{"reference": "Location/loc-dc-fqhc"}],
            "specialty": [{"coding": [{"system": NUCC_SYSTEM, "code": "261QF0400X"}]}],
        },
    ]

    insurance_plans: list[dict[str, Any]] = [
        {
            "resourceType": "InsurancePlan",
            "id": "plan-bcbs-ppo-gold",
            "status": "active",
            "name": "Blue Cross Blue Shield BlueCard PPO Gold",
            "type": [{"coding": [{"code": "commppo", "display": "PPO"}]}],
            "ownedBy": {"reference": "Organization/payer-bcbs"},
            "network": [{"reference": "Organization/net-bcbs-ppo"}],
        },
        {
            "resourceType": "InsurancePlan",
            "id": "plan-bcbs-hmo-silver",
            "status": "active",
            "name": "Blue Cross Blue Shield Blue Value HMO Silver",
            "type": [{"coding": [{"code": "commhmo", "display": "HMO"}]}],
            "ownedBy": {"reference": "Organization/payer-bcbs"},
            "network": [{"reference": "Organization/net-bcbs-hmo"}],
        },
        {
            "resourceType": "InsurancePlan",
            "id": "plan-uhc-choice-plus",
            "status": "active",
            "name": "UnitedHealthcare Choice Plus PPO",
            "type": [{"coding": [{"code": "commppo", "display": "PPO"}]}],
            "ownedBy": {"reference": "Organization/payer-uhc"},
            "network": [{"reference": "Organization/net-uhc-choice"}],
        },
        {
            "resourceType": "InsurancePlan",
            "id": "plan-uhc-aarp-ma",
            "status": "active",
            "name": "AARP Medicare Advantage from UHC (HMO-POS)",
            "type": [{"coding": [{"code": "mediadv", "display": "Medicare Advantage"}]}],
            "ownedBy": {"reference": "Organization/payer-uhc"},
            "network": [
                {"reference": "Organization/net-uhc-ma"},
                {"reference": "Organization/net-medicare-all"},
            ],
        },
        {
            "resourceType": "InsurancePlan",
            "id": "plan-aetna-open-choice",
            "status": "active",
            "name": "Aetna Open Choice PPO",
            "type": [{"coding": [{"code": "commppo", "display": "PPO"}]}],
            "ownedBy": {"reference": "Organization/payer-aetna"},
            "network": [{"reference": "Organization/net-aetna-open"}],
        },
        {
            "resourceType": "InsurancePlan",
            "id": "plan-cigna-oap",
            "status": "active",
            "name": "Cigna Open Access Plus (OAP)",
            "type": [{"coding": [{"code": "commepo", "display": "EPO/OAP"}]}],
            "ownedBy": {"reference": "Organization/payer-cigna"},
            "network": [{"reference": "Organization/net-cigna-oap"}],
        },
        {
            "resourceType": "InsurancePlan",
            "id": "plan-original-medicare",
            "status": "active",
            "name": "Original Medicare (Part A & Part B)",
            "type": [{"coding": [{"code": "medicare", "display": "Medicare"}]}],
            "ownedBy": {"reference": "Organization/payer-medicare"},
            "network": [{"reference": "Organization/net-medicare-all"}],
        },
    ]

    practitioners: list[dict[str, Any]] = [
        _prac("prac-01", "1003000126", "Elena", "Rostova", "MD", "female", ["English", "Spanish"]),
        _prac("prac-02", "1003000134", "Marcus", "Chen", "MD", "male", ["English", "Mandarin"]),
        _prac("prac-03", "1003000142", "Priya", "Nair", "MD", "female", ["English", "Hindi"]),
        _prac("prac-04", "1003000159", "David", "Okafor", "OD", "male", ["English"]),
        _prac("prac-05", "1003000167", "Hannah", "Lindqvist", "MD", "female", ["English", "Swedish"]),
        _prac("prac-06", "1003000175", "Samuel", "Alvarez", "MD", "male", ["English", "Spanish"]),
        _prac("prac-07", "1003000183", "Rachel", "Goldstein", "NP", "female", ["English"]),
        _prac("prac-08", "1003000191", "Kevin", "Park", "DDS", "male", ["English", "Korean"]),
        _prac("prac-09", "1003000209", "Nadia", "Mansour", "MD", "female", ["English", "Arabic", "French"]),
        _prac("prac-10", "1003000217", "Thomas", "Gallagher", "MD", "male", ["English"]),
        _prac("prac-11", "1003000225", "Sofia", "Delgado", "PsyD", "female", ["English", "Spanish"]),
        _prac("prac-12", "1003000233", "Amir", "Hosseini", "MD", "male", ["English", "Farsi"]),
        _prac("prac-13", "1003000241", "Claire", "Beaumont", "MD", "female", ["English", "French"]),
        _prac("prac-14", "1003000258", "Jordan", "Williams", "PA-C", "male", ["English"]),
        _prac("prac-15", "1003000266", "Mei", "Tanaka", "MD", "female", ["English", "Japanese"]),
        _prac("prac-16", "1003000274", "Robert", "Kowalski", "MD", "male", ["English", "Polish"]),
        _prac("prac-17", "1003000282", "Maya", "Patel", "MD", "female", ["English", "Gujarati"]),
        _prac("prac-18", "1003000290", "Grace", "Kim", "MD", "female", ["English", "Korean"]),
        _prac("prac-19", "1003000308", "Lucas", "Rivera", "MD", "male", ["English", "Spanish"]),
        _prac("prac-20", "1003000316", "Aisha", "Bello", "MD", "female", ["English"]),
        _prac("prac-21", "1003000324", "Benjamin", "Sato", "MD", "male", ["English"]),
        _prac("prac-22", "1003000332", "Laura", "Hernandez", "MD", "female", ["English", "Spanish"]),
    ]

    practitioner_roles: list[dict[str, Any]] = [
        # MGH Main Campus (multiple co-located clinicians)
        _role("role-01", "prac-01", "org-mgh", "loc-mgh-main", ["207R00000X"], True, ["net-bcbs-ppo", "net-uhc-choice", "net-medicare-all"]),
        _role("role-02", "prac-02", "org-mgh", "loc-mgh-main", ["2084N0400X"], True, ["net-bcbs-ppo", "net-aetna-open", "net-medicare-all"]),
        _role("role-03", "prac-03", "org-mgh", "loc-mgh-main", ["207RX0202X", "207RH0003X"], False, ["net-bcbs-ppo", "net-uhc-ma"]),
        # MGH Heart Center
        _role("role-04", "prac-02", "org-mgh", "loc-mgh-heart", ["207RC0000X", "207RI0011X"], True, ["net-bcbs-ppo", "net-uhc-choice", "net-uhc-ma", "net-medicare-all"]),
        _role("role-05", "prac-10", "org-mgh", "loc-mgh-heart", ["207RC0001X"], True, ["net-bcbs-ppo", "net-aetna-open"]),
        # Brigham and Women's Hospital
        _role("role-06", "prac-09", "org-bwh", "loc-bwh-main", ["207V00000X"], True, ["net-bcbs-ppo", "net-bcbs-hmo", "net-cigna-oap"]),
        _role("role-07", "prac-13", "org-bwh", "loc-bwh-main", ["207RG0100X"], True, ["net-bcbs-ppo", "net-uhc-choice"]),
        # Beacon Hill Eye & Vision (Optometry + Ophthalmology co-located)
        _role("role-08", "prac-04", "org-boston-eye", "loc-boston-eye", ["152W00000X"], True, ["net-bcbs-ppo", "net-uhc-choice", "net-aetna-open"]),
        _role("role-09", "prac-05", "org-boston-eye", "loc-boston-eye", ["207W00000X"], True, ["net-bcbs-ppo", "net-medicare-all"]),
        # Charles River Family Medicine
        _role("role-10", "prac-06", "org-charles-pcp", "loc-charles-pcp", ["207Q00000X"], True, ["net-bcbs-ppo", "net-bcbs-hmo", "net-cigna-oap"]),
        _role("role-11", "prac-07", "org-charles-pcp", "loc-charles-pcp", ["363LF0000X"], True, ["net-bcbs-ppo", "net-uhc-choice"]),
        # Harvard Square Dental Group
        _role("role-12", "prac-08", "org-cambridge-dental", "loc-cambridge-dental", ["122300000X"], True, ["net-cigna-oap"]),
        # Brookline Psychiatry & Therapy
        _role("role-13", "prac-11", "org-chelsea-bh", "loc-brookline-bh", ["103T00000X"], True, ["net-bcbs-ppo", "net-aetna-open"]),
        # NYC
        _role("role-14", "prac-12", "org-nyu", "loc-nyu-tisch", ["207R00000X", "207RE0101X"], True, ["net-uhc-choice", "net-aetna-open", "net-medicare-all"]),
        _role("role-15", "prac-10", "org-mt-sinai", "loc-mt-sinai-heart", ["207RC0000X"], True, ["net-bcbs-ppo", "net-cigna-oap", "net-medicare-all"]),
        _role("role-16", "prac-11", "org-chelsea-bh", "loc-chelsea-bh", ["2084P0800X", "103T00000X"], True, ["net-uhc-choice", "net-aetna-open"]),
        # Washington DC
        _role("role-17", "prac-13", "org-gw-hosp", "loc-gw-hosp", ["207P00000X", "207R00000X"], True, ["net-bcbs-ppo", "net-medicare-all"]),
        _role("role-18", "prac-14", "org-dc-fqhc", "loc-dc-fqhc", ["207Q00000X", "363A00000X"], True, ["net-bcbs-hmo", "net-uhc-ma", "net-medicare-all"]),
        # Chicago
        _role("role-19", "prac-15", "org-nw-memorial", "loc-nw-memorial", ["207RP1001X", "207RC0000X"], True, ["net-bcbs-ppo", "net-uhc-choice", "net-medicare-all"]),
        _role("role-20", "prac-16", "org-chicago-ortho", "loc-chicago-ortho", ["207X00000X", "207XX0005X"], True, ["net-bcbs-ppo", "net-aetna-open"]),
        # Austin
        _role("role-21", "prac-19", "org-austin-med", "loc-austin-med", ["208600000X", "207P00000X"], True, ["net-bcbs-ppo", "net-cigna-oap", "net-medicare-all"]),
        # Individual dermatologist (single clinician, business org)
        _role("role-22", "prac-17", "org-austin-derm", "loc-austin-derm", ["207N00000X"], True, ["net-uhc-choice", "net-aetna-open"]),
        # San Francisco
        _role("role-23", "prac-18", "org-ucsf", "loc-ucsf-main", ["2084N0400X", "207T00000X"], True, ["net-bcbs-ppo", "net-uhc-choice", "net-medicare-all"]),
        _role("role-24", "prac-20", "org-sf-peds", "loc-sf-peds", ["208000000X"], True, ["net-bcbs-ppo", "net-aetna-open", "net-cigna-oap"]),
        # Seattle
        _role("role-25", "prac-21", "org-uw-med", "loc-uw-med", ["207RC0000X", "207R00000X"], True, ["net-bcbs-ppo", "net-uhc-ma", "net-medicare-all"]),
        _role("role-26", "prac-22", "org-seattle-urgent", "loc-seattle-urgent", ["207Q00000X", "207P00000X"], True, ["net-bcbs-ppo", "net-uhc-choice", "net-cigna-oap"]),
        # Another clinician of NYU, without a location: it is not a solo practice
        {k: v for k, v in _role("role-27", "prac-13", "org-nyu", "", [], True, []).items() if k != "location"},
        # The same clinic registered again for another site, as chains do; that site is listed under UCSF
        _role("role-28", "prac-01", "org-sf-peds-2", "loc-ucsf-main", ["207R00000X"], True, []),
        # Inactive role (must be ignored)
        _role("role-inactive", "prac-01", "org-mgh", "loc-mgh-main", ["207Y00000X"], False, ["net-cigna-oap"], active=False),
    ]

    org_affiliations: list[dict[str, Any]] = [
        # Facility-level network affiliations (rolled up into location_networks)
        {
            "resourceType": "OrganizationAffiliation",
            "id": "aff-mgh-cigna",
            "active": True,
            "participatingOrganization": {"reference": "Organization/org-mgh"},
            "location": [{"reference": "Location/loc-mgh-main"}],
            "network": [{"reference": "Organization/net-cigna-oap"}],
        },
        {
            "resourceType": "OrganizationAffiliation",
            "id": "aff-bwh-medicare",
            "active": True,
            "participatingOrganization": {"reference": "Organization/org-bwh"},
            # Omitted location -> should roll up to all locations of org-bwh
            "network": [
                {"reference": "Organization/net-medicare-all"},
                {"reference": "Organization/net-uhc-ma"},
            ],
        },
        {
            "resourceType": "OrganizationAffiliation",
            "id": "aff-nyu-bcbs",
            "active": True,
            "participatingOrganization": {"reference": "Organization/org-nyu"},
            "location": [{"reference": "Location/loc-nyu-tisch"}],
            "network": [{"reference": "Organization/net-bcbs-ppo"}],
        },
        {
            "resourceType": "OrganizationAffiliation",
            "id": "aff-ucsf-cigna",
            "active": True,
            "participatingOrganization": {"reference": "Organization/org-ucsf"},
            "location": [{"reference": "Location/loc-ucsf-main"}],
            "network": [{"reference": "Organization/net-cigna-oap"}],
        },
        {
            # Applies to UCSF's location, where a clinician of this organization works
            "resourceType": "OrganizationAffiliation",
            "id": "aff-sf-peds-hmo",
            "active": True,
            "participatingOrganization": {"reference": "Organization/org-sf-peds-2"},
            "network": [{"reference": "Organization/net-bcbs-hmo"}],
        },
        {
            "resourceType": "OrganizationAffiliation",
            "id": "aff-inactive",
            "active": False,
            "participatingOrganization": {"reference": "Organization/org-cambridge-dental"},
            "location": [{"reference": "Location/loc-cambridge-dental"}],
            "network": [{"reference": "Organization/net-bcbs-ppo"}],
        },
    ]

    datasets = {
        "01-Organization": organizations,
        "02-Location": locations,
        "04-HealthcareService": healthcare_services,
        "05-InsurancePlan": insurance_plans,
        "06-Practitioner": practitioners,
        "07-PractitionerRole": practitioner_roles,
        "08-OrganizationAffiliation": org_affiliations,
    }

    files: dict[str, list[ReleaseFile]] = {}
    for key, rows in datasets.items():
        filename = f"{key}.ndjson.zst"
        file_path = dest_dir / filename
        checksum, size_bytes = _write_ndjson_zst(file_path, rows)
        files[key] = [
            ReleaseFile(
                name=filename,
                url=f"sample://{filename}",
                checksum=checksum,
                size_bytes=size_bytes,
                local_path=file_path,
            )
        ]

    manifest_hash = compute_manifest_hash(release_date, files)
    return ReleaseManifest(
        release_date=release_date,
        manifest_hash=manifest_hash,
        files=files,
        raw_manifest={"sample": True, "release_date": release_date},
    )
