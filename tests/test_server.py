import asyncio

import httpx
import pytest

import github_client
import server


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Make backoff instant and record the requested delays."""
    delays: list[float] = []

    async def fake_sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return delays


@pytest.fixture
def mock_github(monkeypatch):
    """Install a client backed by a handler function; returns the call log."""

    def install(handler):
        calls: list[httpx.Request] = []

        def wrapped(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return handler(request, len(calls))

        client = httpx.AsyncClient(base_url=github_client.API, transport=httpx.MockTransport(wrapped))
        monkeypatch.setattr(github_client, "_client", client)
        return calls

    return install


REPO = {
    "full_name": "octocat/hello",
    "stargazers_count": 42,
    "open_issues_count": 7,
    "html_url": "https://github.com/octocat/hello",
}


def issue(n, pr=False):
    d = {"number": n, "title": f"t{n}", "html_url": f"https://github.com/o/r/issues/{n}"}
    if pr:
        d["pull_request"] = {}
    return d


# --- get_repo_info -----------------------------------------------------------


async def test_get_repo_info(mock_github):
    mock_github(lambda req, n: httpx.Response(200, json=REPO))
    assert await server.get_repo_info("octocat", "hello") == {
        "name": "octocat/hello",
        "stars": 42,
        "open_issues_and_prs": 7,
        "url": "https://github.com/octocat/hello",
    }


async def test_not_found_is_not_retried(mock_github):
    calls = mock_github(lambda req, n: httpx.Response(404))
    with pytest.raises(github_client.GitHubError, match="Not found") as exc:
        await server.get_repo_info("octocat", "nope")
    assert exc.value.status == 404
    assert len(calls) == 1


@pytest.mark.parametrize("owner,repo", [("-bad", "r"), ("o/x", "r"), ("o", ".."), ("o", "a b"), ("", "r")])
async def test_invalid_names_rejected_without_request(mock_github, owner, repo):
    calls = mock_github(lambda req, n: httpx.Response(200, json=REPO))
    with pytest.raises(ValueError):
        await server.get_repo_info(owner, repo)
    assert calls == []


# --- retry / error handling --------------------------------------------------


async def test_retries_5xx_then_succeeds(mock_github, no_sleep):
    calls = mock_github(lambda req, n: httpx.Response(503) if n < 3 else httpx.Response(200, json=REPO))
    result = await server.get_repo_info("octocat", "hello")
    assert result["stars"] == 42
    assert len(calls) == 3
    assert no_sleep == [1, 2]  # exponential backoff


async def test_gives_up_after_max_attempts(mock_github):
    calls = mock_github(lambda req, n: httpx.Response(500))
    with pytest.raises(github_client.GitHubError, match="failed after 3 attempts"):
        await server.get_repo_info("octocat", "hello")
    assert len(calls) == 3


async def test_retries_network_errors(mock_github):
    def handler(req, n):
        if n == 1:
            raise httpx.ConnectError("boom")
        return httpx.Response(200, json=REPO)

    calls = mock_github(handler)
    assert (await server.get_repo_info("octocat", "hello"))["name"] == "octocat/hello"
    assert len(calls) == 2


async def test_unauthorized_fails_fast(mock_github):
    calls = mock_github(lambda req, n: httpx.Response(401))
    with pytest.raises(github_client.GitHubError, match="GITHUB_TOKEN"):
        await server.get_repo_info("octocat", "hello")
    assert len(calls) == 1


async def test_long_rate_limit_is_reported_not_slept(mock_github, no_sleep, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    calls = mock_github(lambda req, n: httpx.Response(403, headers={"retry-after": "3000"}))
    with pytest.raises(github_client.GitHubError, match="rate limit") as exc:
        await server.get_repo_info("octocat", "hello")
    assert "GITHUB_TOKEN" in str(exc.value)
    assert len(calls) == 1
    assert no_sleep == []


async def test_short_rate_limit_is_waited_out(mock_github, no_sleep):
    calls = mock_github(
        lambda req, n: httpx.Response(429, headers={"retry-after": "2"}) if n == 1 else httpx.Response(200, json=REPO)
    )
    await server.get_repo_info("octocat", "hello")
    assert len(calls) == 2
    assert no_sleep == [2.0]


async def test_plain_403_fails_fast(mock_github):
    calls = mock_github(lambda req, n: httpx.Response(403))
    with pytest.raises(github_client.GitHubError, match="403"):
        await server.get_repo_info("octocat", "hello")
    assert len(calls) == 1


# --- list_open_issues --------------------------------------------------------


async def test_issues_filter_out_pull_requests(mock_github):
    mock_github(lambda req, n: httpx.Response(200, json=[issue(1), issue(2, pr=True), issue(3)]))
    result = await server.list_open_issues("o", "r", limit=5)
    assert [i["number"] for i in result] == [1, 3]
    assert result[0]["url"].endswith("/issues/1")


async def test_issues_pages_until_limit_reached(mock_github):
    # Page 1 is all PRs; the real issues only appear on page 2.
    def handler(req, n):
        page = int(req.url.params["page"])
        if page == 1:
            return httpx.Response(200, json=[issue(i, pr=True) for i in range(server.PAGE_SIZE)])
        return httpx.Response(200, json=[issue(100), issue(101), issue(102)])

    calls = mock_github(handler)
    result = await server.list_open_issues("o", "r", limit=2)
    assert [i["number"] for i in result] == [100, 101]
    assert len(calls) == 2


async def test_issues_limit_is_clamped(mock_github):
    mock_github(lambda req, n: httpx.Response(200, json=[issue(i) for i in range(server.PAGE_SIZE)]))
    assert len(await server.list_open_issues("o", "r", limit=1000)) == server.MAX_LIMIT
    assert len(await server.list_open_issues("o", "r", limit=-5)) == 1


async def test_issues_stops_on_short_page(mock_github):
    calls = mock_github(lambda req, n: httpx.Response(200, json=[issue(1)]))
    assert len(await server.list_open_issues("o", "r", limit=10)) == 1
    assert len(calls) == 1


async def test_issues_page_cap(mock_github):
    calls = mock_github(lambda req, n: httpx.Response(200, json=[issue(i, pr=True) for i in range(server.PAGE_SIZE)]))
    assert await server.list_open_issues("o", "r") == []
    assert len(calls) == server.MAX_PAGES
