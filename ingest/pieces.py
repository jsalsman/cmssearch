"""Split a full initial D1 load into N cumulative pieces that fit Workers Free's daily write allowance.

Piece k (0-based) holds the locations assigned to groups 0..k, together with exactly the rows those
locations need: their junction rows, organizations, practitioners, networks, the plans on those
networks, and search rows. Locations are taken in id order (ids are uniform SHA-256 values, so this
is a random order) and cut where the running total of estimated D1 rows written crosses k/N of the
whole; a practitioner, organization or network shared by many locations is charged once, to the
first location that brings it in, so every piece costs about the same. Pieces are cumulative because each one is synced as a full reconcile (no prior snapshot):
D1 rows already written by earlier pieces are skipped as identical, and only group k's rows are new.
The last piece is the whole snapshot, so finishing it is an ordinary full reconcile.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import duckdb

# table -> SQL selecting its rows for the piece, given views `L` (piece locations) and `src(t)`.
_PIECE_FILTERS: dict[str, str] = {
    "locations": "SELECT * FROM {locations} WHERE id IN (SELECT id FROM L)",
    "location_practitioners": "SELECT * FROM {location_practitioners} WHERE location_id IN (SELECT id FROM L)",
    "location_specialties": "SELECT * FROM {location_specialties} WHERE location_id IN (SELECT id FROM L)",
    "location_networks": "SELECT * FROM {location_networks} WHERE location_id IN (SELECT id FROM L)",
    "name_fts_source": "SELECT * FROM {name_fts_source} WHERE location_id IN (SELECT id FROM L)",
    "organizations": "SELECT * FROM {organizations} WHERE id IN (SELECT org_id FROM L)",
    "practitioners": (
        "SELECT * FROM {practitioners} WHERE id IN "
        "(SELECT practitioner_id FROM {location_practitioners} WHERE location_id IN (SELECT id FROM L))"
    ),
    "networks": (
        "SELECT * FROM {networks} WHERE id IN "
        "(SELECT network_id FROM {location_networks} WHERE location_id IN (SELECT id FROM L))"
    ),
    "plan_networks": (
        "SELECT * FROM {plan_networks} WHERE network_id IN "
        "(SELECT network_id FROM {location_networks} WHERE location_id IN (SELECT id FROM L))"
    ),
    "insurance_plans": (
        "SELECT * FROM {insurance_plans} WHERE id IN (SELECT plan_id FROM {plan_networks} WHERE network_id IN "
        "(SELECT network_id FROM {location_networks} WHERE location_id IN (SELECT id FROM L)))"
    ),
}


# Estimated D1 rows written per row, index entries included (row + PK/UNIQUE autoindexes + indexes
# from migrations/; locations add the R*Tree and FTS5 rows written in the same sync).
_WRITE_WEIGHTS = {
    "location": 9,
    "location_practitioners": 3,
    "location_specialties": 3,
    "location_networks": 3,
    "practitioners": 2,
    "organizations": 2,
    "networks": 3,
    "plan_networks": 3,
    "insurance_plans": 3,
}


def _create_location_groups(con: duckdb.DuckDBPyConnection, src, pieces: int) -> None:
    """Create table G(id, org_id, grp): each location's piece, balancing estimated rows written."""
    w = _WRITE_WEIGHTS
    con.execute(
        f"""
        CREATE TEMP TABLE ord AS
        SELECT id, org_id, row_number() OVER (ORDER BY id) AS rn FROM {src('locations')};

        CREATE TEMP TABLE first_prac AS
        SELECT min(o.rn) AS rn FROM {src('location_practitioners')} lp JOIN ord o ON o.id = lp.location_id
        GROUP BY lp.practitioner_id;

        CREATE TEMP TABLE first_org AS
        SELECT min(rn) AS rn FROM ord WHERE org_id IS NOT NULL GROUP BY org_id;

        CREATE TEMP TABLE first_net AS
        SELECT ln.network_id, min(o.rn) AS rn
        FROM {src('location_networks')} ln JOIN ord o ON o.id = ln.location_id
        GROUP BY ln.network_id;

        CREATE TEMP TABLE net_cost AS
        SELECT f.rn, {w['networks']}
               + {w['plan_networks']} * (SELECT count(*) FROM {src('plan_networks')} pn
                                         WHERE pn.network_id = f.network_id) AS cost
        FROM first_net f;

        CREATE TEMP TABLE first_plan AS
        SELECT min(f.rn) AS rn FROM {src('plan_networks')} pn JOIN first_net f ON f.network_id = pn.network_id
        GROUP BY pn.plan_id;

        CREATE TEMP TABLE cost AS
        SELECT rn, sum(c) AS c FROM (
            SELECT rn, {w['location']} AS c FROM ord
            UNION ALL SELECT o.rn, {w['location_practitioners']} FROM {src('location_practitioners')} x
                JOIN ord o ON o.id = x.location_id
            UNION ALL SELECT o.rn, {w['location_specialties']} FROM {src('location_specialties')} x
                JOIN ord o ON o.id = x.location_id
            UNION ALL SELECT o.rn, {w['location_networks']} FROM {src('location_networks')} x
                JOIN ord o ON o.id = x.location_id
            UNION ALL SELECT rn, {w['practitioners']} FROM first_prac
            UNION ALL SELECT rn, {w['organizations']} FROM first_org
            UNION ALL SELECT rn, cost FROM net_cost
            UNION ALL SELECT rn, {w['insurance_plans']} FROM first_plan
        ) GROUP BY rn;

        CREATE TEMP TABLE G AS
        WITH run AS (
            SELECT o.id, o.org_id,
                   sum(coalesce(c.c, 0)) OVER (ORDER BY o.rn) AS cum,
                   sum(coalesce(c.c, 0)) OVER () AS total
            FROM ord o LEFT JOIN cost c ON c.rn = o.rn
        )
        SELECT id, org_id,
               least({pieces - 1}, CAST(floor((cum - 1) * {pieces} / greatest(total, 1)) AS BIGINT)) AS grp
        FROM run;
        """
    )


def piece_manifest_hash(manifest_hash: str, piece: int, pieces: int) -> str:
    """release_meta hash for an intermediate piece.

    The Pages Functions edge cache keys on the first 12 hex chars of manifest_hash, so each piece
    needs a hash that differs there (a suffix would collide and serve the previous piece's results).
    """
    return hashlib.sha256(f"{manifest_hash}|piece {piece + 1}/{pieces}".encode("utf-8")).hexdigest()


def build_piece_snapshot(
    full_dir: Path,
    out_dir: Path,
    piece: int,
    pieces: int,
    memory_limit: str = "6GB",
    temp_dir: Path | None = None,
) -> Path:
    """Write the cumulative snapshot for `piece` (0-based) of `pieces` into `out_dir` and return it."""
    if not 0 <= piece < pieces:
        raise ValueError(f"piece {piece} out of range for {pieces} pieces")
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)

    def src(table: str) -> str:
        return f"read_parquet('{(full_dir / f'{table}.parquet').as_posix()}')"

    names = {p.stem for p in full_dir.glob("*.parquet")}
    con = duckdb.connect(":memory:")
    try:
        # Same bounds as transform/diff: the full snapshot already sits on Cloud Run's in-memory /tmp.
        con.execute(f"SET memory_limit = '{memory_limit}';")
        con.execute("SET preserve_insertion_order = false;")
        if temp_dir is not None:
            temp_dir.mkdir(parents=True, exist_ok=True)
            con.execute(f"SET temp_directory = '{temp_dir.as_posix()}';")
        _create_location_groups(con, src, pieces)
        con.execute(f"CREATE TEMP VIEW L AS SELECT id, org_id FROM G WHERE grp <= {piece};")
        fmt = {t: src(t) for t in _PIECE_FILTERS}
        for table in sorted(names):
            dest = (out_dir / f"{table}.parquet").as_posix()
            query = _PIECE_FILTERS.get(table)
            if query is None:
                # Reference tables (specialties, ...) go in whole; they are small and idempotent.
                shutil.copy2(full_dir / f"{table}.parquet", out_dir / f"{table}.parquet")
                continue
            missing = [t for t in fmt if f"{{{t}}}" in query and t not in names]
            if missing:
                raise FileNotFoundError(f"Snapshot lacks {missing} needed to cut table '{table}'")
            con.execute(f"COPY ({query.format(**fmt)}) TO '{dest}' (FORMAT PARQUET);")
    finally:
        con.close()
    for extra in full_dir.iterdir():
        if extra.is_file() and extra.suffix != ".parquet":
            shutil.copy2(extra, out_dir / extra.name)
    return out_dir
