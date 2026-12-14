"""Strict Pydantic v2 schemas for Refactory MCP tools."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictInt, model_validator

LiteralValue = str | int | float | bool
CompanionsSpec = Literal["auto"] | list[str]
ApplyFlag = Annotated[bool, BeforeValidator(lambda value: value is True)]
ExternalComputedFiles = Annotated[
    list[Annotated[str, Field(min_length=1)]],
    Field(
        description=(
            "Paths or globs whose import, require or URL loaders that the engine cannot bound "
            "only access external artifacts (TypeScript). Their literal paths stay checked."
        )
    ),
]

TYPESCRIPT_ONLY = frozenset({"delete_module", "batch", "replace_module", "rewrite_props"})


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PropReplacement(_StrictModel):
    prop: str
    value: LiteralValue | None = None


class PropRule(_StrictModel):
    prop: str
    equals: LiteralValue | None = None
    absent: StrictBool | None = None
    to_child: Literal["start", "end"] | None = Field(
        default=None,
        description="Move the attribute value into JSX children.",
    )
    value: LiteralValue | None = Field(
        default=None,
        description="Literal child to insert for an absent prop.",
    )
    replace: list[PropReplacement] | None = None

    @model_validator(mode="after")
    def _validate_one_action(self) -> PropRule:
        has_replace = self.replace is not None
        has_to_child = self.to_child is not None
        if has_replace == has_to_child:
            raise ValueError("Each prop rule must specify exactly one of 'replace' or 'to_child'")
        return self


class ReplaceTarget(_StrictModel):
    target: str
    name: str | None = None


class WorkspaceCommonArgs(_StrictModel):
    project_root: str = Field(description="Absolute project or workspace member directory.")
    apply: ApplyFlag = Field(
        default=False,
        description="Apply changes to files. Omit or false to preview only.",
    )
    fail_on_new_errors: StrictBool | None = Field(
        default=None,
        description="Refuse new import errors (TypeScript).",
    )
    external_computed_files: ExternalComputedFiles | None = None
    diff: StrictBool | None = Field(
        default=None,
        description="Include unified diffs (TypeScript).",
    )
    diff_limit: StrictInt | None = Field(
        default=None,
        ge=18,
        description="Maximum diff bytes (TypeScript).",
    )


class MoveModuleArgs(WorkspaceCommonArgs):
    source: str
    target: str
    overwrite: StrictBool = False
    export_as: str | None = Field(
        default=None,
        description="Destination package export, e.g. ./button.",
    )
    companions: CompanionsSpec | None = Field(
        default=None,
        description="Move or delete explicit asset paths, or auto-select exclusive neighbours.",
    )


class MoveSymbolArgs(WorkspaceCommonArgs):
    source_file: str
    symbol_name: str
    target_file: str


class RenameSymbolArgs(WorkspaceCommonArgs):
    file: str
    old_name: str
    new_name: str
    line: StrictInt | None = Field(default=None, ge=1)
    column: StrictInt | None = Field(default=None, ge=1)


class DeleteModuleArgs(WorkspaceCommonArgs):
    source: str
    companions: CompanionsSpec | None = Field(
        default=None,
        description="Move or delete explicit asset paths, or auto-select exclusive neighbours.",
    )


class ReplaceModuleArgs(WorkspaceCommonArgs):
    source: str
    target: str | None = None
    names: dict[str, str | ReplaceTarget] | None = None
    rename_local: StrictBool | None = None

    @model_validator(mode="after")
    def _validate_destination(self) -> ReplaceModuleArgs:
        if self.target is None and self.names is None:
            raise ValueError("replace_module requires 'target' or 'names'")
        return self


class RewritePropsArgs(WorkspaceCommonArgs):
    module: str
    export_name: str
    rules: list[PropRule] = Field(min_length=1)
    fail_on_manual: StrictBool | None = None


class BatchArgs(WorkspaceCommonArgs):
    operations: list[dict[str, Any]] | None = Field(
        default=None,
        description="Each step has operation and the corresponding tool's fields.",
    )
    payload_file: str | None = Field(
        default=None,
        description="Project-relative file containing the batch JSON object.",
    )

    @model_validator(mode="after")
    def _validate_source(self) -> BatchArgs:
        if (self.operations is None) == (self.payload_file is None):
            raise ValueError("batch requires exactly one of 'operations' or 'payload_file'")
        return self


class ValidateImportsArgs(_StrictModel):
    project_root: str = Field(description="Absolute root directory of the project")
    language: Literal["python", "typescript"] | None = Field(
        default=None,
        description="Language to validate (validates all if not specified)",
    )
    external_computed_files: ExternalComputedFiles | None = None


class OrganizeImportsArgs(_StrictModel):
    file: str = Field(description="Python file whose imports should be organized")
    project_root: str = Field(description="Absolute root directory of the project")
    apply: ApplyFlag = Field(
        default=False,
        description="Apply changes to files. Omit or false to preview only.",
    )


class ExtractSelectionArgs(_StrictModel):
    file: str = Field(description="Python file containing the selection")
    new_name: str = Field(description="Name of the extracted symbol")
    start_line: StrictInt = Field(ge=1, description="1-based start line")
    start_column: StrictInt = Field(ge=1, description="1-based start column")
    end_line: StrictInt = Field(ge=1, description="1-based end line")
    end_column: StrictInt = Field(ge=1, description="1-based end column (exclusive)")
    project_root: str = Field(description="Absolute root directory of the project")
    apply: ApplyFlag = Field(
        default=False,
        description="Apply changes to files. Omit or false to preview only.",
    )


class InlineSymbolArgs(_StrictModel):
    file: str = Field(description="Python file containing the symbol reference")
    line: StrictInt = Field(ge=1, description="1-based line containing the symbol")
    column: StrictInt = Field(ge=1, description="1-based column containing the symbol")
    project_root: str = Field(description="Absolute root directory of the project")
    apply: ApplyFlag = Field(
        default=False,
        description="Apply changes to files. Omit or false to preview only.",
    )


TOOL_MODELS: dict[str, type[BaseModel]] = {
    "move_module": MoveModuleArgs,
    "move_symbol": MoveSymbolArgs,
    "rename_symbol": RenameSymbolArgs,
    "delete_module": DeleteModuleArgs,
    "replace_module": ReplaceModuleArgs,
    "rewrite_props": RewritePropsArgs,
    "batch": BatchArgs,
    "validate_imports": ValidateImportsArgs,
    "organize_imports": OrganizeImportsArgs,
    "extract_variable": ExtractSelectionArgs,
    "extract_function": ExtractSelectionArgs,
    "inline_symbol": InlineSymbolArgs,
}
