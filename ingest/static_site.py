"""Build the published site: the whole directory as static JSON files served by Cloudflare Pages.

Layout inside the deployed site (all paths under /data):

  static_index.json          tile list + row counts, release info, name-shard list; loaded once by the SPA
  s/t/<z>-<x>-<y>.json       one quadtree tile of listings: {"v": release, "h": tile hash, "r": [row, ...]}
  s/n/<z>-<x>-<y>.json       insurance networks per listing, aligned with the rows of the same tile
  s/sp/<specialty_id>.json   tiles holding a specialty and how many listings each has, so a search skips every
                             other tile and a zoomed-out map can show counts without loading any
  s/nt/<network_id>.json     same for an insurance network
  s/nt/<insurer key>.json    same for all networks of an insurer in INSURERS, counting each listing once;
                             "ids" has those network ids
  s/q/<prefix>.json          name search postings: token -> delta-coded listing ordinals
  plans.json                 plan and network names, plus the release version "v"; only those with listings.
                             "unlinked" has the names of the other plans: [[insurer, [plan, ...]], ...].
                             "insurers" names those in INSURERS; their networks have "insurer" and maybe "coded"
  s/networks.json            network ids addressed by position from s/n files

A row is [id, fhir_id, name, address, city, state, zip, phone, lat, lon, org_name, flags,
practitioner_count, [specialty_id, ...]] with flags bit 0 = individual, bit 1 = accepting new patients.
Per-tile counts ("flag_counts" in the index, "n" in s/sp and s/nt) hold four numbers per tile, one for each value
of flags, so the provider-type and accepting-patients filters also apply to zoomed-out totals.
Every file carries the release version "v"; the reader reloads the index when one does not match.
Clinician rosters are not included; the SPA reads them from the public CMS FHIR API on click.

web/src/static/store.ts is the reader; keep the cell math, tokenizer and formats in step with it.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import re
import shutil
import string
import unicodedata
from array import array
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

logger = logging.getLogger(__name__)

# Bump when the file formats change, so an unchanged CMS release is still rebuilt and redeployed.
STATIC_FORMAT_VERSION = 3

# Bump when the transform puts different data in the snapshot, so an unchanged CMS release is processed again.
SNAPSHOT_VERSION = 3

# Snapshot tables this builder reads; the transform exports exactly these.
SNAPSHOT_TABLES = [
    "organizations",
    "locations",
    "specialties",
    "location_specialties",
    "insurance_plans",
    "networks",
    "plan_networks",
    "location_networks",
]

MAX_ZOOM = 18
DEFAULT_TILE_CAP = 2000
# Cloudflare Pages Free: 20,000 files per site, 25 MiB per file. Leave room for the SPA itself.
MAX_FILES = 19_000
MAX_FILE_BYTES = 25 * 1024 * 1024
# Tokens in more listings than this ("st", "medical") carry no posting list; the SPA checks them on rows.
COMMON_TOKEN_DF = 25_000
SHARD_SPLIT_BYTES = 600_000

# Insurers whose networks CMS lists under internal codes nobody could choose from: key, name, payers (or the start of
# the network's name if CMS gives no payer), and what a coded network name looks like.
# The site offers all of an insurer's networks as one choice and hides the coded ones. Keys are in shared links.
INSURERS = [
    (key, name, re.compile(payers, re.IGNORECASE), re.compile(coded, re.IGNORECASE))
    for key, name, payers, coded in (
        ("aetna", "Aetna", r"aetna\b", r"aetna network plannet-network-[0-9a-f]+"),
        ("kaiser", "Kaiser Permanente", r"kaiser\b", r"kaiser permanente network [0-9a-f-]{36}"),
        (
            "independence",
            "Independence Blue Cross",
            r"independence (bc|blue cross)\b|keystone health plan east\b|qcc insurance\b",
            r"independence blue cross qa network [0-9a-f-]{36}",
        ),
        (
            "blueshieldca",
            "Blue Shield of California",
            r"california physicians' service|blue shield ca\b",
            r"blue shield ca api network [0-9a-f-]{36}",
        ),
        # AmeriHealth Caritas and AmeriHealth Michigan are other companies' plans
        ("amerihealth", "AmeriHealth", r"amerihealth (?!caritas|michigan)", r"amerihealth qa network [0-9a-f-]{36}"),
        (
            "contracosta",
            "Contra Costa Health Plan",
            r"contra costa\b",
            r"contra costa health plan network [0-9a-f-]{36}",
        ),
    )
]

HEADERS_FILE = """/data/static_index.json
  Cache-Control: no-cache
/data/s/*
  Cache-Control: public, max-age=604800
"""

# Row flags: bit 0 = individual, bit 1 = accepting new patients
_FLAGS_SQL = """((CASE WHEN l.provider_type = 'individual' THEN 1 ELSE 0 END)
                     + (CASE WHEN l.accepting_new_patients = 1 THEN 2 ELSE 0 END))"""

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")


def insurer_of(name: str, payer: str) -> tuple[str, str, bool] | None:
    """(key, insurer name, whether the network's name is only a code) if the network belongs to one of INSURERS."""
    for key, insurer, payer_re, coded_re in INSURERS:
        coded = coded_re.fullmatch(name.strip()) is not None
        if coded or payer_re.match(payer or name):
            return key, insurer, coded
    return None


def tokenize(text: str) -> set[str]:
    """Accent-folded lowercase ASCII tokens of two or more characters (mirrored by the SPA)."""
    folded = unicodedata.normalize("NFD", text)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    return set(_TOKEN_RE.findall(folded.lower()))


def _spread(v: int) -> int:
    out = 0
    for bit in range(9):
        out |= ((v >> bit) & 1) << (2 * bit)
    return out


_SPREAD9 = [_spread(i) for i in range(512)]


def cell_code(lat: float, lon: float) -> int:
    """Morton code of the point's MAX_ZOOM cell: x bits even, y bits odd."""
    n = 1 << MAX_ZOOM
    x = min(n - 1, max(0, int((lon + 180.0) / 360.0 * n)))
    y = min(n - 1, max(0, int((lat + 90.0) / 180.0 * n)))
    sx = _SPREAD9[x & 511] | (_SPREAD9[x >> 9] << 18)
    sy = _SPREAD9[y & 511] | (_SPREAD9[y >> 9] << 18)
    return sx | (sy << 1)


def split_tiles(codes: list[int], cap: int) -> list[tuple[int, int, int, int, int]]:
    """Split sorted Morton codes into quadtree leaves (z, x, y, lo, hi) of at most `cap` rows, in code order."""
    leaves: list[tuple[int, int, int, int, int]] = []
    stack = [(0, 0, 0, 0, 0, len(codes))]  # z, x, y, prefix, lo, hi
    while stack:
        z, x, y, prefix, lo, hi = stack.pop()
        if hi <= lo:
            continue
        if hi - lo <= cap or z >= MAX_ZOOM:
            leaves.append((z, x, y, lo, hi))
            continue
        shift = 2 * (MAX_ZOOM - z - 1)
        children = []
        start = lo
        for quad in range(4):
            child = (prefix << 2) | quad
            end = bisect.bisect_left(codes, (child + 1) << shift, start, hi)
            children.append((z + 1, (x << 1) | (quad & 1), (y << 1) | (quad >> 1), child, start, end))
            start = end
        stack.extend(reversed(children))
    return leaves


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _deltas(values: list[int]) -> list[int]:
    return [v - (values[i - 1] if i else 0) for i, v in enumerate(values)]


class _Writer:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.files = 0
        self.bytes = 0
        self._dirs: set[Path] = set()

    def write(self, rel: str, obj: Any) -> int:
        payload = _dumps(obj)
        if len(payload) > MAX_FILE_BYTES:
            raise RuntimeError(f"Static file {rel} is {len(payload)} bytes; Cloudflare Pages allows {MAX_FILE_BYTES}")
        target = self.root / rel
        if target.parent not in self._dirs:
            target.parent.mkdir(parents=True, exist_ok=True)
            self._dirs.add(target.parent)
        target.write_bytes(payload)
        self.files += 1
        self.bytes += len(payload)
        return len(payload)


def _grouped(cur: duckdb.DuckDBPyConnection) -> Iterator[tuple[int, list[tuple[Any, ...]]]]:
    """Stream rows ordered by their first column as (key, rows) groups."""
    key: int | None = None
    group: list[tuple[Any, ...]] = []
    while batch := cur.fetchmany(20_000):
        for row in batch:
            if row[0] != key:
                if key is not None:
                    yield key, group
                key, group = row[0], []
            group.append(row)
    if key is not None:
        yield key, group


def _flag_counts(rows: list[tuple[Any, ...]]) -> tuple[list[int], list[int]]:
    """Turn (_, tile, flags, count) rows ordered by tile into (tiles, four counts per tile)."""
    tiles: list[int] = []
    counts: list[int] = []
    for _ref, tile, flags, n in rows:
        if not tiles or tiles[-1] != tile:
            tiles.append(int(tile))
            counts.extend((0, 0, 0, 0))
        counts[len(counts) - 4 + int(flags)] = int(n)
    return tiles, counts


def _write_name_index(writer: _Writer, postings: dict[str, array], version: str) -> tuple[list[str], list[str]]:
    """Write postings sharded by 2-char prefix, splitting oversized shards by 3 chars."""
    by_prefix: dict[str, list[str]] = {}
    for token in postings:
        by_prefix.setdefault(token[:2], []).append(token)

    shards: list[str] = []
    split: list[str] = []

    def encode(tokens: list[str]) -> dict[str, Any]:
        return {
            t: 0 if len(postings[t]) > COMMON_TOKEN_DF else _deltas(postings[t].tolist()) for t in sorted(tokens)
        }

    for prefix in sorted(by_prefix):
        body = encode(by_prefix[prefix])
        if len(_dumps(body)) <= SHARD_SPLIT_BYTES:
            writer.write(f"s/q/{prefix}.json", {"v": version, "t": body})
            shards.append(prefix)
            continue
        split.append(prefix)
        sub: dict[str, dict[str, Any]] = {}
        for token, plist in body.items():
            sub.setdefault(token[:3], {})[token] = plist
        for key in sorted(sub):
            writer.write(f"s/q/{key}.json", {"v": version, "t": sub[key]})
            shards.append(key)
    return shards, split


def build_static_data(
    snapshot_dir: Path,
    data_dir: Path,
    release_date: str,
    manifest_hash: str,
    memory_limit: str = "6GB",
    threads: int = 4,
    temp_dir: Path | None = None,
    tile_cap: int = DEFAULT_TILE_CAP,
) -> dict[str, Any]:
    """Write every static data file under `data_dir` (the deployed site's /data) from a Parquet snapshot."""
    shutil.rmtree(data_dir / "s", ignore_errors=True)
    version = hashlib.sha256(f"{manifest_hash}|{STATIC_FORMAT_VERSION}|{SNAPSHOT_VERSION}|{tile_cap}".encode()).hexdigest()[:12]
    writer = _Writer(data_dir)

    def src(table: str) -> str:
        return f"read_parquet('{(snapshot_dir / f'{table}.parquet').as_posix()}')"

    con = duckdb.connect(":memory:")
    try:
        con.execute(f"SET memory_limit = '{memory_limit}'; SET threads = {int(threads)};")
        if temp_dir is not None:
            temp_dir.mkdir(parents=True, exist_ok=True)
            con.execute(f"SET temp_directory = '{temp_dir.as_posix()}';")

        # 1. Assign every location to a quadtree tile. Packing (cell, id) into one int sorts both at once.
        packed: list[int] = []
        cur = con.execute(f"SELECT id, lat, lon FROM {src('locations')}")
        while batch := cur.fetchmany(100_000):
            packed.extend((cell_code(lat, lon) << 52) | loc_id for loc_id, lat, lon in batch)
        if not packed:
            raise RuntimeError("Snapshot has no locations; refusing to publish an empty static site.")
        packed.sort()
        codes = [p >> 52 for p in packed]
        id_mask = (1 << 52) - 1

        network_ids = [int(r[0]) for r in con.execute(f"SELECT id FROM {src('networks')} ORDER BY id").fetchall()]
        specialty_ids = [int(r[0]) for r in con.execute(f"SELECT id FROM {src('specialties')} ORDER BY id").fetchall()]

        cap = tile_cap
        while True:
            leaves = split_tiles(codes, cap)
            # 1,600 allows for name shards; the real total is checked again at the end.
            if 2 * len(leaves) + len(network_ids) + len(specialty_ids) + 1_600 <= MAX_FILES:
                break
            cap = cap * 3 // 2
            logger.info("Too many tiles (%d) for Cloudflare Pages; raising the tile cap to %d rows.", len(leaves), cap)

        tile_col = array("i", bytes(4 * len(packed)))
        for idx, (_z, _x, _y, lo, hi) in enumerate(leaves):
            tile_col[lo:hi] = array("i", [idx]) * (hi - lo)
        tiles_tbl = pa.table(
            {
                "id": pa.array((p & id_mask for p in packed), type=pa.int64(), size=len(packed)),
                "tile": pa.array(tile_col, type=pa.int32()),
            }
        )
        total = len(packed)
        del packed, codes, tile_col
        con.register("_tiles", tiles_tbl)
        con.execute(
            f"""
            CREATE TABLE loc_tile AS
            SELECT t.id, t.tile, {_FLAGS_SQL} AS flags FROM _tiles t JOIN {src('locations')} l ON l.id = t.id
            """
        )
        con.unregister("_tiles")
        del tiles_tbl

        keys = [f"{z}-{x}-{y}" for z, x, y, _lo, _hi in leaves]
        counts = [hi - lo for *_zxy, lo, hi in leaves]

        # 2. Listing tiles, plus the name postings gathered while streaming them.
        postings: dict[str, array] = {}
        tile_hash: list[str] = [""] * len(leaves)
        centers: list[float] = [0.0] * (2 * len(leaves))
        flag_counts = [0] * (4 * len(leaves))
        cur = con.execute(
            f"""
            SELECT t.tile, l.id, l.fhir_id, l.name, l.address, l.city, l.state, l.zip, l.phone,
                   ROUND(l.lat, 5), ROUND(l.lon, 5), COALESCE(o.name, ''),
                   t.flags,
                   l.practitioner_count, COALESCE(s.ids, [])
            FROM {src('locations')} l
            JOIN loc_tile t ON t.id = l.id
            LEFT JOIN {src('organizations')} o ON o.id = l.org_id
            LEFT JOIN (
                SELECT location_id, LIST(specialty_id ORDER BY specialty_id) AS ids
                FROM {src('location_specialties')} GROUP BY location_id
            ) s ON s.location_id = l.id
            ORDER BY t.tile, l.id
            """
        )
        ordinal = 0
        for tile, group in _grouped(cur):
            rows = [list(r[1:]) for r in group]
            digest = hashlib.sha256(b"".join(int(r[0]).to_bytes(8, "big") for r in rows)).hexdigest()[:8]
            tile_hash[tile] = digest
            writer.write(f"s/t/{keys[tile]}.json", {"v": version, "h": digest, "r": rows})
            centers[2 * tile] = round(sum(r[8] for r in rows) / len(rows), 3)
            centers[2 * tile + 1] = round(sum(r[9] for r in rows) / len(rows), 3)
            for r in rows:
                flag_counts[4 * tile + r[11]] += 1
                for token in tokenize(f"{r[2]} {r[10]} {r[4]}"):
                    plist = postings.get(token)
                    if plist is None:
                        postings[token] = plist = array("I")
                    plist.append(ordinal)
                ordinal += 1
        if ordinal != total:
            raise RuntimeError(f"Static tiles hold {ordinal} listings but the snapshot has {total}.")

        shards, split = _write_name_index(writer, postings, version)
        del postings

        # 3. Networks per listing (same row order as the listing tile), deduplicated within the tile.
        writer.write("s/networks.json", {"v": version, "ids": network_ids})
        cur = con.execute(
            f"""
            WITH net AS (SELECT id, ROW_NUMBER() OVER (ORDER BY id) - 1 AS k FROM {src('networks')}),
            agg AS (
                SELECT ln.location_id, LIST(net.k ORDER BY net.k) AS ks
                FROM {src('location_networks')} ln JOIN net ON net.id = ln.network_id
                GROUP BY ln.location_id
            )
            SELECT t.tile, COALESCE(agg.ks, []) FROM loc_tile t LEFT JOIN agg ON agg.location_id = t.id
            ORDER BY t.tile, t.id
            """
        )
        for tile, group in _grouped(cur):
            sets: dict[tuple[int, ...], int] = {}
            row_set = [sets.setdefault(tuple(r[1]), len(sets)) for r in group]
            writer.write(
                f"s/n/{keys[tile]}.json",
                {"v": version, "h": tile_hash[tile], "s": [list(s) for s in sets], "i": row_set},
            )

        # 4. Which tiles contain each specialty / network. Every id gets a file, so "none" is explicit.
        for folder, table, column, all_ids in (
            ("sp", "location_specialties", "specialty_id", specialty_ids),
            ("nt", "location_networks", "network_id", network_ids),
        ):
            pending = set(all_ids)
            cur = con.execute(
                f"""
                SELECT x.{column}, t.tile, t.flags, COUNT(DISTINCT x.location_id)
                FROM {src(table)} x JOIN loc_tile t ON t.id = x.location_id GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
                """
            )
            for ref_id, group in _grouped(cur):
                tiles, per_flag = _flag_counts(group)
                writer.write(f"s/{folder}/{ref_id}.json", {"v": version, "t": _deltas(tiles), "n": per_flag})
                pending.discard(int(ref_id))
            for ref_id in sorted(pending):
                writer.write(f"s/{folder}/{ref_id}.json", {"v": version, "t": [], "n": []})

        # 5. The same for all networks of one insurer; adding up their files would count shared listings repeatedly.
        by_insurer: dict[str, list[int]] = {}
        for net_id, name, payer in con.execute(f"SELECT id, name, payer_name FROM {src('networks')} ORDER BY id").fetchall():
            if found := insurer_of(name or "", payer or ""):
                by_insurer.setdefault(found[0], []).append(int(net_id))
        for key, ids in sorted(by_insurer.items()):
            group = con.execute(
                f"""
                SELECT 0, t.tile, t.flags, COUNT(DISTINCT x.location_id)
                FROM {src("location_networks")} x JOIN loc_tile t ON t.id = x.location_id
                WHERE x.network_id IN ({",".join(map(str, ids))}) GROUP BY 2, 3 ORDER BY 2, 3
                """
            ).fetchall()
            tiles, per_flag = _flag_counts(group)
            writer.write(f"s/nt/{key}.json", {"v": version, "ids": ids, "t": _deltas(tiles), "n": per_flag})
    finally:
        con.close()

    writer.write(
        "static_index.json",
        {
            "format": STATIC_FORMAT_VERSION,
            "v": version,
            "release_date": release_date,
            "manifest_hash": manifest_hash,
            "count": total,
            "tiles": keys,
            "counts": counts,
            "flag_counts": flag_counts,
            "centers": centers,
            "name_shards": shards,
            "name_split": split,
        },
    )
    if writer.files > MAX_FILES:
        raise RuntimeError(f"Static site has {writer.files} data files; Cloudflare Pages Free allows 20,000 in all.")
    summary = {
        "version": version,
        "locations": total,
        "tiles": len(leaves),
        "tile_cap": cap,
        "max_tile_rows": max(counts),
        "name_shards": len(shards),
        "files": writer.files,
        "raw_mb": round(writer.bytes / 1e6, 1),
    }
    logger.info("Static site data built: %s", summary)
    return summary


def fill_zip_places(zcta_json: Path, snapshot_dir: Path) -> int:
    """Name each ZIP after its listings' most common city and state; the Census centroid file has neither.

    City search in the SPA and the state used for clinician search both depend on these names.
    """
    if not zcta_json.exists():
        return 0
    zcta: dict[str, list[Any]] = json.loads(zcta_json.read_text(encoding="utf-8"))
    con = duckdb.connect(":memory:")
    try:
        rows = con.execute(
            f"""
            SELECT zip, city, state FROM (
                SELECT zip, UPPER(TRIM(city)) AS city, state, COUNT(*) AS n
                FROM read_parquet('{(snapshot_dir / "locations.parquet").as_posix()}')
                WHERE zip <> '' AND TRIM(city) <> '' AND state <> '' GROUP BY 1, 2, 3
            )
            QUALIFY ROW_NUMBER() OVER (PARTITION BY zip ORDER BY n DESC, city, state) = 1
            """
        ).fetchall()
    finally:
        con.close()
    filled = 0
    for zip5, city, state in rows:
        entry = zcta.get(zip5)
        if entry and not (len(entry) >= 4 and entry[2] and entry[3]):
            zcta[zip5] = [entry[0], entry[1], string.capwords(city), state]
            filled += 1
    zcta_json.write_bytes(_dumps(zcta))
    return filled


def drop_empty_networks(plans: dict[str, Any], snapshot_dir: Path) -> dict[str, Any]:
    """Leave out networks no location belongs to, and plans left without a network: a search can't find anything.

    The names of those plans are kept as "unlinked", so the site can say why choosing them is not possible.
    """
    con = duckdb.connect(":memory:")
    try:
        path = (snapshot_dir / "location_networks.parquet").as_posix()
        used = {int(r[0]) for r in con.execute(f"SELECT DISTINCT network_id FROM read_parquet('{path}')").fetchall()}
    finally:
        con.close()
    kept = [{**p, "network_ids": [n for n in p["network_ids"] if n in used]} for p in plans["plans"]]
    linked = {(p["payer"], p["name"]) for p in kept if p["network_ids"]}
    unlinked: dict[str, set[str]] = {}
    for p in kept:
        if (p["payer"], p["name"]) not in linked:
            unlinked.setdefault(p["payer"], set()).add(p["name"])
    return {
        **plans,
        "plans": [p for p in kept if p["network_ids"]],
        "unlinked": [[payer, sorted(names)] for payer, names in sorted(unlinked.items())],
        "networks": [n for n in plans["networks"] if n["id"] in used],
    }


def group_insurers(plans: dict[str, Any], data_dir: Path) -> dict[str, Any]:
    """Mark the networks of INSURERS, and replace the arbitrary subsidiary CMS lists as their payer.

    Each insurer also gets its number of facilities, so the site can warn where CMS has next to nothing.
    """
    names: dict[str, str] = {}
    networks = []
    for net in plans["networks"]:
        if found := insurer_of(net["name"], net["payer"]):
            key, insurer, coded = found
            names[key] = insurer
            net = {**net, "payer": insurer, "insurer": key, **({"coded": True} if coded else {})}
        networks.append(net)
    insurers = [
        {"key": k, "name": n, "facilities": sum(json.loads((data_dir / f"s/nt/{k}.json").read_text())["n"])}
        for k, n in sorted(names.items())
    ]
    return {**plans, "networks": networks, "insurers": insurers}


def build_static_dist(web_dist_dir: Path, plans_json: Path, out_dir: Path, **build_kwargs: Any) -> dict[str, Any]:
    """Assemble the complete deployable site: the built SPA, plans.json, static data and cache headers."""
    if not (web_dist_dir / "index.html").exists():
        raise FileNotFoundError(
            f"Built SPA not found at {web_dist_dir}. Build the frontend (`npm run build:web`) first."
        )
    shutil.rmtree(out_dir, ignore_errors=True)
    shutil.copytree(web_dist_dir, out_dir)
    data_dir = out_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    summary = build_static_data(data_dir=data_dir, **build_kwargs)
    if plans_json.exists():
        # Same release version as the tiles, so the SPA can tell when its copy is out of date
        plans = drop_empty_networks(json.loads(plans_json.read_text(encoding="utf-8")), build_kwargs["snapshot_dir"])
        plans = group_insurers(plans, data_dir)
        (data_dir / "plans.json").write_bytes(_dumps({**plans, "v": summary["version"]}))
    summary["zip_places_filled"] = fill_zip_places(data_dir / "zcta.json", build_kwargs["snapshot_dir"])
    (out_dir / "_headers").write_text(HEADERS_FILE, encoding="utf-8")
    return summary
