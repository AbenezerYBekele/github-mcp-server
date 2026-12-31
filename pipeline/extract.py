"""Incremental extraction of issues and pull requests from the GitHub API."""

import logging
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import duckdb

from github_client import GitHubError, get, validate_repo
from pipeline import warehouse

PAGE_SIZE = 100  # GitHub's maximum

log = logging.getLogger("pipeline.extract")


async def changed_issues(owner: str, repo: str, watermark: datetime | None) -> AsyncIterator[list[dict]]:
    """Yield pages of issues and PRs updated since `watermark`, oldest update first.

    Pages by timestamp (keyset) rather than page number. An issue edited while
    we are paging moves to the end of the list and shifts everything after it
    forward, so plain page numbers would silently skip a row at each boundary.

    Every request re-reads one second of overlap, because several issues can
    share a timestamp. Loads are upserts, so the repeats are harmless.
    """
    since = watermark - timedelta(seconds=1) if watermark else None
    page = 1
    while True:
        params = {"state": "all", "sort": "updated", "direction": "asc", "per_page": PAGE_SIZE, "page": page}
        if since:
            params["since"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        items = await get(f"/repos/{owner}/{repo}/issues", params)
        if items:
            yield items
        if len(items) < PAGE_SIZE:
            return

        newest = max(datetime.strptime(i["updated_at"], "%Y-%m-%dT%H:%M:%SZ") for i in items)
        next_since = newest - timedelta(seconds=1)
        if since is None or next_since > since:
            since, page = next_since, 1
        else:
            page += 1  # a full page within one second (bulk edit): page through it


async def extract_repo(con: duckdb.DuckDBPyConnection, full_name: str, run_id: str) -> bool:
    """Load one repo's changes into the raw layer. Returns False if it failed."""
    started = _utcnow()
    pages = rows = 0
    error = None
    try:
        owner, _, name = full_name.partition("/")
        validate_repo(owner, name)
        repo = await get(f"/repos/{owner}/{name}")
        warehouse.load_repo_snapshot(con, repo, started.date(), run_id)
        watermark = warehouse.get_watermark(con, repo["id"])
        log.info("%s: extracting changes since %s", full_name, watermark or "the beginning")
        async for items in changed_issues(owner, name, watermark):
            warehouse.load_issue_page(con, repo["id"], items, run_id)
            pages += 1
            rows += len(items)
    except (GitHubError, ValueError) as e:
        error = str(e)
        log.error("%s: %s (after %d pages; the next run resumes from there)", full_name, error, pages)
    else:
        log.info("%s: loaded %d rows in %d pages", full_name, rows, pages)
    status = "failed" if error else "succeeded"
    warehouse.record_run(con, run_id, full_name, status, started, _utcnow(), pages, rows, error)
    return error is None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # the warehouse stores naive UTC
