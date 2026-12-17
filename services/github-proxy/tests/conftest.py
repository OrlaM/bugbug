import json
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from github_proxy.config import Settings
from github_proxy.main import create_app

# Placeholders, never real credentials.
STATIC_TOKEN = "static-token-placeholder-0123456789"
MINTED_TOKEN = "minted-token-placeholder-0123456789"
CALLER_ID_TOKEN = "google-id-token-placeholder-0123456789"


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Unread(httpx.AsyncByteStream):
    def __init__(self, content: bytes) -> None:
        self._content = content

    async def __aiter__(self):
        if self._content:
            yield self._content


class FakeGitHub:
    """A mocked GitHub: records every request and answers from ``routes``.

    ``routes`` maps (method, host, path) to a function of the request. Anything
    else is a 404, as GitHub would.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[
            tuple[str, str, str], Callable[[httpx.Request], httpx.Response]
        ] = {}
        self.minted = 0
        self.repositories: list[dict] = []

    def route(self, method: str, host: str, path: str, response) -> None:
        self.routes[(method, host, path)] = (
            response if callable(response) else lambda _request: response
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.host, request.url.path)
        if key in self.routes:
            response = self.routes[key](request)
        else:
            response = httpx.Response(404, json={"message": "Not Found"})
        # A Response built from bytes is read at once, but a real one streams,
        # and the proxy streams it back: hand over an unread stream instead.
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            # The bytes as built, not .content, which undoes Content-Encoding.
            stream=_Unread(b"".join(response.stream)),
        )

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def upstream(self, host: str = "api.github.com") -> list[httpx.Request]:
        """Requests that went to ``host``, other than token minting."""
        return [
            r
            for r in self.requests
            if r.url.host == host and not r.url.path.startswith("/app/")
        ]

    def mint_with(
        self,
        clock: Clock,
        *,
        lifetime: float = 3600,
        repositories: list[dict] | None = None,
        permissions: dict | None = None,
        selection: str = "selected",
        installation_id: int = 42,
    ) -> None:
        """Answer token mints with a new token each time, valid ``lifetime`` seconds."""

        def mint(request: httpx.Request) -> httpx.Response:
            self.minted += 1
            expires = datetime.fromtimestamp(clock() + lifetime, tz=UTC)
            body = json.loads(request.content)
            self.repositories = (
                repositories
                if repositories is not None
                else [
                    {
                        "full_name": f"mozilla-mobile/{name}",
                        "private": False,
                        "visibility": "public",
                    }
                    for name in body["repositories"]
                ]
            )
            return httpx.Response(
                201,
                json={
                    "token": f"{MINTED_TOKEN}-{self.minted}",
                    "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "permissions": permissions
                    if permissions is not None
                    else body["permissions"],
                    "repository_selection": selection,
                    "repositories": self.repositories,
                },
            )

        def list_repositories(request: httpx.Request) -> httpx.Response:
            page = int(request.url.params.get("page", 1))
            size = min(int(request.url.params.get("per_page", 30)), 100)
            return httpx.Response(
                200,
                json={
                    "total_count": len(self.repositories),
                    "repositories": self.repositories[(page - 1) * size : page * size],
                },
            )

        self.route(
            "GET", "api.github.com", "/installation/repositories", list_repositories
        )
        self.route(
            "POST",
            "api.github.com",
            f"/app/installations/{installation_id}/access_tokens",
            mint,
        )
        self.route(
            "DELETE", "api.github.com", "/installation/token", httpx.Response(204)
        )


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(scope="session")
def private_key_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


@pytest.fixture
def static_settings() -> Settings:
    return Settings(token_source="static", static_token=STATIC_TOKEN)


@pytest.fixture
def app_settings(private_key_pem: str) -> Settings:
    return Settings(
        token_source="app",
        app_id=1234,
        app_installation_id=42,
        app_private_key=private_key_pem,
        repos="mozilla-mobile/firefox-ios",
    )


@pytest.fixture
def make_client(github: FakeGitHub, clock: Clock):
    clients = []

    def make(settings: Settings, monotonic: Clock | None = None) -> TestClient:
        app = create_app(
            settings,
            transport=github.transport,
            clock=clock,
            monotonic=monotonic or Clock(0.0),
        )
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client, static_settings: Settings) -> TestClient:
    return make_client(static_settings)
