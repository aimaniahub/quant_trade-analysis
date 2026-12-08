"""
Process-wide async rate limiter for Fyers REST calls.

Fyers free/retail apps often cap around ~10 requests/second and also have
burst / daily limits. This limiter serializes and spaces outbound history/
quote calls so MA + radar + confluence don't stampede the API together.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Fyers documented Data API caps (Standard plan default: 5 RPS, 50 RPM, 5,000/day;
# Prime: 10 RPS, 500 RPM, 5,000,000/day). Keep safe headroom under Standard limits.
FYERS_RPS_LIMIT = 4
FYERS_RPM_LIMIT = 45
FYERS_DAILY_LIMIT = 4800
HARVEST_MIN_INTERVAL = 1.3    # ~46 RPM max, safe under 50 RPM Standard cap
IDLE_MIN_INTERVAL = 1.35


def _ist_date_str() -> str:
    try:
        from datetime import datetime
        from app.utils.market_hours import IST
        return datetime.now(IST).date().isoformat()
    except Exception:
        from datetime import datetime
        return datetime.now().date().isoformat()


class AsyncRateLimiter:
    def __init__(
        self,
        min_interval: float = 1.35,
        rpm_limit: int = FYERS_RPM_LIMIT,
        rps_limit: int = FYERS_RPS_LIMIT,
        daily_limit: int = FYERS_DAILY_LIMIT,
        cooldown_on_limit: float = 15.0,
    ):
        """
        Args:
            min_interval: minimum seconds between granted tokens (~1.35s for 45 RPM)
            rpm_limit: maximum allowable requests in any rolling 60-second window
            rps_limit: maximum allowable requests in any rolling 1-second window
            daily_limit: maximum allowable requests per IST trading day
            cooldown_on_limit: extra sleep after a 429 / "request limit" response
        """
        self.min_interval = min_interval
        self.rpm_limit = rpm_limit
        self.rps_limit = max(1, int(rps_limit))
        self.daily_limit = max(1, int(daily_limit))
        self.cooldown_on_limit = cooldown_on_limit
        self._lock = asyncio.Lock()
        self._sync = threading.Lock()
        self._last_grant = 0.0
        self._cooldown_until = 0.0
        self._limit_hits = 0
        self._trip_count = 0
        self._total_grants = 0
        self._daily_grants = 0
        self._daily_date = _ist_date_str()
        self._grant_times: deque = deque()
        self._sec_times: deque = deque()
        self._wait_tls = threading.local()
        self._rpm_peak = 0

    @property
    def in_cooldown(self) -> bool:
        return time.monotonic() < self._cooldown_until

    @property
    def cooldown_remaining(self) -> float:
        return max(0.0, self._cooldown_until - time.monotonic())

    @property
    def total_grants(self) -> int:
        return self._total_grants

    @property
    def trip_count(self) -> int:
        return self._trip_count

    def set_min_interval(self, interval: float) -> None:
        with self._sync:
            self.min_interval = max(0.05, float(interval))

    def last_wait_s(self) -> float:
        return float(getattr(self._wait_tls, "last_wait", 0.0) or 0.0)

    @property
    def rpm_peak(self) -> int:
        return int(self._rpm_peak)

    def _roll_daily_unlocked(self) -> None:
        today = _ist_date_str()
        if today != self._daily_date:
            self._daily_date = today
            self._daily_grants = 0

    def _note_grant_unlocked(self, now: float) -> None:
        self._roll_daily_unlocked()
        self._last_grant = now
        self._total_grants += 1
        self._daily_grants += 1
        self._grant_times.append(now)
        self._sec_times.append(now)
        cutoff = now - 60.0
        while self._grant_times and self._grant_times[0] < cutoff:
            self._grant_times.popleft()
        sec_cutoff = now - 1.0
        while self._sec_times and self._sec_times[0] < sec_cutoff:
            self._sec_times.popleft()
        if len(self._grant_times) > self._rpm_peak:
            self._rpm_peak = len(self._grant_times)

    def requests_last_minute(self) -> int:
        now = time.monotonic()
        cutoff = now - 60.0
        with self._sync:
            while self._grant_times and self._grant_times[0] < cutoff:
                self._grant_times.popleft()
            return len(self._grant_times)

    def stats(self) -> Dict[str, Any]:
        rpm = self.requests_last_minute()
        with self._sync:
            self._roll_daily_unlocked()
            daily_used = self._daily_grants
        return {
            "requests_last_minute": rpm,
            "limit": self.rpm_limit,
            "rps_limit": self.rps_limit,
            "daily_used": daily_used,
            "daily_limit": self.daily_limit,
            "daily_remaining": max(0, self.daily_limit - daily_used),
            "cooldown": self.in_cooldown,
            "cooldown_remaining": round(self.cooldown_remaining, 1),
            "429_count": self._trip_count,
            "limit_hits": self._limit_hits,
            "total_grants": self._total_grants,
            "min_interval": self.min_interval,
            "rpm_peak": self._rpm_peak,
        }

    def trip_limit(self, reason: str = "rate limit") -> None:
        """Call when Fyers returns 429 / request limit reached."""
        with self._sync:
            self._limit_hits += 1
            self._trip_count += 1
            extra = min(15.0 + (self._limit_hits * 5.0), 30.0)
            self._cooldown_until = time.monotonic() + extra
            hits = self._limit_hits
        logger.warning(
            f"[RateLimiter] {reason} – cooling down {extra:.0f}s "
            f"(hits={hits})"
        )

    def clear_soft(self) -> None:
        """Clear the hit counter after a successful call once cooldown has ended."""
        with self._sync:
            if time.monotonic() >= self._cooldown_until:
                self._limit_hits = 0

    def try_acquire_sync(self) -> Optional[float]:
        """Grant a Fyers token respecting both interval and rolling 60s quota.

        If remaining cooldown is brief (<= 8s), wait it out so harvest doesn't
        drop the rest of the universe unnecessarily.
        """
        waited = 0.0
        while True:
            wait = 0.0
            with self._sync:
                now = time.monotonic()
                if now < self._cooldown_until:
                    rem = self._cooldown_until - now
                    if rem <= 8.0:
                        wait = rem
                    else:
                        self._wait_tls.last_wait = waited
                        return None
                else:
                    self._roll_daily_unlocked()
                    if self._daily_grants >= self.daily_limit:
                        logger.error("[RateLimiter] Daily Fyers quota reached (%s/%s)", self._daily_grants, self.daily_limit)
                        self._wait_tls.last_wait = waited
                        return None

                    # Clean up rolling windows (1s and 60s)
                    cutoff = now - 60.0
                    while self._grant_times and self._grant_times[0] < cutoff:
                        self._grant_times.popleft()
                    sec_cutoff = now - 1.0
                    while self._sec_times and self._sec_times[0] < sec_cutoff:
                        self._sec_times.popleft()

                    # Enforce rolling 1-second burst cap
                    if len(self._sec_times) >= self.rps_limit:
                        oldest_s = self._sec_times[0]
                        wait = max(wait, (oldest_s + 1.0) - now + 0.02)

                    # Enforce rolling 60-second quota safety cap
                    safe_minute_cap = max(5, self.rpm_limit - 2)
                    if len(self._grant_times) >= safe_minute_cap:
                        oldest = self._grant_times[0]
                        wait = max(wait, (oldest + 60.0) - now + 0.05)

                    elapsed = now - self._last_grant
                    if elapsed < self.min_interval:
                        wait = max(wait, self.min_interval - elapsed)

                    if wait <= 0.001:
                        self._note_grant_unlocked(now)
                        self._wait_tls.last_wait = waited
                        return waited

            if wait > 0:
                time.sleep(wait)
                waited += wait

    def acquire_sync(self) -> float:
        """Block the calling thread until a Fyers token is available. Returns wait seconds."""
        res = self.try_acquire_sync()
        return res if res is not None else 0.0

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if now < self._cooldown_until:
                wait = self._cooldown_until - now
                logger.info(f"[RateLimiter] waiting {wait:.1f}s for cooldown")
                await asyncio.sleep(wait)
                now = time.monotonic()

            with self._sync:
                cutoff = now - 60.0
                while self._grant_times and self._grant_times[0] < cutoff:
                    self._grant_times.popleft()
                safe_minute_cap = max(5, self.rpm_limit - 2)
                wait = 0.0
                if len(self._grant_times) >= safe_minute_cap:
                    oldest = self._grant_times[0]
                    wait = max(wait, (oldest + 60.0) - now + 0.05)
                elapsed = now - self._last_grant
                if elapsed < self.min_interval:
                    wait = max(wait, self.min_interval - elapsed)

            if wait > 0:
                await asyncio.sleep(wait)

            with self._sync:
                self._note_grant_unlocked(time.monotonic())


_fyers_limiter: Optional[AsyncRateLimiter] = None


def get_fyers_limiter() -> AsyncRateLimiter:
    global _fyers_limiter
    if _fyers_limiter is None:
        try:
            from app.core.config import get_settings
            s = get_settings()
            plan = str(getattr(s, "fyers_plan", "standard") or "standard").lower()
            rpm = int(getattr(s, "fyers_rpm_limit", 45) or (450 if plan == "prime" else 45))
            rps = int(getattr(s, "fyers_rps_limit", 4) or (9 if plan == "prime" else 4))
            daily = int(getattr(s, "fyers_daily_limit", 4800) or (4_500_000 if plan == "prime" else 4800))
        except Exception:
            rpm, rps, daily = 45, 4, 4800
        min_int = round(60.0 / max(rpm, 1), 3) if rpm <= 60 else 0.15
        _fyers_limiter = AsyncRateLimiter(
            min_interval=min_int,
            rpm_limit=rpm,
            rps_limit=rps,
            daily_limit=daily,
            cooldown_on_limit=15.0,
        )
    return _fyers_limiter


def reset_fyers_limiter_for_tests() -> AsyncRateLimiter:
    """Replace the process singleton. Tests only."""
    global _fyers_limiter
    _fyers_limiter = AsyncRateLimiter(min_interval=1.25, rpm_limit=50, cooldown_on_limit=15.0)
    return _fyers_limiter


def is_rate_limit_error(exc_or_msg) -> bool:
    """True only for real Fyers quota / HTTP 429 — not JSON or retry noise."""
    if isinstance(exc_or_msg, dict):
        code = exc_or_msg.get("code")
        nested = exc_or_msg.get("Error") if isinstance(exc_or_msg.get("Error"), dict) else {}
        nested_code = nested.get("code") if nested else None
        if code == 429 or nested_code == 429 or str(code) == "429":
            return True
        text = " ".join(
            str(x)
            for x in (
                code,
                exc_or_msg.get("message"),
                exc_or_msg.get("error"),
                nested.get("message") if nested else None,
                nested.get("error") if nested else None,
            )
            if x is not None
        ).lower()
    else:
        text = str(exc_or_msg).lower()

    if not text:
        return False
    return (
        "429" in text
        or "request limit" in text
        or "rate limit" in text
        or "rate_limit" in text
        or "too many requests" in text
        or "quota exceeded" in text
    )
