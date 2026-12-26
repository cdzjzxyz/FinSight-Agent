"""Redis-backed multi-turn session history and response cache with safe in-memory fallback."""

from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from typing import Any

from app.config import Settings, get_settings

try:
    import redis  # type: ignore
except ImportError:  # pragma: no cover
    redis = None


class SessionAndCacheStore:
    """Uses Redis when reachable; transparently falls back to bounded in-memory store."""

    def __init__(self, settings: Settings | None = None, max_local_items: int = 256) -> None:
        self.settings = settings or get_settings()
        self.ttl = self.settings.redis_ttl_seconds
        self.max_local_items = max_local_items
        self._local_sessions: dict[str, list[dict[str, str]]] = {}
        self._local_cache: OrderedDict[str, str] = OrderedDict()
        self._redis = None
        self.backend = "memory_fallback"
        self._try_connect_redis()

    def _try_connect_redis(self) -> None:
        if redis is None or not self.settings.redis_url:
            return
        try:
            client = redis.Redis.from_url(
                self.settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
            )
            client.ping()
            self._redis = client
            self.backend = "redis"
        except Exception:
            self._redis = None
            self.backend = "memory_fallback"

    def get_history(self, session_id: str, max_turns: int = 6) -> list[dict[str, str]]:
        key = f"finsight:session:{session_id}"
        if self._redis is not None:
            try:
                raw = self._redis.get(key)
                if raw:
                    items = json.loads(raw)
                    return items[-(max_turns * 2) :]
                return []
            except Exception:
                pass
        return self._local_sessions.get(session_id, [])[-(max_turns * 2) :]

    def append_turn(self, session_id: str, user_msg: str, assistant_msg: str, max_turns: int = 8) -> None:
        history = self.get_history(session_id, max_turns=max_turns)
        history.append({"role": "user", "content": user_msg})
        history.append({"role": "assistant", "content": assistant_msg[:1200]})
        history = history[-(max_turns * 2) :]
        key = f"finsight:session:{session_id}"
        if self._redis is not None:
            try:
                self._redis.setex(key, self.ttl, json.dumps(history, ensure_ascii=False))
                return
            except Exception:
                pass
        self._local_sessions[session_id] = history

    def clear_session(self, session_id: str) -> None:
        key = f"finsight:session:{session_id}"
        if self._redis is not None:
            try:
                self._redis.delete(key)
            except Exception:
                pass
        self._local_sessions.pop(session_id, None)

    @staticmethod
    def _cache_key(query: str, mode: str, user_id: str, llm_mode: str) -> str:
        digest = hashlib.sha256(f"{mode}|{llm_mode}|{user_id}|{query.strip()}".encode("utf-8")).hexdigest()[:24]
        return f"finsight:cache:{digest}"

    def get_cached_response(self, query: str, mode: str, user_id: str, llm_mode: str) -> dict[str, Any] | None:
        key = self._cache_key(query, mode, user_id, llm_mode)
        if self._redis is not None:
            try:
                raw = self._redis.get(key)
                if raw:
                    return json.loads(raw)
            except Exception:
                pass
        raw = self._local_cache.get(key)
        if raw:
            self._local_cache.move_to_end(key)
            return json.loads(raw)
        return None

    def set_cached_response(self, query: str, mode: str, user_id: str, llm_mode: str, payload: dict[str, Any]) -> None:
        key = self._cache_key(query, mode, user_id, llm_mode)
        serialized = json.dumps(payload, ensure_ascii=False)
        if self._redis is not None:
            try:
                self._redis.setex(key, self.ttl, serialized)
                return
            except Exception:
                pass
        self._local_cache[key] = serialized
        self._local_cache.move_to_end(key)
        while len(self._local_cache) > self.max_local_items:
            self._local_cache.popitem(last=False)
