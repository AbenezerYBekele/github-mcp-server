# GitHub Analytics Pipeline and MCP Server

[![CI](https://github.com/AbenezerYBekele/github-mcp-server/actions/workflows/ci.yml/badge.svg)](https://github.com/AbenezerYBekele/github-mcp-server/actions/workflows/ci.yml)

An incremental data pipeline that loads GitHub issues and pull requests into a DuckDB star schema, and a read-only [Model Context Protocol](https://modelcontextprotocol.io) (MCP) server that lets Claude answer questions from it. Built with Python, SQL, [DuckDB](https://duckdb.org), [FastMCP](https://github.com/modelcontextprotocol/python-sdk) and `httpx`.

```mermaid
flowchart LR
    API[GitHub REST API] -->|incremental extract| RAW[(raw<br/>JSON, upserted)]
    RAW --> STG[staging<br/>typed views]
    STG --> MARTS[marts<br/>star schema]
    MARTS --> DQ{quality<br/>checks}
    DQ -->|pass: commit| PUB[(published tables)]
    DQ -->|fail: roll back| MARTS
    PUB --> MCP[MCP server]
    API -->|live lookups| MCP
    MCP --> Claude
```

## Quick start

```bash
pip install -r requirements.txt
export GITHUB_TOKEN=your_token
python -m pipeline duckdb/dbt-duckdb          # first run: full backfill
python -m pipeline duckdb/dbt-duckdb          # later runs: only what changed
```

Pass several `owner/repo` arguments to load more than one. Use `python -m pipeline --transform-only` to rebuild the models from raw data without calling the API. The warehouse is a single file, `data/warehouse.duckdb`; set `WAREHOUSE_PATH` to move it.

## Data pipeline

| Layer | Tables | Grain |
| --- | --- | --- |
| `raw` | `issues` | latest version of each issue or PR, as JSON |
| | `repo_snapshots` | repo per day |
| `staging` | `stg_issues` (view) | issue or PR, typed columns |
| `marts` | `dim_repo`, `dim_user` | repo; author |
| | `fct_issues` | issue or PR |
| | `fct_repo_snapshots` | repo per day (stars, forks, open count) |
| | `mart_repo_weekly` | repo per week (opened, closed, merged, backlog, median days to close) |
| `ops` | `watermarks`, `extract_runs` | repo; repo per run (status, pages, rows, error) |

How it works:

- **Incremental.** Each repo has a high-watermark on `updated_at`, and later runs ask GitHub only for rows changed since then.
- **Keyset pagination.** Pages are requested by timestamp, not page number. An issue edited mid-extract moves to the end of the list and shifts the rest forward, so page numbers would silently skip rows.
- **Idempotent.** Loads are upserts keyed on issue ID, and an older version never overwrites a newer one. Rerunning gives the same tables.
- **Resumable.** Each page and its watermark commit in one transaction, so an interrupted backfill continues from the last page.
- **Checked before publishing.** Models are rebuilt and tested in a single transaction. If any of the nine checks fails (uniqueness, required values, referential integrity, valid states, dates in order, mart totals matching the fact table), it rolls back and readers keep the last good tables.
- **Reconciled with the source.** The open count is compared with GitHub's own number, and a large difference logs a warning.

Limits:

- The API returns each issue's current state, not its history, so past backlog is approximate for issues that were closed and reopened.
- Issues deleted from GitHub or transferred to another repo stay in the warehouse, because the API doesn't report them.
- DuckDB allows one writer at a time, so runs can't overlap. The MCP server opens the file only for the length of a query.

## MCP tools

All tools are read-only.

| Tool | Source | Arguments | Returns |
| --- | --- | --- | --- |
| `get_repo_metrics` | warehouse | `owner`, `repo` | open issues and PRs, 90-day opened/closed/merged counts, median days to close, `data_as_of` |
| `get_weekly_activity` | warehouse | `owner`, `repo`, `weeks` (1–104, default 12) | one row per week, newest first |
| `get_repo_info` | live API | `owner`, `repo` | `name`, `stars`, `open_issues_and_prs`, `url` |
| `list_open_issues` | live API | `owner`, `repo`, `limit` (1–20, default 5) | list of `{number, title, url}`, pull requests excluded |

The warehouse tools only cover repos you have loaded with the pipeline.

GitHub's `open_issues_count` includes open pull requests, hence the field name `open_issues_and_prs`. `list_open_issues` pages through results (up to 5 pages of 50) so filtering out PRs doesn't shrink the list below `limit`.

## API client and server design

- **Read-only.** The server only sends GET requests. It cannot create, edit, or close anything on GitHub.
- **Secrets stay out of code.** The GitHub token is read from the `GITHUB_TOKEN` environment variable. It is never hardcoded or baked into the Docker image.
- **Async I/O.** One shared `httpx.AsyncClient` reuses connections across calls.
- **Retries with backoff.** Timeouts, connection errors and 5xx responses are retried up to three times, waiting 1 second and then 2 seconds. Client errors (401, 404, other 403s) fail fast with a clear message instead of being retried.
- **Rate limits.** `Retry-After` and `X-RateLimit-Reset` are honored. Short waits (10 seconds or less) are slept through; longer ones are reported with the reset time. Unauthenticated requests are limited to 60/hour, so set `GITHUB_TOKEN` for 5,000/hour.
- **Input validation.** `owner` and `repo` are checked against GitHub's naming rules before they go into a URL.
- **Clear errors.** A missing repo returns a "Not found" message instead of a stack trace.
- **Logging goes to stderr.** stdout is reserved for the stdio MCP protocol.
- **Containerized.** Docker makes the server run the same way on any machine, as a non-root user.

## Requirements

- Python 3.10+ (for local runs)
- Docker Desktop (for container runs)
- A GitHub fine-grained personal access token. Public repository reads need no permissions, so create the token with none selected.
- Claude Desktop (to use the tools from chat)

## Project structure

```
github-mcp-server/
├── pipeline/
│   ├── extract.py         # Incremental extraction from the API
│   ├── warehouse.py       # Raw tables, upserts, watermarks, read-only queries
│   ├── transform.py       # Model build, quality checks, publish
│   └── sql/               # Staging, dimension, fact and mart models
├── github_client.py       # Shared async API client (retries, rate limits)
├── server.py              # MCP server and tool definitions
├── tests/                 # Offline tests (fake GitHub API)
├── requirements.txt       # Runtime dependencies
├── requirements-dev.txt   # Test and lint dependencies
├── pyproject.toml         # pytest and ruff config
├── Dockerfile             # Container build
├── .github/workflows/     # CI
└── .gitignore             # Keeps .env and cache files out of git
```

## Setup

```bash
python -m venv .venv
source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

`requirements.txt` pins `mcp<2` because `server.py` uses the 1.x `FastMCP` API.

## Call a tool directly

The live tools are async, so call them through `asyncio.run`. Set your token and test a tool directly:

```bash
# macOS / Linux
export GITHUB_TOKEN=your_token
python -c "import asyncio, server; print(asyncio.run(server.get_repo_info('anthropics', 'anthropic-sdk-python')))"
```

```powershell
# Windows PowerShell
$env:GITHUB_TOKEN="your_token"
python -c "import asyncio, server; print(asyncio.run(server.get_repo_info('anthropics', 'anthropic-sdk-python')))"
```

## Run with Docker

```bash
docker build -t github-mcp-server .
# Load data into a named volume
docker run --rm -e GITHUB_TOKEN=your_token -v github-warehouse:/app/data --entrypoint python github-mcp-server -m pipeline duckdb/dbt-duckdb
# Start the MCP server on the same volume
docker run -i --rm -e GITHUB_TOKEN=your_token -v github-warehouse:/app/data github-mcp-server
```

The `-i` flag keeps stdin open, which MCP's stdio transport needs. The container waits silently for input, which is correct.

## Connect to Claude Desktop

Add this to your Claude Desktop config file (`claude_desktop_config.json`), replacing `your_token`:

```json
{
  "mcpServers": {
    "github-readonly": {
      "command": "docker",
      "args": ["run", "-i", "--rm", "-e", "GITHUB_TOKEN", "-v", "github-warehouse:/app/data", "github-mcp-server"],
      "env": { "GITHUB_TOKEN": "your_token" }
    }
  }
}
```

To run without Docker, point `command` at your venv's Python and `args` at `server.py` instead:

```json
{
  "mcpServers": {
    "github-readonly": {
      "command": "C:/path/to/github-mcp-server/.venv/Scripts/python.exe",
      "args": ["C:/path/to/github-mcp-server/server.py"],
      "env": { "GITHUB_TOKEN": "your_token" }
    }
  }
}
```

Config file locations:
- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`

Restart Claude Desktop after editing the file.

## Try it

Ask Claude:

- *"Is duckdb/dbt-duckdb keeping up with its issues? Look at the last 12 weeks."* (after loading it)
- *"Get the info for anthropics/anthropic-sdk-python."*
- *"What open issues does anthropics/anthropic-sdk-python have? Show 3."*
- *"Get the info for fake-owner/fake-repo."* (should report "Not found")

## Development

```bash
pip install -r requirements-dev.txt
pytest
ruff check .
```

Tests run offline. The pipeline tests use an in-memory GitHub that supports filtering, sorting and paging, and cover edits made mid-extract, a full page sharing one timestamp, interrupted and resumed runs, reruns, and each quality check catching the problem it is meant to. The server tests cover retry and backoff, rate limiting, fail-fast errors, input validation and PR filtering. CI runs everything on Python 3.10, 3.12 and 3.13, builds the Docker image and checks that it starts.

## Next steps

- Run the pipeline on a schedule.
- Extract issue events, to replace approximate past backlog with exact history.
