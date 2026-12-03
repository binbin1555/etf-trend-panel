#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单元测试：冻结引擎一致性、方案 B 溢价拦截、原油 103% 估值、官方 API 主备热切换与自动回切。"""
import datetime
import math
from pathlib import Path
import random
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import market_data as md
import official_api as oapi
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
        self.assertFalse(res["within_cap"])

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
        r_blk = rp.evaluate_scheme_b(
            soy_cfg, is_rs=True, prev_is_rs=False,
            quote={"price": 2.258, "iopv": 2.1383, "premium_pct": 5.60}, oil_fair=None
        )
        self.assertEqual(r_blk["status"], "blocked_premium")
        self.assertFalse(r_blk["premium_ok"])
        self.assertEqual(r_blk["max_buy_limit"], 2.245)

        nikkei_cfg = next(c for c in rp.CORE_POLES if c["code"] == "513520")
        jp_quotes = {
            "sh513520": {"name": "日经ETF华夏", "price": 2.068, "iopv": 2.0052, "premium_pct": 3.13, "amount_yi": 2.34},
            "sz159866": {"name": "日经ETF工银", "price": 1.542, "iopv": 1.4993, "premium_pct": 2.85, "amount_yi": 2.55},
            "sh513880": {"name": "日经225ETF华安", "price": 1.935, "iopv": 1.8783, "premium_pct": 3.02, "amount_yi": 1.81},
            "sh513000": {"name": "日经225ETF易方达", "price": 2.087, "iopv": 2.0246, "premium_pct": 3.08, "amount_yi": 1.80},
            "sh513800": {"name": "日本东证指数ETF南方", "price": 1.796, "iopv": 1.7956, "premium_pct": 0.02, "amount_yi": 0.74},
        }
        jp_pool = rp.evaluate_japan_peer_pool(jp_quotes, prem_cap_pct=5.0)
        # 513800 is 2.83% cheaper than best Nikkei (159866 at +2.85% > +2.0%) -> recommends 513800
        self.assertEqual(jp_pool["recommended"]["code"], "513800")
        r_ok = rp.evaluate_scheme_b(
            nikkei_cfg, is_rs=True, prev_is_rs=False,
            quote=jp_quotes["sh513520"], oil_fair=None, peer_pool=jp_pool
        )
        self.assertEqual(r_ok["status"], "buy_new")
        self.assertTrue(r_ok["premium_ok"])
        self.assertEqual(r_ok["recommended_exec"]["code"], "513800")
        self.assertTrue(r_ok["recommended_exec"]["is_substitute"])

        # When pure Nikkei has low premium (+0.80%), keeps cheapest pure Nikkei (159866) instead of switching to TOPIX
        jp_quotes_low = dict(jp_quotes)
        jp_quotes_low["sz159866"] = {"name": "日经ETF工银", "price": 1.511, "iopv": 1.4990, "premium_pct": 0.80, "amount_yi": 2.55}
        jp_pool_low = rp.evaluate_japan_peer_pool(jp_quotes_low, prem_cap_pct=5.0)
        self.assertEqual(jp_pool_low["recommended"]["code"], "159866")

        # Oil pool: 501018 (+3.17%) & 160723 (+3.06%) exceed 3%, 161129 (+2.31%) passes -> recommends 161129
        oil_pool = rp.select_best_oil_peer([
            {"code": "501018", "name": "南方原油LOF", "price": 2.015, "fair_value": 1.953, "premium_pct": 3.17, "max_buy_limit": 2.011, "amount_yi": 3.17, "eligible": False, "prem_ok": False},
            {"code": "161129", "name": "原油LOF易方达", "price": 1.894, "fair_value": 1.851, "premium_pct": 2.31, "max_buy_limit": 1.906, "amount_yi": 1.35, "eligible": True, "prem_ok": True},
            {"code": "160723", "name": "嘉实原油LOF", "price": 2.284, "fair_value": 2.216, "premium_pct": 3.06, "max_buy_limit": 2.282, "amount_yi": 1.10, "eligible": False, "prem_ok": False},
        ])
        self.assertEqual(oil_pool["recommended"]["code"], "161129")
        oil_cfg = next(c for c in rp.CORE_POLES if c["code"] == "501018")
        r_oil = rp.evaluate_scheme_b(oil_cfg, is_rs=True, prev_is_rs=False, quote={"price": 2.015}, oil_fair=None, peer_pool=oil_pool)
        self.assertEqual(r_oil["status"], "buy_new")
        self.assertEqual(r_oil["recommended_exec"]["code"], "161129")
        self.assertEqual(r_oil["max_buy_limit"], 1.906)

        r_sell = rp.evaluate_scheme_b(
            soy_cfg, is_rs=False, prev_is_rs=True,
            quote={"price": 2.258, "iopv": 2.1383, "premium_pct": 8.50}, oil_fair=None
        )
        self.assertEqual(r_sell["status"], "sell_exit")
        self.assertEqual(r_sell["event"], "exit_right_side")

    def test_official_api_happy_stale_and_failback_lifecycle(self):
        codes = [c["code"] for c in rp.CORE_POLES]
        fake_ids = dict(oapi.KNOWN_SYMBOL_TM_IDS)

        def make_mock_api(etf_date: str, balance_val: float, drop_code: str = None, raise_err: Exception = None):
            def mock_get(url, key, params=None):
                if raise_err:
                    raise raise_err
                if "getApiDocIntro" in url:
                    return [
                        {"ApiName": "getUpdateStatus", "EndpointUrl": "https://mock/upd"},
                        {"ApiName": "searchTicker", "EndpointUrl": "https://mock/search"},
                        {"ApiName": "getTickerSnapshot", "EndpointUrl": "https://mock/snap"},
                        {"ApiName": "getAccountBalance", "EndpointUrl": "https://mock/bal"},
                    ]
                if url == "https://mock/upd":
                    return [
                        {"tmId": 303121, "asOfDate": etf_date},
                        {"tmId": 377042, "asOfDate": etf_date},
                    ]
                if url == "https://mock/search":
                    kw = params["keyword"]
                    if kw == drop_code:
                        return []
                    if kw == "QQQ":
                        return [{"tmId": fake_ids["QQQ"], "tickerSymbol": "QQQ.US", "asset": "美股ETF"}]
                    return [{"tmId": fake_ids[kw], "tickerSymbol": f"{kw}.SH", "asset": "国内ETF"}]
                if url == "https://mock/snap":
                    rows = []
                    for c, tid in fake_ids.items():
                        if c == drop_code:
                            continue
                        rows.append({
                            "tmId": int(tid),
                            "asOfDate": etf_date,
                            "dataSufficient": True,
                            "trendState": "UP" if c == "518880" else "NEUTRAL",
                            "isTrendRightSide": (c == "518880"),
                            "trendTemperatureCurr": "热" if c == "518880" else "平",
                            "trendStrengthGlobalCurr": 92.5 if c == "518880" else 42.0,
                        })
                    return rows
                if url == "https://mock/bal":
                    return {"availableBalance": balance_val}
                raise AssertionError(f"unexpected url: {url}")
            return mock_get

        # 1) Day 1: Official API healthy -> official drives all 6 poles + caches tm_ids
        fetcher_ok = lambda **kw: oapi.fetch_official_signals(
            api_get=make_mock_api("2026-12-03", 58.6), sleep_fn=lambda _: None, **kw
        )
        core_map, qqq_sig, eng1, tm_cache = rp.resolve_dual_engine_signals(
            trade_date="2026-12-03", core_codes=codes, state={}, api_key="DEMO_KEY", official_fetcher=fetcher_ok
        )
        self.assertEqual(eng1["active_engine"], "official")
        self.assertEqual(eng1["switched_from_prev"], "none")
        self.assertEqual(len(core_map), 6)
        self.assertTrue(core_map["518880"]["is_right_side"])
        self.assertEqual(eng1["balance"]["balance"], 58.6)
        self.assertFalse(eng1["balance"]["low_balance"])
        self.assertEqual(tm_cache["501018"], oapi.KNOWN_SYMBOL_TM_IDS["501018"])
        self.assertIsNotNone(qqq_sig)

        # 2) Day 2: Official API stops updating (stale date 2026-12-03 < 2026-12-04) -> auto failover to fallback!
        fetcher_stale = lambda **kw: oapi.fetch_official_signals(
            api_get=make_mock_api("2026-12-03", 58.6), sleep_fn=lambda _: None, **kw
        )
        state_day1 = {"last_active_engine": "official", "official_tm_ids": tm_cache, "last_official_balance": eng1["balance"]}
        core_map2, _, eng2, _ = rp.resolve_dual_engine_signals(
            trade_date="2026-12-04", core_codes=codes, state=state_day1, api_key="DEMO_KEY", official_fetcher=fetcher_stale
        )
        self.assertEqual(eng2["active_engine"], "fallback")
        self.assertEqual(eng2["switched_from_prev"], "failover_to_fallback")
        self.assertEqual(len(core_map2), 0)
        self.assertIn("停更", eng2["reason"])

        # 3) Day 3: Official API recovers on 2026-12-07 -> auto failback to official!
        fetcher_rec = lambda **kw: oapi.fetch_official_signals(
            api_get=make_mock_api("2026-12-07", 8.2), sleep_fn=lambda _: None, **kw
        )
        state_day2 = {"last_active_engine": "fallback", "official_tm_ids": tm_cache}
        core_map3, _, eng3, _ = rp.resolve_dual_engine_signals(
            trade_date="2026-12-07", core_codes=codes, state=state_day2, api_key="DEMO_KEY", official_fetcher=fetcher_rec
        )
        self.assertEqual(eng3["active_engine"], "official")
        self.assertEqual(eng3["switched_from_prev"], "recovered_to_official")
        self.assertTrue(eng3["balance"]["low_balance"])  # 8.2 < 10.0

        # 4) Partial official coverage (e.g. 501018 missing from official) -> official_partial
        fetcher_part = lambda **kw: oapi.fetch_official_signals(
            api_get=make_mock_api("2026-12-07", 30.0, drop_code="501018"), sleep_fn=lambda _: None, **kw
        )
        core_map4, _, eng4, _ = rp.resolve_dual_engine_signals(
            trade_date="2026-12-07", core_codes=codes, state={}, api_key="DEMO_KEY", official_fetcher=fetcher_part
        )
        self.assertEqual(eng4["active_engine"], "official_partial")
        self.assertEqual(eng4["official_count"], 5)
        self.assertEqual(eng4["missing_official_codes"], ["501018"])
        self.assertNotIn("501018", core_map4)

    def test_bark_priority_failover_recovery_and_premarket(self):
        base_latest = {
            "trade_date": "2026-12-04",
            "engine_status": {
                "active_engine": "fallback",
                "active_engine_label": "逆向备用引擎接管",
                "switched_from_prev": "failover_to_fallback",
                "reason": "官方停更",
                "balance": {"ok": True, "balance": 50.0, "low_balance": False},
            },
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
            "oil_peer_pool": {
                "recommended": {
                    "code": "161129", "name": "原油LOF易方达", "price": 1.894,
                    "official_nav": 1.9088, "official_nav_date": "2026-12-02",
                    "fair_value": 1.851, "premium_pct": 2.31, "max_buy_limit": 1.906,
                    "fair_detail": {"crude_chg_pct": -3.0, "fx_chg_pct": -0.05},
                }
            },
            "nasdaq_sentinel": {"awakened": False},
        }
        # Failover upgrades even an idle day to timeSensitive alert
        t, b, lvl = rp.compose_evening_bark(base_latest)
        self.assertEqual(lvl, "timeSensitive")
        self.assertIn("逆向热备", t)
        self.assertIn("自动切至逆向备用引擎", b)
        self.assertIn("161129", b)
        self.assertIsNone(rp.compose_premarket_bark(base_latest))

        # Recovery + low balance (<10)
        base_latest["engine_status"].update({
            "active_engine": "official",
            "active_engine_label": "趋势动物官方 API",
            "switched_from_prev": "recovered_to_official",
            "balance": {"ok": True, "balance": 6.5, "low_balance": True, "threshold": 10.0},
        })
        t2, b2, lvl2 = rp.compose_evening_bark(base_latest)
        self.assertEqual(lvl2, "timeSensitive")
        self.assertIn("恢复", t2)
        self.assertIn("余额预警", b2)

        # Premarket active when 501018 is right-side -> recommends 161129 with limit 1.906
        base_latest["poles"][0]["is_right_side"] = True
        pm = rp.compose_premarket_bark(base_latest)
        self.assertIsNotNone(pm)
        self.assertIn("161129", pm[0])
        self.assertIn("1.906", pm[0])

    def test_parity_with_frozen_trendtrader_engine(self):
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
