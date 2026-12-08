"""
Short-TTL market data cache for Fyers REST payloads.

L1: in-process memory (always)
L2: Redis when available (shared across restarts / multi-worker reads)

Multiple UI polls + strategies hit the same symbols; caching quotes/option
chains for a few seconds collapses duplicate traffic and rate-limit pressure.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


class MarketCache:
    def __init__(self):
        self._lock = threading.Lock()
        self._store: Dict[str, Tuple[float, Any]] = {}  # key -> (expires_at, value)
        self._inflight: Dict[str, Tuple[threading.Event, list]] = {}
        self.hits = 0
        self.misses = 0
        self.l2_hits = 0
        self.l2_misses = 0
        self.l2_writes = 0
        self.single_flight_joins = 0

    def _redis_key(self, key: str) -> str:
        from app.services.redis_client import key as rkey
        return rkey("mkt", key)

    def _ist_today(self) -> str:
        try:
            from datetime import datetime
            from app.utils.market_hours import IST
            return datetime.now(IST).date().isoformat()
        except Exception:
            from datetime import datetime
            return datetime.now().date().isoformat()

    def _is_market_open_now(self) -> bool:
        try:
            from app.utils.market_hours import session_is_open
            return bool(session_is_open())
        except Exception:
            return False

    def _l2_get(self, key: str) -> Optional[Tuple[Any, float]]:
        from app.services import redis_client as rc

        if not rc.is_available():
            return None
        try:
            raw = rc.get_json(self._redis_key(key))
            if raw is None:
                self.l2_misses += 1
                return None
            # Unwrap timestamped envelope; reject stale or prior-session data during open market
            if isinstance(raw, dict) and "_l2_ts" in raw and "data" in raw:
                now = time.time()
                cached_at = float(raw.get("_l2_ts") or 0.0)
                orig_ttl = float(raw.get("_l2_ttl") or 0.0)
                age = now - cached_at
                if orig_ttl > 0 and age >= orig_ttl:
                    self.l2_misses += 1
                    return None
                if self._is_market_open_now() and raw.get("_l2_session") != self._ist_today():
                    self.l2_misses += 1
                    return None
                remaining = max(0.5, orig_ttl - age) if orig_ttl > 0 else 3.0
                self.l2_hits += 1
                return raw["data"], remaining
            self.l2_hits += 1
            return raw, 3.0
        except Exception as e:
            logger.debug("[market_cache] l2 get: %s", e)
            self.l2_misses += 1
            return None

    def _l2_set(self, key: str, value: Any, ttl: float) -> None:
        from app.services import redis_client as rc

        if not rc.is_available():
            return
        try:
            envelope = {
                "_l2_ts": time.time(),
                "_l2_ttl": float(ttl),
                "_l2_session": self._ist_today(),
                "data": value,
            }
            # Redis TTL in whole seconds (min 1)
            rc.set_json(self._redis_key(key), envelope, ttl=max(1, int(ttl)))
            self.l2_writes += 1
        except Exception as e:
            logger.debug("[market_cache] l2 set: %s", e)

    def _l2_clear_pattern(self) -> None:
        """Best-effort clear of market cache keys (SCAN)."""
        from app.services import redis_client as rc

        client = rc.get_redis()
        if not client:
            return
        try:
            prefix = self._redis_key("")
            # prefix ends with trailing piece — use mkt:
            pattern = rc.key("mkt", "*")
            cursor = 0
            while True:
                cursor, keys = client.scan(cursor=cursor, match=pattern, count=200)
                if keys:
                    client.delete(*keys)
                if cursor == 0:
                    break
        except Exception as e:
            logger.debug("[market_cache] l2 clear: %s", e)

    def _purge_expired(self, now: float) -> None:
        dead = [k for k, (exp, _) in self._store.items() if exp <= now]
        for k in dead:
            del self._store[k]

    def get(self, key: str) -> Optional[Any]:
        now = time.time()
        with self._lock:
            item = self._store.get(key)
            if item:
                exp, value = item
                if exp > now:
                    self.hits += 1
                    return value
                del self._store[key]

        # L2 Redis
        l2_res = self._l2_get(key)
        if l2_res is not None:
            l2_val, remaining = l2_res
            # Promote to L1 with actual remaining TTL (capped at 15s)
            with self._lock:
                self._store[key] = (now + min(remaining, 15.0), l2_val)
                self.hits += 1
            return l2_val

        with self._lock:
            self.misses += 1
        return None

    def set(self, key: str, value: Any, ttl: float) -> None:
        now = time.time()
        with self._lock:
            if len(self._store) > 2000:
                self._purge_expired(now)
            self._store[key] = (now + max(ttl, 0.5), value)
        self._l2_set(key, value, ttl)

    def delete(self, key: str) -> None:
        with self._lock:
            self._store.pop(key, None)
        try:
            from app.services import redis_client as rc

            client = rc.get_redis()
            if client:
                client.delete(self._redis_key(key))
        except Exception:
            pass

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self.hits = 0
            self.misses = 0
            self.l2_hits = 0
            self.l2_misses = 0
            self.l2_writes = 0
        self._l2_clear_pattern()

    def stats(self) -> Dict[str, Any]:
        from app.services import redis_client as rc

        with self._lock:
            return {
                "entries": len(self._store),
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate": round(self.hits / max(self.hits + self.misses, 1), 3),
                "l2_hits": self.l2_hits,
                "l2_misses": self.l2_misses,
                "l2_writes": self.l2_writes,
                "single_flight_joins": self.single_flight_joins,
                "l2_backend": "redis" if rc.is_available() else "off",
            }

    def cached_call(
        self,
        key: str,
        ttl: float,
        fn: Callable[[], Any],
        cache_errors: bool = False,
    ) -> Any:
        hit = self.get(key)
        if hit is not None:
            if isinstance(hit, dict):
                out = dict(hit)
                out["_cache"] = "hit"
                return out
            return hit

        leader = False
        event: Optional[threading.Event] = None
        box: list = []
        with self._lock:
            hit2 = self._store.get(key)
            if hit2 and hit2[0] > time.time():
                self.hits += 1
                val = hit2[1]
                if isinstance(val, dict):
                    out = dict(val)
                    out["_cache"] = "hit"
                    return out
                return val
            slot = self._inflight.get(key)
            if slot:
                event, box = slot
                self.single_flight_joins += 1
            else:
                event = threading.Event()
                box = []
                self._inflight[key] = (event, box)
                leader = True

        if not leader:
            event.wait(timeout=30.0)
            if box:
                value = box[0]
                if isinstance(value, dict):
                    out = dict(value)
                    out["_cache"] = "hit"
                    out["_single_flight"] = True
                    return out
                return value
            hit = self.get(key)
            if hit is not None:
                if isinstance(hit, dict):
                    out = dict(hit)
                    out["_cache"] = "hit"
                    return out
                return hit

        try:
            value = fn()
            ok = True
            if isinstance(value, dict) and value.get("success") is False:
                ok = False
            if ok or cache_errors:
                self.set(key, value, ttl)
            box.append(value)
            if isinstance(value, dict):
                out = dict(value)
                out["_cache"] = "miss"
                return out
            return value
        finally:
            event.set()
            with self._lock:
                self._inflight.pop(key, None)


def make_key(prefix: str, *parts: Any) -> str:
    raw = json.dumps(parts, sort_keys=True, default=str)
    digest = hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}:{digest}"


_cache: Optional[MarketCache] = None


def get_market_cache() -> MarketCache:
    global _cache
    if _cache is None:
        _cache = MarketCache()
    return _cache
