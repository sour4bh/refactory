"""LibCST-backed Python symbol discovery, exact Unicode offsets, and safe inline wrapping."""
from __future__ import annotations

from typing import Any

import libcst as cst
from libcst.metadata import MetadataWrapper, ParentNodeProvider, PositionProvider, ScopeProvider

_SAFE_INLINE_ATOM_TYPES = (
    cst.Name,
    cst.Integer,
    cst.Float,
    cst.Imaginary,
    cst.SimpleString,
    cst.ConcatenatedString,
    cst.FormattedString,
    cst.Ellipsis,
    cst.Attribute,
    cst.Subscript,
    cst.Call,
    cst.List,
    cst.Dict,
    cst.Set,
    cst.ListComp,
    cst.DictComp,
    cst.SetComp,
)


def position_to_offset(source: str, line: int, column: int) -> int:
    """Convert a 1-based Unicode (line, column) position to a character offset."""
    lines = source.splitlines(keepends=True)
    if line < 1 or line > len(lines):
        raise ValueError("line is out of range")
    line_text = lines[line - 1]
    visible = line_text.rstrip("\r\n")
    max_column = len(visible) + 1
    if column < 1 or column > max_column:
        raise ValueError("column is out of range")
    return sum(len(lines[index]) for index in range(line - 1)) + column - 1


def _parse_with_metadata(source: str) -> tuple[MetadataWrapper, dict[cst.CSTNode, Any], dict[cst.CSTNode, Any], dict[cst.CSTNode, Any]]:
    """Parse source with LibCST and resolve position, parent, and scope metadata."""
    try:
        module = cst.parse_module(source)
    except cst.ParserSyntaxError as exc:
        raise SyntaxError(str(exc)) from exc
    wrapper = MetadataWrapper(module)
    positions = wrapper.resolve(PositionProvider)
    parents = wrapper.resolve(ParentNodeProvider)
    scopes = wrapper.resolve(ScopeProvider)
    return wrapper, positions, parents, scopes


def _collect_target_names(target: cst.BaseAssignTargetExpression | cst.BaseExpression) -> list[cst.Name]:
    """Extract all bound Name nodes from an assignment target."""
    names: list[cst.Name] = []

    class _TargetCollector(cst.CSTVisitor):
        def visit_Name(self, node: cst.Name) -> bool:
            names.append(node)
            return False

        def visit_Attribute(self, node: cst.Attribute) -> bool:
            return False

        def visit_Subscript(self, node: cst.Subscript) -> bool:
            return False

    target.visit(_TargetCollector())
    return names


def resolve_named_candidate(
    source: str,
    name: str,
    *,
    line: int | None = None,
    column: int | None = None,
) -> dict[str, Any]:
    """Resolve a rename declaration candidate using LibCST positions and scopes.

    - Uses exact 1-based Unicode character columns on the identifier node itself,
      so keyword substrings (`def f`, `class s`, `async def a`) and non-ASCII
      characters never misalign offsets.
    - Also accepts the statement keyword column (e.g. `def`/`class`) when a
      caller passes a statement-level column selector.
    - Deduplicates repeated assignments to the same logical binding in one scope
      when no line/column selector is passed.
    """
    wrapper, positions, _parents, scopes = _parse_with_metadata(source)

    candidates: list[dict[str, Any]] = []

    def _add_candidate(
        kind: str,
        name_node: cst.Name,
        *,
        parameter: bool = False,
        stmt_node: cst.CSTNode | None = None,
    ) -> None:
        pos = positions[name_node]
        id_line = pos.start.line
        id_col = pos.start.column + 1
        alt_columns = {id_col}
        if stmt_node is not None:
            stmt_pos = positions[stmt_node]
            if stmt_pos.start.line == id_line:
                alt_columns.add(stmt_pos.start.column + 1)
        scope = scopes.get(name_node)
        candidates.append({
            "kind": kind,
            "line": id_line,
            "column": id_col,
            "alt_columns": alt_columns,
            "offset": position_to_offset(source, id_line, id_col),
            "parameter": parameter,
            "scope_id": id(scope) if scope is not None else id(name_node),
        })

    class _CandidateCollector(cst.CSTVisitor):
        def visit_FunctionDef(self, node: cst.FunctionDef) -> None:
            if node.name.value == name:
                _add_candidate("function", node.name, stmt_node=node)

        def visit_ClassDef(self, node: cst.ClassDef) -> None:
            if node.name.value == name:
                _add_candidate("class", node.name, stmt_node=node)

        def visit_Param(self, node: cst.Param) -> None:
            if node.name.value == name:
                _add_candidate("parameter", node.name, parameter=True)

        def visit_Assign(self, node: cst.Assign) -> None:
            for assign_target in node.targets:
                for bound in _collect_target_names(assign_target.target):
                    if bound.value == name:
                        _add_candidate("variable", bound)

        def visit_AnnAssign(self, node: cst.AnnAssign) -> None:
            if isinstance(node.target, cst.Name) and node.target.value == name:
                _add_candidate("variable", node.target)

        def visit_For(self, node: cst.For) -> None:
            for bound in _collect_target_names(node.target):
                if bound.value == name:
                    _add_candidate("variable", bound)

        def visit_WithItem(self, node: cst.WithItem) -> None:
            if node.asname is not None:
                for bound in _collect_target_names(node.asname.name):
                    if bound.value == name:
                        _add_candidate("variable", bound)

        def visit_ExceptHandler(self, node: cst.ExceptHandler) -> None:
            if node.name is not None and isinstance(node.name.name, cst.Name) and node.name.name.value == name:
                _add_candidate("variable", node.name.name)

    wrapper.visit(_CandidateCollector())

    def _matches(cand: dict[str, Any]) -> bool:
        if line is None:
            return True
        if cand["line"] != line:
            return False
        if column is None:
            return True
        return column in cand["alt_columns"]

    matching = [cand for cand in candidates if _matches(cand)]
    if not matching:
        raise ValueError(f"Symbol '{name}' not found in file")

    if line is not None:
        if len(matching) == 1:
            return matching[0]
        # Multiple candidates on the same line within the same scope (e.g. `x = x = 1`)
        scope_ids = {cand["scope_id"] for cand in matching}
        if len(scope_ids) == 1:
            return matching[0]
        raise ValueError(f"Symbol '{name}' is ambiguous at line {line}; pass column")

    # Deduplicate repeated bindings of the same logical symbol in one scope.
    by_scope: dict[int, dict[str, Any]] = {}
    for cand in matching:
        by_scope.setdefault(cand["scope_id"], cand)
    unique_bindings = list(by_scope.values())

    if len(unique_bindings) == 1:
        return unique_bindings[0]

    raise ValueError(f"Symbol '{name}' is ambiguous in file; pass line and column")


def find_move_symbol_offset(source: str, name: str) -> int:
    """Resolve a moveable top-level declaration's exact character offset."""
    wrapper, positions, _parents, _scopes = _parse_with_metadata(source)
    module = wrapper.module

    for stmt in module.body:
        if isinstance(stmt, cst.FunctionDef) and stmt.name.value == name:
            pos = positions[stmt.name]
            return position_to_offset(source, pos.start.line, pos.start.column + 1)

        if isinstance(stmt, cst.ClassDef) and stmt.name.value == name:
            pos = positions[stmt.name]
            return position_to_offset(source, pos.start.line, pos.start.column + 1)

        if isinstance(stmt, cst.SimpleStatementLine):
            for small in stmt.body:
                if isinstance(small, cst.Assign):
                    if len(small.targets) != 1:
                        if any(
                            bound.value == name
                            for assign_target in small.targets
                            for bound in _collect_target_names(assign_target.target)
                        ):
                            raise ValueError(
                                f"cannot move '{name}' from a multi-target or destructuring assignment; split it first"
                            )
                        continue
                    target = small.targets[0].target
                    if not isinstance(target, cst.Name):
                        if any(bound.value == name for bound in _collect_target_names(target)):
                            raise ValueError(
                                f"cannot move '{name}' from a multi-target or destructuring assignment; split it first"
                            )
                        continue
                    if target.value == name:
                        pos = positions[target]
                        return position_to_offset(source, pos.start.line, pos.start.column + 1)

                if isinstance(small, cst.AnnAssign):
                    target = small.target
                    if not isinstance(target, cst.Name):
                        if any(bound.value == name for bound in _collect_target_names(target)):
                            raise ValueError(
                                f"cannot move '{name}' from a multi-target or destructuring assignment; split it first"
                            )
                        continue
                    if target.value == name:
                        pos = positions[target]
                        return position_to_offset(source, pos.start.line, pos.start.column + 1)

    raise ValueError(f"Symbol '{name}' not found in file")


def _enclosing_assignment(
    name_node: cst.CSTNode,
    parents: dict[cst.CSTNode, cst.CSTNode],
) -> cst.Assign | cst.AnnAssign | None:
    """Return the Assign/AnnAssign whose target directly binds name_node."""
    parent = parents.get(name_node)
    if isinstance(parent, cst.AssignTarget):
        grandparent = parents.get(parent)
        if isinstance(grandparent, cst.Assign):
            return grandparent
    if isinstance(parent, cst.AnnAssign) and parent.target is name_node:
        return parent
    return None


def _is_safe_inline_rhs(rhs: cst.BaseExpression) -> bool:
    """True when Rope can substitute rhs verbatim without risking precedence corruption."""
    if isinstance(rhs, _SAFE_INLINE_ATOM_TYPES):
        return True
    if bool(rhs.lpar) and bool(rhs.rpar):
        return True
    return False


def wrap_inline_rhs_if_unsafe(
    source: str,
    line: int,
    column: int,
) -> tuple[str, bool, int, int]:
    """Wrap an unsafe inline variable's RHS in parentheses via LibCST.

    Resolves the variable assignment whether ``(line, column)`` points at the
    assignment target *or* at a reference/use site. Returns
    ``(modified_source, did_wrap, adjusted_line, adjusted_column)``.
    """
    try:
        wrapper, positions, parents, scopes = _parse_with_metadata(source)
    except SyntaxError:
        return source, False, line, column

    try:
        position_to_offset(source, line, column)
    except ValueError:
        return source, False, line, column

    target_name: cst.Name | None = None

    class _NameFinder(cst.CSTVisitor):
        def visit_Name(self, node: cst.Name) -> None:
            nonlocal target_name
            if target_name is not None:
                return
            pos = positions[node]
            start_col = pos.start.column + 1
            end_col = pos.end.column + 1
            if pos.start.line == line and start_col <= column < end_col:
                target_name = node

    wrapper.visit(_NameFinder())
    if target_name is None:
        return source, False, line, column

    assign_node = _enclosing_assignment(target_name, parents)
    if assign_node is None:
        scope = scopes.get(target_name)
        if scope is not None and target_name in scope.accesses:
            for access in scope.accesses[target_name]:
                for referent in access.referents:
                    candidate_assign = _enclosing_assignment(referent.node, parents)
                    if candidate_assign is not None:
                        assign_node = candidate_assign
                        break
                if assign_node is not None:
                    break

    if assign_node is None or assign_node.value is None:
        return source, False, line, column

    rhs = assign_node.value
    if _is_safe_inline_rhs(rhs):
        return source, False, line, column

    rhs_pos = positions[rhs]

    class _RhsWrapper(cst.CSTTransformer):
        def leave_Assign(self, original_node: cst.Assign, updated_node: cst.Assign) -> cst.Assign:
            if original_node is assign_node:
                return updated_node.with_changes(
                    value=updated_node.value.with_changes(
                        lpar=(cst.LeftParen(), *updated_node.value.lpar),
                        rpar=(*updated_node.value.rpar, cst.RightParen()),
                    )
                )
            return updated_node

        def leave_AnnAssign(self, original_node: cst.AnnAssign, updated_node: cst.AnnAssign) -> cst.AnnAssign:
            if original_node is assign_node and updated_node.value is not None:
                return updated_node.with_changes(
                    value=updated_node.value.with_changes(
                        lpar=(cst.LeftParen(), *updated_node.value.lpar),
                        rpar=(*updated_node.value.rpar, cst.RightParen()),
                    )
                )
            return updated_node

    wrapped_module = wrapper.module.visit(_RhsWrapper())
    wrapped_source = wrapped_module.code

    # If the user pointed at a use site later on the exact same line (e.g. `s = 2 + 3; return s * s`),
    # shift the column right by 2 characters for the inserted `(` and `)`.
    adjusted_column = column
    if line == rhs_pos.end.line and column > rhs_pos.end.column:
        adjusted_column = column + 2

    return wrapped_source, True, line, adjusted_column
