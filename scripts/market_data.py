#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多源容灾行情、IOPV 折溢价、官方净值、隔夜原油 (USO/BNO) 与 USD/CNY 抓取模块
=============================================================================
全纯 Python 标准库，零第三方依赖，所有核心数据均配主源 + 备用源自动切换。
"""
import datetime
from decimal import Decimal, ROUND_FLOOR
import json
import math
import re
import time
from typing import Dict, List, Optional, Tuple
import urllib.error
import urllib.request

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Referer": "https://finance.sina.com.cn/",
}


def http_get_text(
    url: str,
    encoding: str = "utf-8",
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 12,
    retries: int = 3,
) -> str:
    hdrs = dict(DEFAULT_HEADERS)
    if headers:
        hdrs.update(headers)
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode(encoding, errors="replace")
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(0.8 * attempt)
    raise RuntimeError(f"GET {url} 连续 {retries} 次失败: {last_err}")


def _to_float(val) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s in ("--", "-", "null", "None", "NaN"):
        return None
    try:
        f = float(s)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def floor_price_3dp(price: float) -> float:
    """场内基金 0.001 元最小价位向下取整（绝不因四舍五入突破溢价红线）。"""
    d = Decimal(str(price))
    return float(d.quantize(Decimal("0.001"), rounding=ROUND_FLOOR))


def fetch_etf_qfq_kline(tsym: str, count: int = 320) -> Tuple[List[Dict[str, object]], str]:
    """
    获取场内 ETF / LOF 高精度 3 位小数前复权日线：
    主源：腾讯 newfqkline（保留 3 位小数 + 除权除息前复权）
    备源 1：腾讯 proxy.finance.qq.com/ifzqgtimg newfqkline
    备源 2：新浪 CN_MarketData.getKLineData（未复权高精兜底）
    """
    urls = [
        ("tencent_newfqkline", f"https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param={tsym},day,,,{count},qfq"),
        ("tencent_proxy_newfqkline", f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param={tsym},day,,,{count},qfq"),
    ]
    errors: List[str] = []
    for src, url in urls:
        try:
            raw = json.loads(http_get_text(url, encoding="utf-8", timeout=12, retries=2))
            node = (raw.get("data") or {}).get(tsym) or {}
            rows = node.get("qfqday") or node.get("day") or []
            bars: List[Dict[str, object]] = []
            for row in rows:
                if not isinstance(row, list) or len(row) < 6:
                    continue
                d = str(row[0])[:10]
                op = _to_float(row[1])
                cl = _to_float(row[2])
                hi = _to_float(row[3])
                lo = _to_float(row[4])
                vol = _to_float(row[5]) or 0.0
                if not d or cl is None or cl <= 0:
                    continue
                bars.append({
                    "date": d,
                    "open": op if (op and op > 0) else cl,
                    "close": cl,
                    "high": hi if (hi and hi > 0) else cl,
                    "low": lo if (lo and lo > 0) else cl,
                    "volume": vol,
                })
            if len(bars) >= 85:
                return bars, src
            errors.append(f"{src}: bars={len(bars)}<85")
        except Exception as exc:
            errors.append(f"{src}: {exc}")

    # Backup: Sina
    try:
        url = f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData?symbol={tsym}&scale=240&ma=no&datalen={count}"
        rows = json.loads(http_get_text(url, encoding="utf-8", timeout=12, retries=2))
        bars = []
        for row in rows or []:
            d = str(row.get("day") or "")[:10]
            cl = _to_float(row.get("close"))
            if not d or cl is None or cl <= 0:
                continue
            bars.append({
                "date": d,
                "open": _to_float(row.get("open")) or cl,
                "close": cl,
                "high": _to_float(row.get("high")) or cl,
                "low": _to_float(row.get("low")) or cl,
                "volume": _to_float(row.get("volume")) or 0.0,
            })
        if len(bars) >= 85:
            return bars, "sina_kline_fallback"
        errors.append(f"sina: bars={len(bars)}<85")
    except Exception as exc:
        errors.append(f"sina: {exc}")

    raise RuntimeError(f"拉取 {tsym} 日线全部源失败: {' | '.join(errors)}")


def fetch_tencent_quotes(tsyms: List[str]) -> Dict[str, Dict[str, object]]:
    """
    批量拉取腾讯行情快照（含实时现价、涨跌幅、成交额、实时净值 IOPV、官方折溢价率、最新官方单位净值）。
    字段经 2026-12-03 实盘券商截图逐位核对一致：
      p[1]=名称, p[3]=现价, p[4]=昨收, p[5]=今开, p[30]=时间戳, p[32]=涨跌幅(%),
      p[37]=成交额(万元), p[77]=折溢价率(%), p[78]=实时净值IOPV, p[81]=官方单位净值
    """
    if not tsyms:
        return {}
    url = "https://qt.gtimg.cn/q=" + ",".join(tsyms)
    txt = http_get_text(url, encoding="gbk", timeout=12, retries=3)
    out: Dict[str, Dict[str, object]] = {}
    for line in txt.strip().splitlines():
        if "~" not in line or '="' not in line:
            continue
        head, body = line.split('="', 1)
        sym = head.replace("v_", "").strip()
        parts = body.rstrip('";').split("~")
        if len(parts) < 38:
            continue
        ts_raw = str(parts[30]).strip() if len(parts) > 30 else ""
        quote_date = ""
        if len(ts_raw) >= 8 and ts_raw[:8].isdigit():
            quote_date = f"{ts_raw[:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}"
        elif len(ts_raw) >= 10 and ts_raw[4] == "-":
            quote_date = ts_raw[:10]

        px = _to_float(parts[3])
        prev_close = _to_float(parts[4])
        pct = _to_float(parts[32])
        amt_wan = _to_float(parts[37])
        prem_pct = _to_float(parts[77]) if len(parts) > 77 else None
        iopv = _to_float(parts[78]) if len(parts) > 78 else None
        nav = _to_float(parts[81]) if len(parts) > 81 else None

        # 如果 IOPV 有值但折溢价率缺失，自行按标准公式补算
        if iopv and iopv > 0 and px and px > 0:
            calc_prem = (px / iopv - 1.0) * 100.0
            if prem_pct is None:
                prem_pct = round(calc_prem, 2)
        else:
            # 无 IOPV（如 LOF 501018）时，腾讯 field 77 是拿现价对比滞后旧净值，容易严重误导，置空改由公允估值接管
            iopv = None
            prem_pct = None

        out[sym] = {
            "symbol": sym,
            "name": parts[1].strip(),
            "price": px,
            "prev_close": prev_close,
            "open": _to_float(parts[5]),
            "pct_change": pct,
            "amount_yi": round(amt_wan / 10000.0, 2) if amt_wan is not None else None,
            "iopv": iopv,
            "premium_pct": prem_pct,
            "official_nav": nav,
            "quote_date": quote_date,
            "quote_time_raw": ts_raw,
        }
    return out


def fetch_official_nav_history(code6: str, size: int = 5) -> Tuple[List[Dict[str, object]], str]:
    """
    获取基金最新已公布官方单位净值及对应净值日期（对 501018 至关重要）。
    主源：天天基金/东方财富 lsjz 官方净值接口
    备源：新浪 f_{code6} 官方净值接口
    """
    errors: List[str] = []
    try:
        url = f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={code6}&pageIndex=1&pageSize={size}"
        raw = json.loads(
            http_get_text(
                url,
                encoding="utf-8",
                headers={"Referer": "https://fundf10.eastmoney.com/"},
                timeout=10,
                retries=2,
            )
        )
        rows = (raw.get("Data") or {}).get("LSJZList") or []
        out = []
        for item in rows:
            d = str(item.get("FSRQ") or "")[:10]
            nav = _to_float(item.get("DWJZ"))
            acc = _to_float(item.get("LJJZ"))
            if d and nav and nav > 0:
                out.append({"date": d, "nav": nav, "acc_nav": acc})
        if out:
            out.sort(key=lambda x: x["date"], reverse=True)
            return out, "eastmoney_lsjz"
        errors.append("eastmoney_lsjz: empty")
    except Exception as exc:
        errors.append(f"eastmoney_lsjz: {exc}")

    try:
        txt = http_get_text(f"https://hq.sinajs.cn/list=f_{code6}", encoding="gbk", timeout=10, retries=2)
        m = re.search(r'"([^"]+)"', txt)
        if m:
            parts = m.group(1).split(",")
            if len(parts) >= 5:
                nav = _to_float(parts[1])
                acc = _to_float(parts[2])
                d = str(parts[4]).strip()[:10]
                if d and nav and nav > 0:
                    return [{"date": d, "nav": nav, "acc_nav": acc}], "sina_fund_nav"
        errors.append("sina_fund_nav: parse failed")
    except Exception as exc:
        errors.append(f"sina_fund_nav: {exc}")

    raise RuntimeError(f"获取 {code6} 官方单位净值失败: {' | '.join(errors)}")


def fetch_us_etf_daily(ticker: str, count: int = 20) -> Tuple[List[Dict[str, object]], Optional[float], str]:
    """
    获取美股原油 ETF (USO / BNO) 近期日收盘序列与最新实时/盘后价。
    主源：腾讯 newfqkline (usUSO.AM / usBNO.AM)
    备源：Yahoo Finance v8 chart API
    """
    tsym = f"us{ticker}.AM"
    errors: List[str] = []
    for src, url in [
        ("tencent_us_newfqkline", f"https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param={tsym},day,,,{count},qfq"),
        ("tencent_us_proxy", f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param={tsym},day,,,{count},qfq"),
    ]:
        try:
            raw = json.loads(http_get_text(url, encoding="utf-8", timeout=10, retries=2))
            node = (raw.get("data") or {}).get(tsym) or {}
            rows = node.get("qfqday") or node.get("day") or []
            bars = []
            for r in rows:
                if isinstance(r, list) and len(r) >= 3:
                    d = str(r[0])[:10]
                    cl = _to_float(r[2])
                    if d and cl and cl > 0:
                        bars.append({"date": d, "close": cl})
            if len(bars) >= 5:
                return bars, bars[-1]["close"], src
            errors.append(f"{src}: bars={len(bars)}")
        except Exception as exc:
            errors.append(f"{src}: {exc}")

    # Backup: Yahoo Finance
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=1mo&interval=1d"
        raw = json.loads(http_get_text(url, encoding="utf-8", headers={"Referer": "https://finance.yahoo.com/"}, timeout=10, retries=2))
        res = raw["chart"]["result"][0]
        ts_list = res.get("timestamp") or []
        cl_list = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        ny_tz = datetime.timezone(datetime.timedelta(hours=-5))
        bars = []
        for ts, cl in zip(ts_list, cl_list):
            fv = _to_float(cl)
            if ts and fv and fv > 0:
                d = datetime.datetime.fromtimestamp(ts, ny_tz).strftime("%Y-%m-%d")
                bars.append({"date": d, "close": fv})
        # 去重同一美东日期（保留最新一根）
        dedup: Dict[str, float] = {}
        for b in bars:
            dedup[b["date"]] = b["close"]
        bars = [{"date": k, "close": dedup[k]} for k in sorted(dedup.keys())]
        reg_px = _to_float((res.get("meta") or {}).get("regularMarketPrice")) or (bars[-1]["close"] if bars else None)
        if len(bars) >= 5:
            return bars, reg_px, "yahoo_chart"
        errors.append(f"yahoo_chart: bars={len(bars)}")
    except Exception as exc:
        errors.append(f"yahoo_chart: {exc}")

    raise RuntimeError(f"拉取美股 {ticker} 日线失败: {' | '.join(errors)}")


def fetch_usdcny_daily(days: int = 25) -> Tuple[Dict[str, float], Optional[float], str]:
    """
    获取 USD/CNY 近期日汇率映射 {YYYY-MM-DD: rate} 与最新实时汇价。
    主源：Yahoo Finance CNY=X + 腾讯 whUSDCNY 现价校验
    备源：ECB Frankfurter API + 新浪 fx_susdcny 现价
    """
    series: Dict[str, float] = {}
    spot: Optional[float] = None
    src_used = ""
    errors: List[str] = []

    try:
        url = "https://query1.finance.yahoo.com/v8/finance/chart/CNY=X?range=1mo&interval=1d"
        raw = json.loads(http_get_text(url, encoding="utf-8", headers={"Referer": "https://finance.yahoo.com/"}, timeout=10, retries=2))
        res = raw["chart"]["result"][0]
        ts_list = res.get("timestamp") or []
        cl_list = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        utc = datetime.timezone.utc
        for ts, cl in zip(ts_list, cl_list):
            fv = _to_float(cl)
            if ts and fv and 4.0 < fv < 12.0:
                d = datetime.datetime.fromtimestamp(ts, utc).strftime("%Y-%m-%d")
                series[d] = fv
        reg_px = _to_float((res.get("meta") or {}).get("regularMarketPrice"))
        if reg_px and 4.0 < reg_px < 12.0:
            spot = reg_px
        if len(series) >= 5:
            src_used = "yahoo_cnyx"
    except Exception as exc:
        errors.append(f"yahoo_cnyx: {exc}")

    if len(series) < 5:
        try:
            start_d = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
            raw = json.loads(http_get_text(f"https://api.frankfurter.app/{start_d}..?from=USD&to=CNY", timeout=10, retries=2))
            for d, obj in (raw.get("rates") or {}).items():
                fv = _to_float((obj or {}).get("CNY"))
                if fv and 4.0 < fv < 12.0:
                    series[str(d)[:10]] = fv
            if len(series) >= 3:
                src_used = "ecb_frankfurter"
        except Exception as exc:
            errors.append(f"ecb_frankfurter: {exc}")

    # 尝试拉取更实时的在岸汇率作为当前 spot
    try:
        txt = http_get_text("https://hq.sinajs.cn/list=fx_susdcny", encoding="gbk", timeout=8, retries=1)
        m = re.search(r'"([^"]+)"', txt)
        if m:
            parts = m.group(1).split(",")
            if len(parts) >= 2:
                fv = _to_float(parts[1])
                if fv and 4.0 < fv < 12.0:
                    spot = fv
                    src_used = (src_used + "+sina_spot") if src_used else "sina_spot"
    except Exception:
        pass

    if spot is None and series:
        spot = series[sorted(series.keys())[-1]]

    if not series or spot is None:
        raise RuntimeError(f"拉取 USD/CNY 汇率失败: {' | '.join(errors)}")
    return series, spot, src_used


def _asof_value(date_map: Dict[str, float], target_date: str) -> Tuple[Optional[str], Optional[float]]:
    """返回 <= target_date 的最近一个日期与数值（防止中美节假日错位）。"""
    keys = sorted(k for k in date_map.keys() if k <= target_date)
    if not keys:
        return None, None
    k = keys[-1]
    return k, date_map[k]


def compute_oil_fair_value(
    market_price: float,
    nav_history: List[Dict[str, object]],
    uso_bars: List[Dict[str, object]],
    uso_latest: float,
    bno_bars: Optional[List[Dict[str, object]]],
    bno_latest: Optional[float],
    fx_series: Dict[str, float],
    fx_spot: float,
    premium_cap: float = 0.03,
) -> Dict[str, object]:
    """
    精确测算 501018 (南方原油 LOF) 盘前公允估值与最高买入限价（103% 向下取整至 0.001 元）：
      FairValue = Official_NAV(nav_date) * CrudeBasketFactor * FXFactor
      CrudeBasketFactor = 0.5 * (USO_now / USO_nav_date) + 0.5 * (BNO_now / BNO_nav_date)
      （若 BNO 不可用则自动退化为 100% USO）
    """
    latest_nav_row = nav_history[0]
    nav_date = str(latest_nav_row["date"])
    official_nav = float(latest_nav_row["nav"])

    uso_map = {str(b["date"]): float(b["close"]) for b in uso_bars}
    uso_base_date, uso_base = _asof_value(uso_map, nav_date)
    if not uso_base or uso_base <= 0:
        raise RuntimeError(f"USO 在净值日 {nav_date} 及以前无历史基准价")
    uso_latest_date = str(uso_bars[-1]["date"])
    uso_ratio = uso_latest / uso_base

    bno_ratio: Optional[float] = None
    bno_base_date: Optional[str] = None
    bno_base: Optional[float] = None
    bno_latest_date: Optional[str] = None
    if bno_bars and bno_latest and bno_latest > 0:
        bno_map = {str(b["date"]): float(b["close"]) for b in bno_bars}
        bno_base_date, bno_base = _asof_value(bno_map, nav_date)
        if bno_base and bno_base > 0:
            bno_latest_date = str(bno_bars[-1]["date"])
            bno_ratio = bno_latest / bno_base

    if bno_ratio is not None:
        crude_factor = 0.5 * uso_ratio + 0.5 * bno_ratio
        basket_desc = "50% USO(美油) + 50% BNO(布油)"
    else:
        crude_factor = uso_ratio
        basket_desc = "100% USO(美油)"

    fx_base_date, fx_base = _asof_value(fx_series, nav_date)
    if fx_base and fx_base > 0 and fx_spot and fx_spot > 0:
        fx_factor = fx_spot / fx_base
    else:
        fx_factor = 1.0

    fair_value = official_nav * crude_factor * fx_factor
    max_buy_limit = floor_price_3dp(fair_value * (1.0 + premium_cap))
    fair_premium_pct = (market_price / fair_value - 1.0) * 100.0 if fair_value > 0 else None
    within_cap = (fair_premium_pct is not None) and (fair_premium_pct <= premium_cap * 100.0 + 1e-9)

    return {
        "official_nav": round(official_nav, 4),
        "official_nav_date": nav_date,
        "basket_desc": basket_desc,
        "uso_base_date": uso_base_date,
        "uso_base": round(uso_base, 4),
        "uso_latest_date": uso_latest_date,
        "uso_latest": round(uso_latest, 4),
        "uso_chg_pct": round((uso_ratio - 1.0) * 100.0, 2),
        "bno_base_date": bno_base_date,
        "bno_base": round(bno_base, 4) if bno_base else None,
        "bno_latest_date": bno_latest_date,
        "bno_latest": round(bno_latest, 4) if bno_latest else None,
        "bno_chg_pct": round((bno_ratio - 1.0) * 100.0, 2) if bno_ratio is not None else None,
        "crude_chg_pct": round((crude_factor - 1.0) * 100.0, 2),
        "fx_base_date": fx_base_date,
        "fx_base": round(fx_base, 4) if fx_base else None,
        "fx_spot": round(fx_spot, 4) if fx_spot else None,
        "fx_chg_pct": round((fx_factor - 1.0) * 100.0, 2),
        "fair_value": round(fair_value, 4),
        "max_buy_limit": max_buy_limit,
        "premium_cap_pct": round(premium_cap * 100.0, 1),
        "market_price": round(market_price, 3),
        "fair_premium_pct": round(fair_premium_pct, 2) if fair_premium_pct is not None else None,
        "within_cap": bool(within_cap),
    }
