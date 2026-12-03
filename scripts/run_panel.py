#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
第一层 · 六极右侧趋势自动巡检 + 方案 B 溢价核验 + 日经/原油平替自动择优推荐 + Bark 推送
=====================================================================================
双引擎热切换架构：
  - 主引擎：趋势动物官方 API（TRENDTRADER_API_KEY），每次盘后巡检优先请求官方接口
  - 备用引擎：本地纯标准库逆向引擎（trend_math.py），在官方 API 报错、欠费、超时、停更滞后或未配置密钥时自动无缝接管
  - 自动回切：后续任意交易日官方 API 恢复更新后自动切回官方信号源，并推送恢复通知

平替自动推荐规则（信号永远锁死主标，仅在开新仓时自动择优推荐具体下单代码，持有期间不换马）：
  - 日经平替池（主标 513520）：513520 / 159866 / 513880 / 513000（纯日经225四兄弟）+ 513800（日本东证指数低溢价逃生舱）
  - 原油平替池（主标 501018）：501018 / 161129 / 160723（同质纯原油 FOF-LOF 三兄弟，逐只按最新官方净值实算 103% 公允限价）
"""
import argparse
import datetime
import json
import os
from pathlib import Path
import sys
import time
from typing import Callable, Dict, List, Optional, Tuple
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import market_data as md
import official_api as oapi
import trend_math as tm

BJT = datetime.timezone(datetime.timedelta(hours=8))
DATA_DIR = ROOT / "data"
CAL_DIR = ROOT / "calendar"
LATEST_PATH = DATA_DIR / "latest.json"
STATE_PATH = DATA_DIR / "state.json"
HISTORY_PATH = DATA_DIR / "history.json"

DEFAULT_DASHBOARD_URL = os.environ.get(
    "DASHBOARD_URL", "https://binbin1555.github.io/etf-trend-panel/"
)
MAX_SLOTS = 5
HISTORY_KEEP_ITEMS = 120
SPARKLINE_BARS = 90
MIN_PEER_AMOUNT_YI = 0.30
TOPIX_SWITCH_ADVANTAGE_PCT = 1.50
TOPIX_SWITCH_NK_PREM_FLOOR_PCT = 2.00

CORE_POLES = [
    {
        "symbol": "sz159915",
        "code": "159915",
        "name": "创业板ETF",
        "full_name": "易方达创业板ETF",
        "role": "A股高弹性成长宽基",
        "budget_pct": 20.0,
        "prem_rule": "domestic",
        "prem_cap_pct": None,
        "t0": False,
        "order_hint": "本土宽基，09:31–10:00 对价限价单",
    },
    {
        "symbol": "sz159920",
        "code": "159920",
        "name": "恒生ETF",
        "full_name": "华夏恒生ETF",
        "role": "港股核心宽基",
        "budget_pct": 20.0,
        "prem_rule": "iopv",
        "prem_cap_pct": 5.0,
        "t0": True,
        "order_hint": "核对盘口折溢价 ≤ +5.0%，限价 ≤ 实时净值×1.05",
    },
    {
        "symbol": "sh513520",
        "code": "513520",
        "name": "日经ETF",
        "full_name": "华夏野村日经225ETF",
        "role": "日本工业与半导体宽基",
        "budget_pct": 20.0,
        "prem_rule": "japan_pool",
        "prem_cap_pct": 5.0,
        "t0": True,
        "order_hint": "信号看513520，下单按系统推荐低溢价日股ETF执行，持有不换马",
    },
    {
        "symbol": "sh518880",
        "code": "518880",
        "name": "黄金ETF",
        "full_name": "华安黄金ETF",
        "role": "实物贵金属 / 货币对冲",
        "budget_pct": 20.0,
        "prem_rule": "domestic",
        "prem_cap_pct": None,
        "t0": True,
        "order_hint": "境内实物黄金，09:31–10:00 对价限价单",
    },
    {
        "symbol": "sz159985",
        "code": "159985",
        "name": "豆粕ETF",
        "full_name": "华夏饲料豆粕期货ETF",
        "role": "农产品期货 / 供给通胀",
        "budget_pct": 20.0,
        "prem_rule": "iopv",
        "prem_cap_pct": 5.0,
        "t0": True,
        "order_hint": "全市场唯一豆粕ETF，严守折溢价 ≤ +5.0% 才开新仓",
    },
    {
        "symbol": "sh501018",
        "code": "501018",
        "name": "南方原油LOF",
        "full_name": "南方原油(QDII-FOF-LOF)",
        "role": "全球原油 / 地缘通胀",
        "budget_pct": 15.0,
        "prem_rule": "oil_pool",
        "prem_cap_pct": 3.0,
        "t0": True,
        "order_hint": "信号看501018，下单按原油三兄弟推荐代码+103%限价拆2~3笔挂单",
    },
]

JAPAN_PEER_POOL = [
    {"symbol": "sh513520", "code": "513520", "name": "日经ETF华夏", "tier": "primary_index"},
    {"symbol": "sz159866", "code": "159866", "name": "日经ETF工银", "tier": "primary_index"},
    {"symbol": "sh513880", "code": "513880", "name": "日经225ETF华安", "tier": "primary_index"},
    {"symbol": "sh513000", "code": "513000", "name": "日经225ETF易方达", "tier": "primary_index"},
    {"symbol": "sh513800", "code": "513800", "name": "日本东证指数ETF南方", "tier": "topix_escape"},
]

OIL_PEER_POOL = [
    {"symbol": "sh501018", "code": "501018", "name": "南方原油LOF"},
    {"symbol": "sz161129", "code": "161129", "name": "原油LOF易方达"},
    {"symbol": "sz160723", "code": "160723", "name": "嘉实原油LOF"},
]

SUPPORT_CODES = {
    "cash_pool": "sh511580",
    "dividend": "sh515180",
}

NDX_SENTINEL_CODES = [
    ("sh513100", "513100", "纳指ETF国泰"),
    ("sz159941", "159941", "纳指ETF广发"),
    ("sh513300", "513300", "纳斯达克ETF华夏"),
    ("sh513110", "513110", "纳指ETF华泰柏瑞"),
    ("sz159501", "159501", "纳指ETF嘉实"),
    ("sz159632", "159632", "纳斯达克ETF华安"),
    ("sz159659", "159659", "纳斯达克100ETF招商"),
    ("sh513870", "513870", "纳指ETF富国"),
    ("sz159660", "159660", "纳指ETF汇添富"),
    ("sh513390", "513390", "纳指100ETF博时"),
    ("sz159513", "159513", "纳斯达克100ETF大成"),
    ("sz159696", "159696", "纳指ETF易方达"),
]
NDX_PREM_CAP_PCT = 3.0


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def is_calendar_trading_day(day_str: str) -> Optional[bool]:
    year = day_str[:4]
    cal_file = CAL_DIR / f"{year}.json"
    if not cal_file.exists():
        return None
    obj = load_json(cal_file, {})
    days = obj.get("tradingDays")
    if not isinstance(days, list) or not days:
        return None
    return day_str in set(days)


def send_bark(
    bark_url: str,
    title: str,
    body: str,
    jump_url: str = DEFAULT_DASHBOARD_URL,
    group: str = "六极右侧趋势",
    level: str = "timeSensitive",
) -> Tuple[bool, str]:
    if not bark_url:
        return False, "BARK_URL 未配置，跳过推送"
    base = bark_url.strip().rstrip("/")
    if not base.startswith("http://") and not base.startswith("https://"):
        base = f"https://api.day.app/{base}"
    payload = {
        "title": title,
        "body": body,
        "url": jump_url,
        "group": group,
        "level": level,
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_err = ""
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(base, data=raw, method="POST")
            req.add_header("Content-Type", "application/json; charset=utf-8")
            with urllib.request.urlopen(req, timeout=15) as resp:
                return True, f"HTTP {resp.status} (attempt {attempt})"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt < 3:
                time.sleep(1.5 * attempt)
    return False, f"连续3次失败: {last_err}"


def evaluate_japan_peer_pool(
    quotes: Dict[str, Dict[str, object]],
    prem_cap_pct: float = 5.0,
    min_amount_yi: float = MIN_PEER_AMOUNT_YI,
) -> Dict[str, object]:
    """
    自动评估日经平替池（4只纯日经225 + 1只东证513800），直接输出唯一推荐下单标的：
      1. 过滤掉成交额 < min_amount_yi 或无 IOPV 或折溢价 > prem_cap_pct 的标的；
      2. 若 4 只纯日经全超标、东证 513800 达标 -> 推荐 513800（低溢价逃生舱）；
      3. 若纯日经最低溢价 > +2.0%，且东证 513800 达标并比最低纯日经便宜 ≥ 1.5% -> 推荐 513800（省下显著冤枉溢价）；
      4. 否则推荐纯日经四兄弟中折溢价最低的那一只；
      5. 若全池均超标 -> recommended=None（方案 B 拦截）。
    """
    items: List[Dict[str, object]] = []
    for cfg in JAPAN_PEER_POOL:
        q = quotes.get(cfg["symbol"]) or {}
        px = q.get("price")
        iopv = q.get("iopv")
        prem = q.get("premium_pct")
        amt = q.get("amount_yi")
        lim = md.floor_price_3dp(float(iopv) * (1.0 + prem_cap_pct / 100.0)) if (iopv and iopv > 0) else None
        liq_ok = (amt is not None) and (float(amt) >= min_amount_yi)
        prem_ok = (prem is not None) and (float(prem) <= prem_cap_pct + 1e-9) and (iopv is not None and iopv > 0)
        eligible = bool(liq_ok and prem_ok and px and px > 0)
        items.append({
            "symbol": cfg["symbol"],
            "code": cfg["code"],
            "name": q.get("name") or cfg["name"],
            "tier": cfg["tier"],
            "price": round(float(px), 3) if px else None,
            "iopv": round(float(iopv), 4) if iopv else None,
            "premium_pct": round(float(prem), 2) if prem is not None else None,
            "max_buy_limit": lim,
            "amount_yi": round(float(amt), 2) if amt is not None else None,
            "liq_ok": liq_ok,
            "prem_ok": prem_ok,
            "eligible": eligible,
            "recommended": False,
        })

    nk_elig = sorted(
        [x for x in items if x["tier"] == "primary_index" and x["eligible"]],
        key=lambda x: (float(x["premium_pct"]), -(float(x["amount_yi"] or 0.0))),
    )
    topix_elig = [x for x in items if x["tier"] == "topix_escape" and x["eligible"]]
    best_nk = nk_elig[0] if nk_elig else None
    best_topix = topix_elig[0] if topix_elig else None

    winner = None
    reason = ""
    if best_nk and best_topix:
        diff = float(best_nk["premium_pct"]) - float(best_topix["premium_pct"])
        if float(best_nk["premium_pct"]) > TOPIX_SWITCH_NK_PREM_FLOOR_PCT and diff >= TOPIX_SWITCH_ADVANTAGE_PCT:
            winner = best_topix
            reason = (
                f"推荐买 {winner['code']}({winner['name']})：折溢价 {winner['premium_pct']:+.2f}%，"
                f"比最低纯日经 {best_nk['code']}({best_nk['premium_pct']:+.2f}%) 便宜 {diff:.2f}%"
            )
        else:
            winner = best_nk
            reason = f"推荐买 {winner['code']}({winner['name']})：同指数日经225中折溢价最低({winner['premium_pct']:+.2f}%)"
    elif best_nk:
        winner = best_nk
        reason = f"推荐买 {winner['code']}({winner['name']})：同指数日经225中折溢价最低({winner['premium_pct']:+.2f}%)"
    elif best_topix:
        winner = best_topix
        reason = f"4只纯日经均超+5%红线，自动启用低溢价平替 {winner['code']}({winner['name']} {winner['premium_pct']:+.2f}%)"
    else:
        reason = "日经平替池 5 只全部超 +5.0% 溢价红线或流动性不足，方案 B 拦截新开仓"

    if winner:
        winner["recommended"] = True

    items.sort(key=lambda x: (0 if x["recommended"] else 1, float(x["premium_pct"]) if x["premium_pct"] is not None else 999.0))
    return {
        "pool_name": "日经平替池 (4日经+1东证)",
        "recommended": winner,
        "reason": reason,
        "peers": items,
    }


def fetch_oil_pool_bundle(
    quotes: Dict[str, Dict[str, object]],
    fallback_prices: Optional[Dict[str, float]] = None,
    premium_cap: float = 0.03,
    min_amount_yi: float = MIN_PEER_AMOUNT_YI,
) -> Tuple[Optional[Dict[str, object]], Optional[Dict[str, object]], List[Dict[str, object]]]:
    """
    统一抓取隔夜 USO / BNO / USD/CNY 及原油三兄弟 (501018 / 161129 / 160723) 各自最新官方净值，
    逐只独立算出公允估值与 103% 最高限价，并自动标注唯一推荐买入代码！
    返回 (primary_501018_fair, oil_pool_result, health_checks)
    """
    checks: List[Dict[str, object]] = []
    try:
        uso_bars, uso_latest, uso_src = md.fetch_us_etf_daily("USO", count=20)
        checks.append({
            "name": "隔夜美油 USO",
            "ok": True,
            "detail": f"{uso_bars[-1]['date']} = {uso_latest:.2f} ({uso_src})",
        })
    except Exception as exc:
        checks.append({"name": "隔夜美油 USO", "ok": False, "detail": str(exc)})
        return None, None, checks

    bno_bars, bno_latest = None, None
    try:
        bno_bars, bno_latest, bno_src = md.fetch_us_etf_daily("BNO", count=20)
        checks.append({
            "name": "隔夜布油 BNO",
            "ok": True,
            "detail": f"{bno_bars[-1]['date']} = {bno_latest:.2f} ({bno_src})",
        })
    except Exception as exc:
        checks.append({"name": "隔夜布油 BNO", "ok": False, "detail": f"降级为100% USO ({exc})"})

    try:
        fx_series, fx_spot, fx_src = md.fetch_usdcny_daily(days=25)
        checks.append({
            "name": "美元兑人民币 USD/CNY",
            "ok": True,
            "detail": f"{fx_spot:.4f} ({fx_src})",
        })
    except Exception as exc:
        checks.append({"name": "美元兑人民币 USD/CNY", "ok": False, "detail": str(exc)})
        return None, None, checks

    peers: List[Dict[str, object]] = []
    nav_ok_cnt = 0
    primary_fair: Optional[Dict[str, object]] = None

    for cfg in OIL_PEER_POOL:
        sym = cfg["symbol"]
        code = cfg["code"]
        q = quotes.get(sym) or {}
        mkt_px = q.get("price") or (fallback_prices or {}).get(code)
        amt = q.get("amount_yi")
        try:
            nav_hist, nav_src = md.fetch_official_nav_history(code, size=5)
            nav_ok_cnt += 1
            fair = md.compute_oil_fair_value(
                market_price=float(mkt_px),
                nav_history=nav_hist,
                uso_bars=uso_bars,
                uso_latest=float(uso_latest),
                bno_bars=bno_bars,
                bno_latest=float(bno_latest) if bno_latest else None,
                fx_series=fx_series,
                fx_spot=float(fx_spot),
                premium_cap=premium_cap,
            )
            if code == "501018":
                primary_fair = fair
            liq_ok = (amt is None) or (float(amt) >= min_amount_yi)
            eligible = bool(fair["within_cap"] and liq_ok)
            peers.append({
                "symbol": sym,
                "code": code,
                "name": q.get("name") or cfg["name"],
                "price": fair["market_price"],
                "official_nav": fair["official_nav"],
                "official_nav_date": fair["official_nav_date"],
                "nav_source": nav_src,
                "fair_value": fair["fair_value"],
                "premium_pct": fair["fair_premium_pct"],
                "max_buy_limit": fair["max_buy_limit"],
                "amount_yi": round(float(amt), 2) if amt is not None else None,
                "liq_ok": liq_ok,
                "prem_ok": bool(fair["within_cap"]),
                "eligible": eligible,
                "recommended": False,
                "fair_detail": fair,
            })
        except Exception as exc:
            peers.append({
                "symbol": sym,
                "code": code,
                "name": q.get("name") or cfg["name"],
                "price": round(float(mkt_px), 3) if mkt_px else None,
                "official_nav": None,
                "official_nav_date": None,
                "fair_value": None,
                "premium_pct": None,
                "max_buy_limit": None,
                "amount_yi": round(float(amt), 2) if amt is not None else None,
                "liq_ok": False,
                "prem_ok": False,
                "eligible": False,
                "recommended": False,
                "error": str(exc),
            })

    checks.insert(0, {
        "name": "原油三兄弟官方净值与估值",
        "ok": nav_ok_cnt >= 2 and primary_fair is not None,
        "detail": f"{nav_ok_cnt}/3 只成功（501018/161129/160723 净值日 {primary_fair['official_nav_date'] if primary_fair else '--'}）",
    })

    oil_pool = select_best_oil_peer(peers)
    return primary_fair, oil_pool, checks


def select_best_oil_peer(peers: List[Dict[str, object]]) -> Dict[str, object]:
    """在原油三兄弟中自动选出真实估溢价 ≤ +3.0% 且最低的那一只作为唯一推荐。"""
    for x in peers:
        x["recommended"] = False
    elig = sorted(
        [x for x in peers if x.get("eligible") and x.get("premium_pct") is not None],
        key=lambda x: (float(x["premium_pct"]), -(float(x.get("amount_yi") or 0.0))),
    )
    winner = elig[0] if elig else None
    if winner:
        winner["recommended"] = True
        p501 = next((x for x in peers if x["code"] == "501018"), None)
        extra = ""
        if winner["code"] != "501018" and p501 and p501.get("premium_pct") is not None:
            diff = float(p501["premium_pct"]) - float(winner["premium_pct"])
            extra = f"，比 501018({p501['premium_pct']:+.2f}%) 便宜 {diff:.2f}%"
        reason = (
            f"推荐买 {winner['code']}({winner['name']})：真实估溢价 {winner['premium_pct']:+.2f}% ≤ +3.0%，"
            f"最高限价 ≤ {winner['max_buy_limit']:.3f}{extra}"
        )
    else:
        reason = "原油三兄弟 (501018 / 161129 / 160723) 真实估溢价全部超 +3.0%，方案 B 拦截新开仓"

    ordered = sorted(
        peers,
        key=lambda x: (0 if x["recommended"] else 1, float(x["premium_pct"]) if x.get("premium_pct") is not None else 999.0),
    )
    return {
        "pool_name": "原油 LOF 三兄弟 (501018/161129/160723)",
        "recommended": winner,
        "reason": reason,
        "peers": ordered,
    }


def evaluate_scheme_b(
    pole_cfg: Dict[str, object],
    is_rs: bool,
    prev_is_rs: bool,
    quote: Dict[str, object],
    oil_fair: Optional[Dict[str, object]],
    peer_pool: Optional[Dict[str, object]] = None,
) -> Dict[str, object]:
    """按方案 B 分级溢价规则 + 平替自动推荐，直接输出当日唯一推荐下单标的与限价。"""
    rule = pole_cfg["prem_rule"]
    cap = pole_cfg["prem_cap_pct"]

    prem_pct: Optional[float] = None
    ref_nav: Optional[float] = None
    ref_nav_label = "实时净值"
    max_buy_limit: Optional[float] = None
    prem_ok = True
    prem_note = "本土低溢价品种，正常盘口挂单"
    rec_exec: Optional[Dict[str, object]] = {
        "code": pole_cfg["code"],
        "name": pole_cfg["name"],
        "price": quote.get("price"),
        "premium_pct": quote.get("premium_pct"),
        "max_buy_limit": None,
        "is_substitute": False,
        "reason": "直接交易主标",
    }

    if rule == "iopv":
        iopv = quote.get("iopv")
        prem_pct = quote.get("premium_pct")
        ref_nav = iopv
        ref_nav_label = "实时净值(IOPV)"
        if iopv and iopv > 0:
            max_buy_limit = md.floor_price_3dp(float(iopv) * (1.0 + float(cap) / 100.0))
        if prem_pct is None:
            prem_ok = False
            prem_note = "未取到实时净值，下单前请人工核对券商盘口折溢价率"
        elif float(prem_pct) > float(cap) + 1e-9:
            prem_ok = False
            prem_note = f"当前溢价 {prem_pct:+.2f}% > +{cap:.1f}% 红线，方案 B 拦截新开仓（已持仓不受影响）"
        else:
            prem_ok = True
            prem_note = f"当前折溢价 {prem_pct:+.2f}% ≤ +{cap:.1f}%，放行（最高限价 {max_buy_limit:.3f}）"
        rec_exec["max_buy_limit"] = max_buy_limit
        rec_exec["premium_pct"] = prem_pct
    elif rule == "japan_pool":
        ref_nav_label = "推荐标实时净值"
        winner = (peer_pool or {}).get("recommended")
        if winner:
            prem_ok = True
            prem_pct = winner["premium_pct"]
            ref_nav = winner["iopv"]
            max_buy_limit = winner["max_buy_limit"]
            prem_note = str(peer_pool["reason"])
            rec_exec = {
                "code": winner["code"],
                "name": winner["name"],
                "price": winner["price"],
                "premium_pct": winner["premium_pct"],
                "max_buy_limit": winner["max_buy_limit"],
                "is_substitute": winner["code"] != pole_cfg["code"],
                "reason": str(peer_pool["reason"]),
            }
        else:
            prem_ok = False
            prem_pct = quote.get("premium_pct")
            ref_nav = quote.get("iopv")
            max_buy_limit = md.floor_price_3dp(float(ref_nav) * 1.05) if (ref_nav and ref_nav > 0) else None
            prem_note = str((peer_pool or {}).get("reason") or "日经平替池全部超 +5.0% 红线，禁开新仓")
            rec_exec = None
    elif rule in ("oil_fair", "oil_pool"):
        ref_nav_label = "推荐标公允估值"
        winner = (peer_pool or {}).get("recommended")
        if winner:
            prem_ok = True
            prem_pct = winner["premium_pct"]
            ref_nav = winner["fair_value"]
            max_buy_limit = winner["max_buy_limit"]
            prem_note = str(peer_pool["reason"])
            rec_exec = {
                "code": winner["code"],
                "name": winner["name"],
                "price": winner["price"],
                "premium_pct": winner["premium_pct"],
                "max_buy_limit": winner["max_buy_limit"],
                "is_substitute": winner["code"] != pole_cfg["code"],
                "reason": str(peer_pool["reason"]),
            }
        elif oil_fair and not peer_pool:
            prem_pct = oil_fair.get("fair_premium_pct")
            ref_nav = oil_fair.get("fair_value")
            max_buy_limit = oil_fair.get("max_buy_limit")
            prem_ok = bool(oil_fair.get("within_cap"))
            prem_note = (
                f"相对公允估值 {prem_pct:+.2f}% ≤ +3.0%，放行（限价 {max_buy_limit:.3f}）"
                if prem_ok
                else f"相对公允估值 {prem_pct:+.2f}% > +3.0% 红线，严禁追高"
            )
            rec_exec["max_buy_limit"] = max_buy_limit
            rec_exec["premium_pct"] = prem_pct
        else:
            prem_ok = False
            if oil_fair:
                prem_pct = oil_fair.get("fair_premium_pct")
                ref_nav = oil_fair.get("fair_value")
                max_buy_limit = oil_fair.get("max_buy_limit")
            prem_note = str((peer_pool or {}).get("reason") or "原油三兄弟估溢价全部超 +3.0% 红线，禁开新仓")
            rec_exec = None
    else:
        prem_pct = quote.get("premium_pct")
        ref_nav = quote.get("iopv") or quote.get("official_nav")

    if is_rs and not prev_is_rs:
        event = "enter_right_side"
    elif (not is_rs) and prev_is_rs:
        event = "exit_right_side"
    elif is_rs:
        event = "stay_right_side"
    else:
        event = "stay_flat"

    if event == "exit_right_side":
        status = "sell_exit"
        status_label = "破右侧 · 次日早盘清仓"
    elif not is_rs:
        status = "flat"
        status_label = "非右侧 · 空仓观望"
    elif not prem_ok:
        status = "blocked_premium"
        status_label = "右侧但全池溢价超标 · 禁开新仓"
    elif event == "enter_right_side":
        status = "buy_new"
        status_label = f"新入右侧 · 推荐买 {rec_exec['code']}" if rec_exec else "新入右侧 · 次日早盘可买"
    else:
        status = "hold_right_side"
        status_label = f"右侧运行中 · 推荐买 {rec_exec['code']}" if (rec_exec and rec_exec.get("is_substitute")) else "右侧运行中 · 持有/可建仓"

    return {
        "event": event,
        "status": status,
        "status_label": status_label,
        "effective_premium_pct": round(float(prem_pct), 2) if prem_pct is not None else None,
        "ref_nav": round(float(ref_nav), 4) if ref_nav is not None else None,
        "ref_nav_label": ref_nav_label,
        "max_buy_limit": max_buy_limit,
        "premium_ok": prem_ok,
        "premium_note": prem_note,
        "recommended_exec": rec_exec,
    }


def resolve_dual_engine_signals(
    trade_date: str,
    core_codes: List[str],
    state: Dict[str, object],
    api_key: str = "",
    force_fallback: bool = False,
    official_fetcher: Callable = oapi.fetch_official_signals,
) -> Tuple[Dict[str, Dict[str, object]], Optional[Dict[str, object]], Dict[str, object], Dict[str, str]]:
    """核心双引擎调度器（官方 API 优先 → 故障/停更自动切逆向 → 恢复自动切回）。"""
    prev_engine = str(state.get("last_active_engine") or "")
    cached_tm_ids = dict(state.get("official_tm_ids") or {})
    prev_balance = state.get("last_official_balance")

    if force_fallback:
        reason = "手动容灾演练（--force-fallback），本次跳过官方 API"
        switched = "failover_to_fallback" if prev_engine in ("official", "official_partial") else "none"
        return {}, None, {
            "active_engine": "fallback",
            "active_engine_label": "逆向备用引擎（演练）",
            "switched_from_prev": switched,
            "reason": reason,
            "official_count": 0,
            "fallback_count": len(core_codes),
            "official_etf_date": None,
            "balance": dict(prev_balance, cached=True) if isinstance(prev_balance, dict) and prev_balance.get("ok") else None,
        }, cached_tm_ids

    if not api_key or not api_key.strip():
        reason = "未配置 TRENDTRADER_API_KEY，当前由本地逆向备用引擎驱动（配置密钥后自动切至官方 API）"
        switched = "failover_to_fallback" if prev_engine in ("official", "official_partial") else "none"
        return {}, None, {
            "active_engine": "fallback",
            "active_engine_label": "逆向备用引擎（待配密钥）",
            "switched_from_prev": switched,
            "reason": reason,
            "official_count": 0,
            "fallback_count": len(core_codes),
            "official_etf_date": None,
            "balance": dict(prev_balance, cached=True) if isinstance(prev_balance, dict) and prev_balance.get("ok") else None,
        }, cached_tm_ids

    try:
        res = official_fetcher(
            api_key=api_key,
            core_codes=core_codes,
            trade_date=trade_date,
            cached_tm_ids=cached_tm_ids,
            include_qqq=True,
        )
        core_sigs = dict(res.get("core_signals") or {})
        missing = list(res.get("missing_core") or [])
        updated_tm_ids = dict(res.get("tm_ids") or cached_tm_ids)
        bal = res.get("balance")
        if (not isinstance(bal, dict) or not bal.get("ok")) and isinstance(prev_balance, dict) and prev_balance.get("ok"):
            bal = dict(prev_balance, cached=True)

        if len(core_sigs) == len(core_codes):
            active = "official"
            label = "趋势动物官方 API"
            reason = f"官方 API 正常（ETF更新日 {res.get('official_etf_date') or trade_date}，6/6 核心标的就绪）"
        else:
            active = "official_partial"
            label = f"官方 API 主用 ({len(core_sigs)}/6) + 逆向补齐"
            reason = f"官方 API 覆盖 {len(core_sigs)}/6 只，缺失标的（{','.join(missing)}）由逆向备用引擎无缝补齐"

        switched = "recovered_to_official" if prev_engine == "fallback" else "none"
        return core_sigs, res.get("qqq_signal"), {
            "active_engine": active,
            "active_engine_label": label,
            "switched_from_prev": switched,
            "reason": reason,
            "official_count": len(core_sigs),
            "fallback_count": len(missing),
            "missing_official_codes": missing,
            "official_etf_date": res.get("official_etf_date") or res.get("official_a_date"),
            "balance": bal,
        }, updated_tm_ids

    except Exception as exc:
        err_msg = str(exc).strip() or type(exc).__name__
        switched = "failover_to_fallback" if prev_engine in ("official", "official_partial") else "none"
        return {}, None, {
            "active_engine": "fallback",
            "active_engine_label": "逆向备用引擎接管",
            "switched_from_prev": switched,
            "reason": f"官方 API 异常/停更自动切换：{err_msg}",
            "official_count": 0,
            "fallback_count": len(core_codes),
            "official_etf_date": None,
            "balance": dict(prev_balance, cached=True) if isinstance(prev_balance, dict) and prev_balance.get("ok") else None,
        }, cached_tm_ids


def build_nasdaq_sentinel(
    quotes: Dict[str, Dict[str, object]],
    official_qqq_sig: Optional[Dict[str, object]] = None,
) -> Tuple[Dict[str, object], Dict[str, object]]:
    qqq_rs = False
    qqq_temp = "--"
    qqq_date = ""
    qqq_close = None
    qqq_src = ""
    qqq_ok = True

    qqq_bars: List[Dict[str, object]] = []
    try:
        url = "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param=usQQQ.OQ,day,,,260,qfq"
        raw = json.loads(md.http_get_text(url, timeout=10, retries=2))
        node = (raw.get("data") or {}).get("usQQQ.OQ") or {}
        rows = node.get("qfqday") or node.get("day") or []
        qqq_bars = [{"date": str(r[0])[:10], "close": float(r[2])} for r in rows if len(r) >= 3 and md._to_float(r[2])]
        qqq_src = "tencent_usQQQ.OQ"
    except Exception:
        qqq_bars = []

    if len(qqq_bars) < 90:
        try:
            url = "https://query1.finance.yahoo.com/v8/finance/chart/QQQ?range=1y&interval=1d"
            raw = json.loads(md.http_get_text(url, headers={"Referer": "https://finance.yahoo.com/"}, timeout=10, retries=2))
            res = raw["chart"]["result"][0]
            ts_list = res.get("timestamp") or []
            cl_list = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            ny_tz = datetime.timezone(datetime.timedelta(hours=-5))
            dedup: Dict[str, float] = {}
            for ts, cl in zip(ts_list, cl_list):
                fv = md._to_float(cl)
                if ts and fv and fv > 0:
                    d = datetime.datetime.fromtimestamp(ts, ny_tz).strftime("%Y-%m-%d")
                    dedup[d] = fv
            qqq_bars = [{"date": k, "close": dedup[k]} for k in sorted(dedup.keys())]
            qqq_src = "yahoo_QQQ"
        except Exception as exc:
            qqq_ok = False
            qqq_src = f"failed: {exc}"

    if len(qqq_bars) >= 85:
        dts = [b["date"] for b in qqq_bars]
        cls = [b["close"] for b in qqq_bars]
        ser = tm.compute_trend_series_stdlib(cls, dates=dts)
        idx = len(cls) - 1
        qqq_rs = bool(ser["is_right_side"][idx])
        qqq_temp = str(ser["temperatures"][idx] or "--")
        qqq_date = dts[idx]
        qqq_close = round(cls[idx], 2)

    if isinstance(official_qqq_sig, dict) and isinstance(official_qqq_sig.get("is_right_side"), bool):
        qqq_rs = bool(official_qqq_sig["is_right_side"])
        if official_qqq_sig.get("temp"):
            qqq_temp = str(official_qqq_sig["temp"])
        if official_qqq_sig.get("as_of_date"):
            qqq_date = str(official_qqq_sig["as_of_date"])
        qqq_src = "official_api"
        qqq_ok = True

    etf_items = []
    for tsym, code, label in NDX_SENTINEL_CODES:
        q = quotes.get(tsym) or {}
        etf_items.append({
            "symbol": tsym,
            "code": code,
            "name": q.get("name") or label,
            "price": q.get("price"),
            "iopv": q.get("iopv"),
            "premium_pct": q.get("premium_pct"),
            "amount_yi": q.get("amount_yi"),
            "eligible": (q.get("premium_pct") is not None) and (float(q["premium_pct"]) <= NDX_PREM_CAP_PCT),
        })
    valid_prems = [x for x in etf_items if x["premium_pct"] is not None]
    valid_prems.sort(key=lambda x: float(x["premium_pct"]))
    cheapest = valid_prems[0] if valid_prems else None
    awakened = bool(qqq_rs and cheapest and cheapest["eligible"])

    sentinel = {
        "qqq_is_right_side": qqq_rs,
        "qqq_temp": qqq_temp,
        "qqq_date": qqq_date,
        "qqq_close": qqq_close,
        "qqq_source": qqq_src,
        "premium_cap_pct": NDX_PREM_CAP_PCT,
        "cheapest": cheapest,
        "awakened": awakened,
        "status_text": (
            f"已唤醒！推荐买 {cheapest['code']}({cheapest['name']}) 溢价 {cheapest['premium_pct']:+.2f}% ≤ +3.0%"
            if awakened and cheapest
            else (
                f"休眠中（QQQ {'右侧' if qqq_rs else '非右侧'}，场内最低溢价 {cheapest['code']} {cheapest['premium_pct']:+.2f}%）"
                if cheapest
                else "休眠中（等待纳指数据）"
            )
        ),
        "etfs": valid_prems,
    }
    check = {
        "name": "纳指100 休眠观察哨",
        "ok": bool(qqq_ok and len(valid_prems) >= 8),
        "detail": f"QQQ({qqq_date or '--'}) {qqq_temp} [{qqq_src}] / {len(valid_prems)}/12只场内IOPV就绪",
    }
    return sentinel, check


def compose_evening_bark(latest: Dict[str, object]) -> Tuple[str, str, str]:
    """根据晚间巡检结果与平替推荐生成极简 Bark 推送（直接点明推荐下单代码与限价）。"""
    trade_date = latest["trade_date"]
    poles = latest["poles"]
    eng = latest.get("engine_status") or {}
    bal = eng.get("balance") if isinstance(eng.get("balance"), dict) else None
    low_bal = bool(bal and bal.get("ok") and bal.get("low_balance"))
    switched = eng.get("switched_from_prev") or "none"

    sells = [p for p in poles if p["scheme_b"]["event"] == "exit_right_side"]
    new_buys = [p for p in poles if p["scheme_b"]["status"] == "buy_new"]
    new_blocked = [
        p for p in poles
        if p["scheme_b"]["event"] == "enter_right_side" and p["scheme_b"]["status"] == "blocked_premium"
    ]
    active_rs = [p for p in poles if p["is_right_side"]]
    sentinel = latest.get("nasdaq_sentinel") or {}

    has_action = bool(sells or new_buys or new_blocked or sentinel.get("awakened"))
    is_urgent = bool(has_action or switched == "failover_to_fallback" or low_bal)
    lines: List[str] = []

    if switched == "failover_to_fallback":
        lines.append(f"⚠️ 官方API异常/停更，已自动切至逆向备用引擎：{eng.get('reason', '')}")
    elif switched == "recovered_to_official":
        lines.append("✅ 趋势动物官方 API 已恢复，已自动切回官方信号源")

    if sells:
        s_txt = "、".join(f"{p['name']}(清仓所持对应仓位)" for p in sells)
        lines.append(f"🔴 明早清仓（破右侧）：{s_txt}")
    if new_buys:
        parts = []
        for p in new_buys:
            rec = p["scheme_b"].get("recommended_exec") or {"code": p["code"], "name": p["name"], "max_buy_limit": p["scheme_b"].get("max_buy_limit")}
            lim = rec.get("max_buy_limit")
            lim_s = f" 限价≤{lim:.3f}" if lim else ""
            sub_s = "【平替】" if rec.get("is_substitute") else ""
            parts.append(f"{sub_s}买 {rec['code']}({rec['name']}{lim_s})")
        lines.append(f"🟢 明早直接下单：{'；'.join(parts)}")
    if new_blocked:
        b_txt = "、".join(f"{p['name']}({p['scheme_b']['premium_note'][:28]})" for p in new_blocked)
        lines.append(f"🟡 新入右侧但溢价超标（暂拦截）：{b_txt}")
    if sentinel.get("awakened"):
        ch = sentinel.get("cheapest") or {}
        lines.append(f"⚡ 纳指观察哨唤醒：推荐买 {ch.get('code')}({ch.get('name')}) 溢价 {ch.get('premium_pct'):+.2f}%")

    if active_rs:
        rs_list = "、".join(
            f"{p['name']}({p['temp']}"
            + (
                f"→推荐{p['scheme_b']['recommended_exec']['code']}"
                if (p["scheme_b"].get("recommended_exec") and p["scheme_b"]["recommended_exec"].get("is_substitute"))
                else ("·溢价拦截" if p["scheme_b"]["status"] == "blocked_premium" else "")
            )
            + ")"
            for p in active_rs
        )
        lines.append(f"当前右侧 ({len(active_rs)}/6)：{rs_list}")
    else:
        lines.append("当前右侧 (0/6)：全部空仓，闲置资金安睡 511580 现金池")

    oil_pool = latest.get("oil_peer_pool") or {}
    oil_rec = oil_pool.get("recommended")
    if oil_rec:
        lines.append(
            f"原油推荐：{oil_rec['code']}({oil_rec['name']}) 103%限价 {oil_rec['max_buy_limit']:.3f}（估溢价{oil_rec['premium_pct']:+.2f}%）"
        )
    elif latest.get("oil_fair_value"):
        o = latest["oil_fair_value"]
        lines.append(f"原油三兄弟全超3%（501018公允{o['fair_value']:.4f} 限价{o['max_buy_limit']:.3f}）")

    bal_txt = f" · 余额¥{bal['balance']:.2f}" if (bal and bal.get("ok")) else ""
    lines.append(f"信号源：{eng.get('active_engine_label', '本地逆向引擎')}{bal_txt}")
    if low_bal:
        lines.append(f"💳 余额预警：趋势动物 API 余额仅剩 ¥{bal['balance']:.2f} (< ¥{bal.get('threshold', 10):.0f})，请及时充值")

    if has_action:
        title = f"🚨 六极趋势信号变动 · {trade_date}"
    elif switched == "failover_to_fallback":
        title = f"⚠️ 官方API切至逆向热备 · {trade_date}"
    elif switched == "recovered_to_official":
        title = f"✅ 官方API恢复接管 · {trade_date} ({len(active_rs)}/6右侧)"
    elif low_bal:
        title = f"💳 API余额不足预警 · {trade_date}"
    else:
        title = f"六极趋势 · {trade_date} 无调仓 ({len(active_rs)}/6右侧)"

    return title, "\n".join(lines), ("timeSensitive" if is_urgent else "passive")


def compose_premarket_bark(latest: Dict[str, object]) -> Optional[Tuple[str, str, str]]:
    """仅当原油处于右侧时，08:55 推送原油三兄弟今日推荐下单代码与 103% 盘前限价。"""
    oil_pole = next((p for p in latest.get("poles", []) if p["code"] == "501018"), None)
    if not oil_pole or not oil_pole.get("is_right_side"):
        return None
    oil_pool = latest.get("oil_peer_pool") or {}
    rec = oil_pool.get("recommended")
    today_bjt = datetime.datetime.now(BJT).strftime("%Y-%m-%d")

    if rec:
        fd = rec.get("fair_detail") or {}
        title = f"⛽ 原油盘前推荐买 {rec['code']} 限价≤{rec['max_buy_limit']:.3f} · {today_bjt}"
        body = (
            f"✅ 推荐下单：{rec['code']} ({rec['name']})\n"
            f"估溢价 {rec['premium_pct']:+.2f}% ≤ +3.0% | 公允估值 {rec['fair_value']:.4f} | 昨收 {rec['price']:.3f}\n"
            f"净值({rec['official_nav_date']}) {rec['official_nav']:.4f} × 原油{fd.get('crude_chg_pct', 0):+.2f}% × 汇率{fd.get('fx_chg_pct', 0):+.2f}%\n"
            f"09:31–11:30 拆2~3笔挂限价单 ≤{rec['max_buy_limit']:.3f}，未成交不追高"
        )
        return title, body, "timeSensitive"

    oil = latest.get("oil_fair_value")
    if not oil:
        return None
    title = f"⛔ 原油三兄弟盘前全超3%禁追高 · {today_bjt}"
    body = (
        f"501018 / 161129 / 160723 真实估溢价全部 > +3.0%，今早不开新仓（已持有继续持有）\n"
        f"参考 501018 公允 {oil['fair_value']:.4f} | 103%限价 {oil['max_buy_limit']:.3f}（估溢价{oil['fair_premium_pct']:+.2f}%）"
    )
    return title, body, "timeSensitive"


def _all_quote_symbols() -> List[str]:
    syms = (
        [p["symbol"] for p in CORE_POLES]
        + [x["symbol"] for x in JAPAN_PEER_POOL]
        + [x["symbol"] for x in OIL_PEER_POOL]
        + list(SUPPORT_CODES.values())
        + [x[0] for x in NDX_SENTINEL_CODES]
    )
    return list(dict.fromkeys(syms))


def run_evening(force: bool = False, allow_bark: bool = True, force_fallback: bool = False) -> int:
    now_bjt = datetime.datetime.now(BJT)
    today_bjt = now_bjt.strftime("%Y-%m-%d")
    state = load_json(STATE_PATH, {})

    cal_flag = is_calendar_trading_day(today_bjt)
    if (not force) and (cal_flag is False):
        print(f"[{today_bjt}] 官方交易日历标注休市，静默退出。")
        return 0

    checks: List[Dict[str, object]] = []
    all_quote_syms = _all_quote_symbols()
    quotes = md.fetch_tencent_quotes(all_quote_syms)
    checks.append({
        "name": "场内行情与 IOPV 快照",
        "ok": len(quotes) >= len(CORE_POLES) + 8,
        "detail": f"已拉取 {len(quotes)}/{len(all_quote_syms)} 只场内标的（含日经5只+原油3只+纳指12只）",
    })

    klines: Dict[str, Tuple[List[Dict[str, object]], str]] = {}
    latest_dates: List[str] = []
    for cfg in CORE_POLES:
        bars, src = md.fetch_etf_qfq_kline(cfg["symbol"], count=320)
        klines[cfg["symbol"]] = (bars, src)
        latest_dates.append(str(bars[-1]["date"]))

    trade_date = max(latest_dates)
    same_day_ok = all(d == trade_date for d in latest_dates)
    checks.append({
        "name": "6 极前复权日线对齐",
        "ok": same_day_ok,
        "detail": f"最新交易日 {trade_date} ({'6/6完全对齐' if same_day_ok else '存在日期差异: ' + ','.join(sorted(set(latest_dates)))})",
    })

    if (not force) and (cal_flag is None) and (trade_date != today_bjt):
        print(f"[{today_bjt}] 行情最新交易日为 {trade_date}，今日非 A 股交易日或未收盘，静默退出。")
        return 0

    if (not force) and state.get("last_evening_trade_date") == trade_date:
        print(f"[{trade_date}] 晚间巡检已执行过，幂等退出。")
        return 0

    core_codes = [c["code"] for c in CORE_POLES]
    api_key = os.environ.get("TRENDTRADER_API_KEY", "").strip()
    off_core_map, off_qqq_sig, eng_status, updated_tm_ids = resolve_dual_engine_signals(
        trade_date=trade_date,
        core_codes=core_codes,
        state=state,
        api_key=api_key,
        force_fallback=force_fallback,
    )

    # 平替池自动比价与推荐：日经 5 只 + 原油 3 只
    japan_pool = evaluate_japan_peer_pool(quotes, prem_cap_pct=5.0)
    oil_fair, oil_pool, oil_checks = fetch_oil_pool_bundle(
        quotes=quotes,
        fallback_prices={"501018": float(klines["sh501018"][0][-1]["close"])},
        premium_cap=0.03,
    )
    checks.extend(oil_checks)

    prev_state_date = str(state.get("last_evening_trade_date") or "")
    prev_pole_states = state.get("pole_states") if (prev_state_date and prev_state_date < trade_date) else {}
    parity_total = 0
    parity_match = 0

    pole_results: List[Dict[str, object]] = []
    for cfg in CORE_POLES:
        sym = cfg["symbol"]
        code = cfg["code"]
        bars, src = klines[sym]
        dts = [str(b["date"]) for b in bars]
        cls = [float(b["close"]) for b in bars]
        ser = tm.compute_trend_series_stdlib(cls, dates=dts)
        idx = len(cls) - 1
        prev_idx = max(0, idx - 1)

        local_is_rs = bool(ser["is_right_side"][idx])
        local_temp = str(ser["temperatures"][idx] or "平")
        local_score = round(float(ser["scores"][idx]), 2) if ser["scores"][idx] is not None else 0.0

        off_sig = off_core_map.get(code)
        if off_sig is not None:
            is_rs = bool(off_sig["is_right_side"])
            temp = str(off_sig.get("temp") or local_temp)
            score = float(off_sig["score"]) if off_sig.get("score") is not None else local_score
            sig_source = "official_api"
            parity_total += 1
            if is_rs == local_is_rs:
                parity_match += 1
        else:
            is_rs = local_is_rs
            temp = local_temp
            score = local_score
            sig_source = "local_fallback"

        if isinstance(prev_pole_states, dict) and code in prev_pole_states and isinstance(prev_pole_states[code].get("is_rs"), bool):
            prev_is_rs = bool(prev_pole_states[code]["is_rs"])
        else:
            prev_is_rs = bool(ser["is_right_side"][prev_idx])

        close_px = cls[idx]
        prev_close = cls[prev_idx]
        day_chg_pct = round((close_px / prev_close - 1.0) * 100.0, 2) if prev_close > 0 else 0.0
        exit_px = ser["exit_price"][idx]
        brk_px = ser["breakout_price"][idx]
        du_val = ser["du"][idx]
        vol20 = tm.calc_vol20_daily(cls)
        q = quotes.get(sym) or {}

        pool_for_pole = japan_pool if code == "513520" else (oil_pool if code == "501018" else None)
        sb = evaluate_scheme_b(
            pole_cfg=cfg,
            is_rs=is_rs,
            prev_is_rs=prev_is_rs,
            quote=q,
            oil_fair=oil_fair if code == "501018" else None,
            peer_pool=pool_for_pole,
        )

        tail_start = max(0, len(cls) - SPARKLINE_BARS)
        spark = [
            {
                "d": dts[k],
                "c": round(cls[k], 3),
                "rs": 1 if ser["is_right_side"][k] else 0,
                "ex": round(float(ser["exit_price"][k]), 3) if ser["exit_price"][k] else None,
            }
            for k in range(tail_start, len(cls))
        ]

        pole_results.append({
            "symbol": sym,
            "code": code,
            "name": cfg["name"],
            "full_name": cfg["full_name"],
            "role": cfg["role"],
            "budget_pct": cfg["budget_pct"],
            "prem_rule": cfg["prem_rule"],
            "prem_cap_pct": cfg["prem_cap_pct"],
            "t0": cfg["t0"],
            "order_hint": cfg["order_hint"],
            "kline_source": src,
            "signal_source": sig_source,
            "local_is_right_side": local_is_rs,
            "trade_date": dts[idx],
            "close": round(close_px, 3),
            "day_chg_pct": day_chg_pct,
            "amount_yi": q.get("amount_yi"),
            "iopv": q.get("iopv"),
            "official_nav": q.get("official_nav"),
            "is_right_side": is_rs,
            "prev_is_right_side": prev_is_rs,
            "state": 1 if is_rs else (0 if int(ser["state"][idx]) == 1 else int(ser["state"][idx])),
            "temp": temp,
            "phase": str(ser["phases"][idx] or ""),
            "days_since_entry": ser["days_since_entry"][idx],
            "gain_since_entry_pct": round(float(ser["gain_since_entry"][idx]) * 100.0, 2) if ser["gain_since_entry"][idx] is not None else None,
            "score": round(score, 2),
            "du": round(float(du_val), 2) if du_val is not None else None,
            "exit_price": round(float(exit_px), 3) if exit_px else None,
            "exit_buffer_pct": round((close_px / float(exit_px) - 1.0) * 100.0, 2) if (exit_px and exit_px > 0) else None,
            "breakout_price": round(float(brk_px), 3) if brk_px else None,
            "breakout_dist_pct": round((float(brk_px) / close_px - 1.0) * 100.0, 2) if (brk_px and close_px > 0) else None,
            "vol20_daily_pct": round(vol20 * 100.0, 2) if vol20 is not None else None,
            "slot_rank": None,
            "scheme_b": sb,
            "peer_pool": pool_for_pole,
            "sparkline": spark,
        })

    eng_status["parity_official_vs_local"] = (
        f"{parity_match}/{parity_total} 一致" if parity_total > 0 else "备用接管中"
    )
    checks.insert(0, {
        "name": "主备信号引擎状态",
        "ok": eng_status["active_engine"] in ("official", "official_partial"),
        "detail": f"{eng_status['active_engine_label']} | {eng_status['reason']}"
                  + (f" | 官方/逆向右侧比对 {parity_match}/{parity_total}" if parity_total else ""),
    })
    bal = eng_status.get("balance")
    if isinstance(bal, dict) and bal.get("ok"):
        checks.insert(1, {
            "name": "趋势动物 API 余额",
            "ok": not bool(bal.get("low_balance")),
            "detail": f"¥{bal['balance']:.2f}" + (" (缓存值)" if bal.get("cached") else "") + (" — 低于10元请充值!" if bal.get("low_balance") else " (正常)"),
        })

    rs_poles = sorted([p for p in pole_results if p["is_right_side"]], key=lambda x: x["score"], reverse=True)
    for rank_i, p in enumerate(rs_poles, start=1):
        p["slot_rank"] = rank_i

    sentinel, ndx_check = build_nasdaq_sentinel(quotes, official_qqq_sig=off_qqq_sig)
    checks.append(ndx_check)

    cp_q = quotes.get(SUPPORT_CODES["cash_pool"]) or {}
    hl_q = quotes.get(SUPPORT_CODES["dividend"]) or {}
    support = {
        "cash_pool": {
            "code": "511580",
            "name": "国债政金债ETF招商",
            "price": cp_q.get("price") or 110.2,
            "lot_rmb": round(float(cp_q.get("price") or 110.2) * 100.0, 1),
            "pct_change": cp_q.get("pct_change"),
        },
        "dividend": {
            "code": "515180",
            "name": "红利ETF易方达",
            "price": hl_q.get("price"),
            "pct_change": hl_q.get("pct_change"),
        },
    }

    sells = [p for p in pole_results if p["scheme_b"]["event"] == "exit_right_side"]
    new_buys = [p for p in pole_results if p["scheme_b"]["status"] == "buy_new"]
    blocked_rs = [p for p in pole_results if p["scheme_b"]["status"] == "blocked_premium"]
    actionable_rs = [p for p in pole_results if p["is_right_side"] and p["scheme_b"]["premium_ok"]]

    latest = {
        "schema_version": "1.2",
        "strategy_version": "方案B终极定稿 v1.1 (含日经/原油平替自动推荐)",
        "run_mode": "evening",
        "trade_date": trade_date,
        "updated_at_bjt": now_bjt.strftime("%Y-%m-%d %H:%M:%S"),
        "max_slots": MAX_SLOTS,
        "engine_status": eng_status,
        "summary": {
            "right_side_count": len(rs_poles),
            "actionable_count": len(actionable_rs),
            "blocked_premium_count": len(blocked_rs),
            "sell_exit_count": len(sells),
            "new_buy_count": len(new_buys),
            "occupied_slots_suggested": min(len(actionable_rs), MAX_SLOTS),
            "has_urgent_action": bool(sells or new_buys or sentinel["awakened"]),
        },
        "poles": pole_results,
        "japan_peer_pool": japan_pool,
        "oil_peer_pool": oil_pool,
        "oil_fair_value": oil_fair,
        "nasdaq_sentinel": sentinel,
        "support": support,
        "health_checks": checks,
    }

    history = load_json(HISTORY_PATH, [])
    if not isinstance(history, list):
        history = []
    existing_keys = {(h.get("trade_date"), h.get("code"), h.get("event")) for h in history}
    for p in pole_results:
        ev = p["scheme_b"]["event"]
        if ev in ("enter_right_side", "exit_right_side"):
            key = (trade_date, p["code"], ev)
            if key not in existing_keys:
                rec = p["scheme_b"].get("recommended_exec")
                history.insert(0, {
                    "trade_date": trade_date,
                    "code": p["code"],
                    "name": p["name"],
                    "recommended_code": rec["code"] if rec else None,
                    "event": ev,
                    "status": p["scheme_b"]["status"],
                    "signal_source": p["signal_source"],
                    "close": p["close"],
                    "premium_pct": p["scheme_b"]["effective_premium_pct"],
                    "max_buy_limit": p["scheme_b"]["max_buy_limit"],
                    "note": p["scheme_b"]["status_label"],
                })
                existing_keys.add(key)
    history = history[:HISTORY_KEEP_ITEMS]

    save_json(LATEST_PATH, latest)
    save_json(HISTORY_PATH, history)

    bark_status = "skipped"
    if allow_bark:
        title, body, level = compose_evening_bark(latest)
        ok, info = send_bark(os.environ.get("BARK_URL", ""), title, body, level=level)
        bark_status = f"{'ok' if ok else 'skip/fail'}: {info}"
        print(f"[Bark Evening] {title}\n{body}\n-> {bark_status}")

    state.update({
        "last_evening_trade_date": trade_date,
        "last_evening_run_bjt": now_bjt.strftime("%Y-%m-%d %H:%M:%S"),
        "last_evening_bark": bark_status,
        "last_active_engine": eng_status["active_engine"],
        "official_tm_ids": updated_tm_ids,
        "last_official_balance": eng_status.get("balance") if isinstance(eng_status.get("balance"), dict) and eng_status["balance"].get("ok") else state.get("last_official_balance"),
        "pole_states": {
            p["code"]: {
                "is_rs": p["is_right_side"],
                "status": p["scheme_b"]["status"],
                "source": p["signal_source"],
            }
            for p in pole_results
        },
    })
    save_json(STATE_PATH, state)
    print(f"[OK] Evening panel updated for {trade_date} (engine={eng_status['active_engine']}, right_side={len(rs_poles)}/6).")
    return 0


def run_premarket(force: bool = False, allow_bark: bool = True) -> int:
    now_bjt = datetime.datetime.now(BJT)
    today_bjt = now_bjt.strftime("%Y-%m-%d")
    state = load_json(STATE_PATH, {})

    cal_flag = is_calendar_trading_day(today_bjt)
    if (not force) and (cal_flag is False or (cal_flag is None and now_bjt.weekday() >= 5)):
        print(f"[{today_bjt}] 非 A 股交易日，盘前原油刷新静默退出。")
        return 0

    if (not force) and state.get("last_premarket_date") == today_bjt:
        print(f"[{today_bjt}] 盘前原油限价已刷新，幂等退出。")
        return 0

    latest = load_json(LATEST_PATH, None)
    if not isinstance(latest, dict) or not latest.get("poles"):
        print("尚无 latest.json，自动回退执行完整 evening 巡检初始化。")
        return run_evening(force=True, allow_bark=allow_bark)

    oil_pole = next((p for p in latest["poles"] if p["code"] == "501018"), None)
    if not oil_pole:
        return 1

    quotes = md.fetch_tencent_quotes([x["symbol"] for x in OIL_PEER_POOL])
    oil_fair, oil_pool, oil_checks = fetch_oil_pool_bundle(
        quotes=quotes,
        fallback_prices={"501018": float(oil_pole["close"])},
        premium_cap=0.03,
    )
    if oil_fair:
        latest["oil_fair_value"] = oil_fair
    if oil_pool:
        latest["oil_peer_pool"] = oil_pool
        oil_pole["peer_pool"] = oil_pool
        oil_cfg = next(c for c in CORE_POLES if c["code"] == "501018")
        oil_pole["scheme_b"] = evaluate_scheme_b(
            pole_cfg=oil_cfg,
            is_rs=bool(oil_pole["is_right_side"]),
            prev_is_rs=bool(oil_pole["prev_is_right_side"]),
            quote=quotes.get("sh501018") or {"price": float(oil_pole["close"])},
            oil_fair=oil_fair,
            peer_pool=oil_pool,
        )

    latest["run_mode"] = "premarket"
    latest["premarket_updated_at_bjt"] = now_bjt.strftime("%Y-%m-%d %H:%M:%S")
    latest["updated_at_bjt"] = now_bjt.strftime("%Y-%m-%d %H:%M:%S")
    kept = [c for c in latest.get("health_checks", []) if c.get("name") not in {x["name"] for x in oil_checks}]
    latest["health_checks"] = kept + oil_checks
    save_json(LATEST_PATH, latest)

    bark_status = "silent_not_right_side"
    if allow_bark:
        msg = compose_premarket_bark(latest)
        if msg:
            title, body, level = msg
            ok, info = send_bark(os.environ.get("BARK_URL", ""), title, body, level=level)
            bark_status = f"{'ok' if ok else 'skip/fail'}: {info}"
            print(f"[Bark Premarket] {title}\n{body}\n-> {bark_status}")
        else:
            print(f"[{today_bjt}] 501018 当前非右侧，盘前静默更新原油三兄弟公允估值与推荐（不打扰推送）。")

    state.update({
        "last_premarket_date": today_bjt,
        "last_premarket_run_bjt": now_bjt.strftime("%Y-%m-%d %H:%M:%S"),
        "last_premarket_bark": bark_status,
    })
    save_json(STATE_PATH, state)
    print(f"[OK] Premarket oil pool fair value updated for {today_bjt}.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="第一层六极右侧趋势监控与平替自动推荐（官方API优先+逆向热备）")
    parser.add_argument("--mode", choices=["evening", "premarket"], default="evening")
    parser.add_argument("--force", action="store_true", help="忽略交易日与幂等检查强制重跑")
    parser.add_argument("--force-fallback", action="store_true", help="容灾演练：跳过官方 API 强制走本地逆向备用引擎")
    parser.add_argument("--no-bark", action="store_true", help="跳过 Bark 推送")
    args = parser.parse_args()

    if args.mode == "premarket":
        return run_premarket(force=args.force, allow_bark=not args.no_bark)
    return run_evening(force=args.force, allow_bark=not args.no_bark, force_fallback=args.force_fallback)


if __name__ == "__main__":
    sys.exit(main())
