-- Typed columns over the raw JSON. All timestamps are UTC.
CREATE SCHEMA IF NOT EXISTS staging;

CREATE OR REPLACE VIEW staging.stg_issues AS
SELECT
    issue_id,
    repo_id,
    (payload->>'$.number')::INTEGER                    AS issue_number,
    payload->>'$.title'                                AS title,
    payload->>'$.state'                                AS state,
    json_exists(payload, '$.pull_request')             AS is_pull_request,
    (payload->>'$.user.id')::BIGINT                    AS author_id,
    payload->>'$.user.login'                           AS author_login,
    payload->>'$.user.type'                            AS author_type,
    (payload->>'$.comments')::INTEGER                  AS comments,
    (payload->>'$.created_at')::TIMESTAMP              AS created_at,
    updated_at,
    (payload->>'$.closed_at')::TIMESTAMP               AS closed_at,
    (payload->>'$.pull_request.merged_at')::TIMESTAMP  AS merged_at
FROM raw.issues;
