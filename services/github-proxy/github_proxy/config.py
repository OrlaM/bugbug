"""Settings, read from the environment.

Everything is ``GITHUB_PROXY_*`` except ``PORT``, which Cloud Run sets.
"""

import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.serialization import load_pem_private_key
from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DEFAULT_REPOS = ["mozilla-mobile/firefox-ios"]
DEFAULT_API_URL = "https://api.github.com"
DEFAULT_RAW_URL = "https://raw.githubusercontent.com"

# What a minted token asks for unless GITHUB_PROXY_APP_PERMISSIONS says
# otherwise. GitHub refuses to mint if the App installation lacks one.
DEFAULT_APP_PERMISSIONS = {
    "contents": "read",
    "issues": "read",
    "metadata": "read",
    "pull_requests": "read",
}

_PERMISSION_NAME = re.compile(r"[a-z][a-z_]*")


class Settings(BaseSettings):
    # Never echo a token or key back in a validation error.
    model_config = SettingsConfigDict(
        env_prefix="GITHUB_PROXY_", hide_input_in_errors=True
    )

    port: int = Field(default=8080, validation_alias=AliasChoices("PORT"))

    # Where the GitHub token comes from: a personal token until the App key
    # exists, then installation tokens minted from the App key.
    token_source: Literal["static", "app"] = "static"
    static_token: SecretStr | None = None
    app_id: Annotated[int | None, Field(gt=0)] = None
    app_installation_id: Annotated[int | None, Field(gt=0)] = None
    # The PEM itself, not a path: deploys mount it from Secret Manager.
    app_private_key: SecretStr | None = None

    # The read-only permissions a minted token asks for, as name:read pairs,
    # comma-separated. Anything but read is refused at startup.
    app_permissions: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=lambda: dict(DEFAULT_APP_PERMISSIONS)
    )

    # Where requests go: REST (and GraphQL at <api_url>/graphql, and token
    # minting) and raw file reads. Only changed for tests, e.g. a stub GitHub
    # on a Compose network, which may be plain http.
    api_url: str = DEFAULT_API_URL
    raw_url: str = DEFAULT_RAW_URL

    # owner/name of every repository a minted token may read. All in one
    # owner, because an installation token covers one account's repositories.
    repos: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_REPOS)
    )

    # The proxy's own base URL as callers see it (e.g. its Cloud Run URL),
    # used to rewrite Link and Location headers. Unset, it's worked out from
    # each request's Host and X-Forwarded-Proto.
    public_url: str | None = None

    # Per-caller limit, in requests per minute. Every agent run shares one
    # GitHub token's limit (5,000 REST requests an hour), so one caller
    # shouldn't be able to spend it all. In memory, so per instance.
    rate_limit_per_minute: Annotated[int, Field(gt=0)] = 600
    # Requests a caller may make at once before the per-minute rate applies.
    rate_limit_burst: Annotated[int, Field(gt=0)] = 100

    # Refresh a minted token this long before GitHub says it expires.
    token_refresh_margin_seconds: Annotated[int, Field(ge=0)] = 300

    # GraphQL request bodies larger than this are refused unparsed.
    max_graphql_body_bytes: Annotated[int, Field(gt=0)] = 256 * 1024

    @field_validator("repos", mode="before")
    @classmethod
    def _split_repos(cls, value: object) -> object:
        if isinstance(value, str):
            return [repo.strip() for repo in value.split(",") if repo.strip()]
        return value

    @field_validator("repos")
    @classmethod
    def _check_repos(cls, repos: list[str]) -> list[str]:
        if not repos:
            raise ValueError("at least one repository is required")
        owners = set()
        for repo in repos:
            owner, sep, name = repo.partition("/")
            if not sep or not owner or not name or "/" in name:
                raise ValueError(f"{repo!r} isn't owner/name")
            owners.add(owner.lower())
        if len(owners) > 1:
            raise ValueError(
                "every repository must have the same owner: an installation "
                "token covers one account's repositories"
            )
        return repos

    @field_validator("public_url")
    @classmethod
    def _strip_slash(cls, value: str | None) -> str | None:
        return value.rstrip("/") if value else value

    @field_validator("api_url", "raw_url")
    @classmethod
    def _check_upstream(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"{value!r} isn't an http(s) URL")
        if parts.query or parts.fragment or parts.username or parts.password:
            raise ValueError(f"{value!r} must be a base URL, without credentials")
        return value.rstrip("/")

    @field_validator("app_permissions", mode="before")
    @classmethod
    def _parse_permissions(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        permissions = {}
        for item in value.split(","):
            if not item.strip():
                continue
            name, sep, level = item.partition(":")
            if not sep:
                raise ValueError(f"{item.strip()!r} isn't name:level")
            permissions[name.strip()] = level.strip()
        return permissions

    @field_validator("app_permissions")
    @classmethod
    def _check_permissions(cls, permissions: dict[str, str]) -> dict[str, str]:
        if not permissions:
            raise ValueError("at least one permission is required")
        for name, level in permissions.items():
            if not _PERMISSION_NAME.fullmatch(name):
                raise ValueError(f"{name!r} isn't a permission name")
            if level != "read":
                raise ValueError(
                    f"{name}:{level} isn't allowed: tokens are read-only, so "
                    "every permission must be read"
                )
        return permissions

    @model_validator(mode="after")
    def _check_token_source(self) -> "Settings":
        if self.token_source == "static":
            if not self.static_token or not self.static_token.get_secret_value():
                raise ValueError(
                    "GITHUB_PROXY_STATIC_TOKEN is required when the token "
                    "source is static"
                )
            return self
        missing = [
            name
            for name, value in (
                ("GITHUB_PROXY_APP_ID", self.app_id),
                ("GITHUB_PROXY_APP_INSTALLATION_ID", self.app_installation_id),
                ("GITHUB_PROXY_APP_PRIVATE_KEY", self.app_private_key),
            )
            if not value
        ]
        if missing:
            raise ValueError(
                f"{', '.join(missing)} required when the token source is app"
            )
        # Fail at startup, not on the first request, if the key is unusable.
        assert self.app_private_key is not None
        try:
            load_pem_private_key(
                self.app_private_key.get_secret_value().encode(), password=None
            )
        except (ValueError, TypeError) as e:
            raise ValueError("GITHUB_PROXY_APP_PRIVATE_KEY isn't a PEM key") from e
        return self

    @property
    def repo_owner(self) -> str:
        return self.repos[0].partition("/")[0]

    @property
    def repo_names(self) -> list[str]:
        return [repo.partition("/")[2] for repo in self.repos]
