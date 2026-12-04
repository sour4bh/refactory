"""Subprocess adapters for Python static analysis and import organization (ruff, ty)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize
from pathlib import Path
from typing import Any

SKIP_DIR_NAMES = frozenset({
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    ".env",
    "build",
    "dist",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ropeproject",
    "node_modules",
    "site-packages",
    ".eggs",
})

TY_EXCLUDE_PATTERNS = (
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    ".env",
    "build",
    "dist",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ropeproject",
    "node_modules",
    "site-packages",
    ".eggs",
    "*.egg-info",
)

_IMPORT_NOT_FOUND_RE = re.compile(r"Cannot resolve imported module `([^`]+)`")
_MISSING_MEMBER_RE = re.compile(r"Module `([^`]+)` has no member `([^`]+)`")

_SERVER_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SERVER_DIR.parent


def _resolve_cli(name: str) -> str:
    """Locate a CLI executable, preferring the current Python environment's bin dir."""
    env_bin = Path(sys.executable).resolve().parent
    for candidate_name in (name, f"{name}.exe"):
        candidate = env_bin / candidate_name
        if candidate.is_file():
            return str(candidate)
    found = shutil.which(name)
    if found:
        return found
    raise RuntimeError(
        f"'{name}' CLI is not installed or not on PATH. "
        f"Install refactory Python dependencies (pip install {name} or run hooks/install-deps.sh)."
    )


def _should_skip_rel_path(rel_posix: str) -> bool:
    """Defense-in-depth skip check matching Refactory's standard excluded directories."""
    parts = Path(rel_posix).parts[:-1]
    for part in parts:
        if part in SKIP_DIR_NAMES or part.endswith(".egg-info"):
            return True
    return False


def _extra_sys_paths(root: Path) -> list[str]:
    """Collect non-environment sys.path directories (e.g. PYTHONPATH / test fixtures).

    Excludes the MCP server's own interpreter site-packages and repo directories so
    Refactory's own dependencies do not mask missing imports in the target project.
    """
    prefixes: list[Path] = []
    for raw in (sys.prefix, sys.base_prefix, getattr(sys, "exec_prefix", ""), getattr(sys, "base_exec_prefix", "")):
        if raw:
            try:
                prefixes.append(Path(raw).resolve())
            except OSError:
                pass

    ignored_roots = {_SERVER_DIR, _REPO_ROOT, root.resolve()}
    extra: list[str] = []
    seen: set[Path] = set()

    for entry in sys.path:
        if not entry or entry == ".":
            continue
        try:
            resolved = Path(entry).resolve()
        except OSError:
            continue
        if not resolved.is_dir() or resolved in seen:
            continue
        if resolved in ignored_roots:
            continue
        if any(resolved == pref or resolved.is_relative_to(pref) for pref in prefixes):
            continue
        # Skip parent directories containing the refactory repo itself (e.g. pytest root)
        if _SERVER_DIR.is_relative_to(resolved):
            continue
        seen.add(resolved)
        extra.append(str(resolved))

    return extra


def organize_imports_with_ruff(
    file: str,
    file_path: Path,
    root: Path,
    dry_run: bool,
) -> dict[str, Any]:
    """Organize imports in a Python module using ruff (isort + unused-import removal)."""
    ruff_bin = _resolve_cli("ruff")
    rel_file = file_path.resolve().relative_to(root).as_posix()
    cmd = [
        ruff_bin,
        "check",
        "--select",
        "I,F401",
        "--fix",
        "--no-cache",
    ]
    if dry_run:
        cmd.append("--diff")
    cmd.append(rel_file)

    proc = subprocess.run(
        cmd,
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    # ruff exit codes: 0 = clean / fixed, 1 = fixable/unfixable lint issues remain (expected with --diff), 2 = fatal error
    if proc.returncode >= 2:
        detail = (proc.stderr or proc.stdout).strip() or f"ruff exited with status {proc.returncode}"
        raise RuntimeError(f"ruff organize_imports failed: {detail}")

    result: dict[str, Any] = {
        "success": True,
        "dry_run": dry_run,
        "file": file,
        "affected_files": [file],
    }
    if dry_run:
        diff_text = proc.stdout.strip()
        result["preview"] = diff_text if diff_text else "No import changes needed."
    return result


def _run_ty(
    ty_bin: str,
    cwd: Path,
    extra_search_paths: list[str],
    targets: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Invoke `ty check` in gitlab JSON format filtered to import/syntax rules."""
    cmd = [
        ty_bin,
        "check",
        "--output-format",
        "gitlab",
        "--no-progress",
        "--ignore",
        "all",
        "--error",
        "import-not-found",
        "--error",
        "missing-module-member",
    ]
    for pattern in TY_EXCLUDE_PATTERNS:
        cmd.extend(["--exclude", pattern])
    for search_path in extra_search_paths:
        cmd.extend(["--extra-search-path", search_path])
    if targets:
        cmd.extend(targets)

    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    # ty exit codes: 0 = clean, 1 = check errors, 2 = syntax/io/config errors, >=101 = panic
    stdout = proc.stdout.strip()
    if not stdout:
        if proc.returncode not in (0, 1):
            detail = proc.stderr.strip() or f"ty exited with status {proc.returncode}"
            raise RuntimeError(f"ty check failed: {detail}")
        return []
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        detail = proc.stderr.strip() or stdout[:400]
        raise RuntimeError(f"ty check returned non-JSON output: {detail}") from exc
    if not isinstance(parsed, list):
        raise RuntimeError(f"ty check returned unexpected payload type: {type(parsed).__name__}")
    return parsed


def _map_ty_item(item: dict[str, Any], rel_path: str) -> dict[str, Any] | None:
    """Convert one ty gitlab diagnostic into Refactory's validate_imports error format."""
    check_name = item.get("check_name", "")
    description = item.get("description", "")
    begin = item.get("location", {}).get("positions", {}).get("begin", {})
    line = int(begin.get("line", 0) or 0)

    if check_name in {"import-not-found", "unresolved-import"}:
        match = _IMPORT_NOT_FOUND_RE.search(description)
        target = match.group(1) if match else description
        return {
            "file": rel_path,
            "line": line,
            "import": target,
            "type": "unresolved_import",
            "error": description,
        }

    if check_name in {"missing-module-member", "unresolved-attribute"}:
        match = _MISSING_MEMBER_RE.search(description)
        entry: dict[str, Any] = {
            "file": rel_path,
            "line": line,
            "type": "unresolved_import_name",
            "error": description,
        }
        if match:
            entry["import"] = match.group(1)
            entry["name"] = match.group(2)
        return entry

    if check_name == "invalid-syntax":
        return {
            "file": rel_path,
            "line": line,
            "error": description,
            "type": "syntax_error",
        }

    if check_name == "io":
        return {
            "file": rel_path,
            "line": line,
            "error": description,
            "type": "unreadable",
        }

    return None


def _validate_pep263_shadow(
    ty_bin: str,
    root: Path,
    rel_path: str,
    extra_search_paths: list[str],
) -> list[dict[str, Any]]:
    """Decode a PEP 263 non-UTF-8 Python file and validate its UTF-8 copy with ty."""
    full_path = root / rel_path
    try:
        with tokenize.open(full_path) as handle:
            decoded = handle.read()
    except Exception as exc:
        return [{
            "file": rel_path,
            "line": 0,
            "error": f"could not analyze this file: {exc}",
            "type": "unreadable",
        }]

    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp).resolve()
        shadow_file = tmp_root / rel_path
        shadow_file.parent.mkdir(parents=True, exist_ok=True)
        shadow_file.write_text(decoded, encoding="utf-8")
        raw_items = _run_ty(
            ty_bin,
            tmp_root,
            [str(root), *extra_search_paths],
            targets=[rel_path],
        )
        mapped: list[dict[str, Any]] = []
        for item in raw_items:
            entry = _map_ty_item(item, rel_path)
            if entry is not None:
                mapped.append(entry)
        return mapped


def validate_imports_with_ty(root: Path) -> list[dict[str, Any]]:
    """Validate Python imports and syntax across project_root using ty."""
    ty_bin = _resolve_cli("ty")
    extra_paths = _extra_sys_paths(root)
    raw_items = _run_ty(ty_bin, root, extra_paths)

    errors: list[dict[str, Any]] = []
    seen_pep263: set[str] = set()

    for item in raw_items:
        raw_path = item.get("location", {}).get("path", "")
        if not raw_path:
            continue
        rel_path = Path(raw_path).as_posix()
        if _should_skip_rel_path(rel_path):
            continue

        check_name = item.get("check_name", "")
        description = item.get("description", "")
        if check_name == "io" and "UTF-8" in description:
            if rel_path not in seen_pep263:
                seen_pep263.add(rel_path)
                errors.extend(_validate_pep263_shadow(ty_bin, root, rel_path, extra_paths))
            continue

        entry = _map_ty_item(item, rel_path)
        if entry is not None:
            errors.append(entry)

    return errors
