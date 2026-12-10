#!/usr/bin/env python3
"""Build compact static US Census ZCTA centroid file (web/public/data/zcta.json).

Output format (compact JSON object):
  { "02114": [42.3612, -71.0697, "Boston", "MA"], ... }

Data sources (in priority order):
  1. --input <path>: Local Census Gazetteer TSV/ZIP or CSV containing ZCTA centroids
     (columns: GEOID/zip, INTPTLAT/lat, INTPTLONG/lon, optional city/state).
  2. --download: Fetch official US Census ZCTA Gazetteer file from census.gov
     (and optionally merge city/state names from a local or downloaded ZIP-city map).
  3. Built-in curated national ZCTA baseline covering major US metro areas and all 50 states + DC
     so local builds & tests succeed deterministically even without external network access.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO_ROOT / "web" / "public" / "data" / "zcta.json"
CENSUS_GAZETTEER_URLS = [
    "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_zcta_national.zip",
    "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2023_Gazetteer/2023_Gaz_zcta_national.zip",
]

# Built-in verified US ZCTA centroids covering all 50 states + DC and key metro areas.
# Used as city/state enrichment when ingesting Census Gazetteer (which omits city names)
# and as a zero-dependency fallback for offline/local builds.
BUILTIN_ZCTAS: dict[str, list[Any]] = {
    # Massachusetts (Boston & Cambridge)
    "02108": [42.3576, -71.0636, "Boston", "MA"],
    "02109": [42.3614, -71.0537, "Boston", "MA"],
    "02110": [42.3563, -71.0518, "Boston", "MA"],
    "02111": [42.3514, -71.0620, "Boston", "MA"],
    "02114": [42.3612, -71.0697, "Boston", "MA"],
    "02115": [42.3429, -71.0913, "Boston", "MA"],
    "02116": [42.3505, -71.0765, "Boston", "MA"],
    "02118": [42.3390, -71.0715, "Boston", "MA"],
    "02120": [42.3324, -71.0968, "Boston", "MA"],
    "02138": [42.3770, -71.1256, "Cambridge", "MA"],
    "02139": [42.3647, -71.1042, "Cambridge", "MA"],
    "02142": [42.3635, -71.0846, "Cambridge", "MA"],
    "02215": [42.3474, -71.1016, "Boston", "MA"],
    "02445": [42.3318, -71.1212, "Brookline", "MA"],
    # New York (NYC & statewide)
    "10001": [40.7506, -73.9972, "New York", "NY"],
    "10003": [40.7317, -73.9892, "New York", "NY"],
    "10011": [40.7420, -74.0005, "New York", "NY"],
    "10016": [40.7452, -73.9781, "New York", "NY"],
    "10019": [40.7654, -73.9858, "New York", "NY"],
    "10021": [40.7685, -73.9588, "New York", "NY"],
    "10022": [40.7589, -73.9678, "New York", "NY"],
    "10029": [40.7918, -73.9447, "New York", "NY"],
    "10032": [40.8389, -73.9412, "New York", "NY"],
    "10065": [40.7644, -73.9633, "New York", "NY"],
    "11201": [40.6937, -73.9897, "Brooklyn", "NY"],
    "11215": [40.6673, -73.9850, "Brooklyn", "NY"],
    "10467": [40.8742, -73.8712, "Bronx", "NY"],
    "14203": [42.8864, -78.8705, "Buffalo", "NY"],
    "14642": [43.1228, -77.6248, "Rochester", "NY"],
    # Washington DC & Maryland & Virginia
    "20001": [38.9122, -77.0177, "Washington", "DC"],
    "20007": [38.9145, -77.0713, "Washington", "DC"],
    "20009": [38.9192, -77.0372, "Washington", "DC"],
    "20010": [38.9328, -77.0308, "Washington", "DC"],
    "20037": [38.9001, -77.0507, "Washington", "DC"],
    "20814": [38.9990, -77.0998, "Bethesda", "MD"],
    "21201": [39.2951, -76.6219, "Baltimore", "MD"],
    "21205": [39.2983, -76.5919, "Baltimore", "MD"],
    "21287": [39.2966, -76.5924, "Baltimore", "MD"],
    "22201": [38.8858, -77.0942, "Arlington", "VA"],
    "22908": [38.0315, -78.4992, "Charlottesville", "VA"],
    "23298": [37.5407, -77.4294, "Richmond", "VA"],
    # Pennsylvania & New Jersey & Connecticut & New England
    "19104": [39.9566, -75.1992, "Philadelphia", "PA"],
    "19107": [39.9509, -75.1583, "Philadelphia", "PA"],
    "15213": [40.4418, -79.9562, "Pittsburgh", "PA"],
    "07103": [40.7406, -74.1912, "Newark", "NJ"],
    "08901": [40.4862, -74.4518, "New Brunswick", "NJ"],
    "06510": [41.3042, -72.9279, "New Haven", "CT"],
    "06102": [41.7537, -72.6795, "Hartford", "CT"],
    "02903": [41.8195, -71.4146, "Providence", "RI"],
    "03756": [43.6751, -72.2725, "Lebanon", "NH"],
    "04102": [43.6532, -70.2756, "Portland", "ME"],
    "05401": [44.4774, -73.2121, "Burlington", "VT"],
    "19801": [39.7391, -75.5467, "Wilmington", "DE"],
    # Southeast
    "27514": [35.9132, -79.0558, "Chapel Hill", "NC"],
    "27710": [36.0074, -78.9372, "Durham", "NC"],
    "28203": [35.2063, -80.8473, "Charlotte", "NC"],
    "29425": [32.7852, -79.9482, "Charleston", "SC"],
    "30308": [33.7705, -84.3822, "Atlanta", "GA"],
    "30322": [33.7925, -84.3239, "Atlanta", "GA"],
    "33136": [25.7907, -80.2122, "Miami", "FL"],
    "33131": [25.7647, -80.1904, "Miami", "FL"],
    "32806": [28.5150, -81.3736, "Orlando", "FL"],
    "33606": [27.9376, -82.4631, "Tampa", "FL"],
    "32224": [30.2647, -81.4426, "Jacksonville", "FL"],
    "35233": [33.5048, -86.8030, "Birmingham", "AL"],
    "37232": [36.1422, -86.8007, "Nashville", "TN"],
    "38103": [35.1495, -90.0490, "Memphis", "TN"],
    "39216": [32.3316, -90.1725, "Jackson", "MS"],
    "70112": [29.9562, -90.0777, "New Orleans", "LA"],
    "40202": [38.2504, -85.7525, "Louisville", "KY"],
    "25301": [38.3506, -81.6333, "Charleston", "WV"],
    "72205": [34.7495, -92.3193, "Little Rock", "AR"],
    # Midwest
    "60611": [41.8948, -87.6216, "Chicago", "IL"],
    "60612": [41.8788, -87.6736, "Chicago", "IL"],
    "60614": [41.9227, -87.6512, "Chicago", "IL"],
    "60637": [41.7897, -87.6041, "Chicago", "IL"],
    "60201": [42.0540, -87.6870, "Evanston", "IL"],
    "44195": [41.5023, -81.6213, "Cleveland", "OH"],
    "43210": [39.9946, -83.0189, "Columbus", "OH"],
    "45229": [39.1404, -84.4998, "Cincinnati", "OH"],
    "48109": [42.2830, -83.7279, "Ann Arbor", "MI"],
    "48201": [42.3469, -83.0589, "Detroit", "MI"],
    "46202": [39.7764, -86.1684, "Indianapolis", "IN"],
    "53226": [43.0439, -88.0209, "Milwaukee", "WI"],
    "53792": [43.0766, -89.4310, "Madison", "WI"],
    "55455": [44.9718, -93.2316, "Minneapolis", "MN"],
    "55905": [44.0225, -92.4668, "Rochester", "MN"],
    "63110": [38.6347, -90.2640, "St. Louis", "MO"],
    "64108": [39.0825, -94.5819, "Kansas City", "MO"],
    "52242": [41.6596, -91.5489, "Iowa City", "IA"],
    "66160": [39.0558, -94.6114, "Kansas City", "KS"],
    "68198": [41.2537, -95.9756, "Omaha", "NE"],
    "57105": [43.5240, -96.7376, "Sioux Falls", "SD"],
    "58102": [46.8902, -96.7944, "Fargo", "ND"],
    # Southwest & Texas
    "77030": [29.7082, -95.3988, "Houston", "TX"],
    "77002": [29.7568, -95.3655, "Houston", "TX"],
    "75235": [32.8152, -96.8390, "Dallas", "TX"],
    "75201": [32.7876, -96.7985, "Dallas", "TX"],
    "78701": [30.2711, -97.7437, "Austin", "TX"],
    "78705": [30.2932, -97.7385, "Austin", "TX"],
    "78712": [30.2850, -97.7341, "Austin", "TX"],
    "78229": [29.5096, -98.5752, "San Antonio", "TX"],
    "73104": [35.4793, -97.4998, "Oklahoma City", "OK"],
    "85006": [33.4638, -112.0544, "Phoenix", "AZ"],
    "85054": [33.6606, -111.9548, "Phoenix", "AZ"],
    "85724": [32.2407, -110.9467, "Tucson", "AZ"],
    "87106": [35.0837, -106.6186, "Albuquerque", "NM"],
    # Mountain West
    "80045": [39.7445, -104.8384, "Aurora", "CO"],
    "80202": [39.7525, -104.9995, "Denver", "CO"],
    "80204": [39.7351, -105.0197, "Denver", "CO"],
    "80302": [40.0150, -105.2705, "Boulder", "CO"],
    "84132": [40.7712, -111.8364, "Salt Lake City", "UT"],
    "89102": [36.1506, -115.1773, "Las Vegas", "NV"],
    "83712": [43.6203, -116.1912, "Boise", "ID"],
    "59101": [45.7833, -108.5007, "Billings", "MT"],
    "82001": [41.1400, -104.8202, "Cheyenne", "WY"],
    # Pacific / West Coast
    "94102": [37.7790, -122.4191, "San Francisco", "CA"],
    "94107": [37.7654, -122.3958, "San Francisco", "CA"],
    "94115": [37.7859, -122.4375, "San Francisco", "CA"],
    "94143": [37.7631, -122.4586, "San Francisco", "CA"],
    "94304": [37.4342, -122.1748, "Palo Alto", "CA"],
    "94609": [37.8344, -122.2625, "Oakland", "CA"],
    "95817": [38.5540, -121.4563, "Sacramento", "CA"],
    "90024": [34.0663, -118.4452, "Los Angeles", "CA"],
    "90048": [34.0752, -118.3799, "Los Angeles", "CA"],
    "90033": [34.0578, -118.2097, "Los Angeles", "CA"],
    "92037": [32.8780, -117.2248, "La Jolla", "CA"],
    "92103": [32.7484, -117.1636, "San Diego", "CA"],
    "98104": [47.6020, -122.3264, "Seattle", "WA"],
    "98105": [47.6615, -122.3046, "Seattle", "WA"],
    "98195": [47.6502, -122.3075, "Seattle", "WA"],
    "97239": [45.4991, -122.6852, "Portland", "OR"],
    "99508": [61.2133, -149.8195, "Anchorage", "AK"],
    "96813": [21.3099, -157.8581, "Honolulu", "HI"],
}


def _normalize_zip(raw: str) -> str | None:
    digits = "".join(ch for ch in str(raw).strip() if ch.isdigit())
    if not digits:
        return None
    if len(digits) < 5:
        digits = digits.zfill(5)
    return digits[:5]


def _parse_gazetteer_text(text: str, city_state_map: dict[str, tuple[str, str]]) -> dict[str, list[Any]]:
    records: dict[str, list[Any]] = {}
    # Census Gazetteer files are tab-delimited; local CSVs may be comma-delimited.
    first_line = text.splitlines()[0] if text else ""
    delimiter = "\t" if "\t" in first_line else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        return records

    field_map = {name.strip().upper(): name for name in reader.fieldnames}
    zip_col = field_map.get("GEOID") or field_map.get("ZCTA5") or field_map.get("ZIP")
    lat_col = field_map.get("INTPTLAT") or field_map.get("LAT") or field_map.get("LATITUDE")
    lon_col = field_map.get("INTPTLONG") or field_map.get("LON") or field_map.get("LNG") or field_map.get("LONGITUDE")
    city_col = field_map.get("CITY") or field_map.get("PRIMARY_CITY")
    state_col = field_map.get("STATE") or field_map.get("USPS") or field_map.get("STATE_ABBR")

    if not (zip_col and lat_col and lon_col):
        raise ValueError(
            f"Unsupported ZCTA input headers: {reader.fieldnames}. "
            "Expected GEOID/ZIP, INTPTLAT/LAT, INTPTLONG/LON."
        )

    for row in reader:
        z = _normalize_zip(row.get(zip_col, ""))
        if not z:
            continue
        try:
            lat = round(float(str(row[lat_col]).strip()), 4)
            lon = round(float(str(row[lon_col]).strip()), 4)
        except (TypeError, ValueError):
            continue

        city = str(row.get(city_col, "")).strip() if city_col else ""
        state = str(row.get(state_col, "")).strip().upper() if state_col else ""
        if (not city or not state) and z in city_state_map:
            fallback_city, fallback_state = city_state_map[z]
            city = city or fallback_city
            state = state or fallback_state

        records[z] = [lat, lon, city, state]
    return records


def _load_from_file(path: Path, city_state_map: dict[str, tuple[str, str]]) -> dict[str, list[Any]]:
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
            members = [m for m in zf.namelist() if m.lower().endswith((".txt", ".tsv", ".csv"))]
            if not members:
                raise ValueError(f"No .txt/.tsv/.csv member found in {path}")
            raw_text = zf.read(members[0]).decode("utf-8", errors="replace")
            return _parse_gazetteer_text(raw_text, city_state_map)
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    return _parse_gazetteer_text(raw_text, city_state_map)


def _download_census_gazetteer(city_state_map: dict[str, tuple[str, str]]) -> dict[str, list[Any]]:
    import httpx

    last_err: Exception | None = None
    for url in CENSUS_GAZETTEER_URLS:
        try:
            with httpx.Client(timeout=60.0, follow_redirects=True) as client:
                resp = client.get(url)
                resp.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
                members = [m for m in zf.namelist() if m.lower().endswith((".txt", ".tsv", ".csv"))]
                if not members:
                    continue
                raw_text = zf.read(members[0]).decode("utf-8", errors="replace")
                parsed = _parse_gazetteer_text(raw_text, city_state_map)
                if parsed:
                    return parsed
        except Exception as exc:  # pragma: no cover - network dependent
            last_err = exc
    raise RuntimeError(f"Failed to download US Census ZCTA Gazetteer: {last_err}")


def build_zcta(
    out_path: Path = DEFAULT_OUT,
    input_path: Path | None = None,
    download: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    city_state_map = {z: (vals[2], vals[3]) for z, vals in BUILTIN_ZCTAS.items()}
    records: dict[str, list[Any]] = dict(BUILTIN_ZCTAS)
    source = "builtin"

    if input_path is not None:
        loaded = _load_from_file(input_path, city_state_map)
        records.update(loaded)
        source = str(input_path)
    elif download:
        try:
            loaded = _download_census_gazetteer(city_state_map)
            records.update(loaded)
            source = "census_gazetteer"
        except Exception as exc:
            if strict:
                raise RuntimeError(f"Census ZCTA download failed in --strict mode: {exc}") from exc
            print(f"[warn] Census download unavailable ({exc}); using built-in ZCTA dataset.")

    sorted_records = dict(sorted(records.items()))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(sorted_records, separators=(",", ":"), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return {
        "count": len(sorted_records),
        "source": source,
        "out_path": str(out_path),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=None, help="Local Census ZCTA Gazetteer TSV/CSV/ZIP")
    parser.add_argument("--download", action="store_true", help="Download full national ZCTA Gazetteer from census.gov")
    parser.add_argument("--strict", action="store_true", help="Fail instead of falling back to built-in ZCTAs if --download fails")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output JSON path")
    args = parser.parse_args()

    result = build_zcta(out_path=args.out, input_path=args.input, download=args.download, strict=args.strict)
    print(f"Built ZCTA centroids ({result['source']}): {result['count']} ZIP codes -> {result['out_path']}")


if __name__ == "__main__":
    main()
