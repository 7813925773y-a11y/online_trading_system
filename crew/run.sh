#!/usr/bin/env bash
# Boot the mcp-crew-ai MCP server for the 4h trading desk.
# Launched by the MCP client (Claude Code) — not run directly by humans.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="/Users/hongjunyu/Desktop/trading_agent/mcp-crew-ai/.venv"

if [[ ! -d "$VENV" ]]; then
  echo "venv missing at $VENV — run:" >&2
  echo "  cd /Users/hongjunyu/Desktop/trading_agent/mcp-crew-ai" >&2
  echo "  python3.11 -m venv .venv && .venv/bin/pip install -e ." >&2
  exit 1
fi

export MCP_CREW_AGENTS_FILE="$HERE/agents.yml"
export MCP_CREW_TASKS_FILE="$HERE/tasks.yml"
export MCP_CREW_PROCESS="sequential"
export MCP_CREW_TOPIC="${MCP_CREW_TOPIC:-SPY}"
export MCP_CREW_VERBOSE="${MCP_CREW_VERBOSE:-0}"

exec "$VENV/bin/python" -m mcp_crew_ai.server_cmd
