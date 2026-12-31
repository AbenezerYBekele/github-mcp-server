-- Grain: one row per repo per week (Monday, UTC), including weeks with no activity.
--
-- The API gives each issue's current state, not its history. An issue that was
-- closed and reopened counts as open throughout, so past backlog is approximate.
CREATE OR REPLACE TABLE marts.mart_repo_weekly AS
WITH bounds AS (
    -- The end also covers rows newer than the snapshot, for runs that cross midnight.
    SELECT
        f.repo_id,
        min(f.created_at)                                                              AS first_at,
        greatest(max(r.snapshot_date)::TIMESTAMP, max(f.created_at), max(f.closed_at)) AS last_at
    FROM marts.fct_issues f
    JOIN marts.dim_repo r USING (repo_id)
    GROUP BY f.repo_id
),
weeks AS (
    SELECT
        repo_id,
        last_at,
        unnest(generate_series(date_trunc('week', first_at)::TIMESTAMP, last_at, INTERVAL 7 DAY))::DATE AS week_start
    FROM bounds
),
opened AS (
    SELECT
        repo_id,
        date_trunc('week', created_at)::DATE       AS week_start,
        count(*) FILTER (WHERE NOT is_pull_request) AS issues_opened,
        count(*) FILTER (WHERE is_pull_request)     AS prs_opened
    FROM marts.fct_issues
    GROUP BY ALL
),
closed AS (
    SELECT
        repo_id,
        date_trunc('week', closed_at)::DATE                      AS week_start,
        count(*) FILTER (WHERE NOT is_pull_request)              AS issues_closed,
        count(*) FILTER (WHERE is_pull_request)                  AS prs_closed,
        count(merged_at)                                         AS prs_merged,
        median(days_to_close) FILTER (WHERE NOT is_pull_request) AS median_days_to_close_issue
    FROM marts.fct_issues
    WHERE closed_at IS NOT NULL
    GROUP BY ALL
)
SELECT
    w.repo_id,
    w.week_start,
    w.week_start + 7 > w.last_at                 AS is_partial_week,
    coalesce(o.issues_opened, 0)                 AS issues_opened,
    coalesce(c.issues_closed, 0)                 AS issues_closed,
    coalesce(o.prs_opened, 0)                    AS prs_opened,
    coalesce(c.prs_closed, 0)                    AS prs_closed,
    coalesce(c.prs_merged, 0)                    AS prs_merged,
    (sum(coalesce(o.issues_opened, 0) - coalesce(c.issues_closed, 0))
        OVER (PARTITION BY w.repo_id ORDER BY w.week_start))::BIGINT AS open_issues_at_week_end,
    round(c.median_days_to_close_issue, 2)       AS median_days_to_close_issue
FROM weeks w
LEFT JOIN opened o USING (repo_id, week_start)
LEFT JOIN closed c USING (repo_id, week_start);
