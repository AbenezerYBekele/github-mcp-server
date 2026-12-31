-- Grain: one row per issue or pull request.
CREATE OR REPLACE TABLE marts.fct_issues AS
SELECT
    issue_id,
    repo_id,
    author_id,
    issue_number,
    title,
    state,
    is_pull_request,
    comments,
    created_at,
    updated_at,
    closed_at,
    merged_at,
    date_diff('second', created_at, closed_at) / 86400.0 AS days_to_close
FROM staging.stg_issues;

-- Grain: one row per repo per day the pipeline ran.
CREATE OR REPLACE TABLE marts.fct_repo_snapshots AS
SELECT
    repo_id,
    snapshot_date,
    (payload->>'$.stargazers_count')::INTEGER   AS stars,
    (payload->>'$.forks_count')::INTEGER        AS forks,
    (payload->>'$.open_issues_count')::INTEGER  AS open_issues_and_prs
FROM raw.repo_snapshots;
