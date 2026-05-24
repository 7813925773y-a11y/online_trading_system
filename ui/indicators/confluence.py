"""
confluence.py — Detect price-zone overlaps between Harmonic PRZ zones and
SMC 4h Order Blocks / Fair Value Gaps.

A confluence zone exists when a harmonic PRZ price range overlaps with an
active SMC zone (OB or FVG) on the same timeframe.

Quality ranking:
  PRZ ∩ Swing OB   → HIGH   (score 3) — both swing-level structures agree
  PRZ ∩ Internal OB → MEDIUM (score 2) — one swing, one intrabar structure
  PRZ ∩ FVG         → LOW    (score 1) — imbalance overlap, weaker but notable

Direction alignment:
  A bullish PRZ overlapping a bullish OB = aligned   (+weight)
  A bullish PRZ overlapping a bearish OB = conflict  (flagged, lower weight)
"""
from __future__ import annotations

BULLISH = 1
BEARISH = -1


def _overlap(lo1: float, hi1: float, lo2: float, hi2: float) -> tuple[float, float] | None:
    lo = max(lo1, lo2)
    hi = min(hi1, hi2)
    return (lo, hi) if lo <= hi else None


def compute_confluence(
    smc_sig: dict,
    harmonic_chart_data: dict,
) -> dict:
    """
    Identify price-zone confluences between harmonic PRZ zones and SMC zones.

    Args:
        smc_sig:              signal dict from smart_money.compute() (post-signal field set)
        harmonic_chart_data:  chart_data dict from harmonic.chart_data() (has prz_zones)

    Returns:
        {
          zones:          list[dict]   — all overlapping zones, sorted by priority
          has_confluence: bool         — True if any direction-aligned overlap exists
          best_zone:      dict | None  — highest-priority zone
          brief:          str          — formatted text for crew context
        }
    """
    prz_zones    = harmonic_chart_data.get("prz_zones", [])
    swing_obs    = [ob for ob in smc_sig.get("swing_obs", [])    if ob.get("active", True)]
    internal_obs = [ob for ob in smc_sig.get("internal_obs", []) if ob.get("active", True)]
    fvgs         = [f  for f  in smc_sig.get("active_fvgs", [])  if f.get("active", True)]

    zones: list[dict] = []

    for prz in prz_zones:
        p_lo, p_hi = prz["bot"], prz["top"]
        bull_prz   = prz.get("bullish", True)
        pat_name   = prz.get("pattern", "")

        # ── PRZ ∩ Swing OB ────────────────────────────────────────────────────
        for ob in swing_obs:
            ovl = _overlap(p_lo, p_hi, ob["low"], ob["high"])
            if not ovl:
                continue
            bull_ob = ob["bias"] == BULLISH
            aligned = bull_prz == bull_ob
            zones.append({
                "type":         "PRZ × Swing OB",
                "direction":    "BULLISH" if bull_prz else "BEARISH",
                "aligned":      aligned,
                "quality":      "HIGH"     if aligned else "CONFLICT",
                "score":        3          if aligned else 1,
                "low":          ovl[0],
                "high":         ovl[1],
                "mid":          (ovl[0] + ovl[1]) / 2,
                "pattern":      pat_name,
                "from_time":    ob.get("time", 0),
                "color":        "rgba(255,235,59,0.22)" if aligned else "rgba(239,83,80,0.12)",
                "border_color": "#ffeb3b"                if aligned else "#f87171",
                "label":        f"CONF·{pat_name}·OB"   if pat_name else "CONF·PRZ∩OB",
            })

        # ── PRZ ∩ Internal OB ─────────────────────────────────────────────────
        for ob in internal_obs:
            ovl = _overlap(p_lo, p_hi, ob["low"], ob["high"])
            if not ovl:
                continue
            bull_ob = ob["bias"] == BULLISH
            aligned = bull_prz == bull_ob
            zones.append({
                "type":         "PRZ × Internal OB",
                "direction":    "BULLISH" if bull_prz else "BEARISH",
                "aligned":      aligned,
                "quality":      "MEDIUM"   if aligned else "CONFLICT",
                "score":        2          if aligned else 1,
                "low":          ovl[0],
                "high":         ovl[1],
                "mid":          (ovl[0] + ovl[1]) / 2,
                "pattern":      pat_name,
                "from_time":    ob.get("time", 0),
                "color":        "rgba(255,152,0,0.20)" if aligned else "rgba(239,83,80,0.10)",
                "border_color": "#ff9800"               if aligned else "#f87171",
                "label":        f"CONF·{pat_name}·iOB" if pat_name else "CONF·PRZ∩iOB",
            })

        # ── PRZ ∩ FVG ─────────────────────────────────────────────────────────
        for fvg in fvgs:
            ovl = _overlap(p_lo, p_hi, fvg["bottom"], fvg["top"])
            if not ovl:
                continue
            bull_fvg = fvg["bias"] == BULLISH
            aligned  = bull_prz == bull_fvg
            zones.append({
                "type":         "PRZ × FVG",
                "direction":    "BULLISH" if bull_prz else "BEARISH",
                "aligned":      aligned,
                "quality":      "LOW"      if aligned else "CONFLICT",
                "score":        1,
                "low":          ovl[0],
                "high":         ovl[1],
                "mid":          (ovl[0] + ovl[1]) / 2,
                "pattern":      pat_name,
                "from_time":    fvg.get("start_time", 0),
                "color":        "rgba(156,39,176,0.15)" if aligned else "rgba(239,83,80,0.08)",
                "border_color": "#ce93d8"                if aligned else "#f87171",
                "label":        f"CONF·{pat_name}·FVG"  if pat_name else "CONF·PRZ∩FVG",
            })

    # Sort: direction-aligned first, then score desc
    zones.sort(key=lambda z: (-int(z["aligned"]), -z["score"]))

    best           = zones[0] if zones else None
    has_confluence = any(z["aligned"] for z in zones)

    return {
        "zones":          zones,
        "has_confluence": has_confluence,
        "best_zone":      best,
        "brief":          _build_brief(zones, best),
    }


def _build_brief(zones: list[dict], best: dict | None) -> str:
    if not zones:
        return (
            "ZONE CONFLUENCE (4h)\n"
            "No price overlap between harmonic PRZ and active SMC zones (OB/FVG).\n"
            "Harmonic and SMC structures are independent on this timeframe — "
            "no reinforced entry zone identified."
        )

    aligned   = [z for z in zones if z["aligned"]]
    conflicts = [z for z in zones if not z["aligned"]]

    lines = [
        f"ZONE CONFLUENCE (4h) — {len(zones)} overlap(s) "
        f"[{len(aligned)} aligned, {len(conflicts)} direction-conflicted]",
        "",
    ]

    for z in zones[:6]:
        flag = "✓ aligned" if z["aligned"] else "✗ direction conflict"
        pat  = f" [{z['pattern']}]" if z["pattern"] else ""
        lines.append(
            f"  [{z['quality']:8s}] {z['type']:<22s}"
            f"  ${z['low']:.2f}–${z['high']:.2f}  "
            f"{z['direction']:8s}  {flag}{pat}"
        )

    if best and best["aligned"]:
        lines += [
            "",
            f"PRIMARY CONFLUENCE ZONE: ${best['low']:.2f} – ${best['high']:.2f}"
            f"  (mid ${best['mid']:.2f})",
            f"Type: {best['type']}  |  Direction: {best['direction']}"
            f"  |  Quality: {best['quality']}",
            "→ Harmonic PRZ and SMC zone CONVERGE at this price range.",
            "  This is the highest-probability entry / reaction level on the 4h chart.",
            "  A rejection candle or CHoCH at this zone confirms the setup.",
        ]
    elif best:
        lines += [
            "",
            f"Best overlap: ${best['low']:.2f}–${best['high']:.2f}"
            f" — but harmonic and SMC DISAGREE on direction.",
            "→ Do NOT trade this zone until one lens flips to match the other.",
        ]

    return "\n".join(lines)
