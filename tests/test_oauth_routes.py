import base64
import hashlib
import importlib
import os
import unittest
from urllib.parse import parse_qs, urlparse

from starlette.testclient import TestClient


class RootOAuthRoutesTests(unittest.TestCase):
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

    def test_root_protected_resource_metadata(self) -> None:
        resp = self.client.get("/.well-known/oauth-protected-resource")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(
            body["resource"],
            "https://fpl-mcp-server-kaol.onrender.com/mcp/testsecret123",
        )
        self.assertEqual(
            body["authorization_servers"],
            ["https://fpl-mcp-server-kaol.onrender.com"],
        )
        self.assertNotIn("localhost", str(body))
        self.assertNotIn("127.0.0.1", str(body))

        # Path-scoped PRM continues to work as well
        scoped = self.client.get(
            "/.well-known/oauth-protected-resource/mcp/testsecret123"
        )
        self.assertEqual(scoped.status_code, 200)
        self.assertEqual(scoped.json(), body)

    def test_root_oauth_authorization_server_metadata(self) -> None:
        resp = self.client.get("/.well-known/oauth-authorization-server")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(
            body["issuer"],
            "https://fpl-mcp-server-kaol.onrender.com",
        )
        self.assertEqual(
            body["authorization_endpoint"],
            "https://fpl-mcp-server-kaol.onrender.com/mcp/testsecret123/authorize",
        )
        self.assertEqual(
            body["token_endpoint"],
            "https://fpl-mcp-server-kaol.onrender.com/mcp/testsecret123/token",
        )
        self.assertEqual(
            body["registration_endpoint"],
            "https://fpl-mcp-server-kaol.onrender.com/register",
        )
        self.assertIn("none", body["token_endpoint_auth_methods_supported"])
        self.assertIn("S256", body["code_challenge_methods_supported"])
        self.assertNotIn("localhost", str(body))
        self.assertNotIn("127.0.0.1", str(body))

        # Path-insertion discovery form continues to work
        scoped = self.client.get(
            "/.well-known/oauth-authorization-server/mcp/testsecret123"
        )
        self.assertEqual(scoped.status_code, 200)
        self.assertEqual(
            scoped.json()["authorization_endpoint"],
            "https://fpl-mcp-server-kaol.onrender.com/mcp/testsecret123/authorize",
        )

    def test_root_oauth_cors_preflight(self) -> None:
        for path, method in (
            ("/.well-known/oauth-protected-resource", "GET"),
            ("/.well-known/oauth-authorization-server", "GET"),
            ("/register", "POST"),
        ):
            resp = self.client.options(
                path,
                headers={
                    "Origin": "https://claude.ai",
                    "Access-Control-Request-Method": method,
                    "Access-Control-Request-Headers": "content-type",
                },
            )
            self.assertEqual(resp.status_code, 200, f"{path}: {resp.text}")
            self.assertEqual(resp.headers.get("access-control-allow-origin"), "*")

    def test_root_register_and_full_oauth_flow(self) -> None:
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
        reg = reg_resp.json()
        client_id = reg["client_id"]
        self.assertTrue(client_id)
        self.assertEqual(reg["token_endpoint_auth_method"], "none")

        # Verify PKCE authorize -> login completion -> token exchange works with root-registered client
        code_verifier = "test-pkce-verifier-value-with-enough-length-1234567890"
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
                "state": "state-123",
                "scope": "read",
            },
            follow_redirects=False,
        )
        self.assertEqual(auth_resp.status_code, 302, auth_resp.text)
        location = auth_resp.headers["location"]
        self.assertTrue(
            location.startswith(
                "https://fpl-mcp-server-kaol.onrender.com/oauth/login/"
            ),
            location,
        )
        request_id = location.split("/oauth/login/")[1].split("?")[0]

        # Complete FPL login and exchange authorization code for Bearer token
        callback_url = self.remote_main.oauth_provider.complete_fpl_login(
            request_id, "test-session-oauth"
        )
        self.assertIsNotNone(callback_url)
        query = parse_qs(urlparse(callback_url).query)
        auth_code = query["code"][0]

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
        tokens = token_resp.json()
        access_token = tokens.get("access_token")
        self.assertTrue(access_token)
        self.assertTrue(tokens.get("refresh_token"))

        # Verify authenticated Streamable HTTP POST to /mcp/<secret> succeeds with Bearer token
        mcp_resp = self.client.post(
            "/mcp/testsecret123",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1.0.0"},
                },
            },
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json, text/event-stream",
            },
        )
        self.assertEqual(mcp_resp.status_code, 200, mcp_resp.text)
        self.assertIn("FPL Manager", mcp_resp.text)

    def test_mcp_401_includes_exact_www_authenticate_header(self) -> None:
        expected_header = (
            'Bearer resource_metadata='
            '"https://fpl-mcp-server-kaol.onrender.com/.well-known/oauth-protected-resource"'
        )

        # Unauthenticated request without trailing slash
        resp_no_auth = self.client.post(
            "/mcp/testsecret123",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        self.assertEqual(resp_no_auth.status_code, 401)
        self.assertEqual(resp_no_auth.headers.get("www-authenticate"), expected_header)

        # Invalid bearer token
        resp_bad_auth = self.client.post(
            "/mcp/testsecret123",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={
                "Authorization": "Bearer totally-invalid-token",
                "Accept": "application/json, text/event-stream",
            },
        )
        self.assertEqual(resp_bad_auth.status_code, 401)
        self.assertEqual(resp_bad_auth.headers.get("www-authenticate"), expected_header)


if __name__ == "__main__":
    unittest.main()
