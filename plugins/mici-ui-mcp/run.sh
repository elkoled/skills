#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Reuse a tiny cached venv so later launches exec python directly (~120ms vs ~500ms for uv run)
CACHE_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/mici-ui-mcp"
VENV="$CACHE_DIR/venv"
SPEC="mcp>=2.3,<3|pillow|python-xlib|zstandard"
STAMP="$VENV/.spec"
if [[ ! -x "$VENV/bin/python" ]] || [[ "$(cat "$STAMP" 2>/dev/null || true)" != "$SPEC" ]]; then
  mkdir -p "$CACHE_DIR"
  uv venv --quiet --clear "$VENV"
  uv pip install --quiet --python "$VENV/bin/python" "mcp>=2.3,<3" pillow python-xlib zstandard
  printf '%s' "$SPEC" > "$STAMP"
fi
exec "$VENV/bin/python" "$DIR/run_server.py"
