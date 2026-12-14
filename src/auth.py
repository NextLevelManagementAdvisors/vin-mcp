"""OAuth 2.1 personal-auth provider for vin-mcp.

Vendored / adapted from crumrine/fastmcp-personal-auth (MIT). Differences:
- Password is **mandatory** if configured — no auto-approve based solely on
  redirect-domain allowlist. The original library auto-approved when the
  redirect domain was on the allowlist (e.g., claude.ai), which meant any
  claude.ai user who knew our URL could connect. Even though vPIC data is
  public, we still gate the server so it is not used as an open relay against
  NHTSA's rate limiter on our IP.
- Password collection happens via a session cookie set by `/login` (see
  src/login_views.py), which is consumed on `/authorize` by checking
  params.state for the issued session id.

Flow:
  1. claude.ai -> GET /authorize?client_id=...&redirect_uri=https://claude.ai/...
  2. Our middleware (login_views) checks for `vin_authed=1` cookie.
     - missing -> 302 -> /login?return=<original URL>
     - /login renders password form, validates against MCP_OWNER_PASSWORD,
       sets cookie, redirects back to /authorize
  3. FastMCP's OAuth handler now runs authorize(); we accept the request
     because the cookie was set (state-side proof of human auth).
"""

from __future__ import annotations

import json
import secrets
import time
import logging
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from fastmcp.server.auth.providers.in_memory import InMemoryOAuthProvider
from mcp.server.auth.provider import (
    RegistrationError,
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from mcp.server.auth.settings import ClientRegistrationOptions

from src.redirects import (
    legacy_domain_matches,
    redirect_uri_matches,
    resolve_allowed_redirects,
)

logger = logging.getLogger("vin-auth")

DEFAULT_ACCESS_TOKEN_EXPIRY = 30 * 24 * 60 * 60  # 30 days
DEFAULT_STATE_DIR = ".oauth-state"


class VinPersonalAuthProvider(InMemoryOAuthProvider):
    """OAuth 2.1 provider for single-operator vin-mcp.

    The login_views.py module is responsible for password validation; this
    provider only sees authorize requests that have already passed the
    password gate (proven via the `vin_authed=1` cookie which login_views
    sets after a successful POST /login).

    What we still enforce here:
    - Redirect URI domain allowlist (defense-in-depth)
    - Token persistence to a JSON file (survives restarts)
    - Token expiry (default 30 days, refresh tokens don't expire)
    """

    def __init__(
        self,
        base_url: str,
        allowed_redirect_domains: Optional[list[str]] = None,
        access_token_expiry_seconds: int = DEFAULT_ACCESS_TOKEN_EXPIRY,
        state_dir: Optional[str] = None,
        allowed_redirect_patterns: Optional[list[str]] = None,
    ):
        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
        )

        self.allowed_redirect_domains = (
            allowed_redirect_domains
            if allowed_redirect_domains is not None
            else ["claude.ai", "claude.com", "localhost"]
        )
        # Documented AI-client callbacks (Claude, loopback, Cursor/Grok Bot, ChatGPT) + env overrides;
        # None = MCP_ALLOWED_REDIRECTS=any (unrestricted). Legacy domains above stay honoured (union).
        self.allowed_redirect_patterns = (
            allowed_redirect_patterns
            if allowed_redirect_patterns is not None
            else resolve_allowed_redirects()
        )
        self.access_token_expiry_seconds = access_token_expiry_seconds
        self._state_dir = Path(state_dir or DEFAULT_STATE_DIR)
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._access_to_refresh_map: dict[str, str] = {}
        self._refresh_to_access_map: dict[str, str] = {}
        self._load_state()

    def _state_file(self) -> Path:
        return self._state_dir / "oauth_tokens.json"

    def _load_state(self):
        f = self._state_file()
        if not f.exists():
            return
        try:
            data = json.loads(f.read_text())
            for k, v in data.get("clients", {}).items():
                self.clients[k] = OAuthClientInformationFull(**v)
            for k, v in data.get("access_tokens", {}).items():
                self.access_tokens[k] = AccessToken(**v)
            for k, v in data.get("refresh_tokens", {}).items():
                self.refresh_tokens[k] = RefreshToken(**v)
            self._access_to_refresh_map = data.get("a2r", {})
            self._refresh_to_access_map = data.get("r2a", {})
            logger.info(
                "Loaded OAuth state: %d clients, %d access tokens",
                len(self.clients),
                len(self.access_tokens),
            )
        except Exception as e:
            logger.warning("Failed to load OAuth state from %s: %s", f, e)

    def _save_state(self):
        def serialize(obj):
            if hasattr(obj, "model_dump"):
                return obj.model_dump(mode="json")
            return {
                "token": obj.token,
                "client_id": obj.client_id,
                "scopes": obj.scopes,
                "expires_at": obj.expires_at,
            }

        data = {
            "clients": {k: v.model_dump(mode="json") for k, v in self.clients.items()},
            "access_tokens": {k: serialize(v) for k, v in self.access_tokens.items()},
            "refresh_tokens": {k: serialize(v) for k, v in self.refresh_tokens.items()},
            "a2r": self._access_to_refresh_map,
            "r2a": self._refresh_to_access_map,
        }
        self._state_file().write_text(json.dumps(data, indent=2))

    def _is_redirect_allowed(self, redirect_uri: str) -> bool:
        """Allowed if it matches the client-callback patterns OR the legacy domain list."""
        if self.allowed_redirect_patterns is None:  # MCP_ALLOWED_REDIRECTS=any
            return True
        if redirect_uri_matches(redirect_uri, self.allowed_redirect_patterns):
            return True
        return legacy_domain_matches(redirect_uri, self.allowed_redirect_domains or [])

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # Reject at registration (HTTP 400 invalid_redirect_uri) instead of failing later at /authorize.
        for uri in client_info.redirect_uris or []:
            if not self._is_redirect_allowed(str(uri)):
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description=f"Redirect URI '{uri}' is not allowed.",
                )
        await super().register_client(client_info)
        self._save_state()

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        redirect = str(params.redirect_uri) if params.redirect_uri else ""
        if not self._is_redirect_allowed(redirect):
            raise AuthorizeError(
                error="access_denied",
                error_description="Redirect URI domain not allowed.",
            )
        # Password gate is enforced by login_views before this is called.
        result = await super().authorize(client, params)
        self._save_state()
        return result

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        if authorization_code.code not in self.auth_codes:
            raise TokenError(
                "invalid_grant", "Authorization code not found or already used."
            )

        del self.auth_codes[authorization_code.code]

        access_token_value = f"vin_{secrets.token_hex(32)}"
        refresh_token_value = f"vir_{secrets.token_hex(32)}"
        access_token_expires_at = int(time.time() + self.access_token_expiry_seconds)

        if client.client_id is None:
            raise TokenError("invalid_client", "Client ID is required")

        self.access_tokens[access_token_value] = AccessToken(
            token=access_token_value,
            client_id=client.client_id,
            scopes=authorization_code.scopes,
            expires_at=access_token_expires_at,
        )
        self.refresh_tokens[refresh_token_value] = RefreshToken(
            token=refresh_token_value,
            client_id=client.client_id,
            scopes=authorization_code.scopes,
            expires_at=None,
        )

        self._access_to_refresh_map[access_token_value] = refresh_token_value
        self._refresh_to_access_map[refresh_token_value] = access_token_value
        self._save_state()

        return OAuthToken(
            access_token=access_token_value,
            token_type="Bearer",
            expires_in=self.access_token_expiry_seconds,
            refresh_token=refresh_token_value,
            scope=" ".join(authorization_code.scopes),
        )

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        result = await super().exchange_refresh_token(client, refresh_token, scopes)
        self._save_state()
        return result

    async def revoke_token(self, token):
        await super().revoke_token(token)
        self._save_state()
