"""Regression tests for de-handrolled libraries and audit hardening fixes."""
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "server"))


class TestPythonRuffAndTy:
    """Tests for ruff-backed organize_imports and ty-backed validate_imports."""

    def test_organize_imports_clean_file_does_not_crash(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        project.mkdir()
        mod = project / "clean.py"
        mod.write_text("import os\n\nprint(os.getcwd())\n")

        preview = python_backend.organize_imports("clean.py", str(project), dry_run=True)
        applied = python_backend.organize_imports("clean.py", str(project), dry_run=False)

        assert preview["success"]
        assert preview["preview"]
        assert applied["success"]
        assert mod.read_text() == "import os\n\nprint(os.getcwd())\n"

    def test_validate_imports_accepts_stdlib_and_conditional_exports(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        project.mkdir()
        (project / "cond.py").write_text("if True:\n    COND_VAL = 1\n")
        (project / "use.py").write_text(
            "from collections import defaultdict, deque\n"
            "from datetime import datetime, timezone, timedelta\n"
            "from re import IGNORECASE\n"
            "from cond import COND_VAL\n"
        )

        errors = python_backend.validate_imports(str(project))
        assert errors == []

    def test_validate_imports_supports_src_layout(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        pkg = project / "src" / "mypkg"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("")
        (pkg / "mod.py").write_text("VALUE = 42\n")
        (pkg / "use.py").write_text("from mypkg.mod import VALUE\n")

        errors = python_backend.validate_imports(str(project))
        assert errors == []


class TestPythonLibCSTAndRopeHardening:
    """Tests for LibCST offset/inline accuracy and Rope safety guards."""

    @pytest.mark.parametrize(
        ("source", "old_name", "new_name", "expected"),
        [
            ("def f():\n    return 1\n\ndef use():\n    return f()\n", "f", "func", "return func()"),
            ("def d():\n    return 1\n", "d", "delta", "def delta():"),
            ("def e():\n    return 1\n", "e", "echo", "def echo():"),
            ("class s:\n    pass\n", "s", "State", "class State:"),
            ("async def a():\n    return 1\n", "a", "alpha", "async def alpha():"),
        ],
    )
    def test_rename_keyword_substring_names(self, python_backend, tmp_path, source, old_name, new_name, expected):
        project = tmp_path / "proj"
        project.mkdir()
        mod = project / "mod.py"
        mod.write_text(source)

        result = python_backend.rename_symbol("mod.py", old_name, new_name, str(project), dry_run=False)
        assert result["success"]
        assert expected in mod.read_text()

    def test_rename_reassigned_local_without_selector(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        project.mkdir()
        mod = project / "calc.py"
        mod.write_text("def work():\n    total = 0\n    total = total + 1\n    return total\n")

        result = python_backend.rename_symbol("calc.py", "total", "acc", str(project), dry_run=False)
        assert result["success"]
        content = mod.read_text()
        assert "acc = 0" in content
        assert "return acc" in content

    def test_rename_unicode_param_and_identifier_column(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        project.mkdir()
        mod = project / "uni.py"
        mod.write_text("def greet(π, name):\n    return name\n")

        result = python_backend.rename_symbol(
            "uni.py", "name", "person", str(project), dry_run=False, line=1, column=14
        )
        assert result["success"]
        assert "def greet(π, person):" in mod.read_text()

        fn_mod = project / "fn.py"
        fn_mod.write_text("def foo():\n    return 1\n\ndef outer():\n    def foo():\n        return 2\n    return foo()\n")
        res_fn = python_backend.rename_symbol(
            "fn.py", "foo", "bar", str(project), dry_run=False, line=1, column=5
        )
        assert res_fn["success"]
        assert "def bar():" in fn_mod.read_text()

    def test_inline_symbol_preserves_precedence_at_use_site(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        project.mkdir()
        mod = project / "calc.py"
        mod.write_text("def calc():\n    s = 2 + 3\n    return s * s\n")

        result = python_backend.inline_symbol(file="calc.py", line=3, column=12, project_root=str(project), dry_run=False)
        assert result["success"]
        ns: dict[str, Any] = {}
        exec(mod.read_text(), ns)
        assert ns["calc"]() == 25

    def test_inline_symbol_wraps_multi_paren_rhs(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        project.mkdir()
        mod = project / "calc.py"
        mod.write_text("def calc():\n    s = (1 + 2) + (3 + 4)\n    return s * 2\n")

        result = python_backend.inline_symbol(file="calc.py", line=2, column=5, project_root=str(project), dry_run=False)
        assert result["success"]
        ns: dict[str, Any] = {}
        exec(mod.read_text(), ns)
        assert ns["calc"]() == 20

    def test_inline_symbol_safe_list_atom_previews_cleanly(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        project.mkdir()
        mod = project / "atom.py"
        mod.write_text("def f():\n    items = [1, 2]\n    return len(items)\n")

        result = python_backend.inline_symbol(file="atom.py", line=2, column=5, project_root=str(project), dry_run=True)
        assert result["success"]
        assert result["preview"]

    def test_inline_symbol_unicode_variable_name(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        project.mkdir()
        mod = project / "uni.py"
        mod.write_text("def calc():\n    π = 2 + 3\n    return π * π\n")

        result = python_backend.inline_symbol(file="uni.py", line=2, column=5, project_root=str(project), dry_run=False)
        assert result["success"]
        ns: dict[str, Any] = {}
        exec(mod.read_text(), ns)
        assert ns["calc"]() == 25

    def test_move_module_refuses_intermediate_collision(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        (project / "a").mkdir(parents=True)
        (project / "b").mkdir(parents=True)
        (project / "a" / "__init__.py").write_text("")
        (project / "b" / "__init__.py").write_text("")
        (project / "a" / "foo.py").write_text("X = 1\n")
        (project / "b" / "foo.py").write_text("EXISTING = 2\n")

        with pytest.raises(ValueError, match="intermediate path"):
            python_backend.move_module("a/foo.py", "b/bar.py", str(project), dry_run=False)

        assert (project / "a" / "foo.py").read_text() == "X = 1\n"
        assert (project / "b" / "foo.py").read_text() == "EXISTING = 2\n"
        assert not (project / "b" / "bar.py").exists()

    def test_move_module_rejects_init_py(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        (project / "pkg").mkdir(parents=True)
        (project / "pkg" / "__init__.py").write_text("X = 1\n")

        with pytest.raises(ValueError, match="__init__.py"):
            python_backend.move_module("pkg/__init__.py", "pkg2/__init__.py", str(project), dry_run=False)

    def test_move_module_same_folder_rename_preview_lists_consumers(self, python_backend, tmp_path):
        project = tmp_path / "proj"
        (project / "pkg").mkdir(parents=True)
        (project / "pkg" / "__init__.py").write_text("")
        (project / "pkg" / "source.py").write_text("def answer():\n    return 42\n")
        (project / "pkg" / "consumer.py").write_text("from pkg.source import answer\nV = answer()\n")

        result = python_backend.move_module("pkg/source.py", "pkg/moved.py", str(project), dry_run=True)
        assert result["success"]
        assert "pkg/consumer.py" in result["affected_files"]
        assert "from pkg.moved import answer" in result["preview"]
        assert not (project / ".ropeproject").exists()

    def test_rope_does_not_create_ropeproject_folder(self, python_backend, temp_python_project):
        python_backend.rename_symbol("src/utils.py", "helper_func", "assist_func", str(temp_python_project), dry_run=True)
        assert not (temp_python_project / ".ropeproject").exists()
        python_backend.rename_symbol("src/utils.py", "helper_func", "assist_func", str(temp_python_project), dry_run=False)
        assert not (temp_python_project / ".ropeproject").exists()


class TestFastMcpStrictValidation:
    """Tests for FastMCP + Pydantic strict schema validation and caching."""

    @pytest.mark.asyncio
    async def test_overwrite_string_false_rejected(self, temp_python_project):
        from main import call_tool

        (temp_python_project / "src" / "storage").mkdir()
        (temp_python_project / "src" / "storage" / "__init__.py").write_text("")
        target = temp_python_project / "src" / "storage" / "db.py"
        target.write_text("KEEP_ME = True\n")

        result = await call_tool("move_module", {
            "source": "src/db.py",
            "target": "src/storage/db.py",
            "project_root": str(temp_python_project),
            "overwrite": "false",
            "apply": True,
        })
        assert result.is_error
        assert target.read_text() == "KEEP_ME = True\n"

    @pytest.mark.asyncio
    async def test_bool_rejected_for_line_selector(self, temp_python_project):
        from main import call_tool

        result = await call_tool("rename_symbol", {
            "file": "src/utils.py",
            "old_name": "helper_func",
            "new_name": "assist_func",
            "project_root": str(temp_python_project),
            "line": True,
        })
        assert result.is_error

    @pytest.mark.asyncio
    async def test_python_only_tools_reject_typescript_files(self, tmp_path):
        from main import call_tool

        project = tmp_path / "proj"
        project.mkdir()
        (project / "app.ts").write_text("export const x = 1;\n")

        result = await call_tool("organize_imports", {
            "file": "app.ts",
            "project_root": str(project),
        })
        assert result.is_error
        data = json.loads(result.content[0].text)
        assert "only supports Python files" in data["error"]

    @pytest.mark.asyncio
    async def test_validate_imports_skips_missing_ts_on_pure_python_repo(self, temp_python_project, monkeypatch):
        from backends import typescript as ts_mod
        from main import call_tool

        monkeypatch.setattr(
            ts_mod.TypeScriptBackend,
            "_check_dependencies",
            staticmethod(lambda: "ts-morph is not installed"),
        )

        result = await call_tool("validate_imports", {
            "project_root": str(temp_python_project),
        })
        assert isinstance(result, list)
        data = json.loads(result[0].text)
        assert data["valid"] is True

    def test_get_backend_caches_instance(self):
        from main import get_backend

        first = get_backend("typescript")
        second = get_backend("typescript")
        assert first is second


class TestTypeScriptDeHandrolling:
    """Tests for yaml-based pnpm-workspace parsing, NodeNext diagnostics, and Unicode identifiers."""

    def test_pnpm_workspace_flow_sequence_and_comments(self, typescript_backend, tmp_path):
        ws = tmp_path / "ws"
        (ws / "packages" / "ui").mkdir(parents=True)
        (ws / "packages" / "app").mkdir(parents=True)
        (ws / "pnpm-workspace.yaml").write_text('# workspace config\npackages: ["packages/*"]\n')
        (ws / "packages" / "ui" / "package.json").write_text('{"name":"@acme/ui","exports":{"./btn":"./btn.ts"}}')
        (ws / "packages" / "app" / "package.json").write_text('{"name":"@acme/app","dependencies":{"@acme/ui":"workspace:*"}}')
        (ws / "packages" / "ui" / "btn.ts").write_text("export const btn = 1;\n")
        (ws / "packages" / "app" / "main.ts").write_text('import { btn } from "@acme/ui/btn";\nexport const v = btn;\n')

        result = typescript_backend.run_operation(
            "move_module",
            {"source": "packages/ui/btn.ts", "target": "packages/ui/button.ts"},
            str(ws),
            dry_run=True,
        )
        assert result["success"]
        assert "packages/ui/package.json" in result["affected_files"]

    def test_invalid_pnpm_workspace_yaml_reports_actionable_error(self, typescript_backend, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "pnpm-workspace.yaml").write_text("packages: [unclosed\n")

        with pytest.raises(RuntimeError, match="pnpm-workspace.yaml"):
            typescript_backend.validate_imports(str(ws))

    def test_nodenext_missing_js_extension_flagged(self, typescript_backend, tmp_path):
        proj = tmp_path / "nodenext"
        (proj / "src").mkdir(parents=True)
        (proj / "package.json").write_text('{"type":"module"}')
        (proj / "tsconfig.json").write_text(json.dumps({
            "compilerOptions": {"target": "ES2022", "module": "NodeNext", "moduleResolution": "NodeNext"},
            "include": ["src/**/*"],
        }))
        (proj / "src" / "helper.mts").write_text("export const x = 1;\n")
        (proj / "src" / "main.mts").write_text('import { x } from "./helper";\nexport const y = x;\n')

        errors = typescript_backend.validate_imports(str(proj))
        assert any(err.get("code") in {2834, 2835} for err in errors), errors

    def test_typescript_rename_supports_unicode_identifier(self, typescript_backend, tmp_path):
        proj = tmp_path / "uni_ts"
        (proj / "src").mkdir(parents=True)
        (proj / "tsconfig.json").write_text('{"compilerOptions":{"module":"ESNext"},"include":["src/**/*"]}')
        mod = proj / "src" / "item.ts"
        mod.write_text("export const item = 1;\nexport const out = item;\n")

        result = typescript_backend.run_operation(
            "rename_symbol",
            {"file": "src/item.ts", "old_name": "item", "new_name": "café"},
            str(proj),
            dry_run=False,
        )
        assert result["success"]
        assert "export const café = 1;" in mod.read_text()
