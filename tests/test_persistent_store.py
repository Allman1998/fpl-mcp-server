import os
import time
import unittest
from unittest.mock import patch

from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken, AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

from fpl_server import mcp_tools
from fpl_server.client import FPLClient
from fpl_server.oauth import FPLOAuthProvider
from fpl_server.persistent_store import PersistentStore
from fpl_server.state import SessionStore, store


class _FakeUpstashRedis:
    """In-memory stand-in matching upstash_redis.Redis REST methods for testing."""

    def __init__(self) -> None:
        self.data: dict[str, tuple[str, float | None]] = {}
        self.last_ex: dict[str, int | None] = {}

    def set(self, key: str, value: str, ex: int | None = None) -> bool:
        expires_at = (time.time() + ex) if ex else None
        self.data[key] = (value, expires_at)
        self.last_ex[key] = ex
        return True

    def get(self, key: str) -> str | None:
        entry = self.data.get(key)
        if entry is None:
            return None
        val, expires_at = entry
        if expires_at is not None and time.time() >= expires_at:
            self.data.pop(key, None)
            return None
        return val

    def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.data:
                del self.data[key]
                removed += 1
        return removed

    def getdel(self, key: str) -> str | None:
        val = self.get(key)
        if val is not None:
            self.delete(key)
        return val


class PersistentStoreTests(unittest.IsolatedAsyncioTestCase):
    def test_memory_fallback_when_env_unset(self) -> None:
        with patch.dict(
            os.environ,
            {"UPSTASH_REDIS_REST_URL": "", "UPSTASH_REDIS_REST_TOKEN": ""},
            clear=False,
        ):
            ps = PersistentStore(namespace="test")

        self.assertFalse(ps.is_redis_backed)
        ps.set("k1", {"hello": "world"})
        self.assertTrue(ps.exists("k1"))
        self.assertEqual(ps.get("k1"), {"hello": "world"})

        # Pop removes the key atomically
        self.assertEqual(ps.pop("k1"), {"hello": "world"})
        self.assertIsNone(ps.get("k1"))
        self.assertFalse(ps.exists("k1"))

    def test_memory_fallback_ttl_expiry(self) -> None:
        ps = PersistentStore(namespace="ttl", url="", token="")
        ps.set("ephemeral", {"ok": True}, ttl_seconds=1)
        self.assertEqual(ps.get("ephemeral"), {"ok": True})

        # Simulate clock advancing past TTL
        future = time.time() + 5
        with patch("fpl_server.persistent_store.time.time", return_value=future):
            self.assertIsNone(ps.get("ephemeral"))
            self.assertFalse(ps.exists("ephemeral"))

    def test_reads_upstash_env_vars_to_build_redis_client(self) -> None:
        fake_redis = _FakeUpstashRedis()
        with (
            patch.dict(
                os.environ,
                {
                    "UPSTASH_REDIS_REST_URL": "https://example.upstash.io",
                    "UPSTASH_REDIS_REST_TOKEN": "secret-token",
                },
                clear=False,
            ),
            patch("upstash_redis.Redis", return_value=fake_redis) as mock_redis_cls,
        ):
            ps = PersistentStore(namespace="envtest")

        mock_redis_cls.assert_called_once_with(
            url="https://example.upstash.io",
            token="secret-token",
        )
        self.assertTrue(ps.is_redis_backed)
        ps.set("alpha", {"x": 1}, ttl_seconds=60)
        self.assertEqual(fake_redis.last_ex["envtest:alpha"], 60)
        self.assertEqual(ps.get("alpha"), {"x": 1})

    async def test_oauth_provider_persists_clients_and_tokens_across_restarts(self) -> None:
        fake_redis = _FakeUpstashRedis()
        issuer = "https://fpl-mcp-server-kaol.onrender.com/mcp/testsecret"

        provider_before_sleep = FPLOAuthProvider(
            issuer,
            store=PersistentStore(namespace="fpl:oauth", redis_client=fake_redis),
        )

        client_info = OAuthClientInformationFull(
            client_id="claude-client-123",
            redirect_uris=[AnyUrl("https://claude.ai/api/mcp/auth_callback")],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            client_name="Claude",
            scope="read",
        )
        await provider_before_sleep.register_client(client_info)

        params = AuthorizationParams(
            state="state-xyz",
            scopes=["read"],
            code_challenge="challenge-abc",
            redirect_uri=AnyUrl("https://claude.ai/api/mcp/auth_callback"),
            redirect_uri_provided_explicitly=True,
            resource=issuer,
        )
        login_url = await provider_before_sleep.authorize(client_info, params)
        request_id = login_url.split("/login/")[1].split("?")[0]

        provider_before_sleep.update_pending(
            request_id,
            login_status="success",
            login_session_id="fpl-session-42",
        )
        redirect = provider_before_sleep.complete_fpl_login(request_id, "fpl-session-42")
        self.assertIsNotNone(redirect)
        auth_code = redirect.split("code=")[1].split("&")[0]

        # Simulate Render restart: fresh FPLOAuthProvider with empty memory, same Redis
        provider_after_restart = FPLOAuthProvider(
            issuer,
            store=PersistentStore(namespace="fpl:oauth", redis_client=fake_redis),
        )

        loaded_client = await provider_after_restart.get_client("claude-client-123")
        self.assertIsNotNone(loaded_client)
        self.assertEqual(loaded_client.client_id, "claude-client-123")

        loaded_code = await provider_after_restart.load_authorization_code(
            loaded_client, auth_code
        )
        self.assertIsNotNone(loaded_code)
        self.assertEqual(loaded_code.subject, "fpl-session-42")

        token_resp = await provider_after_restart.exchange_authorization_code(
            loaded_client, loaded_code
        )

        # Simulate a second Render restart after token exchange
        provider_after_second_restart = FPLOAuthProvider(
            issuer,
            store=PersistentStore(namespace="fpl:oauth", redis_client=fake_redis),
        )
        access = await provider_after_second_restart.load_access_token(
            token_resp.access_token
        )
        self.assertIsNotNone(access)
        self.assertEqual(access.subject, "fpl-session-42")
        self.assertEqual(access.client_id, "claude-client-123")

        refresh = await provider_after_second_restart.load_refresh_token(
            loaded_client, token_resp.refresh_token
        )
        self.assertIsNotNone(refresh)
        self.assertEqual(refresh.subject, "fpl-session-42")

        refreshed = await provider_after_second_restart.exchange_refresh_token(
            loaded_client, refresh, ["read"]
        )
        new_access = await provider_after_second_restart.load_access_token(
            refreshed.access_token
        )
        self.assertIsNotNone(new_access)
        self.assertEqual(new_access.subject, "fpl-session-42")

    async def test_fpl_session_persists_across_restarts_and_resolves_via_oauth_subject(self) -> None:
        fake_redis = _FakeUpstashRedis()
        ps = PersistentStore(namespace="fpl", redis_client=fake_redis)

        store_before = SessionStore(persistent_store=ps)
        client = FPLClient(store=store_before)
        client.set_api_token("fpl-jwt-token")
        client.set_cookies({"pl_profile": "cookie-value-123"})
        client.user_info = {"player": {"entry": 987654, "first_name": "Alex", "last_name": "Test"}}

        # Save session without calling external FPL API
        store_before.save_session("persisted-session-1", client)

        # Simulate Render restart: brand-new SessionStore with empty in-memory active_sessions
        store_after = SessionStore(persistent_store=ps)
        self.assertEqual(store_after.active_sessions, {})

        rehydrated = store_after.get_client("persisted-session-1")
        self.assertIsNotNone(rehydrated)
        self.assertEqual(rehydrated.api_token, "Bearer fpl-jwt-token")
        self.assertEqual(rehydrated.cookies, {"pl_profile": "cookie-value-123"})
        self.assertEqual(store_after.get_user_entry_id(rehydrated), 987654)

        # Verify _get_client() recovers session from OAuth AccessToken.subject when _active_session_id is None
        prev_active = mcp_tools._active_session_id
        prev_session_store = store.session_store
        store.session_store = store_after.session_store
        store.active_sessions.pop("persisted-session-1", None)
        mcp_tools._active_session_id = None

        auth_user = AuthenticatedUser(
            AccessToken(
                token="oauth-access-token",
                client_id="claude-client-123",
                scopes=["read"],
                expires_at=int(time.time()) + 3600,
                subject="persisted-session-1",
            )
        )
        ctx_token = auth_context_var.set(auth_user)
        try:
            recovered = mcp_tools._get_client()
            self.assertIsNotNone(recovered)
            self.assertEqual(recovered.api_token, "Bearer fpl-jwt-token")
            self.assertEqual(recovered.cookies, {"pl_profile": "cookie-value-123"})
        finally:
            auth_context_var.reset(ctx_token)
            mcp_tools._active_session_id = prev_active
            store.session_store = prev_session_store
            store.active_sessions.pop("persisted-session-1", None)


if __name__ == "__main__":
    unittest.main()
