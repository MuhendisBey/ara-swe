"""Autonomous Master-Prompt EpicOrchestrator & Standalone Deploy Runner (ADR-021)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

from ulid import ULID

from control_plane.agents.planner import EpicPlanner, ReadOnlyRepoWorkspace, validate_epic_plan
from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import PROJECT_ROOT, ControlPlaneSettings
from control_plane.domain.enums import (
    Verdict,
    WorkflowState,
)
from control_plane.domain.epic import (
    EpicExecutionReport,
    EpicPlan,
    PlannedSlice,
    SliceExecutionRecord,
)
from control_plane.domain.errors import (
    BindingValidationError,
    EpicPlanValidationError,
    WorkspaceSecurityError,
)
from control_plane.domain.task_state import RepositoryRef, TaskIdentity, TaskRequest, TaskState
from control_plane.memory.builtin_contracts import seed_builtin_contracts
from control_plane.memory.contracts import (
    EvidenceRef,
    MemoryCandidate,
    MemoryQuery,
    MemoryType,
    RepositoryValidity,
)
from control_plane.memory.manager import MemoryManager
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.memory.topology_sync import TopologySyncWorker
from control_plane.observability.events import make_event
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest
from control_plane.runtimes.contracts import WorkerRuntime
from control_plane.security.binding_extractor import (
    default_bindings_path,
    extract_and_scrub_bindings,
    load_local_binding_manifest,
)
from control_plane.tools.providers.declarative_deploy import DeclarativeDeployProvider
from control_plane.tools.providers.verification_tools import (
    HttpSmokeToolProvider,
    ObservabilityToolProvider,
    PlaywrightBrowserToolProvider,
)

_DEFAULT_GITIGNORE = "\n".join(
    [
        "node_modules/",
        "dist/",
        "build/",
        ".env",
        ".env.*",
        "*.local.*",
        "__pycache__/",
        ".pytest_cache/",
        ".venv/",
        "venv/",
    ]
) + "\n"


def default_epic_state_path(repo_name: str, epic_id: str) -> Path:
    return (Path.home() / ".control-plane" / "epics" / repo_name / f"{epic_id}_state.json").resolve()


def _run_git(repo_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        check=check,
        text=True,
        capture_output=True,
    )


def _assert_safe_target_repo_dir(repo_dir: Path) -> Path:
    resolved = repo_dir.expanduser().resolve()
    cp_root = PROJECT_ROOT.resolve()
    if resolved == cp_root or cp_root in resolved.parents:
        raise WorkspaceSecurityError(
            f"Refusing to initialize or mutate target repository inside Control Plane root {cp_root}: {resolved}",
            details={"repo_path": str(resolved), "control_plane_root": str(cp_root)},
        )
    if len(resolved.parts) <= 2 or resolved == Path.home().resolve():
        raise WorkspaceSecurityError(
            f"Refusing unsafe target repository root {resolved}",
            details={"repo_path": str(resolved)},
        )
    return resolved


def _ensure_target_repo_initialized(repo_dir: Path, *, base_branch: str = "main") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    if not (repo_dir / ".git").exists():
        _run_git(repo_dir, "init", "-b", base_branch)
    gitignore = repo_dir / ".gitignore"
    if not gitignore.is_file():
        gitignore.write_text(_DEFAULT_GITIGNORE, encoding="utf-8")
    head_check = _run_git(repo_dir, "rev-parse", "--verify", "HEAD", check=False)
    if head_check.returncode != 0:
        _run_git(repo_dir, "checkout", "-B", base_branch)
        _run_git(repo_dir, "add", ".gitignore")
        _run_git(
            repo_dir,
            "-c",
            "user.name=Control Plane Bootstrap",
            "-c",
            "user.email=bootstrap@control-plane.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "chore: bootstrap repository",
        )


def _merge_branch_to_base(repo_dir: Path, *, base_branch: str, branch_name: str, slice_id: str, title: str) -> str:
    _run_git(repo_dir, "checkout", base_branch)
    proc = _run_git(
        repo_dir,
        "-c",
        "user.name=Control Plane Orchestrator",
        "-c",
        "user.email=orchestrator@control-plane.invalid",
        "merge",
        "--no-ff",
        branch_name,
        "-m",
        f"merge({slice_id}): {title}",
        check=False,
    )
    if proc.returncode != 0:
        raise WorkspaceSecurityError(
            f"git merge --no-ff {branch_name} failed: {proc.stderr.strip() or proc.stdout.strip()}",
            details={"branch": branch_name, "base_branch": base_branch},
        )
    return _run_git(repo_dir, "rev-parse", "HEAD").stdout.strip()


def _query_slice_telemetry(pg: PostgresStateStore, task_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT profile, runtime_id, tokens_used, tool_calls, duration_ms, cost_usd, recorded_at
            FROM usage_telemetry
            WHERE task_id = %s
            ORDER BY recorded_at ASC
            """,
            (task_id,),
        )
        telemetry_rows = [dict(r) for r in cur.fetchall()]
        cur.execute(
            """
            SELECT state_version, event_type, payload
            FROM task_events
            WHERE task_id = %s AND (payload ? 'model_used')
            ORDER BY state_version ASC
            """,
            (task_id,),
        )
        model_events = [dict(r) for r in cur.fetchall()]

    for row in telemetry_rows:
        if row.get("recorded_at") is not None:
            row["recorded_at"] = str(row["recorded_at"])

    models_observed: list[dict[str, Any]] = []
    for ev in model_events:
        payload = ev.get("payload") or {}
        models_observed.append(
            {
                "state_version": ev.get("state_version"),
                "event_type": ev.get("event_type"),
                "profile": payload.get("profile"),
                "model_used": payload.get("model_used"),
                "model_escalated": bool(payload.get("model_escalated", False)),
            }
        )
    return telemetry_rows, models_observed


def _verify_minio_artifacts(minio: MinioArtifactStore, refs: list[Any]) -> int:
    verified = 0
    for ref in refs:
        minio.get_artifact_bytes(ref)
        verified += 1
    return verified


def _allocate_task_id(pg: PostgresStateStore, epic_id: str, slice_id: str) -> str:
    base = f"{epic_id}-{slice_id}"
    if pg.get_task(base) is None:
        return base
    attempt = 2
    while pg.get_task(f"{base}-r{attempt}") is not None:
        attempt += 1
    return f"{base}-r{attempt}"


class EpicOrchestrator:
    """Orchestrates prompt scrubbing, planning, Neo4j rule seeding, sliced execution, and deploy (ADR-021)."""

    def __init__(
        self,
        *,
        pg_store: PostgresStateStore,
        neo4j_provider: Neo4jMemoryProvider,
        retrieval_api: RetrievalAPI,
        artifact_store: MinioArtifactStore,
        settings: ControlPlaneSettings | None = None,
        external_runtimes: dict[str, WorkerRuntime] | None = None,
        llm_mode: str | None = None,
    ) -> None:
        self._pg = pg_store
        self._neo4j = neo4j_provider
        self._retrieval = retrieval_api
        self._artifacts = artifact_store
        self._settings = settings or ControlPlaneSettings()
        self._external_runtimes = dict(external_runtimes or {})
        self._llm_mode = llm_mode or self._settings.llm_mode

    def _seed_extracted_rules(
        self,
        *,
        plan: EpicPlan,
        repo_ref: RepositoryRef,
        prompt_evidence: EvidenceRef,
    ) -> list[str]:
        if not plan.extracted_rules:
            return []
        manager = MemoryManager(
            self._neo4j,
            org=repo_ref.org,
            domain=repo_ref.domain,
            team=repo_ref.team,
        )
        urns: list[str] = []
        for rule in plan.extracted_rules:
            candidate = MemoryCandidate(
                candidate_id=f"{plan.epic_id}-{rule.rule_id}",
                statement=rule.statement,
                summary=rule.summary,
                type=MemoryType.RULE,
                proposed_scope=rule.scope,
                scope_id=repo_ref.team,
                producer_profile="planner",
                runtime_id="epic_orchestrator",
                task_id=plan.epic_id,
                evidence_refs=[prompt_evidence],
                repository_validity=RepositoryValidity(
                    repository="*",
                    branch="*",
                    commit="*",
                ),
                confidence=0.95,
            )
            res = manager.submit_candidate(
                candidate,
                task_id=plan.epic_id,
                qa_confirmed=True,
                activate=True,
            )
            urns.append(res.memory_id)
        return urns

    def _resolve_deploy_providers(
        self,
        *,
        repo_dir: Path,
        environment: str,
        bindings_path: Path,
        explicit_healthcheck_url: str | None = None,
    ) -> tuple[Any, list[Any], str | None]:
        manifest = load_local_binding_manifest(bindings_path, repo_name=repo_dir.name)
        targets_file = repo_dir / "deploy" / "targets.yaml"
        resolved_hc = explicit_healthcheck_url
        if resolved_hc is None and targets_file.is_file():
            ro_ws = ReadOnlyRepoWorkspace(repo_dir)
            decl = DeclarativeDeployProvider(
                ro_ws,
                binding_manifest=manifest,
                artifact_store=self._artifacts,
            )
            try:
                resolved_hc = decl.resolve_healthcheck_url(environment)
            except BindingValidationError:
                raise
            except Exception:
                resolved_hc = None
        extra_providers: list[Any] = [
            HttpSmokeToolProvider(live_http=bool(resolved_hc), check_passes=True),
            PlaywrightBrowserToolProvider(healthy=True, check_passes=True),
            ObservabilityToolProvider(healthy=True, check_passes=True),
        ]
        return manifest, extra_providers, resolved_hc

    def _build_slice_record(
        self,
        *,
        slice_spec: PlannedSlice,
        state: TaskState,
        merge_commit: str | None = None,
    ) -> SliceExecutionRecord:
        tid = state.identity.task_id
        telemetry_rows, models_observed = _query_slice_telemetry(self._pg, tid)
        verified_count = _verify_minio_artifacts(self._artifacts, state.artifacts.refs)
        return SliceExecutionRecord(
            slice_id=slice_spec.slice_id,
            task_id=tid,
            title=slice_spec.title,
            workflow_state=state.execution.current_state,
            state_version=state.identity.version,
            branch_name=state.implementation.branch_name,
            commits=list(state.implementation.commits),
            merge_commit=merge_commit,
            changed_files=list(state.implementation.changed_files),
            qa_verdict=state.qa.verdict,
            review_decision=state.review.decision,
            deployment_result=state.deployment.result,
            verification_verdict=state.verification.verdict,
            tokens_used=state.budgets.tokens_used,
            tool_calls=state.budgets.tool_calls,
            usage_telemetry=telemetry_rows,
            models_observed=models_observed,
            artifacts_verified=verified_count,
        )

    @staticmethod
    def _save_state_snapshot(
        state_file: Path,
        *,
        plan: EpicPlan,
        prompt_evidence_uri: str | None,
        plan_artifact_uri: str | None,
        seeded_rule_urns: list[str],
        records: list[SliceExecutionRecord],
        bound_placeholders: list[str],
        bindings_path: str,
        status: str,
    ) -> None:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "epic_id": plan.epic_id,
            "status": status,
            "plan": plan.model_dump(mode="json"),
            "prompt_evidence_uri": prompt_evidence_uri,
            "plan_artifact_uri": plan_artifact_uri,
            "seeded_rule_urns": seeded_rule_urns,
            "bound_placeholders": bound_placeholders,
            "bindings_path": bindings_path,
            "slices": [r.model_dump(mode="json") for r in records],
        }
        state_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    async def run_epic(
        self,
        *,
        raw_prompt: str,
        repository_ref: RepositoryRef,
        auto_merge: bool = True,
        plan_only: bool = False,
        max_tokens_per_slice: int = 2_500_000,
        deploy_env: str | None = None,
        bindings_file: Path | None = None,
        explicit_bindings: dict[str, str] | None = None,
        artifact_version: str = "0.1.0",
        resume_from: str | None = None,
        resume_verification: bool = False,
        state_file: Path | None = None,
        precomputed_plan: EpicPlan | None = None,
        epic_id: str | None = None,
        slice_planned_edits: dict[str, dict[str, str]] | None = None,
        slice_qa_decisions: dict[str, list[dict[str, Any]]] | None = None,
        slice_review_decisions: dict[str, list[dict[str, Any]]] | None = None,
    ) -> tuple[EpicPlan, EpicExecutionReport]:
        repo_dir = _assert_safe_target_repo_dir(Path(repository_ref.repo_path))
        normalized_ref = repository_ref.model_copy(update={"repo_path": str(repo_dir)})

        # Step 1: 0-LLM Prompt Binding Extraction & Scrubbing (BEFORE MinIO / LLM / Neo4j)
        resolved_bindings = (bindings_file or default_bindings_path(normalized_ref.repo_name)).expanduser().resolve()
        scrub_res = extract_and_scrub_bindings(
            raw_prompt,
            normalized_ref.repo_name,
            bindings_path=resolved_bindings,
            explicit_overrides=explicit_bindings,
            targets_yaml_path=repo_dir / "deploy" / "targets.yaml",
        )

        # Resume snapshot loading (if resuming from a prior run state_file)
        saved_state: dict[str, Any] = {}
        if (resume_from or resume_verification) and state_file is not None and state_file.is_file():
            saved_state = json.loads(state_file.read_text(encoding="utf-8"))

        resolved_epic_id = epic_id or saved_state.get("epic_id") or (
            precomputed_plan.epic_id if precomputed_plan else f"epic-{ULID()}"
        )

        # Step 2: Store ONLY the scrubbed prompt in MinIO for rule provenance
        prompt_artifact = self._artifacts.put_artifact(
            task_id=resolved_epic_id,
            name="scrubbed_prompt.txt",
            content=scrub_res.scrubbed_prompt + "\n",
            summary=f"Scrubbed master prompt for {normalized_ref.repo_name}",
        )
        prompt_evidence = EvidenceRef(
            evidence_id=f"ev-{resolved_epic_id}-prompt",
            uri=prompt_artifact.uri,
            sha256=prompt_artifact.sha256
            or hashlib.sha256(scrub_res.scrubbed_prompt.encode("utf-8")).hexdigest(),
            summary=f"Scrubbed master prompt evidence for {normalized_ref.repo_name}",
        )

        # Step 3: Resolve and validate EpicPlan
        planner_tokens = 0
        if precomputed_plan is not None:
            plan = precomputed_plan
        elif (resume_from or resume_verification) and "plan" in saved_state:
            plan = EpicPlan.model_validate(saved_state["plan"])
        else:
            retrieved_hits = []
            try:
                ret_resp = self._retrieval.retrieve(
                    RetrievalRequest(
                        query=MemoryQuery(
                            query_text=scrub_res.scrubbed_prompt[:1500],
                            org=normalized_ref.org,
                            repository=normalized_ref.repo_name,
                        )
                    )
                )
                retrieved_hits = ret_resp.hits
            except Exception:
                retrieved_hits = []

            # Anchor task row in Postgres for planner telemetry FK if pg_store is live
            plan_task_id = f"{resolved_epic_id}-plan"
            if self._pg.get_task(plan_task_id) is None:
                plan_req = TaskRequest(
                    objective=scrub_res.scrubbed_prompt[:2000],
                    acceptance_criteria=["Produce valid topological EpicPlan"],
                    repository_ref=normalized_ref,
                )
                plan_task_state = TaskState(
                    identity=TaskIdentity(
                        task_id=plan_task_id,
                        correlation_id=f"corr-{plan_task_id}",
                        version=1,
                    ),
                    request=plan_req,
                )
                plan_evt = make_event(
                    task_id=plan_task_id,
                    correlation_id=plan_task_state.identity.correlation_id,
                    event_type="EPIC_PLANNING_STARTED",
                    actor="epic_orchestrator",
                    state_version=1,
                    payload={"epic_id": resolved_epic_id},
                )
                plan_task_state.audit.events.append(plan_evt)
                self._pg.create_task(
                    writer_id=Supervisor.WRITER_ID,
                    initial_state=plan_task_state,
                    events=[plan_evt],
                )

            planner = EpicPlanner(
                artifact_store=self._artifacts,
                pg_store=self._pg,
                retrieval_api=self._retrieval,
                external_runtimes=self._external_runtimes,
                llm_mode=self._llm_mode,
            )
            plan, plan_res = await planner.plan(
                scrubbed_prompt=scrub_res.scrubbed_prompt,
                repo_ref=normalized_ref,
                retrieved_knowledge=retrieved_hits,
                bound_placeholders=scrub_res.bound_placeholders,
                epic_id=resolved_epic_id,
                task_id_for_telemetry=plan_task_id,
            )
            planner_tokens = plan_res.tokens_used

        ordered_slices = validate_epic_plan(plan)
        plan_artifact = self._artifacts.put_artifact(
            task_id=plan.epic_id,
            name="epic_plan.json",
            content=plan.model_dump_json(indent=2) + "\n",
            summary=f"Validated EpicPlan ({len(ordered_slices)} slices) for {normalized_ref.repo_name}",
        )

        effective_state_file = (
            state_file.expanduser().resolve()
            if state_file is not None
            else default_epic_state_path(normalized_ref.repo_name, plan.epic_id)
        )

        if plan_only:
            self._save_state_snapshot(
                effective_state_file,
                plan=plan,
                prompt_evidence_uri=prompt_artifact.uri,
                plan_artifact_uri=plan_artifact.uri,
                seeded_rule_urns=[],
                records=[],
                bound_placeholders=scrub_res.bound_placeholders,
                bindings_path=scrub_res.bindings_path,
                status="PLANNED_ONLY",
            )
            return plan, EpicExecutionReport(
                epic_id=plan.epic_id,
                repo_name=normalized_ref.repo_name,
                repo_path=str(repo_dir),
                overall_verdict=Verdict.PASS,
                status="PLANNED_ONLY",
                bound_placeholders=scrub_res.bound_placeholders,
                bindings_path=scrub_res.bindings_path,
                plan_artifact_uri=plan_artifact.uri,
                prompt_evidence_uri=prompt_artifact.uri,
                seeded_rule_urns=[],
                execution_order=[s.slice_id for s in ordered_slices],
                slices=[],
                total_tokens_used=planner_tokens,
            )

        # Step 4: Seed ExtractedRules + built-in Control Plane schema contracts into Neo4j
        seeded_urns = list(saved_state.get("seeded_rule_urns") or [])
        if not seeded_urns:
            seeded_urns = self._seed_extracted_rules(
                plan=plan,
                repo_ref=normalized_ref,
                prompt_evidence=prompt_evidence,
            )
            seeded_urns.extend(
                seed_builtin_contracts(
                    self._neo4j,
                    self._artifacts,
                    org=normalized_ref.org,
                    domain=normalized_ref.domain,
                    team=normalized_ref.team,
                )
            )

        # Step 5: Ensure target repository is initialized cleanly
        if normalized_ref.bootstrap_if_empty:
            _ensure_target_repo_initialized(repo_dir, base_branch=normalized_ref.base_branch)

        ordered_ids = [s.slice_id for s in ordered_slices]
        effective_resume_from = resume_from
        if resume_verification and effective_resume_from is None:
            for raw_rec in saved_state.get("slices", []):
                st_val = str(raw_rec.get("workflow_state") or "")
                if st_val not in {WorkflowState.APPROVED.value, WorkflowState.COMPLETED.value}:
                    effective_resume_from = str(raw_rec.get("slice_id"))
                    break
            if effective_resume_from is None:
                effective_resume_from = ordered_ids[0]

        start_idx = 0
        if effective_resume_from is not None:
            if effective_resume_from not in ordered_ids:
                raise EpicPlanValidationError(
                    f"--resume-from slice {effective_resume_from!r} not found in plan slices {ordered_ids}",
                    details={"resume_from": effective_resume_from, "available_slices": ordered_ids},
                )
            start_idx = ordered_ids.index(effective_resume_from)

        prior_records_by_slice: dict[str, SliceExecutionRecord] = {}
        for raw_rec in saved_state.get("slices", []):
            rec = SliceExecutionRecord.model_validate(raw_rec)
            # Reconcile with PostgreSQL operational truth
            pg_state = self._pg.get_task(rec.task_id)
            if pg_state is not None:
                rec = self._build_slice_record(
                    slice_spec=next(s for s in ordered_slices if s.slice_id == rec.slice_id),
                    state=pg_state,
                    merge_commit=rec.merge_commit,
                )
            prior_records_by_slice[rec.slice_id] = rec

        records: list[SliceExecutionRecord] = []
        for sl in ordered_slices[:start_idx]:
            if sl.slice_id in prior_records_by_slice:
                records.append(prior_records_by_slice[sl.slice_id])

        # Step 6: Execute slices sequentially in topological order
        topo_worker = TopologySyncWorker(self._neo4j)
        total_slices = len(ordered_slices)
        for idx in range(start_idx, total_slices):
            sl = ordered_slices[idx]
            is_final_slice = idx == total_slices - 1
            should_deploy = is_final_slice and deploy_env is not None
            effective_toolchain = sl.toolchain or plan.detected_toolchain or normalized_ref.toolchain
            slice_repo_ref = normalized_ref.model_copy(update={"toolchain": effective_toolchain})

            task_id = _allocate_task_id(self._pg, plan.epic_id, sl.slice_id)
            objective_lines = [
                f"Epic Slice ({idx + 1}/{total_slices}): {sl.title}",
                sl.objective,
            ]
            if sl.estimated_files:
                objective_lines.append("Target files: " + ", ".join(sl.estimated_files))
            if scrub_res.bound_placeholders:
                objective_lines.append(
                    "Bound ${VAR} placeholders (use placeholders, never literal secrets/IPs): "
                    + ", ".join(f"${{{k}}}" for k in scrub_res.bound_placeholders)
                )

            request = TaskRequest(
                objective="\n".join(objective_lines),
                acceptance_criteria=list(sl.acceptance_criteria),
                repository_ref=slice_repo_ref,
                metadata={"epic_id": plan.epic_id, "slice_id": sl.slice_id},
            )

            edits = (slice_planned_edits or {}).get(sl.slice_id)
            qa_dec = (slice_qa_decisions or {}).get(sl.slice_id)
            rev_dec = (slice_review_decisions or {}).get(sl.slice_id)

            inherit_branch: str | None = None
            skip_dev = False
            if resume_verification and idx == start_idx:
                prior = prior_records_by_slice.get(sl.slice_id)
                if prior and prior.branch_name:
                    chk = _run_git(repo_dir, "rev-parse", "--verify", prior.branch_name, check=False)
                    if chk.returncode == 0:
                        inherit_branch = prior.branch_name
                        skip_dev = True

            if should_deploy:
                manifest, extra_providers, resolved_hc = self._resolve_deploy_providers(
                    repo_dir=repo_dir,
                    environment=str(deploy_env),
                    bindings_path=resolved_bindings,
                )
                if resolved_hc:
                    request.metadata["healthcheck_url"] = resolved_hc
                supervisor = Supervisor(
                    pg_store=self._pg,
                    neo4j_provider=self._neo4j,
                    retrieval_api=self._retrieval,
                    artifact_store=self._artifacts,
                    external_runtimes=self._external_runtimes,
                    extra_tool_providers=extra_providers,
                    enable_declarative_deploy=True,
                    deploy_binding_manifest=manifest,
                )
                final_state = await supervisor.run_full_lifecycle(
                    request,
                    task_id=task_id,
                    planned_edits=edits,
                    qa_decisions=qa_dec,
                    review_decisions=rev_dec,
                    max_tokens=max_tokens_per_slice,
                    artifact_version=artifact_version,
                    environment=str(deploy_env),
                    inherit_from_branch=inherit_branch,
                    skip_initial_developer=skip_dev,
                )
                expected_ok_state = WorkflowState.COMPLETED
            else:
                supervisor = Supervisor(
                    pg_store=self._pg,
                    neo4j_provider=self._neo4j,
                    retrieval_api=self._retrieval,
                    artifact_store=self._artifacts,
                    external_runtimes=self._external_runtimes,
                )
                final_state = await supervisor.run_to_approval(
                    request,
                    task_id=task_id,
                    planned_edits=edits,
                    qa_decisions=qa_dec,
                    review_decisions=rev_dec,
                    max_tokens=max_tokens_per_slice,
                    inherit_from_branch=inherit_branch,
                    skip_initial_developer=skip_dev,
                )
                expected_ok_state = WorkflowState.APPROVED

            merge_sha: str | None = None
            passed = final_state.execution.current_state == expected_ok_state
            if passed and auto_merge and final_state.implementation.branch_name:
                merge_sha = _merge_branch_to_base(
                    repo_dir,
                    base_branch=normalized_ref.base_branch,
                    branch_name=final_state.implementation.branch_name,
                    slice_id=sl.slice_id,
                    title=sl.title,
                )
                topo_worker.sync_repository(
                    str(repo_dir),
                    org=normalized_ref.org,
                    domain=normalized_ref.domain,
                    team=normalized_ref.team,
                    repo_name=normalized_ref.repo_name,
                )

            rec = self._build_slice_record(
                slice_spec=sl,
                state=final_state,
                merge_commit=merge_sha,
            )
            records.append(rec)

            self._save_state_snapshot(
                effective_state_file,
                plan=plan,
                prompt_evidence_uri=prompt_artifact.uri,
                plan_artifact_uri=plan_artifact.uri,
                seeded_rule_urns=seeded_urns,
                records=records,
                bound_placeholders=scrub_res.bound_placeholders,
                bindings_path=scrub_res.bindings_path,
                status="IN_PROGRESS" if passed else "FAILED",
            )

            if not passed:
                return plan, EpicExecutionReport(
                    epic_id=plan.epic_id,
                    repo_name=normalized_ref.repo_name,
                    repo_path=str(repo_dir),
                    overall_verdict=Verdict.FAIL,
                    status="FAILED",
                    bound_placeholders=scrub_res.bound_placeholders,
                    bindings_path=scrub_res.bindings_path,
                    plan_artifact_uri=plan_artifact.uri,
                    prompt_evidence_uri=prompt_artifact.uri,
                    seeded_rule_urns=seeded_urns,
                    execution_order=ordered_ids,
                    slices=records,
                    failed_slice_id=sl.slice_id,
                    total_tokens_used=planner_tokens + sum(r.tokens_used for r in records),
                )

        self._save_state_snapshot(
            effective_state_file,
            plan=plan,
            prompt_evidence_uri=prompt_artifact.uri,
            plan_artifact_uri=plan_artifact.uri,
            seeded_rule_urns=seeded_urns,
            records=records,
            bound_placeholders=scrub_res.bound_placeholders,
            bindings_path=scrub_res.bindings_path,
            status="COMPLETED",
        )
        return plan, EpicExecutionReport(
            epic_id=plan.epic_id,
            repo_name=normalized_ref.repo_name,
            repo_path=str(repo_dir),
            overall_verdict=Verdict.PASS,
            status="COMPLETED",
            bound_placeholders=scrub_res.bound_placeholders,
            bindings_path=scrub_res.bindings_path,
            plan_artifact_uri=plan_artifact.uri,
            prompt_evidence_uri=prompt_artifact.uri,
            seeded_rule_urns=seeded_urns,
            execution_order=ordered_ids,
            slices=records,
            total_tokens_used=planner_tokens + sum(r.tokens_used for r in records),
        )

    async def deploy_target(
        self,
        *,
        repository_ref: RepositoryRef,
        environment: str,
        artifact_version: str = "0.1.0",
        bindings_file: Path | None = None,
        explicit_bindings: dict[str, str] | None = None,
        raw_prompt: str | None = None,
        task_id: str | None = None,
        healthcheck_url: str | None = None,
        auto_rollback: bool = True,
    ) -> SliceExecutionRecord:
        """Execute declarative deployment + verification via Control Plane without re-running dev/qa/review."""
        repo_dir = _assert_safe_target_repo_dir(Path(repository_ref.repo_path))
        normalized_ref = repository_ref.model_copy(update={"repo_path": str(repo_dir)})
        resolved_bindings = (bindings_file or default_bindings_path(normalized_ref.repo_name)).expanduser().resolve()

        if raw_prompt or explicit_bindings:
            extract_and_scrub_bindings(
                raw_prompt or "",
                normalized_ref.repo_name,
                bindings_path=resolved_bindings,
                explicit_overrides=explicit_bindings,
                targets_yaml_path=repo_dir / "deploy" / "targets.yaml",
            )

        manifest, extra_providers, resolved_hc = self._resolve_deploy_providers(
            repo_dir=repo_dir,
            environment=environment,
            bindings_path=resolved_bindings,
            explicit_healthcheck_url=healthcheck_url,
        )

        supervisor = Supervisor(
            pg_store=self._pg,
            neo4j_provider=self._neo4j,
            retrieval_api=self._retrieval,
            artifact_store=self._artifacts,
            external_runtimes=self._external_runtimes,
            extra_tool_providers=extra_providers,
            enable_declarative_deploy=True,
            deploy_binding_manifest=manifest,
        )

        if task_id:
            existing = self._pg.get_task(task_id)
            if existing is None:
                raise EpicPlanValidationError(f"Task {task_id!r} not found for standalone deploy")
            if resolved_hc:
                existing.request.metadata["healthcheck_url"] = resolved_hc
            try:
                final_state = await supervisor.deploy_and_verify(
                    existing,
                    artifact_version=artifact_version,
                    environment=environment,
                    auto_rollback=auto_rollback,
                )
            finally:
                if (repo_dir / ".git").exists():
                    _run_git(repo_dir, "checkout", normalized_ref.base_branch, check=False)
        else:
            req = TaskRequest(
                objective=f"Deploy {normalized_ref.repo_name} ({artifact_version}) to {environment}",
                acceptance_criteria=[
                    f"Deployment to environment {environment!r} succeeds cleanly",
                    "Production verification passes all health and SLO checks",
                ],
                repository_ref=normalized_ref,
                metadata={"healthcheck_url": resolved_hc} if resolved_hc else {},
            )
            final_state = await supervisor.run_standalone_deploy(
                req,
                artifact_version=artifact_version,
                environment=environment,
                auto_rollback=auto_rollback,
            )

        telemetry_rows, models_observed = _query_slice_telemetry(self._pg, final_state.identity.task_id)
        verified_count = _verify_minio_artifacts(self._artifacts, final_state.artifacts.refs)
        return SliceExecutionRecord(
            slice_id="deploy",
            task_id=final_state.identity.task_id,
            title=f"Deploy {environment} ({artifact_version})",
            workflow_state=final_state.execution.current_state,
            state_version=final_state.identity.version,
            branch_name=final_state.implementation.branch_name,
            commits=list(final_state.implementation.commits),
            changed_files=list(final_state.implementation.changed_files),
            qa_verdict=final_state.qa.verdict,
            review_decision=final_state.review.decision,
            deployment_result=final_state.deployment.result,
            verification_verdict=final_state.verification.verdict,
            tokens_used=final_state.budgets.tokens_used,
            tool_calls=final_state.budgets.tool_calls,
            usage_telemetry=telemetry_rows,
            models_observed=models_observed,
            artifacts_verified=verified_count,
        )
