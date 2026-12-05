"""Generic, language- and platform-agnostic Declarative Quality Gate evaluator.

Target repositories declare deterministic static rules in
``.control-plane/quality_gates.yaml`` (for example, JSON/tsconfig assertions,
forbidden/required regex patterns, or mandatory artifact checks). No target-
specific platform assumptions live in Control Plane core Python code.
"""

from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from control_plane.tools.workspace import ExecutionWorkspace

DEFAULT_QUALITY_GATES_PATH = ".control-plane/quality_gates.yaml"

_IGNORED_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)
_HASH_COMMENT_SUFFIXES = frozenset({".py", ".sh", ".bash", ".pl", ".rb", ".yaml", ".yml", ".toml"})


class QualityGateRule(BaseModel):
    """Single declarative static quality rule."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    description: str = ""
    kind: Literal["json_assert", "forbidden_regex", "required_regex", "file_exists"]
    severity: Literal["error", "warning"] = "error"
    if_exists: bool = False
    file: str | None = None
    field: str | None = None
    equals: Any = None
    case_insensitive: bool = False
    glob: str | list[str] | None = None
    pattern: str | None = None
    ignore_case: bool = False
    ignore_line_comments: bool = False
    exclude_globs: list[str] = Field(default_factory=list)
    message: str = ""


class QualityGatesFile(BaseModel):
    """Schema for ``.control-plane/quality_gates.yaml``."""

    model_config = ConfigDict(extra="forbid")

    version: str = "1"
    gates: list[QualityGateRule] = Field(default_factory=list)


class QualityGateViolation(BaseModel):
    """Pinpoint finding emitted by a declarative quality gate rule."""

    model_config = ConfigDict(extra="forbid")

    rule_id: str
    severity: Literal["error", "warning"]
    file_path: str
    line: int | None = None
    message: str


class QualityGateReport(BaseModel):
    """Aggregate result returned from evaluating workspace quality gates."""

    model_config = ConfigDict(extra="forbid")

    loaded_from: str
    rules_evaluated: int
    passed: bool
    violations: list[QualityGateViolation] = Field(default_factory=list)
    warnings: list[QualityGateViolation] = Field(default_factory=list)
    summary: str
    raw_output: str


def _resolve_safe_path(ws_root: Path, rel_path: str) -> Path:
    if not rel_path or rel_path.strip() == "":
        raise ValueError("Path must be non-empty.")
    candidate_rel = Path(rel_path)
    if candidate_rel.is_absolute():
        raise ValueError(f"Absolute path not permitted in quality gate: {rel_path!r}")
    resolved = (ws_root / candidate_rel).resolve()
    if resolved != ws_root and ws_root not in resolved.parents:
        raise ValueError(f"Path traversal blocked in quality gate: {rel_path!r}")
    return resolved


def _strip_jsonc_comments_and_trailing_commas(raw: str) -> str:
    """Strip // and /* */ comments and trailing commas outside JSON string literals."""
    out: list[str] = []
    n = len(raw)
    i = 0
    in_string = False
    escaped = False

    while i < n:
        ch = raw[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "/":
                i += 2
                while i < n and raw[i] not in ("\n", "\r"):
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                    if raw[i] == "\n":
                        out.append("\n")
                    i += 1
                i += 2
                continue

        out.append(ch)
        i += 1

    cleaned = "".join(out)
    # Remove trailing commas before closing '}' or ']' outside strings.
    result: list[str] = []
    m = len(cleaned)
    j = 0
    in_string = False
    escaped = False
    while j < m:
        ch = cleaned[j]
        if in_string:
            result.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            j += 1
            continue
        if ch == '"':
            in_string = True
            result.append(ch)
            j += 1
            continue
        if ch == ",":
            k = j + 1
            while k < m and cleaned[k] in " \t\r\n":
                k += 1
            if k < m and cleaned[k] in "}]":
                j += 1
                continue
        result.append(ch)
        j += 1
    return "".join(result)


def _iter_glob_files(
    ws_root: Path,
    glob_spec: str | list[str],
    exclude_globs: list[str],
) -> list[Path]:
    patterns = [glob_spec] if isinstance(glob_spec, str) else list(glob_spec)
    matched: dict[str, Path] = {}
    for pat in patterns:
        if not pat or Path(pat).is_absolute() or ".." in Path(pat).parts:
            raise ValueError(f"Unsafe glob pattern in quality gate: {pat!r}")
        for candidate in ws_root.glob(pat):
            if not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if ws_root not in resolved.parents and resolved != ws_root:
                continue
            rel_posix = resolved.relative_to(ws_root).as_posix()
            if any(part in _IGNORED_DIRS for part in Path(rel_posix).parts[:-1]):
                continue
            if any(fnmatch.fnmatch(rel_posix, ex) for ex in exclude_globs):
                continue
            matched[rel_posix] = resolved
    return [matched[key] for key in sorted(matched)]


def _mask_comments_preserve_lines(text: str, *, suffix: str) -> str:
    """Replace comment content outside quotes with spaces, keeping line count identical."""
    allow_hash = suffix.lower() in _HASH_COMMENT_SUFFIXES
    out: list[str] = []
    n = len(text)
    i = 0
    quote: str | None = None
    escaped = False

    while i < n:
        ch = text[i]
        if quote is not None:
            out.append(ch)
            if ch == "\n":
                quote = None
                escaped = False
            elif escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            i += 1
            continue

        if ch in ('"', "'"):
            quote = ch
            out.append(ch)
            i += 1
            continue

        # Block comment /* ... */
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            out.extend((" ", " "))
            i += 2
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    out.extend((" ", " "))
                    i += 2
                    break
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            continue

        # Line comment // ... (start of line or preceded by whitespace to avoid URLs like https://)
        if (
            ch == "/"
            and i + 1 < n
            and text[i + 1] == "/"
            and (i == 0 or text[i - 1] in " \t\r\n")
        ):
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue

        # Hash comment # ... for hash-comment languages
        if allow_hash and ch == "#":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _lookup_dot_field(data: Any, field_path: str) -> tuple[bool, Any]:
    current = data
    for part in field_path.split("."):
        if not isinstance(current, dict) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _values_equal(actual: Any, expected: Any, *, case_insensitive: bool) -> bool:
    if case_insensitive and isinstance(actual, str) and isinstance(expected, str):
        return actual.strip().lower() == expected.strip().lower()
    return bool(actual == expected and type(actual) is type(expected)) if isinstance(
        expected, bool
    ) or isinstance(actual, bool) else actual == expected


def _record_finding(
    finding: QualityGateViolation,
    violations: list[QualityGateViolation],
    warnings: list[QualityGateViolation],
) -> None:
    if finding.severity == "warning":
        warnings.append(finding)
    else:
        violations.append(finding)


def _evaluate_rule(
    rule: QualityGateRule,
    ws_root: Path,
    violations: list[QualityGateViolation],
    warnings: list[QualityGateViolation],
) -> None:
    if rule.kind == "file_exists":
        if not rule.file:
            _record_finding(
                QualityGateViolation(
                    rule_id=rule.id,
                    severity="error",
                    file_path=DEFAULT_QUALITY_GATES_PATH,
                    message="Rule kind 'file_exists' requires 'file'.",
                ),
                violations,
                warnings,
            )
            return
        try:
            target = _resolve_safe_path(ws_root, rule.file)
        except ValueError as exc:
            _record_finding(
                QualityGateViolation(
                    rule_id=rule.id,
                    severity="error",
                    file_path=rule.file,
                    message=str(exc),
                ),
                violations,
                warnings,
            )
            return
        if not target.is_file():
            _record_finding(
                QualityGateViolation(
                    rule_id=rule.id,
                    severity=rule.severity,
                    file_path=rule.file,
                    message=rule.message or f"Required file missing: {rule.file}",
                ),
                violations,
                warnings,
            )
        return

    if rule.kind == "json_assert":
        if not rule.file or not rule.field:
            _record_finding(
                QualityGateViolation(
                    rule_id=rule.id,
                    severity="error",
                    file_path=rule.file or DEFAULT_QUALITY_GATES_PATH,
                    message="Rule kind 'json_assert' requires both 'file' and 'field'.",
                ),
                violations,
                warnings,
            )
            return
        try:
            target = _resolve_safe_path(ws_root, rule.file)
        except ValueError as exc:
            _record_finding(
                QualityGateViolation(
                    rule_id=rule.id,
                    severity="error",
                    file_path=rule.file,
                    message=str(exc),
                ),
                violations,
                warnings,
            )
            return
        if not target.is_file():
            if not rule.if_exists:
                _record_finding(
                    QualityGateViolation(
                        rule_id=rule.id,
                        severity=rule.severity,
                        file_path=rule.file,
                        message=rule.message or f"JSON file not found: {rule.file}",
                    ),
                    violations,
                    warnings,
                )
            return
        try:
            raw_json = _strip_jsonc_comments_and_trailing_commas(target.read_text(encoding="utf-8"))
            parsed = json.loads(raw_json)
        except (OSError, json.JSONDecodeError) as exc:
            _record_finding(
                QualityGateViolation(
                    rule_id=rule.id,
                    severity=rule.severity,
                    file_path=rule.file,
                    message=f"Failed to parse JSON file '{rule.file}': {exc}",
                ),
                violations,
                warnings,
            )
            return
        found, actual = _lookup_dot_field(parsed, rule.field)
        if not found or not _values_equal(
            actual, rule.equals, case_insensitive=rule.case_insensitive
        ):
            _record_finding(
                QualityGateViolation(
                    rule_id=rule.id,
                    severity=rule.severity,
                    file_path=rule.file,
                    line=1,
                    message=rule.message
                    or f"Expected '{rule.field}' == {rule.equals!r}, found {actual!r}",
                ),
                violations,
                warnings,
            )
        return

    # forbidden_regex / required_regex
    if not rule.glob or not rule.pattern:
        _record_finding(
            QualityGateViolation(
                rule_id=rule.id,
                severity="error",
                file_path=DEFAULT_QUALITY_GATES_PATH,
                message=f"Rule kind '{rule.kind}' requires both 'glob' and 'pattern'.",
            ),
            violations,
            warnings,
        )
        return

    try:
        flags = re.IGNORECASE if rule.ignore_case else 0
        compiled = re.compile(rule.pattern, flags)
    except re.error as exc:
        _record_finding(
            QualityGateViolation(
                rule_id=rule.id,
                severity="error",
                file_path=DEFAULT_QUALITY_GATES_PATH,
                message=f"Invalid regex in rule '{rule.id}': {exc}",
            ),
            violations,
            warnings,
        )
        return

    try:
        files = _iter_glob_files(ws_root, rule.glob, rule.exclude_globs)
    except ValueError as exc:
        _record_finding(
            QualityGateViolation(
                rule_id=rule.id,
                severity="error",
                file_path=str(rule.glob),
                message=str(exc),
            ),
            violations,
            warnings,
        )
        return

    if not files:
        if rule.kind == "required_regex" and not rule.if_exists:
            _record_finding(
                QualityGateViolation(
                    rule_id=rule.id,
                    severity=rule.severity,
                    file_path=str(rule.glob),
                    message=rule.message or f"No files matched required_regex glob: {rule.glob!r}",
                ),
                violations,
                warnings,
            )
        return

    for file_path in files:
        rel_path = file_path.relative_to(ws_root).as_posix()
        try:
            content = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            _record_finding(
                QualityGateViolation(
                    rule_id=rule.id,
                    severity="error",
                    file_path=rel_path,
                    message=f"Unable to read file '{rel_path}': {exc}",
                ),
                violations,
                warnings,
            )
            continue

        scannable = (
            _mask_comments_preserve_lines(content, suffix=file_path.suffix)
            if rule.ignore_line_comments
            else content
        )

        if rule.kind == "forbidden_regex":
            for lineno, line_text in enumerate(scannable.splitlines(), start=1):
                match = compiled.search(line_text)
                if match:
                    _record_finding(
                        QualityGateViolation(
                            rule_id=rule.id,
                            severity=rule.severity,
                            file_path=rel_path,
                            line=lineno,
                            message=rule.message
                            or f"Forbidden pattern matched ({match.group(0)!r})",
                        ),
                        violations,
                        warnings,
                    )
        else:  # required_regex
            if compiled.search(scannable) is None:
                _record_finding(
                    QualityGateViolation(
                        rule_id=rule.id,
                        severity=rule.severity,
                        file_path=rel_path,
                        line=1,
                        message=rule.message
                        or f"Required pattern {rule.pattern!r} not found in '{rel_path}'",
                    ),
                    violations,
                    warnings,
                )


def evaluate_workspace_quality_gates(
    workspace: ExecutionWorkspace,
    config_rel_path: str = DEFAULT_QUALITY_GATES_PATH,
) -> QualityGateReport | None:
    """Evaluate ``.control-plane/quality_gates.yaml`` if present in ``workspace``.

    Returns ``None`` when no declarative quality gate file exists in the workspace.
    """
    ws_root = Path(workspace.info().workspace_root).resolve()
    try:
        config_path = _resolve_safe_path(ws_root, config_rel_path)
    except ValueError as exc:
        return QualityGateReport(
            loaded_from=config_rel_path,
            rules_evaluated=0,
            passed=False,
            violations=[
                QualityGateViolation(
                    rule_id="config-path",
                    severity="error",
                    file_path=config_rel_path,
                    message=str(exc),
                )
            ],
            summary=f"quality_gates invalid path: {exc}",
            raw_output=f"{exc}\n",
        )

    if not config_path.is_file():
        return None

    try:
        raw_yaml = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        spec = QualityGatesFile.model_validate(raw_yaml)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        msg = f"Invalid quality_gates YAML schema in '{config_rel_path}': {exc}"
        return QualityGateReport(
            loaded_from=config_rel_path,
            rules_evaluated=0,
            passed=False,
            violations=[
                QualityGateViolation(
                    rule_id="config-invalid",
                    severity="error",
                    file_path=config_rel_path,
                    message=msg,
                )
            ],
            summary=f"quality_gates schema error in {config_rel_path}",
            raw_output=msg + "\n",
        )

    violations: list[QualityGateViolation] = []
    warnings: list[QualityGateViolation] = []
    for rule in spec.gates:
        _evaluate_rule(rule, ws_root, violations, warnings)

    passed = len(violations) == 0
    lines = [
        f"Evaluated {len(spec.gates)} declarative quality gate(s) from {config_rel_path}: "
        f"{len(violations)} error(s), {len(warnings)} warning(s)."
    ]
    for v in violations + warnings:
        loc = f"{v.file_path}:{v.line}" if v.line else v.file_path
        lines.append(f"[{v.severity.upper()}] [{v.rule_id}] {loc} — {v.message}")

    summary = (
        f"quality_gates passed ({len(spec.gates)} rules)"
        if passed
        else f"quality_gates failed ({len(violations)} violation(s))"
    )
    return QualityGateReport(
        loaded_from=config_rel_path,
        rules_evaluated=len(spec.gates),
        passed=passed,
        violations=violations,
        warnings=warnings,
        summary=summary,
        raw_output="\n".join(lines) + "\n",
    )
