"""
smart_money.py — Smart Money Concepts (SMC) Python translation of LuxAlgo Pine Script v5.

Detects:
  - Swing & internal market structure (BOS / CHoCH)
  - Active order blocks (bullish & bearish)
  - Fair Value Gaps (FVG)
  - Trailing swing extremes (Strong/Weak High and Low)
  - Premium / Discount / Equilibrium zone

Designed to run against OHLCV bars fetched from TradingView MCP (4h timeframe).
"""
from __future__ import annotations

import datetime
import math
import statistics
from typing import Any

# ── Constants ─────────────────────────────────────────────────────────────────
BULLISH = 1
BEARISH = -1
BULLISH_LEG = 1  # Pine: BULLISH_LEG = 0 — but we use 1 to differentiate cleanly
BEARISH_LEG = 0


# ── ATR ───────────────────────────────────────────────────────────────────────

def _atr_wilder(bars: list[dict], period: int = 14) -> list[float]:
    n = len(bars)
    tr = [0.0] * n
    atr = [0.0] * n
    for i in range(n):
        h, l = bars[i]["high"], bars[i]["low"]
        pc = bars[i - 1]["close"] if i > 0 else bars[i]["close"]
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
    if n >= period:
        atr[period - 1] = sum(tr[:period]) / period
        for i in range(period, n):
            atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period
    # Forward-fill from first valid value
    first = next((atr[i] for i in range(n) if atr[i] > 0), 1.0)
    for i in range(n):
        if atr[i] == 0:
            atr[i] = first if i == 0 else atr[i - 1]
    return atr


# ── Leg detection (Pine: leg(size)) ───────────────────────────────────────────

def _compute_leg_series(highs: list[float], lows: list[float], size: int) -> list[int]:
    """
    At each bar i, check if a pivot occurred at i-size:
      pivot high: highs[i-size] > max(highs[i-size+1 : i+1])  → BEARISH_LEG
      pivot low:  lows[i-size]  < min(lows[i-size+1 : i+1])   → BULLISH_LEG
    Returns the cumulative `var leg` state at each bar (carries previous when no new pivot).
    """
    n = len(highs)
    legs = [BEARISH_LEG] * n
    for i in range(n):
        if i >= size:
            pi = i - size
            right_h = highs[pi + 1: i + 1]
            right_l = lows[pi + 1: i + 1]
            if right_h:
                if highs[pi] > max(right_h):
                    legs[i] = BEARISH_LEG
                    continue
                if lows[pi] < min(right_l):
                    legs[i] = BULLISH_LEG
                    continue
        legs[i] = legs[i - 1] if i > 0 else BEARISH_LEG
    return legs


# ── Order block helpers ────────────────────────────────────────────────────────

def _store_order_block(
    ob_list: list[dict],
    pivot_bar_idx: int,
    current_bar_idx: int,
    parsed_highs: list[float],
    parsed_lows: list[float],
    times: list[int],
    bias: int,
    max_obs: int = 20,
) -> None:
    """Append order block using the most extreme parsed bar between pivot and breakout."""
    start = max(0, pivot_bar_idx)
    end = min(current_bar_idx + 1, len(parsed_highs))
    if start >= end:
        return

    if bias == BEARISH:
        # Bearish OB: find bar with highest parsedHigh in range
        segment = parsed_highs[start:end]
        rel_idx = segment.index(max(segment))
    else:
        # Bullish OB: find bar with lowest parsedLow in range
        segment = parsed_lows[start:end]
        rel_idx = segment.index(min(segment))

    abs_idx = start + rel_idx
    ob_list.insert(0, {
        "high": parsed_highs[abs_idx],
        "low": parsed_lows[abs_idx],
        "time": times[abs_idx],
        "bar_idx": abs_idx,
        "bias": bias,
        "active": True,
    })
    # Keep only the most recent max_obs
    while len(ob_list) > max_obs:
        ob_list.pop()


def _delete_mitigated_obs(
    ob_list: list[dict],
    current_high: float,
    current_low: float,
    mitigation: str = "HIGHLOW",
) -> None:
    """Mark mitigated order blocks inactive."""
    for ob in ob_list:
        if not ob["active"]:
            continue
        if ob["bias"] == BEARISH:
            src = current_high if mitigation == "HIGHLOW" else (current_high + current_low) / 2
            if src > ob["high"]:
                ob["active"] = False
        else:
            src = current_low if mitigation == "HIGHLOW" else (current_high + current_low) / 2
            if src < ob["low"]:
                ob["active"] = False


# ── Main compute ───────────────────────────────────────────────────────────────

def compute(
    bars: list[dict],
    swing_length: int = 50,
    internal_length: int = 5,
    atr_period: int = 200,
) -> dict[str, Any]:
    """
    Run the full SMC pipeline on OHLCV bars.
    Returns a structured signal dict and a text brief.

    bars: list of {open, high, low, close, time} dicts, oldest first.
    """
    n = len(bars)
    if n < max(swing_length, internal_length) * 2 + 5:
        return _empty_result(bars)

    highs  = [b["high"]  for b in bars]
    lows   = [b["low"]   for b in bars]
    closes = [b["close"] for b in bars]
    times  = [b["time"]  for b in bars]

    atr200 = _atr_wilder(bars, min(atr_period, n))

    # Parsed high/low (filter high-volatility spike bars for OB detection)
    parsed_highs: list[float] = []
    parsed_lows:  list[float] = []
    for i, b in enumerate(bars):
        atr_v = atr200[i] or 1.0
        high_vol = (b["high"] - b["low"]) >= 2.0 * atr_v
        parsed_highs.append(b["low"]  if high_vol else b["high"])
        parsed_lows.append( b["high"] if high_vol else b["low"])

    # Pre-compute leg series for both swing and internal window
    swing_legs    = _compute_leg_series(highs, lows, swing_length)
    internal_legs = _compute_leg_series(highs, lows, internal_length)

    # ── State ─────────────────────────────────────────────────────────────────
    # Each pivot: {level, bar_idx, time, crossed, last_level}
    def _empty_pivot():
        return {"level": float("nan"), "bar_idx": 0, "time": 0,
                "crossed": False, "last_level": float("nan")}

    swing_high    = _empty_pivot()
    swing_low     = _empty_pivot()
    internal_high = _empty_pivot()
    internal_low  = _empty_pivot()

    swing_trend    = 0   # 0 = unset, BULLISH = 1, BEARISH = -1
    internal_trend = 0

    swing_obs    : list[dict] = []
    internal_obs : list[dict] = []
    fvgs         : list[dict] = []
    structure_events : list[dict] = []

    # Trailing extremes (initialized at first bar)
    trailing_top         = highs[0]
    trailing_bottom      = lows[0]
    trailing_top_time    = times[0]
    trailing_bottom_time = times[0]

    # ── Bar-by-bar simulation ─────────────────────────────────────────────────
    for i in range(n):
        close = closes[i]
        atr_v = atr200[i] or 1.0

        # ── 1. Update swing pivots ───────────────────────────────────────────
        if i > 0:
            leg_change = swing_legs[i] - swing_legs[i - 1]
            pivot_idx  = i - swing_length

            if leg_change == -1 and pivot_idx >= 0:
                # Leg went BULLISH→BEARISH → new pivot HIGH at pivot_idx
                swing_high["last_level"] = swing_high["level"]
                swing_high["level"]      = highs[pivot_idx]
                swing_high["bar_idx"]    = pivot_idx
                swing_high["time"]       = times[pivot_idx]
                swing_high["crossed"]    = False
                trailing_top      = max(trailing_top, highs[pivot_idx])
                trailing_top_time = times[pivot_idx] if trailing_top == highs[pivot_idx] else trailing_top_time

            elif leg_change == 1 and pivot_idx >= 0:
                # Leg went BEARISH→BULLISH → new pivot LOW at pivot_idx
                swing_low["last_level"] = swing_low["level"]
                swing_low["level"]      = lows[pivot_idx]
                swing_low["bar_idx"]    = pivot_idx
                swing_low["time"]       = times[pivot_idx]
                swing_low["crossed"]    = False
                trailing_bottom      = min(trailing_bottom, lows[pivot_idx])
                trailing_bottom_time = times[pivot_idx] if trailing_bottom == lows[pivot_idx] else trailing_bottom_time

        # ── 2. Update internal pivots ────────────────────────────────────────
        if i > 0:
            ileg_change = internal_legs[i] - internal_legs[i - 1]
            ipivot_idx  = i - internal_length

            if ileg_change == -1 and ipivot_idx >= 0:
                internal_high["last_level"] = internal_high["level"]
                internal_high["level"]      = highs[ipivot_idx]
                internal_high["bar_idx"]    = ipivot_idx
                internal_high["time"]       = times[ipivot_idx]
                internal_high["crossed"]    = False

            elif ileg_change == 1 and ipivot_idx >= 0:
                internal_low["last_level"] = internal_low["level"]
                internal_low["level"]      = lows[ipivot_idx]
                internal_low["bar_idx"]    = ipivot_idx
                internal_low["time"]       = times[ipivot_idx]
                internal_low["crossed"]    = False

        # ── 3. Update trailing extremes (continuous max/min) ─────────────────
        if highs[i] > trailing_top:
            trailing_top      = highs[i]
            trailing_top_time = times[i]
        if lows[i] < trailing_bottom:
            trailing_bottom      = lows[i]
            trailing_bottom_time = times[i]

        # ── 4. Swing structure crossover detection ───────────────────────────
        if i > 0:
            prev_close = closes[i - 1]

            # Bullish crossover of swing_high → BOS or CHoCH up
            if not math.isnan(swing_high["level"]) and not swing_high["crossed"]:
                if prev_close <= swing_high["level"] < close:
                    ev_type = "CHoCH" if swing_trend == BEARISH else "BOS"
                    swing_high["crossed"] = True
                    swing_trend = BULLISH
                    structure_events.append({
                        "type": ev_type, "direction": BULLISH,
                        "price": swing_high["level"],
                        "bar_idx": i, "time": times[i], "source": "swing",
                    })
                    _store_order_block(
                        swing_obs, swing_high["bar_idx"], i,
                        parsed_highs, parsed_lows, times, BULLISH
                    )

            # Bearish crossunder of swing_low → BOS or CHoCH down
            if not math.isnan(swing_low["level"]) and not swing_low["crossed"]:
                if prev_close >= swing_low["level"] > close:
                    ev_type = "CHoCH" if swing_trend == BULLISH else "BOS"
                    swing_low["crossed"] = True
                    swing_trend = BEARISH
                    structure_events.append({
                        "type": ev_type, "direction": BEARISH,
                        "price": swing_low["level"],
                        "bar_idx": i, "time": times[i], "source": "swing",
                    })
                    _store_order_block(
                        swing_obs, swing_low["bar_idx"], i,
                        parsed_highs, parsed_lows, times, BEARISH
                    )

        # ── 5. Internal structure crossover detection ────────────────────────
        if i > 0:
            prev_close = closes[i - 1]

            # Bullish crossover of internal_high (must differ from swing_high)
            if (not math.isnan(internal_high["level"])
                    and not internal_high["crossed"]
                    and internal_high["level"] != swing_high.get("level", float("nan"))):
                if prev_close <= internal_high["level"] < close:
                    ev_type = "CHoCH" if internal_trend == BEARISH else "BOS"
                    internal_high["crossed"] = True
                    internal_trend = BULLISH
                    structure_events.append({
                        "type": ev_type, "direction": BULLISH,
                        "price": internal_high["level"],
                        "bar_idx": i, "time": times[i], "source": "internal",
                    })
                    _store_order_block(
                        internal_obs, internal_high["bar_idx"], i,
                        parsed_highs, parsed_lows, times, BULLISH
                    )

            # Bearish crossunder of internal_low
            if (not math.isnan(internal_low["level"])
                    and not internal_low["crossed"]
                    and internal_low["level"] != swing_low.get("level", float("nan"))):
                if prev_close >= internal_low["level"] > close:
                    ev_type = "CHoCH" if internal_trend == BULLISH else "BOS"
                    internal_low["crossed"] = True
                    internal_trend = BEARISH
                    structure_events.append({
                        "type": ev_type, "direction": BEARISH,
                        "price": internal_low["level"],
                        "bar_idx": i, "time": times[i], "source": "internal",
                    })
                    _store_order_block(
                        internal_obs, internal_low["bar_idx"], i,
                        parsed_highs, parsed_lows, times, BEARISH
                    )

        # ── 6. Fair Value Gaps ───────────────────────────────────────────────
        if i >= 2:
            # Bullish FVG: gap up (current low > 2-bars-ago high)
            if lows[i] > highs[i - 2] and closes[i - 1] > highs[i - 2]:
                fvgs.append({
                    "bias": BULLISH,
                    "top": lows[i],
                    "bottom": highs[i - 2],
                    "mid": (lows[i] + highs[i - 2]) / 2,
                    "start_time": times[i - 2],
                    "bar_idx": i,
                    "active": True,
                })
            # Bearish FVG: gap down (current high < 2-bars-ago low)
            elif highs[i] < lows[i - 2] and closes[i - 1] < lows[i - 2]:
                fvgs.append({
                    "bias": BEARISH,
                    "top": lows[i - 2],
                    "bottom": highs[i],
                    "mid": (lows[i - 2] + highs[i]) / 2,
                    "start_time": times[i - 2],
                    "bar_idx": i,
                    "active": True,
                })

        # ── 7. Delete mitigated FVGs ─────────────────────────────────────────
        for fvg in fvgs:
            if not fvg["active"]:
                continue
            if fvg["bias"] == BULLISH and lows[i] < fvg["bottom"]:
                fvg["active"] = False
            elif fvg["bias"] == BEARISH and highs[i] > fvg["top"]:
                fvg["active"] = False

        # ── 8. Delete mitigated order blocks ─────────────────────────────────
        _delete_mitigated_obs(swing_obs, highs[i], lows[i])
        _delete_mitigated_obs(internal_obs, highs[i], lows[i])

    # ── Post-processing ───────────────────────────────────────────────────────
    current_price = closes[-1]
    active_swing_obs    = [ob for ob in swing_obs    if ob["active"]][:5]
    active_internal_obs = [ob for ob in internal_obs if ob["active"]][:5]
    active_fvgs         = [f  for f  in fvgs         if f["active"]][-8:]
    recent_events       = structure_events[-10:]

    # Premium / Discount / Equilibrium
    rng = trailing_top - trailing_bottom
    if rng > 0:
        price_pct = (current_price - trailing_bottom) / rng
    else:
        price_pct = 0.5

    if price_pct > 0.75:
        zone = "PREMIUM"
    elif price_pct < 0.25:
        zone = "DISCOUNT"
    elif 0.45 <= price_pct <= 0.55:
        zone = "EQUILIBRIUM"
    else:
        zone = "NEUTRAL"

    # Strong / Weak label
    strong_high_label = "Strong High" if swing_trend == BEARISH else "Weak High"
    strong_low_label  = "Strong Low"  if swing_trend == BULLISH  else "Weak Low"

    signal_dict = {
        "indicator":        "SMC",
        "swing_trend":      swing_trend,
        "internal_trend":   internal_trend,
        "structure_events": recent_events,
        "swing_obs":        active_swing_obs,
        "internal_obs":     active_internal_obs,
        "active_fvgs":      active_fvgs,
        "trailing_top":     trailing_top,
        "trailing_bottom":  trailing_bottom,
        "trailing_top_time":    trailing_top_time,
        "trailing_bottom_time": trailing_bottom_time,
        "strong_high_label":    strong_high_label,
        "strong_low_label":     strong_low_label,
        "zone":             zone,
        "price_pct":        round(price_pct, 3),
        "current_price":    current_price,
    }

    brief = _build_brief(signal_dict, bars)
    signal_dict["signal"]     = _overall_signal(swing_trend, internal_trend, zone, active_fvgs)
    signal_dict["reasons"]    = _build_reasons(signal_dict)
    signal_dict["key_values"] = _key_values(signal_dict)
    signal_dict["chart_data"] = _build_chart_data(bars, signal_dict)
    return brief, signal_dict


# ── Brief builder ──────────────────────────────────────────────────────────────

def _ts(unix: int) -> str:
    return datetime.datetime.fromtimestamp(unix).strftime("%Y-%m-%d %H:%M")


def _trend_str(t: int) -> str:
    return "BULLISH ▲" if t == BULLISH else ("BEARISH ▼" if t == BEARISH else "UNSET —")


def _overall_signal(swing: int, internal: int, zone: str, fvgs: list) -> str:
    if swing == BULLISH and internal == BULLISH:
        return "BULLISH"
    if swing == BEARISH and internal == BEARISH:
        return "BEARISH"
    if swing == BULLISH and zone == "DISCOUNT":
        return "BULLISH"
    if swing == BEARISH and zone == "PREMIUM":
        return "BEARISH"
    return "NEUTRAL"


def _build_reasons(sig: dict) -> list[str]:
    reasons = []
    st = _trend_str(sig["swing_trend"])
    it = _trend_str(sig["internal_trend"])
    reasons.append(f"Swing trend: {st}  |  Internal trend: {it}")
    reasons.append(f"Price zone: {sig['zone']} (position {sig['price_pct']*100:.1f}% of range)")
    if sig["structure_events"]:
        last = sig["structure_events"][-1]
        d = "▲" if last["direction"] == BULLISH else "▼"
        reasons.append(
            f"Last structure: {last['type']} {d} @ ${last['price']:.2f}  [{last['source']}]"
            f"  ({_ts(last['time'])})"
        )
    if sig["swing_obs"]:
        ob = sig["swing_obs"][0]
        d  = "Bullish" if ob["bias"] == BULLISH else "Bearish"
        reasons.append(f"Active swing OB: {d} ${ob['low']:.2f}–${ob['high']:.2f}")
    if sig["active_fvgs"]:
        fvg = sig["active_fvgs"][-1]
        d   = "Bullish" if fvg["bias"] == BULLISH else "Bearish"
        reasons.append(f"Active FVG: {d} ${fvg['bottom']:.2f}–${fvg['top']:.2f}")
    return reasons


def _key_values(sig: dict) -> dict:
    kv = {
        "Swing Trend":    _trend_str(sig["swing_trend"]),
        "Internal Trend": _trend_str(sig["internal_trend"]),
        "Zone":           sig["zone"],
        "Strong High":    f"${sig['trailing_top']:.2f}  ({sig['strong_high_label']})",
        "Strong Low":     f"${sig['trailing_bottom']:.2f}  ({sig['strong_low_label']})",
        "Active Swing OBs":    str(len(sig["swing_obs"])),
        "Active Internal OBs": str(len(sig["internal_obs"])),
        "Active FVGs":         str(len(sig["active_fvgs"])),
    }
    if sig["structure_events"]:
        last = sig["structure_events"][-1]
        d    = "▲" if last["direction"] == BULLISH else "▼"
        kv["Last Structure"] = f"{last['type']} {d} ${last['price']:.2f}"
    return kv


def _build_brief(sig: dict, bars: list) -> str:
    lines: list[str] = []

    lines += [
        "SMC — Smart Money Concepts (computed from OHLCV)",
        f"Current bar: {_ts(bars[-1]['time'])}  close=${bars[-1]['close']:.2f}",
        "",
    ]

    # Trend
    lines += [
        "── Trend ──",
        f"  Swing  (length-50):    {_trend_str(sig['swing_trend'])}",
        f"  Internal (length-5):   {_trend_str(sig['internal_trend'])}",
        "",
    ]

    # Structure events
    lines.append("── Recent Structure Events (newest last) ──")
    if sig["structure_events"]:
        for ev in sig["structure_events"][-6:]:
            d     = "▲" if ev["direction"] == BULLISH else "▼"
            scope = ev["source"].upper()
            lines.append(
                f"  [{_ts(ev['time'])}] {ev['type']} {d}  ${ev['price']:.2f}  [{scope}]"
            )
    else:
        lines.append("  None detected in lookback window.")
    lines.append("")

    # Order blocks
    def _ob_lines(obs: list, label: str) -> None:
        lines.append(f"── {label} Order Blocks ──")
        if obs:
            for ob in obs:
                d = "Bullish ▲" if ob["bias"] == BULLISH else "Bearish ▼"
                lines.append(
                    f"  {d}  ${ob['low']:.2f} – ${ob['high']:.2f}  "
                    f"({_ts(ob['time'])})"
                )
        else:
            lines.append("  No active OBs.")
        lines.append("")

    _ob_lines(sig["swing_obs"],    "Swing")
    _ob_lines(sig["internal_obs"], "Internal")

    # FVGs
    lines.append("── Active Fair Value Gaps ──")
    if sig["active_fvgs"]:
        for fvg in sig["active_fvgs"]:
            d   = "Bullish ▲" if fvg["bias"] == BULLISH else "Bearish ▼"
            cur = sig["current_price"]
            in_gap = fvg["bottom"] <= cur <= fvg["top"]
            status = " ← PRICE IN GAP" if in_gap else ""
            lines.append(
                f"  {d}  ${fvg['bottom']:.2f} – ${fvg['top']:.2f}  "
                f"mid=${fvg['mid']:.2f}{status}"
            )
    else:
        lines.append("  No active FVGs.")
    lines.append("")

    # Trailing extremes
    lines += [
        "── Swing Extremes ──",
        f"  {sig['strong_high_label']:12s}  ${sig['trailing_top']:.2f}"
        f"  ({_ts(sig['trailing_top_time'])})",
        f"  {sig['strong_low_label']:12s}  ${sig['trailing_bottom']:.2f}"
        f"  ({_ts(sig['trailing_bottom_time'])})",
        "",
    ]

    # Premium / Discount
    pct = sig["price_pct"] * 100
    lines += [
        "── Premium / Discount Zone ──",
        f"  Current price: ${sig['current_price']:.2f}",
        f"  Position in range: {pct:.1f}%  →  {sig['zone']}",
        "  (>75% = PREMIUM / sell zone; <25% = DISCOUNT / buy zone; ~50% = EQUILIBRIUM)",
    ]

    return "\n".join(lines)


def _build_chart_data(bars: list[dict], sig: dict, display_count: int = 100) -> dict:
    """Build chart_data dict for lightweight-charts rendering."""
    n = len(bars)
    start = max(0, n - display_count)
    rb = bars[start:]
    start_time = rb[0]["time"] if rb else 0
    end_time   = rb[-1]["time"] if rb else 0

    chart_bars = []
    for b in rb:
        up  = b["close"] >= b["open"]
        col = "#26a69a" if up else "#ef5350"
        chart_bars.append({
            "time": b["time"], "open": b["open"],
            "high": b["high"], "low": b["low"], "close": b["close"],
            "color": col, "wickColor": col, "borderColor": col,
        })

    # BOS / CHoCH markers
    markers: list[dict] = []
    for ev in sig.get("structure_events", []):
        if ev["time"] < start_time:
            continue
        bull     = ev["direction"] == BULLISH
        is_choch = ev["type"] == "CHoCH"
        color = ("#ffeb3b" if bull else "#ff9800") if is_choch else ("#26a69a" if bull else "#ef5350")
        markers.append({
            "time":     ev["time"],
            "position": "belowBar" if bull else "aboveBar",
            "color":    color,
            "shape":    "arrowUp" if bull else "arrowDown",
            "text":     ev["type"],
            "size":     1.8 if is_choch else 1.2,
        })

    # Horizontal price lines: Strong/Weak High and Low
    price_lines: list[dict] = []
    if not math.isnan(sig.get("trailing_top", float("nan"))):
        price_lines.append({
            "price": sig["trailing_top"],
            "color": "#ef5350",
            "width": 1,
            "style": 2,
            "label": sig.get("strong_high_label", "Strong High"),
        })
    if not math.isnan(sig.get("trailing_bottom", float("nan"))):
        price_lines.append({
            "price": sig["trailing_bottom"],
            "color": "#26a69a",
            "width": 1,
            "style": 2,
            "label": sig.get("strong_low_label", "Strong Low"),
        })

    # Zone rectangles: OBs + FVGs
    zones: list[dict] = []
    for ob in sig.get("swing_obs", []) + sig.get("internal_obs", []):
        if ob.get("time", 0) < start_time:
            continue
        bull = ob["bias"] == BULLISH
        zones.append({
            "type":         "ob",
            "bias":         "bullish" if bull else "bearish",
            "top":          ob["high"],
            "bottom":       ob["low"],
            "from_time":    ob["time"],
            "to_time":      end_time,
            "color":        "rgba(38,166,154,0.18)" if bull else "rgba(239,83,80,0.18)",
            "border_color": "rgba(38,166,154,0.65)" if bull else "rgba(239,83,80,0.65)",
            "label":        f"{'Bull' if bull else 'Bear'} OB",
        })

    for fvg in sig.get("active_fvgs", []):
        if fvg.get("start_time", 0) < start_time:
            continue
        bull = fvg["bias"] == BULLISH
        zones.append({
            "type":         "fvg",
            "bias":         "bullish" if bull else "bearish",
            "top":          fvg["top"],
            "bottom":       fvg["bottom"],
            "from_time":    fvg["start_time"],
            "to_time":      end_time,
            "color":        "rgba(38,166,154,0.10)" if bull else "rgba(239,83,80,0.10)",
            "border_color": "rgba(38,166,154,0.40)" if bull else "rgba(239,83,80,0.40)",
            "label":        f"{'Bull' if bull else 'Bear'} FVG",
        })

    summary = {
        "signal":               sig.get("signal", "NEUTRAL"),
        "zone":                 sig.get("zone", "UNKNOWN"),
        "swing_trend":          sig.get("swing_trend", 0),
        "internal_trend":       sig.get("internal_trend", 0),
        "structure_event_count": len(sig.get("structure_events", [])),
        "active_ob_count":      len(sig.get("swing_obs", [])) + len(sig.get("internal_obs", [])),
        "active_fvg_count":     len(sig.get("active_fvgs", [])),
        "strong_high":          sig.get("trailing_top"),
        "strong_low":           sig.get("trailing_bottom"),
    }

    markers.sort(key=lambda m: m["time"])
    return {
        "bars":        chart_bars,
        "markers":     markers,
        "price_lines": price_lines,
        "zones":       zones,
        "summary":     summary,
    }


def _empty_result(bars: list) -> tuple[str, dict]:
    brief = "SMC — insufficient bars for analysis."
    sig = {
        "indicator": "SMC", "signal": "NEUTRAL",
        "reasons": ["Insufficient bars."], "key_values": {},
        "swing_trend": 0, "internal_trend": 0,
        "structure_events": [], "swing_obs": [], "internal_obs": [],
        "active_fvgs": [], "zone": "UNKNOWN",
        "trailing_top": float("nan"), "trailing_bottom": float("nan"),
        "trailing_top_time": 0, "trailing_bottom_time": 0,
        "strong_high_label": "Strong High", "strong_low_label": "Strong Low",
        "chart_data": {"bars": [], "markers": [], "price_lines": [], "zones": [], "summary": {}},
    }
    return brief, sig


# ── Entry point for tv_data.py ────────────────────────────────────────────────

def build_brief_from_ohlcv(bars: list[dict], swing_length: int = 50) -> tuple[str, dict]:
    """Returns (brief_text, signal_dict). Matches the calling convention used in tv_data.py."""
    return compute(bars, swing_length=swing_length)
