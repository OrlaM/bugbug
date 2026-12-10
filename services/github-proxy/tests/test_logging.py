import logging

import httpx
from conftest import CALLER_ID_TOKEN, MINTED_TOKEN, STATIC_TOKEN


def test_every_request_is_logged(client, github, caplog):
    github.route("GET", "api.github.com", "/repos/o/r", httpx.Response(200, json={}))
    with caplog.at_level(logging.INFO, logger="github_proxy"):
        client.get("/api/v3/repos/o/r?secret=query-placeholder")
        client.post("/api/v3/repos/o/r/issues")

    lines = [r.getMessage() for r in caplog.records if r.name == "github_proxy.main"]
    assert len(lines) == 2
    get, post = lines
    assert get.startswith("GET /api/v3/repos/o/r 200 ")
    assert "ms caller=testclient" in get
    assert post.startswith("POST /api/v3/repos/o/r/issues 405 ")
    # The query string isn't logged.
    assert "query-placeholder" not in caplog.text


def test_caller_is_the_address_added_by_the_front_end(client, github, caplog):
    with caplog.at_level(logging.INFO, logger="github_proxy"):
        client.get("/health", headers={"X-Forwarded-For": "6.6.6.6, 10.1.2.3"})
    assert "caller=10.1.2.3" in caplog.text


def test_tokens_are_never_logged(make_client, github, clock, app_settings, caplog):
    github.mint_with(clock)
    statuses = iter([200, 401, 200])
    github.route(
        "GET",
        "api.github.com",
        "/repos/o/r",
        lambda request: httpx.Response(next(statuses), json={}),
    )
    github.route(
        "POST",
        "api.github.com",
        "/graphql",
        lambda request: httpx.Response(200, json={"data": {}}),
    )
    with caplog.at_level(logging.DEBUG):
        client = make_client(app_settings)
        auth = {"Authorization": f"Bearer {CALLER_ID_TOKEN}"}
        client.get("/api/v3/repos/o/r", headers=auth)
        client.get("/api/v3/repos/o/r", headers=auth)
        client.get("/api/v3/repos/o/r", headers=auth)
        client.post("/api/graphql", json={"query": "{ a }"}, headers=auth)
        client.post("/api/graphql", json={"query": "mutation { a }"}, headers=auth)

    assert github.minted == 2
    assert MINTED_TOKEN not in caplog.text
    assert CALLER_ID_TOKEN not in caplog.text
    assert app_settings.app_private_key.get_secret_value() not in caplog.text
    assert "BEGIN PRIVATE KEY" not in caplog.text


def test_static_token_is_never_logged(client, github, caplog):
    def fail(request):
        raise httpx.ConnectError(f"failed with {request.headers['authorization']}")

    github.route("GET", "api.github.com", "/repos/o/r", httpx.Response(200, json={}))
    github.route("GET", "api.github.com", "/repos/o/broken", fail)
    with caplog.at_level(logging.DEBUG):
        client.get("/api/v3/repos/o/r")
        client.get("/api/v3/repos/o/broken")
    assert STATIC_TOKEN not in caplog.text
