"""TradingView chart driver — Phase 1 of the 4h trading system pipeline.

Connects to TradingView Desktop over the tradingview-mcp stdio server,
sets the chart to the requested symbol + 4h timeframe, fetches OHLCV bars,
and runs the two Python indicator translations (Harmonic / SMC) to produce
structured briefs that are passed into the crew as additional_context.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .indicators import harmonic as _harmonic_mod
from .indicators import smart_money as _smc_mod
from .indicators import confluence    as _confluence_mod
from .indicators import entry_trigger as _trigger_mod

BULLISH = 1
BEARISH = -1

logger = logging.getLogger("4h_desk.tv_data")

# ── TV MCP server resolution ───────────────────────────────────────────────────
PACKAGE_ROOT = Path(__file__).resolve().parents[2]

_TV_MCP_CANDIDATES: list[Path] = [
    Path("/Users/hongjunyu/Desktop/trading_agent/tradingview_based_indicators/tradingview-mcp/src/server.js"),
    Path("/Users/hongjunyu/Desktop/trading_agent/technical_indicators/tradingview-mcp/src/server.js"),
    Path("/Users/hongjunyu/Desktop/trading_agent/stock-technical-analysis/tradingview-mcp/src/server.js"),
    PACKAGE_ROOT.parent / "trading_system_v2" / "technical_indicators" / "tradingview-mcp" / "src" / "server.js",
]


def _resolve_tv_mcp() -> Path:
    override = os.environ.get("DESK_4H_TV_MCP")
    if override:
        return Path(override)
    for p in _TV_MCP_CANDIDATES:
        if p.exists():
            return p
    return _TV_MCP_CANDIDATES[0]


TV_MCP_JS = _resolve_tv_mcp()

# Timeframe codes
TV_TIMEFRAME       = "240"   # 4h
TV_TIMEFRAME_DAILY = "1D"

# Daily SMC parameters: 20 bars ≈ 1 calendar month of trading days
DAILY_SMC_SWING    = 20
DAILY_BAR_COUNT    = 200

# 1h entry trigger: 150 bars ≈ 6 trading days
TV_TIMEFRAME_1H    = "60"
TRIGGER_BAR_COUNT  = 150
TRIGGER_SMC_SWING  = 10

INDICATOR_SLOTS = [
    ("harmonic", "HAV"),
    ("smc",      "SMC"),
]


class TVMCPClient:
    """Async wrapper around the TradingView MCP stdio server."""

    def __init__(self, server_js_path: Path):
        self.params = StdioServerParameters(command="node", args=[str(server_js_path)])
        self._stdio_ctx = None
        self._session_ctx = None
        self._session: Optional[ClientSession] = None

    async def __aenter__(self) -> "TVMCPClient":
        self._stdio_ctx = stdio_client(self.params)
        read, write = await self._stdio_ctx.__aenter__()
        self._session_ctx = ClientSession(read, write)
        self._session = await self._session_ctx.__aenter__()
        await self._session.initialize()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        for ctx in (self._session_ctx, self._stdio_ctx):
            if ctx is not None:
                try:
                    await ctx.__aexit__(exc_type, exc_val, exc_tb)
                except Exception as e:
                    logger.debug("MCP cleanup error: %s", e)

    async def call(self, tool: str, **kwargs) -> Dict[str, Any]:
        args = {k: v for k, v in kwargs.items() if v is not None}
        assert self._session is not None
        try:
            result = await self._session.call_tool(tool, args)
            for item in result.content or []:
                if hasattr(item, "text"):
                    try:
                        return json.loads(item.text)
                    except json.JSONDecodeError:
                        return {"raw": item.text, "success": True}
            return {}
        except Exception as e:
            logger.warning("TV MCP tool %s failed: %s", tool, e)
            return {"success": False, "error": str(e)}


EventSink = Callable[[Dict[str, Any]], Awaitable[None] | None]


async def _emit(sink: Optional[EventSink], event: Dict[str, Any]) -> None:
    if sink is None:
        return
    res = sink(event)
    if asyncio.iscoroutine(res):
        await res


async def gather_tv_briefs(
    ticker: str,
    *,
    event_sink: Optional[EventSink] = None,
) -> Dict[str, Any]:
    """Drive TV Desktop: 4h indicators + daily SMC bias + zone confluence.

    Returns:
        {
            "harmonic_brief":    str,
            "smc_brief":         str,
            "daily_brief":       str,
            "confluence_brief":  str,
            "price":             str,
            "signals":           dict,
            "daily_signal":      dict,
            "confluence":        dict,
            "tv_ok":             bool,
        }
    """
    ticker = ticker.upper().strip()

    out: Dict[str, Any] = {
        "harmonic_brief":      "[TV pipeline did not run]",
        "smc_brief":           "[TV pipeline did not run]",
        "daily_brief":         "[TV pipeline did not run]",
        "confluence_brief":    "[not computed]",
        "entry_trigger_brief": "[not computed]",
        "price":   "N/A",
        "signals": {},
        "daily_signal":  {},
        "confluence":    {},
        "entry_trigger": {},
        "tv_ok":         False,
    }

    if not TV_MCP_JS.exists():
        msg = f"TradingView MCP server not found at {TV_MCP_JS}. Set DESK_4H_TV_MCP env var."
        logger.error(msg)
        await _emit(event_sink, {"type": "tv_error", "error": msg})
        return out

    await _emit(event_sink, {"type": "tv_phase", "step": "connecting"})

    try:
        async with TVMCPClient(TV_MCP_JS) as tv:
            health = await tv.call("tv_health_check")
            if not health.get("success"):
                msg = (
                    "TradingView Desktop not responding on CDP :9222. "
                    "Start it via launch_tv_debug_mac.sh."
                )
                await _emit(event_sink, {"type": "tv_error", "error": msg})
                return out

            out["tv_ok"] = True

            # ── 4h chart ───────────────────────────────────────────────────────
            await _emit(event_sink, {
                "type": "tv_phase",
                "step": f"setting chart → {ticker} / 4h",
            })
            await tv.call("chart_set_symbol", symbol=ticker)
            await tv.call("chart_set_timeframe", timeframe=TV_TIMEFRAME)

            quote = await tv.call("quote_get")
            price = quote.get("last") or quote.get("close") or "N/A"
            out["price"] = str(price)
            await _emit(event_sink, {"type": "tv_price", "ticker": ticker, "price": str(price)})

            # Fetch 4h OHLCV (300 bars ≈ 50 trading days)
            raw  = await tv.call("data_get_ohlcv", count=300)
            bars_4h = raw.get("bars") or []
            if not bars_4h:
                msg = "data_get_ohlcv returned no bars — is the chart set to 4h?"
                await _emit(event_sink, {"type": "tv_error", "error": msg})
                return out

            # ── Compute 4h indicators ──────────────────────────────────────────
            dispatch = {
                "harmonic": (_harmonic_mod.build_brief_from_ohlcv, bars_4h),
                "smc":      (_smc_mod.build_brief_from_ohlcv,      bars_4h),
            }

            chart_datas: Dict[str, Any] = {}
            for key, label in INDICATOR_SLOTS:
                await _emit(event_sink, {"type": "tv_phase", "step": f"computing {label} (4h)"})
                fn, bar_slice = dispatch[key]
                try:
                    body, sig = fn(bar_slice)
                except Exception as e:
                    logger.exception("indicator %s failed", key)
                    body = f"[Indicator computation failed: {e}]"
                    sig  = {
                        "indicator": label, "signal": "ERROR",
                        "reasons": [str(e)], "key_values": {},
                    }

                header = (
                    f"## {label} Brief\n"
                    f"Symbol: {ticker} | Timeframe: 4h | "
                    f"Price: ${out['price']}\n\n"
                )
                brief_key = f"{key}_brief"
                out[brief_key] = header + body
                out["signals"][key] = sig

                cd = sig.pop("chart_data", None) if isinstance(sig, dict) else None
                chart_datas[key] = cd
                await _emit(event_sink, {
                    "type":       "tv_brief_ready",
                    "key":        key,
                    "label":      label,
                    "signal":     sig,
                    "brief":      out[brief_key],
                    "chart_data": cd,
                })

            # ── Zone confluence (harmonic PRZ ∩ SMC OB/FVG) ───────────────────
            h_cd  = chart_datas.get("harmonic")
            s_sig = out["signals"].get("smc", {})
            if h_cd and s_sig:
                await _emit(event_sink, {"type": "tv_phase", "step": "computing zone confluence"})
                try:
                    conf = _confluence_mod.compute_confluence(s_sig, h_cd)
                    out["confluence"]        = conf
                    out["confluence_brief"]  = conf["brief"]
                    await _emit(event_sink, {
                        "type":           "confluence_ready",
                        "has_confluence": conf["has_confluence"],
                        "zone_count":     len(conf["zones"]),
                        "best_zone":      conf.get("best_zone"),
                        "zones":          conf["zones"],
                    })
                except Exception as e:
                    logger.exception("confluence computation failed")
                    out["confluence_brief"] = f"[confluence error: {e}]"

            # ── Daily chart → SMC bias ─────────────────────────────────────────
            await _emit(event_sink, {
                "type": "tv_phase",
                "step": f"fetching daily bars → {ticker} / 1D",
            })
            await tv.call("chart_set_timeframe", timeframe=TV_TIMEFRAME_DAILY)
            raw_d = await tv.call("data_get_ohlcv", count=DAILY_BAR_COUNT)
            bars_daily = raw_d.get("bars") or []

            if bars_daily:
                try:
                    daily_body, daily_sig = _smc_mod.build_brief_from_ohlcv(
                        bars_daily, swing_length=DAILY_SMC_SWING
                    )
                    # Don't need daily chart_data for charts (different scale)
                    daily_sig.pop("chart_data", None)
                    out["daily_signal"] = daily_sig

                    # Build compact daily brief for crew context
                    out["daily_brief"] = _build_daily_brief(ticker, daily_sig, daily_body)

                    await _emit(event_sink, {
                        "type":         "daily_brief_ready",
                        "bias":         daily_sig.get("signal", "NEUTRAL"),
                        "swing_trend":  daily_sig.get("swing_trend", 0),
                        "zone":         daily_sig.get("zone", "UNKNOWN"),
                        "brief":        out["daily_brief"],
                    })
                except Exception as e:
                    logger.exception("daily SMC failed")
                    out["daily_brief"] = f"[daily SMC error: {e}]"
            else:
                out["daily_brief"] = "[daily OHLCV not available]"
                await _emit(event_sink, {
                    "type": "daily_brief_ready",
                    "bias": "NEUTRAL", "swing_trend": 0, "zone": "UNKNOWN",
                    "brief": out["daily_brief"],
                })

            # ── 1h chart → Entry trigger ───────────────────────────────────────
            await _emit(event_sink, {
                "type": "tv_phase",
                "step": f"fetching 1h bars → entry trigger",
            })
            await tv.call("chart_set_timeframe", timeframe=TV_TIMEFRAME_1H)
            raw_1h = await tv.call("data_get_ohlcv", count=TRIGGER_BAR_COUNT)
            bars_1h = raw_1h.get("bars") or []

            if bars_1h:
                # Determine 4h entry zone (priority: confluence → PRZ → OB)
                conf      = out.get("confluence", {})
                best_cz   = conf.get("best_zone")
                h_cd      = chart_datas.get("harmonic") or {}
                s_sig_ref = out["signals"].get("smc", {})

                if best_cz and best_cz.get("aligned"):
                    zone_lo = best_cz["low"]
                    zone_hi = best_cz["high"]
                    bias    = BULLISH if best_cz["direction"] == "BULLISH" else BEARISH
                elif h_cd.get("prz_zones"):
                    prz     = h_cd["prz_zones"][0]
                    zone_lo = prz["bot"]
                    zone_hi = prz["top"]
                    bias    = BULLISH if prz.get("bullish", True) else BEARISH
                elif s_sig_ref.get("swing_obs"):
                    ob      = s_sig_ref["swing_obs"][0]
                    zone_lo = ob["low"]
                    zone_hi = ob["high"]
                    bias    = ob.get("bias", 0)
                else:
                    zone_lo = zone_hi = None
                    bias    = s_sig_ref.get("swing_trend", 0)

                try:
                    trig    = _trigger_mod.compute(
                        bars_1h, zone_lo, zone_hi, bias,
                        swing_length=TRIGGER_SMC_SWING,
                    )
                    trig_cd = trig.pop("chart_data", {})
                    out["entry_trigger"]       = trig
                    out["entry_trigger_brief"] = trig.get("brief", "[not computed]")

                    await _emit(event_sink, {
                        "type":         "trigger_ready",
                        "status":       trig.get("status", "NO_ZONE"),
                        "best_trigger": trig.get("best_trigger"),
                        "zone_count":   len(trig.get("triggers", [])),
                        "chart_data":   trig_cd,
                    })
                except Exception as e:
                    logger.exception("entry trigger computation failed")
                    out["entry_trigger_brief"] = f"[trigger error: {e}]"
                    await _emit(event_sink, {
                        "type": "trigger_ready", "status": "NO_ZONE", "chart_data": {},
                    })
            else:
                out["entry_trigger_brief"] = "[1h OHLCV not available]"
                await _emit(event_sink, {
                    "type": "trigger_ready", "status": "NO_ZONE", "chart_data": {},
                })

            # Restore 4h view on the TV chart for the user
            await tv.call("chart_set_timeframe", timeframe=TV_TIMEFRAME)

    except Exception as e:
        logger.exception("TV pipeline failed")
        await _emit(event_sink, {"type": "tv_error", "error": str(e)})

    return out


def _build_daily_brief(ticker: str, sig: dict, full_body: str) -> str:
    """Compact daily bias summary for crew context."""
    trend_str = {1: "BULLISH ▲", -1: "BEARISH ▼", 0: "UNSET —"}
    swing  = trend_str.get(sig.get("swing_trend", 0), "UNSET")
    intern = trend_str.get(sig.get("internal_trend", 0), "UNSET")
    zone   = sig.get("zone", "UNKNOWN")
    signal = sig.get("signal", "NEUTRAL")

    # Overall bias sentence
    if sig.get("swing_trend", 0) == 1:
        bias_sentence = (
            "Daily bias is BULLISH — favour 4h long setups, "
            "treat 4h short setups as counter-trend (higher conviction required)."
        )
    elif sig.get("swing_trend", 0) == -1:
        bias_sentence = (
            "Daily bias is BEARISH — favour 4h short setups, "
            "treat 4h long setups as counter-trend (higher conviction required)."
        )
    else:
        bias_sentence = (
            "Daily bias is UNSET / NEUTRAL — no strong higher-timeframe edge; "
            "apply extra confirmation before acting on 4h signals."
        )

    # Compact header
    header = (
        f"DAILY (1D) BIAS — {ticker}\n"
        f"Swing trend:    {swing}\n"
        f"Internal trend: {intern}\n"
        f"Price zone:     {zone}\n"
        f"Daily signal:   {signal}\n"
        f"\n{bias_sentence}\n"
        f"\n--- Full daily SMC detail ---\n"
    )
    return header + full_body
