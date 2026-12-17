import json

import httpx
import jwt
import pytest
from conftest import MINTED_TOKEN, STATIC_TOKEN
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from github_proxy.config import DEFAULT_APP_PERMISSIONS, Settings
from github_proxy.tokens import AppTokenProvider, TokenError


def mint_requests(github):
    return [r for r in github.requests if r.url.path.endswith("/access_tokens")]


def make_provider(github, clock, private_key_pem, **kwargs):
    return AppTokenProvider(
        app_id=1234,
        installation_id=42,
        private_key=private_key_pem,
        owner="mozilla-mobile",
        repos=kwargs.pop("repos", ["firefox-ios"]),
        client=httpx.AsyncClient(transport=github.transport),
        clock=clock,
        **kwargs,
    )


async def test_mint_asks_for_read_only_access_to_the_listed_repos(
    github, clock, private_key_pem
):
    github.mint_with(clock)
    provider = make_provider(github, clock, private_key_pem)
    assert await provider.get_token() == f"{MINTED_TOKEN}-1"

    [mint] = mint_requests(github)
    assert str(mint.url) == "https://api.github.com/app/installations/42/access_tokens"
    assert json.loads(mint.content) == {
        "repositories": ["firefox-ios"],
        "permissions": {
            "contents": "read",
            "pull_requests": "read",
            "issues": "read",
            "metadata": "read",
        },
    }
    # Signed with the App key, by the App, briefly.
    scheme, app_jwt = mint.headers["authorization"].split(" ", 1)
    assert scheme == "Bearer"
    public_key = load_pem_private_key(private_key_pem.encode(), None).public_key()
    claims = jwt.decode(
        app_jwt,
        public_key,
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    )
    assert claims["iss"] == "1234"
    assert claims["exp"] - claims["iat"] <= 600
    assert claims["iat"] <= clock() <= claims["exp"]


async def test_token_is_cached(github, clock, private_key_pem):
    github.mint_with(clock)
    provider = make_provider(github, clock, private_key_pem)
    first = await provider.get_token()
    clock.now += 600
    assert await provider.get_token() == first
    assert github.minted == 1


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/api/v3/repos/mozilla-mobile/firefox-ios/issues", None),
        ("HEAD", "/raw/mozilla-mobile/firefox-ios/main/README.md", None),
        ("POST", "/api/graphql", {"query": "{ viewer { login } }"}),
    ],
)
def test_private_repo_blocks_cached_reads(
    make_client, github, clock, app_settings, method, path, body
):
    repo = {
        "full_name": app_settings.repos[0],
        "private": False,
        "visibility": "public",
    }
    github.mint_with(clock, repositories=[repo])
    github.route("GET", "api.github.com", "/rate_limit", httpx.Response(200, json={}))
    client = make_client(app_settings)
    assert client.get("/api/v3/rate_limit").status_code == 200
    assert client.get("/api/v3/rate_limit").status_code == 200
    repo.update(private=True, visibility="private")
    github.requests.clear()

    assert client.request(method, path, json=body).status_code == 503
    assert [(r.method, r.url.path) for r in github.requests] == [
        ("GET", "/installation/repositories"),
        ("DELETE", "/installation/token"),
    ]
    for request in github.requests:
        assert request.headers["authorization"] == f"Bearer {MINTED_TOKEN}-1"
    repo.update(private=False, visibility="public")
    assert client.get("/api/v3/rate_limit").status_code == 200
    assert github.minted == 2


async def test_cached_token_checks_all_pages(github, clock, private_key_pem):
    github.mint_with(clock)
    provider = make_provider(
        github, clock, private_key_pem, repos=[f"repo-{i}" for i in range(101)]
    )
    token = await provider.get_token()
    assert await provider.get_token() == token
    github.repositories[-1]["visibility"] = "internal"
    with pytest.raises(TokenError, match="aren't public"):
        await provider.get_token()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json={"total_count": 1, "repositories": []}),
        httpx.Response(200, json={"total_count": 1, "repositories": [None]}),
        httpx.Response(
            200,
            json={
                "total_count": 1,
                "repositories": [
                    {"full_name": "mozilla-mobile/firefox-ios", "private": False}
                ],
            },
        ),
    ],
)
async def test_cached_token_requires_confirmed_visibility(
    github, clock, private_key_pem, response
):
    github.mint_with(clock)
    provider = make_provider(github, clock, private_key_pem)
    await provider.get_token()
    github.route("GET", "api.github.com", "/installation/repositories", response)
    with pytest.raises(TokenError):
        await provider.get_token()


async def test_visibility_timeout_blocks_read(github, clock, private_key_pem):
    def timeout(request):
        raise httpx.ReadTimeout("timeout")

    github.mint_with(clock)
    provider = make_provider(github, clock, private_key_pem)
    await provider.get_token()
    github.route("GET", "api.github.com", "/installation/repositories", timeout)
    with pytest.raises(TokenError):
        await provider.get_token()


async def test_visibility_401_forces_remint(github, clock, private_key_pem):
    github.mint_with(clock)
    provider = make_provider(github, clock, private_key_pem)
    token = await provider.get_token()
    github.route(
        "GET", "api.github.com", "/installation/repositories", httpx.Response(401)
    )
    with pytest.raises(TokenError, match="401"):
        await provider.get_token()
    assert await provider.get_token() != token


async def test_invalidation_during_visibility_check_blocks_read(
    github, clock, private_key_pem
):
    github.mint_with(clock)
    provider = make_provider(github, clock, private_key_pem)
    token = await provider.get_token()

    def invalidate(request):
        provider.invalidate(token)
        return httpx.Response(
            200, json={"total_count": 1, "repositories": github.repositories}
        )

    github.route("GET", "api.github.com", "/installation/repositories", invalidate)
    with pytest.raises(TokenError, match="invalidated"):
        await provider.get_token()


async def test_token_is_refreshed_before_it_expires(github, clock, private_key_pem):
    github.mint_with(clock, lifetime=3600)
    provider = make_provider(github, clock, private_key_pem, refresh_margin_seconds=300)
    first = await provider.get_token()

    # Just outside the margin: still the same token.
    clock.now += 3600 - 301
    assert await provider.get_token() == first
    # Inside it, with the token still valid for GitHub: a new one.
    clock.now += 2
    second = await provider.get_token()
    assert second != first
    assert github.minted == 2


async def test_invalidated_token_is_replaced(github, clock, private_key_pem):
    github.mint_with(clock)
    provider = make_provider(github, clock, private_key_pem)
    first = await provider.get_token()
    provider.invalidate("some-other-token")
    assert await provider.get_token() == first
    provider.invalidate(first)
    assert await provider.get_token() != first


@pytest.mark.parametrize(
    "repositories",
    [
        [
            {
                "full_name": "mozilla-mobile/firefox-ios",
                "private": True,
                "visibility": "private",
            }
        ],
        [
            {
                "full_name": "mozilla-mobile/firefox-ios",
                "private": False,
                "visibility": "internal",
            }
        ],
        [{"full_name": "mozilla-mobile/firefox-ios"}],
    ],
)
async def test_non_public_repos_are_refused_at_mint_time(
    github, clock, private_key_pem, repositories
):
    github.mint_with(clock, repositories=repositories)
    provider = make_provider(github, clock, private_key_pem)
    with pytest.raises(TokenError, match="aren't public"):
        await provider.get_token()
    # The refused token was revoked, with itself, and never handed out.
    [revoke] = [r for r in github.requests if r.method == "DELETE"]
    assert revoke.url.path == "/installation/token"
    assert revoke.headers["authorization"] == f"Bearer {MINTED_TOKEN}-1"


async def test_one_private_repo_among_several_refuses_them_all(
    github, clock, private_key_pem
):
    github.mint_with(
        clock,
        repositories=[
            {
                "full_name": "mozilla-mobile/firefox-ios",
                "private": False,
                "visibility": "public",
            },
            {
                "full_name": "mozilla-mobile/secret",
                "private": True,
                "visibility": "private",
            },
        ],
    )
    provider = make_provider(
        github, clock, private_key_pem, repos=["firefox-ios", "secret"]
    )
    with pytest.raises(TokenError, match="mozilla-mobile/secret"):
        await provider.get_token()


async def test_whole_installation_tokens_are_refused(github, clock, private_key_pem):
    github.mint_with(clock, selection="all")
    provider = make_provider(github, clock, private_key_pem)
    with pytest.raises(TokenError, match="selected repos"):
        await provider.get_token()
    assert any(r.method == "DELETE" for r in github.requests)


async def test_unrequested_repos_are_refused(github, clock, private_key_pem):
    github.mint_with(
        clock,
        repositories=[
            {
                "full_name": "mozilla-mobile/firefox-ios",
                "private": False,
                "visibility": "public",
            },
            {
                "full_name": "mozilla-mobile/other",
                "private": False,
                "visibility": "public",
            },
        ],
    )
    provider = make_provider(github, clock, private_key_pem)
    with pytest.raises(TokenError, match="don't match"):
        await provider.get_token()


@pytest.mark.parametrize(
    "permissions",
    [
        {**DEFAULT_APP_PERMISSIONS, "contents": "write"},
        {**DEFAULT_APP_PERMISSIONS, "administration": "read"},
    ],
)
async def test_more_than_read_only_is_refused(
    github, clock, private_key_pem, permissions
):
    github.mint_with(clock, permissions=permissions)
    provider = make_provider(github, clock, private_key_pem)
    with pytest.raises(TokenError, match="read-only"):
        await provider.get_token()


async def test_mint_failure(github, clock, private_key_pem):
    github.route(
        "POST",
        "api.github.com",
        "/app/installations/42/access_tokens",
        httpx.Response(422, json={"message": "permissions not granted"}),
    )
    provider = make_provider(github, clock, private_key_pem)
    with pytest.raises(TokenError, match="422"):
        await provider.get_token()


def test_proxy_uses_minted_token(make_client, github, clock, app_settings):
    github.mint_with(clock)
    github.route("GET", "api.github.com", "/repos/o/r", httpx.Response(200, json={}))
    client = make_client(app_settings)
    client.get("/api/v3/repos/o/r")
    client.get("/api/v3/repos/o/r")
    assert [r.url.path for r in github.upstream()] == [
        "/repos/o/r",
        "/installation/repositories",
        "/repos/o/r",
    ]
    upstream = github.upstream()
    assert [r.headers["authorization"] for r in upstream] == [
        f"Bearer {MINTED_TOKEN}-1"
    ] * 3
    assert github.minted == 1


def test_proxy_refreshes_the_token_before_expiry(
    make_client, github, clock, app_settings
):
    github.mint_with(clock, lifetime=3600)
    github.route("GET", "api.github.com", "/repos/o/r", httpx.Response(200, json={}))
    client = make_client(app_settings)
    client.get("/api/v3/repos/o/r")
    clock.now += 3600 - 60
    client.get("/api/v3/repos/o/r")
    assert [r.headers["authorization"] for r in github.upstream()] == [
        f"Bearer {MINTED_TOKEN}-1",
        f"Bearer {MINTED_TOKEN}-2",
    ]


def test_proxy_remints_after_a_401(make_client, github, clock, app_settings):
    github.mint_with(clock)
    statuses = iter([401, 200])
    github.route(
        "GET",
        "api.github.com",
        "/repos/o/r",
        lambda request: httpx.Response(next(statuses), json={}),
    )
    client = make_client(app_settings)
    assert client.get("/api/v3/repos/o/r").status_code == 401
    assert client.get("/api/v3/repos/o/r").status_code == 200
    assert github.minted == 2


def test_proxy_refuses_to_serve_without_a_public_only_token(
    make_client, github, clock, app_settings
):
    github.mint_with(
        clock,
        repositories=[
            {
                "full_name": "mozilla-mobile/firefox-ios",
                "private": True,
                "visibility": "private",
            }
        ],
    )
    client = make_client(app_settings)
    response = client.get("/api/v3/repos/o/r")
    assert response.status_code == 503
    # The read never went out; only the refused token's revocation did.
    assert [(r.method, r.url.path) for r in github.upstream()] == [
        ("DELETE", "/installation/token")
    ]


def test_static_token_source(make_client, github):
    github.route("GET", "api.github.com", "/repos/o/r", httpx.Response(200, json={}))
    client = make_client(Settings(static_token=STATIC_TOKEN))
    client.get("/api/v3/repos/o/r")
    [upstream] = github.upstream()
    assert upstream.headers["authorization"] == f"Bearer {STATIC_TOKEN}"
    assert mint_requests(github) == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(201, content=b"not json"),
        httpx.Response(201, json=["not", "an", "object"]),
        httpx.Response(201, json={"expires_at": "2030-01-01T00:00:00Z"}),
    ],
)
async def test_unusable_mint_responses(github, clock, private_key_pem, response):
    github.route(
        "POST", "api.github.com", "/app/installations/42/access_tokens", response
    )
    provider = make_provider(github, clock, private_key_pem)
    with pytest.raises(TokenError, match="minting failed"):
        await provider.get_token()


async def test_bad_expiry_revokes_the_token(github, clock, private_key_pem):
    github.mint_with(clock)
    mint = github.routes[
        ("POST", "api.github.com", "/app/installations/42/access_tokens")
    ]

    def bad_expiry(request):
        response = mint(request)
        body = response.json()
        body["expires_at"] = "soon"
        return httpx.Response(201, json=body)

    github.route(
        "POST", "api.github.com", "/app/installations/42/access_tokens", bad_expiry
    )
    provider = make_provider(github, clock, private_key_pem)
    with pytest.raises(TokenError, match="expires_at"):
        await provider.get_token()
    assert any(r.method == "DELETE" for r in github.requests)


async def test_mint_network_errors(github, clock, private_key_pem):
    def fail(request):
        raise httpx.ConnectError("boom")

    github.route("POST", "api.github.com", "/app/installations/42/access_tokens", fail)
    provider = make_provider(github, clock, private_key_pem)
    with pytest.raises(TokenError, match="ConnectError"):
        await provider.get_token()


async def test_a_failed_revoke_still_refuses(github, clock, private_key_pem):
    github.mint_with(clock, selection="all")

    def fail(request):
        raise httpx.ConnectError("boom")

    github.route("DELETE", "api.github.com", "/installation/token", fail)
    provider = make_provider(github, clock, private_key_pem)
    with pytest.raises(TokenError, match="selected repos"):
        await provider.get_token()


async def test_configured_permissions_are_requested(github, clock, private_key_pem):
    # The App may be installed without Issues: leave it out, and accept the
    # metadata:read every App gets anyway.
    github.mint_with(
        clock,
        permissions={"contents": "read", "pull_requests": "read", "metadata": "read"},
    )
    provider = make_provider(
        github,
        clock,
        private_key_pem,
        permissions={"contents": "read", "pull_requests": "read"},
    )
    await provider.get_token()
    [mint] = mint_requests(github)
    assert json.loads(mint.content)["permissions"] == {
        "contents": "read",
        "pull_requests": "read",
    }


async def test_unrequested_permissions_are_refused(github, clock, private_key_pem):
    github.mint_with(clock, permissions={**DEFAULT_APP_PERMISSIONS})
    provider = make_provider(
        github, clock, private_key_pem, permissions={"contents": "read"}
    )
    with pytest.raises(TokenError, match="issues"):
        await provider.get_token()


def test_write_permissions_are_never_requested(github, clock, private_key_pem):
    with pytest.raises(ValueError, match="read-only"):
        make_provider(github, clock, private_key_pem, permissions={"contents": "write"})


def not_granted(request):
    return httpx.Response(
        422,
        json={
            "message": "The permissions requested are not granted to this installation."
        },
    )


async def test_a_missing_app_permission_is_named(github, clock, private_key_pem):
    github.route(
        "POST", "api.github.com", "/app/installations/42/access_tokens", not_granted
    )
    github.route(
        "GET",
        "api.github.com",
        "/app/installations/42",
        httpx.Response(
            200,
            json={
                "permissions": {
                    "contents": "read",
                    "metadata": "read",
                    "pull_requests": "read",
                }
            },
        ),
    )
    provider = make_provider(github, clock, private_key_pem)
    with pytest.raises(TokenError) as e:
        await provider.get_token()
    message = str(e.value)
    assert "doesn't grant issues:read" in message
    assert "contents:read, metadata:read, pull_requests:read" in message
    assert "GITHUB_PROXY_APP_PERMISSIONS" in message
    # The installation was looked up with the App JWT.
    [lookup] = [r for r in github.requests if r.method == "GET"]
    assert lookup.headers["authorization"].startswith("Bearer ey")


async def test_missing_permission_without_installation_details(
    github, clock, private_key_pem
):
    github.route(
        "POST", "api.github.com", "/app/installations/42/access_tokens", not_granted
    )
    provider = make_provider(github, clock, private_key_pem)
    with pytest.raises(TokenError) as e:
        await provider.get_token()
    message = str(e.value)
    assert "422 (The permissions requested are not granted" in message
    assert (
        "requested contents:read, issues:read, metadata:read, pull_requests:read"
        in message
    )


def test_proxy_logs_the_missing_permission(
    make_client, github, clock, app_settings, caplog
):
    github.route(
        "POST", "api.github.com", "/app/installations/42/access_tokens", not_granted
    )
    github.route(
        "GET",
        "api.github.com",
        "/app/installations/42",
        httpx.Response(200, json={"permissions": {"contents": "read"}}),
    )
    client = make_client(app_settings)
    assert client.get("/api/v3/repos/o/r").status_code == 503
    assert "doesn't grant issues:read, metadata:read, pull_requests:read" in caplog.text
