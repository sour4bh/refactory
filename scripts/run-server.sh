#!/bin/bash
# Launch the Refactory MCP server using the plugin-local virtualenv when available.
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLUGIN_ROOT="$(dirname "$SCRIPT_DIR")"
VENV_PYTHON="$PLUGIN_ROOT/.venv/bin/python"

if [ -x "$VENV_PYTHON" ]; then
    exec "$VENV_PYTHON" "$PLUGIN_ROOT/server/main.py"
elif command -v uv >/dev/null 2>&1; then
    exec uv run --no-project --with-requirements "$PLUGIN_ROOT/server/requirements.txt" python "$PLUGIN_ROOT/server/main.py"
elif command -v python3 >/dev/null 2>&1; then
    exec python3 "$PLUGIN_ROOT/server/main.py"
else
    exec python "$PLUGIN_ROOT/server/main.py"
fi
