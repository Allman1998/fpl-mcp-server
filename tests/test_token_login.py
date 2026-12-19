import base64
import hashlib
import importlib
import os
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from starlette.testclient import TestClient

from fpl_server.client import FPLClient
from fpl_server.state import store


class TokenPasteLoginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_secret = os.environ.get("MCP_PATH_SECRET")
        cls._prev_base = os.environ.get("PUBLIC_BASE_URL")
        os.environ["MCP_PATH_SECRET"] = "testsecret123"
        os.environ["PUBLIC_BASE_URL"] = "https://fpl-mcp-server-kaol.onrender.com"

        import fpl_server.mcp_tools as mcp_tools_mod
        importlib.reload(mcp_tools_mod)
        import fpl_server.remote_main as remote_main_mod
        cls.remote_main = importlib.reload(remote_main_mod)
        cls.client_cm = TestClient(cls.remote_main.app)
        cls.client = cls.client_cm.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client_cm.__exit__(None, None, None)
        if cls._prev_secret is None:
            os.environ.pop("MCP_PATH_SECRET", None)
        else:
            os.environ["MCP_PATH_SECRET"] = cls._prev_secret
        if cls._prev_base is None:
            os.environ.pop("PUBLIC_BASE_URL", None)
        else:
            os.environ["PUBLIC_BASE_URL"] = cls._prev_base

    def _start_oauth_login(self) -> tuple[str, str, str]:
        reg_resp = self.client.post(
            "/register",
            json={
                "client_name": "Claude",
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        self.assertEqual(reg_resp.status_code, 201, reg_resp.text)
        client_id = reg_resp.json()["client_id"]

        code_verifier = "pkce-verifier-for-token-paste-login-tests-1234567890"
        code_challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest())
            .rstrip(b"=")
            .decode("ascii")
        )

        auth_resp = self.client.get(
            "/mcp/testsecret123/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "state": "oauth-state-999",
                "scope": "read",
            },
            follow_redirects=False,
        )
        self.assertEqual(auth_resp.status_code, 302, auth_resp.text)
        request_id = auth_resp.headers["location"].split("/oauth/login/")[1].split("?")[0]
        return client_id, code_verifier, request_id

    def test_parse_fpl_credential_formats(self) -> None:
        parse = self.remote_main.parse_fpl_credential

        self.assertEqual(
            parse("eyJhbGciOiJSUzI1NiJ9.payload.sig"),
            ("Bearer eyJhbGciOiJSUzI1NiJ9.payload.sig", {}),
        )
        self.assertEqual(
            parse("bearer eyJhbGciOiJSUzI1NiJ9.payload.sig"),
            ("Bearer eyJhbGciOiJSUzI1NiJ9.payload.sig", {}),
        )
        self.assertEqual(
            parse("x-api-authorization: Bearer eyJ123.456.789"),
            ("Bearer eyJ123.456.789", {}),
        )
        self.assertEqual(
            parse('{"access_token": "eyJjson.token.val", "token_type": "Bearer"}'),
            ("Bearer eyJjson.token.val", {}),
        )
        self.assertEqual(
            parse("Cookie: pl_profile=abc123; sessionid=xyz789"),
            (None, {"pl_profile": "abc123", "sessionid": "xyz789"}),
        )
        self.assertEqual(
            parse("pl_profile=abc123; csrftoken=tok456"),
            (None, {"pl_profile": "abc123", "csrftoken": "tok456"}),
        )
        self.assertEqual(parse("   "), (None, {}))

    def test_login_page_shows_collapsible_token_form_and_instructions(self) -> None:
        _, _, request_id = self._start_oauth_login()
        resp = self.client.get(f"/oauth/login/{request_id}")
        self.assertEqual(resp.status_code, 200)
        body = resp.text
        self.assertIn("Paste FPL Session / Token", body)
        self.assertIn('name="token"', body)
        self.assertIn("x-api-authorization", body)
        self.assertIn("fantasy.premierleague.com", body)
        self.assertIn("Cookie", body)

    def test_paste_bearer_token_validates_persists_and_completes_oauth_redirect(self) -> None:
        client_id, code_verifier, request_id = self._start_oauth_login()
        fake_me = {
            "player": {
                "entry": 777888,
                "first_name": "Jordan",
                "last_name": "Manager",
            }
        }
        seen_tokens: list[str | None] = []

        async def _fake_get_me(client_self: FPLClient) -> dict:
            seen_tokens.append(client_self.api_token)
            return fake_me

        with patch.object(FPLClient, "get_me", new=_fake_get_me):
            resp = self.client.post(
                f"/oauth/login/{request_id}",
                data={"token": "x-api-authorization: Bearer eyJtest.valid.jwt"},
                follow_redirects=False,
            )

        self.assertEqual(resp.status_code, 302, resp.text)
        self.assertEqual(seen_tokens, ["Bearer eyJtest.valid.jwt"])

        location = resp.headers["location"]
        self.assertTrue(
            location.startswith("https://claude.ai/api/mcp/auth_callback"),
            location,
        )
        params = parse_qs(urlparse(location).query)
        self.assertEqual(params["state"][0], "oauth-state-999")
        auth_code = params["code"][0]

        # Exchange code at /token and confirm persisted FPL session survives cache wipe
        token_resp = self.client.post(
            "/mcp/testsecret123/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "client_id": client_id,
                "code_verifier": code_verifier,
            },
        )
        self.assertEqual(token_resp.status_code, 200, token_resp.text)
        access_token = token_resp.json()["access_token"]

        token_record = self.remote_main.oauth_provider.access_tokens_store.get(access_token)
        self.assertIsNotNone(token_record)
        session_id = token_record["subject"]
        self.assertTrue(session_id)

        # Simulate Render restart by clearing in-memory cache and rehydrating from PersistentStore
        store.active_sessions.pop(session_id, None)
        rehydrated = store.get_client(session_id)
        self.assertIsNotNone(rehydrated)
        self.assertEqual(rehydrated.api_token, "Bearer eyJtest.valid.jwt")
        self.assertEqual(store.get_user_entry_id(rehydrated), 777888)
        store.delete_session(session_id)

    def test_paste_cookie_header_validates_and_persists_cookies(self) -> None:
        _, _, request_id = self._start_oauth_login()
        fake_me = {"player": {"entry": 112233, "first_name": "Sam", "last_name": "Cookie"}}
        seen_cookies: list[dict] = []

        async def _fake_get_me(client_self: FPLClient) -> dict:
            seen_cookies.append(dict(client_self.cookies))
            return fake_me

        with patch.object(FPLClient, "get_me", new=_fake_get_me):
            resp = self.client.post(
                f"/oauth/login/{request_id}",
                data={"token": "Cookie: pl_profile=cookie-abc; sessionid=sess-xyz"},
                follow_redirects=False,
            )

        self.assertEqual(resp.status_code, 302, resp.text)
        self.assertEqual(
            seen_cookies, [{"pl_profile": "cookie-abc", "sessionid": "sess-xyz"}]
        )
        self.assertTrue(
            resp.headers["location"].startswith("https://claude.ai/api/mcp/auth_callback")
        )

    def test_paste_rejected_token_with_null_player_returns_400_and_keeps_request_retryable(self) -> None:
        _, _, request_id = self._start_oauth_login()

        # Real FPL /api/me/ returns 200 with player: None when unauthenticated
        with patch.object(
            FPLClient,
            "get_me",
            new=AsyncMock(return_value={"player": None, "watched": []}),
        ):
            resp = self.client.post(
                f"/oauth/login/{request_id}",
                data={"token": "Bearer expired-token"},
                follow_redirects=False,
            )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("not authenticated by FPL", resp.text)
        self.assertIn('<details class="token-panel" open>', resp.text)
        # Pending OAuth request remains valid so user can paste a fresh token and retry
        self.assertIsNotNone(self.remote_main.oauth_provider.get_pending(request_id))

    def test_status_failure_page_uses_submit_form_action(self) -> None:
        _, _, request_id = self._start_oauth_login()
        self.remote_main.oauth_provider.update_pending(
            request_id,
            login_status="failed",
            login_error="FPL browser login timed out after 3 minutes.",
        )
        status_resp = self.client.get(f"/oauth/login/{request_id}/status")
        self.assertEqual(status_resp.status_code, 400)
        self.assertIn(f'action="/oauth/login/{request_id}"', status_resp.text)
        self.assertIn('<details class="token-panel" open>', status_resp.text)


if __name__ == "__main__":
    unittest.main()
