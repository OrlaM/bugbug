"""Call a remote HTTP MCP server with a Google identity token.

Our own MCP services (such as the shared GitHub MCP service) run on Cloud Run
behind IAM, so each request needs a Google-signed identity token. Cloud Run reads
it from ``Authorization``, or from ``X-Serverless-Authorization`` when that is
present, which leaves ``Authorization`` free for the service itself. The token
lives about an hour and an agent run can last longer, so a fixed ``headers``
value would stop working partway through.

Claude Code sets a remote server's headers once per connection, but it supports a
``headersHelper``: a shell command that prints the headers as JSON. Claude Code
runs it each time it connects or reconnects. When a tool call gets a 401 or 403,
it runs the helper again, reconnects with the new headers and retries the call
once. See https://code.claude.com/docs/en/mcp#use-dynamic-headers-for-custom-authentication.

So :func:`google_id_token_mcp_server` keeps a token file fresh with
:func:`hackbot_runtime.wif.identity_token_file`, and points the server's
``headersHelper`` at a small command that reads the current token from that file.
When the connection's token expires, the next call gets a 401 and the retry picks
up the token the background thread has written since.
"""

import contextlib
import json
import logging
import shlex
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from hackbot_runtime import wif

log = logging.getLogger("hackbot_runtime.mcp_auth")

# Prints the fixed headers in argv[3] (a JSON object) plus "<argv[2]>: Bearer
# <token>", with the token read from the file in argv[1]. It uses the standard
# library only so it starts fast (Claude Code gives a helper 10 seconds), and
# json.dumps keeps the output valid whatever the file holds.
_HELPER_SCRIPT = (
    "import json, sys; "
    "token_file, header, headers = sys.argv[1], sys.argv[2], json.loads(sys.argv[3]); "
    "headers[header] = 'Bearer ' + open(token_file, encoding='utf-8').read().strip(); "
    "print(json.dumps(headers))"
)


def headers_helper_command(
    token_file: Path,
    *,
    token_header: str = "Authorization",
    static_headers: Mapping[str, str] | None = None,
) -> str:
    """The ``headersHelper`` shell command that sends the token in ``token_file``.

    It prints ``static_headers`` plus ``token_header: Bearer <token>``. Keeping
    the fixed headers in the helper's output, rather than in the server's
    ``headers``, makes the helper the only source of every header, so Claude Code
    treats an auth failure as something a fresh run of the helper can fix.

    It runs this interpreter in isolated mode (``-I``), so neither the working
    directory nor ``PYTHON*`` variables can change what it imports.
    """
    return shlex.join(
        [
            sys.executable,
            "-I",
            "-c",
            _HELPER_SCRIPT,
            str(token_file),
            token_header,
            json.dumps(dict(static_headers or {})),
        ]
    )


def service_audience(url: str) -> str:
    """The identity token audience for a Cloud Run service from its endpoint URL.

    Cloud Run accepts a token whose audience is the service's URL, so this drops
    the path, query and fragment from ``url``.
    """
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        raise ValueError(f"Not an absolute URL: {url!r}")
    return f"{parts.scheme}://{parts.netloc}"


@contextlib.contextmanager
def google_id_token_mcp_server(
    url: str,
    *,
    name: str,
    audience: str | None = None,
    token_header: str = "Authorization",
    static_headers: Mapping[str, str] | None = None,
    refresh_seconds: float = wif.DEFAULT_REFRESH_INTERVAL,
    token_file: Path | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield an HTTP MCP server config that authenticates with an identity token.

    The token goes in ``token_header`` as ``Bearer <token>``, next to any
    ``static_headers``. ``audience`` defaults to the service URL derived from
    ``url``. The token is fetched before this yields, so a missing service
    account fails the run here rather than as a 401 in the middle of it. It is
    refreshed in the background until the context exits, so keep the context
    open for the whole agent session.
    """
    if static_headers and token_header.lower() in {h.lower() for h in static_headers}:
        raise ValueError(f"static_headers already sets {token_header}")
    audience = audience or service_audience(url)
    with wif.identity_token_file(
        audience,
        provider_id=f"{name}-mcp",
        name=f"{name} MCP",
        refresh_seconds=refresh_seconds,
        token_file=token_file,
    ) as path:
        log.info(
            "%s MCP auth: Google identity token in %s (audience %s, refresh every %ss)",
            name,
            token_header,
            audience,
            refresh_seconds,
        )
        yield {
            "type": "http",
            "url": url,
            "headersHelper": headers_helper_command(
                path, token_header=token_header, static_headers=static_headers
            ),
        }
