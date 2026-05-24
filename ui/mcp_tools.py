"""Unusual Whales MCP adapter for the 4h trading system.

Only the options_flow_analyst gets UW tools; harmonic_analyst and
smart_money_analyst work from pre-computed Python briefs (no tools).
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from pathlib import Path
from typing import Sequence

from crewai_tools import MCPServerAdapter
from mcp import StdioServerParameters

logger = logging.getLogger("4h_desk.mcp_tools")

API_KEY_PATH = Path("/Users/hongjunyu/Desktop/api_key/unusual_whales_mcp")
UW_ENDPOINT  = "https://api.unusualwhales.com/api/mcp"

UW_MAX_CONCURRENT = int(os.environ.get("UW_MAX_CONCURRENT", "2"))
UW_MAX_RETRIES    = int(os.environ.get("UW_MAX_RETRIES",    "5"))
_uw_semaphore     = threading.BoundedSemaphore(UW_MAX_CONCURRENT)


def _is_rate_limit_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return (
        "concurrent_limit_exceeded" in msg
        or "rate_limit" in msg
        or "429" in msg
        or "too many requests" in msg
    )


def _wrap_tool_with_throttle(tool) -> None:
    original_run = tool._run
    tool_name    = getattr(tool, "name", "?")

    def throttled_run(*args, **kwargs):
        last_exc: BaseException | None = None
        for attempt in range(UW_MAX_RETRIES):
            with _uw_semaphore:
                try:
                    return original_run(*args, **kwargs)
                except Exception as exc:
                    last_exc = exc
                    if not _is_rate_limit_error(exc):
                        raise
            sleep_for = (1.7 ** attempt) * 0.6 + random.random() * 0.4
            logger.warning(
                "UW rate-limited tool=%s (attempt %d/%d) — backoff %.1fs",
                tool_name, attempt + 1, UW_MAX_RETRIES, sleep_for,
            )
            time.sleep(sleep_for)
        assert last_exc is not None
        raise last_exc

    object.__setattr__(tool, "_run", throttled_run)


def throttle_tools(tools: Sequence) -> Sequence:
    for t in tools:
        _wrap_tool_with_throttle(t)
    logger.info("throttled %d UW tools (max_concurrent=%d)", len(tools), UW_MAX_CONCURRENT)
    return tools


# Only the options flow analyst needs UW tools.
OPTIONS_TOOLS = {
    "get_option_trades",
    "get_options_chain",
    "get_chains_for_expiry",
    "get_flow_alerts",
    "get_flow_alert_rules",
    "get_flow_watchlist",
    "get_greek_exposure_by_ticker",
    "get_greek_exposure_by_expiry",
    "get_greek_exposure_by_strike",
    "get_greek_exposure_by_strike_expiry",
    "get_greek_flow",
    "get_greek_flow_by_expiry",
    "get_open_interest_changes",
    "get_max_pain",
    "get_dark_pool_trades",
    "get_dark_pool_volume_price_group",
    "get_options_screener",
    "get_market_tide",
    "get_upcoming_earnings",
    "get_historic_chains",
    "get_interval_flow",
    "search_option_contracts",
    "get_options_watchlist",
    "get_ticker_ohlc_latest_or_date",
    "get_market_state",
    "get_company_info",
}

ANALYST_TOOL_MAP: dict[str, set[str]] = {
    "options_flow_analyst": OPTIONS_TOOLS,
    # harmonic_analyst and smart_money_analyst: no tools (brief-based)
    # risk_manager and chief_strategist: no tools (synthesis)
}


def load_api_key() -> str:
    if not API_KEY_PATH.exists():
        raise FileNotFoundError(
            f"Unusual Whales API key not found at {API_KEY_PATH}. "
            "Create the file with your API key on a single line."
        )
    key = API_KEY_PATH.read_text().strip()
    if not key:
        raise ValueError(f"Unusual Whales API key at {API_KEY_PATH} is empty.")
    return key


def build_server_params() -> StdioServerParameters:
    key = load_api_key()
    return StdioServerParameters(
        command="npx",
        args=["-y", "mcp-remote", UW_ENDPOINT, "--header", f"Authorization: Bearer {key}"],
        env={**os.environ},
    )


def open_adapter(connect_timeout: int = 60) -> MCPServerAdapter:
    return MCPServerAdapter(build_server_params(), connect_timeout=connect_timeout)


def filter_tools_for(agent_name: str, all_tools: Sequence) -> list:
    allow = ANALYST_TOOL_MAP.get(agent_name)
    if not allow:
        return []
    return [t for t in all_tools if getattr(t, "name", None) in allow]
