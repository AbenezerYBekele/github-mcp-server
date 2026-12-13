"""Read-only GitHub MCP server.

Exposes two tools over stdio so an MCP client (e.g. Claude Desktop) can look up
public GitHub repositories and their open issues.

Note: stdio MCP uses stdout for protocol traffic, so all logging goes to stderr.
"""

import asyncio
import logging
import os
import re
import time
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

API = "https://api.github.com"
MAX_ATTEMPTS = 3
MAX_RATE_LIMIT_WAIT = 10  # seconds; longer waits are reported instead of slept through
PAGE_SIZE = 50
MAX_PAGES = 5  # bounds API calls when many of the first pages are pull requests
MAX_LIMIT = 20

OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("github-mcp")

mcp = FastMCP("github-readonly")


class GitHubError(Exception):
    """A GitHub API failure with a message safe to show to the model/user."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    """Return a shared client so TCP/TLS connections are reused across calls."""
    global _client
    if _client is None:
        headers = {"Accept": "application/vnd.github+json"}
        token = os.environ.get("GITHUB_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        _client = httpx.AsyncClient(base_url=API, headers=headers, timeout=10)
    return _client


def _validate(owner: str, repo: str) -> None:
    if not OWNER_RE.match(owner) or not REPO_RE.match(repo) or repo in {".", ".."}:
        raise ValueError(f"Invalid owner/repo: {owner!r}/{repo!r}")


def _rate_limit_wait(r: httpx.Response) -> float | None:
    """Seconds until the rate limit resets, or None if this isn't a rate limit."""
    if r.status_code not in (403, 429):
        return None
    if "retry-after" in r.headers:
        try:
            return float(r.headers["retry-after"])
        except ValueError:
            return None
    if r.headers.get("x-ratelimit-remaining") == "0":
        reset = r.headers.get("x-ratelimit-reset")
        if reset and reset.isdigit():
            return max(0.0, int(reset) - time.time())
    return None


async def get(path: str, params: dict[str, Any] | None = None) -> Any:
    """GET a GitHub API path and return the decoded JSON.

    Fails fast on client errors (bad token, not found, forbidden). Retries with
    exponential backoff on timeouts, connection errors and 5xx responses, and
    waits out short rate-limit windows.
    """
    client = _get_client()
    last_error = "unknown error"

    for attempt in range(MAX_ATTEMPTS):
        try:
            r = await client.get(path, params=params)
        except httpx.TransportError as e:  # timeouts, connection resets, DNS, ...
            last_error = f"network error: {type(e).__name__}"
        else:
            if r.status_code == 200:
                return r.json()
            if r.status_code == 404:
                raise GitHubError(f"Not found: {path}", 404)
            if r.status_code == 401:
                raise GitHubError("GitHub rejected the token (401); check GITHUB_TOKEN", 401)

            wait = _rate_limit_wait(r)
            if wait is not None:
                if wait > MAX_RATE_LIMIT_WAIT or attempt == MAX_ATTEMPTS - 1:
                    hint = "" if os.environ.get("GITHUB_TOKEN") else " Set GITHUB_TOKEN for a higher limit."
                    raise GitHubError(f"GitHub rate limit hit; resets in {int(wait)}s.{hint}", r.status_code)
                log.warning("rate limited; sleeping %.1fs", wait)
                await asyncio.sleep(wait)
                continue
            if r.status_code < 500:
                raise GitHubError(f"GitHub returned {r.status_code} for {path}", r.status_code)
            last_error = f"GitHub returned {r.status_code}"

        if attempt < MAX_ATTEMPTS - 1:
            delay = 2**attempt  # 1s, then 2s
            log.warning("%s (attempt %d/%d); retrying in %ds", last_error, attempt + 1, MAX_ATTEMPTS, delay)
            await asyncio.sleep(delay)

    raise GitHubError(f"GitHub request failed after {MAX_ATTEMPTS} attempts: {last_error}")


@mcp.tool()
async def get_repo_info(owner: str, repo: str) -> dict:
    """Get basic info about a public GitHub repo.

    `open_issues_and_prs` is GitHub's `open_issues_count`, which counts open
    pull requests as well as issues; use list_open_issues to see only issues.
    """
    _validate(owner, repo)
    d = await get(f"/repos/{owner}/{repo}")
    return {
        "name": d["full_name"],
        "stars": d["stargazers_count"],
        "open_issues_and_prs": d["open_issues_count"],
        "url": d["html_url"],
    }


@mcp.tool()
async def list_open_issues(owner: str, repo: str, limit: int = 5) -> list[dict]:
    """List open issues (not pull requests) in a public GitHub repo, max 20."""
    _validate(owner, repo)
    limit = max(1, min(limit, MAX_LIMIT))
    issues: list[dict] = []

    # The issues endpoint also returns pull requests, so filtering can leave a
    # page short of `limit`; keep paging until we have enough or run out.
    for page in range(1, MAX_PAGES + 1):
        items = await get(
            f"/repos/{owner}/{repo}/issues",
            {"state": "open", "per_page": PAGE_SIZE, "page": page},
        )
        for i in items:
            if "pull_request" in i:
                continue
            issues.append({"number": i["number"], "title": i["title"], "url": i["html_url"]})
            if len(issues) == limit:
                return issues
        if len(items) < PAGE_SIZE:
            break
    return issues


if __name__ == "__main__":
    mcp.run()
