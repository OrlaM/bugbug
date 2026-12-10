"""A read-only GitHub API proxy that adds its own token.

github-mcp-server runs in GHES mode with ``GITHUB_HOST`` pointing here, so it
calls the GHES-style routes below, and this forwards them to GitHub:

- ``/api/v3/*`` to ``https://api.github.com/*``: GET and HEAD only.
- ``/api/graphql`` to ``https://api.github.com/graphql``: POST of one query.
- ``/raw/{owner}/{repo}/{ref}/{path}`` to ``https://raw.githubusercontent.com``:
  GET and HEAD only.
- ``/api/uploads/*``: refused.

(GITHUB_PROXY_API_URL and GITHUB_PROXY_RAW_URL replace the two GitHub hosts,
for tests against a stub.)

The caller's ``Authorization`` (a Google identity token) and every other
header not on an allowlist are dropped, so neither it nor a future
private-repo header ever reaches GitHub; this proxy's own token is added.

There is deliberately NO caller authentication in this code. The lock is the
network: the service only accepts internal traffic (Cloud Run internal-only
ingress), and the GitHub MCP service reaches it through the VPC. Anything on
that network can read through it, which is acceptable while access is
read-only and limited to the token's repositories. Private repositories will
need a real caller check here first (a separate header, checked and never
forwarded).
"""

import functools
import logging
import math
import re
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from urllib.parse import unquote

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from github_proxy.config import DEFAULT_API_URL, DEFAULT_RAW_URL, Settings
from github_proxy.graphql_guard import RejectedQuery, check_graphql_body
from github_proxy.rate_limit import RateLimiter
from github_proxy.tokens import TokenError, make_token_provider

logger = logging.getLogger(__name__)

ALL_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
READ_METHODS = {"GET", "HEAD"}

# The only request headers passed on to GitHub. An allowlist, so the caller's
# Authorization, any future private-repo header, cookies and anything else
# unexpected are dropped without having to be named.
FORWARDED_REQUEST_HEADERS = {
    "accept",
    "accept-encoding",
    "if-modified-since",
    "if-none-match",
    "range",
    "user-agent",
    "x-github-api-version",
}

# Hop-by-hop headers, which belong to one connection, and cookies, which
# nothing here should set on a caller.
DROPPED_RESPONSE_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "set-cookie",
    "te",  # codespell:ignore
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


def _error(status: int, message: str, **headers: str) -> JSONResponse:
    return JSONResponse({"message": message}, status_code=status, headers=headers)


def caller_address(request: Request) -> str:
    """The caller's address, for logs and rate limiting.

    On Cloud Run the client's address is the last X-Forwarded-For entry, added
    by Google's front end; earlier entries come from the caller and can't be
    trusted.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        last = forwarded.rsplit(",", 1)[-1].strip()
        if last:
            return last
    return request.client.host if request.client else "unknown"


def public_base_url(request: Request, settings: Settings) -> str:
    if settings.public_url:
        return settings.public_url
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    proto = proto.split(",", 1)[0].strip() or "https"
    host = request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


@functools.cache
def _url_prefix(url: str) -> re.Pattern[str]:
    return re.compile(re.escape(url.rstrip("/")) + "/", re.IGNORECASE)


def rewrite_github_urls(
    value: str,
    base: str,
    api_url: str = DEFAULT_API_URL,
    raw_url: str = DEFAULT_RAW_URL,
) -> str:
    """Point upstream API and raw URLs in a Link or Location header back here.

    The upstream URLs are GitHub's unless overridden (e.g. a stub in tests).
    """
    value = _url_prefix(api_url).sub(lambda _: f"{base}/api/v3/", value)
    return _url_prefix(raw_url).sub(lambda _: f"{base}/raw/", value)


def _upstream_path(request: Request, prefix: bytes) -> bytes | None:
    """The request's path after ``prefix``, still percent-encoded, or None if unsafe.

    The raw path is used so GitHub gets exactly what the caller sent. Dot
    segments are refused so a path can't step out of the route it matched.
    """
    raw = request.scope.get("raw_path") or request.url.path.encode()
    if not raw.startswith(prefix):
        # E.g. a percent-encoded prefix: it matched the route only once decoded.
        return None
    path = raw[len(prefix) :] or b"/"
    if not path.startswith(b"/"):
        return None
    decoded = unquote(path.decode("latin-1"))
    if "\\" in decoded or any(seg in (".", "..") for seg in decoded.split("/")):
        return None
    return path


def create_app(
    settings: Settings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
) -> FastAPI:
    settings = settings or Settings()
    api_base = httpx.URL(settings.api_url)
    raw_base = httpx.URL(settings.raw_url)
    for name, url, default in (
        ("GITHUB_PROXY_API_URL", settings.api_url, DEFAULT_API_URL),
        ("GITHUB_PROXY_RAW_URL", settings.raw_url, DEFAULT_RAW_URL),
    ):
        if url != default:
            logger.warning("%s is overridden: forwarding to %s, not GitHub", name, url)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Redirects go back to the caller, with Location rewritten, rather
        # than being followed here.
        client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=False,
        )
        app.state.client = client
        app.state.tokens = make_token_provider(settings, client, clock=clock)
        try:
            yield
        finally:
            await client.aclose()

    app = FastAPI(
        title="GitHub proxy",
        description="Read-only GitHub API proxy for the hackbot GitHub MCP service",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    limiter = RateLimiter(
        settings.rate_limit_per_minute, settings.rate_limit_burst, clock=monotonic
    )

    @app.middleware("http")
    async def log_and_limit(request: Request, call_next):
        start = monotonic()
        caller = caller_address(request)
        wait = None if request.url.path == "/health" else limiter.check(caller)
        if wait is not None:
            response: Response = _error(
                429, "rate limit exceeded", **{"Retry-After": str(math.ceil(wait))}
            )
        else:
            response = await call_next(request)
        # The path only: a query string could carry something secret. No
        # headers, so no token.
        logger.info(
            "%s %s %d %.1fms caller=%s",
            request.method,
            request.url.path,
            response.status_code,
            (monotonic() - start) * 1000,
            caller,
        )
        return response

    async def forward(
        request: Request,
        method: str,
        upstream_base: httpx.URL,
        raw_path: bytes,
        content: bytes | None = None,
    ) -> Response:
        # The host comes only from settings; the caller supplies the path.
        url = upstream_base.copy_with(
            raw_path=upstream_base.raw_path.rstrip(b"/") + raw_path
        )
        headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower() in FORWARDED_REQUEST_HEADERS
        }
        # Pass the caller's own Accept-Encoding through, or ask for none, so
        # the body can be streamed back exactly as GitHub sent it.
        headers.setdefault("accept-encoding", "identity")
        if content is not None:
            headers["content-type"] = "application/json"

        provider = request.app.state.tokens
        try:
            token = await provider.get_token()
        except TokenError as e:
            logger.error("No GitHub token: %s", e)
            return _error(503, "no GitHub token available")
        headers["authorization"] = f"Bearer {token}"

        client: httpx.AsyncClient = request.app.state.client
        upstream_request = client.build_request(
            method, url, headers=headers, content=content
        )
        try:
            upstream = await client.send(upstream_request, stream=True)
        except httpx.HTTPError as e:
            logger.warning("GitHub request failed: %s", type(e).__name__)
            return _error(502, "GitHub request failed")
        if upstream.status_code == 401:
            # A revoked or expired token: mint a new one next time.
            provider.invalidate(token)

        base = public_base_url(request, settings)

        async def body():
            # Closed here rather than in a background task, which doesn't run
            # if the caller goes away mid-response.
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()

        response = StreamingResponse(body(), status_code=upstream.status_code)
        for name, value in upstream.headers.multi_items():
            lower = name.lower()
            if lower in DROPPED_RESPONSE_HEADERS:
                continue
            if lower in ("link", "location"):
                value = rewrite_github_urls(
                    value, base, settings.api_url, settings.raw_url
                )
            response.raw_headers.append((lower.encode(), value.encode("latin-1")))
        return response

    @app.get("/health")
    async def health():
        """Health check for Cloud Run (not /healthz, which its front end takes)."""
        return {"status": "ok"}

    @app.api_route("/api/uploads", methods=ALL_METHODS)
    @app.api_route("/api/uploads/{path:path}", methods=ALL_METHODS)
    async def uploads(request: Request):
        return _error(403, "uploads are blocked")

    @app.api_route("/api/graphql", methods=ALL_METHODS)
    async def graphql(request: Request):
        if request.method != "POST":
            return _error(405, "GraphQL takes POST only", Allow="POST")
        limit = settings.max_graphql_body_bytes
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            return _error(413, "request body too large")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                return _error(413, "request body too large")
        try:
            forwarded = check_graphql_body(bytes(body))
        except RejectedQuery as e:
            return _error(400, f"rejected GraphQL request: {e}")
        return await forward(request, "POST", api_base, b"/graphql", forwarded)

    @app.api_route("/api/v3/{path:path}", methods=ALL_METHODS)
    async def rest(request: Request, path: str):
        if request.method not in READ_METHODS:
            return _error(405, "only GET and HEAD are allowed", Allow="GET, HEAD")
        raw_path = _upstream_path(request, b"/api/v3")
        if raw_path is None:
            return _error(400, "invalid path")
        # GraphQL only through /api/graphql, where it's checked.
        first = unquote(raw_path.decode("latin-1")).lstrip("/").split("/", 1)[0]
        if first.lower() == "graphql":
            return _error(404, "use /api/graphql")
        if request.url.query:
            raw_path += b"?" + request.url.query.encode("latin-1")
        return await forward(request, request.method, api_base, raw_path)

    @app.api_route("/raw/{path:path}", methods=ALL_METHODS)
    async def raw(request: Request, path: str):
        if request.method not in READ_METHODS:
            return _error(405, "only GET and HEAD are allowed", Allow="GET, HEAD")
        raw_path = _upstream_path(request, b"/raw")
        if raw_path is None:
            return _error(400, "invalid path")
        # owner/repo/ref/path, at least.
        if len([seg for seg in raw_path.split(b"/") if seg]) < 4:
            return _error(404, "expected /raw/{owner}/{repo}/{ref}/{path}")
        if request.url.query:
            raw_path += b"?" + request.url.query.encode("latin-1")
        return await forward(request, request.method, raw_base, raw_path)

    return app
