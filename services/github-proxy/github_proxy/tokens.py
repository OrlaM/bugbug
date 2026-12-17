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

from github_proxy.config import DEFAULT_API_URL, DEFAULT_APP_PERMISSIONS, Settings

logger = logging.getLogger(__name__)

# Every App gets metadata:read on the repositories it can reach, so a token
# may carry it even when it wasn't asked for.
IMPLIED_PERMISSIONS = {"metadata": "read"}

GITHUB_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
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
        permissions: dict[str, str] | None = None,
        api_url: str = DEFAULT_API_URL,
        refresh_margin_seconds: float = 300,
        clock: Callable[[], float] = time.time,
    ) -> None:
        # Exactly what a minted token may do: read-only (the settings refuse
        # anything else), and the response is checked to grant nothing more.
        self._permissions = dict(permissions or DEFAULT_APP_PERMISSIONS)
        if any(level != "read" for level in self._permissions.values()):
            raise ValueError("minted tokens are read-only")
        self._api_url = api_url.rstrip("/")
        self._app_id = app_id
        self._installation_id = installation_id
        self._private_key = private_key
        self._owner = owner
        self._repos = repos
        self._repo_names = {f"{owner}/{name}".lower() for name in repos}
        self._client = client
        self._refresh_margin = refresh_margin_seconds
        self._clock = clock
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def get_token(self) -> str:
        async with self._lock:
            if not self._fresh():
                self._token, self._expires_at = await self._mint()
                return self._token
            token = self._token
        assert token is not None

        # Cache the token, never the visibility decision. A single read (e.g.
        # GraphQL) can reach any repository covered by the token.
        repositories = await self._current_repositories(token)
        try:
            self._check_repositories(repositories)
        except TokenError:
            self.invalidate(token)
            await self._revoke(token)
            raise
        if token != self._token:
            raise TokenError("token invalidated while checking repositories")
        return token

    async def _current_repositories(self, token: str) -> list[dict]:
        # Bound pagination by the configured grant, never a returned URL or count.
        repositories = []
        expected = len(self._repo_names)
        for offset in range(0, expected, 100):
            try:
                response = await self._client.get(
                    f"{self._api_url}/installation/repositories",
                    params={"per_page": 100, "page": offset // 100 + 1},
                    headers={
                        **GITHUB_HEADERS,
                        "Authorization": f"Bearer {token}",
                        "Cache-Control": "no-cache",
                    },
                )
                if response.status_code == 401:
                    self.invalidate(token)
                if response.status_code != 200:
                    raise TokenError(
                        f"checking repositories failed: GitHub returned {response.status_code}"
                    )
                body = response.json()
            except (httpx.HTTPError, ValueError) as e:
                raise TokenError(
                    f"checking repositories failed: {type(e).__name__}"
                ) from None
            if (
                not isinstance(body, dict)
                or body.get("total_count") != expected
                or not isinstance(body.get("repositories"), list)
            ):
                raise TokenError("unexpected repository list from GitHub")
            repositories.extend(body["repositories"])
        return repositories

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
                f"{self._installation_url}/access_tokens",
                headers={
                    "Authorization": f"Bearer {self._app_jwt()}",
                    **GITHUB_HEADERS,
                },
                json={"repositories": self._repos, "permissions": self._permissions},
            )
        except httpx.HTTPError as e:
            raise TokenError(f"minting failed: {type(e).__name__}") from None
        if response.status_code != 201:
            raise TokenError(await self._mint_failure(response))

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

    @property
    def _installation_url(self) -> str:
        return f"{self._api_url}/app/installations/{self._installation_id}"

    async def _mint_failure(self, response: httpx.Response) -> str:
        """Say why GitHub wouldn't mint, naming any permission the App lacks.

        GitHub's 422 says only that the requested permissions aren't granted,
        so ask for the installation's own permissions and compare.
        """
        reason = f"minting failed: GitHub returned {response.status_code}"
        message = _github_message(response)
        if message:
            reason += f" ({message})"
        if response.status_code != 422:
            return reason
        try:
            installation = await self._client.get(
                self._installation_url,
                headers={
                    "Authorization": f"Bearer {self._app_jwt()}",
                    **GITHUB_HEADERS,
                },
            )
            granted = (
                installation.json().get("permissions")
                if installation.is_success
                else None
            )
        except httpx.HTTPError, ValueError, AttributeError:
            granted = None
        if not isinstance(granted, dict):
            return f"{reason}; requested {_describe(self._permissions)}"
        missing = {
            name: level
            for name, level in self._permissions.items()
            if granted.get(name) not in ("read", "write", "admin")
        }
        if not missing:
            return f"{reason}; requested {_describe(self._permissions)}"
        return (
            f"{reason}: the App installation doesn't grant {_describe(missing)} "
            f"(it grants {_describe(granted) or 'nothing'}). Grant it to the App, "
            "or leave it out of GITHUB_PROXY_APP_PERMISSIONS"
        )

    def _check_grant(self, body: dict) -> None:
        """Check the initial permissions and visibility before the first read."""
        if body.get("repository_selection") != "selected":
            raise TokenError("refusing a token that isn't limited to selected repos")

        permissions = body.get("permissions") or {}
        allowed = {**IMPLIED_PERMISSIONS, **self._permissions}
        extra = {
            name: level
            for name, level in permissions.items()
            if allowed.get(name) != level
        }
        if extra:
            raise TokenError(
                f"refusing a token with more than read-only permissions: {sorted(extra)}"
            )

        self._check_repositories(body.get("repositories"))

    def _check_repositories(self, granted: object) -> None:
        if not isinstance(granted, list) or not all(
            isinstance(repo, dict) for repo in granted
        ):
            raise TokenError("invalid repository list from GitHub")
        names = {str(repo.get("full_name", "")).lower() for repo in granted}
        if names != self._repo_names or len(granted) != len(names):
            raise TokenError(
                "refusing a token whose repositories don't match the configured ones"
            )
        not_public = sorted(
            str(repo.get("full_name"))
            for repo in granted
            if repo.get("private") is not False or repo.get("visibility") != "public"
        )
        if not_public:
            raise TokenError(
                f"refusing a token for repositories that aren't public: {not_public}"
            )

    async def _revoke(self, token: str) -> None:
        try:
            await self._client.delete(
                f"{self._api_url}/installation/token",
                headers={"Authorization": f"Bearer {token}", **GITHUB_HEADERS},
            )
        except httpx.HTTPError as e:
            # It expires within the hour anyway.
            logger.warning("Couldn't revoke a refused token: %s", type(e).__name__)


def _github_message(response: httpx.Response) -> str:
    """GitHub's error message, short. Error bodies never carry a token."""
    try:
        message = response.json().get("message")
    except ValueError, AttributeError:
        return ""
    return message[:200] if isinstance(message, str) else ""


def _describe(permissions: dict) -> str:
    return ", ".join(f"{name}:{level}" for name, level in sorted(permissions.items()))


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
        permissions=settings.app_permissions,
        api_url=str(settings.api_url),
        refresh_margin_seconds=settings.token_refresh_margin_seconds,
        clock=clock,
    )
