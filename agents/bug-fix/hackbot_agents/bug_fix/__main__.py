import contextlib
import logging
from collections.abc import Iterator
from typing import cast
from urllib.parse import urlsplit

from claude_agent_sdk import McpServerConfig
from hackbot_runtime import HackbotContext, checkout_revision, run_async
from hackbot_runtime.mcp_auth import google_id_token_mcp_server
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .agent import BugFixResult, run_bug_fix
from .config import (
    GITHUB_MCP_SERVER_NAME,
    GITHUB_MCP_STATIC_HEADERS,
    GITHUB_MCP_TOKEN_HEADER,
)

log = logging.getLogger("hackbot_agents.bug_fix")


class AgentInputs(BaseSettings):
    bug_id: int
    broker_url: str
    revision_id: int | None = None
    comment: str | None = None
    bugzilla_needinfo_flag_id: int | None = None
    model: str | None = None
    max_turns: int | None = None
    effort: str | None = None
    # The shared GitHub MCP service's MCP endpoint. Unset (locally, and in deploys
    # that predate the service) means the agent gets no GitHub tools.
    github_mcp_url: str | None = None
    # The identity token audience, when the service expects something other than
    # its own URL (the default, derived from github_mcp_url).
    github_mcp_audience: str | None = None

    model_config = SettingsConfigDict(extra="ignore")

    def broker_endpoint(self, path: str) -> str:
        return f"{self.broker_url.rstrip('/')}/{path.lstrip('/')}"

    @property
    def bugzilla_mcp_url(self) -> str:
        return self.broker_endpoint("/bugzilla/mcp")

    @property
    def phabricator_mcp_url(self) -> str:
        """The broker's Phabricator MCP endpoint.

        Derived from the broker URL rather than taken as its own input: both
        endpoints are served by the same sidecar, so there is nothing for a
        caller to configure independently.
        """
        return self.broker_endpoint("/phabricator/mcp")

    @model_validator(mode="after")
    def _validate_mode(self) -> AgentInputs:
        """Require exactly one coherent normal, Phabricator, or Bugzilla mode."""
        if self.bugzilla_needinfo_flag_id is not None:
            if self.revision_id is not None:
                raise ValueError(
                    "bugzilla_needinfo_flag_id cannot be combined with revision_id"
                )
            if not self.comment:
                raise ValueError(
                    "comment (COMMENT) is required when "
                    "bugzilla_needinfo_flag_id is set"
                )
        elif self.revision_id is not None and not self.comment:
            raise ValueError(
                "comment (COMMENT) is required when revision_id is set, to "
                "respond on the revision"
            )
        return self


@contextlib.contextmanager
def github_mcp_server(inputs: AgentInputs) -> Iterator[McpServerConfig | None]:
    """Yield the GitHub MCP server config, or None when the service isn't set.

    Over HTTPS (the deployed Cloud Run service) every request carries a Google
    identity token, kept fresh until the context exits. Over plain HTTP (local
    compose) it carries no token, so one is never sent unencrypted. Either way it
    carries the fixed headers the service needs (see config.py).
    """
    url = inputs.github_mcp_url
    if not url:
        yield None
        return
    if urlsplit(url).scheme != "https":
        log.info("GitHub MCP at %s: plain HTTP, so no identity token", url)
        yield {"type": "http", "url": url, "headers": dict(GITHUB_MCP_STATIC_HEADERS)}
        return
    with google_id_token_mcp_server(
        url,
        name=GITHUB_MCP_SERVER_NAME,
        audience=inputs.github_mcp_audience,
        token_header=GITHUB_MCP_TOKEN_HEADER,
        static_headers=GITHUB_MCP_STATIC_HEADERS,
    ) as server:
        # headersHelper is a Claude Code field the SDK's TypedDict doesn't
        # declare. The SDK passes external server configs to the CLI as they are.
        yield cast(McpServerConfig, server)


async def main(ctx: HackbotContext) -> BugFixResult:
    inputs = AgentInputs()

    if inputs.revision_id:
        await checkout_revision(ctx, inputs.revision_id, inputs.broker_url)
    else:
        await ctx.prepare_repo()

    with github_mcp_server(inputs) as github_server:
        return await run_bug_fix(
            bugzilla_mcp_server={
                "type": "http",
                "url": inputs.bugzilla_mcp_url,
            },
            phabricator_mcp_server={
                "type": "http",
                "url": inputs.phabricator_mcp_url,
            },
            github_mcp_server=github_server,
            source_repo=ctx.repo_path,
            fx_ctx=ctx.firefox,
            bug=inputs.bug_id,
            revision_id=inputs.revision_id,
            comment=inputs.comment,
            bugzilla_needinfo_flag_id=inputs.bugzilla_needinfo_flag_id,
            model=inputs.model,
            max_turns=inputs.max_turns,
            effort=inputs.effort,
            log=ctx.log_path,
            verbose=True,
            actions_recorder=ctx.actions,
        )


if __name__ == "__main__":
    run_async(main)
