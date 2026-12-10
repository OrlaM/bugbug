"""Tests for wiring the shared GitHub MCP service into the bug-fix agent."""

import json
import subprocess

import pytest
from agent_tools.firefox import FirefoxContext
from claude_agent_sdk import ResultMessage
from hackbot_agents.bug_fix import agent
from hackbot_agents.bug_fix.__main__ import AgentInputs, github_mcp_server
from hackbot_agents.bug_fix.config import GITHUB_MCP_STATIC_HEADERS, GITHUB_READ_TOOLS
from hackbot_runtime import wif

MCP_URL = "https://github-mcp-abc123-uc.a.run.app/mcp"
SERVICE_URL = "https://github-mcp-abc123-uc.a.run.app"
# github-mcp-server only accepts GitHub-shaped tokens in Authorization.
PLACEHOLDER = {"Authorization": "Bearer github_pat_hackbot_placeholder"}


@pytest.fixture(autouse=True)
def _no_github_mcp_env(monkeypatch):
    monkeypatch.delenv("GITHUB_MCP_URL", raising=False)
    monkeypatch.delenv("GITHUB_MCP_AUDIENCE", raising=False)


def _inputs(**kwargs) -> AgentInputs:
    return AgentInputs(bug_id=1, broker_url="http://broker", **kwargs)


def _run_helper(command: str) -> dict:
    """Run a headersHelper command the way Claude Code does: in a shell."""
    out = subprocess.run(
        command, shell=True, check=True, capture_output=True, text=True
    )
    return json.loads(out.stdout)


def test_github_tool_names_are_prefixed_with_the_server_name():
    assert GITHUB_READ_TOOLS == [
        "mcp__github__pull_request_read",
        "mcp__github__issue_read",
    ]


@pytest.mark.parametrize("env", [None, ""])
def test_no_server_without_url(monkeypatch, env):
    if env is not None:
        monkeypatch.setenv("GITHUB_MCP_URL", env)
    fetched = []
    monkeypatch.setattr(
        wif, "fetch_gcp_identity_token", lambda audience: fetched.append(audience)
    )

    with github_mcp_server(_inputs()) as server:
        assert server is None
    assert fetched == []


def test_url_read_from_env(monkeypatch):
    monkeypatch.setenv("GITHUB_MCP_URL", MCP_URL)
    monkeypatch.setenv("GITHUB_MCP_AUDIENCE", "custom-audience")

    inputs = _inputs()

    assert inputs.github_mcp_url == MCP_URL
    assert inputs.github_mcp_audience == "custom-audience"


def test_placeholder_is_shaped_like_a_github_token():
    # A ghp_ prefix would look like a leaked classic token to secret scanners.
    assert GITHUB_MCP_STATIC_HEADERS == PLACEHOLDER
    assert PLACEHOLDER["Authorization"].startswith("Bearer github_pat_")


def test_plain_http_server_gets_no_identity_token(monkeypatch):
    def _should_not_fetch(audience):
        raise AssertionError("fetched an identity token for a plain HTTP server")

    monkeypatch.setattr(wif, "fetch_gcp_identity_token", _should_not_fetch)

    with github_mcp_server(
        _inputs(github_mcp_url="http://github-mcp:8082/mcp")
    ) as server:
        assert server == {
            "type": "http",
            "url": "http://github-mcp:8082/mcp",
            "headers": PLACEHOLDER,
        }


def test_https_server_sends_identity_token_for_service_url(monkeypatch):
    audiences = []

    def _fetch(audience):
        audiences.append(audience)
        return "the.id.token"

    monkeypatch.setattr(wif, "fetch_gcp_identity_token", _fetch)

    with github_mcp_server(_inputs(github_mcp_url=MCP_URL)) as server:
        assert server is not None
        assert server["type"] == "http"
        assert server["url"] == MCP_URL
        assert "headers" not in server
        # Cloud Run IAM checks X-Serverless-Authorization when it is present, and
        # github-mcp-server gets the placeholder in Authorization.
        assert _run_helper(server["headersHelper"]) == {
            "X-Serverless-Authorization": "Bearer the.id.token",
            **PLACEHOLDER,
        }
    assert audiences == [SERVICE_URL]


def test_audience_override(monkeypatch):
    audiences = []
    monkeypatch.setattr(
        wif,
        "fetch_gcp_identity_token",
        lambda audience: audiences.append(audience) or "tok",
    )

    with github_mcp_server(
        _inputs(github_mcp_url=MCP_URL, github_mcp_audience="custom-audience")
    ):
        pass

    assert audiences == ["custom-audience"]


class _FakeClient:
    """Stands in for ClaudeSDKClient and records the options it was given."""

    options = None

    def __init__(self, options):
        type(self).options = options

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        pass

    async def receive_response(self):
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s",
            result="done",
        )


async def _run(tmp_path, monkeypatch, **kwargs):
    monkeypatch.setattr(agent, "ClaudeSDKClient", _FakeClient)
    source = tmp_path / "src"
    source.mkdir()
    fx_ctx = FirefoxContext(
        source_dir=source,
        mozconfig=source / "mozconfig",
        objdir=source / "obj",
        binary=source / "obj" / "firefox",
        js_binary=source / "obj" / "js",
    )
    await agent.run_bug_fix(
        bugzilla_mcp_server={"type": "http", "url": "http://broker/bugzilla/mcp"},
        phabricator_mcp_server={
            "type": "http",
            "url": "http://broker/phabricator/mcp",
        },
        source_repo=source,
        fx_ctx=fx_ctx,
        bug=1,
        log=tmp_path / "log.txt",
        **kwargs,
    )
    return _FakeClient.options


async def test_agent_has_no_github_tools_without_server(tmp_path, monkeypatch):
    options = await _run(tmp_path, monkeypatch)

    assert "github" not in options.mcp_servers
    assert not set(GITHUB_READ_TOOLS) & set(options.allowed_tools)


async def test_agent_mounts_github_server_and_tools(tmp_path, monkeypatch):
    server = {"type": "http", "url": MCP_URL, "headersHelper": "true"}

    options = await _run(tmp_path, monkeypatch, github_mcp_server=server)

    assert options.mcp_servers["github"] == server
    assert set(GITHUB_READ_TOOLS) <= set(options.allowed_tools)
