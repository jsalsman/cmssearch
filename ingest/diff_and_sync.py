"""Parquet snapshot diffing in DuckDB + batched, rate-limited Cloudflare D1 sync (HTTP API & local SQLite)."""

from __future__ import annotations

import logging
import random
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import duckdb
import httpx
import pyarrow as pa

from ingest.config import IngestConfig, REPO_ROOT
from ingest.manifest import ReleaseManifest

logger = logging.getLogger(__name__)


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


@dataclass
class TableDiff:
    upserts: list[tuple[Any, ...]]
    deletes: list[tuple[Any, ...]]


def _sql_literal(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, (int, float)):
        return str(val)
    escaped = str(val).replace("'", "''")
    return f"'{escaped}'"


def _fetch_existing_pks_from_d1(
    query_fn: Callable[[str], list[dict[str, Any]]],
    spec: TableSpec,
    page_size: int = 5000,
) -> list[tuple[Any, ...]]:
    """Page all existing primary keys from D1 using keyset pagination for snapshot-less reconciliation."""
    pks: list[tuple[Any, ...]] = []
    pk_cols = spec.pk_columns
    pk_sql = ", ".join(pk_cols)
    last_key: tuple[Any, ...] | None = None

    while True:
        if last_key is None:
            sql = f"SELECT {pk_sql} FROM {spec.name} ORDER BY {pk_sql} LIMIT {page_size};"
        elif len(pk_cols) == 1:
            sql = (
                f"SELECT {pk_sql} FROM {spec.name} "
                f"WHERE {pk_cols[0]} > {_sql_literal(last_key[0])} "
                f"ORDER BY {pk_sql} LIMIT {page_size};"
            )
        else:
            sql = (
                f"SELECT {pk_sql} FROM {spec.name} "
                f"WHERE ({pk_cols[0]} > {_sql_literal(last_key[0])} "
                f"OR ({pk_cols[0]} = {_sql_literal(last_key[0])} AND {pk_cols[1]} > {_sql_literal(last_key[1])})) "
                f"ORDER BY {pk_sql} LIMIT {page_size};"
            )

        rows = query_fn(sql)
        if not rows:
            break
        for row in rows:
            key = tuple(
                int(row[col]) if pk_t == "int" else str(row[col])
                for col, pk_t in zip(pk_cols, spec.pk_types, strict=True)
            )
            pks.append(key)
        last_key = pks[-1]
        if len(rows) < page_size:
            break
    return pks


def compute_table_diff(
    con: duckdb.DuckDBPyConnection,
    spec: TableSpec,
    new_dir: Path,
    prev_dir: Path | None,
    existing_d1_pks: list[tuple[Any, ...]] | None = None,
) -> TableDiff:
    """Compute exact inserted+updated rows and deleted primary keys by diffing Parquet snapshots in DuckDB.

    When prev_dir is None (e.g., Cloud Run without persistent GCS) and existing_d1_pks is provided,
    computes authoritative deletes by comparing D1's existing primary keys against the new snapshot.
    """
    new_file = new_dir / f"{spec.name}.parquet"
    if not new_file.exists():
        return TableDiff(upserts=[], deletes=[])

    cols_sql = ", ".join(spec.columns)
    pk_sql = ", ".join(spec.pk_columns)
    prev_file = (prev_dir / f"{spec.name}.parquet") if prev_dir else None

    if not prev_file or not prev_file.exists():
        upserts = con.execute(
            f"SELECT {cols_sql} FROM read_parquet('{new_file.as_posix()}')"
        ).fetchall()
        deletes: list[tuple[Any, ...]] = []
        if existing_d1_pks:
            arrow_cols = {
                col: pa.array(
                    [r[idx] for r in existing_d1_pks],
                    type=pa.int64() if pk_t == "int" else pa.string(),
                )
                for idx, (col, pk_t) in enumerate(zip(spec.pk_columns, spec.pk_types, strict=True))
            }
            con.register("_existing_d1_pks", pa.table(arrow_cols))
            try:
                deletes = con.execute(
                    f"""
                    SELECT {pk_sql} FROM _existing_d1_pks
                    EXCEPT
                    SELECT {pk_sql} FROM read_parquet('{new_file.as_posix()}')
                    """
                ).fetchall()
            finally:
                con.unregister("_existing_d1_pks")
        return TableDiff(upserts=upserts, deletes=deletes)

    # Inserted or updated rows: rows present in new snapshot that differ from previous snapshot
    upserts = con.execute(
        f"""
        SELECT {cols_sql} FROM read_parquet('{new_file.as_posix()}')
        EXCEPT
        SELECT {cols_sql} FROM read_parquet('{prev_file.as_posix()}')
        """
    ).fetchall()

    # Deleted rows: primary keys present in previous snapshot that no longer exist in new snapshot
    deletes = con.execute(
        f"""
        SELECT {pk_sql} FROM read_parquet('{prev_file.as_posix()}')
        EXCEPT
        SELECT {pk_sql} FROM read_parquet('{new_file.as_posix()}')
        """
    ).fetchall()

    return TableDiff(upserts=upserts, deletes=deletes)


def _build_upsert_statements(spec: TableSpec, rows: list[tuple[Any, ...]], batch_size: int) -> list[str]:
    """Generate in-place UPSERT statements using ON CONFLICT DO UPDATE / DO NOTHING.

    Avoids INSERT OR REPLACE, which deletes parent rows and cascades FK deletes/nullification.
    """
    if not rows:
        return []
    cols_sql = ", ".join(spec.columns)
    pk_sql = ", ".join(spec.pk_columns)
    non_pk_cols = [c for c in spec.columns if c not in spec.pk_columns]
    if non_pk_cols:
        update_set = ", ".join(f"{col}=excluded.{col}" for col in non_pk_cols)
        conflict_clause = f"ON CONFLICT ({pk_sql}) DO UPDATE SET {update_set}"
    else:
        conflict_clause = f"ON CONFLICT ({pk_sql}) DO NOTHING"

    stmts: list[str] = []
    for start in range(0, len(rows), batch_size):
        chunk = rows[start : start + batch_size]
        values_sql = ", ".join(
            "(" + ", ".join(_sql_literal(v) for v in row) + ")" for row in chunk
        )
        stmts.append(f"INSERT INTO {spec.name} ({cols_sql}) VALUES {values_sql} {conflict_clause};")
    return stmts


def _build_delete_statements(spec: TableSpec, pk_rows: list[tuple[Any, ...]], batch_size: int) -> list[str]:
    if not pk_rows:
        return []
    stmts: list[str] = []
    if len(spec.pk_columns) == 1:
        pk_col = spec.pk_columns[0]
        for start in range(0, len(pk_rows), batch_size):
            chunk = pk_rows[start : start + batch_size]
            in_list = ", ".join(_sql_literal(r[0]) for r in chunk)
            stmts.append(f"DELETE FROM {spec.name} WHERE {pk_col} IN ({in_list});")
    else:
        for start in range(0, len(pk_rows), batch_size):
            chunk = pk_rows[start : start + batch_size]
            conds = []
            for row in chunk:
                parts = [f"{col} = {_sql_literal(val)}" for col, val in zip(spec.pk_columns, row, strict=True)]
                conds.append("(" + " AND ".join(parts) + ")")
            stmts.append(f"DELETE FROM {spec.name} WHERE " + " OR ".join(conds) + ";")
    return stmts


def _build_rtree_statements(loc_diff: TableDiff, batch_size: int) -> tuple[list[str], list[str]]:
    del_stmts: list[str] = []
    if loc_diff.deletes:
        for start in range(0, len(loc_diff.deletes), batch_size):
            chunk = loc_diff.deletes[start : start + batch_size]
            in_list = ", ".join(_sql_literal(r[0]) for r in chunk)
            del_stmts.append(f"DELETE FROM locations_rtree WHERE id IN ({in_list});")

    upsert_stmts: list[str] = []
    if loc_diff.upserts:
        # locations columns: id=0, lat=8, lon=9
        for start in range(0, len(loc_diff.upserts), batch_size):
            chunk = loc_diff.upserts[start : start + batch_size]
            values_sql = ", ".join(
                f"({int(r[0])}, {float(r[8])}, {float(r[8])}, {float(r[9])}, {float(r[9])})"
                for r in chunk
            )
            upsert_stmts.append(
                f"INSERT OR REPLACE INTO locations_rtree (id, min_lat, max_lat, min_lon, max_lon) "
                f"VALUES {values_sql};"
            )
    return del_stmts, upsert_stmts


def _build_fts_statements(fts_diff: TableDiff, batch_size: int) -> list[str]:
    stmts: list[str] = []
    # Delete removed AND updated rowids before re-inserting into FTS5
    ids_to_delete: list[int] = [int(r[0]) for r in fts_diff.deletes] + [int(r[0]) for r in fts_diff.upserts]
    unique_ids = sorted(set(ids_to_delete))
    for start in range(0, len(unique_ids), batch_size):
        chunk = unique_ids[start : start + batch_size]
        in_list = ", ".join(str(i) for i in chunk)
        stmts.append(f"DELETE FROM name_fts WHERE rowid IN ({in_list});")

    for start in range(0, len(fts_diff.upserts), batch_size):
        chunk = fts_diff.upserts[start : start + batch_size]
        values_sql = ", ".join(
            "("
            + ", ".join(
                [
                    str(int(r[0])),  # rowid
                    str(int(r[0])),  # location_id
                    _sql_literal(r[1]),  # org_name
                    _sql_literal(r[2]),  # location_name
                    _sql_literal(r[3]),  # practitioner_names
                    _sql_literal(r[4]),  # city
                    _sql_literal(r[5]),  # state
                    _sql_literal(r[6]),  # zip
                ]
            )
            + ")"
            for r in chunk
        )
        stmts.append(
            "INSERT INTO name_fts (rowid, location_id, org_name, location_name, practitioner_names, city, state, zip) "
            f"VALUES {values_sql};"
        )
    return stmts


def resolve_or_create_d1_database(
    account_id: str,
    api_token: str,
    database_name: str = "cmssearch",
    explicit_id: str = "",
) -> str:
    """Return explicit_id if set; otherwise look up or create the named Cloudflare D1 database."""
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
        resp = client.get(base, headers=headers, params={"name": database_name})
        resp.raise_for_status()
        body = resp.json()
        for item in body.get("result") or []:
            if str(item.get("name", "")).strip().lower() == database_name.lower():
                uuid = str(item.get("uuid") or item.get("id") or "").strip()
                if uuid:
                    logger.info("Auto-discovered Cloudflare D1 database '%s' (%s)", database_name, uuid)
                    return uuid

        logger.info("Cloudflare D1 database '%s' not found; creating it...", database_name)
        create_resp = client.post(base, headers=headers, json={"name": database_name})
        create_resp.raise_for_status()
        created = create_resp.json().get("result") or {}
        uuid = str(created.get("uuid") or created.get("id") or "").strip()
        if not uuid:
            raise RuntimeError(f"Failed to create Cloudflare D1 database '{database_name}': {create_resp.text}")
        logger.info("Created Cloudflare D1 database '%s' (%s)", database_name, uuid)
        return uuid


def ensure_remote_d1_schema(client: "CloudflareD1Client", migration_path: Path | None = None) -> None:
    """Idempotently apply migrations/0001_init.sql to remote D1 and ensure release_meta has pages_deployed_hash."""
    mig = migration_path or (REPO_ROOT / "migrations" / "0001_init.sql")
    check = client.execute_sql(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='release_meta';"
    )
    rows = (check.get("result") or [{}])[0].get("results") or []
    if not rows:
        logger.info("Bootstrapping remote Cloudflare D1 schema from %s...", mig.name)
        raw_sql = mig.read_text(encoding="utf-8")
        stmts: list[str] = []
        buf: list[str] = []
        for line in raw_sql.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("--"):
                continue
            buf.append(line)
            if stripped.endswith(";"):
                stmt = "\n".join(buf).strip()
                buf = []
                if not stmt.upper().startswith("PRAGMA "):
                    stmts.append(stmt)
        for stmt in stmts:
            client.execute_sql(stmt)
        logger.info("Applied %d initial schema statements to remote Cloudflare D1.", len(stmts))
        return

    # Upgrade path for pre-existing databases lacking pages_deployed_hash / sync_in_progress
    cols_res = client.execute_sql("PRAGMA table_info(release_meta);")
    col_rows = (cols_res.get("result") or [{}])[0].get("results") or []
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
    """Read active release_date, manifest_hash, pages_deployed_hash, and sync_in_progress from remote D1."""
    try:
        res = client.execute_sql(
            "SELECT release_date, manifest_hash, pages_deployed_hash, sync_in_progress "
            "FROM release_meta WHERE id = 1;"
        )
        rows = (res.get("result") or [{}])[0].get("results") or []
        if rows:
            row = rows[0]
            return {
                "release_date": str(row.get("release_date") or ""),
                "manifest_hash": str(row.get("manifest_hash") or ""),
                "pages_deployed_hash": str(row.get("pages_deployed_hash") or ""),
                "sync_in_progress": bool(int(row.get("sync_in_progress") or 0)),
            }
    except Exception:
        return None
    return None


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


class CloudflareD1Client:
    """Rate-limited Cloudflare D1 HTTP API client with exponential backoff and retry."""

    def __init__(
        self,
        account_id: str,
        api_token: str,
        database_id: str,
        requests_per_second: float = 8.0,
        max_retries: int = 6,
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
        self.min_interval = 1.0 / max(requests_per_second, 0.5)
        self.max_retries = max_retries
        self._last_req = 0.0
        self._client = httpx.Client(timeout=60.0)

    def close(self) -> None:
        self._client.close()

    def execute_sql(self, sql: str) -> dict[str, Any]:
        elapsed = time.monotonic() - self._last_req
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)

        for attempt in range(self.max_retries + 1):
            self._last_req = time.monotonic()
            try:
                resp = self._client.post(self.url, headers=self.headers, json={"sql": sql})
                if resp.status_code == 429 or resp.status_code >= 500:
                    raise httpx.HTTPStatusError(
                        f"Transient Cloudflare D1 HTTP {resp.status_code}: {resp.text[:300]}",
                        request=resp.request,
                        response=resp,
                    )
                resp.raise_for_status()
                body = resp.json()
                if not body.get("success", False):
                    raise RuntimeError(f"Cloudflare D1 API error: {body.get('errors')}")
                return body
            except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                if attempt >= self.max_retries:
                    raise
                backoff = min(30.0, (2.0**attempt) * 0.5) + random.uniform(0.0, 0.4)
                logger.warning(
                    "D1 request failed (attempt %d/%d): %s; retrying in %.2fs",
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


def apply_diff_to_d1(
    new_snapshot_dir: Path,
    prev_snapshot_dir: Path | None,
    manifest: ReleaseManifest,
    config: IngestConfig,
) -> dict[str, Any]:
    """Diff snapshots in DuckDB (or reconcile directly against D1 PKs when no prior snapshot exists)
    and apply batched in-place upserts/deletes + release_meta to remote or local D1.
    """
    existing_pks_by_table: dict[str, list[tuple[Any, ...]]] = {}
    reconciled_from_d1 = False

    # Open target D1 connection/client up front so snapshot-less runs can reconcile existing PKs
    local_con: sqlite3.Connection | None = None
    remote_client: CloudflareD1Client | None = None

    try:
        if config.local_d1:
            sqlite_path = find_local_wrangler_d1_sqlite(config.local_d1_sqlite_path)
            local_con = sqlite3.connect(str(sqlite_path))
            local_con.row_factory = sqlite3.Row
            _ensure_local_release_meta_column(local_con)

            def query_fn(sql: str) -> list[dict[str, Any]]:
                assert local_con is not None
                return [dict(r) for r in local_con.execute(sql).fetchall()]
        else:
            remote_client = CloudflareD1Client(
                account_id=config.cloudflare_account_id,
                api_token=config.cloudflare_api_token,
                database_id=config.cloudflare_d1_database_id,
                requests_per_second=config.d1_requests_per_second,
            )
            query_fn = remote_client.query_rows

        if prev_snapshot_dir is None:
            # No prior Parquet snapshot (e.g., Cloud Run without GCS): reconcile against existing D1 PKs
            for spec in TABLE_SPECS:
                pks = _fetch_existing_pks_from_d1(query_fn, spec)
                if pks:
                    existing_pks_by_table[spec.name] = pks
                    reconciled_from_d1 = True
            if reconciled_from_d1:
                logger.info(
                    "No prior Parquet snapshot available; reconciling deletes directly against existing D1 primary keys."
                )

        con = duckdb.connect(":memory:")
        try:
            diffs: dict[str, TableDiff] = {}
            for spec in TABLE_SPECS:
                diffs[spec.name] = compute_table_diff(
                    con,
                    spec,
                    new_snapshot_dir,
                    prev_snapshot_dir,
                    existing_d1_pks=existing_pks_by_table.get(spec.name),
                )
            # For FTS5, stale location IDs match deleted locations when reconciling without a snapshot
            fts_existing_pks = existing_pks_by_table.get("locations")
            if fts_existing_pks is not None:
                fts_diff = compute_table_diff(
                    con,
                    FTS_SPEC,
                    new_snapshot_dir,
                    prev_snapshot_dir,
                    existing_d1_pks=fts_existing_pks,
                )
            else:
                fts_diff = compute_table_diff(con, FTS_SPEC, new_snapshot_dir, prev_snapshot_dir)
        finally:
            con.close()

        batch_size = max(1, config.d1_batch_size)
        statements: list[str] = []

        # 1. R*Tree deletes for removed locations
        rtree_dels, rtree_upserts = _build_rtree_statements(diffs["locations"], batch_size)
        statements.extend(rtree_dels)

        # 2. Relational deletes in reverse FK order (child -> parent)
        for spec in reversed(TABLE_SPECS):
            statements.extend(_build_delete_statements(spec, diffs[spec.name].deletes, batch_size))

        # 3. Relational in-place upserts in FK order (parent -> child) using ON CONFLICT DO UPDATE
        for spec in TABLE_SPECS:
            statements.extend(_build_upsert_statements(spec, diffs[spec.name].upserts, batch_size))

        # 4. R*Tree upserts for new/updated locations
        statements.extend(rtree_upserts)

        # 5. FTS5 index sync (delete-before-insert)
        statements.extend(_build_fts_statements(fts_diff, batch_size))

        # 6. Update release_meta LAST (clears sync_in_progress=0; pages_deployed_hash stays '' until Pages succeeds)
        updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        statements.append(
            "INSERT INTO release_meta (id, release_date, manifest_hash, updated_at, pages_deployed_hash, sync_in_progress) "
            f"VALUES (1, {_sql_literal(manifest.release_date)}, {_sql_literal(manifest.manifest_hash)}, "
            f"{_sql_literal(updated_at)}, '', 0) "
            "ON CONFLICT (id) DO UPDATE SET "
            "release_date=excluded.release_date, manifest_hash=excluded.manifest_hash, "
            "updated_at=excluded.updated_at, pages_deployed_hash='', sync_in_progress=0;"
        )

        summary: dict[str, Any] = {
            "tables": {
                name: {"upserts": len(d.upserts), "deletes": len(d.deletes)} for name, d in diffs.items()
            },
            "name_fts": {"upserts": len(fts_diff.upserts), "deletes": len(fts_diff.deletes)},
            "reconciled_from_d1": reconciled_from_d1,
            "statements_total": len(statements),
            "target": "local_sqlite" if config.local_d1 else "cloudflare_d1_api",
        }

        if config.local_d1:
            assert local_con is not None
            logger.info("Applying %d SQL statements to local D1 SQLite with foreign_keys=ON...", len(statements))
            local_con.execute("PRAGMA foreign_keys = ON;")
            with local_con:
                for stmt in statements:
                    local_con.execute(stmt)
            summary["sqlite_path"] = str(find_local_wrangler_d1_sqlite(config.local_d1_sqlite_path))
        else:
            assert remote_client is not None
            logger.info(
                "Applying %d batched SQL statements to Cloudflare D1 database %s...",
                len(statements),
                config.cloudflare_d1_database_id,
            )
            # Invalidate snapshot trust in D1 BEFORE applying any remote mutation batches so
            # an interrupted multi-request sync forces full reconciliation on the next run.
            remote_client.execute_sql(
                "INSERT INTO release_meta (id, release_date, manifest_hash, updated_at, pages_deployed_hash, sync_in_progress) "
                "VALUES (1, '', '', '', '', 1) "
                "ON CONFLICT (id) DO UPDATE SET sync_in_progress = 1;"
            )
            chunk_buf: list[str] = []
            chunk_bytes = 0
            api_calls = 1
            for stmt in statements:
                stmt_len = len(stmt.encode("utf-8"))
                if chunk_buf and (chunk_bytes + stmt_len > 60_000 or len(chunk_buf) >= 20):
                    remote_client.execute_sql("\n".join(chunk_buf))
                    api_calls += 1
                    chunk_buf = []
                    chunk_bytes = 0
                chunk_buf.append(stmt)
                chunk_bytes += stmt_len
            if chunk_buf:
                remote_client.execute_sql("\n".join(chunk_buf))
                api_calls += 1
            summary["api_calls"] = api_calls

        logger.info("D1 sync complete: %s", summary)
        return summary
    finally:
        if local_con is not None:
            local_con.close()
        if remote_client is not None:
            remote_client.close()
