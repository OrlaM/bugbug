"""Tests for calling a remote MCP server with a Google identity token."""

import itertools
import json
import subprocess
import threading

import pytest
from hackbot_runtime import mcp_auth, wif
from hackbot_runtime.providers import ProviderError


def _run_helper(command: str) -> dict:
    """Run a headersHelper command the way Claude Code does: in a shell."""
    out = subprocess.run(
        command, shell=True, check=True, capture_output=True, text=True
    )
    return json.loads(out.stdout)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://svc-abc-uc.a.run.app/mcp", "https://svc-abc-uc.a.run.app"),
        ("https://svc-abc-uc.a.run.app", "https://svc-abc-uc.a.run.app"),
        ("https://svc.example.com:8443/a/b?q=1#f", "https://svc.example.com:8443"),
    ],
)
def test_service_audience(url, expected):
    assert mcp_auth.service_audience(url) == expected


def test_service_audience_rejects_relative_url():
    with pytest.raises(ValueError, match="absolute"):
        mcp_auth.service_audience("/mcp")


def test_headers_helper_reads_the_current_token(tmp_path):
    # A path that needs quoting, to check the command survives the shell.
    token_file = tmp_path / "dir with 'quotes' $HOME" / "identity-token"
    token_file.parent.mkdir()
    command = mcp_auth.headers_helper_command(token_file)

    token_file.write_text("first.jwt\n")
    assert _run_helper(command) == {"Authorization": "Bearer first.jwt"}

    token_file.write_text("second.jwt")
    assert _run_helper(command) == {"Authorization": "Bearer second.jwt"}


def test_headers_helper_custom_token_header_and_static_headers(tmp_path):
    token_file = tmp_path / "identity-token"
    token_file.write_text("the.jwt")
    # Values with shell and JSON metacharacters, to check they arrive intact.
    static = {"Authorization": "Bearer placeholder", "X-Odd": "a \"b\" 'c' $d"}

    command = mcp_auth.headers_helper_command(
        token_file, token_header="X-Serverless-Authorization", static_headers=static
    )

    assert _run_helper(command) == {
        "X-Serverless-Authorization": "Bearer the.jwt",
        **static,
    }


def test_server_config_rejects_static_header_clashing_with_token(monkeypatch):
    monkeypatch.setattr(wif, "fetch_gcp_identity_token", lambda audience: "tok")

    with (
        pytest.raises(ValueError, match="already sets"),
        mcp_auth.google_id_token_mcp_server(
            "https://svc-abc-uc.a.run.app/mcp",
            name="github",
            static_headers={"authorization": "Bearer x"},
        ),
    ):
        pytest.fail("yielded a config with two Authorization headers")


def test_headers_helper_fails_without_token_file(tmp_path):
    command = mcp_auth.headers_helper_command(tmp_path / "missing")

    result = subprocess.run(command, shell=True, capture_output=True, text=True)

    assert result.returncode != 0
    assert result.stdout == ""


def test_server_config_fetches_token_for_service_url(monkeypatch, tmp_path):
    audiences = []

    def _fetch(audience):
        audiences.append(audience)
        return "the.jwt"

    monkeypatch.setattr(wif, "fetch_gcp_identity_token", _fetch)

    with mcp_auth.google_id_token_mcp_server(
        "https://svc-abc-uc.a.run.app/mcp",
        name="github",
        token_file=tmp_path / "tok",
    ) as server:
        assert server == {
            "type": "http",
            "url": "https://svc-abc-uc.a.run.app/mcp",
            "headersHelper": mcp_auth.headers_helper_command(tmp_path / "tok"),
        }
        assert _run_helper(server["headersHelper"]) == {
            "Authorization": "Bearer the.jwt"
        }
    assert audiences == ["https://svc-abc-uc.a.run.app"]


def test_server_config_fails_fast_without_identity(monkeypatch):
    def _fail(audience):
        raise ProviderError("no service account")

    monkeypatch.setattr(wif, "fetch_gcp_identity_token", _fail)

    with (
        pytest.raises(ProviderError, match="no service account"),
        mcp_auth.google_id_token_mcp_server(
            "https://svc-abc-uc.a.run.app/mcp", name="github"
        ),
    ):
        pytest.fail("yielded a server without a token")


def test_helper_picks_up_token_refreshed_after_expiry(monkeypatch):
    """A run that outlives the first token gets the refreshed one on reconnect.

    Claude Code re-runs the helper when a tool call gets a 401 (an expired
    token), so the helper must return what the background refresh last wrote.
    """
    fetches = itertools.count(1)
    refreshed = threading.Event()
    # Hold the background refresh until the test has checked the first token.
    release = threading.Event()

    def _fetch(audience):
        n = next(fetches)
        if n == 2:
            release.wait(5)
        elif n == 3:
            refreshed.set()
        return f"token-{n}"

    monkeypatch.setattr(wif, "fetch_gcp_identity_token", _fetch)

    with mcp_auth.google_id_token_mcp_server(
        "https://svc-abc-uc.a.run.app/mcp", name="github", refresh_seconds=0.01
    ) as server:
        command = server["headersHelper"]
        assert _run_helper(command) == {"Authorization": "Bearer token-1"}

        release.set()
        # token-3 being fetched means token-2's write has finished.
        assert refreshed.wait(5)
        assert _run_helper(command) != {"Authorization": "Bearer token-1"}


def test_identity_token_file_stops_refreshing_on_exit(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        wif, "fetch_gcp_identity_token", lambda audience: calls.append(1) or "tok"
    )

    with wif.identity_token_file(
        "aud", provider_id="test", name="Test", refresh_seconds=3600
    ) as token_file:
        assert token_file.read_text() == "tok"
        assert token_file.parent.stat().st_mode & 0o077 == 0
        thread = next(t for t in threading.enumerate() if t.name == "test-wif-refresh")

    thread.join(5)
    assert not thread.is_alive()
    assert calls == [1]
