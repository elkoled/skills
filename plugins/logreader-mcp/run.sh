#!/usr/bin/env bash
set -euo pipefail
ROOT="${OPENPILOT_ROOT:-$HOME/openpilot}"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Reuse a cached lightweight venv inheriting the checkout's compiled .venv (cereal/opendbc)
# via a .pth file, with mcp>=2.3,<3 layered on top. Avoids uv resolution overhead on every start.
BUILD_CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/logreader_mcp"
VENV="$BUILD_CACHE/venv"
PY_BASE="$ROOT/.venv/bin/python"
if [[ ! -x "$PY_BASE" ]]; then
  exec uv run --quiet --no-project --with "mcp>=2.3,<3" python "$DIR/run_server.py"
fi
SPEC="mcp>=2.3,<3|$(readlink -f "$PY_BASE")|$ROOT"
STAMP="$VENV/.spec"
if [[ ! -x "$VENV/bin/python" ]] || [[ "$(cat "$STAMP" 2>/dev/null || true)" != "$SPEC" ]]; then
  mkdir -p "$BUILD_CACHE"
  SITE_SRC="$("$PY_BASE" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
  uv venv --quiet --clear --python "$PY_BASE" "$VENV"
  uv pip install --quiet --python "$VENV/bin/python" "mcp>=2.3,<3"
  VENV_SITE="$("$VENV/bin/python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
  printf '%s\n%s\n%s\n' "$ROOT" "$ROOT/opendbc_repo" "$SITE_SRC" > "$VENV_SITE/openpilot_checkout.pth"
  printf '%s' "$SPEC" > "$STAMP"
fi
export OPENPILOT_ROOT="$ROOT"
exec "$VENV/bin/python" "$DIR/run_server.py"
