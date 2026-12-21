"""Runtime-agnostic EpicPlanner, ReadOnlyRepoWorkspace & DAG validator (ADR-021)."""

from __future__ import annotations

import heapq
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

from ulid import ULID

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import load_profile_config
from control_plane.domain.enums import AgentProfileName, WorkflowState
from control_plane.domain.epic import EpicPlan, PlannedSlice
from control_plane.domain.errors import EpicPlanValidationError, WorkspaceSecurityError
from control_plane.domain.messages import InvocationBudget
from control_plane.domain.task_state import RepositoryRef
from control_plane.memory.builtin_contracts import (
    contract_paths_present,
    match_builtin_contract_hits,
)
from control_plane.memory.contracts import MemoryHit
from control_plane.observability.telemetry import record_agent_telemetry
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalResponse
from control_plane.runtimes.adk_native import ADKNativeRuntime
from control_plane.runtimes.contracts import AgentResult, ContextPack, WorkerRuntime
from control_plane.runtimes.router import RuntimeRouter
from control_plane.runtimes.session_metadata import RuntimeSessionRegistry
from control_plane.tools.policy import Neo4jPolicyRule, ToolPolicyEngine
from control_plane.tools.providers.artifact_reader import ArtifactReadToolProvider
from control_plane.tools.providers.code_graph import CodeGraphToolProvider
from control_plane.tools.providers.filesystem import FilesystemToolProvider
from control_plane.tools.registry import ToolRegistry
from control_plane.tools.workspace import CommandResult, WorkspaceInfo


class ReadOnlyRepoWorkspace:
    """Path-jailed read-only ExecutionWorkspace view for planning on greenfield or existing repos."""

    def __init__(self, repo_path: str | Path, *, base_branch: str = "main") -> None:
        self._root = Path(repo_path).resolve()
        self._base_branch = base_branch

    def info(self) -> WorkspaceInfo:
        head = "0" * 40
        branch = self._base_branch
        if (self._root / ".git").exists():
            proc = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self._root,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                head = proc.stdout.strip()
            bproc = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=self._root,
                capture_output=True,
                text=True,
                check=False,
            )
            if bproc.returncode == 0 and bproc.stdout.strip():
                branch = bproc.stdout.strip()
        return WorkspaceInfo(
            workspace_root=str(self._root),
            task_id="epic-planner",
            branch_name=branch,
            base_branch=self._base_branch,
            head_commit=head,
        )

    def resolve_path(self, relative_path: str) -> Path:
        if not relative_path:
            raise WorkspaceSecurityError("Empty relative path is forbidden")
        raw = Path(relative_path)
        candidate = raw.resolve() if raw.is_absolute() else (self._root / raw).resolve()
        if not candidate.is_relative_to(self._root):
            raise WorkspaceSecurityError(f"Path traversal rejected: {relative_path!r}")
        if ".git" in candidate.relative_to(self._root).parts:
            raise WorkspaceSecurityError(f"Direct access to .git metadata is forbidden: {relative_path!r}")
        return candidate

    def read_text(self, relative_path: str) -> str:
        target = self.resolve_path(relative_path)
        if not target.is_file():
            raise WorkspaceSecurityError(f"File not found: {relative_path!r}")
        return target.read_text(encoding="utf-8")

    def list_files(self, subdir: str = ".") -> list[str]:
        if not self._root.is_dir():
            return []
        base = self._root if subdir in {"", "."} else self.resolve_path(subdir)
        if not base.is_dir():
            return []
        ignored = {
            ".git",
            ".venv",
            "venv",
            "node_modules",
            "__pycache__",
            ".pytest_cache",
            ".ruff_cache",
            "dist",
            "build",
        }
        out: list[str] = []
        for path in sorted(base.rglob("*")):
            if path.is_file():
                rel = path.relative_to(self._root)
                if any(part in ignored for part in rel.parts):
                    continue
                out.append(rel.as_posix())
        return out

    def write_text(self, relative_path: str, content: str) -> Path:
        raise WorkspaceSecurityError("ReadOnlyRepoWorkspace forbids file writes")

    def run_command(self, command: str, *, timeout_seconds: int = 120) -> CommandResult:
        raise WorkspaceSecurityError("ReadOnlyRepoWorkspace forbids shell execution")

    def run_argv(
        self,
        argv: list[str],
        *,
        timeout_seconds: int = 120,
        env_overrides: dict[str, str] | None = None,
    ) -> CommandResult:
        raise WorkspaceSecurityError("ReadOnlyRepoWorkspace forbids command execution")

    def git_diff(self, *, base_ref: str | None = None) -> str:
        return ""

    def git_commit(self, message: str, *, add_all: bool = True) -> str:
        raise WorkspaceSecurityError("ReadOnlyRepoWorkspace forbids git commits")


def _reachable_ancestors(start_id: str, deps_map: dict[str, list[str]]) -> set[str]:
    visited: set[str] = set()
    stack = list(deps_map.get(start_id, []))
    while stack:
        cur = stack.pop()
        if cur not in visited:
            visited.add(cur)
            stack.extend(deps_map.get(cur, []))
    return visited


def validate_epic_plan(
    plan: EpicPlan,
    *,
    max_files_per_slice: int = 8,
) -> list[PlannedSlice]:
    """Deterministically validate EpicPlan DAG invariants and return topological execution order."""
    if not plan.slices:
        raise EpicPlanValidationError("EpicPlan must contain at least one slice")

    slice_by_id: dict[str, PlannedSlice] = {}
    input_index: dict[str, int] = {}
    for idx, sl in enumerate(plan.slices):
        if sl.slice_id in slice_by_id:
            raise EpicPlanValidationError(
                f"Duplicate slice_id in EpicPlan: {sl.slice_id!r}",
                details={"slice_id": sl.slice_id},
            )
        criteria = [c.strip() for c in sl.acceptance_criteria if str(c).strip()]
        if len(criteria) < 2:
            raise EpicPlanValidationError(
                f"Slice {sl.slice_id!r} must have at least 2 non-empty acceptance_criteria",
                details={"slice_id": sl.slice_id, "count": len(criteria)},
            )
        if len(sl.estimated_files) > max_files_per_slice:
            raise EpicPlanValidationError(
                f"Slice {sl.slice_id!r} exceeds max_files_per_slice ({len(sl.estimated_files)} > {max_files_per_slice})",
                details={
                    "slice_id": sl.slice_id,
                    "estimated_files": len(sl.estimated_files),
                    "limit": max_files_per_slice,
                },
            )
        slice_by_id[sl.slice_id] = sl
        input_index[sl.slice_id] = idx

    dependents: dict[str, list[str]] = defaultdict(list)
    indegree: dict[str, int] = {sid: 0 for sid in slice_by_id}
    deps_map: dict[str, list[str]] = {}
    for sl in plan.slices:
        seen_deps: set[str] = set()
        clean_deps: list[str] = []
        for dep in sl.dependencies:
            if dep == sl.slice_id:
                raise EpicPlanValidationError(
                    f"Slice {sl.slice_id!r} cannot depend on itself",
                    details={"slice_id": sl.slice_id},
                )
            if dep not in slice_by_id:
                raise EpicPlanValidationError(
                    f"Slice {sl.slice_id!r} references unknown dependency {dep!r}",
                    details={"slice_id": sl.slice_id, "unknown_dependency": dep},
                )
            if dep not in seen_deps:
                seen_deps.add(dep)
                clean_deps.append(dep)
                dependents[dep].append(sl.slice_id)
                indegree[sl.slice_id] += 1
        deps_map[sl.slice_id] = clean_deps

    # Kahn's topological sort preserving input order as tie-breaker
    heap: list[tuple[int, str]] = [
        (input_index[sid], sid) for sid, deg in indegree.items() if deg == 0
    ]
    heapq.heapify(heap)
    ordered_ids: list[str] = []
    while heap:
        _idx, cur = heapq.heappop(heap)
        ordered_ids.append(cur)
        for nxt in dependents.get(cur, []):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(heap, (input_index[nxt], nxt))

    if len(ordered_ids) != len(plan.slices):
        cycle_nodes = sorted(sid for sid, deg in indegree.items() if deg > 0)
        raise EpicPlanValidationError(
            f"Dependency cycle detected in EpicPlan involving slices: {cycle_nodes}",
            details={"cycle_slices": cycle_nodes},
        )

    # Detect parallel overlapping estimated_files (merge-conflict hazard)
    ancestors_cache = {sid: _reachable_ancestors(sid, deps_map) for sid in ordered_ids}
    for i, sid_a in enumerate(ordered_ids):
        files_a = {f.strip() for f in slice_by_id[sid_a].estimated_files if f.strip()}
        if not files_a:
            continue
        for sid_b in ordered_ids[i + 1 :]:
            if sid_a in ancestors_cache[sid_b]:
                continue
            files_b = {f.strip() for f in slice_by_id[sid_b].estimated_files if f.strip()}
            overlap = sorted(files_a & files_b)
            if overlap:
                raise EpicPlanValidationError(
                    f"Independent slices {sid_a!r} and {sid_b!r} overlap on estimated_files {overlap}; add a dependency edge or split files",
                    details={"slices": [sid_a, sid_b], "overlapping_files": overlap},
                )

    return [slice_by_id[sid] for sid in ordered_ids]


class EpicPlanner:
    """Runtime-agnostic master-prompt planner routing AgentProfileName.PLANNER via RuntimeRouter."""

    def __init__(
        self,
        *,
        artifact_store: MinioArtifactStore | None = None,
        pg_store: PostgresStateStore | None = None,
        retrieval_api: RetrievalAPI | None = None,
        external_runtimes: dict[str, WorkerRuntime] | None = None,
        neo4j_policies: list[Neo4jPolicyRule] | None = None,
        llm_mode: str | None = None,
    ) -> None:
        self._artifacts = artifact_store
        self._pg = pg_store
        self._retrieval = retrieval_api
        self._external_runtimes = dict(external_runtimes or {})
        self._neo4j_policies = list(neo4j_policies or [])
        self._llm_mode = llm_mode

    async def plan(
        self,
        *,
        scrubbed_prompt: str,
        repo_ref: RepositoryRef,
        existing_files: list[str] | None = None,
        retrieved_knowledge: list[MemoryHit] | None = None,
        bound_placeholders: list[str] | None = None,
        epic_id: str | None = None,
        forced_epic_plan: dict[str, Any] | None = None,
        task_id_for_telemetry: str | None = None,
    ) -> tuple[EpicPlan, AgentResult]:
        resolved_epic_id = epic_id or f"epic-{ULID()}"
        workspace = ReadOnlyRepoWorkspace(repo_ref.repo_path, base_branch=repo_ref.base_branch)
        files = list(existing_files) if existing_files is not None else workspace.list_files()
        non_meta_files = [
            f
            for f in files
            if f not in {".gitignore", ".control-plane/quality_gates.yaml"} and not f.startswith(".git/")
        ]
        is_greenfield = len(non_meta_files) == 0

        policy_engine = ToolPolicyEngine()
        registry = ToolRegistry(policy_engine, artifact_store=self._artifacts)
        registry.register_provider(FilesystemToolProvider(workspace, self._artifacts))
        if self._retrieval is not None:
            registry.register_provider(
                CodeGraphToolProvider(
                    self._retrieval,
                    workspace,
                    org=repo_ref.org,
                    repository=repo_ref.repo_name,
                )
            )
        if self._artifacts is not None:
            registry.register_provider(ArtifactReadToolProvider(self._artifacts))

        session_registry = RuntimeSessionRegistry()
        for ext_rt in self._external_runtimes.values():
            if hasattr(ext_rt, "attach_tool_registry"):
                ext_rt.attach_tool_registry(registry)

        runtimes: dict[str, WorkerRuntime] = {
            "adk_native": ADKNativeRuntime(
                registry,
                llm_mode=self._llm_mode,
                session_registry=session_registry,
            ),
            **self._external_runtimes,
        }
        router = RuntimeRouter(
            runtimes=runtimes,
            tool_registry=registry,
            policy_engine=policy_engine,
        )
        planner_cfg = load_profile_config(AgentProfileName.PLANNER)
        route = router.select_runtime(planner_cfg, neo4j_policies=self._neo4j_policies)

        base_hits = list(retrieved_knowledge or [])
        builtin_hits = match_builtin_contract_hits(
            [scrubbed_prompt, *files[:150], *contract_paths_present(repo_ref.repo_path)],
            org=repo_ref.org,
            domain=repo_ref.domain,
            team=repo_ref.team,
        )
        if builtin_hits:
            seen_ids = {h.entry.memory_id for h in base_hits}
            base_hits = [h for h in builtin_hits if h.entry.memory_id not in seen_ids] + base_hits
        retrieval_resp = RetrievalResponse(hits=base_hits)
        pack = ContextPack(
            task_id=task_id_for_telemetry or resolved_epic_id,
            correlation_id=f"corr-{resolved_epic_id}",
            target_profile=AgentProfileName.PLANNER,
            workflow_state=WorkflowState.RECEIVED,
            objective=scrubbed_prompt,
            repository_path=str(Path(repo_ref.repo_path).resolve()),
            branch_name=repo_ref.base_branch,
            retrieved_knowledge=retrieval_resp.hits,
            token_budget=planner_cfg.context_token_budget,
            extra={
                "existing_files": files[:150],
                "bound_placeholders": list(bound_placeholders or []),
                "repo_name": repo_ref.repo_name,
                "epic_id": resolved_epic_id,
                "detected_toolchain": repo_ref.toolchain,
                "is_greenfield": is_greenfield,
                **({"forced_epic_plan": forced_epic_plan} if forced_epic_plan is not None else {}),
            },
        )
        budget = InvocationBudget(
            max_tokens=planner_cfg.context_token_budget,
            max_seconds=planner_cfg.max_wall_time_seconds,
            max_tool_calls=planner_cfg.max_tool_calls,
        )
        result = await runtimes[route.selected_runtime_id].invoke(
            AgentProfileName.PLANNER,
            pack,
            budget,
        )
        if self._pg is not None and task_id_for_telemetry:
            record_agent_telemetry(self._pg, task_id_for_telemetry, result)

        raw_plan = dict(result.structured_output or {})
        raw_plan.pop("summary", None)
        if not raw_plan:
            raise EpicPlanValidationError(
                "Planner runtime returned empty or non-JSON structured_output",
                details={"runtime_id": route.selected_runtime_id, "raw_summary": result.summary[:200]},
            )
        raw_plan.setdefault("epic_id", resolved_epic_id)
        raw_plan.setdefault("repo_name", repo_ref.repo_name)
        if repo_ref.toolchain and not raw_plan.get("detected_toolchain"):
            raw_plan["detected_toolchain"] = repo_ref.toolchain

        try:
            plan = EpicPlan.model_validate(raw_plan)
        except Exception as exc:
            raise EpicPlanValidationError(
                f"Planner JSON failed EpicPlan schema validation: {exc}",
                details={"runtime_id": route.selected_runtime_id},
            ) from exc

        validate_epic_plan(plan)
        return plan, result
