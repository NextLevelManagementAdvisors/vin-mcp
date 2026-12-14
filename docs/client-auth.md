# Connecting AI clients to vin-mcp

Endpoint: `https://vin.nlma.io/mcp` (streamable HTTP). Sign-in is the operator login gate (Google allowlist or the owner password, see `src/login_views.py`) in front of OAuth 2.1 (authorization code + PKCE) with Dynamic Client Registration (`/register`). The gate is unchanged by FD-0396; it still runs before any authorization code is issued.

## Why clients were limited

DCR is open, so anyone can register a client with any callback URL. The provider therefore only lets a client receive authorization codes if its redirect URI is allowed. Before FD-0396 that check was a host-suffix list (`MCP_OAUTH_REDIRECT_DOMAINS`, code default `claude.ai,claude.com,localhost`), so a deployment only worked with Cursor (and so Grok Bot's MCP connectors) or ChatGPT if someone had added those hosts to its `.env`. Registration accepted anything and failed later at `/authorize`.

## Callback URLs (built in)

| Client | Registration | Redirect URI(s) | Source |
|---|---|---|---|
| Claude (claude.ai web, Claude Desktop, mobile, Cowork) | CIMD or DCR | `https://claude.ai/api/mcp/auth_callback` (also `https://claude.com/api/mcp/auth_callback`) | https://claude.com/docs/connectors/building/authentication |
| Claude Code | loopback | `http://localhost:<port>/callback`, `http://127.0.0.1:<port>/callback` (random port) | same page, "Callback URLs" |
| Cursor desktop | DCR | `http://localhost:8787/callback` | https://cursor.com/docs/mcp, "Static redirect URL" |
| Cursor web/cloud agents, **Grok Bot** MCP connectors | DCR | `https://www.cursor.com/agents/mcp/oauth/callback` | same Cursor page; seen live against vacode/vacourts on Dec 14 2026 |
| ChatGPT connectors | DCR | `https://chatgpt.com/connector_platform_oauth_redirect` (only when the server advertises RFC 9207 `iss`), otherwise `https://chatgpt.com/connector/oauth/{callback_id}` | https://developers.openai.com/plugins/build/auth, "Redirect URL". **Not verified live against ChatGPT.** |

FastMCP does not return the RFC 9207 `iss` parameter, so ChatGPT uses the per-connector `/connector/oauth/{callback_id}` form. Both forms are allowed.

## How the check works now

A redirect URI is allowed if it matches the built-in patterns above (or `MCP_ALLOWED_REDIRECTS` / `MCP_EXTRA_REDIRECTS`) **or** the legacy `MCP_OAUTH_REDIRECT_DOMAINS` host list. The union means an existing `.env` never loses access on upgrade. A disallowed callback is now refused at `/register` with HTTP 400 `invalid_redirect_uri`.

| Env | Effect |
|---|---|
| `MCP_ALLOWED_REDIRECTS` | comma-separated patterns that REPLACE the built-in list. `any` = no restriction (not recommended). Blank = built-in list. |
| `MCP_EXTRA_REDIRECTS` | comma-separated patterns ADDED to the list in effect. |
| `MCP_OAUTH_REDIRECT_DOMAINS` | legacy host-suffix list, still honoured. To narrow below it, unset it (or set it to a short list). |

Patterns: exact scheme+host, `:*` = any port, `*.example.com` = subdomains, trailing `/*` = path prefix. Userinfo (`http://localhost@evil.com`), dot-segments and `javascript:`/`data:`/`file:` never match. Tests: `pytest tests/test_redirects.py`.

## Host header protection

The container starts with `--host 0.0.0.0`, so fastmcp's loopback Host-header protection does not apply. fastmcp is pinned in `pyproject.toml` to the version running in prod (4.0.9, with mcp 2.2.0 resolved by it).

## Connecting

- **Claude (claude.ai / Desktop):** Settings, Connectors, Add custom connector, URL `https://vin.nlma.io/mcp`, no client id/secret.
- **Claude Code:** `claude mcp add --transport http vin https://vin.nlma.io/mcp`, then `/mcp`, Authenticate.
- **Cursor:** `mcp.json`: `{"mcpServers": {"vin": {"url": "https://vin.nlma.io/mcp"}}}`, then Connect.
- **Grok Bot:** add a custom MCP connector with URL `https://vin.nlma.io/mcp` and approve the sign-in.
- **ChatGPT:** Settings, Connectors (Developer mode), add an MCP server with URL `https://vin.nlma.io/mcp`, authentication OAuth, client id/secret blank.

## Deploy / rollback

**Merging to `main` deploys automatically**: `/opt/vin-mcp` is in `/opt/nlma-redeploy/services.list`; the poller (cron, every 5 minutes) fast-forwards the checkout, rebuilds the image, health-gates it and rolls back automatically on failure (log lines `PULL a -> b`, `DEPLOYED b ok` in `/var/log/nlma-redeploy*.log`). OAuth state is in `/var/lib/vin-mcp/oauth-state`, so connectors stay signed in. Because the image is rebuilt from `pyproject.toml`, the new `FastMCP==4.0.9` pin is what keeps a rebuild from drifting.

1. (manual alternative) `cd /opt/vin-mcp && git pull --ff-only && docker compose up -d --build`.
2. Check: `/health` 200; `/mcp` 401 with `WWW-Authenticate`; `POST /register` for the Cursor and ChatGPT callbacks 201, `http://evil.example/cb` 400; then a live read through a connector.
3. Rollback: revert the merge on GitHub (the poller redeploys the revert), or `git reset --hard <previous sha> && docker compose up -d --build` (the poller will re-pull `main` unless the revert is on GitHub).
No `.env` change is required (the existing `MCP_OAUTH_REDIRECT_DOMAINS` keeps working).
