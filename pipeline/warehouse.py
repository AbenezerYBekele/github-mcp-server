"""DuckDB storage: the raw and ops tables, idempotent loads, and read-only queries."""

import json
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb

# Anchored to the project, not the working directory: MCP clients start the
# server from an arbitrary directory.
DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "warehouse.duckdb"

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS ops;

-- Latest version of each issue / pull request, as returned by the API.
CREATE TABLE IF NOT EXISTS raw.issues (
    issue_id   BIGINT PRIMARY KEY,
    repo_id    BIGINT NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    payload    JSON NOT NULL,
    run_id     VARCHAR NOT NULL
);

-- One row per repo per day, so stars and forks build up a history.
CREATE TABLE IF NOT EXISTS raw.repo_snapshots (
    repo_id       BIGINT,
    snapshot_date DATE,
    payload       JSON NOT NULL,
    run_id        VARCHAR NOT NULL,
    PRIMARY KEY (repo_id, snapshot_date)
);

CREATE TABLE IF NOT EXISTS ops.watermarks (
    repo_id    BIGINT PRIMARY KEY,
    updated_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS ops.extract_runs (
    run_id       VARCHAR,
    repo         VARCHAR,
    status       VARCHAR NOT NULL,
    started_at   TIMESTAMP NOT NULL,
    finished_at  TIMESTAMP NOT NULL,
    pages        INTEGER NOT NULL,
    rows_fetched INTEGER NOT NULL,
    error        VARCHAR,
    PRIMARY KEY (run_id, repo)
);
"""


class WarehouseError(Exception):
    """A warehouse failure with a message safe to show to the model/user."""


def default_path() -> Path:
    return Path(os.environ.get("WAREHOUSE_PATH") or DEFAULT_PATH)


def connect(path: Path) -> duckdb.DuckDBPyConnection:
    """Open the warehouse for writing, creating it if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        con = duckdb.connect(str(path))
    except duckdb.IOException as e:
        raise WarehouseError(f"Cannot open {path}; is another pipeline run using it? ({e})") from e
    con.execute(SCHEMA)
    return con


def query(sql: str, params: list[Any]) -> list[dict]:
    """Run a read-only query and return JSON-friendly rows.

    Connects per call: DuckDB allows a single writer process, so a connection
    held open by the server would block every pipeline run.
    """
    path = default_path()
    if not path.exists():
        raise WarehouseError("The warehouse is empty; load a repo first with: python -m pipeline owner/repo")
    try:
        with duckdb.connect(str(path), read_only=True) as con:
            cur = con.execute(sql, params)
            columns = [c[0] for c in cur.description]
            rows = cur.fetchall()
    except duckdb.IOException as e:
        raise WarehouseError("The warehouse is busy (a pipeline run is in progress); try again shortly") from e
    except duckdb.CatalogException as e:
        raise WarehouseError("The warehouse has no published data yet; run the pipeline first") from e
    return [
        {c: v.isoformat() if isinstance(v, date | datetime) else v for c, v in zip(columns, row, strict=True)}
        for row in rows
    ]


def get_watermark(con: duckdb.DuckDBPyConnection, repo_id: int) -> datetime | None:
    row = con.execute("SELECT updated_at FROM ops.watermarks WHERE repo_id = ?", [repo_id]).fetchone()
    return row[0] if row else None


def load_repo_snapshot(con: duckdb.DuckDBPyConnection, repo: dict, day: date, run_id: str) -> None:
    con.execute(
        "INSERT OR REPLACE INTO raw.repo_snapshots VALUES (?, ?, ?, ?)",
        [repo["id"], day, json.dumps(repo), run_id],
    )


def load_issue_page(con: duckdb.DuckDBPyConnection, repo_id: int, items: list[dict], run_id: str) -> None:
    """Upsert one page and advance the watermark in the same transaction.

    Either both happen or neither does, so an interrupted run resumes from the
    last committed page with no gap, and reloading a page changes nothing.
    """
    # Issue bodies are large free text that no model uses, so they aren't stored.
    slim = [{k: v for k, v in item.items() if k != "body"} for item in items]
    con.begin()
    try:
        con.execute(
            """
            INSERT INTO raw.issues
            SELECT
                (payload->>'$.id')::BIGINT,
                ?,
                (payload->>'$.updated_at')::TIMESTAMP,
                payload,
                ?
            FROM (SELECT unnest(from_json(?::JSON, '["JSON"]')) AS payload)
            ON CONFLICT (issue_id) DO UPDATE SET
                repo_id = excluded.repo_id,
                updated_at = excluded.updated_at,
                payload = excluded.payload,
                run_id = excluded.run_id
            WHERE excluded.updated_at >= issues.updated_at
            """,
            [repo_id, run_id, json.dumps(slim)],
        )
        con.execute(
            """
            INSERT INTO ops.watermarks
            SELECT repo_id, max(updated_at) FROM raw.issues WHERE repo_id = ? GROUP BY repo_id
            ON CONFLICT (repo_id) DO UPDATE SET updated_at = excluded.updated_at
            """,
            [repo_id],
        )
        con.commit()
    except Exception:
        con.rollback()
        raise


def record_run(con: duckdb.DuckDBPyConnection, *values: Any) -> None:
    con.execute("INSERT INTO ops.extract_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)", list(values))
