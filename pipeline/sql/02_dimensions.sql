CREATE SCHEMA IF NOT EXISTS marts;

-- Grain: one row per repo, from its latest snapshot.
CREATE OR REPLACE TABLE marts.dim_repo AS
SELECT
    repo_id,
    payload->>'$.full_name'                       AS full_name,
    payload->>'$.language'                        AS language,
    (payload->>'$.created_at')::TIMESTAMP         AS created_at,
    (payload->>'$.stargazers_count')::INTEGER     AS stars,
    (payload->>'$.forks_count')::INTEGER          AS forks,
    (payload->>'$.open_issues_count')::INTEGER    AS open_issues_and_prs,
    snapshot_date
FROM raw.repo_snapshots
QUALIFY row_number() OVER (PARTITION BY repo_id ORDER BY snapshot_date DESC) = 1;

-- Grain: one row per author. Logins can change, so keep the most recent one.
CREATE OR REPLACE TABLE marts.dim_user AS
SELECT
    author_id                                AS user_id,
    arg_max(author_login, updated_at)        AS login,
    arg_max(author_type, updated_at) = 'Bot' AS is_bot
FROM staging.stg_issues
WHERE author_id IS NOT NULL
GROUP BY author_id;
