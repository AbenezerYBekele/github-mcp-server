"""Pipeline tests against an in-memory GitHub that honors since, sort and paging."""

import asyncio
import json
from datetime import date, datetime, timedelta

import duckdb
import httpx
import pytest

import github_client
import server
from pipeline import __main__ as cli
from pipeline import transform, warehouse
from pipeline.extract import PAGE_SIZE

T0 = datetime(2024, 1, 1)  # a Monday


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def make_issue(n, created=T0, updated=None, closed=None, pr=False, merged=None, author=1):
    item = {
        "id": 1000 + n,
        "number": n,
        "title": f"issue {n}",
        "body": "long text",
        "state": "closed" if closed else "open",
        "user": {"id": author, "login": f"user{author}", "type": "User"},
        "comments": 0,
        "created_at": iso(created),
        "updated_at": iso(updated or closed or created),
        "closed_at": iso(closed),
    }
    if pr:
        item["pull_request"] = {"merged_at": iso(merged)}
    return item


class FakeGitHub:
    def __init__(self):
        self.issues: dict[int, dict] = {}
        self.issue_requests: list[dict] = []
        self.before_page = lambda n: None  # hook: mutate state or raise before the nth issues request

    def add(self, *issues):
        self.issues.update({i["number"]: i for i in issues})

    def __call__(self, request):
        if not request.url.path.endswith("/issues"):
            if request.url.path != "/repos/o/r":
                return httpx.Response(404)
            return httpx.Response(200, json=self.repo())
        q = dict(request.url.params)
        self.issue_requests.append(q)
        if response := self.before_page(len(self.issue_requests)):
            return response
        assert (q["state"], q["sort"], q["direction"]) == ("all", "updated", "asc")
        rows = sorted(self.issues.values(), key=lambda i: (i["updated_at"], i["number"]))
        rows = [i for i in rows if i["updated_at"] >= q.get("since", "")]
        size, page = int(q["per_page"]), int(q["page"])
        return httpx.Response(200, json=rows[(page - 1) * size : page * size])

    def repo(self):
        return {
            "id": 1,
            "full_name": "o/r",
            "language": "Python",
            "created_at": iso(T0),
            "stargazers_count": 42,
            "forks_count": 3,
            "open_issues_count": sum(i["state"] == "open" for i in self.issues.values()),
        }


@pytest.fixture
def github(monkeypatch, tmp_path):
    async def no_sleep(seconds):
        pass

    fake = FakeGitHub()
    client = httpx.AsyncClient(base_url=github_client.API, transport=httpx.MockTransport(fake))
    monkeypatch.setattr(github_client, "_client", client)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    monkeypatch.setenv("WAREHOUSE_PATH", str(tmp_path / "wh.duckdb"))
    return fake


def rows(sql):
    with duckdb.connect(str(warehouse.default_path())) as con:
        return con.execute(sql).fetchall()


def loaded_numbers():
    return {n for (n,) in rows("SELECT (payload->>'$.number')::INTEGER FROM raw.issues")}


# --- extraction --------------------------------------------------------------


def test_backfill_loads_every_page(github):
    github.add(*[make_issue(n, T0 + timedelta(minutes=n)) for n in range(1, 251)])
    assert cli.main(["o/r"]) == 0
    assert loaded_numbers() == set(range(1, 251))
    assert rows("SELECT status, pages FROM ops.extract_runs") == [("succeeded", 3)]


def test_second_run_fetches_only_changes(github):
    github.add(*[make_issue(n, T0 + timedelta(minutes=n)) for n in range(1, 251)])
    cli.main(["o/r"])
    before = len(github.issue_requests)

    closed = T0 + timedelta(days=2)
    github.add(make_issue(5, T0 + timedelta(minutes=5), closed=closed), make_issue(251, closed))
    assert cli.main(["o/r"]) == 0

    assert len(github.issue_requests) == before + 1
    assert rows("SELECT rows_fetched FROM ops.extract_runs ORDER BY started_at")[-1] == (3,)  # 2 changes + 1 overlap
    assert len(loaded_numbers()) == 251
    assert rows("SELECT state FROM marts.fct_issues WHERE issue_number = 5") == [("closed",)]


def test_rerun_is_idempotent(github):
    github.add(*[make_issue(n, T0 + timedelta(hours=n)) for n in range(1, 50)])
    tables = ["fct_issues", "dim_repo", "dim_user", "fct_repo_snapshots", "mart_repo_weekly"]

    def published():
        return [rows(f"SELECT * FROM marts.{t} ORDER BY ALL") for t in tables]

    cli.main(["o/r"])
    first = published()
    cli.main(["o/r"])
    assert published() == first


def test_issue_edited_while_paging_skips_nothing(github):
    """With page-number paging, #101 would slide onto page 1 and be missed."""
    github.add(*[make_issue(n, T0 + timedelta(minutes=n)) for n in range(1, 251)])

    def edit_first_issue(n):
        if n == 2:
            github.add(make_issue(1, T0 + timedelta(minutes=1), updated=T0 + timedelta(days=1)))

    github.before_page = edit_first_issue
    assert cli.main(["o/r"]) == 0
    assert loaded_numbers() == set(range(1, 251))


def test_more_than_a_page_sharing_one_timestamp(github):
    github.add(*[make_issue(n, T0) for n in range(1, 2 * PAGE_SIZE + 31)])
    github.add(make_issue(999, T0 + timedelta(days=1)))
    assert cli.main(["o/r"]) == 0
    assert loaded_numbers() == {*range(1, 2 * PAGE_SIZE + 31), 999}


def test_interrupted_run_publishes_nothing_and_resumes(github):
    github.add(*[make_issue(n, T0 + timedelta(minutes=n)) for n in range(1, 251)])
    github.before_page = lambda n: httpx.Response(403, headers={"retry-after": "3000"}) if n == 2 else None

    assert cli.main(["o/r"]) == 1
    assert len(loaded_numbers()) == PAGE_SIZE
    assert rows("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'marts'") == [(0,)]
    [(status, error)] = rows("SELECT status, error FROM ops.extract_runs")
    assert status == "failed" and "rate limit" in error

    assert cli.main(["o/r"]) == 0
    assert "since" in github.issue_requests[2]  # resumed, not restarted
    assert loaded_numbers() == set(range(1, 251))


def test_one_bad_repo_does_not_stop_the_others(github):
    github.add(make_issue(1))
    assert cli.main(["o/missing", "o/r"]) == 1
    assert loaded_numbers() == {1}
    assert dict(rows("SELECT repo, status FROM ops.extract_runs")) == {"o/missing": "failed", "o/r": "succeeded"}


def test_older_version_never_overwrites_newer(tmp_path):
    with warehouse.connect(tmp_path / "wh.duckdb") as con:
        warehouse.load_issue_page(con, 1, [make_issue(1, closed=T0 + timedelta(days=1))], "a")
        warehouse.load_issue_page(con, 1, [make_issue(1)], "b")
        assert con.execute("SELECT payload->>'$.state', run_id FROM raw.issues").fetchall() == [("closed", "a")]


# --- models and checks -------------------------------------------------------


def test_weekly_mart(github):
    week = timedelta(weeks=1)
    github.add(
        make_issue(1, T0, closed=T0 + timedelta(days=2)),
        make_issue(2, T0 + timedelta(days=1), closed=T0 + 2 * week),
        make_issue(3, T0 + 2 * week),
        make_issue(4, T0, pr=True, closed=T0 + timedelta(days=1), merged=T0 + timedelta(days=1)),
        make_issue(5, T0, pr=True, closed=T0 + timedelta(days=1)),
    )
    assert cli.main(["o/r"]) == 0
    result = rows("""
        SELECT week_start, issues_opened, issues_closed, prs_opened, prs_closed, prs_merged,
               open_issues_at_week_end, median_days_to_close_issue
        FROM marts.mart_repo_weekly ORDER BY week_start LIMIT 3""")
    assert result == [
        (date(2024, 1, 1), 2, 1, 2, 2, 1, 1, 2.0),
        (date(2024, 1, 8), 0, 0, 0, 0, 0, 1, None),  # a quiet week still gets a row
        (date(2024, 1, 15), 1, 1, 0, 0, 0, 1, 13.0),
    ]


def test_failed_check_keeps_last_published_tables(github):
    github.add(make_issue(1))
    assert cli.main(["o/r"]) == 0

    github.add(make_issue(2, T0 + timedelta(days=5), closed=T0 + timedelta(days=4), updated=T0 + timedelta(days=6)))
    assert cli.main(["o/r"]) == 1
    assert loaded_numbers() == {1, 2}  # landed in raw, for debugging
    assert rows("SELECT issue_number FROM marts.fct_issues") == [(1,)]  # but not published


@pytest.mark.parametrize(
    "corrupt,check",
    [
        ("INSERT INTO marts.fct_issues SELECT * FROM marts.fct_issues", "is unique"),
        ("UPDATE marts.fct_issues SET title = NULL", "required columns"),
        ("UPDATE marts.fct_issues SET state = 'weird'", "state is open or closed"),
        ("UPDATE marts.fct_issues SET state = 'closed'", "agrees with state"),
        ("DELETE FROM marts.dim_repo", "has a repo"),
        ("DELETE FROM marts.dim_user", "in dim_user"),
        ("UPDATE marts.mart_repo_weekly SET issues_opened = 7", "adds up"),
    ],
)
def test_each_check_catches_its_problem(github, monkeypatch, tmp_path, corrupt, check):
    github.add(make_issue(1))
    assert cli.main(["o/r"]) == 0
    for path in transform.SQL_DIR.glob("*.sql"):
        (tmp_path / path.name).write_text(path.read_text())
    (tmp_path / "99_corrupt.sql").write_text(corrupt)
    monkeypatch.setattr(transform, "SQL_DIR", tmp_path)
    with warehouse.connect(warehouse.default_path()) as con, pytest.raises(transform.DataQualityError, match=check):
        transform.build(con)


def test_transform_only_makes_no_requests(github):
    github.add(make_issue(1))
    cli.main(["o/r"])
    before = len(github.issue_requests)
    assert cli.main(["--transform-only"]) == 0
    assert len(github.issue_requests) == before


@pytest.mark.parametrize("argv", [[], ["o/r", "--transform-only"]])
def test_bad_arguments(argv):
    with pytest.raises(SystemExit):
        cli.main(argv)


# --- MCP tools ---------------------------------------------------------------


def test_metrics_tool(github):
    now = datetime.now().replace(microsecond=0)
    github.add(
        make_issue(1, T0),
        make_issue(2, now - timedelta(days=10), closed=now - timedelta(days=6)),
        make_issue(3, now - timedelta(days=9), pr=True, closed=now - timedelta(days=8), merged=now - timedelta(days=8)),
    )
    cli.main(["o/r"])
    result = server.get_repo_metrics("O", "R")  # GitHub names are case-insensitive
    json.dumps(result)
    del result["data_as_of"]
    assert result == {
        "name": "o/r",
        "stars": 42,
        "open_issues": 1,
        "open_prs": 0,
        "issues_opened_90d": 1,
        "issues_closed_90d": 1,
        "prs_merged_90d": 1,
        "median_days_to_close_issue_90d": 4.0,
    }


def test_weekly_tool(github):
    github.add(make_issue(1, T0))
    cli.main(["o/r"])
    result = server.get_weekly_activity("o", "r", weeks=2)
    json.dumps(result)
    assert len(result) == 2
    assert result[0]["week_start"] > result[1]["week_start"]
    assert [w["is_partial_week"] for w in result] == [True, False]
    assert len(server.get_weekly_activity("o", "r", weeks=-1)) == 1


def test_tools_explain_missing_data(github):
    with pytest.raises(warehouse.WarehouseError, match="python -m pipeline"):
        server.get_repo_metrics("o", "r")
    github.add(make_issue(1))
    cli.main(["o/r"])
    for tool in (server.get_repo_metrics, server.get_weekly_activity):
        with pytest.raises(warehouse.WarehouseError, match="o/other is not in the warehouse"):
            tool("o", "other")
