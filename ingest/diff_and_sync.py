"""Streaming Parquet snapshot diffing in DuckDB + byte-bounded, rate-limited Cloudflare D1 sync."""

from __future__ import annotations

import logging
import math
import random
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import duckdb
import httpx
import pyarrow as pa

from ingest.config import IngestConfig, REPO_ROOT
from ingest.manifest import ReleaseManifest

logger = logging.getLogger(__name__)

# Hard Cloudflare D1 SQL statement cap is 100,000 bytes; keep comfortable margin
D1_HARD_STATEMENT_CAP_BYTES = 90_000


@dataclass(frozen=True)
class TableSpec:
    name: str
    columns: tuple[str, ...]
    pk_columns: tuple[str, ...]
    pk_types: tuple[str, ...]  # 'int' or 'str'


# Ordered in parent -> child FK insertion order.
# Deletes are applied in reverse order!
TABLE_SPECS: list[TableSpec] = [
    TableSpec("specialties", ("id", "nucc_code", "display_name"), ("id",), ("int",)),
    TableSpec("organizations", ("id", "name", "type"), ("id",), ("str",)),
    TableSpec("networks", ("id", "fhir_id", "name", "payer_name"), ("id",), ("int",)),
    TableSpec("insurance_plans", ("id", "fhir_id", "name", "payer_name", "plan_type"), ("id",), ("int",)),
    TableSpec("plan_networks", ("plan_id", "network_id"), ("plan_id", "network_id"), ("int", "int")),
    TableSpec(
        "locations",
        (
            "id",
            "fhir_id",
            "name",
            "address",
            "city",
            "state",
            "zip",
            "phone",
            "lat",
            "lon",
            "org_id",
            "provider_type",
            "accepting_new_patients",
            "practitioner_count",
            "primary_specialty",
        ),
        ("id",),
        ("int",),
    ),
    TableSpec("practitioners", ("id", "npi", "name", "credentials", "gender", "languages"), ("id",), ("str",)),
    TableSpec(
        "location_practitioners",
        ("location_id", "practitioner_id", "specialty_ids", "accepting_new_patients"),
        ("location_id", "practitioner_id"),
        ("int", "str"),
    ),
    TableSpec("location_specialties", ("location_id", "specialty_id"), ("location_id", "specialty_id"), ("int", "int")),
    TableSpec("location_networks", ("location_id", "network_id"), ("location_id", "network_id"), ("int", "int")),
]

FTS_SPEC = TableSpec(
    "name_fts_source",
    ("location_id", "org_name", "location_name", "practitioner_names", "city", "state", "zip"),
    ("location_id",),
    ("int",),
)


def _sql_literal(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            return "NULL"
        return str(val)
    cleaned = str(val).replace("\x00", "")
    escaped = cleaned.replace("'", "''")
    return f"'{escaped}'"


def _strip_sql_comments(raw_sql: str) -> str:
    """Remove -- line comments outside single-quoted string literals."""
    out_lines: list[str] = []
    for line in raw_sql.splitlines():
        in_quote = False
        cut_idx: int | None = None
        i = 0
        while i < len(line):
            ch = line[i]
            if ch == "'":
                if in_quote and i + 1 < len(line) and line[i + 1] == "'":
                    i += 2
                    continue
                in_quote = not in_quote
            elif not in_quote and ch == "-" and i + 1 < len(line) and line[i + 1] == "-":
                cut_idx = i
                break
            i += 1
        trimmed = (line[:cut_idx] if cut_idx is not None else line).strip()
        if trimmed:
            out_lines.append(trimmed)
    return "\n".join(out_lines)


def _split_sql_statements(raw_sql: str) -> list[str]:
    cleaned = _strip_sql_comments(raw_sql)
    stmts: list[str] = []
    buf: list[str] = []
    for line in cleaned.splitlines():
        buf.append(line)
        if line.endswith(";"):
            stmt = "\n".join(buf).strip()
            buf = []
            if stmt and not stmt.upper().startswith("PRAGMA "):
                stmts.append(stmt)
    if buf:
        tail = "\n".join(buf).strip()
        if tail and not tail.upper().startswith("PRAGMA "):
            stmts.append(tail)
    return stmts


def _iter_existing_pks_from_d1(
    query_fn: Callable[[str], list[dict[str, Any]]],
    table_name: str,
    pk_columns: tuple[str, ...],
    pk_types: tuple[str, ...],
    select_aliases: tuple[str, ...] | None = None,
    page_size: int = 5000,
) -> Iterator[list[tuple[Any, ...]]]:
    """Stream existing primary keys from D1 in keyset-paginated chunks using SQLite row-value comparisons."""
    aliases = select_aliases or pk_columns
    select_expr = ", ".join(
        f"{col} AS {alias}" if col != alias else col
        for col, alias in zip(pk_columns, aliases, strict=True)
    )
    order_sql = ", ".join(pk_columns)
    last_key: tuple[Any, ...] | None = None

    while True:
        if last_key is None:
            sql = f"SELECT {select_expr} FROM {table_name} ORDER BY {order_sql} LIMIT {page_size};"
        elif len(pk_columns) == 1:
            sql = (
                f"SELECT {select_expr} FROM {table_name} "
                f"WHERE {pk_columns[0]} > {_sql_literal(last_key[0])} "
                f"ORDER BY {order_sql} LIMIT {page_size};"
            )
        else:
            lhs = "(" + ", ".join(pk_columns) + ")"
            rhs = "(" + ", ".join(_sql_literal(v) for v in last_key) + ")"
            sql = (
                f"SELECT {select_expr} FROM {table_name} "
                f"WHERE {lhs} > {rhs} "
                f"ORDER BY {order_sql} LIMIT {page_size};"
            )

        rows = query_fn(sql)
        if not rows:
            break
        page: list[tuple[Any, ...]] = []
        for row in rows:
            key = tuple(
                int(row[alias]) if pk_t == "int" else str(row[alias])
                for alias, pk_t in zip(aliases, pk_types, strict=True)
            )
            page.append(key)
        yield page
        last_key = page[-1]
        if len(rows) < page_size:
            break


def _populate_duckdb_existing_pks(
    con: duckdb.DuckDBPyConnection,
    temp_table: str,
    query_fn: Callable[[str], list[dict[str, Any]]],
    table_name: str,
    pk_columns: tuple[str, ...],
    pk_types: tuple[str, ...],
    select_aliases: tuple[str, ...] | None = None,
) -> int:
    """Stream existing PKs from D1 directly into a temporary DuckDB table without holding all tables in Python."""
    aliases = select_aliases or pk_columns
    col_defs = ", ".join(
        f"{alias} {'BIGINT' if pk_t == 'int' else 'VARCHAR'}"
        for alias, pk_t in zip(aliases, pk_types, strict=True)
    )
    con.execute(f"DROP TABLE IF EXISTS {temp_table};")
    con.execute(f"CREATE TEMP TABLE {temp_table} ({col_defs});")

    total = 0
    for page in _iter_existing_pks_from_d1(
        query_fn=query_fn,
        table_name=table_name,
        pk_columns=pk_columns,
        pk_types=pk_types,
        select_aliases=aliases,
    ):
        arrow_cols = {
            alias: pa.array(
                [r[idx] for r in page],
                type=pa.int64() if pk_t == "int" else pa.string(),
            )
            for idx, (alias, pk_t) in enumerate(zip(aliases, pk_types, strict=True))
        }
        con.register("_pk_page", pa.table(arrow_cols))
        con.execute(f"INSERT INTO {temp_table} SELECT * FROM _pk_page;")
        con.unregister("_pk_page")
        total += len(page)
    return total


def _populate_duckdb_rows(
    con: duckdb.DuckDBPyConnection,
    temp_table: str,
    query_fn: Callable[[str], list[dict[str, Any]]],
    table_name: str,
    key_col: str,
    columns: tuple[tuple[str, str, str], ...],
    page_size: int = 2000,
) -> int:
    """Copy D1 rows into a DuckDB temp table, keyset-paginated on an integer `key_col`.

    `columns` holds (sql_expr, alias, duckdb_type); the first must be the key itself.
    """
    con.execute(f"DROP TABLE IF EXISTS {temp_table};")
    con.execute(
        f"CREATE TEMP TABLE {temp_table} ({', '.join(f'{alias} {typ}' for _e, alias, typ in columns)});"
    )
    select_sql = ", ".join(f"{expr} AS {alias}" for expr, alias, _t in columns)
    aliases = [alias for _e, alias, _t in columns]
    arrow_types = {"BIGINT": pa.int64(), "DOUBLE": pa.float64(), "VARCHAR": pa.string()}
    total = 0
    last: int | None = None
    while True:
        where = f"WHERE {key_col} > {last} " if last is not None else ""
        rows = query_fn(f"SELECT {select_sql} FROM {table_name} {where}ORDER BY {key_col} LIMIT {page_size};")
        if not rows:
            break
        page = pa.table(
            {
                alias: pa.array([r.get(alias) for r in rows], type=arrow_types[typ])
                for _e, alias, typ in columns
            }
        )
        con.register("_row_page", page)
        con.execute(f"INSERT INTO {temp_table} SELECT {', '.join(aliases)} FROM _row_page;")
        con.unregister("_row_page")
        total += len(rows)
        last = int(rows[-1][aliases[0]])
        if len(rows) < page_size:
            break
    return total


_RTREE_ROW_COLUMNS = (
    ("id", "id", "BIGINT"),
    ("min_lat", "min_lat", "DOUBLE"),
    ("max_lat", "max_lat", "DOUBLE"),
    ("min_lon", "min_lon", "DOUBLE"),
    ("max_lon", "max_lon", "DOUBLE"),
)
_FTS_ROW_COLUMNS = (("rowid", "location_id", "BIGINT"),) + tuple(
    (col, col, "VARCHAR") for col in FTS_SPEC.columns[1:]
)


def _iter_cursor_rows(cur: duckdb.DuckDBPyConnection, fetch_size: int = 1000) -> Iterator[tuple[Any, ...]]:
    while True:
        batch = cur.fetchmany(fetch_size)
        if not batch:
            break
        yield from batch


def _iter_byte_bounded_upserts(
    spec: TableSpec,
    rows: Iterator[tuple[Any, ...]],
    max_rows: int,
    max_bytes: int,
) -> Iterator[tuple[str, int]]:
    """Yield (sql_stmt, row_count) using ON CONFLICT DO UPDATE/DO NOTHING within D1's byte budget."""
    cols_sql = ", ".join(spec.columns)
    pk_sql = ", ".join(spec.pk_columns)
    non_pk_cols = [c for c in spec.columns if c not in spec.pk_columns]
    if non_pk_cols:
        update_set = ", ".join(f"{col}=excluded.{col}" for col in non_pk_cols)
        # Skip identical rows: D1 bills (and the free tier caps) rows written, so a resumed or
        # reconciling sync must not rewrite rows (and their index entries) that already match.
        cur_vals = ", ".join(f"{spec.name}.{col}" for col in non_pk_cols)
        new_vals = ", ".join(f"excluded.{col}" for col in non_pk_cols)
        suffix = (
            f" ON CONFLICT ({pk_sql}) DO UPDATE SET {update_set} "
            f"WHERE ({cur_vals}) IS NOT ({new_vals});"
        )
    else:
        suffix = f" ON CONFLICT ({pk_sql}) DO NOTHING;"
    prefix = f"INSERT INTO {spec.name} ({cols_sql}) VALUES "
    overhead = len(prefix.encode("utf-8")) + len(suffix.encode("utf-8"))
    cap = min(max_bytes, D1_HARD_STATEMENT_CAP_BYTES)

    buf: list[str] = []
    cur_bytes = overhead
    for row in rows:
        tup = "(" + ", ".join(_sql_literal(v) for v in row) + ")"
        tup_bytes = len(tup.encode("utf-8")) + (2 if buf else 0)
        if buf and (len(buf) >= max_rows or cur_bytes + tup_bytes > cap):
            yield prefix + ", ".join(buf) + suffix, len(buf)
            buf = []
            cur_bytes = overhead
        if overhead + len(tup.encode("utf-8")) > D1_HARD_STATEMENT_CAP_BYTES:
            raise ValueError(
                f"Single row for table '{spec.name}' exceeds Cloudflare D1's 100 KB SQL statement limit."
            )
        buf.append(tup)
        cur_bytes += tup_bytes
    if buf:
        yield prefix + ", ".join(buf) + suffix, len(buf)


def _iter_byte_bounded_deletes(
    table_name: str,
    pk_columns: tuple[str, ...],
    rows: Iterator[tuple[Any, ...]],
    max_rows: int,
    max_bytes: int,
) -> Iterator[tuple[str, int]]:
    """Yield byte-bounded DELETE statements using IN (...) or SQLite row-value IN (VALUES ...)."""
    cap = min(max_bytes, D1_HARD_STATEMENT_CAP_BYTES)
    if len(pk_columns) == 1:
        prefix = f"DELETE FROM {table_name} WHERE {pk_columns[0]} IN ("
        suffix = ");"
    else:
        lhs = "(" + ", ".join(pk_columns) + ")"
        prefix = f"DELETE FROM {table_name} WHERE {lhs} IN (VALUES "
        suffix = ");"

    overhead = len(prefix.encode("utf-8")) + len(suffix.encode("utf-8"))
    buf: list[str] = []
    cur_bytes = overhead

    for row in rows:
        if len(pk_columns) == 1:
            elem = _sql_literal(row[0])
        else:
            elem = "(" + ", ".join(_sql_literal(v) for v in row) + ")"
        elem_bytes = len(elem.encode("utf-8")) + (2 if buf else 0)
        if buf and (len(buf) >= max_rows or cur_bytes + elem_bytes > cap):
            yield prefix + ", ".join(buf) + suffix, len(buf)
            buf = []
            cur_bytes = overhead
        buf.append(elem)
        cur_bytes += elem_bytes
    if buf:
        yield prefix + ", ".join(buf) + suffix, len(buf)


def _iter_byte_bounded_rtree_upserts(
    rows: Iterator[tuple[Any, ...]],
    max_rows: int,
    max_bytes: int,
) -> Iterator[tuple[str, int]]:
    prefix = "INSERT OR REPLACE INTO locations_rtree (id, min_lat, max_lat, min_lon, max_lon) VALUES "
    suffix = ";"
    overhead = len(prefix.encode("utf-8")) + len(suffix.encode("utf-8"))
    cap = min(max_bytes, D1_HARD_STATEMENT_CAP_BYTES)

    buf: list[str] = []
    cur_bytes = overhead
    for row in rows:
        # locations columns: id=0, lat=8, lon=9
        tup = f"({int(row[0])}, {float(row[8])}, {float(row[8])}, {float(row[9])}, {float(row[9])})"
        tup_bytes = len(tup.encode("utf-8")) + (2 if buf else 0)
        if buf and (len(buf) >= max_rows or cur_bytes + tup_bytes > cap):
            yield prefix + ", ".join(buf) + suffix, len(buf)
            buf = []
            cur_bytes = overhead
        buf.append(tup)
        cur_bytes += tup_bytes
    if buf:
        yield prefix + ", ".join(buf) + suffix, len(buf)


def _iter_atomic_fts_upsert_batches(
    rows: Iterator[tuple[Any, ...]],
    max_rows: int,
    max_bytes: int,
) -> Iterator[tuple[list[str], int]]:
    """Yield paired [DELETE FROM name_fts ..., INSERT INTO name_fts ...] statements for one atomic chunk.

    Pairing DELETE and INSERT for the same rowids in a single D1 request ensures HTTP retries are
    strictly idempotent and can never fail with `UNIQUE constraint failed: name_fts.rowid`.
    """
    insert_prefix = (
        "INSERT INTO name_fts (rowid, location_id, org_name, location_name, practitioner_names, city, state, zip) VALUES "
    )
    cap = min(max_bytes, D1_HARD_STATEMENT_CAP_BYTES)
    overhead = len(insert_prefix.encode("utf-8")) + 64  # room for DELETE prefix

    ids_buf: list[str] = []
    vals_buf: list[str] = []
    cur_bytes = overhead

    for r in rows:
        rid = str(int(r[0]))
        tup = (
            "("
            + ", ".join(
                [
                    rid,
                    rid,
                    _sql_literal(r[1]),
                    _sql_literal(r[2]),
                    _sql_literal(r[3]),
                    _sql_literal(r[4]),
                    _sql_literal(r[5]),
                    _sql_literal(r[6]),
                ]
            )
            + ")"
        )
        added_bytes = len(tup.encode("utf-8")) + len(rid) + 4
        if vals_buf and (len(vals_buf) >= max_rows or cur_bytes + added_bytes > cap):
            del_stmt = f"DELETE FROM name_fts WHERE rowid IN ({', '.join(ids_buf)});"
            ins_stmt = f"{insert_prefix}{', '.join(vals_buf)};"
            yield [del_stmt, ins_stmt], len(vals_buf)
            ids_buf = []
            vals_buf = []
            cur_bytes = overhead
        if overhead + added_bytes > D1_HARD_STATEMENT_CAP_BYTES:
            raise ValueError(
                f"Single name_fts row (location_id={rid}) exceeds Cloudflare D1's 100 KB SQL statement limit."
            )
        ids_buf.append(rid)
        vals_buf.append(tup)
        cur_bytes += added_bytes

    if vals_buf:
        del_stmt = f"DELETE FROM name_fts WHERE rowid IN ({', '.join(ids_buf)});"
        ins_stmt = f"{insert_prefix}{', '.join(vals_buf)};"
        yield [del_stmt, ins_stmt], len(vals_buf)


def resolve_or_create_d1_database(
    account_id: str,
    api_token: str,
    database_name: str = "cmssearch",
    explicit_id: str = "",
) -> str:
    """Return explicit_id if set; otherwise look up (paginated) or create the named Cloudflare D1 database."""
    if explicit_id:
        return explicit_id
    if not (account_id and api_token):
        raise ValueError(
            "CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN must be set to access Cloudflare D1."
        )

    base = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/d1/database"
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }

    with httpx.Client(timeout=30.0) as client:
        page = 1
        while True:
            resp = client.get(
                base,
                headers=headers,
                params={"name": database_name, "page": page, "per_page": 50},
            )
            resp.raise_for_status()
            body = resp.json()
            if not body.get("success", False):
                raise RuntimeError(f"Cloudflare D1 list error: {body.get('errors')}")
            items = body.get("result") or []
            for item in items:
                if str(item.get("name", "")).strip().lower() == database_name.lower():
                    uuid = str(item.get("uuid") or item.get("id") or "").strip()
                    if uuid:
                        logger.info("Auto-discovered Cloudflare D1 database '%s' (%s)", database_name, uuid)
                        return uuid
            result_info = body.get("result_info") or {}
            total_pages = int(result_info.get("total_pages") or 1)
            if page >= total_pages or not items:
                break
            page += 1

        logger.info("Cloudflare D1 database '%s' not found; creating it...", database_name)
        create_resp = client.post(base, headers=headers, json={"name": database_name})
        create_resp.raise_for_status()
        create_body = create_resp.json()
        if not create_body.get("success", False):
            raise RuntimeError(f"Cloudflare D1 create error: {create_body.get('errors')}")
        created = create_body.get("result") or {}
        uuid = str(created.get("uuid") or created.get("id") or "").strip()
        if not uuid:
            raise RuntimeError(f"Failed to create Cloudflare D1 database '{database_name}': {create_resp.text}")
        logger.info("Created Cloudflare D1 database '%s' (%s)", database_name, uuid)
        return uuid


def ensure_remote_d1_schema(client: "CloudflareD1Client", migrations_dir: Path | None = None) -> None:
    """Idempotently apply all migrations/*.sql in sorted order so partial bootstraps self-heal."""
    mig_dir = migrations_dir or (REPO_ROOT / "migrations")
    mig_files = sorted(mig_dir.glob("*.sql"))

    # Check whether core tables, virtual tables, and newest index all exist
    existing = client.query_rows(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'index');"
    )
    existing_names = {str(r.get("name", "")) for r in existing}
    required_objects = {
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
        "release_meta",
        "locations_rtree",
        "name_fts",
        "idx_location_specialties_spec_loc",
        "idx_location_networks_net_loc",
        "idx_locations_zip",
        "idx_location_practitioners_prac",
    }

    if not required_objects.issubset(existing_names):
        logger.info(
            "Applying idempotent schema migrations from %s (missing: %s)...",
            mig_dir,
            sorted(required_objects - existing_names),
        )
        for mig in mig_files:
            for stmt in _split_sql_statements(mig.read_text(encoding="utf-8")):
                client.execute_sql(stmt)

    # Upgrade path for pre-existing release_meta lacking newer tracking columns
    col_rows = client.query_rows("PRAGMA table_info(release_meta);")
    col_names = {str(r.get("name", "")) for r in col_rows}
    if "pages_deployed_hash" not in col_names:
        client.execute_sql(
            "ALTER TABLE release_meta ADD COLUMN pages_deployed_hash TEXT NOT NULL DEFAULT '';"
        )
    if "sync_in_progress" not in col_names:
        client.execute_sql(
            "ALTER TABLE release_meta ADD COLUMN sync_in_progress INTEGER NOT NULL DEFAULT 0;"
        )


def _ensure_local_release_meta_column(sql_con: sqlite3.Connection) -> None:
    col_names = {str(r[1]) for r in sql_con.execute("PRAGMA table_info(release_meta);").fetchall()}
    if col_names and "pages_deployed_hash" not in col_names:
        sql_con.execute(
            "ALTER TABLE release_meta ADD COLUMN pages_deployed_hash TEXT NOT NULL DEFAULT '';"
        )
    if col_names and "sync_in_progress" not in col_names:
        sql_con.execute(
            "ALTER TABLE release_meta ADD COLUMN sync_in_progress INTEGER NOT NULL DEFAULT 0;"
        )


def fetch_remote_d1_release_meta(client: "CloudflareD1Client") -> dict[str, Any] | None:
    """Read active release_meta from remote D1. Propagates API/network errors instead of masking outages."""
    rows = client.query_rows(
        "SELECT release_date, manifest_hash, pages_deployed_hash, sync_in_progress "
        "FROM release_meta WHERE id = 1;"
    )
    if not rows:
        return None
    row = rows[0]
    return {
        "release_date": str(row.get("release_date") or ""),
        "manifest_hash": str(row.get("manifest_hash") or ""),
        "pages_deployed_hash": str(row.get("pages_deployed_hash") or ""),
        "sync_in_progress": bool(int(row.get("sync_in_progress") or 0)),
    }


def fetch_local_d1_release_meta(explicit_path: Path | None = None) -> dict[str, Any] | None:
    """Read active release_date, manifest_hash, pages_deployed_hash, and sync_in_progress from local D1."""
    try:
        sqlite_path = find_local_wrangler_d1_sqlite(explicit_path)
    except FileNotFoundError:
        return None
    sql_con = sqlite3.connect(str(sqlite_path))
    try:
        _ensure_local_release_meta_column(sql_con)
        row = sql_con.execute(
            "SELECT release_date, manifest_hash, pages_deployed_hash, sync_in_progress "
            "FROM release_meta WHERE id = 1;"
        ).fetchone()
        if row:
            return {
                "release_date": str(row[0] or ""),
                "manifest_hash": str(row[1] or ""),
                "pages_deployed_hash": str(row[2] or ""),
                "sync_in_progress": bool(int(row[3] or 0)),
            }
    except sqlite3.Error:
        return None
    finally:
        sql_con.close()
    return None


def mark_pages_deployed_in_d1(manifest: ReleaseManifest, config: IngestConfig) -> None:
    """Record completed Cloudflare Pages deployment in release_meta.pages_deployed_hash."""
    stmt = (
        f"UPDATE release_meta SET pages_deployed_hash = {_sql_literal(manifest.manifest_hash)} "
        "WHERE id = 1;"
    )
    if config.local_d1:
        sqlite_path = find_local_wrangler_d1_sqlite(config.local_d1_sqlite_path)
        sql_con = sqlite3.connect(str(sqlite_path))
        try:
            _ensure_local_release_meta_column(sql_con)
            with sql_con:
                sql_con.execute(stmt)
        finally:
            sql_con.close()
    else:
        client = CloudflareD1Client(
            account_id=config.cloudflare_account_id,
            api_token=config.cloudflare_api_token,
            database_id=config.cloudflare_d1_database_id,
            requests_per_second=config.d1_requests_per_second,
        )
        try:
            client.execute_sql(stmt)
        finally:
            client.close()


class D1DailyLimitReached(RuntimeError):
    """D1 refused (or would exceed) the day's row-write allowance; resume after 00:00 UTC.

    Raised both for the client-side `D1_ROWS_WRITTEN_BUDGET` and for Cloudflare's own Workers Free
    "exceeded D1's free tier daily row write/read limit" errors, which no retry can fix today.
    """


def _is_daily_limit_error(text: str) -> bool:
    low = text.lower()
    return "daily row" in low and "limit" in low


class CloudflareD1Client:
    """Rate-limited Cloudflare D1 HTTP API client respecting Cloudflare's 4 req/s cap and Retry-After."""

    def __init__(
        self,
        account_id: str,
        api_token: str,
        database_id: str,
        requests_per_second: float = 3.5,
        max_retries: int = 10,
        rows_written_budget: int = 0,
    ) -> None:
        if not (account_id and api_token and database_id):
            raise ValueError(
                "CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN, and resolved D1 database_id "
                "must be set when syncing to remote Cloudflare D1."
            )
        self.url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/d1/database/{database_id}/query"
        self.headers = {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        }
        self.min_interval = 1.0 / max(requests_per_second, 0.25)
        self.max_retries = max_retries
        self._last_req = 0.0
        self._client = httpx.Client(timeout=60.0)
        # Sum of meta.rows_written that D1 reported (index entries included); 0 budget = unlimited.
        self.rows_written = 0
        self.rows_written_budget = max(0, int(rows_written_budget))

    def close(self) -> None:
        self._client.close()

    def _parse_retry_after(self, resp: httpx.Response) -> float | None:
        raw = resp.headers.get("Retry-After")
        if not raw:
            return None
        try:
            return max(0.5, min(300.0, float(raw.strip())))
        except ValueError:
            return None

    def execute_sql(self, sql: str) -> dict[str, Any]:
        if self.rows_written_budget and self.rows_written >= self.rows_written_budget:
            raise D1DailyLimitReached(
                f"D1_ROWS_WRITTEN_BUDGET reached ({self.rows_written} >= {self.rows_written_budget} rows written)"
            )
        elapsed = time.monotonic() - self._last_req
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)

        for attempt in range(self.max_retries + 1):
            self._last_req = time.monotonic()
            try:
                resp = self._client.post(self.url, headers=self.headers, json={"sql": sql})
                if resp.status_code >= 400 and _is_daily_limit_error(resp.text):
                    raise D1DailyLimitReached(f"Cloudflare D1 HTTP {resp.status_code}: {resp.text[:500]}")
                if resp.status_code == 429 or resp.status_code >= 500:
                    retry_after = self._parse_retry_after(resp)
                    if attempt >= self.max_retries:
                        resp.raise_for_status()
                    backoff = (
                        retry_after
                        if retry_after is not None
                        else min(90.0, (2.0**attempt) * 1.0) + random.uniform(0.0, 0.5)
                    )
                    logger.warning(
                        "Transient Cloudflare D1 HTTP %d (attempt %d/%d); retrying in %.2fs",
                        resp.status_code,
                        attempt + 1,
                        self.max_retries,
                        backoff,
                    )
                    time.sleep(backoff)
                    continue

                # Permanent 4xx errors fail immediately without futile retries; surface
                # Cloudflare's error body (code + message) and the offending SQL head.
                if resp.status_code >= 400:
                    raise httpx.HTTPStatusError(
                        f"Cloudflare D1 HTTP {resp.status_code}: {resp.text[:2000]} "
                        f"| SQL: {sql[:300]!r}",
                        request=resp.request,
                        response=resp,
                    )
                body = resp.json()
                if not body.get("success", False):
                    if _is_daily_limit_error(str(body.get("errors"))):
                        raise D1DailyLimitReached(f"Cloudflare D1 API error: {body.get('errors')}")
                    raise RuntimeError(f"Cloudflare D1 API error: {body.get('errors')}")
                for idx, item in enumerate(body.get("result") or []):
                    if isinstance(item, dict):
                        self.rows_written += int((item.get("meta") or {}).get("rows_written") or 0)
                    if isinstance(item, dict) and item.get("success") is False:
                        if _is_daily_limit_error(str(item.get("error") or item)):
                            raise D1DailyLimitReached(f"Cloudflare D1 statement {idx}: {item.get('error') or item}")
                        raise RuntimeError(
                            f"Cloudflare D1 statement {idx} failed: {item.get('error') or item}"
                        )
                return body
            except httpx.TransportError as exc:
                if attempt >= self.max_retries:
                    raise
                backoff = min(90.0, (2.0**attempt) * 1.0) + random.uniform(0.0, 0.5)
                logger.warning(
                    "D1 transport error (attempt %d/%d): %s; retrying in %.2fs",
                    attempt + 1,
                    self.max_retries,
                    exc,
                    backoff,
                )
                time.sleep(backoff)
        raise RuntimeError("Unreachable retry exhaustion")

    def query_rows(self, sql: str) -> list[dict[str, Any]]:
        body = self.execute_sql(sql)
        return list((body.get("result") or [{}])[0].get("results") or [])


class _BatchExecutor:
    """Executes SQL statements in byte-bounded chunks on remote D1 or directly in a local SQLite txn."""

    def __init__(
        self,
        local_con: sqlite3.Connection | None,
        remote_client: CloudflareD1Client | None,
        max_chunk_bytes: int = 60_000,
        max_chunk_stmts: int = 20,
    ) -> None:
        self.local_con = local_con
        self.remote_client = remote_client
        self.max_chunk_bytes = max_chunk_bytes
        self.max_chunk_stmts = max_chunk_stmts
        self._buf: list[str] = []
        self._buf_bytes = 0
        self.statements_executed = 0
        self.api_calls = 0

    def add(self, stmt: str) -> None:
        self.statements_executed += 1
        if self.local_con is not None:
            self.local_con.execute(stmt)
            return
        stmt_bytes = len(stmt.encode("utf-8")) + 1
        if self._buf and (
            self._buf_bytes + stmt_bytes > self.max_chunk_bytes
            or len(self._buf) >= self.max_chunk_stmts
        ):
            self.flush()
        self._buf.append(stmt)
        self._buf_bytes += stmt_bytes

    def execute_atomic_group(self, stmts: list[str]) -> None:
        """Execute a small group of statements (e.g., FTS5 DELETE + INSERT) together in one request."""
        self.statements_executed += len(stmts)
        if self.local_con is not None:
            for s in stmts:
                self.local_con.execute(s)
            return
        self.flush()
        assert self.remote_client is not None
        self.remote_client.execute_sql("\n".join(stmts))
        self.api_calls += 1

    def flush(self) -> None:
        if not self._buf:
            return
        assert self.remote_client is not None
        self.remote_client.execute_sql("\n".join(self._buf))
        self.api_calls += 1
        self._buf = []
        self._buf_bytes = 0


def find_local_wrangler_d1_sqlite(explicit_path: Path | None = None) -> Path:
    """Locate Wrangler's local D1 SQLite database under .wrangler/state/v3/d1/."""
    if explicit_path:
        return explicit_path
    d1_dir = REPO_ROOT / ".wrangler" / "state" / "v3" / "d1" / "miniflare-D1DatabaseObject"
    candidates = sorted(d1_dir.glob("*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        raise FileNotFoundError(
            f"No local Wrangler D1 SQLite database found in {d1_dir}. "
            "Run `npm run db:migrate:local` first to initialize local D1."
        )
    return candidates[0]


def _diff_delete_cursor(
    con: duckdb.DuckDBPyConnection,
    spec: TableSpec,
    new_dir: Path,
    prev_dir: Path | None,
    reconcile_table: str | None = None,
) -> duckdb.DuckDBPyConnection | None:
    new_file = new_dir / f"{spec.name}.parquet"
    if not new_file.exists():
        return None
    pk_sql = ", ".join(spec.pk_columns)
    prev_file = (prev_dir / f"{spec.name}.parquet") if prev_dir else None

    if prev_file and prev_file.exists():
        return con.execute(
            f"""
            SELECT {pk_sql} FROM read_parquet('{prev_file.as_posix()}')
            EXCEPT
            SELECT {pk_sql} FROM read_parquet('{new_file.as_posix()}')
            """
        )
    if reconcile_table:
        return con.execute(
            f"""
            SELECT {pk_sql} FROM {reconcile_table}
            EXCEPT
            SELECT {pk_sql} FROM read_parquet('{new_file.as_posix()}')
            """
        )
    return None


def _diff_upsert_cursor(
    con: duckdb.DuckDBPyConnection,
    spec: TableSpec,
    new_dir: Path,
    prev_dir: Path | None,
) -> duckdb.DuckDBPyConnection | None:
    new_file = new_dir / f"{spec.name}.parquet"
    if not new_file.exists():
        return None
    cols_sql = ", ".join(spec.columns)
    prev_file = (prev_dir / f"{spec.name}.parquet") if prev_dir else None
    if prev_file and prev_file.exists():
        return con.execute(
            f"""
            SELECT {cols_sql} FROM read_parquet('{new_file.as_posix()}')
            EXCEPT
            SELECT {cols_sql} FROM read_parquet('{prev_file.as_posix()}')
            """
        )
    return con.execute(f"SELECT {cols_sql} FROM read_parquet('{new_file.as_posix()}')")


def apply_diff_to_d1(
    new_snapshot_dir: Path,
    prev_snapshot_dir: Path | None,
    manifest: ReleaseManifest,
    config: IngestConfig,
) -> dict[str, Any]:
    """Stream Parquet diffs table-by-table from DuckDB directly into byte-bounded D1 batches.

    Memory stays strictly O(batch_size) regardless of national table size.
    """
    local_con: sqlite3.Connection | None = None
    remote_client: CloudflareD1Client | None = None
    duck_con = duckdb.connect(":memory:")
    duck_tmp = config.work_dir / "duckdb_diff_tmp"
    duck_tmp.mkdir(parents=True, exist_ok=True)
    duck_con.execute(f"SET memory_limit = '{config.duckdb_memory_limit}';")
    duck_con.execute("SET preserve_insertion_order = false;")
    duck_con.execute(f"SET temp_directory = '{duck_tmp.as_posix()}';")

    batch_size = max(1, config.d1_batch_size)
    max_stmt_bytes = max(8_000, min(config.d1_max_statement_bytes, D1_HARD_STATEMENT_CAP_BYTES))
    reconciled_from_d1 = False

    table_stats: dict[str, dict[str, int]] = {
        spec.name: {"upserts": 0, "deletes": 0} for spec in TABLE_SPECS
    }
    fts_stats = {"upserts": 0, "deletes": 0}
    rtree_stats = {"upserts": 0}

    try:
        if config.local_d1:
            sqlite_path = find_local_wrangler_d1_sqlite(config.local_d1_sqlite_path)
            local_con = sqlite3.connect(str(sqlite_path))
            local_con.row_factory = sqlite3.Row
            _ensure_local_release_meta_column(local_con)
            local_con.execute("PRAGMA foreign_keys = ON;")

            def query_fn(sql: str) -> list[dict[str, Any]]:
                assert local_con is not None
                return [dict(r) for r in local_con.execute(sql).fetchall()]
        else:
            remote_client = CloudflareD1Client(
                account_id=config.cloudflare_account_id,
                api_token=config.cloudflare_api_token,
                database_id=config.cloudflare_d1_database_id,
                requests_per_second=config.d1_requests_per_second,
                rows_written_budget=config.d1_rows_written_budget,
            )
            query_fn = remote_client.query_rows

        executor = _BatchExecutor(local_con=local_con, remote_client=remote_client)

        def _run_all_phases() -> None:
            nonlocal reconciled_from_d1

            # Mark remote D1 sync_in_progress=1 BEFORE any mutation (using release_date='unseeded' on fresh DB)
            if remote_client is not None:
                remote_client.execute_sql(
                    "INSERT INTO release_meta (id, release_date, manifest_hash, updated_at, pages_deployed_hash, sync_in_progress) "
                    "VALUES (1, 'unseeded', '', '', '', 1) "
                    "ON CONFLICT (id) DO UPDATE SET sync_in_progress = 1;"
                )
                executor.api_calls += 1

            loc_spec = next(s for s in TABLE_SPECS if s.name == "locations")
            new_loc_parquet = new_snapshot_dir / "locations.parquet"

            # Phase 1: Delete stale virtual-table rows (locations_rtree & name_fts) BEFORE deleting locations
            if prev_snapshot_dir is None:
                # Full rows (not just PKs): phases 4/5 skip virtual-table rows D1 already holds verbatim.
                rtree_existing = _populate_duckdb_rows(
                    duck_con, "_d1_rtree_rows", query_fn, "locations_rtree", "id", _RTREE_ROW_COLUMNS
                )
                if rtree_existing > 0:
                    reconciled_from_d1 = True
                    cur = duck_con.execute(
                        f"SELECT id FROM _d1_rtree_rows EXCEPT SELECT id FROM read_parquet('{new_loc_parquet.as_posix()}')"
                    )
                    for stmt, _cnt in _iter_byte_bounded_deletes(
                        "locations_rtree", ("id",), _iter_cursor_rows(cur), batch_size, max_stmt_bytes
                    ):
                        executor.add(stmt)

                fts_existing = _populate_duckdb_rows(
                    duck_con, "_d1_fts_rows", query_fn, "name_fts", "rowid", _FTS_ROW_COLUMNS, page_size=500
                )
                if fts_existing > 0:
                    reconciled_from_d1 = True
                    cur = duck_con.execute(
                        f"SELECT location_id FROM _d1_fts_rows EXCEPT SELECT id FROM read_parquet('{new_loc_parquet.as_posix()}')"
                    )
                    for stmt, cnt in _iter_byte_bounded_deletes(
                        "name_fts", ("rowid",), _iter_cursor_rows(cur), batch_size, max_stmt_bytes
                    ):
                        executor.add(stmt)
                        fts_stats["deletes"] += cnt
            else:
                cur = _diff_delete_cursor(duck_con, loc_spec, new_snapshot_dir, prev_snapshot_dir)
                if cur is not None:
                    for stmt, _cnt in _iter_byte_bounded_deletes(
                        "locations_rtree", ("id",), _iter_cursor_rows(cur), batch_size, max_stmt_bytes
                    ):
                        executor.add(stmt)
                cur = _diff_delete_cursor(duck_con, FTS_SPEC, new_snapshot_dir, prev_snapshot_dir)
                if cur is not None:
                    for stmt, cnt in _iter_byte_bounded_deletes(
                        "name_fts", ("rowid",), _iter_cursor_rows(cur), batch_size, max_stmt_bytes
                    ):
                        executor.add(stmt)
                        fts_stats["deletes"] += cnt

            # Phase 2: Relational deletes in reverse FK order (child -> parent), streaming one table at a time
            for spec in reversed(TABLE_SPECS):
                reconcile_tbl: str | None = None
                if prev_snapshot_dir is None:
                    tmp_tbl = f"_d1_pks_{spec.name}"
                    existing_cnt = _populate_duckdb_existing_pks(
                        duck_con, tmp_tbl, query_fn, spec.name, spec.pk_columns, spec.pk_types
                    )
                    if existing_cnt > 0:
                        reconciled_from_d1 = True
                        reconcile_tbl = tmp_tbl
                cur = _diff_delete_cursor(duck_con, spec, new_snapshot_dir, prev_snapshot_dir, reconcile_tbl)
                if cur is not None:
                    for stmt, cnt in _iter_byte_bounded_deletes(
                        spec.name, spec.pk_columns, _iter_cursor_rows(cur), batch_size, max_stmt_bytes
                    ):
                        executor.add(stmt)
                        table_stats[spec.name]["deletes"] += cnt
                if reconcile_tbl:
                    duck_con.execute(f"DROP TABLE IF EXISTS {reconcile_tbl};")

            # Phase 3: Relational in-place upserts in FK order (parent -> child) using ON CONFLICT DO UPDATE
            for spec in TABLE_SPECS:
                cur = _diff_upsert_cursor(duck_con, spec, new_snapshot_dir, prev_snapshot_dir)
                if cur is not None:
                    for stmt, cnt in _iter_byte_bounded_upserts(
                        spec, _iter_cursor_rows(cur), batch_size, max_stmt_bytes
                    ):
                        executor.add(stmt)
                        table_stats[spec.name]["upserts"] += cnt

            # Phase 4: R*Tree upserts for new/updated locations
            if prev_snapshot_dir is None and new_loc_parquet.exists():
                # Reconcile/resume: skip a row only when D1's stored box still contains the exact point.
                # SQLite's R*Tree rounds float32 bounds outward, so an unmoved point always passes; any
                # move outside the stored box (however small) is rewritten. The width cap rejects boxes
                # that are not a single point's float32 rounding.
                loc_cols = ", ".join(f"l.{c}" for c in loc_spec.columns)
                loc_upsert_cur = duck_con.execute(
                    f"""
                    SELECT {loc_cols} FROM read_parquet('{new_loc_parquet.as_posix()}') l
                    WHERE NOT EXISTS (
                        SELECT 1 FROM _d1_rtree_rows r
                        WHERE r.id = l.id
                          AND r.min_lat <= l.lat AND l.lat <= r.max_lat
                          AND r.min_lon <= l.lon AND l.lon <= r.max_lon
                          AND r.max_lat - r.min_lat < 1e-4 AND r.max_lon - r.min_lon < 1e-4
                    )
                    """
                )
            else:
                loc_upsert_cur = _diff_upsert_cursor(duck_con, loc_spec, new_snapshot_dir, prev_snapshot_dir)
            if loc_upsert_cur is not None:
                for stmt, cnt in _iter_byte_bounded_rtree_upserts(
                    _iter_cursor_rows(loc_upsert_cur), batch_size, max_stmt_bytes
                ):
                    executor.add(stmt)
                    rtree_stats["upserts"] += cnt

            # Phase 5: Atomic FTS5 upserts (DELETE + INSERT paired per batch for retry idempotency)
            new_fts_parquet = new_snapshot_dir / f"{FTS_SPEC.name}.parquet"
            if prev_snapshot_dir is None and new_fts_parquet.exists():
                fts_cols = ", ".join(FTS_SPEC.columns)
                fts_upsert_cur = duck_con.execute(
                    f"""
                    SELECT {fts_cols} FROM read_parquet('{new_fts_parquet.as_posix()}')
                    EXCEPT
                    SELECT {fts_cols} FROM _d1_fts_rows
                    """
                )
            else:
                fts_upsert_cur = _diff_upsert_cursor(duck_con, FTS_SPEC, new_snapshot_dir, prev_snapshot_dir)
            if fts_upsert_cur is not None:
                for stmt_group, cnt in _iter_atomic_fts_upsert_batches(
                    _iter_cursor_rows(fts_upsert_cur), batch_size, max_stmt_bytes
                ):
                    executor.execute_atomic_group(stmt_group)
                    fts_stats["upserts"] += cnt

            duck_con.execute("DROP TABLE IF EXISTS _d1_rtree_rows;")
            duck_con.execute("DROP TABLE IF EXISTS _d1_fts_rows;")

            # Phase 6: Update release_meta LAST (clears sync_in_progress=0; pages_deployed_hash stays '')
            updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            executor.add(
                "INSERT INTO release_meta (id, release_date, manifest_hash, updated_at, pages_deployed_hash, sync_in_progress) "
                f"VALUES (1, {_sql_literal(manifest.release_date)}, {_sql_literal(manifest.manifest_hash)}, "
                f"{_sql_literal(updated_at)}, '', 0) "
                "ON CONFLICT (id) DO UPDATE SET "
                "release_date=excluded.release_date, manifest_hash=excluded.manifest_hash, "
                "updated_at=excluded.updated_at, pages_deployed_hash='', sync_in_progress=0;"
            )
            executor.flush()

        if local_con is not None:
            with local_con:
                _run_all_phases()
        else:
            try:
                _run_all_phases()
            except D1DailyLimitReached:
                logger.warning(
                    "D1 sync paused at the daily write allowance after %d rows written "
                    "(statements queued per table: %s); sync_in_progress stays 1 so the next run resumes.",
                    remote_client.rows_written if remote_client is not None else 0,
                    table_stats,
                )
                raise

        summary: dict[str, Any] = {
            "tables": table_stats,
            "name_fts": fts_stats,
            "locations_rtree": rtree_stats,
            "reconciled_from_d1": reconciled_from_d1,
            "statements_total": executor.statements_executed,
            "rows_written": remote_client.rows_written if remote_client is not None else None,
            "target": "local_sqlite" if config.local_d1 else "cloudflare_d1_api",
        }
        if config.local_d1:
            summary["sqlite_path"] = str(find_local_wrangler_d1_sqlite(config.local_d1_sqlite_path))
        else:
            summary["api_calls"] = executor.api_calls

        logger.info("D1 sync complete: %s", summary)
        return summary
    finally:
        duck_con.close()
        if local_con is not None:
            local_con.close()
        if remote_client is not None:
            remote_client.close()
