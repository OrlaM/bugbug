# The GitHub MCP service: the official github-mcp-server, read-only, with two
# tools, calling GitHub through the auth proxy (services/github-proxy).
#
# This FROM line is the only place the server's version lives. Compose
# (compose.yml, retest/compose.yml) builds this file, and so does the deploy
# (cloudbuild.yaml), so local runs, the retest and Cloud Run all use the same
# image. See README.md for how to bump it.
FROM ghcr.io/github/github-mcp-server:v2.3.0@sha256:f8ee4dedc7d5c8cb32854ab91cc92a31c55a8a5510708cf8742e9f9427588ca6

# GITHUB_HOST, the proxy's base URL, comes from the environment. The server
# treats it as a GitHub Enterprise Server host, so it calls <host>/api/v3/,
# <host>/api/graphql and <host>/raw/. It must be https unless the host is
# localhost, 127.0.0.1 or ::1.
#
# Only reads, and only these tools. Not the actions toolset: get_job_logs
# downloads logs from blob storage directly, bypassing the proxy.
#
# The server listens on 8082 and ignores PORT, so Cloud Run's container port
# must be 8082.
EXPOSE 8082
CMD ["http", "--read-only", "--tools=pull_request_read,issue_read"]
