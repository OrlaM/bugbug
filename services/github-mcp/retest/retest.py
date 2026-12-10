"""Retest the GitHub MCP service through the auth proxy. Standard library only.

Run by retest.sh, which starts the services (see compose.yml here) and passes
their URLs in the environment:

  MCP_URL           the MCP server's endpoint, e.g. http://github-mcp:8082/
  MCP_GITHUB_HOST   the GITHUB_HOST the MCP server was given
  TAP_URL           the recording pass-through in front of the proxy
  TAP_CA            CA file to trust for TAP_URL, when it's https
  PROXY_URL         the proxy, for the direct write checks
  UPSTREAM_URL      the stub GitHub; unset in live mode
  RETEST_MODE       stub (default) or live
  REFRESH_WAIT_SECONDS  how long to wait for the proxy's token to expire
  RETEST_REPO, RETEST_ISSUE, RETEST_PR  what to read (live mode needs real ones)

Prints PASS, FAIL or SKIP per check and exits non-zero on any FAIL. Never
prints a token: the only ones here are test values, and in live mode the
GitHub token stays inside the proxy.
"""

import argparse
import base64
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

EXPECTED_TOOLS = {"issue_read", "pull_request_read"}

# What the agent sends in Authorization when the Google identity token travels
# in X-Serverless-Authorization. The server only accepts GitHub-shaped tokens;
# not ghp_, which makes it look the token's scopes up through the proxy.
PLACEHOLDER = "github_pat_hackbot_placeholder"


def b64url(data):
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


# Shaped like a Google ID token (a signed JWT); not a real one.
FAKE_ID_TOKEN = ".".join(
    [
        b64url({"alg": "RS256", "kid": "retest", "typ": "JWT"}),
        b64url(
            {
                "iss": "https://accounts.google.com",
                "aud": "https://github-mcp.example.run.app",
                "sub": "retest",
                "exp": 4102444800,
            }
        ),
        "cmV0ZXN0LXNpZ25hdHVyZQ",
    ]
)

RESULTS = []


def record(name, status, detail=""):
    RESULTS.append({"check": name, "status": status, "detail": detail})
    print(f"{status:4}  {name}" + (f": {detail}" if detail else ""), flush=True)


def http(method, url, headers=None, body=None, cafile=None, timeout=30):
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    context = ssl.create_default_context(cafile=cafile) if cafile else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()), e.read()


class MCPError(Exception):
    pass


class MCPClient:
    """Just enough of MCP's streamable HTTP transport for these checks."""

    def __init__(self, url, headers):
        self.url = url
        self.headers = dict(headers)
        self.next_id = 1

    def _post(self, payload):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.headers,
        }
        return http("POST", self.url, headers, payload)

    def request(self, method, params=None):
        payload = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.next_id += 1
        status, headers, body = self._post(payload)
        if status != 200:
            raise MCPError(
                f"HTTP {status}: {body[:200].decode('utf-8', 'replace').strip()}"
            )
        session = {k.lower(): v for k, v in headers.items()}.get("mcp-session-id")
        if session:
            self.headers["Mcp-Session-Id"] = session
        return parse_response(body)

    def notify(self, method):
        self._post({"jsonrpc": "2.0", "method": method})

    def initialize(self):
        result = self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "github-mcp-retest", "version": "1"},
            },
        )
        self.notify("notifications/initialized")
        return result

    def call(self, tool, arguments):
        return self.request("tools/call", {"name": tool, "arguments": arguments})


def parse_response(body):
    text = body.decode("utf-8", "replace")
    if text.lstrip().startswith("{"):
        return json.loads(text)
    # Server-sent events: the JSON-RPC response is in a data: line.
    for line in text.splitlines():
        if line.startswith("data:"):
            message = json.loads(line[5:].strip())
            if "id" in message:
                return message
    raise MCPError(f"no JSON-RPC response in: {text[:200]}")


def tool_ok(response):
    """(ok, text) for a tools/call response."""
    if "error" in response:
        return False, json.dumps(response["error"])[:300]
    result = response.get("result", {})
    text = " ".join(
        c.get("text", "") for c in result.get("content", []) if isinstance(c, dict)
    )
    return not result.get("isError", False), text[:300]


def recorded(url, cafile=None):
    if not url:
        return None
    status, _, body = http("GET", url.rstrip("/") + "/_stub/recorded", cafile=cafile)
    if status != 200:
        raise RuntimeError(f"{url}: HTTP {status}")
    return json.loads(body)


def reset(url, cafile=None):
    if url:
        http("POST", url.rstrip("/") + "/_stub/reset", cafile=cafile)


def auth_token(headers):
    value = headers.get("authorization", "")
    parts = value.split(None, 1)
    return parts[1] if len(parts) == 2 else value


def is_read(entry):
    if entry["method"] in ("GET", "HEAD"):
        return True
    # GraphQL queries are POSTs; the stub and proxy refuse anything else there.
    return entry["path"].split("?", 1)[0] in ("/graphql", "/api/graphql")


def wait_for(url, seconds=60):
    """Wait until something answers at ``url`` (the MCP image has no shell for a healthcheck)."""
    deadline = time.time() + seconds
    while True:
        try:
            http("GET", url, timeout=5)
            return
        except OSError:  # URLError, refused connections and timeouts
            if time.time() > deadline:
                raise
            time.sleep(1)


def read_tokens(entries):
    """The tokens GitHub saw on reads of repository data."""
    return {
        auth_token(e["headers"])
        for e in entries
        if is_read(e) and (e["path"].startswith("/repos/") or e["path"] == "/graphql")
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", help="also write the results here")
    args = parser.parse_args()

    mode = os.environ.get("RETEST_MODE", "stub")
    mcp_url = os.environ["MCP_URL"]
    github_host = os.environ.get("MCP_GITHUB_HOST", "")
    tap_url = os.environ.get("TAP_URL", "")
    tap_ca = os.environ.get("TAP_CA") or None
    proxy_url = os.environ.get("PROXY_URL", "")
    upstream_url = os.environ.get("UPSTREAM_URL", "") if mode == "stub" else ""
    owner, _, repo = os.environ.get(
        "RETEST_REPO", "mozilla-mobile/firefox-ios"
    ).partition("/")
    issue = int(os.environ.get("RETEST_ISSUE", "1"))
    pr = int(os.environ.get("RETEST_PR", "2"))
    refresh_wait = float(os.environ.get("REFRESH_WAIT_SECONDS", "12"))

    print(f"Retest ({mode} mode) against {mcp_url}, GITHUB_HOST={github_host}\n")
    wait_for(mcp_url)

    # 1. GITHUB_HOST is https and not localhost, as it is deployed. The reads
    # below only work if the server reached the proxy that way.
    parsed = urllib.parse.urlsplit(github_host)
    loopback = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if parsed.scheme == "https" and parsed.hostname and not loopback:
        record("github_host_https_non_localhost", "PASS", github_host)
    elif os.environ.get("RETEST_ALLOW_LOOPBACK_HOST") == "1":
        record(
            "github_host_https_non_localhost",
            "SKIP",
            f"{github_host} (native run, no TLS)",
        )
    else:
        record("github_host_https_non_localhost", "FAIL", github_host)

    # 2. A Google ID token in Authorization. The server rejects any token that
    # isn't GitHub-shaped (pkg/utils/token.go), so the agent can't send its
    # identity token there; this records that behaviour.
    try:
        MCPClient(mcp_url, {"Authorization": f"Bearer {FAKE_ID_TOKEN}"}).initialize()
        record(
            "google_token_in_authorization",
            "FAIL",
            "accepted; expected the server to reject it",
        )
    except MCPError as e:
        rejected = "HTTP 400" in str(e)
        record(
            "google_token_in_authorization",
            "PASS" if rejected else "FAIL",
            f"rejected as expected ({e})" if rejected else str(e),
        )

    # The deployed shape: Cloud Run IAM checks X-Serverless-Authorization; the
    # server gets a fixed placeholder in Authorization.
    reset(tap_url, tap_ca)
    reset(upstream_url)
    client = MCPClient(
        mcp_url,
        {
            "Authorization": f"Bearer {PLACEHOLDER}",
            "X-Serverless-Authorization": f"Bearer {FAKE_ID_TOKEN}",
        },
    )
    try:
        client.initialize()
        record("placeholder_authorization_accepted", "PASS")
    except MCPError as e:
        record("placeholder_authorization_accepted", "FAIL", str(e))
        return finish(args)

    # 3. tools/list is exactly the two tools.
    tools = {
        t["name"]
        for t in client.request("tools/list").get("result", {}).get("tools", [])
    }
    record(
        "tools_list_exact",
        "PASS" if tools == EXPECTED_TOOLS else "FAIL",
        ", ".join(sorted(tools)),
    )

    # 4. Reads work: REST for both tools, GraphQL for review comments.
    reads = [
        (
            "issue_read_get",
            "issue_read",
            {"method": "get", "owner": owner, "repo": repo, "issue_number": issue},
        ),
        (
            "pull_request_read_get",
            "pull_request_read",
            {"method": "get", "owner": owner, "repo": repo, "pullNumber": pr},
        ),
        (
            "pull_request_read_review_comments_graphql",
            "pull_request_read",
            {
                "method": "get_review_comments",
                "owner": owner,
                "repo": repo,
                "pullNumber": pr,
            },
        ),
    ]

    def run_reads(suffix=""):
        all_ok = True
        for name, tool, arguments in reads:
            ok, text = tool_ok(client.call(tool, arguments))
            all_ok &= ok
            record(
                name + suffix, "PASS" if ok else "FAIL", text[:120].replace("\n", " ")
            )
        return all_ok

    run_reads()

    # 5. What the MCP server sent the proxy: the placeholder, unchanged, on
    # every request, and never the identity token's header.
    tap = recorded(tap_url, tap_ca)
    if tap is None:
        record("authorization_passed_through_unchanged", "SKIP", "no tap")
    else:
        tokens = {auth_token(e["headers"]) for e in tap}
        leaked = [
            e["path"] for e in tap if "x-serverless-authorization" in e["headers"]
        ]
        if not tap:
            record(
                "authorization_passed_through_unchanged",
                "FAIL",
                "the tap saw no requests",
            )
        else:
            record(
                "authorization_passed_through_unchanged",
                "PASS" if tokens == {PLACEHOLDER} else "FAIL",
                f"{len(tap)} requests to the proxy; Authorization tokens seen: {sorted(t[:16] + '…' for t in tokens)}",
            )
            record(
                "identity_header_not_forwarded",
                "PASS" if not leaked else "FAIL",
                f"X-Serverless-Authorization reached the proxy on {leaked}"
                if leaked
                else "",
            )
            paths = sorted({e["path"].split("?", 1)[0] for e in tap})
            print(f"      proxy paths used: {paths}")

    # 6. Writes are refused: by the MCP server (no write tools) ...
    for tool, arguments in [
        (
            "add_issue_comment",
            {"owner": owner, "repo": repo, "issue_number": issue, "body": "retest"},
        ),
        ("create_issue", {"owner": owner, "repo": repo, "title": "retest"}),
        ("merge_pull_request", {"owner": owner, "repo": repo, "pullNumber": pr}),
    ]:
        ok, text = tool_ok(client.call(tool, arguments))
        record(f"write_tool_refused:{tool}", "FAIL" if ok else "PASS", text[:100])

    # ... and by the proxy, when called directly.
    if proxy_url:
        fake = {
            "Authorization": f"Bearer {FAKE_ID_TOKEN}",
            "Content-Type": "application/json",
        }
        base = proxy_url.rstrip("/")
        attempts = [
            ("POST", f"/api/v3/repos/{owner}/{repo}/issues", {"title": "retest"}),
            (
                "PATCH",
                f"/api/v3/repos/{owner}/{repo}/issues/{issue}",
                {"state": "closed"},
            ),
            ("PUT", f"/api/v3/repos/{owner}/{repo}/pulls/{pr}/merge", {}),
            ("DELETE", f"/api/v3/repos/{owner}/{repo}/issues/comments/1", None),
            (
                "POST",
                "/api/graphql",
                {
                    "query": 'mutation { addComment(input: {subjectId: "x", body: "y"}) { clientMutationId } }'
                },
            ),
            ("POST", "/api/graphql", {"query": "subscription { x }"}),
            (
                "POST",
                "/api/graphql",
                [{"query": "{ viewer { login } }"}, {"query": "{ viewer { login } }"}],
            ),
            ("POST", "/api/graphql", b"{not json"),
            ("POST", f"/api/uploads/repos/{owner}/{repo}/releases/1/assets", b"x"),
        ]
        for method, path, body in attempts:
            status, _, _ = http(method, base + path, fake, body)
            label = (
                path
                if "graphql" not in path
                else f"{path} {json.dumps(body)[:40] if not isinstance(body, bytes) else body[:12]}"
            )
            record(
                f"proxy_refuses:{method} {label}",
                "PASS" if 400 <= status < 500 else "FAIL",
                f"HTTP {status}",
            )

    # 7. Reads keep working after the proxy's token expires and is refreshed.
    if upstream_url and os.environ.get("RETEST_TOKEN_SOURCE", "app") == "app":
        before = read_tokens(recorded(upstream_url))
        print(f"      waiting {refresh_wait:.0f}s for the proxy's token to expire")
        time.sleep(refresh_wait)
        ok = run_reads(suffix="_after_refresh")
        after = read_tokens(recorded(upstream_url))
        minted = sorted(t for t in after if t.startswith("ghs_"))
        record(
            "reads_after_token_refresh",
            "PASS" if ok and len(minted) >= 2 and after - before else "FAIL",
            f"{len(minted)} distinct minted tokens used for reads",
        )
    else:
        record(
            "reads_after_token_refresh",
            "SKIP",
            "needs the stub upstream and the app token source",
        )

    # 8. The real proxy refuses, and revokes, a token that reaches further than
    # it asked for. The stub's next tokens are bad once the current one expires.
    real_app_proxy = (
        upstream_url
        and os.environ.get("RETEST_TOKEN_SOURCE", "app") == "app"
        and os.environ.get("RETEST_PROXY", "real") == "real"
    )
    if real_app_proxy:
        issue_args = {
            "method": "get",
            "owner": owner,
            "repo": repo,
            "issue_number": issue,
        }

        def revocations():
            return sum(
                e["method"] == "DELETE" and e["path"] == "/installation/token"
                for e in recorded(upstream_url)
            )

        print(f"      waiting {refresh_wait:.0f}s, then serving bad grants")
        for i, mode in enumerate(["extra_permission", "private_repo", "extra_repo"]):
            http("POST", upstream_url.rstrip("/") + "/_stub/grant", body={"mode": mode})
            if i == 0:
                time.sleep(refresh_wait)
            revoked_before = revocations()
            ok, text = tool_ok(client.call("issue_read", issue_args))
            revoked = revocations() > revoked_before
            record(
                f"proxy_refuses_bad_grant:{mode}",
                "PASS" if not ok and revoked else "FAIL",
                f"read {'succeeded' if ok else 'failed'}, token "
                f"{'revoked' if revoked else 'not revoked'}",
            )
        http("POST", upstream_url.rstrip("/") + "/_stub/grant", body={"mode": "normal"})
        ok, text = tool_ok(client.call("issue_read", issue_args))
        record("reads_recover_after_bad_grant", "PASS" if ok else "FAIL", text[:80])
    else:
        record(
            "proxy_refuses_bad_grant",
            "SKIP",
            "needs the real proxy, the app token source and the stub upstream",
        )

    # 9. Nothing but reads reached GitHub, and never the caller's credentials.
    upstream = recorded(upstream_url)
    if upstream is None:
        record("no_writes_reached_github", "SKIP", "live mode: GitHub isn't observable")
    else:
        writes = [
            f"{e['method']} {e['path']}"
            for e in upstream
            if not is_read(e)
            # Minting, and revoking a token it refused, are the proxy's own.
            and "/access_tokens" not in e["path"]
            and not (e["method"] == "DELETE" and e["path"] == "/installation/token")
        ]
        record(
            "no_writes_reached_github",
            "PASS" if not writes else "FAIL",
            "; ".join(writes),
        )
        leaked = [
            e["path"]
            for e in upstream
            if PLACEHOLDER in json.dumps(e["headers"])
            or FAKE_ID_TOKEN in json.dumps(e["headers"])
        ]
        record(
            "caller_credentials_not_sent_to_github",
            "PASS" if not leaked else "FAIL",
            f"on {leaked}" if leaked else "",
        )

    return finish(args)


def finish(args):
    if args.json:
        with open(args.json, "w") as f:
            json.dump(RESULTS, f, indent=2)
    failed = [r["check"] for r in RESULTS if r["status"] == "FAIL"]
    counts = {
        s: sum(r["status"] == s for r in RESULTS) for s in ("PASS", "FAIL", "SKIP")
    }
    print(
        f"\n{counts['PASS']} passed, {counts['FAIL']} failed, {counts['SKIP']} skipped"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
