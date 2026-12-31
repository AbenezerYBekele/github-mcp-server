"""Build the star schema from the raw layer and publish it only if checks pass."""

import logging
from pathlib import Path

import duckdb

SQL_DIR = Path(__file__).parent / "sql"

log = logging.getLogger("pipeline.transform")

# Each query returns the number of offending rows; anything above 0 fails.
CHECKS = {
    "fct_issues.issue_id is unique": "SELECT count(*) - count(DISTINCT issue_id) FROM marts.fct_issues",
    "(repo, number) is unique": """
        SELECT count(*) FROM (
            SELECT 1 FROM marts.fct_issues GROUP BY repo_id, issue_number HAVING count(*) > 1
        )""",
    "required columns are present": """
        SELECT count(*) FROM marts.fct_issues
        WHERE issue_number IS NULL OR title IS NULL OR created_at IS NULL OR updated_at IS NULL""",
    "state is open or closed": """
        SELECT count(*) FROM marts.fct_issues WHERE state IS NULL OR state NOT IN ('open', 'closed')""",
    "closed_at agrees with state": """
        SELECT count(*) FROM marts.fct_issues WHERE (state = 'closed') <> (closed_at IS NOT NULL)""",
    "nothing closes before it opens": "SELECT count(*) FROM marts.fct_issues WHERE closed_at < created_at",
    "every issue has a repo": "SELECT count(*) FROM marts.fct_issues ANTI JOIN marts.dim_repo USING (repo_id)",
    "every author is in dim_user": """
        SELECT count(*) FROM marts.fct_issues f
        WHERE f.author_id IS NOT NULL AND f.author_id NOT IN (SELECT user_id FROM marts.dim_user)""",
    "weekly mart adds up to the fact table": """
        SELECT abs(
            (SELECT coalesce(sum(issues_opened + prs_opened + issues_closed + prs_closed), 0)
             FROM marts.mart_repo_weekly)
            - (SELECT count(*) + count(closed_at) FROM marts.fct_issues)
        )""",
}

# Compares our open count with GitHub's own. Only a warning: the two are read
# moments apart, and deleted or transferred issues leave no trace in the API.
RECONCILE = """
SELECT r.full_name, r.open_issues_and_prs, count(f.issue_id) AS ours
FROM marts.dim_repo r
LEFT JOIN marts.fct_issues f ON f.repo_id = r.repo_id AND f.state = 'open'
GROUP BY ALL
HAVING abs(r.open_issues_and_prs - ours) > greatest(5, 0.02 * r.open_issues_and_prs)
"""


class DataQualityError(Exception):
    pass


def build(con: duckdb.DuckDBPyConnection) -> None:
    """Rebuild every model, check it, then publish, all in one transaction.

    If a check fails the transaction rolls back, so readers keep the last good
    version of the tables.
    """
    con.begin()
    try:
        for path in sorted(SQL_DIR.glob("*.sql")):
            log.info("building %s", path.stem)
            con.execute(path.read_text(encoding="utf-8"))
        failures = [f"{name} ({n} rows)" for name, sql in CHECKS.items() if (n := con.execute(sql).fetchone()[0])]
        if failures:
            raise DataQualityError("Checks failed, nothing published: " + "; ".join(failures))
        for name, theirs, ours in con.execute(RECONCILE).fetchall():
            log.warning("%s: GitHub reports %d open issues and PRs, the warehouse has %d", name, theirs, ours)
        con.commit()
    except Exception:
        con.rollback()
        raise
    log.info("published; %d checks passed", len(CHECKS))
