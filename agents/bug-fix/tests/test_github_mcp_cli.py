"""Check that Claude Code picks up a refreshed identity token partway through a run.

This pins down behaviour of the Claude Code CLI that the GitHub MCP auth relies
on (see hackbot_runtime.mcp_auth): when a tool call gets a 401, the CLI re-runs
the server's headersHelper, reconnects and retries the call once.

It runs the CLI bundled with claude-agent-sdk against two local servers: a fake
Anthropic Messages API that scripts three tool calls, and a fake MCP server that
checks the headers as the deployed path would. Like Cloud Run IAM, it refuses
(401) a request whose identity token, in the agent's token header, isn't the
current one. Like github-mcp-server, it refuses (400) one whose Authorization
isn't the GitHub-shaped placeholder. The token comes from the real
google_id_token_mcp_server, with only the metadata-server fetch faked. Before the
second and third calls the fake API "expires" the token, as happens about once
an hour in a real run: the MCP server stops accepting it and the fake metadata
server issues a new one, which the background refresher writes to the file.

Nothing leaves the machine, but it starts the real CLI, so it only runs when
asked, for example after updating claude-agent-sdk:

    cd agents/bug-fix
    HACKBOT_CLI_TESTS=1 uv run --extra dev pytest tests/test_github_mcp_cli.py
"""

import asyncio
import json
import os
import threading
import time
import uuid

import pytest
import uvicorn
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, ResultMessage
from hackbot_agents.bug_fix.config import (
    GITHUB_MCP_STATIC_HEADERS,
    GITHUB_MCP_TOKEN_HEADER,
    GITHUB_READ_TOOLS,
)
from hackbot_runtime import mcp_auth, wif
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import StreamingResponse
from starlette.routing import Route

pytestmark = pytest.mark.skipif(
    not os.environ.get("HACKBOT_CLI_TESTS"),
    reason="starts the bundled Claude Code CLI; set HACKBOT_CLI_TESTS=1",
)

TOOL = "mcp__github__issue_read"
assert TOOL in GITHUB_READ_TOOLS
TOKENS = ["token-1", "token-2", "token-3"]


class Tokens:
    """What the fake metadata server issues and the fake MCP server accepts."""

    def __init__(self):
        self.generation = 0

    @property
    def current(self) -> str:
        return TOKENS[self.generation]


def _mcp_app(tokens: Tokens, requests: list[tuple[str | None, str | None, int]]):
    """A stateless MCP server with one tool that checks the auth headers."""
    fast = FastMCP(
        "github",
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )

    @fast.tool()
    def issue_read(issue_number: int) -> str:
        """Read an issue."""
        return f"issue {issue_number} body"

    inner = fast.streamable_http_app()

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        bearer = headers.get(GITHUB_MCP_TOKEN_HEADER.lower(), "")
        token = bearer.removeprefix("Bearer ") if bearer.startswith("Bearer ") else None
        github_auth_ok = all(
            headers.get(name.lower()) == value
            for name, value in GITHUB_MCP_STATIC_HEADERS.items()
        )
        # Read the body to log the JSON-RPC method, then replay it.
        messages, body = [], b""
        while True:
            message = await receive()
            messages.append(message)
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        method = json.loads(body).get("method") if body else None
        if token != tokens.current:
            status = 401
        elif not github_auth_ok:
            status = 400
        else:
            status = 200
        requests.append((token, method, status))
        if status != 200:
            await send({"type": "http.response.start", "status": status, "headers": []})
            await send({"type": "http.response.body", "body": b"refused"})
            return

        async def replay():
            return messages.pop(0) if messages else await receive()

        await inner(scope, replay, send)

    return app


def _sse(*events: dict) -> str:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def _assistant_turn(model: str, block: dict, delta: dict, stop_reason: str) -> str:
    return _sse(
        {
            "type": "message_start",
            "message": {
                "id": f"msg_{uuid.uuid4().hex}",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    )


def _api_app(tokens: Tokens, token_file, tool_results: list[str]):
    """A Messages API that calls the tool once per token, then finishes."""

    async def messages(request: Request):
        body = await request.json()
        model = body["model"]
        if TOOL not in [t["name"] for t in body.get("tools", [])]:
            # Side requests the CLI makes for itself.
            turn = _assistant_turn(
                model,
                {"type": "text", "text": ""},
                {"type": "text_delta", "text": "ok"},
                "end_turn",
            )
            return StreamingResponse(iter([turn]), media_type="text/event-stream")

        results = [
            block
            for message in body["messages"]
            if message["role"] == "user" and isinstance(message["content"], list)
            for block in message["content"]
            if block.get("type") == "tool_result"
        ]
        tool_results[:] = [json.dumps(r.get("content")) for r in results]
        calls = len(results)
        if calls == len(TOKENS):
            turn = _assistant_turn(
                model,
                {"type": "text", "text": ""},
                {"type": "text_delta", "text": "done"},
                "end_turn",
            )
        else:
            if calls > 0:
                # The previous token expires, and the refresher picks up its
                # replacement.
                tokens.generation = calls
                deadline = time.monotonic() + 10
                while token_file.read_text() != tokens.current:
                    assert time.monotonic() < deadline, "token file not refreshed"
                    await asyncio.sleep(0.05)
            turn = _assistant_turn(
                model,
                {
                    "type": "tool_use",
                    "id": f"toolu_{uuid.uuid4().hex}",
                    "name": TOOL,
                    "input": {},
                },
                {
                    "type": "input_json_delta",
                    "partial_json": json.dumps({"issue_number": calls + 1}),
                },
                "tool_use",
            )
        return StreamingResponse(iter([turn]), media_type="text/event-stream")

    return Starlette(routes=[Route("/v1/messages", messages, methods=["POST"])])


def _serve(app) -> tuple[uvicorn.Server, int]:
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    return server, server.servers[0].sockets[0].getsockname()[1]


async def test_cli_retries_with_refreshed_token(tmp_path, monkeypatch):
    tokens = Tokens()
    mcp_requests: list[tuple[str | None, str | None, int]] = []
    tool_results: list[str] = []
    token_file = tmp_path / "identity-token"
    monkeypatch.setattr(
        wif, "fetch_gcp_identity_token", lambda audience: tokens.current
    )

    mcp_server, mcp_port = _serve(_mcp_app(tokens, mcp_requests))
    api_server, api_port = _serve(_api_app(tokens, token_file, tool_results))
    work = tmp_path / "work"
    (work / "config").mkdir(parents=True)
    try:
        with mcp_auth.google_id_token_mcp_server(
            f"http://127.0.0.1:{mcp_port}/mcp",
            name="github",
            token_header=GITHUB_MCP_TOKEN_HEADER,
            static_headers=GITHUB_MCP_STATIC_HEADERS,
            refresh_seconds=0.2,
            token_file=token_file,
        ) as server:
            options = ClaudeAgentOptions(
                mcp_servers={"github": server},
                allowed_tools=[TOOL],
                permission_mode="bypassPermissions",
                cwd=str(work),
                model="claude-sonnet-4-5",
                max_turns=len(TOKENS) + 2,
                extra_args={"strict-mcp-config": None},
                env={
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{api_port}",
                    "ANTHROPIC_API_KEY": "placeholder-not-a-key",
                    "CLAUDE_CONFIG_DIR": str(work / "config"),
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    # MCP tools go straight into the tool list, so the scripted
                    # model can call one without a ToolSearch first.
                    "ENABLE_TOOL_SEARCH": "false",
                },
            )
            result = None
            async with ClaudeSDKClient(options=options) as client:
                await client.query("Read issues 1 to 3.")
                async for message in client.receive_response():
                    if isinstance(message, ResultMessage):
                        result = message
    finally:
        mcp_server.should_exit = api_server.should_exit = True

    assert result is not None and not result.is_error, result
    assert result.result == "done"
    # Every call reached the server and its result reached the model.
    assert len(tool_results) == len(TOKENS)
    for n, content in enumerate(tool_results, start=1):
        assert f"issue {n} body" in content
    calls = [
        (token, status)
        for token, method, status in mcp_requests
        if method == "tools/call"
    ]
    assert calls == [
        ("token-1", 200),
        # The expired token is refused, and the retry carries the new one.
        ("token-1", 401),
        ("token-2", 200),
        ("token-2", 401),
        ("token-3", 200),
    ]
    # Every request, handshake included, carried the placeholder Authorization.
    assert all(status != 400 for _, _, status in mcp_requests)
