# GitHub Read-Only MCP Server

A small Model Context Protocol (MCP) server that lets Claude look up public GitHub information. Ask Claude a question about a repository, and it calls this server to fetch the answer from GitHub.

## What it does

The server exposes two read-only tools:

- **`get_repo_info(owner, repo)`** returns a repository's name, star count, open issue count, and URL.
- **`list_open_issues(owner, repo, limit=5)`** returns the latest open issues, skipping pull requests. `limit` is capped at 20.

Example question to Claude: *"What open issues does anthropics/anthropic-sdk-python have?"*

## Design choices

- **Read-only.** The server only sends GET requests. It cannot create, edit, or close anything on GitHub.
- **Secrets stay out of code.** The GitHub token is read from the `GITHUB_TOKEN` environment variable. It is never hardcoded or baked into the Docker image.
- **Retries with backoff.** Timeouts and server errors are retried up to three times, waiting 1 second and then 2 seconds between attempts.
- **Clear errors.** A missing repo returns a "Not found" message instead of a stack trace.
- **Containerized.** Docker makes the server run the same way on any machine.

## Requirements

- Python 3.12 (for local runs)
- Docker Desktop (for container runs)
- A GitHub fine-grained personal access token. Public repository reads need no permissions, so create the token with none selected.
- Claude Desktop (to use the tools from chat)

## Project structure

```
github-mcp-server/
├── server.py          # MCP server and tool definitions
├── requirements.txt   # Python dependencies
├── Dockerfile         # Container build
└── .gitignore         # Keeps .env and cache files out of git
```

## Setup

Install the dependencies:

```bash
pip install -r requirements.txt
```

## Run locally

Set your token and test a tool directly:

```bash
# macOS / Linux
export GITHUB_TOKEN=your_token
python -c "import server; print(server.get_repo_info('anthropics', 'anthropic-sdk-python'))"
```

```powershell
# Windows PowerShell
$env:GITHUB_TOKEN="your_token"
python -c "import server; print(server.get_repo_info('anthropics', 'anthropic-sdk-python'))"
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

Config file locations:
- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`

Restart Claude Desktop after editing the file.

## Try it

Ask Claude:

- *"Get the info for anthropics/anthropic-sdk-python."*
- *"What open issues does anthropics/anthropic-sdk-python have? Show 3."*
- *"Get the info for fake-owner/fake-repo."* (should report "Not found")

## Next steps

- Cache responses to reduce repeated API calls.
- Honor GitHub's `Retry-After` header on rate-limit responses.
- Add a dry-run mode before any write tools are considered.
- Add pytest tests with mocked HTTP responses.
