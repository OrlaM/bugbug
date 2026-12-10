import httpx
import pytest
from conftest import CALLER_ID_TOKEN, STATIC_TOKEN
from github_proxy.config import Settings


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_get_is_forwarded_with_the_proxy_token(client, github):
    github.route(
        "GET",
        "api.github.com",
        "/repos/mozilla-mobile/firefox-ios/pulls/1",
        httpx.Response(200, json={"number": 1}),
    )
    response = client.get(
        "/api/v3/repos/mozilla-mobile/firefox-ios/pulls/1",
        headers={"Accept": "application/vnd.github+json"},
    )
    assert response.status_code == 200
    assert response.json() == {"number": 1}
    [upstream] = github.upstream()
    assert str(upstream.url) == (
        "https://api.github.com/repos/mozilla-mobile/firefox-ios/pulls/1"
    )
    assert upstream.headers["authorization"] == f"Bearer {STATIC_TOKEN}"
    assert upstream.headers["accept"] == "application/vnd.github+json"


def test_query_string_and_encoding_are_kept(client, github):
    github.route(
        "GET",
        "api.github.com",
        "/repos/o/r/contents/a b.txt",
        httpx.Response(200, json={}),
    )
    client.get("/api/v3/repos/o/r/contents/a%20b.txt?ref=main&per_page=5")
    [upstream] = github.upstream()
    assert upstream.url.raw_path == b"/repos/o/r/contents/a%20b.txt?ref=main&per_page=5"


def test_head_is_allowed(client, github):
    github.route("HEAD", "api.github.com", "/repos/o/r", httpx.Response(200))
    assert client.head("/api/v3/repos/o/r").status_code == 200
    assert [r.method for r in github.upstream()] == ["HEAD"]


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_writes_are_rejected(client, github, method):
    response = client.request(method, "/api/v3/repos/o/r/issues", json={"title": "x"})
    assert response.status_code == 405
    assert response.headers["allow"] == "GET, HEAD"
    assert github.requests == []


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_raw_writes_are_rejected(client, github, method):
    response = client.request(method, "/raw/o/r/main/README.md")
    assert response.status_code == 405
    assert github.requests == []


def test_incoming_authorization_is_never_forwarded(client, github):
    github.route("GET", "api.github.com", "/repos/o/r", httpx.Response(200, json={}))
    client.get(
        "/api/v3/repos/o/r",
        headers={
            "Authorization": f"Bearer {CALLER_ID_TOKEN}",
            # A future private-repo header, and other things that must not pass.
            "X-Hackbot-Token": "private-repo-token-placeholder",
            "Cookie": "session=placeholder",
            "Proxy-Authorization": "Basic placeholder",
            "X-Forwarded-For": "10.0.0.1",
        },
    )
    [upstream] = github.upstream()
    assert upstream.headers["authorization"] == f"Bearer {STATIC_TOKEN}"
    sent = " ".join(f"{k}: {v}" for k, v in upstream.headers.multi_items())
    assert CALLER_ID_TOKEN not in sent
    for name in ("x-hackbot-token", "cookie", "proxy-authorization", "x-forwarded-for"):
        assert name not in upstream.headers


def test_link_and_location_point_back_at_the_proxy(client, github):
    github.route(
        "GET",
        "api.github.com",
        "/repos/o/r/issues",
        httpx.Response(
            200,
            json=[],
            headers={
                "Link": (
                    '<https://api.github.com/repositories/1/issues?page=2>; rel="next", '
                    '<https://api.github.com/repositories/1/issues?page=5>; rel="last"'
                )
            },
        ),
    )
    github.route(
        "GET",
        "api.github.com",
        "/repos/old/name",
        httpx.Response(
            301, headers={"Location": "https://api.github.com/repositories/1"}
        ),
    )
    github.route(
        "GET",
        "api.github.com",
        "/repos/o/r/readme",
        httpx.Response(
            302,
            headers={
                "Location": "https://raw.githubusercontent.com/o/r/main/README.md"
            },
        ),
    )

    response = client.get("/api/v3/repos/o/r/issues")
    assert response.headers["link"] == (
        '<http://testserver/api/v3/repositories/1/issues?page=2>; rel="next", '
        '<http://testserver/api/v3/repositories/1/issues?page=5>; rel="last"'
    )

    response = client.get("/api/v3/repos/old/name", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == "http://testserver/api/v3/repositories/1"

    response = client.get("/api/v3/repos/o/r/readme", follow_redirects=False)
    assert response.headers["location"] == ("http://testserver/raw/o/r/main/README.md")


def test_rewrite_uses_the_configured_public_url(make_client, github):
    client = make_client(
        Settings(
            static_token=STATIC_TOKEN,
            public_url="https://github-proxy.example.run.app/",
        )
    )
    github.route(
        "GET",
        "api.github.com",
        "/repos/o/r/pulls",
        httpx.Response(
            200,
            json=[],
            headers={
                "Link": '<https://api.github.com/repos/o/r/pulls?page=2>; rel="next"'
            },
        ),
    )
    response = client.get("/api/v3/repos/o/r/pulls")
    assert response.headers["link"] == (
        '<https://github-proxy.example.run.app/api/v3/repos/o/r/pulls?page=2>; rel="next"'
    )


def test_rewrite_follows_x_forwarded_proto(client, github):
    github.route(
        "GET",
        "api.github.com",
        "/repositories/1",
        httpx.Response(302, headers={"Location": "https://api.github.com/x"}),
    )
    response = client.get(
        "/api/v3/repositories/1",
        headers={"X-Forwarded-Proto": "https", "Host": "proxy.internal"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "https://proxy.internal/api/v3/x"


def test_other_redirects_are_left_alone(client, github):
    github.route(
        "GET",
        "api.github.com",
        "/repos/o/r/tarball/main",
        httpx.Response(
            302, headers={"Location": "https://codeload.github.com/o/r/tar.gz/main"}
        ),
    )
    response = client.get("/api/v3/repos/o/r/tarball/main", follow_redirects=False)
    assert response.headers["location"] == "https://codeload.github.com/o/r/tar.gz/main"


def test_raw_route(client, github):
    github.route(
        "GET",
        "raw.githubusercontent.com",
        "/mozilla-mobile/firefox-ios/main/firefox-ios/Client/AppDelegate.swift",
        httpx.Response(200, content=b"import UIKit\n"),
    )
    response = client.get(
        "/raw/mozilla-mobile/firefox-ios/main/firefox-ios/Client/AppDelegate.swift"
    )
    assert response.status_code == 200
    assert response.content == b"import UIKit\n"
    [upstream] = github.upstream("raw.githubusercontent.com")
    assert upstream.headers["authorization"] == f"Bearer {STATIC_TOKEN}"


def test_raw_needs_owner_repo_ref_and_path(client, github):
    assert client.get("/raw/o/r/main").status_code == 404
    assert github.requests == []


@pytest.mark.parametrize(
    "path", ["/api/uploads/repos/o/r/releases/1/assets", "/api/uploads"]
)
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_uploads_are_blocked(client, github, path, method):
    assert client.request(method, path).status_code == 403
    assert github.requests == []


@pytest.mark.parametrize(
    "path",
    [
        "/api/v3/graphql",
        "/api/v3/graphql?query=%7Bviewer%7Blogin%7D%7D",
        "/api/v3/GraphQL",
        "/api/v3/%67raphql",
    ],
)
def test_graphql_through_rest_is_refused(client, github, path):
    assert client.get(path).status_code in (400, 404)
    assert github.requests == []


@pytest.mark.parametrize(
    "path",
    [
        "/api/v3/repos/o/r/%2e%2e/%2e%2e/graphql",
        "/api/v3/repos/%2E%2E/x",
        "/raw/o/r/main/%2e%2e/%2e%2e/x/y/z",
        "/api/%763/repos/o/r",
        "/api/v3/repos/o/r%5c..%5cx",
    ],
)
def test_path_tricks_are_refused(client, github, path):
    assert client.get(path).status_code in (400, 404)
    assert github.requests == []


def test_unknown_routes_are_404(client, github):
    assert client.get("/repos/o/r").status_code == 404
    assert client.get("/api/v4/repos/o/r").status_code == 404
    assert github.requests == []


def test_upstream_failure_is_a_502(client, github):
    def fail(request):
        raise httpx.ConnectError("boom")

    github.route("GET", "api.github.com", "/repos/o/r", fail)
    response = client.get("/api/v3/repos/o/r")
    assert response.status_code == 502


def test_response_cookies_and_hop_by_hop_headers_are_dropped(client, github):
    github.route(
        "GET",
        "api.github.com",
        "/repos/o/r",
        httpx.Response(
            200,
            json={},
            headers={
                "Set-Cookie": "a=b",
                "Connection": "close",
                "ETag": '"abc"',
                "X-RateLimit-Remaining": "4999",
            },
        ),
    )
    response = client.get("/api/v3/repos/o/r")
    assert "set-cookie" not in response.headers
    assert response.headers["etag"] == '"abc"'
    assert response.headers["x-ratelimit-remaining"] == "4999"


def test_accept_encoding_defaults_to_identity(client, github):
    github.route("GET", "api.github.com", "/repos/o/r", httpx.Response(200, json={}))
    # The test client sends its own by default.
    del client.headers["accept-encoding"]
    client.get("/api/v3/repos/o/r")
    client.get("/api/v3/repos/o/r", headers={"Accept-Encoding": "gzip"})
    first, second = github.upstream()
    assert first.headers["accept-encoding"] == "identity"
    assert second.headers["accept-encoding"] == "gzip"


def test_compressed_bodies_pass_through_untouched(client, github):
    import gzip

    payload = gzip.compress(b'{"number": 1}')
    github.route(
        "GET",
        "api.github.com",
        "/repos/o/r/pulls/1",
        httpx.Response(
            200,
            content=payload,
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
        ),
    )
    response = client.get(
        "/api/v3/repos/o/r/pulls/1", headers={"Accept-Encoding": "gzip"}
    )
    assert response.headers["content-encoding"] == "gzip"
    assert response.json() == {"number": 1}


def test_invalid_raw_path_is_refused(client, github):
    assert client.get("/raw/o/r/main/%2e%2e/x").status_code == 400
    assert github.requests == []
