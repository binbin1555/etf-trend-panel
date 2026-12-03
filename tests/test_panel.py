#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单元测试与冻结趋势引擎逐日一致性验证。"""
import datetime
import math
from pathlib import Path
import random
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import market_data as md
import run_panel as rp
import trend_math as tm


class TestPanelCore(unittest.TestCase):
    def test_floor_price_3dp(self):
        self.assertEqual(md.floor_price_3dp(2.0109), 2.01)
        self.assertEqual(md.floor_price_3dp(1.95199 * 1.03), 2.01)
        self.assertEqual(md.floor_price_3dp(2.1383 * 1.05), 2.245)

    def test_oil_fair_value_basket_and_fallback(self):
        nav_hist = [{"date": "2026-12-02", "nav": 2.0140}]
        uso_bars = [
            {"date": "2026-12-01", "close": 143.55},
            {"date": "2026-12-02", "close": 145.46},
            {"date": "2026-12-03", "close": 141.00},
        ]
        bno_bars = [
            {"date": "2026-12-01", "close": 61.96},
            {"date": "2026-12-02", "close": 62.64},
            {"date": "2026-12-03", "close": 60.90},
        ]
        fx = {"2026-12-01": 6.6640, "2026-12-02": 6.6633, "2026-12-03": 6.6596}

        res = md.compute_oil_fair_value(
            market_price=2.015,
            nav_history=nav_hist,
            uso_bars=uso_bars,
            uso_latest=141.00,
            bno_bars=bno_bars,
            bno_latest=60.90,
            fx_series=fx,
            fx_spot=6.6596,
            premium_cap=0.03,
        )
        expected_crude = 0.5 * (141.00 / 145.46) + 0.5 * (60.90 / 62.64)
        expected_fv = 2.0140 * expected_crude * (6.6596 / 6.6633)
        self.assertAlmostEqual(res["fair_value"], round(expected_fv, 4), places=4)
        self.assertEqual(res["max_buy_limit"], md.floor_price_3dp(expected_fv * 1.03))
        self.assertFalse(res["within_cap"])  # 2.015 > 2.011

        # Fallback when BNO unavailable
        res2 = md.compute_oil_fair_value(
            market_price=1.990,
            nav_history=nav_hist,
            uso_bars=uso_bars,
            uso_latest=141.00,
            bno_bars=None,
            bno_latest=None,
            fx_series=fx,
            fx_spot=6.6596,
            premium_cap=0.03,
        )
        self.assertEqual(res2["basket_desc"], "100% USO(美油)")
        self.assertTrue(res2["within_cap"])

    def test_scheme_b_premium_rules(self):
        soy_cfg = next(c for c in rp.CORE_POLES if c["code"] == "159985")
        # 5.60% > 5.0% -> blocked
        r_blk = rp.evaluate_scheme_b(
            soy_cfg, is_rs=True, prev_is_rs=False,
            quote={"price": 2.258, "iopv": 2.1383, "premium_pct": 5.60}, oil_fair=None
        )
        self.assertEqual(r_blk["status"], "blocked_premium")
        self.assertFalse(r_blk["premium_ok"])
        self.assertEqual(r_blk["max_buy_limit"], 2.245)

        # 3.13% <= 5.0% -> buy_new
        nikkei_cfg = next(c for c in rp.CORE_POLES if c["code"] == "513520")
        r_ok = rp.evaluate_scheme_b(
            nikkei_cfg, is_rs=True, prev_is_rs=False,
            quote={"price": 2.068, "iopv": 2.0052, "premium_pct": 3.13}, oil_fair=None
        )
        self.assertEqual(r_ok["status"], "buy_new")
        self.assertTrue(r_ok["premium_ok"])
        self.assertEqual(r_ok["max_buy_limit"], 2.105)

        # Exit right-side is NEVER blocked by high premium
        r_sell = rp.evaluate_scheme_b(
            soy_cfg, is_rs=False, prev_is_rs=True,
            quote={"price": 2.258, "iopv": 2.1383, "premium_pct": 8.50}, oil_fair=None
        )
        self.assertEqual(r_sell["status"], "sell_exit")
        self.assertEqual(r_sell["event"], "exit_right_side")

    def test_bark_priority_and_premarket_silence(self):
        fake_latest = {
            "trade_date": "2026-12-03",
            "poles": [
                {
                    "code": "501018", "name": "南方原油LOF", "is_right_side": False, "temp": "平",
                    "scheme_b": {"event": "stay_flat", "status": "flat", "effective_premium_pct": 3.23, "max_buy_limit": 2.010},
                }
            ],
            "oil_fair_value": {
                "official_nav_date": "2026-12-02", "official_nav": 2.014,
                "crude_chg_pct": -3.0, "fx_chg_pct": -0.05,
                "fair_value": 1.952, "max_buy_limit": 2.010, "market_price": 2.015,
                "fair_premium_pct": 3.23, "within_cap": False,
            },
            "nasdaq_sentinel": {"awakened": False},
        }
        t, b, lvl = rp.compose_evening_bark(fake_latest)
        self.assertEqual(lvl, "passive")
        self.assertIn("无调仓", t)
        self.assertIsNone(rp.compose_premarket_bark(fake_latest))

        # Flip 501018 to enter_right_side -> urgent evening + active premarket alert
        fake_latest["poles"][0]["is_right_side"] = True
        fake_latest["poles"][0]["scheme_b"]["event"] = "enter_right_side"
        fake_latest["poles"][0]["scheme_b"]["status"] = "buy_new"
        t2, _, lvl2 = rp.compose_evening_bark(fake_latest)
        self.assertEqual(lvl2, "timeSensitive")
        self.assertIn("变动", t2)
        pm = rp.compose_premarket_bark(fake_latest)
        self.assertIsNotNone(pm)
        self.assertIn("2.010", pm[0])

    def test_parity_with_frozen_trendtrader_engine(self):
        """若本机存在原版 trendtrader-system 引擎，逐日比对 100% 一致。"""
        orig_scripts = Path(r"F:\投资\趋势动物\repos\trendtrader-system\scripts")
        if not (orig_scripts / "engines" / "active_fallback_engine.py").exists():
            self.skipTest("原版 trendtrader-system 不在当前环境中")
        sys.path.insert(0, str(orig_scripts))
        from engines import active_fallback_engine as afe

        rng = random.Random(20261203)
        px = 1.500
        closes, dates = [], []
        d0 = datetime.date(2025, 1, 2)
        for i in range(260):
            px = max(0.3, px * math.exp(rng.gauss(0.0005, 0.018)))
            closes.append(round(px, 3))
            dates.append((d0 + datetime.timedelta(days=i)).isoformat())

        ours = tm.compute_trend_series_stdlib(closes, dates=dates)
        ref = afe.compute_trend_series_stdlib(closes, dates=dates)
        for key in ("state", "is_right_side", "first_day_right_side", "first_day_right_side_end", "phases", "temperatures"):
            self.assertEqual(ours[key], ref[key], f"字段 {key} 与冻结引擎不一致")
        for a, b in zip(ours["scores"], ref["scores"]):
            if a is None or b is None:
                self.assertEqual(a, b)
            else:
                self.assertAlmostEqual(a, b, places=10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
