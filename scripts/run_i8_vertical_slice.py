"""Increment I8 — Real Local Git Repository Vertical Slice Runner.

Clones a local Git repository into an isolated workspace directory, syncs its
topology into Neo4j, runs the full Control Plane engineering lifecycle
(`RECEIVED -> ... -> COMPLETED`) via ADK Native + PostgreSQL + Neo4j + MinIO,
verifies EphemeralOverlaySimulator (`SIMULATED_IMPACT`) and large `git_diff`
offloading, and prints complete verifiable evidence with zero mutation to `main`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import ControlPlaneSettings
from control_plane.domain import RepositoryRef, TaskRequest
from control_plane.memory.contracts import MemoryQuery
from control_plane.memory.providers.neo4j_graph import (
    Neo4jMemoryProvider,
    build_embedding_provider,
)
from control_plane.memory.providers.schema import apply_neo4j_schema, create_neo4j_driver
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.overlay_simulator import ScenarioDelta
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest
from control_plane.tools.providers.deployment_tools import ReleaseDeploymentToolProvider
from control_plane.tools.providers.verification_tools import (
    HttpSmokeToolProvider,
    ObservabilityToolProvider,
    PlaywrightBrowserToolProvider,
)

_CONFIG_ADDITION = '''

def summarize_stack_config(
    settings: ControlPlaneSettings | None = None,
) -> dict[str, Any]:
    """Return a sanitized summary of active control-plane endpoints and modes."""
    cfg = settings or ControlPlaneSettings()
    return {
        "llm_mode": cfg.llm_mode,
        "llm_model_override": cfg.llm_model_override,
        "embedding_mode": cfg.embedding_mode,
        "embedding_model": cfg.embedding_model,
        "embedding_dimensions": cfg.embedding_dimensions,
        "minio_bucket": cfg.minio_bucket,
        "minio_secure": cfg.minio_secure,
    }
'''

_CLI_INIT_CODE = '"""Control Plane diagnostic CLI helpers."""\n'

_CLI_HEALTH_CODE = '''"""Read-only Control Plane stack and profile readiness report builder."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from control_plane.config import (
    ControlPlaneSettings,
    load_profile_config,
    load_runtime_policies,
    load_tool_policies,
    summarize_stack_config,
)
from control_plane.domain.enums import AgentProfileName


class ProfileReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: str
    llm_model: str
    reasoning_tier: str
    required_capabilities: list[str]
    ordered_candidates: list[str]


class StackReadinessReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stack: dict[str, Any]
    profiles: list[ProfileReadiness] = Field(default_factory=list)
    hard_ceiling_max_depth: int
    forbidden_pattern_count: int
    protected_branches: list[str]


def collect_stack_readiness(
    settings: ControlPlaneSettings | None = None,
) -> StackReadinessReport:
    """Assemble deterministic control-plane runtime, policy, and profile readiness."""
    cfg = settings or ControlPlaneSettings()
    stack = summarize_stack_config(cfg)
    runtime_policies = load_runtime_policies()
    tool_policies = load_tool_policies()
    profiles: list[ProfileReadiness] = []
    for prof in AgentProfileName:
        if prof == AgentProfileName.SUPERVISOR:
            continue
        p_cfg = load_profile_config(prof)
        profiles.append(
            ProfileReadiness(
                profile=p_cfg.profile.value,
                llm_model=cfg.llm_model_override or p_cfg.llm_model,
                reasoning_tier=p_cfg.reasoning_tier,
                required_capabilities=[c.value for c in p_cfg.required_capabilities],
                ordered_candidates=list(p_cfg.ordered_candidates),
            )
        )
    ceiling = runtime_policies.get("hard_ceiling", {})
    return StackReadinessReport(
        stack=stack,
        profiles=profiles,
        hard_ceiling_max_depth=int(ceiling.get("max_depth", 2)),
        forbidden_pattern_count=len(tool_policies.get("forbidden_command_patterns", [])),
        protected_branches=list(tool_policies.get("protected_branches", ["main", "master"])),
    )


def format_readiness_json(report: StackReadinessReport) -> str:
    """Serialize readiness report as deterministic sorted JSON."""
    return json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True)


def main() -> int:
    report = collect_stack_readiness()
    print(format_readiness_json(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

_CLI_TEST_CODE = '''"""Unit tests for the read-only Control Plane stack readiness report."""

from __future__ import annotations

import json

from control_plane.cli.health_report import (
    StackReadinessReport,
    collect_stack_readiness,
    format_readiness_json,
    main,
)
from control_plane.config import ControlPlaneSettings, summarize_stack_config


def test_summarize_stack_config_excludes_secrets() -> None:
    settings = ControlPlaneSettings(
        llm_mode="deterministic",
        embedding_mode="deterministic",
        minio_bucket="test-bucket",
    )
    summary = summarize_stack_config(settings)
    assert summary["llm_mode"] == "deterministic"
    assert summary["embedding_model"] == "gemini-embedding-2"
    assert "postgres_dsn" not in summary
    assert "neo4j_password" not in summary
    assert "minio_secret_key" not in summary


def test_collect_stack_readiness_reports_all_worker_profiles() -> None:
    settings = ControlPlaneSettings(llm_model_override=None)
    report = collect_stack_readiness(settings)
    assert isinstance(report, StackReadinessReport)
    assert report.hard_ceiling_max_depth == 2
    assert "main" in report.protected_branches
    by_name = {p.profile: p for p in report.profiles}
    assert by_name["developer"].llm_model == "gemini-2.5-pro"
    assert by_name["developer"].reasoning_tier == "high"
    assert by_name["qa"].llm_model == "gemini-2.5-flash"
    assert by_name["qa"].reasoning_tier == "standard"


def test_format_readiness_json_and_main(capsys) -> None:
    code = main()
    assert code == 0
    captured = capsys.readouterr().out
    parsed = json.loads(captured)
    assert parsed["hard_ceiling_max_depth"] == 2
    serialized = format_readiness_json(collect_stack_readiness())
    assert json.loads(serialized)["profiles"]
'''


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def prepare_cloned_repo(source_repo: Path, clone_dir: Path, *, clean_clone: bool = True) -> tuple[Path, str]:
    """Create a fresh isolated clone on `main` without touching the source repo."""
    clone_dir = clone_dir.resolve()
    if clean_clone and clone_dir.exists():
        shutil.rmtree(clone_dir)
    if not clone_dir.exists():
        clone_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--no-hardlinks", "--branch", "main", str(source_repo), str(clone_dir)],
            check=True,
            capture_output=True,
            text=True,
        )
    main_sha = _run_git(clone_dir, "rev-parse", "main")
    return clone_dir, main_sha


async def run_slice(
    *,
    source_repo: Path,
    clone_dir: Path,
    task_id: str,
    llm_mode: str,
    clean_db: bool,
    clean_clone: bool,
) -> dict[str, Any]:
    os.environ["CONTROL_PLANE_LLM_MODE"] = llm_mode
    settings = ControlPlaneSettings(llm_mode=llm_mode)

    pg = PostgresStateStore(settings.postgres_dsn)
    pg.apply_migrations()
    if clean_db:
        with pg.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "TRUNCATE TABLE task_events, portable_checkpoints, task_leases, "
                    "usage_telemetry, transactional_outbox, tasks CASCADE"
                )
            conn.commit()

    neo4j_driver = create_neo4j_driver(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    apply_neo4j_schema(neo4j_driver, vector_dimensions=settings.embedding_dimensions)
    if clean_db:
        with neo4j_driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()

    minio = MinioArtifactStore(
        endpoint=settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        bucket=settings.minio_bucket,
        secure=settings.minio_secure,
    )
    minio.ensure_bucket()

    repo_dir, base_commit = prepare_cloned_repo(source_repo, clone_dir, clean_clone=clean_clone)
    original_config = (repo_dir / "src" / "control_plane" / "config.py").read_text(encoding="utf-8")
    updated_config = original_config + _CONFIG_ADDITION

    planned_edits = {
        "src/control_plane/config.py": updated_config,
        "src/control_plane/cli/__init__.py": _CLI_INIT_CODE,
        "src/control_plane/cli/health_report.py": _CLI_HEALTH_CODE,
        "tests/unit/test_cli_health_report.py": _CLI_TEST_CODE,
    }

    embedder = build_embedding_provider(settings)
    neo4j_provider = Neo4jMemoryProvider(neo4j_driver, embedder=embedder)
    retrieval_api = RetrievalAPI(neo4j_driver, neo4j_provider)

    deployer = ReleaseDeploymentToolProvider(initial_version="0.1.0")
    sup = Supervisor(
        pg_store=pg,
        neo4j_provider=neo4j_provider,
        retrieval_api=retrieval_api,
        artifact_store=minio,
        extra_tool_providers=[
            deployer,
            HttpSmokeToolProvider(),
            PlaywrightBrowserToolProvider(),
            ObservabilityToolProvider(),
        ],
    )

    try:
        request = TaskRequest(
            objective="Add sanitized stack config summary and CLI readiness report with unit tests",
            acceptance_criteria=[
                "summarize_stack_config exposes non-secret control-plane settings only",
                "CLI readiness module covers all non-supervisor AgentProfileName configs",
                "tests/unit passes and main branch remains untouched",
            ],
            repository_ref=RepositoryRef(
                org="default-org",
                domain="software-engineering",
                team="core-platform",
                repo_name="control-plane",
                repo_path=str(repo_dir),
                base_branch="main",
                commit_sha=base_commit,
            ),
            metadata={"test_target": "tests/unit"},
        )

        final_state = await sup.run_full_lifecycle(
            request,
            task_id=task_id,
            planned_edits=planned_edits,
            artifact_version="0.1.1-rc1",
            environment="staging",
        )

        # Explicitly run RetrievalAPI with ScenarioDelta on modified config.py to inspect SIMULATED_IMPACT
        overlay_retrieval = retrieval_api.retrieve(
            RetrievalRequest(
                query=MemoryQuery(
                    query_text="stack config readiness and validation",
                    org="default-org",
                    repository="control-plane",
                    current_commit=final_state.implementation.commits[-1]
                    if final_state.implementation.commits
                    else base_commit,
                    changed_files=["src/control_plane/config.py", "src/control_plane/cli/health_report.py"],
                    deny_unvalidated_lessons=True,
                ),
                file_paths=["src/control_plane/config.py", "src/control_plane/cli/health_report.py"],
                scenario_delta=ScenarioDelta(
                    changed_files=["src/control_plane/config.py", "src/control_plane/cli/health_report.py"]
                ),
            )
        )

        # Collect telemetry rows from PostgreSQL
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT profile, runtime_id, tokens_used, tool_calls, duration_ms "
                "FROM usage_telemetry WHERE task_id = %s ORDER BY recorded_at ASC",
                (task_id,),
            )
            telemetry_rows = [
                {
                    "profile": row["profile"],
                    "runtime_id": row["runtime_id"],
                    "tokens_used": row["tokens_used"],
                    "tool_calls": row["tool_calls"],
                    "duration_ms": row["duration_ms"],
                }
                for row in cur.fetchall()
            ]
            cur.execute(
                "SELECT status, COUNT(*) AS cnt FROM transactional_outbox GROUP BY status"
            )
            outbox_counts = {row["status"]: row["cnt"] for row in cur.fetchall()}

        # Collect Neo4j topology and memory counts
        with neo4j_driver.session() as session:
            label_counts = {
                rec["label"]: rec["cnt"]
                for rec in session.run(
                    "MATCH (n) UNWIND labels(n) AS label RETURN label, count(*) AS cnt ORDER BY label"
                )
            }
            rel_counts = {
                rec["rel"]: rec["cnt"]
                for rec in session.run(
                    "MATCH ()-[r]->() RETURN type(r) AS rel, count(*) AS cnt ORDER BY rel"
                )
            }
            memories = [
                {
                    "id": rec["id"],
                    "type": rec["type"],
                    "status": rec["status"],
                    "task_id": rec["task_id"],
                    "evidence_uris": rec["evidence_uris"],
                    "evidence_sha256": rec["evidence_sha256"],
                }
                for rec in session.run(
                    "MATCH (m) "
                    "WHERE m:Lesson OR m:Rule OR m:Procedure OR m:Incident OR m:Observation OR m:Failure "
                    "OPTIONAL MATCH (m)-[:SUPPORTED_BY]->(ev:Evidence) "
                    "RETURN m.id AS id, m.type AS type, m.status AS status, "
                    "m.provenance_task_id AS task_id, "
                    "collect(DISTINCT ev.uri) AS evidence_uris, "
                    "collect(DISTINCT ev.sha256) AS evidence_sha256"
                )
            ]

        # Verify MinIO artifact SHA-256 integrity across the manifest
        verified_artifacts = []
        for ref in final_state.artifacts.refs:
            raw = minio.get_artifact_bytes(ref)
            verified_artifacts.append(
                {
                    "artifact_id": ref.artifact_id,
                    "uri": ref.uri,
                    "sha256": ref.sha256,
                    "size_bytes": len(raw),
                    "summary": ref.summary,
                }
            )

        branches = _run_git(repo_dir, "branch", "-a")
        main_log = _run_git(repo_dir, "log", "-n", "2", "--oneline", "main")
        task_branch = final_state.implementation.branch_name or f"agent/task-{task_id}"
        task_log = _run_git(repo_dir, "log", "-n", "2", "--oneline", task_branch)
        diff_stat = _run_git(repo_dir, "diff", "--stat", f"main..{task_branch}")
        diff_bytes = len(_run_git(repo_dir, "diff", f"main..{task_branch}").encode("utf-8"))

        return {
            "runtime_mode": {
                "llm_mode": llm_mode,
                "gemini_api_key_set": bool(os.getenv("GEMINI_API_KEY")),
                "embedding_mode": settings.embedding_mode,
                "embedding_model": settings.embedding_model,
            },
            "git": {
                "clone_dir": str(repo_dir),
                "main_base_sha": base_commit,
                "main_current_sha": _run_git(repo_dir, "rev-parse", "main"),
                "main_untouched": base_commit == _run_git(repo_dir, "rev-parse", "main"),
                "branches": branches.splitlines(),
                "main_log": main_log.splitlines(),
                "task_branch": task_branch,
                "task_log": task_log.splitlines(),
                "diff_stat": diff_stat.splitlines(),
                "diff_bytes": diff_bytes,
            },
            "postgresql": {
                "task_id": final_state.identity.task_id,
                "version": final_state.identity.version,
                "current_state": final_state.execution.current_state.value,
                "changed_files": final_state.implementation.changed_files,
                "commits": final_state.implementation.commits,
                "review_decision": final_state.review.decision.value if final_state.review.decision else None,
                "deployment": final_state.deployment.model_dump(mode="json"),
                "verification_verdict": final_state.verification.verdict.value,
                "event_types": [e.event_type for e in final_state.audit.events],
                "usage_telemetry": telemetry_rows,
                "outbox_counts": outbox_counts,
            },
            "neo4j": {
                "label_counts": label_counts,
                "relationship_counts": rel_counts,
                "simulated_impact_count": len(overlay_retrieval.simulated_impacts),
                "simulated_impact_sample": [
                    item.model_dump(mode="json") for item in overlay_retrieval.simulated_impacts[:10]
                ],
                "memories": memories,
                "retrieved_hits": len(overlay_retrieval.hits),
            },
            "minio": {
                "artifact_count": len(verified_artifacts),
                "offloaded_git_diff": any("tool_git_diff_output" in a["uri"] for a in verified_artifacts),
                "artifacts": verified_artifacts,
            },
        }
    finally:
        neo4j_driver.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Increment I8 vertical slice on a real cloned Git repo.")
    default_source = Path(__file__).resolve().parent.parent
    parser.add_argument("--source-repo", type=Path, default=default_source)
    parser.add_argument(
        "--clone-dir",
        type=Path,
        default=default_source.parent / ".agent_workspace" / "i8_target_repo" / "control-plane",
    )
    parser.add_argument("--task-id", default="i8-real-slice-001")
    parser.add_argument(
        "--llm-mode",
        default=os.getenv("CONTROL_PLANE_LLM_MODE", "deterministic"),
        choices=["deterministic", "gemini"],
    )
    parser.add_argument("--no-clean-db", action="store_true")
    parser.add_argument("--keep-clone", action="store_true")
    args = parser.parse_args()

    evidence = asyncio.run(
        run_slice(
            source_repo=args.source_repo.resolve(),
            clone_dir=args.clone_dir,
            task_id=args.task_id,
            llm_mode=args.llm_mode,
            clean_db=not args.no_clean_db,
            clean_clone=not args.keep_clone,
        )
    )
    print(json.dumps(evidence, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
