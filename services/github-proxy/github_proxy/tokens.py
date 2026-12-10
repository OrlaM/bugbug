"""Where the proxy's GitHub token comes from.

``static``: a personal token from the environment, until the App key exists.

``app``: installation tokens minted from the GitHub App key. Each is restricted
to the configured repositories and to read-only permissions, so GitHub itself
refuses anything else; it's the main safeguard, ahead of the proxy's own
checks. A whole-installation token is never requested or used.

Nothing here logs a token or the key.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

import httpx
import jwt

from github_proxy.config import Settings

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"

# Exactly what a minted token may do. GitHub refuses to mint if the App lacks
# one of these, and the response is checked to grant nothing more.
READ_ONLY_PERMISSIONS = {
    "contents": "read",
    "issues": "read",
    "metadata": "read",
    "pull_requests": "read",
}


class TokenError(Exception):
    """No usable token. The message is safe to log: it never holds a token."""


class TokenProvider(Protocol):
    async def get_token(self) -> str: ...

    def invalidate(self, token: str) -> None:
        """Forget ``token`` if it's the cached one, e.g. after GitHub rejected it."""


class StaticTokenProvider:
    def __init__(self, token: str) -> None:
        self._token = token

    async def get_token(self) -> str:
        return self._token

    def invalidate(self, token: str) -> None:
        # Nothing to refresh it from.
        pass


class AppTokenProvider:
    def __init__(
        self,
        *,
        app_id: int,
        installation_id: int,
        private_key: str,
        owner: str,
        repos: list[str],
        client: httpx.AsyncClient,
        refresh_margin_seconds: float = 300,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._app_id = app_id
        self._installation_id = installation_id
        self._private_key = private_key
        self._owner = owner
        self._repos = repos
        self._client = client
        self._refresh_margin = refresh_margin_seconds
        self._clock = clock
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def get_token(self) -> str:
        if self._fresh():
            assert self._token is not None
            return self._token
        async with self._lock:
            # Another request may have minted one while this one waited.
            if not self._fresh():
                self._token, self._expires_at = await self._mint()
            assert self._token is not None
            return self._token

    def invalidate(self, token: str) -> None:
        if token == self._token:
            self._token = None
            self._expires_at = 0.0

    def _fresh(self) -> bool:
        return (
            self._token is not None
            and self._expires_at - self._clock() > self._refresh_margin
        )

    def _app_jwt(self) -> str:
        now = int(self._clock())
        # Backdated for clock drift; GitHub allows at most 10 minutes ahead.
        payload = {"iat": now - 60, "exp": now + 540, "iss": str(self._app_id)}
        return jwt.encode(payload, self._private_key, algorithm="RS256")

    async def _mint(self) -> tuple[str, float]:
        try:
            response = await self._client.post(
                f"{GITHUB_API}/app/installations/{self._installation_id}/access_tokens",
                headers={
                    "Authorization": f"Bearer {self._app_jwt()}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                json={
                    "repositories": self._repos,
                    "permissions": READ_ONLY_PERMISSIONS,
                },
            )
        except httpx.HTTPError as e:
            raise TokenError(f"minting failed: {type(e).__name__}") from None
        if response.status_code != 201:
            raise TokenError(f"minting failed: GitHub returned {response.status_code}")

        try:
            body = response.json()
        except ValueError:
            raise TokenError("minting failed: GitHub's response isn't JSON") from None
        if not isinstance(body, dict):
            raise TokenError("minting failed: unexpected response from GitHub")
        token = body.get("token")
        if not isinstance(token, str) or not token:
            raise TokenError("minting failed: no token in GitHub's response")
        try:
            self._check_grant(body)
            expires_at = datetime.fromisoformat(body["expires_at"]).timestamp()
        except (TokenError, KeyError, TypeError, ValueError) as e:
            # Never leave a token we won't use alive.
            await self._revoke(token)
            if isinstance(e, TokenError):
                raise
            raise TokenError("minting failed: no usable expires_at") from None

        logger.info(
            "Minted an installation token for %s, expiring %s",
            ", ".join(f"{self._owner}/{name}" for name in self._repos),
            body["expires_at"],
        )
        return token, expires_at

    def _check_grant(self, body: dict) -> None:
        """Refuse a token that reaches further than asked, or reaches a private repo.

        GitHub only says whether a repository is public with a token that can
        see it, and an unauthenticated check would share the 60-an-hour limit
        with every other client behind the same egress address. So the check is
        on what the mint returns, before the token is ever used.
        """
        if body.get("repository_selection") != "selected":
            raise TokenError("refusing a token that isn't limited to selected repos")

        permissions = body.get("permissions") or {}
        extra = {
            name: level
            for name, level in permissions.items()
            if READ_ONLY_PERMISSIONS.get(name) != level
        }
        if extra:
            raise TokenError(
                f"refusing a token with more than read-only permissions: {sorted(extra)}"
            )

        wanted = {f"{self._owner}/{name}".lower() for name in self._repos}
        granted = body.get("repositories") or []
        names = {str(repo.get("full_name", "")).lower() for repo in granted}
        if names != wanted:
            raise TokenError(
                "refusing a token whose repositories don't match the configured ones"
            )
        not_public = sorted(
            str(repo.get("full_name"))
            for repo in granted
            if repo.get("private") is not False
            or repo.get("visibility", "public") != "public"
        )
        if not_public:
            raise TokenError(
                f"refusing to mint for repositories that aren't public: {not_public}"
            )

    async def _revoke(self, token: str) -> None:
        try:
            await self._client.delete(
                f"{GITHUB_API}/installation/token",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
        except httpx.HTTPError as e:
            # It expires within the hour anyway.
            logger.warning("Couldn't revoke a refused token: %s", type(e).__name__)


def make_token_provider(
    settings: Settings,
    client: httpx.AsyncClient,
    clock: Callable[[], float] = time.time,
) -> TokenProvider:
    if settings.token_source == "static":
        assert settings.static_token is not None
        return StaticTokenProvider(settings.static_token.get_secret_value())
    assert settings.app_id and settings.app_installation_id
    assert settings.app_private_key is not None
    return AppTokenProvider(
        app_id=settings.app_id,
        installation_id=settings.app_installation_id,
        private_key=settings.app_private_key.get_secret_value(),
        owner=settings.repo_owner,
        repos=settings.repo_names,
        client=client,
        refresh_margin_seconds=settings.token_refresh_margin_seconds,
        clock=clock,
    )
