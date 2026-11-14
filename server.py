import os
import sys
import time

import httpx
from mcp.server.fastmcp import FastMCP

API = "https://api.github.com"
mcp = FastMCP("github-readonly")


def get(path, params=None):
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    for attempt in range(3):
        try:
            r = httpx.get(f"{API}{path}", headers=headers, params=params, timeout=10)
        except httpx.TimeoutException:
            r = None
        if r is not None:
            if r.status_code == 200:
                return r.json()
            if r.status_code == 404:
                raise ValueError(f"Not found: {path}")
        if attempt < 2:
            time.sleep(2**attempt)  # wait 1s, then 2s
    raise RuntimeError("GitHub request failed after 3 attempts")


@mcp.tool()
def get_repo_info(owner: str, repo: str) -> dict:
    """Get basic info about a public GitHub repo."""
    d = get(f"/repos/{owner}/{repo}")
    return {
        "name": d["full_name"],
        "stars": d["stargazers_count"],
        "open_issues": d["open_issues_count"],
        "url": d["html_url"],
    }


@mcp.tool()
def list_open_issues(owner: str, repo: str, limit: int = 5) -> list[dict]:
    """List open issues in a public GitHub repo (max 20)."""
    limit = max(1, min(limit, 20))
    items = get(f"/repos/{owner}/{repo}/issues", {"state": "open", "per_page": limit})
    # GitHub returns pull requests here too, so skip them
    return [{"number": i["number"], "title": i["title"]} for i in items if "pull_request" not in i]


if __name__ == "__main__":
    mcp.run()