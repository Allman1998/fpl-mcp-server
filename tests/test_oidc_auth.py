import base64
import json
import time
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import httpx

from fpl_server.auth import (
    FPL_OIDC_CLIENT_ID,
    build_oidc_authorize_url,
    generate_pkce_pair,
    is_user_access_token,
)
from fpl_server.client import FPLClient
from fpl_server.persistent_store import PersistentStore
from fpl_server.state import SessionStore


def _make_jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{header}.{body}.sig"


class OidcAuthAndRefreshTests(unittest.IsolatedAsyncioTestCase):
    def test_build_oidc_authorize_url(self) -> None:
        verifier, challenge = generate_pkce_pair()
        self.assertTrue(len(verifier) >= 43)
        self.assertTrue(len(challenge) >= 43)

        url = build_oidc_authorize_url(challenge, "state-abc")
        parsed = urlparse(url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "account.premierleague.com")
        self.assertEqual(parsed.path, "/as/authorize")
        qs = parse_qs(parsed.query)
        self.assertEqual(qs["client_id"], [FPL_OIDC_CLIENT_ID])
        self.assertEqual(qs["redirect_uri"], ["https://fantasy.premierleague.com/"])
        self.assertEqual(qs["response_type"], ["code"])
        self.assertEqual(qs["code_challenge"], [challenge])
        self.assertEqual(qs["code_challenge_method"], ["S256"])
        self.assertIn("offline_access", qs["scope"][0])

    def test_is_user_access_token_filters_davinci_bootstrap_jwts(self) -> None:
        davinci_jwt = _make_jwt(
            {"usage": "startSpecificFlowOrPolicyNonUserContext", "sub": "u1", "aud": "a1"}
        )
        self_aud_jwt = _make_jwt({"sub": "same", "aud": "same"})
        user_jwt = _make_jwt({"sub": "user-123", "aud": FPL_OIDC_CLIENT_ID})

        self.assertFalse(is_user_access_token(davinci_jwt))
        self.assertFalse(is_user_access_token(self_aud_jwt))
        self.assertTrue(is_user_access_token(user_jwt))
        self.assertTrue(is_user_access_token(f"Bearer {user_jwt}"))

    async def test_client_auto_refreshes_on_401_and_persists_rotated_tokens(self) -> None:
        ps = PersistentStore(namespace="fpl_refresh_test", url="", token="")
        session_store = SessionStore(persistent_store=ps)

        client = FPLClient(store=session_store)
        client.set_api_token(
            "expired-access-token",
            refresh_token="refresh-tok-v1",
            expires_at=time.time() + 3600,
        )
        client.user_info = {"player": {"entry": 12345}}
        session_store.save_session("sess-refresh-1", client)

        req = httpx.Request("GET", "https://fantasy.premierleague.com/api/me/")
        resp_401 = httpx.Response(401, request=req, json={"detail": "token expired"})
        resp_200 = httpx.Response(
            200, request=req, json={"player": {"entry": 12345, "first_name": "Alex"}}
        )

        with (
            patch.object(
                FPLClient,
                "_send_once",
                new=AsyncMock(side_effect=[resp_401, resp_200]),
            ) as mock_send,
            patch(
                "fpl_server.auth.refresh_oidc_token",
                new=AsyncMock(
                    return_value={
                        "access_token": "fresh-access-token-v2",
                        "refresh_token": "refresh-tok-v2",
                        "expires_in": 3600,
                    }
                ),
            ) as mock_refresh,
        ):
            result = await client.get_me()

        self.assertEqual(result["player"]["entry"], 12345)
        self.assertEqual(mock_send.await_count, 2)
        mock_refresh.assert_awaited_once_with("refresh-tok-v1")
        self.assertEqual(client.api_token, "Bearer fresh-access-token-v2")
        self.assertEqual(client.refresh_token, "refresh-tok-v2")

        # Verify rotated tokens were persisted back to PersistentStore
        session_store.active_sessions.pop("sess-refresh-1", None)
        rehydrated = session_store.get_client("sess-refresh-1")
        self.assertIsNotNone(rehydrated)
        self.assertEqual(rehydrated.api_token, "Bearer fresh-access-token-v2")
        self.assertEqual(rehydrated.refresh_token, "refresh-tok-v2")


if __name__ == "__main__":
    unittest.main()
