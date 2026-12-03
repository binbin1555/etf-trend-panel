#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
第一层 · 右侧趋势核心数学引擎（纯 Python 标准库版）
===================================================================
数学内核 100% 冻结同步自 trendtrader-system/scripts/engines/active_fallback_engine.py：
  - 波动率标尺：80 日对数日收益绝对均值 v_t = mean_80(|ln(P_t / P_{t-1})|)
  - 78 日对数收盘极值突破 + 3.95v 迟滞状态机（仅使用纯右侧 is_right_side == True/False）
  - 七档趋势温度（冻/寒/凉/平/温/热/沸）+ 十二趋势节气（含立夏/夏至/小暑/大暑/立秋）
  - 跨资产排序原始强度分 S_t = (x_t - ln(MA40)) / v_t + 30 * (pos79 - 0.5)
  - 额外输出距右侧退出线缓冲比例（du / 3.95）与 20 日年化/日波动率，供看板直观展示安全垫
"""
from collections import deque
from datetime import date
import math
from typing import Dict, List, Optional, Sequence

TEMP_LEVELS = ("冻", "寒", "凉", "平", "温", "热", "沸")

MIN_READY_BARS = 80
MIN_SUBNEW_BARS = 6
BREAKOUT_WINDOW = 78
EXTREME_WINDOW = 79
VOL_WINDOW = 80
MA_WINDOW = 40
EXIT_VOL_MULT = 3.95
PHASE_T1_MULT = 3.95
PHASE_T2_MULT = 10.00
PHASE_T3_MULT = 16.00
HOT_VOL_MULT = 1.00
BOIL_RET_MULT = 2.00
BOIL_RISE7_MULT = 8.00
FREEZE_RET_MULT = -2.80
FREEZE_DROP7_MULT = 9.50


def _sliding_max(xs: Sequence[float], w: int) -> List[float]:
    out: List[float] = []
    dq: deque = deque()
    for i, val in enumerate(xs):
        while dq and xs[dq[-1]] <= val:
            dq.pop()
        dq.append(i)
        if dq[0] <= i - w:
            dq.popleft()
        out.append(xs[dq[0]])
    return out


def _sliding_min(xs: Sequence[float], w: int) -> List[float]:
    out: List[float] = []
    dq: deque = deque()
    for i, val in enumerate(xs):
        while dq and xs[dq[-1]] >= val:
            dq.pop()
        dq.append(i)
        if dq[0] <= i - w:
            dq.popleft()
        out.append(xs[dq[0]])
    return out


def _trailing_mean(xs: Sequence[float], w: int) -> List[float]:
    out: List[float] = []
    acc = 0.0
    for i, val in enumerate(xs):
        acc += val
        if i >= w:
            acc -= xs[i - w]
            out.append(acc / w)
        else:
            out.append(acc / (i + 1))
    return out


def compute_trend_series_stdlib(
    closes: Sequence[float],
    dates: Optional[Sequence[str]] = None,
    extreme_7level: bool = True,
    allow_subnew: bool = True,
) -> Dict[str, object]:
    """与 active_fallback_engine.compute_trend_series_stdlib 逐日完全一致的纯标准库计算。"""
    p = [float(c) for c in closes]
    n = len(p)
    state = [0] * n
    entry_bar = [-1] * n
    phases = [""] * n
    first_day_rs = [False] * n
    first_day_rs_end = [False] * n
    warm_to_hot = [False] * n
    temps: List[Optional[str]] = [None] * n
    temp_codes = [-1] * n
    boiling: List[Optional[bool]] = [None] * n
    champagne = [False] * n
    close_danger = [False] * n
    scores: List[Optional[float]] = [None] * n
    du_list: List[Optional[float]] = [None] * n
    dd_list: List[Optional[float]] = [None] * n
    exit_price_list: List[Optional[float]] = [None] * n
    breakout_price_list: List[Optional[float]] = [None] * n
    vol80_list: List[Optional[float]] = [None] * n

    min_req = MIN_SUBNEW_BARS if allow_subnew else MIN_READY_BARS
    if n < min_req:
        return {
            "ready": [False] * n,
            "state": state,
            "entry_bar": entry_bar,
            "is_right_side": [False] * n,
            "first_day_right_side": first_day_rs,
            "first_day_right_side_end": first_day_rs_end,
            "warm_to_hot": warm_to_hot,
            "phases": phases,
            "days_since_entry": [None] * n,
            "gain_since_entry": [None] * n,
            "temperatures": temps,
            "temp_codes": temp_codes,
            "boiling": boiling,
            "champagne": champagne,
            "close_danger": close_danger,
            "scores": scores,
            "du": du_list,
            "dd": dd_list,
            "exit_price": exit_price_list,
            "breakout_price": breakout_price_list,
            "vol80": vol80_list,
        }

    x = [math.log(max(v, 1e-12)) for v in p]
    ret = [0.0] + [x[i] - x[i - 1] for i in range(1, n)]
    abs_ret = [abs(r) for r in ret]
    v_arr = [max(m, 1e-12) for m in _trailing_mean(abs_ret, VOL_WINDOW)]

    high79 = _sliding_max(x, EXTREME_WINDOW)
    low79 = _sliding_min(x, EXTREME_WINDOW)
    high78 = _sliding_max(x, BREAKOUT_WINDOW)
    low78 = _sliding_min(x, BREAKOUT_WINDOW)
    min7 = _sliding_min(x, 7)
    max7 = _sliding_max(x, 7)
    min_ret5 = _sliding_min(ret, 5)
    ma40 = _trailing_mean(p, MA_WINDOW)

    ords: Optional[List[int]] = None
    if dates is not None:
        ords = [date(int(d[:4]), int(d[5:7]), int(d[8:10])).toordinal() for d in dates]

    ready_start = (MIN_SUBNEW_BARS - 1) if allow_subnew else (MIN_READY_BARS - 1)
    ready = [i >= ready_start for i in range(n)]
    up_arr = [False] * n
    dn_arr = [False] * n
    hot_arr = [False] * n

    cur_side = 0
    cur_start = 0
    max_gv_since = 0.0
    min_gv_since = 0.0
    days_since_entry: List[Optional[int]] = [None] * n
    gain_since_entry: List[Optional[float]] = [None] * n
    is_rs = [False] * n

    for t in range(n):
        vt = v_arr[t]
        du = (high79[t] - x[t]) / vt
        dd = (x[t] - low79[t]) / vt
        du_list[t] = du
        dd_list[t] = dd
        vol80_list[t] = vt
        # 下一个交易日收盘跌破该参考价将触发 3.95v 迟滞退出（假设 79 日最高点与 v_t 近似不变）
        exit_price_list[t] = math.exp(high79[t] - EXIT_VOL_MULT * vt)
        # 收盘站上近 78 日高点将重新进入上升右侧
        breakout_price_list[t] = math.exp(high78[t])

        if ready[t]:
            has_span = (high78[t] > low78[t] + 1e-15)
            up_b = has_span and (x[t] >= high78[t] - 1e-12)
            dn_b = has_span and (x[t] <= low78[t] + 1e-12)
            up_arr[t] = up_b
            dn_arr[t] = dn_b

            prev_side = cur_side
            if up_b:
                cur_side = 1
            elif dn_b:
                cur_side = -1
            else:
                if cur_side == 1 and du > EXIT_VOL_MULT:
                    cur_side = 0
                elif cur_side == -1 and dd > EXIT_VOL_MULT:
                    cur_side = 0

            if cur_side != prev_side:
                max_gv_since = 0.0
                min_gv_since = 0.0
                cur_start = t if cur_side != 0 else -1

            state[t] = cur_side
            entry_bar[t] = cur_start if cur_side != 0 else -1
            is_rs[t] = (cur_side == 1)
            first_day_rs[t] = (cur_side == 1 and prev_side != 1)
            first_day_rs_end[t] = (prev_side == 1 and cur_side != 1)

            ent_log_x = x[t]
            if cur_side != 0 and cur_start >= 0:
                dur = ((ords[t] - ords[cur_start]) + 1) if ords is not None else ((t - cur_start) + 1)
                days_since_entry[t] = cur_side * dur
                gain_since_entry[t] = p[t] / p[cur_start] - 1.0 if p[cur_start] > 0 else 0.0
                ent_log_x = x[cur_start]

            if cur_side == 1:
                curr_gv = (x[t] - ent_log_x) / vt
                if curr_gv > max_gv_since:
                    max_gv_since = curr_gv
                g_now = float(gain_since_entry[t] or 0.0)
                if max_gv_since >= PHASE_T3_MULT:
                    phases[t] = "大暑"
                elif max_gv_since >= PHASE_T2_MULT:
                    phases[t] = "小暑"
                elif max_gv_since >= PHASE_T1_MULT:
                    phases[t] = "夏至"
                elif g_now < -1e-9:
                    phases[t] = "谷雨"
                else:
                    phases[t] = "立夏"
            elif cur_side == -1:
                curr_gv = (x[t] - ent_log_x) / vt
                if curr_gv < min_gv_since:
                    min_gv_since = curr_gv
                g_now = float(gain_since_entry[t] or 0.0)
                if min_gv_since <= -PHASE_T3_MULT:
                    phases[t] = "大寒"
                elif min_gv_since <= -PHASE_T2_MULT:
                    phases[t] = "小寒"
                elif min_gv_since <= -PHASE_T1_MULT:
                    phases[t] = "冬至"
                elif g_now > 1e-9:
                    phases[t] = "寒露"
                else:
                    phases[t] = "立冬"
            elif prev_side == 1 and cur_side == 0:
                phases[t] = "立秋"
            elif prev_side == -1 and cur_side == 0:
                phases[t] = "立春"
            else:
                phases[t] = ""

            warm = (du <= EXIT_VOL_MULT)
            cool = (dd <= EXIT_VOL_MULT)
            tc = 3
            if (warm and not cool) or (cur_side == 1):
                tc = 4
            if (cool and not warm) or (cur_side == -1):
                tc = 2

            prev_up = up_arr[t - 1] if t > 0 else False
            prev_dn = dn_arr[t - 1] if t > 0 else False
            is_hot = (cur_side == 1) and (up_b or prev_up) and (du <= HOT_VOL_MULT)
            is_cold = (cur_side == -1) and (dn_b or prev_dn) and (dd <= HOT_VOL_MULT)
            hot_arr[t] = is_hot
            if is_hot:
                tc = 5
            elif is_cold:
                tc = 1

            is_boil = False
            if extreme_7level and t >= 1:
                fast_up = (x[t] - min7[t - 1]) / vt
                fast_dn = (max7[t - 1] - x[t]) / vt
                if is_hot and ret[t] >= BOIL_RET_MULT * vt and fast_up >= BOIL_RISE7_MULT:
                    tc = 6
                    is_boil = True
                elif is_cold and ret[t] <= FREEZE_RET_MULT * vt and fast_dn >= FREEZE_DROP7_MULT:
                    tc = 0

            temp_codes[t] = tc
            temps[t] = TEMP_LEVELS[tc]
            boiling[t] = is_boil
            if t >= 1 and ready[t - 1] and (temps[t] in ("热", "沸")) and (temps[t - 1] not in ("热", "沸")):
                warm_to_hot[t] = True

            if is_boil and t >= 5 and min_ret5[t] > 0.0 and p[t - 5] > 0:
                if (p[t] / p[t - 5] - 1.0) >= 0.55:
                    champagne[t] = True

            if t >= 1:
                prev_hot = hot_arr[t - 1]
                if (prev_hot and (not is_hot) and ret[t] <= -1.6 * vt) or (
                    prev_side == 1 and cur_side != 1 and ret[t] < -2.2 * vt
                ):
                    close_danger[t] = True

            span79 = high79[t] - low79[t]
            pos79 = (x[t] - low79[t]) / span79 if span79 > 1e-15 else 0.5
            m40 = max(ma40[t], 1e-12)
            scores[t] = (x[t] - math.log(m40)) / vt + 30.0 * (pos79 - 0.5)

    return {
        "ready": ready,
        "state": state,
        "entry_bar": entry_bar,
        "is_right_side": is_rs,
        "first_day_right_side": first_day_rs,
        "first_day_right_side_end": first_day_rs_end,
        "warm_to_hot": warm_to_hot,
        "phases": phases,
        "days_since_entry": days_since_entry,
        "gain_since_entry": gain_since_entry,
        "temperatures": temps,
        "temp_codes": temp_codes,
        "boiling": boiling,
        "champagne": champagne,
        "close_danger": close_danger,
        "scores": scores,
        "du": du_list,
        "dd": dd_list,
        "exit_price": exit_price_list,
        "breakout_price": breakout_price_list,
        "vol80": vol80_list,
    }


def calc_vol20_daily(closes: Sequence[float]) -> Optional[float]:
    """近 20 个交易日日对数收益率样本标准差（小数，如 0.018 表示 1.8%）。"""
    if len(closes) < 21:
        return None
    sub = [float(x) for x in closes[-21:]]
    if any(x <= 0 for x in sub):
        return None
    rets = [math.log(sub[i] / sub[i - 1]) for i in range(1, len(sub))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(max(var, 0.0))
