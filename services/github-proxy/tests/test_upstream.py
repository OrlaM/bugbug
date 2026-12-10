"""GITHUB_PROXY_API_URL and GITHUB_PROXY_RAW_URL, for tests against a stub."""

import json

import httpx
import pytest
from conftest import STATIC_TOKEN
from github_proxy.config import Settings
from github_proxy.tokens import AppTokenProvider

STUB_API = "http://stub:9000"
STUB_RAW = "http://stub-raw:9001/files/"


@pytest.fixture
def stub_settings() -> Settings:
    return Settings(static_token=STATIC_TOKEN, api_url=STUB_API, raw_url=STUB_RAW)


def test_requests_go_to_the_overridden_upstreams(make_client, github, stub_settings):
    github.route("GET", "stub", "/repos/o/r", httpx.Response(200, json={}))
    github.route("POST", "stub", "/graphql", httpx.Response(200, json={"data": {}}))
    github.route(
        "GET", "stub-raw", "/files/o/r/main/a.txt", httpx.Response(200, content=b"a")
    )
    client = make_client(stub_settings)
    client.get(
        "/api/v3/repos/o/r?page=2",
        headers={"Authorization": "Bearer caller-placeholder"},
    )
    client.post("/api/graphql", json={"query": "{ a }"})
    client.get("/raw/o/r/main/a.txt")

    assert [str(r.url) for r in github.requests] == [
        "http://stub:9000/repos/o/r?page=2",
        "http://stub:9000/graphql",
        "http://stub-raw:9001/files/o/r/main/a.txt",
    ]
    for request in github.requests:
        assert request.headers["authorization"] == f"Bearer {STATIC_TOKEN}"


def test_writes_still_never_reach_the_stub(make_client, github, stub_settings):
    client = make_client(stub_settings)
    assert client.post("/api/v3/repos/o/r/issues").status_code == 405
    assert (
        client.post("/api/graphql", json={"query": "mutation { a }"}).status_code == 400
    )
    assert github.requests == []


def test_rewrite_follows_the_overridden_upstreams(make_client, github, stub_settings):
    github.route(
        "GET",
        "stub",
        "/repos/o/r/issues",
        httpx.Response(
            200,
            json=[],
            headers={"Link": '<http://stub:9000/repos/o/r/issues?page=2>; rel="next"'},
        ),
    )
    github.route(
        "GET",
        "stub",
        "/repos/o/r/readme",
        httpx.Response(
            302, headers={"Location": "http://stub-raw:9001/files/o/r/main/README.md"}
        ),
    )
    client = make_client(stub_settings)
    assert client.get("/api/v3/repos/o/r/issues").headers["link"] == (
        '<http://testserver/api/v3/repos/o/r/issues?page=2>; rel="next"'
    )
    response = client.get("/api/v3/repos/o/r/readme", follow_redirects=False)
    assert response.headers["location"] == "http://testserver/raw/o/r/main/README.md"


def test_minting_uses_the_overridden_api(make_client, github, clock, private_key_pem):
    github.mint_with(clock, lifetime=30)
    # mint_with registers GitHub's host; serve the same answers from the stub.
    for (method, _host, path), handler in list(github.routes.items()):
        github.routes[(method, "stub", path)] = handler
    github.route("GET", "stub", "/repos/o/r", httpx.Response(200, json={}))
    client = make_client(
        Settings(
            token_source="app",
            app_id=1234,
            app_installation_id=42,
            app_private_key=private_key_pem,
            api_url=STUB_API,
            # Refresh within seconds: tokens live 30s, refreshed 20s early.
            token_refresh_margin_seconds=20,
        )
    )
    client.get("/api/v3/repos/o/r")
    clock.now += 5
    client.get("/api/v3/repos/o/r")
    clock.now += 6
    client.get("/api/v3/repos/o/r")

    mints = [r for r in github.requests if r.url.path.endswith("/access_tokens")]
    assert [str(r.url) for r in mints] == [
        "http://stub:9000/app/installations/42/access_tokens"
    ] * 2
    reads = [r for r in github.requests if r.url.path == "/repos/o/r"]
    assert [r.headers["authorization"][-2:] for r in reads] == ["-1", "-1", "-2"]
    assert all(r.url.host == "stub" for r in github.requests)


async def test_mint_body_is_unchanged_by_the_override(github, clock, private_key_pem):
    github.mint_with(clock)
    for (method, _host, path), handler in list(github.routes.items()):
        github.routes[(method, "stub", path)] = handler
    provider = AppTokenProvider(
        app_id=1,
        installation_id=42,
        private_key=private_key_pem,
        owner="mozilla-mobile",
        repos=["firefox-ios"],
        client=httpx.AsyncClient(transport=github.transport),
        api_url=STUB_API + "/",
        clock=clock,
    )
    await provider.get_token()
    [mint] = github.requests
    assert str(mint.url) == "http://stub:9000/app/installations/42/access_tokens"
    assert json.loads(mint.content)["repositories"] == ["firefox-ios"]
