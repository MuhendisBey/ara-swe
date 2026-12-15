"""ExecutionWorkspace port & V1 LocalBranchWorkspace implementation (ADR-018 / D36)."""

from __future__ import annotations

import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from control_plane.domain.errors import PolicyViolationError, WorkspaceSecurityError


class WorkspaceInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_root: str
    task_id: str
    branch_name: str
    base_branch: str
    head_commit: str


class CommandResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int


class ExecutionWorkspace(Protocol):
    def info(self) -> WorkspaceInfo: ...

    def resolve_path(self, relative_path: str) -> Path: ...

    def read_text(self, relative_path: str) -> str: ...

    def write_text(self, relative_path: str, content: str) -> Path: ...

    def list_files(self, subdir: str = ".") -> list[str]: ...

    def run_command(self, command: str, *, timeout_seconds: int = 120) -> CommandResult: ...

    def run_argv(
        self,
        argv: list[str],
        *,
        timeout_seconds: int = 120,
        env_overrides: dict[str, str] | None = None,
    ) -> CommandResult: ...

    def git_diff(self, *, base_ref: str | None = None) -> str: ...

    def git_commit(self, message: str, *, add_all: bool = True) -> str: ...


_DEFAULT_FORBIDDEN_PATTERNS = [
    r"\brm\s+-rf\s+/",
    r"\bgit\s+push\s+--force\b",
    r"\bgit\s+reset\s+--hard\b",
    r"\bcurl\b.*\|\s*(?:bash|sh)\b",
    r"\bsudo\b",
    r"\bchmod\s+777\b",
]


class LocalBranchWorkspace:
    """Isolated task branch workspace (agent/task-<task_id>) with strict path jail and single-writer lock."""

    def __init__(
        self,
        repo_path: str | Path,
        *,
        task_id: str,
        base_branch: str = "main",
        forbidden_patterns: list[str] | None = None,
        protected_branches: set[str] | None = None,
        bootstrap_if_empty: bool = True,
        start_point: str | None = None,
    ) -> None:
        self._root = Path(repo_path).resolve()
        self._task_id = task_id
        self._base_branch = base_branch
        self._start_point = start_point or base_branch
        self._branch_name = f"agent/task-{task_id}"
        self._protected_branches = set(protected_branches or {"main", "master"})
        self._write_lock = threading.Lock()
        patterns = forbidden_patterns if forbidden_patterns is not None else _DEFAULT_FORBIDDEN_PATTERNS
        self._forbidden_regexes = [re.compile(p, re.IGNORECASE) for p in patterns]
        self._ensure_repository_initialized(bootstrap_if_empty=bootstrap_if_empty)
        self._ensure_task_branch()

    def _assert_safe_bootstrap_root(self) -> None:
        if len(self._root.parts) <= 2 or self._root == Path.home().resolve():
            raise WorkspaceSecurityError(
                f"Refusing to bootstrap Git repository at unsafe root {self._root}",
                details={"workspace_root": str(self._root)},
            )
        if self._root.exists():
            ignored = {
                ".venv",
                "venv",
                "node_modules",
                "__pycache__",
                "target",
                "CMakeFiles",
                ".control-plane-build",
            }
            for current, dirnames, _filenames in os.walk(self._root):
                current_path = Path(current)
                rel = current_path.relative_to(self._root)
                if len(rel.parts) >= 3:
                    dirnames[:] = []
                    continue
                if current_path != self._root and (current_path / ".git").exists():
                    raise WorkspaceSecurityError(
                        f"Refusing to bootstrap Git repository inside umbrella directory {self._root}",
                        details={"workspace_root": str(self._root), "nested_repo": str(current_path)},
                    )
                dirnames[:] = [d for d in dirnames if d not in ignored and d != ".git"]

    def _has_head_commit(self) -> bool:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=self._root,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0

    def _ensure_repository_initialized(self, *, bootstrap_if_empty: bool) -> None:
        git_dir = self._root / ".git"
        if not git_dir.exists():
            if not bootstrap_if_empty:
                raise WorkspaceSecurityError(
                    f"Workspace root {self._root} is not a Git repository",
                    details={"workspace_root": str(self._root)},
                )
            self._assert_safe_bootstrap_root()
            self._root.mkdir(parents=True, exist_ok=True)
            self._run_git("init", "-b", self._base_branch)
            self._run_git(
                "-c",
                "user.name=ControlPlaneAgent",
                "-c",
                "user.email=control-plane@example.invalid",
                "commit",
                "--allow-empty",
                "-m",
                "chore: bootstrap empty repository",
            )
            return

        if not self._has_head_commit():
            if not bootstrap_if_empty:
                raise WorkspaceSecurityError(
                    f"Workspace repository {self._root} has no commits on HEAD",
                    details={"workspace_root": str(self._root)},
                )
            self._run_git("symbolic-ref", "HEAD", f"refs/heads/{self._base_branch}")
            self._run_git(
                "-c",
                "user.name=ControlPlaneAgent",
                "-c",
                "user.email=control-plane@example.invalid",
                "commit",
                "--allow-empty",
                "-m",
                "chore: bootstrap empty repository",
            )

    @property
    def root(self) -> Path:
        return self._root

    @property
    def branch_name(self) -> str:
        return self._branch_name

    def _run_git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=self._root,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise WorkspaceSecurityError(
                f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}",
                details={"returncode": proc.returncode},
            )
        return proc.stdout.strip()

    def _current_branch(self) -> str:
        return self._run_git("rev-parse", "--abbrev-ref", "HEAD")

    def _ensure_task_branch(self) -> None:
        with self._write_lock:
            existing = self._run_git("branch", "--list", self._branch_name)
            if existing:
                self._run_git("checkout", self._branch_name)
            else:
                self._run_git("checkout", "-b", self._branch_name, self._start_point)

    def _assert_not_protected_branch(self) -> None:
        branch = self._current_branch()
        if branch in self._protected_branches:
            raise WorkspaceSecurityError(
                f"Direct mutation of protected branch {branch!r} is forbidden",
                details={"branch": branch, "expected_branch": self._branch_name},
            )
        if branch != self._branch_name:
            raise WorkspaceSecurityError(
                f"Workspace checked out on unexpected branch {branch!r}; expected {self._branch_name!r}",
                details={"branch": branch, "expected_branch": self._branch_name},
            )

    def info(self) -> WorkspaceInfo:
        return WorkspaceInfo(
            workspace_root=str(self._root),
            task_id=self._task_id,
            branch_name=self._branch_name,
            base_branch=self._base_branch,
            head_commit=self._run_git("rev-parse", "HEAD"),
        )

    def resolve_path(self, relative_path: str) -> Path:
        if not relative_path:
            raise WorkspaceSecurityError("Empty relative path is forbidden")
        raw_path = Path(relative_path)
        if raw_path.is_absolute():
            candidate = raw_path.resolve()
        else:
            candidate = (self._root / raw_path).resolve()
        if not candidate.is_relative_to(self._root):
            raise WorkspaceSecurityError(
                f"Path traversal outside workspace_root rejected: {relative_path!r}",
                details={"workspace_root": str(self._root), "resolved": str(candidate)},
            )
        if ".git" in candidate.relative_to(self._root).parts:
            raise WorkspaceSecurityError(
                f"Direct access to .git metadata is forbidden: {relative_path!r}"
            )
        return candidate

    def read_text(self, relative_path: str) -> str:
        target = self.resolve_path(relative_path)
        if not target.is_file():
            raise WorkspaceSecurityError(f"File not found in workspace: {relative_path!r}")
        return target.read_text(encoding="utf-8")

    def write_text(self, relative_path: str, content: str) -> Path:
        with self._write_lock:
            self._assert_not_protected_branch()
            target = self.resolve_path(relative_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return target

    def list_files(self, subdir: str = ".") -> list[str]:
        base = self._root if subdir in {"", "."} else self.resolve_path(subdir)
        if not base.is_dir():
            return []
        ignored_dirs = {
            ".git",
            ".venv",
            "venv",
            "node_modules",
            "__pycache__",
            ".pytest_cache",
            ".ruff_cache",
            ".mypy_cache",
            "dist",
            "build",
            "target",
            "CMakeFiles",
            ".control-plane-build",
            "coverage",
            ".tizen",
        }
        files: list[str] = []
        for path in sorted(base.rglob("*")):
            if path.is_file():
                rel = path.relative_to(self._root)
                if any(part in ignored_dirs for part in rel.parts):
                    continue
                files.append(rel.as_posix())
        return files

    def _subprocess_env(self) -> dict[str, str]:
        env = os.environ.copy()
        extra_paths: list[str] = []
        src_dir = self._root / "src"
        if src_dir.is_dir():
            extra_paths.append(str(src_dir))
        extra_paths.append(str(self._root))
        existing = env.get("PYTHONPATH", "")
        if existing:
            extra_paths.append(existing)
        env["PYTHONPATH"] = os.pathsep.join(extra_paths)
        return env

    def validate_command(self, command: str) -> None:
        for regex in self._forbidden_regexes:
            if regex.search(command):
                raise PolicyViolationError(
                    f"Command blocked by tool policy: {command!r}",
                    details={"pattern": regex.pattern},
                )
        # Also block explicit git checkout/switch to protected branches via shell
        protected_pattern = "|".join(re.escape(b) for b in sorted(self._protected_branches))
        if protected_pattern and re.search(rf"\bgit\s+(?:checkout|switch)\s+(?:{protected_pattern})\b", command):
            raise WorkspaceSecurityError(
                f"Switching to protected branch via shell is forbidden: {command!r}"
            )

    def run_command(self, command: str, *, timeout_seconds: int = 120) -> CommandResult:
        import time

        self.validate_command(command)
        start = time.monotonic()
        proc = subprocess.run(
            command,
            cwd=self._root,
            env=self._subprocess_env(),
            shell=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        duration_ms = int((time.monotonic() - start) * 1000)
        return CommandResult(
            command=command,
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration_ms=duration_ms,
        )

    def run_argv(
        self,
        argv: list[str],
        *,
        timeout_seconds: int = 120,
        env_overrides: dict[str, str] | None = None,
    ) -> CommandResult:
        import shlex
        import time

        joined = shlex.join(argv)
        self.validate_command(joined)
        env = self._subprocess_env()
        if env_overrides:
            env.update(env_overrides)
        start = time.monotonic()
        proc = subprocess.run(
            argv,
            cwd=self._root,
            env=env,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        duration_ms = int((time.monotonic() - start) * 1000)
        return CommandResult(
            command=joined,
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration_ms=duration_ms,
        )

    def git_diff(self, *, base_ref: str | None = None) -> str:
        ref = base_ref or self._base_branch
        return self._run_git("diff", f"{ref}..HEAD")

    def git_commit(self, message: str, *, add_all: bool = True) -> str:
        with self._write_lock:
            self._assert_not_protected_branch()
            if add_all:
                self._run_git("add", "-A")
            status = self._run_git("status", "--porcelain")
            if status:
                self._run_git(
                    "-c",
                    "user.name=ControlPlaneAgent",
                    "-c",
                    "user.email=control-plane@example.invalid",
                    "commit",
                    "-m",
                    message,
                )
            return self._run_git("rev-parse", "HEAD")
