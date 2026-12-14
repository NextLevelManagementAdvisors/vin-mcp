"""FD-0396: redirect-URI policy for the OAuth provider (Claude, loopback, Cursor/Grok Bot, ChatGPT)."""
import json

import pytest
from fastmcp import FastMCP
from starlette.testclient import TestClient

from src.redirects import (
    KNOWN_CLIENT_REDIRECTS,
    legacy_domain_matches,
    redirect_uri_matches,
    resolve_allowed_redirects,
)
from src.auth import VinPersonalAuthProvider

DEFAULTS = resolve_allowed_redirects({})

ALLOWED = [
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "http://localhost:8787/callback",  # Cursor desktop
    "http://127.0.0.1:54321/callback",  # Claude Code
    "https://www.cursor.com/agents/mcp/oauth/callback",  # Cursor web / Grok Bot
    "https://cursor.com/agents/mcp/oauth/callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/abc123",
]
REJECTED = [
    "http://evil.example/cb",
    "https://evil.example/api/mcp/auth_callback",
    "https://claude.ai.evil.com/api/mcp/auth_callback",
    "https://claude.ai/other/path",
    "http://localhost@evil.com/cb",
    "https://chatgpt.com/connector/oauth/../x",
    "https://chatgpt.com/other",
    "javascript:alert(1)",
    "file:///etc/passwd",
    "",
]


@pytest.mark.parametrize("uri", ALLOWED)
def test_documented_client_callbacks_match(uri):
    assert redirect_uri_matches(uri, DEFAULTS)


@pytest.mark.parametrize("uri", REJECTED)
def test_other_callbacks_rejected(uri):
    assert not redirect_uri_matches(uri, DEFAULTS)


def test_known_groups_present():
    assert set(KNOWN_CLIENT_REDIRECTS) == {"claude-hosted", "loopback-native", "cursor-hosted", "chatgpt"}


def test_env_overrides():
    assert resolve_allowed_redirects({"MCP_ALLOWED_REDIRECTS": "any"}) is None
    assert resolve_allowed_redirects({"MCP_ALLOWED_REDIRECTS": "*"}) is None
    only = resolve_allowed_redirects({"MCP_ALLOWED_REDIRECTS": "https://a.example/cb"})
    assert only == ["https://a.example/cb"]
    extra = resolve_allowed_redirects({"MCP_EXTRA_REDIRECTS": "https://b.example/cb, https://claude.ai/api/mcp/auth_callback"})
    assert "https://b.example/cb" in extra and len(extra) == len(set(extra))
    assert resolve_allowed_redirects({"MCP_ALLOWED_REDIRECTS": "  "}) == DEFAULTS


def test_legacy_domains_still_honoured():
    assert legacy_domain_matches("https://x.cursor.com/a", ["cursor.com"])
    assert legacy_domain_matches("https://openai.com/a", ["openai.com"])
    assert not legacy_domain_matches("http://evilcursor.com/a", ["cursor.com"])
    assert not legacy_domain_matches("http://localhost@evil.com/a", ["localhost"])


def _app(tmp_path, **kw):
    provider = VinPersonalAuthProvider(base_url="https://x.nlma.io", state_dir=str(tmp_path / "state"), **kw)
    return TestClient(FastMCP("t", auth=provider).http_app(), base_url="https://x.nlma.io"), provider


def _register(client, uri):
    return client.post("/register", json={
        "redirect_uris": [uri], "client_name": "fd0396", "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
    })


@pytest.mark.parametrize("uri", ALLOWED)
def test_dcr_accepts_documented_callbacks(tmp_path, uri):
    client, _ = _app(tmp_path)
    assert _register(client, uri).status_code == 201


@pytest.mark.parametrize("uri", ["http://evil.example/cb", "https://claude.ai.evil.com/api/mcp/auth_callback"])
def test_dcr_rejects_unlisted_callbacks(tmp_path, uri):
    client, provider = _app(tmp_path)
    r = _register(client, uri)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_redirect_uri"
    assert not provider.clients


def test_legacy_domain_env_union(tmp_path):
    # A deployment that still sets MCP_OAUTH_REDIRECT_DOMAINS keeps those hosts AND gains the new list.
    client, _ = _app(tmp_path, allowed_redirect_domains=["claude.ai", "chatgpt.com", "openai.com", "localhost"])
    assert _register(client, "https://chatgpt.com/anything").status_code == 201  # legacy host match
    assert _register(client, "https://www.cursor.com/agents/mcp/oauth/callback").status_code == 201  # new
    assert _register(client, "http://evil.example/cb").status_code == 400


def test_any_disables_restriction(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_REDIRECTS", "any")
    client, _ = _app(tmp_path)
    assert _register(client, "http://evil.example/cb").status_code == 201
