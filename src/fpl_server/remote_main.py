import contextlib
import html
import json
import os
import uuid

import uvicorn
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route, request_response

from mcp.server.auth import routes as mcp_auth_routes
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.settings import ClientRegistrationOptions

from . import mcp_tools
from .mcp_tools import mcp, oauth_provider
from .web import app as auth_app
from .auth import FPLAutomation
from .client import FPLClient
from .state import store


# ============================================================
# CONFIGURATION
# ============================================================

PORT = int(os.environ.get("PORT", "10000"))

PATH_SECRET = os.environ.get(
    "MCP_PATH_SECRET",
    "",
).strip().strip("/")

if not PATH_SECRET:
    raise RuntimeError("MCP_PATH_SECRET must be set")


PUBLIC_BASE_URL = (
    os.environ.get("PUBLIC_BASE_URL")
    or "https://fpl-mcp-server-kaol.onrender.com"
).strip().rstrip("/")


MCP_PUBLIC_PATH = f"/mcp/{PATH_SECRET}"

MCP_PUBLIC_URL = (
    f"{PUBLIC_BASE_URL}{MCP_PUBLIC_PATH}"
)

ROOT_RESOURCE_METADATA_URL = (
    f"{PUBLIC_BASE_URL}/.well-known/oauth-protected-resource"
)

ROOT_OAUTH_ISSUER = PUBLIC_BASE_URL
OAUTH_ISSUER = MCP_PUBLIC_URL


# ============================================================
# MCP AUTH CONFIGURATION
# ============================================================

mcp._auth_server_provider = oauth_provider
mcp._token_verifier = ProviderTokenVerifier(
    oauth_provider
)

CLIENT_REGISTRATION_OPTIONS = ClientRegistrationOptions(
    enabled=True,
    valid_scopes=["read"],
    default_scopes=["read"],
)

if mcp.settings.auth is not None:
    mcp.settings.auth.client_registration_options = CLIENT_REGISTRATION_OPTIONS


# ============================================================
# PUBLIC OAUTH CLIENT COMPATIBILITY
#
# MCP SDK 1.28.1 does not advertise "none" in the OAuth
# discovery metadata even though public PKCE clients need it.
#
# Claude is a public OAuth client, so advertise "none".
# ============================================================

if not getattr(mcp_auth_routes.build_metadata, "_fpl_public_client_patched", False):
    _original_build_metadata = mcp_auth_routes.build_metadata

    def _build_metadata_with_public_client(
        *args,
        **kwargs,
    ):
        metadata = _original_build_metadata(
            *args,
            **kwargs,
        )

        existing_methods = (
            metadata.token_endpoint_auth_methods_supported
            or []
        )

        if "none" not in existing_methods:
            metadata.token_endpoint_auth_methods_supported = [
                "none",
                *existing_methods,
            ]

        return metadata

    _build_metadata_with_public_client._fpl_public_client_patched = True
    mcp_auth_routes.build_metadata = _build_metadata_with_public_client


# ============================================================
# OAUTH LOGIN REDIRECT
# ============================================================

if not getattr(oauth_provider.authorize, "_fpl_oauth_login_patched", False):
    _original_authorize = oauth_provider.authorize

    async def _oauth_authorize(
        client,
        params,
    ):
        login_url = await _original_authorize(
            client,
            params,
        )

        login_url = login_url.replace(
            f"{PUBLIC_BASE_URL}/login/",
            f"{PUBLIC_BASE_URL}/oauth/login/",
            1,
        )

        return login_url

    _oauth_authorize._fpl_oauth_login_patched = True
    oauth_provider.authorize = _oauth_authorize


# ============================================================
# MCP TRANSPORT
#
# IMPORTANT:
# The public URL is mounted at:
#
#   /mcp/<secret>
#
# Therefore the MCP application itself must use "/" as its
# internal path.
# ============================================================

try:
    from mcp.server.transport_security import (
        TransportSecuritySettings,
    )

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )

except (ImportError, AttributeError):
    transport_security = None


# IMPORTANT:
# In MCP 1.28.1 the streamable HTTP route is configured on FastMCP itself.
# The mounted public URL is /mcp/<secret>, so the inner app must use "/".
mcp.settings.streamable_http_path = "/"
mcp.settings.stateless_http = True
if transport_security is not None:
    mcp.settings.transport_security = transport_security

mcp_http_app = mcp.streamable_http_app()


# ============================================================
# PROTECTED RESOURCE METADATA
#
# Claude asks these URLs before OAuth registration:
#
# /.well-known/oauth-protected-resource
#
# /.well-known/oauth-protected-resource/mcp/<secret>
#
# They must resolve on the OUTER application because the
# resource is the public MCP URL.
# ============================================================

def protected_resource_metadata():
    return {
        "resource": MCP_PUBLIC_URL,
        "authorization_servers": [
            ROOT_OAUTH_ISSUER,
        ],
        "scopes_supported": [
            "read",
        ],
        "bearer_methods_supported": [
            "header",
        ],
    }


def _build_oauth_authorization_server_metadata(
    issuer: str,
    registration_endpoint: str,
) -> dict:
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{MCP_PUBLIC_URL}/authorize",
        "token_endpoint": f"{MCP_PUBLIC_URL}/token",
        "registration_endpoint": registration_endpoint,
        "scopes_supported": ["read"],
        "response_types_supported": ["code"],
        "grant_types_supported": [
            "authorization_code",
            "refresh_token",
        ],
        "token_endpoint_auth_methods_supported": [
            "none",
            "client_secret_post",
            "client_secret_basic",
        ],
        "code_challenge_methods_supported": ["S256"],
    }


async def oauth_authorization_server_metadata_root(_request):
    """RFC 8414 root authorization-server metadata at /.well-known/oauth-authorization-server."""
    return JSONResponse(
        _build_oauth_authorization_server_metadata(
            issuer=ROOT_OAUTH_ISSUER,
            registration_endpoint=f"{PUBLIC_BASE_URL}/register",
        )
    )


async def oauth_authorization_server_metadata(_request):
    """RFC 8414 authorization-server metadata (path-insertion URL)."""
    return JSONResponse(
        _build_oauth_authorization_server_metadata(
            issuer=OAUTH_ISSUER,
            registration_endpoint=f"{PUBLIC_BASE_URL}/register",
        )
    )


async def protected_resource_metadata_root(
    _request,
):
    return JSONResponse(
        protected_resource_metadata()
    )


async def protected_resource_metadata_mcp(
    _request,
):
    return JSONResponse(
        protected_resource_metadata()
    )


# ============================================================
# FPL LOGIN PAGE
# ============================================================

LOGIN_PAGE = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FPL Manager Login</title>
<style>
body {
    margin: 0;
    min-height: 100vh;
    display: grid;
    place-items: center;
    padding: 20px;
    box-sizing: border-box;
    background: #e9ebe5;
    font-family: system-ui, sans-serif;
    color: #17211b;
}
main {
    width: min(92%, 440px);
    padding: 32px;
    border-radius: 24px;
    background: #f9f9f5;
    box-shadow: 0 25px 70px rgba(0,0,0,.15);
}
h1 { margin: 0 0 8px; font-size: 28px; }
p { color: #68726c; line-height: 1.5; }
label {
    display: block;
    margin-top: 16px;
    color: #68726c;
    font-size: 13px;
}
input, textarea {
    width: 100%;
    box-sizing: border-box;
    margin-top: 7px;
    padding: 13px;
    border: 1px solid #ccd1ca;
    border-radius: 10px;
    font-size: 15px;
    font-family: inherit;
    background: #fff;
    color: #17211b;
}
textarea {
    resize: vertical;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
    line-height: 1.4;
}
button {
    width: 100%;
    margin-top: 22px;
    padding: 14px;
    border: 0;
    border-radius: 999px;
    background: #17211b;
    color: white;
    font-size: 15px;
    font-weight: 700;
    cursor: pointer;
}
button.secondary {
    margin-top: 14px;
    background: #2f5a3e;
}
.note {
    margin-top: 16px;
    font-size: 12px;
    color: #68726c;
    line-height: 1.45;
}
.error {
    padding: 12px;
    border-radius: 10px;
    background: #f6dfdc;
    color: #8b332c;
    margin-bottom: 8px;
    font-size: 13px;
    line-height: 1.45;
}
details.token-panel {
    margin-top: 22px;
    padding-top: 18px;
    border-top: 1px solid #d9ddd6;
}
details.token-panel summary {
    cursor: pointer;
    font-size: 14px;
    font-weight: 650;
    color: #2f5a3e;
    list-style: none;
}
details.token-panel summary::-webkit-details-marker { display: none; }
details.token-panel summary::before {
    content: "▸ ";
    display: inline-block;
}
details.token-panel[open] summary::before {
    content: "▾ ";
}
.hint {
    margin-top: 10px;
    font-size: 12px;
    color: #55605a;
    line-height: 1.5;
}
.hint code {
    background: #eaeee8;
    padding: 1px 5px;
    border-radius: 4px;
    font-size: 11px;
}
</style>
</head>
<body>
<main>
<h1>Connect your FPL account</h1>
<p>
Sign in with your Fantasy Premier League email and password.
Your password is used only to authenticate with FPL on this server.
</p>
{error}
<form action="/oauth/login/{request_id}" method="post">
<label>
FPL email
<input type="email" name="email" autocomplete="username" required>
</label>
<label>
FPL password
<input type="password" name="password" autocomplete="current-password" required>
</label>
<button type="submit">Connect FPL account</button>
</form>
<details class="token-panel"{token_panel_open}>
<summary>Paste FPL Session / Token (bypass browser login)</summary>
<div class="hint">
1. Sign in at <strong>fantasy.premierleague.com</strong>, open DevTools (F12 → Network), refresh, and click any <code>me/</code> or <code>my-team/</code> request.<br>
2. Copy the <code>x-api-authorization</code> header value (<code>Bearer eyJ...</code>) — or your <code>Cookie</code> header — and paste it below.
</div>
<form action="/oauth/login/{request_id}" method="post">
<label>
FPL access token or session cookie
<textarea name="token" rows="3" placeholder="Bearer eyJhbGciOi... (or pl_profile=...; sessionid=...)" required></textarea>
</label>
<button type="submit" class="secondary">Connect with pasted token</button>
</form>
</details>
<div class="note">
Browser login can take up to 3 minutes on this host. If Premier League bot protection blocks it, use <strong>Paste FPL Session / Token</strong> above for instant sign-in.
</div>
</main>
</body>
</html>
"""


def _parse_cookie_string(raw: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in raw.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            cookies[name] = value
    return cookies


def parse_fpl_credential(raw: str) -> tuple[str | None, dict[str, str]]:
    """Parse a pasted FPL OIDC Bearer token or Cookie header string.

    Accepts:
    - Raw JWT access token (`eyJ...`) or `Bearer eyJ...`
    - Copied header line (`x-api-authorization: Bearer ...` or `authorization: Bearer ...`)
    - JSON payload containing `access_token` (e.g. from `/as/token`)
    - Session cookie string (`Cookie: pl_profile=...; sessionid=...` or `pl_profile=...`)

    Returns `(api_token, cookies)`.
    """
    text = (raw or "").strip()
    if not text:
        return None, {}

    # Unwrap accidental surrounding quotes
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()

    # JSON response from /as/token or OIDC storage
    if text.startswith("{") and text.endswith("}"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and parsed.get("access_token"):
                tok = str(parsed["access_token"]).strip()
                if tok:
                    if not tok.lower().startswith("bearer "):
                        tok = f"Bearer {tok}"
                    else:
                        tok = f"Bearer {tok[7:].strip()}"
                    return tok, {}
        except Exception:
            pass

    lower = text.lower()
    if lower.startswith("cookie:"):
        return None, _parse_cookie_string(text.split(":", 1)[1].strip())

    for header_prefix in ("x-api-authorization:", "authorization:"):
        if lower.startswith(header_prefix):
            text = text.split(":", 1)[1].strip()
            lower = text.lower()
            break

    if lower.startswith("bearer "):
        tok_body = text[7:].strip()
        if not tok_body:
            return None, {}
        return f"Bearer {tok_body}", {}

    # Detect Cookie header value (semicolon-separated pairs or known FPL cookie names)
    known_cookie_prefixes = ("pl_profile=", "sessionid=", "csrftoken=", "datadome=")
    if (";" in text and "=" in text) or lower.startswith(known_cookie_prefixes):
        cookies = _parse_cookie_string(text)
        if cookies:
            return None, cookies

    return f"Bearer {text}", {}


def _render_login_page(
    request_id: str,
    error_message: str = "",
    *,
    open_token_panel: bool = False,
) -> str:
    error_html = f'<div class="error">{html.escape(error_message)}</div>' if error_message else ""
    panel_attr = " open" if open_token_panel else ""
    return (
        LOGIN_PAGE.replace("{request_id}", html.escape(request_id, quote=True))
        .replace("{error}", error_html)
        .replace("{token_panel_open}", panel_attr)
    )


def login_error(
    request_id: str,
    message: str,
    *,
    open_token_panel: bool = False,
):
    return HTMLResponse(
        _render_login_page(request_id, message, open_token_panel=open_token_panel),
        status_code=400,
    )


async def oauth_login_page(
    request,
):
    request_id = request.path_params[
        "request_id"
    ]

    pending = oauth_provider.get_pending(
        request_id
    )

    if not pending:
        return HTMLResponse(
            "<h1>Login request expired</h1>"
            "<p>Please reconnect the FPL Manager connector.</p>",
            status_code=400,
        )

    return HTMLResponse(_render_login_page(request_id))



async def oauth_login_status(request):
    """Poll FPL login progress for the OAuth flow."""
    request_id = request.path_params["request_id"]
    pending = oauth_provider.get_pending(request_id)
    if not pending:
        # may have completed and been popped
        return HTMLResponse(
            "<h1>Login request expired</h1>"
            "<p>Please reconnect the FPL Manager connector.</p>",
            status_code=400,
        )
    status = pending.login_status or "pending"
    if status == "pending":
        return HTMLResponse(
            """<!DOCTYPE html><html><head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="2">
<title>Signing in…</title>
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#e9ebe5;font-family:system-ui,sans-serif;color:#17211b}
main{padding:36px;border-radius:24px;background:#f9f9f5;box-shadow:0 25px 70px rgba(0,0,0,.15);text-align:center}
</style></head><body><main>
<h1>Signing in to FPL…</h1>
<p>This can take 1–3 minutes on this server. Keep this page open — it updates automatically.</p>
</main></body></html>"""
        )
    if status == "failed":
        msg = pending.login_error or "FPL authentication failed."
        return login_error(request_id, msg, open_token_panel=True)
    if status == "success":
        session_id = pending.login_session_id
        if not session_id:
            return login_error(
                request_id,
                "OAuth request expired before authentication completed.",
            )
        redirect_uri = oauth_provider.complete_fpl_login(
            request_id, session_id
        )
        if redirect_uri:
            return RedirectResponse(redirect_uri, status_code=302)
        return login_error(
            request_id,
            "OAuth request expired before authentication completed.",
        )
    return login_error(request_id, "Unexpected login state.")


async def oauth_login_submit(request):
    request_id = request.path_params["request_id"]

    pending = oauth_provider.get_pending(request_id)

    if not pending:
        return HTMLResponse(
            "<h1>Login request expired</h1>"
            "<p>Please reconnect the FPL Manager connector.</p>",
            status_code=400,
        )

    try:
        form = await request.form()
        email = (form.get("email") or "").strip()
        password = form.get("password") or ""
        token = (form.get("token") or "").strip()

        # Allow retry after a previous failure on the same request_id
        if pending.login_status == "failed":
            oauth_provider.update_pending(
                request_id, login_status=None, login_error=None
            )

        import asyncio

        # Direct bypass path: pasted FPL OIDC Bearer access token or session Cookie header
        if token:
            api_token, cookies = parse_fpl_credential(token)
            if not api_token and not cookies:
                return login_error(
                    request_id,
                    "Could not parse a valid FPL access token or session cookie.",
                    open_token_panel=True,
                )

            client = FPLClient(store=store)
            if api_token:
                client.set_api_token(api_token)
            if cookies:
                client.set_cookies(cookies)

            try:
                me = await asyncio.wait_for(client.get_me(), timeout=20.0)
            except Exception as exc:
                await client.close()
                return login_error(
                    request_id,
                    f"FPL rejected the pasted token/cookie (/api/me/ failed): {exc}",
                    open_token_panel=True,
                )

            player = me.get("player") if isinstance(me, dict) else None
            entry_id = player.get("entry") if isinstance(player, dict) else None
            if not entry_id:
                await client.close()
                return login_error(
                    request_id,
                    "Token or cookie was not authenticated by FPL (/api/me/ returned no manager entry). "
                    "Make sure you copied a fresh x-api-authorization Bearer token while signed in.",
                    open_token_panel=True,
                )

            session_id = str(uuid.uuid4())
            client.user_info = me
            await store.set_login_success(request_id, session_id, client)
            mcp_tools._active_session_id = session_id

            redirect_uri = oauth_provider.complete_fpl_login(request_id, session_id)
            if not redirect_uri:
                return login_error(
                    request_id,
                    "OAuth request expired before authentication completed.",
                    open_token_panel=True,
                )
            return RedirectResponse(redirect_uri, status_code=302)

        if not email or not password:
            return login_error(
                request_id,
                "Provide email + password, or paste an FPL access token / session cookie.",
                open_token_panel=True,
            )

        # Mark pending login and run Playwright in the background so the
        # HTTP response is not killed by Render's request timeout.
        oauth_provider.update_pending(
            request_id, login_status="pending", login_error=None
        )

        async def _run_login():
            try:
                auth = FPLAutomation(email, password)
                token = await asyncio.wait_for(
                    auth.login_and_get_token(),
                    timeout=180.0,
                )
                if not token:
                    oauth_provider.update_pending(
                        request_id,
                        login_status="failed",
                        login_error=auth.failure_reason or "FPL authentication failed.",
                    )
                    return

                session_id = str(uuid.uuid4())
                client = FPLClient(store=store)
                client.set_api_token(
                    token,
                    refresh_token=getattr(auth, "refresh_token", None),
                    expires_at=getattr(auth, "token_expires_at", None),
                )
                if getattr(auth, "cookies", None):
                    client.set_cookies(auth.cookies)
                await store.set_login_success(
                    request_id, session_id, client
                )
                mcp_tools._active_session_id = session_id
                # Defer complete_fpl_login until status page redirects,
                # so pending remains available for polling.
                oauth_provider.update_pending(
                    request_id,
                    login_session_id=session_id,
                    login_status="success",
                )
            except asyncio.TimeoutError:
                oauth_provider.update_pending(
                    request_id,
                    login_status="failed",
                    login_error=(
                        "FPL browser login timed out after 3 minutes due to Premier League bot protection. "
                        "Use 'Paste FPL Session / Token' below to connect immediately."
                    ),
                )
            except Exception as exc:
                oauth_provider.update_pending(
                    request_id,
                    login_status="failed",
                    login_error=f"FPL authentication failed: {exc}",
                )

        asyncio.create_task(_run_login())

        # Redirect to status page (auto-refreshes until done)
        return RedirectResponse(
            f"/oauth/login/{request_id}/status",
            status_code=302,
        )

    except Exception as exc:
        return login_error(
            request_id,
            f"FPL authentication failed: {exc}",
        )


# ============================================================
# HEALTH
# ============================================================

async def health(
    _request,
):
    return JSONResponse(
        {
            "status": "ok",
            "mcp": "available",
        }
    )


# ============================================================
# MCP GET
#
# Stateless Streamable HTTP clients use POST for MCP messages.
# ============================================================

async def mcp_get_not_supported(
    _request,
):
    return Response(
        status_code=405,
        headers={
            "Allow": "POST",
        },
    )


# ============================================================
# APPLICATION LIFESPAN
# ============================================================

@contextlib.asynccontextmanager
async def lifespan(
    _app,
):

    async with contextlib.AsyncExitStack() as stack:

        await stack.enter_async_context(
            mcp.session_manager.run()
        )

        yield



# ============================================================
# MCP PATH NORMALIZATION
#
# Clients and OAuth resource URLs use /mcp/<secret> (no trailing
# slash). FastMCP's Route("/") matches more reliably when the
# remaining path is "/". This middleware rewrites the exact
# non-trailing path to the trailing form before routing.
# ============================================================

class NormalizeMcpPathMiddleware:
    """Rewrite exact /mcp/<secret> -> /mcp/<secret>/ for routing."""

    def __init__(self, app):
        self.app = app
        self.target = MCP_PUBLIC_PATH
        self.target_slash = MCP_PUBLIC_PATH + "/"

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = scope.get("path") or ""
            if path == self.target:
                # Mutate a copy of the scope
                scope = dict(scope)
                scope["path"] = self.target_slash
                if "raw_path" in scope:
                    scope["raw_path"] = (self.target_slash).encode("utf-8")
        await self.app(scope, receive, send)


class WwwAuthenticateMiddleware:
    """Ensure 401 responses from the MCP endpoint advertise root protected resource metadata."""

    def __init__(self, app, resource_metadata_url: str):
        self.app = app
        self.header_value = (
            f'Bearer resource_metadata="{resource_metadata_url}"'
        ).encode("ascii")

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if (
                message.get("type") == "http.response.start"
                and message.get("status") == 401
            ):
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"www-authenticate"
                ]
                headers.append((b"www-authenticate", self.header_value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)


def _oauth_cors(handler, allow_methods: list[str]):
    return CORSMiddleware(
        app=request_response(handler),
        allow_origins=["*"],
        allow_methods=allow_methods,
        allow_headers=["*"],
    )


_root_registration_handler = RegistrationHandler(
    oauth_provider,
    options=CLIENT_REGISTRATION_OPTIONS,
)

mcp_protected_http_app = WwwAuthenticateMiddleware(
    mcp_http_app,
    ROOT_RESOURCE_METADATA_URL,
)


# ============================================================
# ROUTES
# ============================================================

routes = [

    # Health
    Route(
        "/health",
        health,
        methods=["GET"],
    ),

    # Protected Resource Metadata - root (RFC 9728)
    Route(
        "/.well-known/oauth-protected-resource",
        endpoint=_oauth_cors(
            protected_resource_metadata_root,
            ["GET", "OPTIONS"],
        ),
        methods=["GET", "OPTIONS"],
    ),

    # Protected Resource Metadata - MCP path
    Route(
        f"/.well-known/oauth-protected-resource{MCP_PUBLIC_PATH}",
        endpoint=_oauth_cors(
            protected_resource_metadata_mcp,
            ["GET", "OPTIONS"],
        ),
        methods=["GET", "OPTIONS"],
    ),

    # Authorization Server Metadata - root (RFC 8414)
    Route(
        "/.well-known/oauth-authorization-server",
        endpoint=_oauth_cors(
            oauth_authorization_server_metadata_root,
            ["GET", "OPTIONS"],
        ),
        methods=["GET", "OPTIONS"],
    ),

    # RFC 8414 path-insertion form (issuer has a path component):
    #   /.well-known/oauth-authorization-server/mcp/<secret>
    Route(
        f"/.well-known/oauth-authorization-server{MCP_PUBLIC_PATH}",
        endpoint=_oauth_cors(
            oauth_authorization_server_metadata,
            ["GET", "OPTIONS"],
        ),
        methods=["GET", "OPTIONS"],
    ),

    # Dynamic Client Registration - root (RFC 7591)
    Route(
        "/register",
        endpoint=_oauth_cors(
            _root_registration_handler.handle,
            ["POST", "OPTIONS"],
        ),
        methods=["POST", "OPTIONS"],
    ),

    # OAuth login UI
    Route(
        "/oauth/login/{request_id}",
        oauth_login_page,
        methods=["GET"],
    ),

    Route(
        "/oauth/login/{request_id}",
        oauth_login_submit,
        methods=["POST"],
    ),
    Route(
        "/oauth/login/{request_id}/status",
        oauth_login_status,
        methods=["GET"],
    ),

    # MCP application (path normalized by NormalizeMcpPathMiddleware)
    Mount(
        MCP_PUBLIC_PATH + "/",
        app=mcp_protected_http_app,
    ),

    # Existing web application
    Mount(
        "/",
        app=auth_app,
    ),
]


# ============================================================
# STARLETTE APPLICATION
# ============================================================

_starlette_app = Starlette(
    routes=routes,
    lifespan=lifespan,
)

# Normalize /mcp/<secret> -> /mcp/<secret>/ so FastMCP Route("/") matches
app = NormalizeMcpPathMiddleware(_starlette_app)


# ============================================================
# LOCAL EXECUTION
# ============================================================

if __name__ == "__main__":

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=PORT,
        log_level="info",
    )