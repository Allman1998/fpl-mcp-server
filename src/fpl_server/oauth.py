from __future__ import annotations

import secrets
import time
from dataclasses import dataclass

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .persistent_store import PersistentStore

ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600
PENDING_AUTH_TTL_SECONDS = 600
AUTH_CODE_TTL_SECONDS = 600


@dataclass
class PendingAuthorization:
    client: OAuthClientInformationFull
    params: AuthorizationParams
    expires_at: float
    login_status: str | None = None
    login_error: str | None = None
    login_session_id: str | None = None

    def to_dict(self) -> dict:
        return {
            "client": self.client.model_dump(mode="json"),
            "params": self.params.model_dump(mode="json"),
            "expires_at": self.expires_at,
            "login_status": self.login_status,
            "login_error": self.login_error,
            "login_session_id": self.login_session_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> PendingAuthorization:
        return cls(
            client=OAuthClientInformationFull.model_validate(data["client"]),
            params=AuthorizationParams.model_validate(data["params"]),
            expires_at=float(data["expires_at"]),
            login_status=data.get("login_status"),
            login_error=data.get("login_error"),
            login_session_id=data.get("login_session_id"),
        )


class FPLOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    def __init__(self, issuer_url: str, store: PersistentStore | None = None):
        self.issuer_url = issuer_url.rstrip("/")
        base_store = store if store is not None else PersistentStore(namespace="fpl:oauth")
        self.clients_store = base_store.scoped("clients")
        self.pending_store = base_store.scoped("pending", default_ttl=PENDING_AUTH_TTL_SECONDS)
        self.codes_store = base_store.scoped("codes", default_ttl=AUTH_CODE_TTL_SECONDS)
        self.access_tokens_store = base_store.scoped(
            "access_tokens", default_ttl=ACCESS_TOKEN_TTL_SECONDS
        )
        self.refresh_tokens_store = base_store.scoped(
            "refresh_tokens", default_ttl=REFRESH_TOKEN_TTL_SECONDS
        )

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self.clients_store.get(client_id)
        if not raw:
            return None
        return OAuthClientInformationFull.model_validate(raw)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise ValueError("client_info.client_id is required")
        self.clients_store.set(client_info.client_id, client_info.model_dump(mode="json"))

    def get_pending(self, request_id: str) -> PendingAuthorization | None:
        raw = self.pending_store.get(request_id)
        if not raw:
            return None
        pending = PendingAuthorization.from_dict(raw)
        if pending.expires_at < time.time():
            self.pending_store.delete(request_id)
            return None
        return pending

    def save_pending(self, request_id: str, pending: PendingAuthorization) -> None:
        remaining = max(1, int(pending.expires_at - time.time()))
        self.pending_store.set(request_id, pending.to_dict(), ttl_seconds=remaining)

    def update_pending(self, request_id: str, **updates) -> PendingAuthorization | None:
        pending = self.get_pending(request_id)
        if pending is None:
            return None
        for key, value in updates.items():
            if hasattr(pending, key):
                setattr(pending, key, value)
        self.save_pending(request_id, pending)
        return pending

    async def authorize(
        self,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
    ) -> str:
        request_id = secrets.token_urlsafe(32)

        pending = PendingAuthorization(
            client=client,
            params=params,
            expires_at=time.time() + PENDING_AUTH_TTL_SECONDS,
        )
        self.save_pending(request_id, pending)

        base = self.issuer_url.rsplit("/mcp/", 1)[0]
        return f"{base}/login/{request_id}?oauth=1"

    async def load_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: str,
    ) -> AuthorizationCode | None:
        raw = self.codes_store.get(authorization_code)
        if not raw:
            return None

        code = AuthorizationCode.model_validate(raw)

        if code.expires_at < time.time():
            self.codes_store.delete(authorization_code)
            return None

        if code.client_id != client.client_id:
            return None

        return code

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        self.codes_store.delete(authorization_code.code)

        access_token = secrets.token_urlsafe(48)
        refresh_token = secrets.token_urlsafe(48)

        expires_in = ACCESS_TOKEN_TTL_SECONDS
        now = time.time()

        access_obj = AccessToken(
            token=access_token,
            client_id=client.client_id,
            scopes=authorization_code.scopes,
            expires_at=int(now + expires_in),
            resource=authorization_code.resource,
            subject=authorization_code.subject,
        )
        self.access_tokens_store.set(
            access_token,
            access_obj.model_dump(mode="json"),
            ttl_seconds=expires_in,
        )

        refresh_obj = RefreshToken(
            token=refresh_token,
            client_id=client.client_id,
            scopes=authorization_code.scopes,
            expires_at=int(now + REFRESH_TOKEN_TTL_SECONDS),
            subject=authorization_code.subject,
        )
        self.refresh_tokens_store.set(
            refresh_token,
            refresh_obj.model_dump(mode="json"),
            ttl_seconds=REFRESH_TOKEN_TTL_SECONDS,
        )

        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=expires_in,
            refresh_token=refresh_token,
            scope=" ".join(authorization_code.scopes),
        )

    async def load_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
    ) -> RefreshToken | None:
        raw = self.refresh_tokens_store.get(refresh_token)
        if not raw:
            return None

        token = RefreshToken.model_validate(raw)

        if token.expires_at and token.expires_at < time.time():
            self.refresh_tokens_store.delete(refresh_token)
            return None

        if token.client_id != client.client_id:
            return None

        return token

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        self.refresh_tokens_store.delete(refresh_token.token)

        access_token = secrets.token_urlsafe(48)
        new_refresh = secrets.token_urlsafe(48)

        expires_in = ACCESS_TOKEN_TTL_SECONDS
        now = time.time()
        granted_scopes = scopes or refresh_token.scopes

        access_obj = AccessToken(
            token=access_token,
            client_id=client.client_id,
            scopes=granted_scopes,
            expires_at=int(now + expires_in),
            subject=refresh_token.subject,
        )
        self.access_tokens_store.set(
            access_token,
            access_obj.model_dump(mode="json"),
            ttl_seconds=expires_in,
        )

        refresh_obj = RefreshToken(
            token=new_refresh,
            client_id=client.client_id,
            scopes=granted_scopes,
            expires_at=int(now + REFRESH_TOKEN_TTL_SECONDS),
            subject=refresh_token.subject,
        )
        self.refresh_tokens_store.set(
            new_refresh,
            refresh_obj.model_dump(mode="json"),
            ttl_seconds=REFRESH_TOKEN_TTL_SECONDS,
        )

        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=expires_in,
            refresh_token=new_refresh,
            scope=" ".join(granted_scopes),
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        raw = self.access_tokens_store.get(token)
        if not raw:
            return None

        access = AccessToken.model_validate(raw)

        if access.expires_at and access.expires_at < time.time():
            self.access_tokens_store.delete(token)
            return None

        return access

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        token_value = getattr(token, "token", "")
        if not token_value:
            return
        self.access_tokens_store.delete(token_value)
        self.refresh_tokens_store.delete(token_value)

    def complete_fpl_login(self, request_id: str, session_id: str) -> str | None:
        raw = self.pending_store.pop(request_id, None)
        if not raw:
            return None

        pending = PendingAuthorization.from_dict(raw)
        if pending.expires_at < time.time():
            return None

        params = pending.params
        code = secrets.token_urlsafe(48)

        code_obj = AuthorizationCode(
            code=code,
            scopes=params.scopes or ["read"],
            expires_at=int(time.time() + AUTH_CODE_TTL_SECONDS),
            client_id=pending.client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=session_id,
        )
        self.codes_store.set(
            code,
            code_obj.model_dump(mode="json"),
            ttl_seconds=AUTH_CODE_TTL_SECONDS,
        )

        return construct_redirect_uri(
            str(params.redirect_uri),
            code=code,
            state=params.state,
        )