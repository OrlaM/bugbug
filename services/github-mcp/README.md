# GitHub MCP service

The official [github-mcp-server](https://github.com/github/github-mcp-server),
run for hackbot agents as one shared service:

```
agent ──MCP──▶ github-mcp ──GitHub API──▶ github-proxy ──read-only token──▶ GitHub
                (no secrets)               (holds the token)
```

- **Read-only, two tools.** It runs `http --read-only
--tools=pull_request_read,issue_read` (the `Dockerfile`'s `CMD`). The
  `actions` toolset is left out on purpose: `get_job_logs` downloads logs from
  blob storage directly, bypassing the proxy.
- **Every GitHub call goes through the proxy.** `GITHUB_HOST` is the proxy's
  base URL. The server treats it as a GitHub Enterprise Server host and calls
  `<host>/api/v3/`, `<host>/api/graphql` and `<host>/raw/`. One side effect: in
  GHES mode, issue and pull request search is keyword search, not semantic.
- **`GITHUB_HOST` must be https** unless the host is `localhost`, `127.0.0.1` or
  `::1`; the server refuses to start otherwise. Deployed, it's the proxy's
  Cloud Run URL.
- **It holds no secrets.** The proxy drops whatever `Authorization` the server
  sends and adds its own token.
- **Port 8082.** The server ignores `PORT`, so Cloud Run's container port must
  be 8082.

### What callers send in `Authorization`

The server rejects any `Authorization` value that isn't shaped like a GitHub
token (`ghp_`, `github_pat_`, `gho_`, `ghu_`, `ghs_`, or 40 hex characters) with
`400 Authorization header is badly formatted`, before any tool runs. It doesn't
check the token any further. So a Google identity token can't go in
`Authorization`. Callers send a fixed placeholder instead, for example
`Authorization: Bearer github_pat_hackbot_placeholder`. Deployed, the Google
identity token for Cloud Run IAM goes in `X-Serverless-Authorization`, which
Cloud Run checks in preference to `Authorization`. Don't use a `ghp_`
placeholder: for classic tokens the server looks up the token's scopes through
the proxy.

## Version

The `FROM` line in `Dockerfile` is the only place the server's version lives,
as a tag and a digest. Compose (`compose.yml`, `retest/compose.yml`) and the
deploy (`cloudbuild.yaml`) all build that file.

To bump it:

1. Pick the release and read its notes, and the diff of `pkg/utils/api.go`,
   `pkg/utils/token.go`, `pkg/http/` and the `issue_read` and
   `pull_request_read` tools since the current version.
2. Get the multi-arch index digest. With Docker:
   `docker buildx imagetools inspect ghcr.io/github/github-mcp-server:vX.Y.Z`
   (the top `Digest:`). Without Docker, `crane digest` gives the same.
3. Update the tag and digest on the `FROM` line, run the retest (below), and
   bump `VERSION`: a change to `VERSION` on the default branch is what deploys
   it to stage.

Dependabot's docker updates cover `services/*`, so it opens these bumps on its
own; they still need the retest and a `VERSION` bump.

## Local development

```bash
GITHUB_PROXY_STATIC_TOKEN=<read-only token> \
  docker compose -f services/github-mcp/compose.yml up -d --build
```

This builds the proxy from `services/github-proxy` and runs it with a static
token. Use a fine-grained token that can only read public repositories. The MCP
server listens at `http://127.0.0.1:8082/` on the host, and at
`http://github-mcp:8082/` inside the Compose project.

The MCP server shares the proxy container's network namespace, so the proxy is
`http://localhost:8080` to it. That satisfies the server's https-unless-localhost
rule without making or trusting certificates locally. The retest covers the
deployed shape.

`agents/bug-fix/compose.yml` includes this file and gives the agent
`GITHUB_MCP_URL=http://github-mcp:8082/`, so a local bug-fix run needs
`GITHUB_PROXY_STATIC_TOKEN` as well.

## Retest

`retest/retest.sh` starts the services and checks the MCP server through the
proxy:

| Check                                                                     | What it shows                                                                                                                        |
| ------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `github_host_https_non_localhost`                                         | `GITHUB_HOST` is `https://github-proxy.test`, behind TLS from a throwaway CA, as deployed                                            |
| `google_token_in_authorization`                                           | a Google-style ID token in `Authorization` is rejected (HTTP 400)                                                                    |
| `placeholder_authorization_accepted`                                      | the placeholder, with the ID token in `X-Serverless-Authorization`, is accepted                                                      |
| `tools_list_exact`                                                        | `tools/list` is exactly `issue_read` and `pull_request_read`                                                                         |
| `issue_read_get`, `pull_request_read_get`, `…_review_comments_graphql`    | reads work, over REST and GraphQL                                                                                                    |
| `authorization_passed_through_unchanged`, `identity_header_not_forwarded` | what the server sent the proxy: the placeholder, unchanged, and never `X-Serverless-Authorization`                                   |
| `write_tool_refused:*`                                                    | write tools don't exist on the server                                                                                                |
| `proxy_refuses:*`                                                         | the proxy refuses REST writes, GraphQL mutations, subscriptions, batches, unparsable bodies and uploads                              |
| `reads_after_token_refresh`                                               | reads keep working after the proxy's token expires and it mints a new one                                                            |
| `proxy_refuses_bad_grant:*`, `reads_recover_after_bad_grant`              | the real proxy refuses and revokes a minted token with extra permissions, a private repository or an extra repository, then recovers |
| `no_writes_reached_github`, `caller_credentials_not_sent_to_github`       | only reads reached GitHub, carrying only the proxy's token                                                                           |

```bash
services/github-mcp/retest/retest.sh               # Docker, real proxy, stub GitHub
services/github-mcp/retest/retest.sh --stub-proxy  # stand-in proxy (with or without --native)
services/github-mcp/retest/retest.sh --native      # no Docker; see below
```

The default needs no token. A stub GitHub (`retest/stub.py upstream`) records
every request and mints installation tokens that expire after 8 seconds, so the
refresh check fails if the proxy doesn't refresh. The proxy runs with the
`app` token source and a throwaway key made for each run. Set
`RETEST_APP_PERMISSIONS=contents:read,metadata:read,pull_requests:read` to run
it with the permissions the App may end up with. The stub doesn't enforce
permissions, so only `--live` shows what GitHub allows.
`RETEST_COMPOSE_OVERRIDE=<file>` layers an extra Compose file on top, for local
changes such as container labels.

**Live, opt-in:** `--live` runs the real proxy against GitHub with a static
token, to check that `issue_read` and `pull_request_read` work with a token
that has only Contents and Pull requests read permissions:

```bash
RETEST_LIVE_PAT=<fine-grained, read-only token> RETEST_ISSUE=<n> RETEST_PR=<n> \
  services/github-mcp/retest/retest.sh --live
```

The token reaches only the proxy container. GitHub-side checks (the token and
refresh checks against the stub) are skipped in this mode.

**Without Docker,** `--native` runs a `github-mcp-server` binary from the
release page (`GITHUB_MCP_SERVER_BIN=/path/to/github-mcp-server`) and the real
proxy with `uv` (Python 3.14). `GITHUB_HOST` is then `http://localhost`, so the
https check is skipped, and it doesn't test the pinned image.
