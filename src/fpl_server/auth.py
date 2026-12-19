import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import shutil
import time
from pathlib import Path
from typing import Optional, List
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from playwright.async_api import async_playwright

# Configure logging to see what's happening
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("fpl_auth")

FPL_OIDC_AUTHORIZE_URL = "https://account.premierleague.com/as/authorize"
FPL_OIDC_TOKEN_URL = "https://account.premierleague.com/as/token"
FPL_OIDC_CLIENT_ID = "bfcbaf69-aade-4c1b-8f00-c1cb8a193030"
FPL_OIDC_REDIRECT_URI = "https://fantasy.premierleague.com/"
FPL_OIDC_SCOPE = "openid profile email offline_access"


def generate_pkce_pair() -> tuple[str, str]:
    """Generate a PKCE (code_verifier, S256 code_challenge) pair."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_oidc_authorize_url(
    code_challenge: str,
    state: str,
    *,
    client_id: str = FPL_OIDC_CLIENT_ID,
    redirect_uri: str = FPL_OIDC_REDIRECT_URI,
    scope: str = FPL_OIDC_SCOPE,
) -> str:
    """Build the direct Premier League OIDC authorization URL with PKCE."""
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{FPL_OIDC_AUTHORIZE_URL}?{urlencode(params)}"


def is_user_access_token(token: str) -> bool:
    """Return True if *token* looks like a real FPL user JWT (not a DaVinci bootstrap JWT)."""
    raw = token.strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    parts = raw.split(".")
    if len(parts) != 3:
        return bool(raw)
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
        if not isinstance(claims, dict):
            return True
        if claims.get("usage") == "startSpecificFlowOrPolicyNonUserContext":
            return False
        sub = claims.get("sub")
        aud = claims.get("aud")
        if sub and aud and sub == aud:
            return False
        return True
    except Exception:
        return True


async def exchange_oidc_code(
    code: str,
    code_verifier: str,
    *,
    client_id: str = FPL_OIDC_CLIENT_ID,
    redirect_uri: str = FPL_OIDC_REDIRECT_URI,
) -> dict:
    """Exchange a Premier League OIDC authorization code + PKCE verifier for tokens."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            FPL_OIDC_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            },
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "https://fantasy.premierleague.com",
                "Referer": "https://fantasy.premierleague.com/",
                "User-Agent": "Mozilla/5.0",
            },
        )
        resp.raise_for_status()
        return resp.json()


async def refresh_oidc_token(
    refresh_token: str,
    *,
    client_id: str = FPL_OIDC_CLIENT_ID,
) -> dict:
    """Exchange a Premier League OIDC refresh_token for a fresh access_token."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            FPL_OIDC_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh_token,
            },
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "https://fantasy.premierleague.com",
                "Referer": "https://fantasy.premierleague.com/",
                "User-Agent": "Mozilla/5.0",
            },
        )
        resp.raise_for_status()
        return resp.json()


def _chromium_launch_options(playwright_executable: str) -> dict[str, str]:
    """Prefer Playwright's managed browser, then fall back to an installed Chrome."""
    override = os.environ.get("FPL_BROWSER_EXECUTABLE", "").strip()
    if override:
        executable = Path(override).expanduser()
        if not executable.is_file():
            raise RuntimeError(
                f"FPL_BROWSER_EXECUTABLE does not point to a browser: {executable}"
            )
        return {"executable_path": str(executable)}

    if Path(playwright_executable).is_file():
        return {}

    for command in (
        "google-chrome-stable",
        "google-chrome",
        "chromium",
        "chromium-browser",
    ):
        executable = shutil.which(command)
        if executable:
            logger.info("Using system browser for FPL authentication: %s", executable)
            return {"executable_path": executable}

    raise RuntimeError(
        "No Chromium browser is available for FPL authentication. Run "
        "`uv run playwright install chromium` in fpl-mcp-server, or set "
        "FPL_BROWSER_EXECUTABLE to an installed Chrome/Chromium binary."
    )


def _headless_browser_enabled() -> bool:
    configured = os.environ.get("FPL_BROWSER_HEADLESS", "").strip().lower()
    if configured:
        if configured in {"1", "true", "yes", "on"}:
            return True
        if configured in {"0", "false", "no", "off"}:
            return False
        raise RuntimeError("FPL_BROWSER_HEADLESS must be true or false when set.")
    return not bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


async def _visible_login_failure(page) -> str | None:
    known_failures = (
        (
            "Invalid username and/or password",
            "The Premier League rejected the email or password.",
        ),
        (
            "account has been locked",
            "The Premier League account is temporarily locked.",
        ),
        (
            "too many attempts",
            "The Premier League temporarily blocked further login attempts.",
        ),
    )
    for page_text, safe_message in known_failures:
        matches = page.get_by_text(page_text, exact=False)
        for index in range(await matches.count()):
            if await matches.nth(index).is_visible():
                return safe_message
    return None



async def _launch_browser(playwright):
    """Launch local Chromium, or connect to Browserbase when configured."""
    api_key = os.environ.get("BROWSERBASE_API_KEY", "").strip()
    project_id = os.environ.get("BROWSERBASE_PROJECT_ID", "").strip()

    if api_key:
        import httpx

        payload = {}
        if project_id:
            payload["projectId"] = project_id

        logger.info("Creating Browserbase session for FPL login...")
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                "https://www.browserbase.com/v1/sessions",
                headers={
                    "X-BB-API-Key": api_key,
                    "Content-Type": "application/json",
                },
                json=payload or {},
            )
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Browserbase session failed ({resp.status_code}): {resp.text[:300]}"
                )
            data = resp.json()
            connect_url = (
                data.get("connectUrl")
                or data.get("connect_url")
                or data.get("wsUrl")
                or data.get("ws_url")
            )
            if not connect_url:
                raise RuntimeError(
                    f"Browserbase response missing connect URL: {list(data.keys())}"
                )

        logger.info("Connecting Playwright to Browserbase session...")
        browser = await playwright.chromium.connect_over_cdp(connect_url)
        return browser, True  # remote

    launch_options = _chromium_launch_options(playwright.chromium.executable_path)
    headless = _headless_browser_enabled()
    browser_args = [
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-extensions",
        "--disable-background-networking",
    ]
    if not headless:
        browser_args.extend(
            [
                "--start-minimized",
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
            ]
        )
    logger.info(
        "Launching local FPL authentication browser in %s mode.",
        "headless" if headless else "local graphical",
    )
    browser = await playwright.chromium.launch(
        headless=headless,
        args=browser_args,
        **launch_options,
    )
    return browser, False  # local


class FPLAutomation:
    def __init__(self, email: str, password: str):
        self.email = email
        self.password = password
        self.api_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        self.token_expires_at: Optional[float] = None
        self.cookies: dict[str, str] = {}
        self.failure_reason: str | None = None
        self.base_url = "https://fantasy.premierleague.com"

    def _record_token_payload(self, data: dict) -> bool:
        access = data.get("access_token")
        if not access or not is_user_access_token(str(access)):
            return False
        self.api_token = f"Bearer {str(access).strip()}"
        if data.get("refresh_token"):
            self.refresh_token = str(data["refresh_token"]).strip()
        expires_in = data.get("expires_in")
        if expires_in is not None:
            try:
                self.token_expires_at = time.time() + float(expires_in)
            except (TypeError, ValueError):
                pass
        return True

    async def login_and_get_token(self) -> Optional[str]:
        code_verifier, code_challenge = generate_pkce_pair()
        oauth_state = secrets.token_urlsafe(24)
        direct_authorize_url = build_oidc_authorize_url(code_challenge, oauth_state)
        captured_code: list[str] = []

        async with async_playwright() as p:
            browser, is_remote = await _launch_browser(p)
            # Browserbase CDP often already has a default context
            if is_remote and browser.contexts:
                context = browser.contexts[0]
            else:
                context = await browser.new_context(
                    viewport={"width": 1280, "height": 800},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/122.0.0.0 Safari/537.36"
                    ),
                    locale="en-GB",
                )
            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            page = await context.new_page()

            # 1. Intercept the OIDC redirect back to fantasy.premierleague.com/?code=...
            # before the SPA consumes and invalidates the authorization code.
            async def handle_redirect_route(route):
                url = route.request.url
                parsed = urlparse(url)
                qs = parse_qs(parsed.query)
                if "code" in qs and not captured_code:
                    code_val = qs["code"][0]
                    captured_code.append(code_val)
                    logger.info("Captured OIDC authorization code from redirect!")
                    await route.fulfill(
                        status=200,
                        content_type="text/html",
                        body="<html><body>OK</body></html>",
                    )
                    return
                await route.continue_()

            await page.route("https://fantasy.premierleague.com/**", handle_redirect_route)

            # 2. Fallback listener: capture /as/token responses if SPA handles exchange
            async def handle_response(response):
                if "/as/token" in response.url and response.request.method == "POST":
                    try:
                        data = await response.json()
                        if self._record_token_payload(data):
                            logger.info("Captured API Token from /as/token!")
                    except Exception:
                        pass

            # 3. Fallback listener: capture X-Api-Authorization from outgoing API calls
            def handle_request(request):
                if self.api_token:
                    return
                if "fantasy.premierleague.com/api/" in request.url:
                    auth_hdr = (
                        request.headers.get("x-api-authorization")
                        or request.headers.get("authorization")
                        or ""
                    ).strip()
                    if auth_hdr and is_user_access_token(auth_hdr):
                        if not auth_hdr.lower().startswith("bearer "):
                            auth_hdr = f"Bearer {auth_hdr}"
                        self.api_token = auth_hdr
                        logger.info("Captured API Token from outgoing FPL API header!")

            page.on("response", handle_response)
            page.on("request", handle_request)

            email_combined = ", ".join(
                [
                    'input[name="username"]',
                    'input[name="email"]',
                    'input[type="email"]',
                    "#username",
                    "#email",
                    'input[autocomplete="username"]',
                    'input[autocomplete="email"]',
                    '[data-cy="email"]',
                ]
            )
            pass_combined = ", ".join(
                [
                    'input[name="password"]',
                    'input[type="password"]',
                    "#password",
                    '[data-cy="password"]',
                ]
            )
            submit_combined = ", ".join(
                [
                    "#btnSignIn",
                    'button[data-skbuttonvalue="SIGNON"]',
                    'button[type="submit"]',
                    'input[type="submit"]',
                    'button:has-text("Sign in")',
                    'button:has-text("Log in")',
                    '[data-cy="signin"]',
                ]
            )
            cookie_combined = ", ".join(
                [
                    "#onetrust-accept-btn-handler",
                    'button:has-text("Accept All Cookies")',
                    'button:has-text("Accept all")',
                    'button:has-text("I Accept")',
                ]
            )

            async def _accept_cookies_fast():
                try:
                    btn = page.locator(cookie_combined).first
                    await btn.wait_for(state="visible", timeout=2500)
                    await btn.click()
                    await page.wait_for_timeout(300)
                    logger.info("Accepted cookies banner.")
                except Exception:
                    pass

            try:
                # Go directly to Premier League's OIDC authorize endpoint (skips SPA homepage)
                logger.info("Navigating directly to Premier League OIDC authorize URL...")
                await page.goto(
                    direct_authorize_url,
                    wait_until="domcontentloaded",
                    timeout=35000,
                )
                await _accept_cookies_fast()

                email_loc = page.locator(email_combined).first
                try:
                    await email_loc.wait_for(state="visible", timeout=15000)
                except Exception:
                    # Fallback once to fantasy.premierleague.com if direct OIDC didn't render form
                    logger.info("Email input not found on direct OIDC URL (%s), trying FPL homepage...", page.url)
                    await page.unroute("https://fantasy.premierleague.com/**", handle_redirect_route)
                    await page.goto(f"{self.base_url}/", wait_until="domcontentloaded", timeout=30000)
                    await _accept_cookies_fast()
                    try:
                        sign_in_btn = page.locator(
                            'a:has-text("Sign In"), button:has-text("Sign In"), '
                            'a:has-text("Sign in"), button:has-text("Sign in"), '
                            'a:has-text("Log in"), button:has-text("Log in")'
                        ).first
                        await sign_in_btn.wait_for(state="visible", timeout=8000)
                        await sign_in_btn.click()
                    except Exception:
                        pass
                    try:
                        await email_loc.wait_for(state="visible", timeout=15000)
                    except Exception:
                        title = await page.title()
                        logger.error("Failed to find email field on %s (title=%r)", page.url, title)
                        self.failure_reason = (
                            "Could not reach the Premier League login form "
                            f"(page title: {title!r}). Premier League may be blocking "
                            "automated browsers from this server IP."
                        )
                        return None

                logger.info("Found email input on %s", page.url)
                await email_loc.fill(self.email)

                # Some PingOne/DaVinci flows show password immediately; others show Next first.
                pass_loc = page.locator(pass_combined).first
                try:
                    await pass_loc.wait_for(state="visible", timeout=5000)
                except Exception:
                    try:
                        next_btn = page.locator(
                            'button:has-text("Next"), button:has-text("Continue"), button[type="submit"]'
                        ).first
                        await next_btn.wait_for(state="visible", timeout=3000)
                        await next_btn.click()
                        await pass_loc.wait_for(state="visible", timeout=10000)
                    except Exception:
                        logger.error("Failed to find password field on %s", page.url)
                        self.failure_reason = (
                            "The Premier League login page did not expose its password field."
                        )
                        return None

                await pass_loc.fill(self.password)
                logger.info("Filled password field.")

                submit_loc = page.locator(submit_combined).first
                try:
                    await submit_loc.wait_for(state="visible", timeout=5000)
                    await submit_loc.click()
                    logger.info("Clicked submit button.")
                except Exception:
                    await pass_loc.press("Enter")
                    logger.info("Submitted login via Enter key.")

                # Wait for either intercepted OIDC code or captured API token
                logger.info("Waiting for Premier League OIDC code or token...")
                for _ in range(40):
                    if captured_code and not self.api_token:
                        try:
                            token_data = await exchange_oidc_code(
                                captured_code[0], code_verifier
                            )
                            if self._record_token_payload(token_data):
                                logger.info(
                                    "Exchanged OIDC code for access_token (refresh_token=%s)!",
                                    bool(self.refresh_token),
                                )
                        except Exception as exc:
                            logger.error("OIDC code exchange failed: %s", exc)
                            self.failure_reason = f"Premier League token exchange failed: {exc}"
                            return None

                    if self.api_token:
                        try:
                            raw_cookies = await context.cookies()
                            self.cookies = {
                                c["name"]: c["value"]
                                for c in raw_cookies
                                if c.get("name") and c.get("value") is not None
                            }
                        except Exception:
                            pass
                        return self.api_token

                    failure = await _visible_login_failure(page)
                    if failure:
                        self.failure_reason = failure
                        logger.warning("FPL authentication was rejected by the account page.")
                        return None
                    await asyncio.sleep(0.5)

                title = await page.title()
                logger.error("Login flow finished without capturing a token (url=%s, title=%r)", page.url, title)
                self.failure_reason = (
                    "The Premier League login did not return an FPL session "
                    f"(ended on {title!r}). A bot check or 2FA prompt may have interrupted it."
                )
                return None

            except Exception as e:
                logger.error(f"Auth Critical Error: {e}")
                self.failure_reason = f"The authentication browser could not complete FPL login: {e}"
                return None
            finally:
                await browser.close()
