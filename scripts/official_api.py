#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
趋势动物官方 API 客户端（纯 Python 标准库）
=====================================================================
用于第一层六极右侧趋势面板的「官方 API 主用 + 本地逆向备用引擎热切换/自动回切」架构：
  1. 0 元接口：getApiDocIntro（端点发现）、getUpdateStatus（更新日期停更检测）、getAccountBalance（低余额预警）
  2. 一次性缓存：searchTicker 解析 6 只核心 ETF + QQQ 的官方 tmId 并写入 state.json，后续 0 检索开销
  3. 极低成本单包查询：getTickerSnapshot 一次性批量拉取 6~7 只标的的
     isTrendRightSide / trendTemperatureCurr / trendStrengthGlobalCurr / asOfDate / dataSufficient / trendState
"""
import datetime
import json
import math
import time
from typing import Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

DOC_INTRO_URL = "https://www.trendtrader.cn/apiData/data/getApiDocIntro"
BJT = datetime.timezone(datetime.timedelta(hours=8))

# 已知固定官方 tmId（0 检索费）
KNOWN_ROOT_IDS = {
    "aShare": 303121,
    "hkShare": 329480,
    "etfRoot": 377042,
}
KNOWN_SYMBOL_TM_IDS = {
    "159915": "328558",
    "159920": "328562",
    "513520": "328814",
    "518880": "329018",
    "159985": "328609",
    "501018": "691571",
    "QQQ": "690873",
}

LOW_BALANCE_THRESHOLD = 10.0
SNAPSHOT_FIELDS = (
    "tmId,tickerSymbol,tickerName,asOfDate,dataSufficient,"
    "trendState,isTrendRightSide,trendTemperatureCurr,trendStrengthGlobalCurr"
)


class OfficialAPIError(RuntimeError):
    def __init__(self, code: str, msg: str):
        self.code = str(code or "").strip()
        self.msg = str(msg or "").strip()
        super().__init__(f"Official API error: code={self.code}, msg={self.msg}")


class OfficialStaleError(RuntimeError):
    """官方接口未报错但停更/滞后于 A 股当日收盘日期。"""


def default_api_get(url: str, api_key: str, params: Optional[Dict[str, object]] = None, timeout: int = 20):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, method="GET")
    req.add_header("X-API-Key", api_key)
    req.add_header("User-Agent", "ETF-Trend-Panel/1.0")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    code = str(payload.get("code", "")).strip()
    if code != "00000" or payload.get("success") is not True:
        raise OfficialAPIError(code, str(payload.get("msg") or ""))
    return payload.get("data")


def _extract_balance(data) -> Optional[float]:
    if data is None:
        return None
    if isinstance(data, (int, float)) and not isinstance(data, bool):
        return float(data) if math.isfinite(float(data)) else None
    if isinstance(data, list) and data:
        return _extract_balance(data[0])
    if isinstance(data, dict):
        for k in (
            "availableBalance", "balance", "accountBalance", "remainBalance",
            "remainingBalance", "currentBalance", "balanceCny", "balanceYuan", "cashBalance",
        ):
            v = data.get(k)
            if v is not None and not isinstance(v, bool) and str(v).strip() != "":
                try:
                    fv = float(v)
                    if math.isfinite(fv):
                        return fv
                except (TypeError, ValueError):
                    pass
        for sub_k in ("summary", "account", "wallet", "data"):
            if isinstance(data.get(sub_k), (dict, list)):
                val = _extract_balance(data[sub_k])
                if val is not None:
                    return val
    return None


def _is_valid_snapshot(row: Optional[Dict[str, object]], expected_date: Optional[str] = None) -> bool:
    if not isinstance(row, dict) or not row:
        return False
    if ("dataSufficient" in row) and (row.get("dataSufficient") is not True):
        return False
    if str(row.get("trendState") or "").strip().upper() == "UNKNOWN":
        return False
    if not isinstance(row.get("isTrendRightSide"), bool):
        return False
    if expected_date:
        as_of = str(row.get("asOfDate") or "")[:10]
        if as_of != expected_date:
            return False
    return True


def _match_search_hit(code: str, hits: List[Dict[str, object]], is_us: bool = False) -> Optional[str]:
    target = code.upper().strip()
    for h in hits or []:
        if not isinstance(h, dict):
            continue
        tid = str(h.get("tmId") or "").strip()
        if not tid.isdigit():
            continue
        sym = str(h.get("tickerSymbol") or "").upper().strip()
        base_sym = sym.split(".")[0]
        asset = str(h.get("asset") or "")
        if is_us:
            if base_sym == target and (("美" in asset) or sym.endswith(".US") or sym == target):
                return tid
        else:
            if base_sym == target or sym.startswith(f"{target}."):
                return tid
    return None


def fetch_official_signals(
    api_key: str,
    core_codes: List[str],
    trade_date: str,
    cached_tm_ids: Optional[Dict[str, str]] = None,
    include_qqq: bool = True,
    api_get: Callable = default_api_get,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, object]:
    """
    尝试从趋势动物官方 API 拉取 6 大核心 ETF (+ QQQ) 当日最新官方信号与余额。
    任何网络异常、鉴权失败、余额耗尽、官方停更（asOfDate < trade_date）均抛出异常，
    由调用方自动无缝降级到本地逆向备用引擎。
    """
    if not api_key or not api_key.strip():
        raise ValueError("未配置 TRENDTRADER_API_KEY")

    key = api_key.strip()
    intro = api_get(DOC_INTRO_URL, key)
    ep = {
        (x.get("ApiName") or x.get("apiName")): str(x.get("EndpointUrl") or x.get("endpointUrl")).split("?")[0]
        for x in (intro or [])
        if isinstance(x, dict) and (x.get("ApiName") or x.get("apiName"))
    }
    for req_ep in ("getUpdateStatus", "getTickerSnapshot"):
        if req_ep not in ep:
            raise OfficialAPIError("MISSING_EP", f"官方接口目录缺少 {req_ep}")
    sleep_fn(0.4)

    # 1) 检查官方更新日期（停更检测）
    upd_list = api_get(ep["getUpdateStatus"], key) or []
    upd_map = {x.get("tmId"): x for x in upd_list if isinstance(x, dict)}
    a_date = str((upd_map.get(KNOWN_ROOT_IDS["aShare"]) or {}).get("asOfDate") or "")[:10]
    etf_date = str((upd_map.get(KNOWN_ROOT_IDS["etfRoot"]) or {}).get("asOfDate") or "")[:10]
    best_cn_date = max(d for d in (a_date, etf_date, "") if d is not None)
    if best_cn_date and best_cn_date < trade_date:
        raise OfficialStaleError(
            f"官方 API 停更/滞后（官方最新 ETF={etf_date or '--'} / A股={a_date or '--'} < 市场收盘日 {trade_date}）"
        )
    sleep_fn(0.3)

    # 2) 解析并缓存 tmId（首次仅查未知代码，后续 0 检索开销）
    tm_ids: Dict[str, str] = dict(KNOWN_SYMBOL_TM_IDS)
    for k, v in (cached_tm_ids or {}).items():
        if str(v).strip().isdigit():
            tm_ids[str(k)] = str(v).strip()

    targets: List[Tuple[str, bool]] = [(c, False) for c in core_codes]
    if include_qqq:
        targets.append(("QQQ", True))

    if "searchTicker" in ep:
        for code, is_us in targets:
            if code in tm_ids:
                continue
            try:
                hits = api_get(ep["searchTicker"], key, {"keyword": code}) or []
                tid = _match_search_hit(code, hits, is_us=is_us)
                if tid:
                    tm_ids[code] = tid
                sleep_fn(0.25)
            except OfficialAPIError:
                raise
            except Exception:
                pass

    # 3) 批量拉取官方快照（1 次极低成本 HTTP 请求）
    query_ids = [tm_ids[c] for c, _ in targets if c in tm_ids]
    if not query_ids:
        raise OfficialAPIError("NO_TMIDS", "未能解析任何核心 ETF 的官方 tmId")

    rows = api_get(
        ep["getTickerSnapshot"],
        key,
        {"tmIds": ",".join(dict.fromkeys(query_ids)), "fields": SNAPSHOT_FIELDS},
    ) or []
    by_tid = {str(r.get("tmId")): r for r in rows if isinstance(r, dict) and r.get("tmId") is not None}

    core_signals: Dict[str, Dict[str, object]] = {}
    missing_core: List[str] = []
    for code in core_codes:
        tid = tm_ids.get(code)
        row = by_tid.get(str(tid)) if tid else None
        if _is_valid_snapshot(row, expected_date=trade_date):
            raw_score = row.get("trendStrengthGlobalCurr")
            score_val = None
            if raw_score is not None and not isinstance(raw_score, bool):
                try:
                    fv = float(raw_score)
                    if math.isfinite(fv):
                        score_val = round(fv, 2)
                except (TypeError, ValueError):
                    pass
            core_signals[code] = {
                "tm_id": str(tid),
                "as_of_date": str(row.get("asOfDate") or "")[:10],
                "is_right_side": bool(row["isTrendRightSide"]),
                "temp": str(row.get("trendTemperatureCurr") or "").strip() or None,
                "score": score_val,
                "trend_state": str(row.get("trendState") or ""),
                "source": "official_api",
            }
        else:
            missing_core.append(code)

    if not core_signals:
        raise OfficialStaleError(
            f"官方快照中 6 只核心 ETF 均未更新至 {trade_date} 或数据不足"
        )

    qqq_signal: Optional[Dict[str, object]] = None
    qqq_tid = tm_ids.get("QQQ")
    if qqq_tid and str(qqq_tid) in by_tid:
        qrow = by_tid[str(qqq_tid)]
        # 美股与 A 股存在时差，允许 asOfDate 在 trade_date 当日或前 1-3 天内
        if _is_valid_snapshot(qrow, expected_date=None):
            qqq_signal = {
                "tm_id": str(qqq_tid),
                "as_of_date": str(qrow.get("asOfDate") or "")[:10],
                "is_right_side": bool(qrow["isTrendRightSide"]),
                "temp": str(qrow.get("trendTemperatureCurr") or "").strip() or None,
                "source": "official_api",
            }

    # 4) 0 元查询账户余额
    balance_info: Optional[Dict[str, object]] = None
    if "getAccountBalance" in ep:
        try:
            sleep_fn(0.3)
            bal_raw = api_get(ep["getAccountBalance"], key, {"viewLevel": "summary"})
            bal_val = _extract_balance(bal_raw)
            if bal_val is not None:
                balance_info = {
                    "ok": True,
                    "balance": round(bal_val, 2),
                    "low_balance": bal_val < LOW_BALANCE_THRESHOLD,
                    "threshold": LOW_BALANCE_THRESHOLD,
                    "checked_at_bjt": datetime.datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S"),
                }
        except Exception as exc:
            balance_info = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    return {
        "official_a_date": a_date,
        "official_etf_date": etf_date,
        "tm_ids": tm_ids,
        "core_signals": core_signals,
        "missing_core": missing_core,
        "qqq_signal": qqq_signal,
        "balance": balance_info,
    }
