"""Redirect-URI policy for the OAuth provider (which MCP clients may receive authorization codes).

Dynamic Client Registration is open, so anyone can register a client with any redirect URI. The
redirect allowlist stops a phishing page from getting a signed-in operator to approve a client whose
callback is an attacker's URL. The operator login gate (Google/password) still runs before /authorize;
this list only decides which *client callbacks* may receive codes.

Built-in list = the callbacks documented by each AI client vendor (sources in docs/client-auth.md).
Env (all optional):
  MCP_ALLOWED_REDIRECTS     comma-separated patterns that REPLACE the built-in list ("any" = no
                            restriction, not recommended). Blank/unset = built-in list.
  MCP_EXTRA_REDIRECTS       comma-separated patterns ADDED to whichever list is in effect.
  MCP_OAUTH_REDIRECT_DOMAINS  legacy host-suffix list (e.g. claude.ai,chatgpt.com). Still honoured and
                            UNIONed with the patterns above so existing deployments never lose access.
Patterns: exact scheme+host, `:*` = any port, `*.example.com` = subdomains, a trailing `*` in the path
= prefix, empty path = any path. Userinfo, dot-segments and javascript:/data:/file:/vbscript: URIs never match.
"""
from __future__ import annotations

import fnmatch
import os
from collections.abc import Mapping
from urllib.parse import unquote, urlparse

KNOWN_CLIENT_REDIRECTS: dict[str, list[str]] = {
    # claude.ai web, Claude Desktop, mobile, Cowork: one fixed callback (claude.com is the new domain).
    "claude-hosted": [
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
    ],
    # Claude Code, Cursor desktop (http://localhost:8787/callback), Codex CLI and other RFC 8252
    # native clients: loopback on any port.
    "loopback-native": [
        "http://localhost:*",
        "http://127.0.0.1:*",
    ],
    # Cursor web agents / cloud agents (what Grok Bot's MCP connectors use).
    "cursor-hosted": [
        "https://www.cursor.com/agents/mcp/oauth/callback",
        "https://cursor.com/agents/mcp/oauth/callback",
    ],
    # ChatGPT connectors: stable URI when the AS advertises RFC 9207 issuer identification, otherwise the
    # per-connector callback-ID URI. These servers do not emit `iss`, so the callback-ID form is what is used.
    "chatgpt": [
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "https://chatgpt.com/connector/oauth/*",
    ],
}

ANY = {"*", "any"}
UNSAFE_SCHEMES = frozenset({"javascript", "data", "file", "vbscript"})


def _csv(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def default_redirects() -> list[str]:
    return [u for urls in KNOWN_CLIENT_REDIRECTS.values() for u in urls]


def resolve_allowed_redirects(environ: Mapping[str, str] | None = None) -> list[str] | None:
    """Allowed redirect patterns, or None for "no restriction"."""
    env = os.environ if environ is None else environ
    override = (env.get("MCP_ALLOWED_REDIRECTS") or "").strip()
    if override.lower() in ANY:
        return None
    patterns = _csv(override) or default_redirects()
    patterns += _csv(env.get("MCP_EXTRA_REDIRECTS"))
    return list(dict.fromkeys(patterns))


def _split_netloc(netloc: str) -> tuple[str, str | None]:
    if netloc.startswith("["):  # IPv6 literal
        end = netloc.find("]")
        host = netloc[1:end] if end != -1 else netloc
        rest = netloc[end + 1:] if end != -1 else ""
        return host.lower(), (rest[1:] if rest.startswith(":") else None)
    if ":" in netloc:
        host, port = netloc.rsplit(":", 1)
        return host.lower(), port
    return netloc.lower(), None


def redirect_uri_matches(uri: str, patterns: list[str]) -> bool:
    """True if `uri` matches any pattern (see module docstring for the pattern language)."""
    try:
        u = urlparse(uri)
        scheme = u.scheme.lower()
        if not scheme or scheme in UNSAFE_SCHEMES or not u.netloc:
            return False
        if "@" in u.netloc:  # userinfo bypass such as http://localhost@evil.com
            return False
        path = unquote(u.path or "")
        if any(seg in ("..", ".") for seg in path.split("/")):
            return False
        host, port = _split_netloc(u.netloc)
        if not host:
            return False
        for pat in patterns:
            p = urlparse(pat)
            if p.scheme.lower() != scheme:
                continue
            phost, pport = _split_netloc(p.netloc)
            if not (phost == host or ("*" in phost and fnmatch.fnmatchcase(host, phost))):
                continue
            if pport is not None and pport != "*" and pport != port:
                continue
            if pport is None and port is not None:
                continue
            ppath = p.path
            if ppath in ("", "/") and "*" not in ppath and p.netloc.endswith(":*"):
                return True  # loopback-style pattern: any path
            if ppath in ("", "/*") or fnmatch.fnmatchcase(path, ppath):
                return True
        return False
    except Exception:
        return False


def legacy_domain_matches(uri: str, domains: list[str]) -> bool:
    """Legacy MCP_OAUTH_REDIRECT_DOMAINS semantics: host equals a domain or is a subdomain of it."""
    try:
        parsed = urlparse(uri)
        if parsed.scheme.lower() in UNSAFE_SCHEMES or "@" in parsed.netloc:
            return False
        host = parsed.hostname or ""
        return any(host == d or host.endswith(f".{d}") for d in domains)
    except Exception:
        return False
