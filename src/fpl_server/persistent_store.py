"""Persistent key-value store backed by Upstash Redis with in-memory fallback."""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

logger = logging.getLogger("fpl_persistent_store")

_MISSING = object()


class PersistentStore:
    """JSON key-value store backed by Upstash Redis with in-memory dict fallback.

    Reads ``UPSTASH_REDIS_REST_URL`` and ``UPSTASH_REDIS_REST_TOKEN`` from the
    environment when explicit credentials are not supplied. If either variable
    is unset or empty, transparently falls back to an in-memory dictionary with
    TTL expiration so local runs and unit tests work without Redis.
    """

    def __init__(
        self,
        namespace: str = "",
        *,
        url: str | None = None,
        token: str | None = None,
        redis_client: Any | None = None,
        default_ttl: int | None = None,
    ) -> None:
        self.namespace = namespace.strip(":")
        self.default_ttl = default_ttl
        self._memory: dict[str, tuple[str, float | None]] = {}

        if redis_client is not None:
            self._redis = redis_client
        else:
            env_url = (
                url if url is not None else os.environ.get("UPSTASH_REDIS_REST_URL", "")
            ).strip()
            env_token = (
                token
                if token is not None
                else os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
            ).strip()
            if env_url and env_token:
                from upstash_redis import Redis

                self._redis = Redis(url=env_url, token=env_token)
                logger.info(
                    "PersistentStore[%s] connected to Upstash Redis.",
                    self.namespace or "default",
                )
            else:
                self._redis = None

    @property
    def is_redis_backed(self) -> bool:
        """Return True when backed by Upstash Redis, False for in-memory fallback."""
        return self._redis is not None

    def scoped(self, sub_namespace: str, *, default_ttl: int | None = None) -> PersistentStore:
        """Create a child store sharing the same Redis client under a sub-namespace."""
        sub = sub_namespace.strip(":")
        combined = f"{self.namespace}:{sub}" if self.namespace and sub else (self.namespace or sub)
        return PersistentStore(
            namespace=combined,
            redis_client=self._redis,
            url="" if self._redis is None else None,
            token="" if self._redis is None else None,
            default_ttl=default_ttl if default_ttl is not None else self.default_ttl,
        )

    def _full_key(self, key: str) -> str:
        if self.namespace:
            return f"{self.namespace}:{key}"
        return key

    def _deserialize(self, raw: Any) -> Any:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        if isinstance(raw, str):
            return json.loads(raw)
        return raw

    def set(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
        """Store a JSON-serializable value under *key* with optional TTL in seconds."""
        ttl = self.default_ttl if ttl_seconds is None else ttl_seconds
        payload = json.dumps(value)
        full_key = self._full_key(key)

        if self._redis is not None:
            if ttl is not None and ttl > 0:
                self._redis.set(full_key, payload, ex=int(ttl))
            else:
                self._redis.set(full_key, payload)
            return

        expires_at = (time.time() + float(ttl)) if (ttl is not None and ttl > 0) else None
        self._memory[full_key] = (payload, expires_at)

    def get(self, key: str, default: Any = None) -> Any:
        """Retrieve and deserialize the value stored under *key*, or *default*."""
        full_key = self._full_key(key)

        if self._redis is not None:
            raw = self._redis.get(full_key)
            if raw is None:
                return default
            return self._deserialize(raw)

        entry = self._memory.get(full_key)
        if entry is None:
            return default
        payload, expires_at = entry
        if expires_at is not None and time.time() >= expires_at:
            self._memory.pop(full_key, None)
            return default
        return json.loads(payload)

    def delete(self, key: str) -> None:
        """Delete *key* if present."""
        full_key = self._full_key(key)
        if self._redis is not None:
            self._redis.delete(full_key)
            return
        self._memory.pop(full_key, None)

    def pop(self, key: str, default: Any = None) -> Any:
        """Atomically retrieve and remove *key*, returning *default* if missing/expired."""
        full_key = self._full_key(key)

        if self._redis is not None:
            if hasattr(self._redis, "getdel"):
                raw = self._redis.getdel(full_key)
                if raw is None:
                    return default
                return self._deserialize(raw)
            value = self.get(key, _MISSING)
            if value is _MISSING:
                return default
            self.delete(key)
            return value

        entry = self._memory.pop(full_key, None)
        if entry is None:
            return default
        payload, expires_at = entry
        if expires_at is not None and time.time() >= expires_at:
            return default
        return json.loads(payload)

    def exists(self, key: str) -> bool:
        """Return True if *key* exists and has not expired."""
        return self.get(key, _MISSING) is not _MISSING

    def clear_memory(self) -> None:
        """Clear in-memory fallback entries (used in unit tests)."""
        self._memory.clear()

    def __contains__(self, key: str) -> bool:
        return self.exists(key)
