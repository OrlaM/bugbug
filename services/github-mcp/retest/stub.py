"""Test doubles for the GitHub MCP retest. Standard library only.

One file, three roles, picked by the first argument:

``upstream``
    A fake GitHub (api.github.com and raw.githubusercontent.com) that records
    every request. It mints short-lived installation tokens, and refuses reads
    without a token it minted that hasn't expired (or the static token), so a
    proxy that doesn't refresh its token fails the retest.

``proxy``
    A minimal stand-in for services/github-proxy that follows the shared
    contract: GHES-style routes, reads only, the caller's Authorization
    replaced with its own token. Only for running the retest before the real
    proxy is available; it is not a security boundary and its GraphQL check is
    crude.

``tap``
    A recording pass-through placed between the MCP server and the proxy, so
    the retest can see exactly what the MCP server sends. With ``TAP_TLS_DIR``
    it serves https, with a certificate for ``TAP_TLS_NAME`` from a CA it
    makes on first start (``ca.pem`` in that directory), so the MCP server can
    be given an https, non-localhost GITHUB_HOST as it is when deployed.

Every role answers ``GET /_stub/recorded`` (what it received) and
``POST /_stub/reset``. The upstream also takes ``POST /_stub/grant`` with
``{"mode": ...}`` to make its next tokens reach too far (``extra_permission``,
``private_repo``, ``extra_repo``) or not (``normal``). Recorded headers are
kept in full: everything here is a test value, never a real token.
"""

import datetime
import http.server
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",  # codespell:ignore
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


class Recorder:
    def __init__(self):
        self._lock = threading.Lock()
        self._items = []

    def add(self, item):
        with self._lock:
            self._items.append(item)

    def all(self):
        with self._lock:
            return list(self._items)

    def reset(self):
        with self._lock:
            self._items.clear()


RECORDER = Recorder()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def forward(method, url, headers, body, timeout=30):
    """Send a request and return (status, headers, body), whatever the status."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            return resp.status, list(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, list(e.headers.items()), e.read()
    except OSError as e:  # can't connect: say so, rather than drop the connection
        body = json.dumps({"message": f"stub {ROLE}: {url}: {e}"}).encode()
        return 502, [("Content-Type", "application/json")], body


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write(f"[{ROLE}] {self.command} {self.path} {fmt % args}\n")

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def send(self, status, body=b"", content_type="application/json", headers=()):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        sent = {k.lower() for k, _ in headers}
        for k, v in headers:
            self.send_header(k, v)
        if "content-type" not in sent and content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_any(self):
        body = self._body()
        if self.path == "/_stub/recorded":
            return self.send(200, RECORDER.all())
        if self.path == "/_stub/reset":
            RECORDER.reset()
            return self.send(204)
        if self.path == "/_stub/grant":
            GRANT["mode"] = json.loads(body or b"{}").get("mode", "normal")
            return self.send(204)
        RECORDER.add(
            {
                "time": time.time(),
                "method": self.command,
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body[:4096].decode("utf-8", "replace"),
            }
        )
        return HANDLE(self, body)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = handle_any


# --- upstream: a fake GitHub ---------------------------------------------

TOKEN_TTL = float(os.environ.get("STUB_TOKEN_TTL_SECONDS", "3600"))
STATIC_TOKEN = os.environ.get("STUB_STATIC_TOKEN", "")
_minted = {}  # token -> expiry (epoch seconds)
_minted_lock = threading.Lock()
_mint_count = 0


REPO_OWNER = os.environ.get("STUB_REPO_OWNER", "mozilla-mobile")
GRANT = {"mode": "normal"}  # normal, extra_permission, private_repo, extra_repo


def _bearer(headers):
    value = headers.get("Authorization", "")
    parts = value.split(None, 1)
    if len(parts) == 2 and parts[0].lower() in ("bearer", "token"):
        return parts[1]
    return ""


def _token_ok(token):
    if STATIC_TOKEN and token == STATIC_TOKEN:
        return True
    with _minted_lock:
        expiry = _minted.get(token)
    return expiry is not None and time.time() < expiry


def _user(login):
    return {
        "login": login,
        "id": 1,
        "type": "User",
        "html_url": f"https://github.com/{login}",
    }


def _issue(owner, repo, number):
    return {
        "id": 1000 + number,
        "node_id": f"I_stub{number}",
        "number": number,
        "title": f"Stub issue {number}",
        "body": "Issue body from the stub upstream.",
        "state": "open",
        "user": _user("issue-author"),
        "labels": [],
        "comments": 0,
        "html_url": f"https://github.com/{owner}/{repo}/issues/{number}",
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-01T00:00:00Z",
    }


def _pull(owner, repo, number):
    ref = {"ref": "main", "sha": "0" * 40, "repo": {"full_name": f"{owner}/{repo}"}}
    return {
        "id": 2000 + number,
        "node_id": f"PR_stub{number}",
        "number": number,
        "title": f"Stub pull request {number}",
        "body": "Pull request body from the stub upstream.",
        "state": "open",
        "user": _user("pr-author"),
        "head": dict(ref, ref="feature"),
        "base": ref,
        "html_url": f"https://github.com/{owner}/{repo}/pull/{number}",
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-01T00:00:00Z",
        "merged": False,
        "draft": False,
    }


def handle_upstream(h, body):
    global _mint_count
    path = h.path.split("?", 1)[0]

    m = re.fullmatch(r"/app/installations/(\d+)/access_tokens", path)
    if m and h.command == "POST":
        try:
            request = json.loads(body or b"{}")
        except ValueError:
            request = {}
        with _minted_lock:
            _mint_count += 1
            token = f"ghs_stub{_mint_count:04d}" + "x" * 28
            expiry = time.time() + TOKEN_TTL
            _minted[token] = expiry
        expires_at = datetime.datetime.fromtimestamp(expiry, datetime.timezone.utc)
        # Like GitHub: what was asked for (all read here), plus metadata:read,
        # for the named repositories of the installation's account.
        permissions = {**(request.get("permissions") or {}), "metadata": "read"}
        repos = [
            {
                "name": name,
                "full_name": f"{REPO_OWNER}/{name}",
                "private": False,
                "visibility": "public",
            }
            for name in request.get("repositories") or []
        ]
        # A bad grant, set by the retest to check the proxy refuses it.
        mode = GRANT["mode"]
        if mode == "extra_permission":
            permissions["issues"] = "write"
        elif mode == "private_repo" and repos:
            repos[0].update(private=True, visibility="private")
        elif mode == "extra_repo":
            repos.append(
                {
                    "name": "other",
                    "full_name": f"{REPO_OWNER}/other",
                    "private": False,
                    "visibility": "public",
                }
            )
        return h.send(
            201,
            {
                "token": token,
                "expires_at": expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "permissions": permissions,
                "repository_selection": "selected",
                "repositories": repos,
            },
        )

    # Revoking an installation token: the proxy does this for a token it refuses.
    if path == "/installation/token" and h.command == "DELETE":
        with _minted_lock:
            _minted.pop(_bearer(h.headers), None)
        return h.send(204)

    m = re.fullmatch(r"/app/installations/(\d+)", path)
    if m and h.command == "GET":
        return h.send(
            200,
            {
                "id": int(m[1]),
                "permissions": {
                    "contents": "read",
                    "issues": "read",
                    "metadata": "read",
                    "pull_requests": "read",
                },
            },
        )

    # Repository metadata needs no token, so a proxy may check visibility
    # however it likes before minting.
    m = re.fullmatch(r"/repos/([^/]+)/([^/]+)", path)
    if m and h.command in ("GET", "HEAD"):
        owner, repo = m.groups()
        return h.send(
            200,
            {
                "id": 1,
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "owner": _user(owner),
                "private": False,
                "visibility": "public",
            },
        )

    if h.command not in ("GET", "HEAD") and path != "/graphql":
        # A write reached GitHub. The retest fails on any recorded write.
        return h.send(201, {"stub": "write accepted"})

    if not _token_ok(_bearer(h.headers)):
        return h.send(401, {"message": "Bad credentials"})

    if path == "/graphql":
        return h.send(
            200,
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "nodes": [],
                                "pageInfo": {
                                    "hasNextPage": False,
                                    "hasPreviousPage": False,
                                    "startCursor": "",
                                    "endCursor": "",
                                },
                                "totalCount": 0,
                            }
                        }
                    }
                }
            },
        )

    m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/issues/(\d+)", path)
    if m:
        return h.send(200, _issue(m[1], m[2], int(m[3])))
    m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/pulls/(\d+)", path)
    if m:
        return h.send(200, _pull(m[1], m[2], int(m[3])))
    if re.fullmatch(
        r"/repos/[^/]+/[^/]+/(issues|pulls)/\d+/(comments|files|reviews|commits)", path
    ):
        return h.send(200, [])
    if path.startswith("/raw/"):
        return h.send(200, "raw file from the stub upstream\n", "text/plain")
    return h.send(404, {"message": "Not Found"})


# --- proxy: a stand-in for services/github-proxy --------------------------

PROXY_API = os.environ.get("STUB_PROXY_API_URL", "http://localhost:9000").rstrip("/")
PROXY_RAW = os.environ.get("STUB_PROXY_RAW_URL", PROXY_API + "/raw").rstrip("/")
PROXY_TOKEN_SOURCE = os.environ.get("STUB_PROXY_TOKEN_SOURCE", "app")
PROXY_STATIC_TOKEN = os.environ.get("STUB_PROXY_STATIC_TOKEN", "")
PROXY_MARGIN = float(os.environ.get("STUB_PROXY_REFRESH_MARGIN_SECONDS", "2"))
_proxy_token = {"value": "", "expiry": 0.0}
_proxy_lock = threading.Lock()


def proxy_token():
    if PROXY_TOKEN_SOURCE == "static":
        return PROXY_STATIC_TOKEN
    with _proxy_lock:
        if time.time() < _proxy_token["expiry"] - PROXY_MARGIN:
            return _proxy_token["value"]
        status, _, body = forward(
            "POST",
            f"{PROXY_API}/app/installations/1/access_tokens",
            {
                "Authorization": "Bearer stub-app-jwt",
                "Content-Type": "application/json",
            },
            json.dumps(
                {
                    "permissions": {
                        "contents": "read",
                        "pull_requests": "read",
                        "metadata": "read",
                    }
                }
            ).encode(),
        )
        if status != 201:
            raise RuntimeError(f"minting failed: HTTP {status}")
        data = json.loads(body)
        expiry = datetime.datetime.strptime(data["expires_at"], "%Y-%m-%dT%H:%M:%SZ")
        _proxy_token["value"] = data["token"]
        _proxy_token["expiry"] = expiry.replace(
            tzinfo=datetime.timezone.utc
        ).timestamp()
        return _proxy_token["value"]


def _graphql_is_read(body):
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    if not isinstance(payload, dict) or not isinstance(payload.get("query"), str):
        return False  # batches and anything unexpected
    query = re.sub(r'"(?:\\.|[^"\\])*"|#[^\n]*', "", payload["query"]).strip()
    return not re.search(r"\b(mutation|subscription)\b", query)


def handle_proxy(h, body):
    path = h.path
    if path == "/health":
        return h.send(200, {"status": "ok"})
    if path.startswith("/api/uploads"):
        return h.send(403, {"message": "uploads are blocked"})
    if path.startswith("/api/v3/"):
        if h.command not in ("GET", "HEAD"):
            return h.send(405, {"message": "read-only"})
        target = PROXY_API + path[len("/api/v3") :]
    elif path.split("?", 1)[0] == "/api/graphql":
        if h.command != "POST" or not _graphql_is_read(body):
            return h.send(400, {"message": "only single read queries"})
        target = PROXY_API + "/graphql"
    elif path.startswith("/raw/"):
        if h.command not in ("GET", "HEAD"):
            return h.send(405, {"message": "read-only"})
        target = PROXY_RAW + path[len("/raw") :]
    else:
        return h.send(404, {"message": "Not Found"})
    headers = {
        k: v
        for k, v in h.headers.items()
        if k.lower() not in HOP_BY_HOP
        and k.lower() not in ("authorization", "x-serverless-authorization")
    }
    headers["Authorization"] = f"Bearer {proxy_token()}"
    status, resp_headers, resp_body = forward(h.command, target, headers, body or None)
    keep = [(k, v) for k, v in resp_headers if k.lower() not in HOP_BY_HOP]
    return h.send(status, resp_body, content_type=None, headers=keep)


# --- tap: a recording pass-through ----------------------------------------

TAP_TARGET = os.environ.get("TAP_TARGET", "http://localhost:8080").rstrip("/")


def handle_tap(h, body):
    headers = {k: v for k, v in h.headers.items() if k.lower() not in HOP_BY_HOP}
    status, resp_headers, resp_body = forward(
        h.command, TAP_TARGET + h.path, headers, body or None
    )
    keep = [(k, v) for k, v in resp_headers if k.lower() not in HOP_BY_HOP]
    return h.send(status, resp_body, content_type=None, headers=keep)


def make_certs(directory, name):
    """A throwaway CA and a certificate for ``name``, made once per volume."""
    ca, cert, key = (
        os.path.join(directory, f) for f in ("ca.pem", "cert.pem", "key.pem")
    )
    if all(os.path.exists(p) for p in (ca, cert, key)):
        return cert, key
    os.makedirs(directory, exist_ok=True)
    ca_key, csr, cnf = (
        os.path.join(directory, f) for f in ("ca-key.pem", "cert.csr", "openssl.cnf")
    )
    # Our own config, so the extensions don't depend on the image's openssl.cnf.
    with open(cnf, "w") as f:
        f.write(
            "[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = github-mcp retest\n"
            "[ca]\nbasicConstraints = critical, CA:TRUE\n"
            "keyUsage = critical, keyCertSign, cRLSign\nsubjectKeyIdentifier = hash\n"
            f"[leaf]\nbasicConstraints = CA:FALSE\nsubjectAltName = DNS:{name}\n"
            "keyUsage = critical, digitalSignature, keyEncipherment\n"
            "extendedKeyUsage = serverAuth\n"
        )

    def run(*args):
        subprocess.run(["openssl", *args], check=True, capture_output=True)

    run(
        "req",
        "-x509",
        "-config",
        cnf,
        "-extensions",
        "ca",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "2",
        "-subj",
        "/CN=github-mcp retest CA",
        "-keyout",
        ca_key,
        "-out",
        ca + ".tmp",
    )
    run(
        "req",
        "-new",
        "-config",
        cnf,
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-subj",
        f"/CN={name}",
        "-keyout",
        key,
        "-out",
        csr,
    )
    run(
        "x509",
        "-req",
        "-in",
        csr,
        "-CA",
        ca + ".tmp",
        "-CAkey",
        ca_key,
        "-CAcreateserial",
        "-days",
        "2",
        "-extfile",
        cnf,
        "-extensions",
        "leaf",
        "-out",
        cert,
    )
    os.rename(ca + ".tmp", ca)  # last, so ca.pem appearing means all are ready
    return cert, key


ROLES = {"upstream": handle_upstream, "proxy": handle_proxy, "tap": handle_tap}

if __name__ == "__main__":
    ROLE = sys.argv[1] if len(sys.argv) > 1 else ""
    if ROLE not in ROLES:
        sys.exit(f"usage: stub.py {{{'|'.join(ROLES)}}}")
    HANDLE = ROLES[ROLE]
    port = int(os.environ.get("PORT", "9000"))
    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)
    tls_dir = os.environ.get("TAP_TLS_DIR") if ROLE == "tap" else None
    if tls_dir:
        cert, key = make_certs(tls_dir, os.environ.get("TAP_TLS_NAME", "localhost"))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    scheme = "https" if tls_dir else "http"
    sys.stderr.write(f"[{ROLE}] listening on {scheme}://0.0.0.0:{port}\n")
    server.serve_forever()
