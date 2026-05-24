# 4h Trading System

A 5-agent CrewAI system focused on the **4-hour chart**. Three data lenses converge into a single, actionable trade recommendation.

```
                  ┌──────────────────────────────────┐
                  │  User → UI (POST /api/run)         │
                  └──────────────┬───────────────────┘
                                 │
              ┌──────────────────┴──────────────────────┐
              ▼ Phase 1 (async)                          ▼ Phase 2 (thread)
  TV MCP → 4h OHLCV bars                        CrewAI crew kickoff
  → harmonic.py  → harmonic_brief                       │
  → smart_money.py → smc_brief          ┌───────────────┼──────────────┐
                                        ▼               ▼              ▼
                               options_flow_analyst  harmonic_analyst  smart_money_analyst
                               (UW MCP, live data)  (brief-based)     (brief-based)
                                        │               │              │
                                        └───────────────┼──────────────┘
                                                        ▼
                                                  risk_manager
                                                        ▼
                                               chief_strategist → trade_plan_4h.md
```

## Three lenses

| Lens | Data source | How data reaches the agent |
|---|---|---|
| Options Flow | Unusual Whales MCP (live) | Agent calls UW tools directly |
| Harmonic (HAV) | TV MCP → 4h OHLCV → Python | Pre-computed brief (template var) |
| Smart Money Concepts | TV MCP → 4h OHLCV → Python | Pre-computed brief (template var) |

## Setup (one-time)

Reuses the existing venv at `/Users/hongjunyu/Desktop/trading_agent/mcp-crew-ai/.venv`.

```bash
# If venv doesn't exist yet:
cd /Users/hongjunyu/Desktop/trading_agent/mcp-crew-ai
python3.11 -m venv .venv && .venv/bin/pip install -e .
```

Ensure `fastapi` and `uvicorn` are installed (pulled transitively by crewai, but can install manually):
```bash
.venv/bin/pip install fastapi uvicorn
```

## Running the web UI

```bash
export OPENAI_API_KEY="sk-..."   # or ANTHROPIC_API_KEY
cd /Users/hongjunyu/Desktop/trading_systems/online_trading_system/4h_trading_system
./ui/run_ui.sh
# → http://127.0.0.1:8801
```

Also requires:
- TradingView Desktop running with CDP enabled (for the OHLCV pipeline)
- Unusual Whales API key at `/Users/hongjunyu/Desktop/api_key/unusual_whales_mcp`

## File layout

```
4h_trading_system/
  crew/
    agents.yml       — 5 agent definitions (options, harmonic, smc, risk, chief)
    tasks.yml        — 5 task definitions (3 parallel + risk + synthesis)
    run.sh           — MCP server boot script (for Claude Code integration)
  ui/
    app.py           — FastAPI + SSE endpoint
    crew_runner.py   — CrewAI runner with UW MCP adapter
    mcp_tools.py     — UW MCP adapter (options analyst scoping only)
    tv_data.py       — TV MCP driver: set 4h chart → fetch OHLCV → compute briefs
    indicators/
      harmonic.py    — Harmonic Auto-Validator Python translation (from trading_system_v2)
      smart_money.py — Smart Money Concepts Python translation (from LuxAlgo Pine Script)
    index.html       — Single-page web UI
    run_ui.sh        — UI launch script
```

## Smart Money Concepts translation

`ui/indicators/smart_money.py` translates the LuxAlgo Pine Script v5 indicator
(`smart_money_concept/script`) into a pure-Python bar-by-bar simulation. Extracted signals:

- **Swing trend** + **Internal trend** (BOS/CHoCH-based directional bias)
- **Structure events log** (each BOS/CHoCH with price, bar, source)
- **Active order blocks** (swing + internal, with high/low zone)
- **Active Fair Value Gaps** (with top/bottom/mid prices)
- **Trailing extremes** (Strong/Weak High and Low)
- **Premium / Discount / Equilibrium zone** (price position in the trailing range)

## Output contract

The `chief_strategist` always returns exactly 8 sections:

```
## Trade Recommendation — $TICKER (4h)
### Bottom Line
### Confluences
### Setup in 3 Bullets
### Execution
### Invalidation
### Divergences & What Would Change The View
### Catalysts
```

`trade_plan_4h.md` is written to the server's working directory.
