#!/usr/bin/env python3
"""Build static specialty autocomplete bundle and ingest lookup from specialty_thesaurus.yaml.

Outputs:
  1. web/public/data/specialties.json   - Compact SPA autocomplete bundle (concepts + NUCC specialties)
  2. ingest/data/specialty_lookup.json  - NUCC code -> {id, display_name} lookup for the DuckDB ingest job
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_YAML = REPO_ROOT / "scripts" / "specialty_thesaurus.yaml"
DEFAULT_WEB_OUT = REPO_ROOT / "web" / "public" / "data" / "specialties.json"
DEFAULT_INGEST_OUT = REPO_ROOT / "ingest" / "data" / "specialty_lookup.json"


def build_thesaurus(
    yaml_path: Path = DEFAULT_YAML,
    web_out: Path = DEFAULT_WEB_OUT,
    ingest_out: Path = DEFAULT_INGEST_OUT,
) -> dict[str, Any]:
    with yaml_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)

    raw_specialties: list[dict[str, Any]] = raw.get("specialties", [])
    raw_concepts: list[dict[str, Any]] = raw.get("concepts", [])

    seen_ids: set[int] = set()
    code_to_entry: dict[str, dict[str, Any]] = {}
    specialties_list: list[dict[str, Any]] = []

    for item in raw_specialties:
        spec_id = int(item["id"])
        nucc_code = str(item["nucc_code"]).strip().upper()
        display_name = str(item["display_name"]).strip()

        if spec_id in seen_ids:
            raise ValueError(f"Duplicate specialty id: {spec_id}")
        if nucc_code in code_to_entry:
            raise ValueError(f"Duplicate NUCC taxonomy code: {nucc_code}")

        seen_ids.add(spec_id)
        entry = {"id": spec_id, "code": nucc_code, "name": display_name}
        code_to_entry[nucc_code] = entry
        specialties_list.append(entry)

    specialties_list.sort(key=lambda x: x["id"])

    concepts_list: list[dict[str, Any]] = []
    for concept in raw_concepts:
        label = str(concept["label"]).strip()
        category = str(concept.get("category", "Specialty")).strip()
        synonyms = sorted(
            {str(s).strip().lower() for s in concept.get("synonyms", []) if str(s).strip()}
        )
        mapped_ids: list[int] = []
        for code in concept.get("nucc_codes", []):
            norm_code = str(code).strip().upper()
            if norm_code not in code_to_entry:
                raise ValueError(
                    f"Concept '{label}' references unknown NUCC code '{norm_code}'"
                )
            sid = code_to_entry[norm_code]["id"]
            if sid not in mapped_ids:
                mapped_ids.append(sid)

        if not mapped_ids:
            raise ValueError(f"Concept '{label}' maps to zero NUCC codes")

        concepts_list.append(
            {
                "label": label,
                "category": category,
                "synonyms": synonyms,
                "specialty_ids": mapped_ids,
            }
        )

    web_bundle = {
        "version": 1,
        "specialties": specialties_list,
        "concepts": concepts_list,
    }

    ingest_lookup = {
        entry["code"]: {"id": entry["id"], "display_name": entry["name"]}
        for entry in specialties_list
    }

    web_out.parent.mkdir(parents=True, exist_ok=True)
    web_out.write_text(
        json.dumps(web_bundle, separators=(",", ":"), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    ingest_out.parent.mkdir(parents=True, exist_ok=True)
    ingest_out.write_text(
        json.dumps(ingest_lookup, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    return {
        "specialties_count": len(specialties_list),
        "concepts_count": len(concepts_list),
        "web_out": str(web_out),
        "ingest_out": str(ingest_out),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--yaml", type=Path, default=DEFAULT_YAML)
    parser.add_argument("--web-out", type=Path, default=DEFAULT_WEB_OUT)
    parser.add_argument("--ingest-out", type=Path, default=DEFAULT_INGEST_OUT)
    args = parser.parse_args()

    result = build_thesaurus(
        yaml_path=args.yaml,
        web_out=args.web_out,
        ingest_out=args.ingest_out,
    )
    print(
        f"Built specialty thesaurus: {result['specialties_count']} NUCC specialties, "
        f"{result['concepts_count']} patient concepts -> {result['web_out']}"
    )


if __name__ == "__main__":
    main()
