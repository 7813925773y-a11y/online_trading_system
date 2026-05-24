"""
entry_trigger.py — 1h entry trigger detection for 4h setups.

After the 4h system identifies an entry zone (from confluence or harmonic PRZ
or SMC OB), this module watches the 1h chart for a structural confirmation
signal before entering.

Entry trigger hierarchy:
  1. 1h CHoCH in the correct direction WITHIN the 4h zone  → CONFIRMED (strongest)
  2. 1h BOS in the correct direction WITHIN the zone        → ACTIVE (weaker, watch)
  3. 1h OB within the zone                                  → limit order level

Status states:
  CONFIRMED — 1h CHoCH in correct direction at/inside the zone. Enter now.
  ACTIVE    — Price is inside the zone; no CHoCH yet. Watch.
  PENDING   — Price has not yet reached the zone. Set alert and wait.
  MISSED    — Price moved through zone without confirming; zone is broken.
  NO_ZONE   — No 4h entry zone defined. 1h context only.
"""
from __future__ import annotations

import datetime
import math
from typing import Any

from . import smart_money as _smc

BULLISH = 1
BEARISH = -1

ZONE_TOL    = 0.015   # 1.5% — events within this distance of zone edges count
RECENCY_BARS = 48     # 48 1h bars = 2 trading days
DISPLAY_BARS = 72     # 3 trading days shown on 1h chart


def compute(
    bars_1h: list[dict],
    entry_zone_low: float | None,
    entry_zone_high: float | None,
    bias_direction: int,
    swing_length: int = 10,
) -> dict[str, Any]:
    """
    Detect 1h entry triggers within the 4h entry zone.

    Args:
        bars_1h:         1h OHLCV bars (oldest first)
        entry_zone_low:  lower bound of the 4h entry zone (or None)
        entry_zone_high: upper bound of the 4h entry zone (or None)
        bias_direction:  BULLISH (+1) or BEARISH (-1) expected setup direction
        swing_length:    SMC swing pivot size for 1h (default 10)

    Returns:
        {status, triggers, best_trigger, brief, chart_data, smc_1h}
    """
    if len(bars_1h) < swing_length * 2 + 5:
        return _empty()

    # Run 1h SMC
    _, sig_1h = _smc.compute(bars_1h, swing_length=swing_length, internal_length=3)
    cd_1h = sig_1h.pop("chart_data", {})

    current_price = bars_1h[-1]["close"]
    has_zone = (
        entry_zone_low is not None and entry_zone_high is not None
        and not math.isnan(entry_zone_low) and not math.isnan(entry_zone_high)
        and entry_zone_high > entry_zone_low
    )

    if not has_zone:
        status       = "NO_ZONE"
        triggers     = []
        best_trigger = None
    else:
        zone_lo = entry_zone_low
        zone_hi = entry_zone_high
        tol_lo  = zone_lo * (1 - ZONE_TOL)
        tol_hi  = zone_hi * (1 + ZONE_TOL)

        # ── 1. Was the zone recently touched? ─────────────────────────────────
        n = len(bars_1h)
        recent_bars = bars_1h[max(0, n - RECENCY_BARS):]
        zone_touched = any(
            b["high"] >= tol_lo and b["low"] <= tol_hi
            for b in recent_bars
        )

        # ── 2. Find structure events near the zone ─────────────────────────────
        events = sig_1h.get("structure_events", [])
        recent_events = [ev for ev in events if ev["bar_idx"] >= n - RECENCY_BARS]

        # Direction-aligned events within zone tolerance
        aligned_events = [
            ev for ev in recent_events
            if ev["direction"] == bias_direction
            and tol_lo <= ev["price"] <= tol_hi
        ]
        # Wrong-direction events within zone (zone broken)
        broken_events = [
            ev for ev in recent_events
            if ev["direction"] != bias_direction
            and tol_lo <= ev["price"] <= tol_hi
        ]

        choch_confirmed = any(ev["type"] == "CHoCH" for ev in aligned_events)
        zone_broken     = bool(broken_events) and not choch_confirmed

        # ── 3. Build triggers list ─────────────────────────────────────────────
        triggers: list[dict] = []

        for ev in aligned_events:
            triggers.append({
                "type":        f"1h {ev['type']} [{ev['source']}]",
                "direction":   "BULLISH" if ev["direction"] == BULLISH else "BEARISH",
                "price":       ev["price"],
                "time":        ev["time"],
                "bar_idx":     ev["bar_idx"],
                "within_zone": True,
                "is_choch":    ev["type"] == "CHoCH",
                "strength":    3 if ev["type"] == "CHoCH" and ev["source"] == "swing" else
                               2 if ev["type"] == "CHoCH" else 1,
            })

        # 1h OBs aligned with bias that are within/overlapping the zone
        all_obs = sig_1h.get("swing_obs", []) + sig_1h.get("internal_obs", [])
        for ob in all_obs:
            if ob["bias"] != bias_direction:
                continue
            if ob["high"] < tol_lo or ob["low"] > tol_hi:
                continue
            triggers.append({
                "type":        "1h OB",
                "direction":   "BULLISH" if ob["bias"] == BULLISH else "BEARISH",
                "price":       (ob["low"] + ob["high"]) / 2,
                "price_low":   ob["low"],
                "price_high":  ob["high"],
                "time":        ob["time"],
                "within_zone": True,
                "is_choch":    False,
                "strength":    1,
            })

        triggers.sort(key=lambda t: -t["strength"])
        best_trigger = triggers[0] if triggers else None

        # ── 4. Determine status ────────────────────────────────────────────────
        in_zone_now = zone_lo <= current_price <= zone_hi

        if choch_confirmed:
            status = "CONFIRMED"
        elif zone_broken:
            status = "MISSED"
        elif in_zone_now or zone_touched:
            status = "ACTIVE"
        else:
            # Price hasn't reached zone yet
            if bias_direction == BULLISH and current_price > zone_hi:
                status = "PENDING"   # waiting for pullback to demand
            elif bias_direction == BEARISH and current_price < zone_lo:
                status = "PENDING"   # waiting for rally to supply
            else:
                status = "MISSED"    # price already past zone in wrong direction

    brief = _build_brief(
        sig_1h, bars_1h, status, triggers, best_trigger,
        entry_zone_low if has_zone else None,
        entry_zone_high if has_zone else None,
        bias_direction, has_zone,
    )
    chart_data = _build_chart_data(
        bars_1h, sig_1h, cd_1h,
        entry_zone_low if has_zone else None,
        entry_zone_high if has_zone else None,
        status, triggers, bias_direction,
    )

    return {
        "status":       status,
        "triggers":     triggers,
        "best_trigger": best_trigger,
        "brief":        brief,
        "chart_data":   chart_data,
        "smc_1h":       sig_1h,
    }


# ── Brief ─────────────────────────────────────────────────────────────────────

def _ts(unix: int) -> str:
    return datetime.datetime.fromtimestamp(unix).strftime("%Y-%m-%d %H:%M")


def _build_brief(
    sig_1h: dict,
    bars_1h: list[dict],
    status: str,
    triggers: list[dict],
    best: dict | None,
    zone_lo: float | None,
    zone_hi: float | None,
    bias: int,
    has_zone: bool,
) -> str:
    trend_s = {1: "BULLISH ▲", -1: "BEARISH ▼", 0: "UNSET —"}
    bias_s  = "BULLISH" if bias == BULLISH else "BEARISH" if bias == BEARISH else "NEUTRAL"

    lines = ["ENTRY TRIGGER — 1h Chart"]

    if has_zone:
        lines.append(f"4h Entry Zone:  ${zone_lo:.2f} – ${zone_hi:.2f}  |  Bias: {bias_s}")
    else:
        lines.append(f"No 4h entry zone defined  |  Bias: {bias_s}")

    STATUS_ICON = {
        "CONFIRMED": "✓ CONFIRMED",
        "PENDING":   "○ PENDING",
        "ACTIVE":    "◎ IN ZONE — awaiting trigger",
        "MISSED":    "✗ MISSED — zone broken",
        "NO_ZONE":   "— NO ZONE",
    }
    lines += ["", f"Status: {STATUS_ICON.get(status, status)}"]

    if status == "CONFIRMED" and best:
        lines += [
            f"  → {best['type']} {best['direction']} at ${best['price']:.2f}"
            + (f"  ({_ts(best['time'])})" if best.get("time") else ""),
            "  → Price reached 4h zone and 1h structure reversed. Confirmation complete.",
            "  → ACTION: Enter at market or limit near CHoCH level.",
        ]
        ob_ts = [t for t in triggers if t.get("type") == "1h OB"]
        if ob_ts:
            ob = ob_ts[0]
            lines.append(
                f"  → Limit-order entry: 1h OB at ${ob.get('price_low',ob['price']):.2f}"
                f"–${ob.get('price_high',ob['price']):.2f}"
            )

    elif status == "ACTIVE":
        lines += [
            f"  → Price is INSIDE the 4h zone (${zone_lo:.2f}–${zone_hi:.2f}). No CHoCH yet.",
            f"  → ACTION: Wait for 1h Bullish CHoCH (if BULLISH) / Bearish CHoCH (if BEARISH).",
            "  → Do NOT enter without CHoCH confirmation — aggressive limit only at OB.",
        ]
        ob_ts = [t for t in triggers if t.get("type") == "1h OB"]
        if ob_ts:
            ob = ob_ts[0]
            lines.append(
                f"  → Aggressive limit: 1h OB at"
                f" ${ob.get('price_low',ob['price']):.2f}–${ob.get('price_high',ob['price']):.2f}"
            )

    elif status == "PENDING":
        if bias == BULLISH:
            lines.append(f"  → Price has not pulled back to demand zone ${zone_lo:.2f}–${zone_hi:.2f}.")
            lines.append(f"  → Set alert at ${zone_hi:.2f} (zone upper bound).")
        else:
            lines.append(f"  → Price has not rallied to supply zone ${zone_lo:.2f}–${zone_hi:.2f}.")
            lines.append(f"  → Set alert at ${zone_lo:.2f} (zone lower bound).")
        lines.append("  → ACTION: Wait. Do not enter prematurely.")

    elif status == "MISSED":
        lines += [
            f"  → Price moved THROUGH the 4h zone without a confirming {bias_s} CHoCH.",
            "  → The entry opportunity has passed. Re-assess 4h structure.",
            "  → ACTION: Stand aside. Wait for a new 4h structure event before re-entering.",
        ]

    elif status == "NO_ZONE":
        lines += [
            "  → No clear 4h entry zone (no harmonic PRZ or confirmed SMC OB).",
            "  → 1h context provided for structural awareness only.",
        ]

    # 1h SMC context
    lines += [
        "",
        "1h SMC Context:",
        f"  Swing trend:    {trend_s.get(sig_1h.get('swing_trend',0), '—')}",
        f"  Internal trend: {trend_s.get(sig_1h.get('internal_trend',0), '—')}",
        f"  Zone:           {sig_1h.get('zone', '—')}",
    ]
    recent_evs = sig_1h.get("structure_events", [])[-4:]
    if recent_evs:
        lines.append("  Recent 1h events (newest last):")
        for ev in recent_evs:
            d = "▲" if ev["direction"] == BULLISH else "▼"
            lines.append(
                f"    {ev['type']} {d}  ${ev['price']:.2f}"
                f"  [{ev['source']}]  {_ts(ev['time'])}"
            )

    return "\n".join(lines)


# ── Chart data ────────────────────────────────────────────────────────────────

def _build_chart_data(
    bars_1h: list[dict],
    sig_1h: dict,
    cd_1h: dict,
    zone_lo: float | None,
    zone_hi: float | None,
    status: str,
    triggers: list[dict],
    bias: int,
) -> dict:
    n = len(bars_1h)
    start = max(0, n - DISPLAY_BARS)
    rb = bars_1h[start:]
    start_time = rb[0]["time"] if rb else 0

    chart_bars = []
    for b in rb:
        up  = b["close"] >= b["open"]
        col = "#26a69a" if up else "#ef5350"
        chart_bars.append({
            "time": b["time"], "open": b["open"],
            "high": b["high"], "low": b["low"], "close": b["close"],
            "color": col, "wickColor": col, "borderColor": col,
        })

    # 1h BOS/CHoCH markers
    markers = []
    for ev in sig_1h.get("structure_events", []):
        if ev["time"] < start_time:
            continue
        bull = ev["direction"] == BULLISH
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

    # Price lines: 4h zone boundaries
    price_lines = []
    if zone_lo is not None and zone_hi is not None:
        zone_col = (
            "#ffeb3b" if status == "CONFIRMED" else
            "#ff9800" if status == "ACTIVE" else
            "#6b7280"
        )
        price_lines = [
            {"price": zone_hi, "color": zone_col, "width": 2, "style": 2,
             "label": f"4h Zone Top  [{status}]"},
            {"price": zone_lo, "color": zone_col, "width": 2, "style": 2,
             "label": "4h Zone Bot"},
        ]

    # Zones: 4h entry band + 1h OBs inside zone
    zones = []
    if zone_lo is not None and zone_hi is not None:
        fill = (
            "rgba(255,235,59,0.10)" if status == "CONFIRMED" else
            "rgba(255,152,0,0.08)" if status == "ACTIVE" else
            "rgba(107,114,128,0.06)"
        )
        border = (
            "#ffeb3b" if status == "CONFIRMED" else
            "#ff9800" if status == "ACTIVE" else
            "#6b7280"
        )
        zones.append({
            "top": zone_hi, "bottom": zone_lo,
            "from_time": start_time,
            "color": fill,
            "border_color": border,
            "label": f"4h Zone [{status}]",
        })

    # 1h OBs aligned with bias, within zone
    for ob in sig_1h.get("swing_obs", []) + sig_1h.get("internal_obs", []):
        if ob["bias"] != bias:
            continue
        if ob.get("time", 0) < start_time:
            continue
        if zone_lo is not None and (ob["high"] < zone_lo or ob["low"] > zone_hi):
            continue
        bull = ob["bias"] == BULLISH
        zones.append({
            "top": ob["high"], "bottom": ob["low"],
            "from_time": ob["time"],
            "color":        "rgba(38,166,154,0.25)" if bull else "rgba(239,83,80,0.25)",
            "border_color": "rgba(38,166,154,0.7)"  if bull else "rgba(239,83,80,0.7)",
            "label": "1h OB",
        })

    markers.sort(key=lambda m: m["time"])

    return {
        "bars":        chart_bars,
        "markers":     markers,
        "price_lines": price_lines,
        "zones":       zones,
        "summary": {
            "status":     status,
            "zone_low":   zone_lo,
            "zone_high":  zone_hi,
            "bias":       "BULLISH" if bias == BULLISH else "BEARISH",
        },
    }


def _empty() -> dict:
    return {
        "status":       "NO_ZONE",
        "triggers":     [],
        "best_trigger": None,
        "brief":        "ENTRY TRIGGER — 1h Chart\nInsufficient bars for analysis.",
        "chart_data":   {"bars": [], "markers": [], "price_lines": [], "zones": [],
                         "summary": {}},
        "smc_1h":       {},
    }
