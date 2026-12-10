#!/usr/bin/env bash
# Retest the GitHub MCP service through the auth proxy. See ../README.md.
#
#   retest.sh                 Docker: the real proxy, built from source, and a
#                             stub GitHub. No token needed.
#   retest.sh --stub-proxy    A stand-in proxy instead of the real one.
#   retest.sh --live          Docker: the real proxy against real GitHub. Needs
#                             RETEST_LIVE_PAT (a fine-grained, read-only token
#                             for public repositories), RETEST_ISSUE and
#                             RETEST_PR (numbers in RETEST_REPO).
#   retest.sh --native        No Docker: a github-mcp-server binary
#                             (GITHUB_MCP_SERVER_BIN), and the real proxy run
#                             with uv. GITHUB_HOST is http://localhost, so the
#                             https check is skipped.
#
# Exits non-zero if any check fails.

set -euo pipefail
cd "$(dirname "$0")"

mode=docker
export RETEST_PROXY=real
for arg in "$@"; do
  case "$arg" in
    --stub-proxy) RETEST_PROXY=stub ;;
    --live) export RETEST_MODE=live ;;
    --native) mode=native ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

work=$(mktemp -d)
cleanup_dir() { rm -rf "$work"; }

if [ "${RETEST_MODE:-stub}" = live ]; then
  : "${RETEST_LIVE_PAT:?--live needs RETEST_LIVE_PAT, a fine-grained read-only token}"
  : "${RETEST_ISSUE:?--live needs RETEST_ISSUE, an issue number in ${RETEST_REPO:-mozilla-mobile/firefox-ios}}"
  : "${RETEST_PR:?--live needs RETEST_PR, a pull request number in ${RETEST_REPO:-mozilla-mobile/firefox-ios}}"
  if [ "$mode" = native ] || [ "$RETEST_PROXY" = stub ]; then
    echo "--live runs the real proxy in Docker only" >&2; exit 2
  fi
  export RETEST_TOKEN_SOURCE=static
  export RETEST_STATIC_TOKEN="$RETEST_LIVE_PAT"
  export RETEST_API_URL=https://api.github.com
  export RETEST_RAW_URL=https://raw.githubusercontent.com
fi

# A throwaway App key for the real proxy's app token source; the stub GitHub
# accepts any. Never a real key.
if [ "$RETEST_PROXY" = real ] && [ "${RETEST_TOKEN_SOURCE:-app}" = app ]; then
  openssl genrsa -out "$work/app-key.pem" 2048 2>/dev/null
  RETEST_APP_PRIVATE_KEY=$(cat "$work/app-key.pem")
  export RETEST_APP_PRIVATE_KEY
fi

if [ "$mode" = native ]; then
  bin="${GITHUB_MCP_SERVER_BIN:?--native needs GITHUB_MCP_SERVER_BIN, a github-mcp-server binary}"
  pids=()
  cleanup() { kill "${pids[@]}" 2>/dev/null || true; wait 2>/dev/null || true; cleanup_dir; }
  trap cleanup EXIT
  upstream=${RETEST_UPSTREAM_PORT:-19000} proxy=${RETEST_PROXY_PORT:-18080}
  tap=${RETEST_TAP_PORT:-18443} mcp=${RETEST_MCP_PORT:-18082}
  PORT=$upstream STUB_TOKEN_TTL_SECONDS=${RETEST_TOKEN_TTL_SECONDS:-8} \
    STUB_STATIC_TOKEN=github_pat_retest_static \
    python3 stub.py upstream 2>"$work/upstream.log" & pids+=($!)
  if [ "$RETEST_PROXY" = real ]; then
    # Exec, so the recorded pid is the proxy's own and cleanup stops it.
    (cd ../../.. && PORT=$proxy \
      GITHUB_PROXY_TOKEN_SOURCE=${RETEST_TOKEN_SOURCE:-app} \
      GITHUB_PROXY_STATIC_TOKEN=github_pat_retest_static \
      GITHUB_PROXY_APP_ID=1 GITHUB_PROXY_APP_INSTALLATION_ID=1 \
      GITHUB_PROXY_APP_PRIVATE_KEY="${RETEST_APP_PRIVATE_KEY:-}" \
      GITHUB_PROXY_APP_PERMISSIONS=${RETEST_APP_PERMISSIONS:-contents:read,issues:read,metadata:read,pull_requests:read} \
      GITHUB_PROXY_REPOS=${RETEST_REPO:-mozilla-mobile/firefox-ios} \
      GITHUB_PROXY_TOKEN_REFRESH_MARGIN_SECONDS=2 \
      GITHUB_PROXY_API_URL=http://127.0.0.1:$upstream \
      GITHUB_PROXY_RAW_URL=http://127.0.0.1:$upstream/raw \
      exec uv run --quiet --frozen --package github-proxy python -m github_proxy) \
      2>"$work/proxy.log" & pids+=($!)
  else
    PORT=$proxy STUB_PROXY_API_URL=http://127.0.0.1:$upstream \
      STUB_PROXY_TOKEN_SOURCE=${RETEST_TOKEN_SOURCE:-app} \
      STUB_PROXY_STATIC_TOKEN=github_pat_retest_static \
      STUB_PROXY_REFRESH_MARGIN_SECONDS=2 \
      python3 stub.py proxy 2>"$work/proxy.log" & pids+=($!)
  fi
  PORT=$tap TAP_TARGET=http://127.0.0.1:$proxy python3 stub.py tap 2>"$work/tap.log" & pids+=($!)
  GITHUB_HOST=http://localhost:$tap "$bin" http --read-only \
    --tools=pull_request_read,issue_read --port "$mcp" --listen-host 127.0.0.1 \
    2>"$work/mcp.log" & pids+=($!)
  for _ in $(seq 120); do
    curl -fsS "http://127.0.0.1:$proxy/health" >/dev/null 2>&1 && break
    sleep 0.5
  done
  status=0
  MCP_URL=http://127.0.0.1:$mcp/ MCP_GITHUB_HOST=http://localhost:$tap \
    TAP_URL=http://127.0.0.1:$tap PROXY_URL=http://127.0.0.1:$proxy \
    UPSTREAM_URL=http://127.0.0.1:$upstream RETEST_ALLOW_LOOPBACK_HOST=1 \
    python3 retest.py || status=$?
  if [ "$status" -ne 0 ]; then
    echo; echo "--- proxy log ---"; tail -n 40 "$work/proxy.log"
  fi
  exit "$status"
fi

# A --profile flag replaces COMPOSE_PROFILES rather than adding to it, so the
# runner's profile is added here, in the environment, for run and down.
export COMPOSE_PROFILES=$RETEST_PROXY-proxy
all_profiles=$RETEST_PROXY-proxy,run
# RETEST_COMPOSE_OVERRIDE: an extra Compose file layered on top, for local
# changes such as container labels.
compose() { docker compose -f compose.yml ${RETEST_COMPOSE_OVERRIDE:+-f "$RETEST_COMPOSE_OVERRIDE"} "$@"; }
cleanup() { COMPOSE_PROFILES=$all_profiles compose down -v --remove-orphans >/dev/null 2>&1 || true; cleanup_dir; }
trap cleanup EXIT

compose up -d --build --wait --wait-timeout 300
status=0
COMPOSE_PROFILES=$all_profiles compose run --rm retest || status=$?
if [ "$status" -ne 0 ]; then
  echo; echo "--- service logs ---"
  compose logs --no-color --tail 50
fi
exit "$status"
