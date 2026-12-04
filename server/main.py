#!/usr/bin/env python
"""
Refactory MCP Server - Token-efficient codebase refactoring tools.

Provides shared cross-language tools plus Python-only extras and TypeScript
workspace operations, powered by mcp 2.x MCPServer and strict Pydantic schemas.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, Tool
from pydantic import StrictBool, StrictInt, ValidationError

from backends.python import PythonBackend
from backends.python_tools import SKIP_DIR_NAMES
from backends.typescript import TypeScriptBackend
from schemas import (
    TOOL_MODELS,
    TYPESCRIPT_ONLY,
    ApplyFlag,
    CompanionsSpec,
    ExternalComputedFiles,
    PropRule,
    ReplaceTarget,
)
from validation import validate_position_selector

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger("refactory")

mcp = MCPServer("refactory")

BACKENDS = {
    "python": PythonBackend,
    "typescript": TypeScriptBackend,
}
_BACKEND_INSTANCES: dict[str, Any] = {}
_BACKEND_LOCK = threading.Lock()

EXTENSION_MAP = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "typescript",
    ".jsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".mjs": "typescript",
    ".cjs": "typescript",
}

TS_EXTENSIONS = frozenset({ext for ext, lang in EXTENSION_MAP.items() if lang == "typescript"})
TS_MARKERS = frozenset({"tsconfig.json", "jsconfig.json", "package.json", "pnpm-workspace.yaml"})

PREVIEW_MESSAGE = "Preview only. To apply these changes, call the same tool with apply: true."

MUTATING_TOOLS = frozenset({
    *TYPESCRIPT_ONLY,
    "move_module",
    "move_symbol",
    "rename_symbol",
    "organize_imports",
    "extract_variable",
    "extract_function",
    "inline_symbol",
})

# Hold this in the worker thread so a cancelled MCP call cannot release it
# while Node/Rope is still committing. Sibling member roots can overlap.
_write_lock = threading.Lock()


def detect_language(file_path: str) -> str:
    """Detect language from file extension."""
    ext = Path(file_path).suffix.lower()
    lang = EXTENSION_MAP.get(ext)
    if not lang:
        raise ValueError(f"Unsupported file type: {ext}. Supported: {list(EXTENSION_MAP.keys())}")
    return lang


def get_backend(language: str):
    """Return a cached refactoring backend instance for language."""
    backend_cls = BACKENDS.get(language)
    if not backend_cls:
        raise ValueError(f"Unsupported language: {language}. Supported: {list(BACKENDS.keys())}")
    with _BACKEND_LOCK:
        instance = _BACKEND_INSTANCES.get(language)
        if instance is None or not isinstance(instance, backend_cls):
            instance = backend_cls()
            _BACKEND_INSTANCES[language] = instance
        return instance


def format_apply_result(result: dict[str, Any], apply_changes: bool) -> dict[str, Any]:
    """Expose apply-mode semantics at the MCP boundary."""
    formatted = dict(result)
    formatted.pop("dry_run", None)
    formatted["apply"] = apply_changes
    if result.get("success") and not apply_changes:
        formatted["message"] = PREVIEW_MESSAGE
    return formatted


def require_project_root(arguments: dict[str, Any]) -> str:
    """Return the required absolute project root for a tool call."""
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be a JSON object")
    project_root = arguments.get("project_root")
    if not project_root or not isinstance(project_root, str):
        raise ValueError("project_root is required and must be an absolute path")
    root = Path(project_root).expanduser()
    if not root.is_absolute():
        raise ValueError(f"project_root must be an absolute path: {project_root}")
    if not root.is_dir():
        raise ValueError(f"Project root does not exist: {project_root}")
    return str(root)


def _project_has_typescript_footprint(project_root: str) -> bool:
    """True when project_root contains TS/JS files or JS/TS workspace manifests."""
    root = Path(project_root)
    for marker in TS_MARKERS:
        if (root / marker).exists():
            return True
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES and not d.endswith(".egg-info")]
        for filename in filenames:
            if filename in TS_MARKERS or Path(filename).suffix.lower() in TS_EXTENSIONS:
                return True
    return False


def _validate_arguments(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Validate incoming arguments with the tool's strict Pydantic model."""
    model_cls = TOOL_MODELS.get(name)
    if model_cls is None:
        raise ValueError(f"Unknown tool: {name}")
    # Keep the explicit project_root message before generic Pydantic errors.
    require_project_root(arguments)
    try:
        validated = model_cls.model_validate(arguments)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(part) for part in first.get("loc", ()))
        msg = first.get("msg", str(exc))
        raise ValueError(f"Invalid parameter '{loc}': {msg}" if loc else msg) from None
    return validated.model_dump(exclude_none=True)


def _dispatch_apply(name: str, arguments: dict[str, Any], project_root: str) -> dict[str, Any]:
    """Serialize mutations for this server process."""
    with _write_lock:
        return _dispatch_tool(name, arguments, project_root, False)


def _dispatch_tool(name: str, arguments: dict[str, Any], project_root: str, dry_run: bool) -> dict[str, Any]:
    """Run one tool synchronously; called from a worker thread."""
    path_field = {"move_module": "source", "move_symbol": "source_file", "rename_symbol": "file"}.get(name)
    if name in TYPESCRIPT_ONLY or (path_field and Path(arguments[path_field]).suffix.lower() != ".py"):
        backend = get_backend("typescript")
        return backend.run_operation(name, arguments, project_root, dry_run)
    if path_field:
        unsupported = {
            "diff",
            "diff_limit",
            "export_as",
            "companions",
            "external_computed_files",
            "fail_on_new_errors",
        }.intersection(arguments)
        if unsupported:
            raise ValueError(f"{', '.join(sorted(unsupported))} not supported for Python files")

    if name == "move_module":
        source = arguments["source"]
        target = arguments["target"]
        overwrite = arguments.get("overwrite") is True
        language = detect_language(source)
        backend = get_backend(language)
        result = backend.move_module(
            source,
            target,
            project_root,
            dry_run,
            overwrite=overwrite,
        )

    elif name == "move_symbol":
        source_file = arguments["source_file"]
        symbol_name = arguments["symbol_name"]
        target_file = arguments["target_file"]
        language = detect_language(source_file)
        backend = get_backend(language)
        result = backend.move_symbol(
            source_file,
            symbol_name,
            target_file,
            project_root,
            dry_run,
        )

    elif name == "rename_symbol":
        file = arguments["file"]
        old_name = arguments["old_name"]
        new_name = arguments["new_name"]
        line, column = validate_position_selector(
            arguments.get("line"),
            arguments.get("column"),
        )
        language = detect_language(file)
        backend = get_backend(language)
        result = backend.rename_symbol(
            file,
            old_name,
            new_name,
            project_root,
            dry_run,
            line=line,
            column=column,
        )

    elif name == "validate_imports":
        language = arguments.get("language")
        results = []
        warnings = []
        accepted = []
        if language == "python" and "external_computed_files" in arguments:
            raise ValueError("external_computed_files not supported for Python files")
        languages = [language] if language else list(BACKENDS.keys())
        for lang in languages:
            if (
                lang == "typescript"
                and language is None
                and TypeScriptBackend._check_dependencies() is not None
                and not _project_has_typescript_footprint(project_root)
            ):
                continue
            try:
                backend = get_backend(lang)
                if lang == "typescript":
                    report = backend.run_operation("validate_imports", arguments, project_root, True)
                    warnings.extend(report.get("warnings", []))
                    accepted = report.get("accepted_computed_imports", [])
                    lang_result = report["errors"]
                else:
                    lang_result = backend.validate_imports(project_root)
            except Exception as exc:
                logger.exception(f"{lang} validate_imports failed")
                results.append({
                    "language": lang,
                    "errors": [{
                        "file": "",
                        "line": 0,
                        "error": f"{lang} validation could not run: {exc}",
                        "type": "backend_error",
                    }],
                })
                continue
            if lang_result:
                results.append({"language": lang, "errors": lang_result})
        result = {"valid": len(results) == 0, "issues": results}
        if warnings:
            result["warnings"] = warnings
        if accepted:
            result["accepted_computed_imports"] = accepted

    elif name == "organize_imports":
        if detect_language(arguments["file"]) != "python":
            raise ValueError(f"organize_imports only supports Python files: {arguments['file']}")
        backend = get_backend("python")
        result = backend.organize_imports(
            arguments["file"],
            project_root,
            dry_run,
        )

    elif name == "extract_variable":
        if detect_language(arguments["file"]) != "python":
            raise ValueError(f"extract_variable only supports Python files: {arguments['file']}")
        backend = get_backend("python")
        result = backend.extract_variable(
            file=arguments["file"],
            new_name=arguments["new_name"],
            start_line=arguments["start_line"],
            start_column=arguments["start_column"],
            end_line=arguments["end_line"],
            end_column=arguments["end_column"],
            project_root=project_root,
            dry_run=dry_run,
        )

    elif name == "extract_function":
        if detect_language(arguments["file"]) != "python":
            raise ValueError(f"extract_function only supports Python files: {arguments['file']}")
        backend = get_backend("python")
        result = backend.extract_function(
            file=arguments["file"],
            new_name=arguments["new_name"],
            start_line=arguments["start_line"],
            start_column=arguments["start_column"],
            end_line=arguments["end_line"],
            end_column=arguments["end_column"],
            project_root=project_root,
            dry_run=dry_run,
        )

    elif name == "inline_symbol":
        if detect_language(arguments["file"]) != "python":
            raise ValueError(f"inline_symbol only supports Python files: {arguments['file']}")
        backend = get_backend("python")
        result = backend.inline_symbol(
            file=arguments["file"],
            line=arguments["line"],
            column=arguments["column"],
            project_root=project_root,
            dry_run=dry_run,
        )

    else:
        raise ValueError(f"Unknown tool: {name}")

    return result


async def _execute_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
    """Validate and execute a tool call, always returning structured JSON."""
    try:
        validated = _validate_arguments(name, arguments)
        project_root = require_project_root(validated)
        apply_changes = validated.get("apply") is True
        dry_run = not apply_changes

        if name in MUTATING_TOOLS and apply_changes:
            result = await asyncio.to_thread(_dispatch_apply, name, validated, project_root)
        else:
            result = await asyncio.to_thread(_dispatch_tool, name, validated, project_root, dry_run)

        if name != "validate_imports":
            result = format_apply_result(result, apply_changes)

        return CallToolResult(
            is_error=False,
            content=[TextContent(type="text", text=json.dumps(result, indent=2))],
        )

    except Exception as exc:
        logger.exception(f"Tool {name} failed")
        return CallToolResult(
            is_error=True,
            content=[TextContent(type="text", text=json.dumps({"error": str(exc)}))],
        )


def _non_none(raw: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in raw.items() if value is not None}


@mcp.tool(name="move_module", description="Move a file and update importers.")
async def tool_move_module(
    source: str,
    target: str,
    project_root: str,
    apply: ApplyFlag = False,
    overwrite: StrictBool = False,
    export_as: str | None = None,
    companions: CompanionsSpec | None = None,
    fail_on_new_errors: StrictBool | None = None,
    external_computed_files: ExternalComputedFiles | None = None,
    diff: StrictBool | None = None,
    diff_limit: StrictInt | None = None,
) -> CallToolResult:
    return await _execute_tool("move_module", _non_none(locals()))


@mcp.tool(name="move_symbol", description="Move a top-level declaration and update references.")
async def tool_move_symbol(
    source_file: str,
    symbol_name: str,
    target_file: str,
    project_root: str,
    apply: ApplyFlag = False,
    fail_on_new_errors: StrictBool | None = None,
    external_computed_files: ExternalComputedFiles | None = None,
    diff: StrictBool | None = None,
    diff_limit: StrictInt | None = None,
) -> CallToolResult:
    return await _execute_tool("move_symbol", _non_none(locals()))


@mcp.tool(
    name="rename_symbol",
    description="Rename a binding or TypeScript Type.member; optional 1-based selectors.",
)
async def tool_rename_symbol(
    file: str,
    old_name: str,
    new_name: str,
    project_root: str,
    apply: ApplyFlag = False,
    line: StrictInt | None = None,
    column: StrictInt | None = None,
    fail_on_new_errors: StrictBool | None = None,
    external_computed_files: ExternalComputedFiles | None = None,
    diff: StrictBool | None = None,
    diff_limit: StrictInt | None = None,
) -> CallToolResult:
    return await _execute_tool("rename_symbol", _non_none(locals()))


@mcp.tool(name="delete_module", description="Delete an unreferenced file and its exports.")
async def tool_delete_module(
    source: str,
    project_root: str,
    apply: ApplyFlag = False,
    companions: CompanionsSpec | None = None,
    fail_on_new_errors: StrictBool | None = None,
    external_computed_files: ExternalComputedFiles | None = None,
    diff: StrictBool | None = None,
    diff_limit: StrictInt | None = None,
) -> CallToolResult:
    return await _execute_tool("delete_module", _non_none(locals()))


@mcp.tool(name="replace_module", description="Redirect a file or package entry to one or more modules.")
async def tool_replace_module(
    source: str,
    project_root: str,
    target: str | None = None,
    names: dict[str, str | ReplaceTarget] | None = None,
    rename_local: StrictBool | None = None,
    apply: ApplyFlag = False,
    fail_on_new_errors: StrictBool | None = None,
    external_computed_files: ExternalComputedFiles | None = None,
    diff: StrictBool | None = None,
    diff_limit: StrictInt | None = None,
) -> CallToolResult:
    return await _execute_tool("replace_module", _non_none(locals()))


@mcp.tool(name="rewrite_props", description="Transform JSX attributes on one component export.")
async def tool_rewrite_props(
    module: str,
    export_name: str,
    rules: list[PropRule],
    project_root: str,
    fail_on_manual: StrictBool | None = None,
    apply: ApplyFlag = False,
    fail_on_new_errors: StrictBool | None = None,
    external_computed_files: ExternalComputedFiles | None = None,
    diff: StrictBool | None = None,
    diff_limit: StrictInt | None = None,
) -> CallToolResult:
    return await _execute_tool("rewrite_props", _non_none(locals()))


@mcp.tool(name="batch", description="Run ordered TypeScript operations in one transaction.")
async def tool_batch(
    project_root: str,
    operations: list[dict[str, Any]] | None = None,
    payload_file: str | None = None,
    apply: ApplyFlag = False,
    fail_on_new_errors: StrictBool | None = None,
    external_computed_files: ExternalComputedFiles | None = None,
    diff: StrictBool | None = None,
    diff_limit: StrictInt | None = None,
) -> CallToolResult:
    return await _execute_tool("batch", _non_none(locals()))


@mcp.tool(
    name="validate_imports",
    description=(
        "Check for refactor-related import and name-resolution errors after restructuring. "
        "This is a narrow safety probe, not a full compiler or linter run."
    ),
)
async def tool_validate_imports(
    project_root: str,
    language: Literal["python", "typescript"] | None = None,
    external_computed_files: ExternalComputedFiles | None = None,
) -> CallToolResult:
    return await _execute_tool("validate_imports", _non_none(locals()))


@mcp.tool(
    name="organize_imports",
    description="Python-only: organize imports in a Python module using ruff.",
)
async def tool_organize_imports(
    file: str,
    project_root: str,
    apply: ApplyFlag = False,
) -> CallToolResult:
    return await _execute_tool("organize_imports", _non_none(locals()))


@mcp.tool(
    name="extract_variable",
    description="Python-only: extract the selected expression into a variable using Rope.",
)
async def tool_extract_variable(
    file: str,
    new_name: str,
    start_line: StrictInt,
    start_column: StrictInt,
    end_line: StrictInt,
    end_column: StrictInt,
    project_root: str,
    apply: ApplyFlag = False,
) -> CallToolResult:
    return await _execute_tool("extract_variable", _non_none(locals()))


@mcp.tool(
    name="extract_function",
    description="Python-only: extract the selected statements into a function using Rope.",
)
async def tool_extract_function(
    file: str,
    new_name: str,
    start_line: StrictInt,
    start_column: StrictInt,
    end_line: StrictInt,
    end_column: StrictInt,
    project_root: str,
    apply: ApplyFlag = False,
) -> CallToolResult:
    return await _execute_tool("extract_function", _non_none(locals()))


@mcp.tool(
    name="inline_symbol",
    description="Python-only: inline a selected local variable, parameter, or function using Rope.",
)
async def tool_inline_symbol(
    file: str,
    line: StrictInt,
    column: StrictInt,
    project_root: str,
    apply: ApplyFlag = False,
) -> CallToolResult:
    return await _execute_tool("inline_symbol", _non_none(locals()))


async def list_tools() -> list[Tool]:
    """List available refactoring tools (delegates to MCPServer)."""
    return await mcp.list_tools()


async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent] | CallToolResult:
    """Execute a refactoring tool off the event loop, serializing overlapping writes."""
    result = await _execute_tool(name, arguments)
    if result.is_error:
        return result
    return list(result.content)


async def main():
    """Run the MCP server over stdio."""
    await mcp.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
