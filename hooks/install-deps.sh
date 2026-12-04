#!/bin/bash
# Auto-install refactory Python and Node dependencies into an isolated plugin .venv.
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLUGIN_ROOT="${CLAUDE_PLUGIN_ROOT:-$(dirname "$SCRIPT_DIR")}"
REQ_FILE="$PLUGIN_ROOT/server/requirements.txt"
VENV_DIR="$PLUGIN_ROOT/.venv"
VENV_PYTHON="$VENV_DIR/bin/python"

pick_python() {
    if command -v python3 >/dev/null 2>&1; then
        echo "python3"
    elif command -v python >/dev/null 2>&1; then
        echo "python"
    else
        echo "Error: Python 3.11+ is required for Refactory." >&2
        exit 1
    fi
}

python_deps_ready() {
    local py="$1"
    local bin_dir
    bin_dir="$(dirname "$py")"
    "$py" -c "import rope, libcst; from mcp.server.mcpserver import MCPServer" 2>/dev/null \
        && ([ -x "$bin_dir/ruff" ] || command -v ruff >/dev/null 2>&1) \
        && ([ -x "$bin_dir/ty" ] || command -v ty >/dev/null 2>&1)
}

# Create/sync isolated plugin-local virtualenv (avoids PEP 668 global pip failures).
if [ ! -x "$VENV_PYTHON" ] || ! python_deps_ready "$VENV_PYTHON"; then
    if command -v uv >/dev/null 2>&1; then
        if [ ! -x "$VENV_PYTHON" ]; then
            echo "Creating refactory virtualenv with uv..."
            uv venv --quiet "$VENV_DIR"
        fi
        echo "Installing refactory Python dependencies with uv..."
        uv pip install --quiet --python "$VENV_PYTHON" -r "$REQ_FILE"
    else
        BASE_PYTHON="$(pick_python)"
        if [ ! -x "$VENV_PYTHON" ]; then
            echo "Creating refactory virtualenv with $BASE_PYTHON..."
            "$BASE_PYTHON" -m venv "$VENV_DIR"
        fi
        echo "Installing refactory Python dependencies..."
        "$VENV_PYTHON" -m pip install --quiet -r "$REQ_FILE"
    fi
fi

# Check and install Node dependencies for ts-morph
TSMORPH_DIR="$PLUGIN_ROOT/server/tsmorph"
if [ -d "$TSMORPH_DIR" ] && ! PYTHONPATH="$PLUGIN_ROOT/server" "$VENV_PYTHON" -c \
    'from backends.typescript import TypeScriptBackend; raise SystemExit(TypeScriptBackend._check_dependencies() is not None)'; then
    if [ -f "$TSMORPH_DIR/node_modules/.package-lock.json" ] && [ ! -d "$TSMORPH_DIR/node_modules/.pnpm" ] && command -v npm >/dev/null 2>&1; then
        (cd "$TSMORPH_DIR" && npm install --no-package-lock --silent)
    elif command -v pnpm >/dev/null 2>&1; then
        echo "Installing ts-morph dependencies with pnpm..."
        (cd "$TSMORPH_DIR" && pnpm install --frozen-lockfile --silent)
    elif command -v npm >/dev/null 2>&1; then
        echo "Installing ts-morph dependencies with npm..."
        (cd "$TSMORPH_DIR" && npm install --no-package-lock --silent)
    else
        echo "Warning: No package manager found (pnpm/npm). TypeScript refactoring will not work."
    fi
fi

echo "Refactory dependencies ready."
