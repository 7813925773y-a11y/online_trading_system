#!/usr/bin/env bash
# Launch the 4h Trading Desk web UI at http://127.0.0.1:8801

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESK="$(cd "$HERE/.." && pwd)"
VENV="/Users/hongjunyu/Desktop/trading_agent/mcp-crew-ai/.venv"
PORT="${PORT:-8801}"

if [[ -z "${OPENAI_API_KEY:-}" && -z "${ANTHROPIC_API_KEY:-}" ]]; then
  echo "✘  No LLM API key in env (OPENAI_API_KEY or ANTHROPIC_API_KEY)." >&2
  if [[ "${RUN_UI_ALLOW_MISSING_KEY:-}" != "1" ]]; then
    exit 1
  fi
fi

if [[ ! -x "$VENV/bin/python" ]]; then
  echo "venv missing at $VENV — create it first:" >&2
  echo "  cd /Users/hongjunyu/Desktop/trading_agent/mcp-crew-ai" >&2
  echo "  python3.11 -m venv .venv && .venv/bin/pip install -e ." >&2
  exit 1
fi

echo ""
echo "  → 4h Trading Desk starting at http://127.0.0.1:${PORT}"
echo "  → ctrl-c to stop"
echo ""

# Run from the 4h_trading_system root so package imports resolve.
cd "$DESK"
exec "$VENV/bin/python" -m uvicorn ui.app:app \
  --host 127.0.0.1 --port "$PORT" --log-level info
