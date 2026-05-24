"""4h Trading Desk web UI — FastAPI + Server-Sent Events.

POST /api/run  streams the full 5-agent pipeline:
  Phase 1 (async): TradingView MCP → OHLCV → Harmonic + SMC briefs
  Phase 2 (thread): CrewAI crew — options_flow fetches UW live data;
                    harmonic + smc agents interpret pre-built briefs

Browser events: started, tv_phase, tv_price, tv_brief_ready,
                mcp_connecting, mcp_connected, agent_built, task_started,
                task_complete, crew_kickoff, final, done, error, heartbeat

Launch: ./run_ui.sh  (default port 8801)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import crew_runner, tv_data

logger = logging.getLogger("4h_desk.ui")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)

HERE       = Path(__file__).resolve().parent
INDEX_HTML = HERE / "index.html"

app = FastAPI(title="4h Trading Desk", version="0.1.0")


class RunRequest(BaseModel):
    topic:        str = Field(..., min_length=1, max_length=20,
                              description="Ticker symbol, e.g. NVDA")
    current_date: str = Field(..., description="ISO date, e.g. 2026-05-24")


@app.get("/")
async def index():
    if not INDEX_HTML.exists():
        return JSONResponse({"error": "index.html missing"}, status_code=500)
    return FileResponse(INDEX_HTML)


@app.get("/api/health")
async def health():
    return {
        "ok":                    True,
        "openai_key_present":    bool(os.environ.get("OPENAI_API_KEY")),
        "anthropic_key_present": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "tv_mcp_server_present": tv_data.TV_MCP_JS.exists(),
        "tv_mcp_server_path":    str(tv_data.TV_MCP_JS),
        "uw_key_file_present":   crew_runner.mcp_tools.API_KEY_PATH.exists(),
        "uw_key_file_path":      str(crew_runner.mcp_tools.API_KEY_PATH),
    }


def _sse(event: str, data: Dict[str, Any]) -> bytes:
    payload = json.dumps(data, default=str)
    return f"event: {event}\ndata: {payload}\n\n".encode()


@app.post("/api/run")
async def run(req: RunRequest):
    ticker       = req.topic.upper().strip()
    current_date = req.current_date

    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    loop = asyncio.get_event_loop()

    async def stream():
        yield _sse("hello", {"ticker": ticker, "timeframe": "4h"})

        heartbeat_task = asyncio.create_task(_heartbeat(queue))

        # ── Phase 1: TV MCP (async) ──────────────────────────────────────────
        async def tv_sink(event: Dict[str, Any]):
            await queue.put(_sse(event.get("type", "tv"), event))

        tv_task = asyncio.create_task(
            tv_data.gather_tv_briefs(ticker, event_sink=tv_sink)
        )

        # Stream TV events while they arrive
        while not tv_task.done():
            try:
                chunk = await asyncio.wait_for(queue.get(), timeout=0.2)
                if chunk is not None:
                    yield chunk
            except asyncio.TimeoutError:
                pass

        tv_result = tv_task.result()

        # Drain any remaining TV events
        while not queue.empty():
            chunk = queue.get_nowait()
            if chunk is not None:
                yield chunk

        # ── Phase 2: Crew (thread) ───────────────────────────────────────────
        variables = {
            "topic":                ticker,
            "current_date":         current_date,
            "harmonic_brief":       tv_result.get("harmonic_brief",       "[not available]"),
            "smc_brief":            tv_result.get("smc_brief",            "[not available]"),
            "daily_brief":          tv_result.get("daily_brief",          "[not available]"),
            "confluence_brief":     tv_result.get("confluence_brief",     "[not computed]"),
            "entry_trigger_brief":  tv_result.get("entry_trigger_brief",  "[not computed]"),
            "price":                tv_result.get("price", "N/A"),
        }

        def crew_sink(event: Dict[str, Any]):
            chunk = _sse(event.get("type", "crew"), event)
            loop.call_soon_threadsafe(queue.put_nowait, chunk)

        crew_runner.run_in_thread(variables, crew_sink)

        # Stream crew events until "done"
        while True:
            try:
                chunk = await asyncio.wait_for(queue.get(), timeout=1.0)
                if chunk is None:
                    break
                yield chunk
                # Parse the event to detect "done"
                raw = chunk.decode()
                if '"type": "done"' in raw or '"type":"done"' in raw:
                    break
            except asyncio.TimeoutError:
                yield _sse("heartbeat", {})

        heartbeat_task.cancel()

    return StreamingResponse(stream(), media_type="text/event-stream")


async def _heartbeat(q: asyncio.Queue) -> None:
    while True:
        await asyncio.sleep(15)
        await q.put(_sse("heartbeat", {}))
