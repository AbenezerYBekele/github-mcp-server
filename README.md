# GitHub Read-Only MCP Server

[![CI](https://github.com/AbenezerYBekele/github-mcp-server/actions/workflows/ci.yml/badge.svg)](https://github.com/AbenezerYBekele/github-mcp-server/actions/workflows/ci.yml)

A small [Model Context Protocol](https://modelcontextprotocol.io) (MCP) server that lets Claude look up public GitHub information. Ask Claude a question about a repository, and it calls this server to fetch the answer from GitHub. Built with Python, [FastMCP](https://github.com/modelcontextprotocol/python-sdk) and `httpx`.

## What it does

The server exposes two read-only tools:

| Tool | Arguments | Returns |
| --- | --- | --- |
| `get_repo_info` | `owner`, `repo` | `name`, `stars`, `open_issues_and_prs`, `url` |
| `list_open_issues` | `owner`, `repo`, `limit` (1–20, default 5) | list of `{number, title, url}`, pull requests excluded |

GitHub's `open_issues_count` includes open pull requests, hence the field name `open_issues_and_prs`. `list_open_issues` pages through results (up to 5 pages of 50) so filtering out PRs doesn't shrink the list below `limit`.

Example question to Claude: *"What open issues does anthropics/anthropic-sdk-python have?"*

## Design choices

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
├── server.py              # MCP server and tool definitions
├── tests/test_server.py   # Offline tests (mocked GitHub API)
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

## Run locally

The tools are async, so call them through `asyncio.run`. Set your token and test a tool directly:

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
docker run -i --rm -e GITHUB_TOKEN=your_token github-mcp-server
```

The `-i` flag keeps stdin open, which MCP's stdio transport needs. The container waits silently for input, which is correct.

## Connect to Claude Desktop

Add this to your Claude Desktop config file (`claude_desktop_config.json`), replacing `your_token`:

```json
{
  "mcpServers": {
    "github-readonly": {
      "command": "docker",
      "args": ["run", "-i", "--rm", "-e", "GITHUB_TOKEN", "github-mcp-server"],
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

- *"Get the info for anthropics/anthropic-sdk-python."*
- *"What open issues does anthropics/anthropic-sdk-python have? Show 3."*
- *"Get the info for fake-owner/fake-repo."* (should report "Not found")

## Development

```bash
pip install -r requirements-dev.txt
pytest
ruff check .
```

Tests mock the GitHub API with `httpx.MockTransport`, so they run offline and cover the success path, retry/backoff, rate limiting, fail-fast errors, input validation, PR filtering, pagination and limit clamping. CI runs them on Python 3.10, 3.12 and 3.13 and builds the Docker image.

## Next steps

- Cache responses to reduce repeated API calls.
- Add a dry-run mode before any write tools are considered.
