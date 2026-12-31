"""Read-only GitHub MCP server.

Exposes tools over stdio so an MCP client (e.g. Claude Desktop) can look up
public GitHub repositories live, and query the metrics built by `pipeline`.

Note: stdio MCP uses stdout for protocol traffic, so all logging goes to stderr.
"""

import logging

from mcp.server.fastmcp import FastMCP

from github_client import get, validate_repo
from pipeline import warehouse

PAGE_SIZE = 50
MAX_PAGES = 5  # bounds API calls when many of the first pages are pull requests
MAX_LIMIT = 20
MAX_WEEKS = 104

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

mcp = FastMCP("github-readonly")


@mcp.tool()
async def get_repo_info(owner: str, repo: str) -> dict:
    """Get basic info about a public GitHub repo.

    `open_issues_and_prs` is GitHub's `open_issues_count`, which counts open
    pull requests as well as issues; use list_open_issues to see only issues.
    """
    validate_repo(owner, repo)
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
    validate_repo(owner, repo)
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


@mcp.tool()
def get_repo_metrics(owner: str, repo: str) -> dict:
    """Get issue and pull request health metrics for a repo loaded by the pipeline.

    Reads the local warehouse, not the live API: `data_as_of` says how fresh it
    is. The `_90d` metrics cover the 90 days before that date.
    """
    validate_repo(owner, repo)
    rows = warehouse.query(
        """
        SELECT
            r.full_name AS name,
            r.snapshot_date AS data_as_of,
            r.stars,
            count(*) FILTER (WHERE NOT i.is_pull_request AND i.state = 'open') AS open_issues,
            count(*) FILTER (WHERE i.is_pull_request AND i.state = 'open') AS open_prs,
            count(*) FILTER (WHERE NOT i.is_pull_request AND i.created_at >= r.snapshot_date - 90) AS issues_opened_90d,
            count(*) FILTER (WHERE NOT i.is_pull_request AND i.closed_at >= r.snapshot_date - 90) AS issues_closed_90d,
            count(*) FILTER (WHERE i.merged_at >= r.snapshot_date - 90) AS prs_merged_90d,
            round(median(i.days_to_close) FILTER (
                WHERE NOT i.is_pull_request AND i.closed_at >= r.snapshot_date - 90
            ), 2) AS median_days_to_close_issue_90d
        FROM marts.dim_repo r
        LEFT JOIN marts.fct_issues i USING (repo_id)
        WHERE lower(r.full_name) = lower(?)
        GROUP BY ALL
        """,
        [f"{owner}/{repo}"],
    )
    if not rows:
        raise warehouse.WarehouseError(_not_loaded(owner, repo))
    return rows[0]


@mcp.tool()
def get_weekly_activity(owner: str, repo: str, weeks: int = 12) -> list[dict]:
    """Get weekly issue/PR activity for a repo loaded by the pipeline, newest first, max 104 weeks.

    Weeks start on Monday (UTC). `is_partial_week` marks a week that had not
    finished when the data was loaded, so don't compare it with full weeks.
    """
    validate_repo(owner, repo)
    name = f"{owner}/{repo}"
    if not warehouse.query("SELECT 1 AS found FROM marts.dim_repo WHERE lower(full_name) = lower(?)", [name]):
        raise warehouse.WarehouseError(_not_loaded(owner, repo))
    return warehouse.query(
        """
        SELECT w.* EXCLUDE (repo_id)
        FROM marts.mart_repo_weekly w
        JOIN marts.dim_repo r USING (repo_id)
        WHERE lower(r.full_name) = lower(?)
        ORDER BY w.week_start DESC
        LIMIT ?
        """,
        [name, max(1, min(weeks, MAX_WEEKS))],
    )


def _not_loaded(owner: str, repo: str) -> str:
    return f"{owner}/{repo} is not in the warehouse; load it with: python -m pipeline {owner}/{repo}"


if __name__ == "__main__":
    mcp.run()
