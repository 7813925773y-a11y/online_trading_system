"""Build and run the 4h trading crew with per-task callbacks.

Agent graph:
  options_flow_analyst  ─┐
  harmonic_analyst      ─┤  (async, parallel)
  smart_money_analyst   ─┘
          │
          ▼
    risk_manager   (blocks until all 3 async tasks complete)
          │
          ▼
  chief_strategist  →  trade_plan_4h.md

The two TV-tier tasks (harmonic, SMC) get their briefs via template
placeholders rendered from `variables` (pre-computed by tv_data.py).
The options analyst fetches live data from the UW MCP server.
"""

from __future__ import annotations

import logging
import os
import random
import re as _re
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict

import litellm
import yaml
from crewai import Agent, Crew, Process, Task

from . import mcp_tools

logger = logging.getLogger("4h_desk.crew_runner")

litellm.drop_params   = True
litellm.num_retries   = int(os.environ.get("LITELLM_NUM_RETRIES",    "8"))
litellm.request_timeout = int(os.environ.get("LITELLM_REQUEST_TIMEOUT", "180"))

_REASONING_MODEL_MARKERS = (
    "gpt-5", "o1-", "o1/", "/o1", "o3-", "o3/", "/o3", "o4-", "o4/", "/o4"
)
_PARAMS_REASONING_MODELS_REJECT = (
    "stop", "presence_penalty", "frequency_penalty",
    "logprobs", "top_logprobs", "logit_bias", "top_p", "n",
)

LLM_MAX_RETRIES = int(os.environ.get("LLM_MAX_RETRIES", "8"))
_original_completion = litellm.completion


def _is_rate_limit(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return (
        "rate_limit" in msg or "rate limit" in msg or "429" in msg
        or "too many requests" in msg or "tpm" in msg
    )


def _patched_completion(*args, **kwargs):
    model = (kwargs.get("model") or "").lower()
    if any(m in model for m in _REASONING_MODEL_MARKERS):
        for p in _PARAMS_REASONING_MODELS_REJECT:
            kwargs.pop(p, None)
        if "max_tokens" in kwargs and "max_completion_tokens" not in kwargs:
            kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
        if kwargs.get("temperature") not in (None, 1, 1.0):
            kwargs.pop("temperature", None)

    last_exc: BaseException | None = None
    for attempt in range(LLM_MAX_RETRIES):
        try:
            return _original_completion(*args, **kwargs)
        except Exception as exc:
            last_exc = exc
            if not _is_rate_limit(exc):
                raise
            sleep_for = min(60.0, 2.0 ** attempt) + random.random() * 2
            logger.warning("LLM rate-limited (attempt %d/%d) — backoff %.1fs",
                           attempt + 1, LLM_MAX_RETRIES, sleep_for)
            time.sleep(sleep_for)
    raise last_exc  # type: ignore[misc]


litellm.completion = _patched_completion

ROOT       = Path(__file__).resolve().parent.parent
AGENTS_YAML = ROOT / "crew" / "agents.yml"
TASKS_YAML  = ROOT / "crew" / "tasks.yml"

EventSink = Callable[[Dict[str, Any]], None]


def _load_yaml(path: Path) -> Dict[str, Any]:
    with path.open("r") as f:
        return yaml.safe_load(f) or {}


def _fmt(template: str, variables: Dict[str, Any]) -> str:
    if "{" not in template:
        return template
    return template.format(**variables)


def build_and_run(variables: Dict[str, Any], event_sink: EventSink) -> None:
    """Load YAMLs, open UW MCP, build crew, kickoff. Runs on caller thread."""
    try:
        agents_data = _load_yaml(AGENTS_YAML)
        tasks_data  = _load_yaml(TASKS_YAML)
    except Exception as exc:
        event_sink({"type": "error", "where": "yaml_load", "error": str(exc)})
        event_sink({"type": "done"})
        return

    event_sink({
        "type": "started",
        "topic":   variables.get("topic"),
        "agents":  list(agents_data.keys()),
        "tasks":   list(tasks_data.keys()),
        "ts": time.time(),
    })
    event_sink({"type": "mcp_connecting", "ts": time.time()})

    try:
        adapter = mcp_tools.open_adapter(connect_timeout=60)
    except Exception as exc:
        event_sink({"type": "error", "where": "mcp_open", "error": str(exc)})
        event_sink({"type": "done"})
        return

    try:
        with adapter as all_tools:
            all_tools = list(all_tools)
            mcp_tools.throttle_tools(all_tools)
            tool_names = [getattr(t, "name", "?") for t in all_tools]
            logger.info("UW MCP connected: %d tools", len(tool_names))
            event_sink({
                "type":        "mcp_connected",
                "tool_count":  len(tool_names),
                "tools_sample": tool_names[:8],
                "ts": time.time(),
            })
            _build_and_kickoff(
                agents_data=agents_data,
                tasks_data=tasks_data,
                variables=variables,
                all_tools=all_tools,
                event_sink=event_sink,
            )
    except Exception as exc:
        event_sink({
            "type": "error", "where": "kickoff_outer",
            "error": str(exc), "trace": traceback.format_exc(),
        })
    finally:
        event_sink({"type": "done", "ts": time.time()})


def _build_and_kickoff(
    *,
    agents_data: Dict[str, Any],
    tasks_data:  Dict[str, Any],
    variables:   Dict[str, Any],
    all_tools:   list,
    event_sink:  EventSink,
) -> None:
    # ── Build agents ──────────────────────────────────────────────────────────
    agents: Dict[str, Agent] = {}
    for name, cfg in agents_data.items():
        try:
            scoped_tools = mcp_tools.filter_tools_for(name, all_tools)
            agent_kwargs = dict(
                name=name,
                role=_fmt(cfg.get("role", ""), variables),
                goal=_fmt(cfg.get("goal", ""), variables),
                backstory=_fmt(cfg.get("backstory", ""), variables),
                verbose=False,
                allow_delegation=False,
                tools=scoped_tools,
            )
            if cfg.get("llm"):
                agent_kwargs["llm"] = cfg["llm"]
            agents[name] = Agent(**agent_kwargs)
            logger.info("agent %-22s — %d tools", name, len(scoped_tools))
            event_sink({"type": "agent_built", "agent": name, "tool_count": len(scoped_tools)})
        except Exception as exc:
            event_sink({"type": "error", "where": f"agent:{name}", "error": str(exc)})
            return

    # ── Build tasks ───────────────────────────────────────────────────────────
    tasks_by_name: Dict[str, Task] = {}
    tasks_list: list[Task] = []

    def make_callback(task_name: str, agent_name: str) -> Callable:
        def _cb(output):
            raw = getattr(output, "raw", None) or str(output)
            event_sink({
                "type":  "task_complete",
                "task":  task_name,
                "agent": agent_name,
                "raw":   raw,
                "ts":    time.time(),
            })
        return _cb

    for tname, cfg in tasks_data.items():
        agent_name = cfg.get("agent")
        if agent_name not in agents:
            event_sink({"type": "error", "where": f"task:{tname}",
                        "error": f"unknown agent {agent_name!r}"})
            return

        context_tasks = []
        for ctx_name in cfg.get("context") or []:
            if ctx_name not in tasks_by_name:
                event_sink({"type": "error", "where": f"task:{tname}",
                            "error": f"context task {ctx_name!r} not yet defined"})
                return
            context_tasks.append(tasks_by_name[ctx_name])

        kwargs: Dict[str, Any] = {
            "name":            tname,
            "description":     _fmt(cfg.get("description", ""),     variables),
            "expected_output": _fmt(cfg.get("expected_output", ""), variables),
            "agent":           agents[agent_name],
            "async_execution": bool(cfg.get("async_execution", False)),
            "callback":        make_callback(tname, agent_name),
        }
        if context_tasks:
            kwargs["context"] = context_tasks

        task = Task(**kwargs)
        if cfg.get("output_file"):
            task.output_file = cfg["output_file"]

        tasks_by_name[tname] = task
        tasks_list.append(task)
        event_sink({"type": "task_started", "task": tname, "agent": agent_name})

    # ── Build and run crew ────────────────────────────────────────────────────
    try:
        crew = Crew(
            agents=list(agents.values()),
            tasks=tasks_list,
            process=Process.sequential,
            verbose=False,
        )
    except Exception as exc:
        event_sink({"type": "error", "where": "crew_build", "error": str(exc)})
        return

    event_sink({"type": "crew_kickoff", "ts": time.time()})
    try:
        result = crew.kickoff()
        final  = getattr(result, "raw", None) or str(result)
        event_sink({"type": "final", "raw": final, "ts": time.time()})
        signal = _parse_signal(final, variables)
        event_sink({"type": "signal_ready", "signal": signal})
    except Exception as exc:
        event_sink({
            "type": "error", "where": "kickoff",
            "error": str(exc), "trace": traceback.format_exc(),
        })


def _section(text: str, heading_re: str) -> str:
    """Extract content under a ### heading (up to next ## or end)."""
    m = _re.search(
        rf"###\s*{heading_re}[^\n]*\n+(.*?)(?=\n##|\Z)",
        text, _re.DOTALL | _re.IGNORECASE,
    )
    return m.group(1) if m else ""


def _parse_signal(raw: str, variables: dict) -> dict:
    """Extract a structured trading signal from synthesis markdown."""
    sig: dict = {
        "ticker":         variables.get("topic", "?"),
        "timeframe":      "4h",
        "price":          variables.get("price", "N/A"),
        "direction":      "NONE",
        "conviction":     0,
        "mtf_alignment":  "UNKNOWN",
        "trigger_status": "NO_ZONE",
        "bottom_line":    "",
        "execution":      {},
        "invalidation":   "",
    }

    # ── Bottom Line ─────────────────────────────────────────────────────────
    bl_text = _section(raw, r"Bottom\s*Line")
    if bl_text:
        first = bl_text.strip().split("\n")[0]
        sig["bottom_line"] = first
        t = first.upper()
        if _re.search(r"\b(LONG|BUY|BULLISH)\b", t):
            sig["direction"] = "LONG"
        elif _re.search(r"\b(SHORT|SELL|BEARISH)\b", t):
            sig["direction"] = "SHORT"
        elif _re.search(r"STAND\s+ASIDE|NO\s+TRADE", t):
            sig["direction"] = "NONE"
        m = _re.search(r"\b([0-5])/5\b", first)
        if m:
            sig["conviction"] = int(m.group(1))
        if _re.search(r"with.?trend", first, _re.I):
            sig["mtf_alignment"] = "WITH_TREND"
        elif _re.search(r"counter.?trend", first, _re.I):
            sig["mtf_alignment"] = "COUNTER_TREND"

    # ── Execution ────────────────────────────────────────────────────────────
    ex_text = _section(raw, r"Execution")
    if ex_text:
        ex: dict = {}

        # Trigger line
        m = _re.search(r"-\s*Trigger\s*:\s*(.+)", ex_text)
        if m:
            tline = m.group(1).strip()
            ex["trigger"] = tline
            ts = _re.search(
                r"\b(CONFIRMED|PENDING|ACTIVE|MISSED|HOLD|NO_ZONE)\b",
                tline, _re.I,
            )
            if ts:
                sig["trigger_status"] = ts.group(1).upper()

        # Entry: $X or $X – $Y
        m = _re.search(
            r"-\s*Entry\s*:\s*\$?([\d,]+(?:\.\d+)?)"
            r"(?:\s*[–\-—]+\s*\$?([\d,]+(?:\.\d+)?))?",
            ex_text,
        )
        if m:
            ex["entry_low"] = float(m.group(1).replace(",", ""))
            if m.group(2):
                ex["entry_high"] = float(m.group(2).replace(",", ""))

        # Stop
        m = _re.search(r"-\s*Stop\s*:\s*\$?([\d,]+(?:\.\d+)?)", ex_text)
        if m:
            ex["stop"] = float(m.group(1).replace(",", ""))

        # T1 and T2 on same line
        m = _re.search(
            r"-\s*T1\s*:\s*\$?([\d,]+(?:\.\d+)?).*?"
            r"T2\s*:\s*\$?([\d,]+(?:\.\d+)?)",
            ex_text, _re.I,
        )
        if m:
            ex["t1"] = float(m.group(1).replace(",", ""))
            ex["t2"] = float(m.group(2).replace(",", ""))
        else:
            m1 = _re.search(r"-\s*T1\s*:\s*\$?([\d,]+(?:\.\d+)?)", ex_text, _re.I)
            if m1:
                ex["t1"] = float(m1.group(1).replace(",", ""))

        # R:R
        m = _re.search(r"-\s*R[:\s]?R\s*:\s*([\d.]+)\s*[:/]1", ex_text, _re.I)
        if m:
            ex["rr_t1"] = float(m.group(1))

        # Size
        m = _re.search(r"-\s*Size\s*:\s*([\d.]+)\s*%", ex_text)
        if m:
            ex["size_pct"] = float(m.group(1))

        # Instrument
        m = _re.search(r"-\s*Instrument\s*:\s*(.+)", ex_text)
        if m:
            ex["instrument"] = m.group(1).strip()

        sig["execution"] = ex

    # ── Invalidation ─────────────────────────────────────────────────────────
    inv_text = _section(raw, r"Invalidation")
    if inv_text:
        sig["invalidation"] = inv_text.strip().split("\n")[0]

    return sig


def run_in_thread(variables: Dict[str, Any], event_sink: EventSink) -> threading.Thread:
    t = threading.Thread(
        target=build_and_run,
        args=(variables, event_sink),
        daemon=True,
        name=f"crew-{variables.get('topic', '?')}",
    )
    t.start()
    return t
