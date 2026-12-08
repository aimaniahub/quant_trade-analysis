"""Tests for Fyers rate limiter, Redis freshness, and deep low-base rally detection."""

import unittest
from datetime import datetime
from unittest.mock import patch

from app.services.rate_limiter import AsyncRateLimiter
from app.services.market_cache import MarketCache
from app.services.chain_anomaly import analyze_chain, GRADE_QUIET


class TestDeepFlowAndLimits(unittest.TestCase):
    def test_rate_limiter_enforces_daily_and_rps(self):
        lim = AsyncRateLimiter(min_interval=0.01, rpm_limit=45, rps_limit=2, daily_limit=3)
        self.assertIsNotNone(lim.try_acquire_sync())
        self.assertIsNotNone(lim.try_acquire_sync())
        self.assertIsNotNone(lim.try_acquire_sync())
        # 4th call exceeds daily_limit=3
        self.assertIsNone(lim.try_acquire_sync())
        st = lim.stats()
        self.assertEqual(st["daily_used"], 3)
        self.assertEqual(st["daily_remaining"], 0)

    def test_market_cache_rejects_prior_session_when_open(self):
        mc = MarketCache()
        stale_envelope = {
            "_l2_ts": 1_000_000_000.0,
            "_l2_ttl": 90.0,
            "_l2_session": "2020-01-01",
            "data": {"success": True, "spot_price": 100.0},
        }
        with patch("app.services.redis_client.is_available", return_value=True), \
             patch("app.services.redis_client.get_json", return_value=stale_envelope):
            self.assertIsNone(mc.get("oc:test"))

    def test_low_base_gem_not_dropped_as_illiquid(self):
        # High-price stock (spot 4000, lot 175) with modest 2,400 total contracts
        # but strong notional turnover (> Rs 1.5Cr), multi-strike CE sweep, and negative GEX.
        chain = []
        for s in (3800, 3900, 4000, 4100, 4200, 4300):
            is_sweep = s in (4000, 4100)
            chain.append({
                "strike_price": s,
                "call": {
                    "ltp": 120.0 if s <= 4000 else 55.0,
                    "chg": 18.0 if is_sweep else 2.0,
                    "chg_pct": 18.0 if is_sweep else 2.0,
                    "oi": 800 if is_sweep else 500,
                    "oi_change": 350 if is_sweep else 20,
                    "oi_change_pct": 45.0 if is_sweep else 4.0,
                    "volume": 900 if is_sweep else 120,
                    "iv": 28.0,
                    "delta": 0.52 if s == 4000 else 0.35,
                    "gamma": 0.0012,
                },
                "put": {
                    "ltp": 60.0,
                    "chg": -8.0,
                    "chg_pct": -10.0,
                    "oi": 1800 if s == 3900 else 900,
                    "oi_change": 400 if s == 3900 else 50,
                    "oi_change_pct": 22.0 if s == 3900 else 5.0,
                    "volume": 100,
                    "iv": 22.0,
                    "delta": -0.45,
                    "gamma": 0.0015,
                },
            })
        report = analyze_chain({
            "symbol": "NSE:TCS-EQ",
            "spot": 4005.0,
            "chain": chain,
            "now": datetime(2026, 12, 8, 11, 0),
        })
        self.assertNotEqual(report["grade"], GRADE_QUIET)
        ra = report.get("rally_analysis") or {}
        self.assertTrue(ra.get("low_base_gem"))
        self.assertGreater(ra.get("notional_turnover_cr", 0), 1.5)
        self.assertGreater(ra.get("conviction_score", 0), 40)
        self.assertTrue(len(ra.get("drivers") or []) > 0)

    def test_predictive_verdict_strong_bullish_on_greeks_decay_imbalance_tech(self):
        from app.services.option_analytics import compute_predictive_verdict
        chain = [
            {
                "strike_price": 1000,
                "call": {
                    "ltp": 45.0,
                    "chg": 8.0,
                    "chg_pct": 18.0,
                    "oi": 1000,
                    "oi_change": 350,
                    "volume": 600,
                    "theta": -0.8,
                    "delta": 0.55,
                    "gamma": 0.004,
                },
                "put": {
                    "ltp": 25.0,
                    "chg": -4.0,
                    "chg_pct": -14.0,
                    "oi": 2500,
                    "oi_change": 900,
                    "volume": 400,
                    "theta": -0.7,
                    "delta": -0.45,
                    "gamma": 0.004,
                },
            }
        ]
        res = compute_predictive_verdict(
            chain=chain,
            spot=1005.0,
            rally_analysis={"net_delta_flow_cr": 4.2, "gex_regime": "SHORT_GAMMA_FUEL", "sweep_side": "BULLISH"},
            structure={"iv_skew": 2.5},
            session={"vwap_dev_pct": 0.6, "above_ema20": True, "or_break_state": "OR_BREAK_LONG"},
            futures={"futures_bias": "BULLISH"},
        )
        self.assertEqual(res["predictive_verdict"], "STRONG_BULLISH")
        self.assertEqual(res["verdict_label"], "Strong Bullish")
        pillars = res["predictive_pillars"]
        self.assertEqual(pillars["technicals"]["bias"], "BULLISH")
        self.assertEqual(pillars["greeks"]["bias"], "BULLISH")
        self.assertEqual(pillars["decay_moment"]["bias"], "BULLISH")
        self.assertEqual(pillars["imbalance"]["bias"], "BULLISH")

    def test_whalesbook_fallback_and_deterministic_ranker(self):
        from app.services.news_scraper import scrape_market_news, prefilter
        from app.services.ai_ranker import rank_articles
        with patch("app.services.news_scraper._live_fetch", return_value=[]):
            rows, src = scrape_market_news(force=True, limit=20)
        self.assertGreater(len(rows), 0)
        self.assertIn(src, ("jsonl_cache", "readme", "live", "cache"))
        kept = prefilter(rows)
        parsed, model = rank_articles(kept)
        self.assertIn("picks", parsed)
        self.assertTrue(len(model) > 0)


if __name__ == "__main__":
    unittest.main()
