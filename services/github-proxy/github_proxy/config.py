"""Settings, read from the environment.

Everything is ``GITHUB_PROXY_*`` except ``PORT``, which Cloud Run sets.
"""

from typing import Annotated, Literal

from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from pydantic import (
    AliasChoices,
    BeforeValidator,
    Field,
    HttpUrl,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)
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


def _split_commas(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


def _parse_permissions(value: object) -> object:
    if not isinstance(value, str):
        return value
    pairs = (item.partition(":") for item in value.split(",") if item.strip())
    return {name.strip(): level.strip() for name, _, level in pairs}


Repo = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")]
PermissionName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z_]*$")]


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
    app_permissions: Annotated[
        dict[PermissionName, Literal["read"]],
        NoDecode,
        BeforeValidator(_parse_permissions),
    ] = Field(default_factory=lambda: dict(DEFAULT_APP_PERMISSIONS), min_length=1)

    # Where requests go: REST (and GraphQL at <api_url>/graphql, and token
    # minting) and raw file reads. Only changed for tests, e.g. a stub GitHub
    # on a Compose network, which may be plain http.
    api_url: HttpUrl = HttpUrl(DEFAULT_API_URL)
    raw_url: HttpUrl = HttpUrl(DEFAULT_RAW_URL)

    # owner/name of every repository a minted token may read, comma-separated.
    # All in one owner, because an installation token covers one account's
    # repositories.
    repos: Annotated[list[Repo], NoDecode, BeforeValidator(_split_commas)] = Field(
        default_factory=lambda: list(DEFAULT_REPOS), min_length=1
    )

    # The proxy's own base URL as callers see it (e.g. its Cloud Run URL),
    # used to rewrite Link and Location headers. Unset, it's worked out from
    # each request's Host and X-Forwarded-Proto.
    public_url: HttpUrl | None = None

    # Refresh a minted token this long before GitHub says it expires.
    token_refresh_margin_seconds: Annotated[int, Field(ge=0)] = 300

    # GraphQL request bodies larger than this are refused unparsed.
    max_graphql_body_bytes: Annotated[int, Field(gt=0)] = 256 * 1024

    @field_validator("repos")
    @classmethod
    def _one_owner(cls, repos: list[str]) -> list[str]:
        if len({repo.partition("/")[0].lower() for repo in repos}) > 1:
            raise ValueError(
                "every repository must have the same owner: an installation "
                "token covers one account's repositories"
            )
        return repos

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
            key = load_pem_private_key(
                self.app_private_key.get_secret_value().encode(), password=None
            )
        except (ValueError, TypeError) as e:
            raise ValueError("GITHUB_PROXY_APP_PRIVATE_KEY isn't a PEM key") from e
        if not isinstance(key, RSAPrivateKey):
            raise ValueError("GITHUB_PROXY_APP_PRIVATE_KEY must be an RSA private key")
        return self

    @property
    def repo_owner(self) -> str:
        return self.repos[0].partition("/")[0]

    @property
    def repo_names(self) -> list[str]:
        return [repo.partition("/")[2] for repo in self.repos]
