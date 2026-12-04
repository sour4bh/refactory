#!/bin/bash
# Run refactory tests
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

cd "$PROJECT_ROOT"

if [ -x "$PROJECT_ROOT/.venv/bin/python" ] && "$PROJECT_ROOT/.venv/bin/python" -c "import pytest" 2>/dev/null; then
    PYTHON="$PROJECT_ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON="python3"
else
    PYTHON="python"
fi

# Install test and project dependencies if needed
if ! "$PYTHON" -c "import pytest, pytest_asyncio, rope, libcst; from mcp.server.mcpserver import MCPServer" 2>/dev/null; then
    echo "Installing Python dependencies..."
    "$PYTHON" -m pip install -r "$PROJECT_ROOT/server/requirements.txt" pytest pytest-asyncio
fi

# Ensure TypeScript engine dependencies are installed when pnpm/npm is available
TSMORPH_DIR="$PROJECT_ROOT/server/tsmorph"
if [ -d "$TSMORPH_DIR" ] && ! PYTHONPATH="$PROJECT_ROOT/server" "$PYTHON" -c \
    'from backends.typescript import TypeScriptBackend; raise SystemExit(TypeScriptBackend._check_dependencies() is not None)'; then
    if command -v pnpm >/dev/null 2>&1; then
        echo "Installing ts-morph dependencies with pnpm..."
        (cd "$TSMORPH_DIR" && pnpm install --frozen-lockfile --silent)
    elif command -v npm >/dev/null 2>&1; then
        echo "Installing ts-morph dependencies with npm..."
        (cd "$TSMORPH_DIR" && npm install --no-package-lock --silent)
    fi
fi

# Run tests. pyproject.toml sets testpaths=["tests"], so a bare run covers
# the full suite while explicit paths and -k filters pass through unchanged.
echo "Running tests..."
if [ "$#" -gt 0 ]; then
    PYTHONPATH="$PROJECT_ROOT/server:$PYTHONPATH" "$PYTHON" -m pytest "$@"
else
    PYTHONPATH="$PROJECT_ROOT/server:$PYTHONPATH" "$PYTHON" -m pytest -v
fi

# Gate the plugin packaging whenever the claude CLI is available.
if command -v claude >/dev/null 2>&1; then
    echo "Validating plugin packaging..."
    claude plugin validate "$PROJECT_ROOT" --strict
fi
