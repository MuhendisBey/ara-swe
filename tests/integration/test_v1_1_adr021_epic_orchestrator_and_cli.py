"""Non-destructive live integration tests for ADR-021 EpicOrchestrator & CLI.

Uses isolated org/task namespaces against running PostgreSQL, Neo4j, and MinIO
services WITHOUT truncating existing database tables or live graph nodes.
"""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from ulid import ULID

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.cli import main as cli_main
from control_plane.config import ControlPlaneSettings
from control_plane.domain import (
    DeploymentResultStatus,
    EpicPlan,
    ExtractedRule,
    PlannedSlice,
    RepositoryRef,
    Verdict,
    WorkflowState,
)
from control_plane.memory.contracts import MemoryQuery
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider, build_embedding_provider
from control_plane.orchestration.epic_orchestrator import EpicOrchestrator
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest

_TEST_ORG = "adr021-test-org"
_TEST_DOMAIN = "adr021-test-domain"
_TEST_TEAM = "adr021-test-team"


def _dyn_ip(*octets: int) -> str:
    return ".".join(str(o) for o in octets)


def _cleanup_adr021_records(
    pg_store: PostgresStateStore,
    neo4j_driver: Any,
    task_ids: list[str],
    repo_name: str,
) -> None:
    with pg_store.connect() as conn:
        with conn.cursor() as cur:
            if task_ids:
                cur.execute("DELETE FROM tasks WHERE task_id = ANY(%s)", (task_ids,))
            cur.execute("DELETE FROM tasks WHERE task_id LIKE %s", ("adr021-%",))
            cur.execute(
                "DELETE FROM transactional_outbox WHERE idempotency_key LIKE %s OR aggregate_id LIKE %s",
                ("%adr021-%", "%adr021-%"),
            )
        conn.commit()
    with neo4j_driver.session() as session:
        session.run(
            """
            MATCH (n)
            WHERE n.org = $org OR n.repository = $repo OR n.scope_id = $team OR n.id CONTAINS $epic_prefix
            DETACH DELETE n
            """,
            org=_TEST_ORG,
            repo=repo_name,
            team=_TEST_TEAM,
            epic_prefix="adr021-",
        ).consume()


def _detect_live_vector_dimensions(neo4j_driver: Any) -> int:
    with neo4j_driver.session() as session:
        rows = session.run(
            "SHOW INDEXES YIELD name, type, options WHERE name = 'lesson_embedding'"
        ).data()
    for row in rows:
        opts = row.get("options") or {}
        cfg = opts.get("indexConfig") or {}
        dims = cfg.get("vector.dimensions")
        if isinstance(dims, int) and dims > 0:
            return dims
    return 64


def _make_orchestrator(
    pg_store: PostgresStateStore,
    neo4j_driver: Any,
    minio_store: MinioArtifactStore,
) -> EpicOrchestrator:
    dims = _detect_live_vector_dimensions(neo4j_driver)
    settings = ControlPlaneSettings(llm_mode="deterministic", embedding_dimensions=dims)
    embedder = build_embedding_provider(settings)
    neo4j_provider = Neo4jMemoryProvider(
        neo4j_driver,
        embedder=embedder,
        org=_TEST_ORG,
        domain=_TEST_DOMAIN,
        team=_TEST_TEAM,
    )
    retrieval = RetrievalAPI(neo4j_driver, neo4j_provider)
    return EpicOrchestrator(
        pg_store=pg_store,
        neo4j_provider=neo4j_provider,
        retrieval_api=retrieval,
        artifact_store=minio_store,
        settings=settings,
        llm_mode="deterministic",
    )


@pytest.mark.asyncio
async def test_adr021_greenfield_epic_scrubs_minio_seeds_rules_and_merges_slices(
    pg_store: PostgresStateStore,
    neo4j_driver: Any,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    uid = str(ULID()).lower()[:8]
    epic_id = f"adr021-gf-{uid}"
    repo_name = f"adr021-gf-repo-{uid}"
    repo_dir = tmp_path / repo_name
    bindings_file = tmp_path / f"{repo_name}-bindings.yaml"
    state_file = tmp_path / f"{repo_name}-state.json"

    priv_server = _dyn_ip(192, 168, 77, 10)
    raw_prompt = f"Build greenfield Python library deploying to Server IP: {priv_server}, PREVIEW_PORT=9123."
    repo_ref = RepositoryRef(
        org=_TEST_ORG,
        domain=_TEST_DOMAIN,
        team=_TEST_TEAM,
        repo_name=repo_name,
        repo_path=str(repo_dir),
        base_branch="main",
        bootstrap_if_empty=True,
        toolchain="python",
    )

    plan = EpicPlan(
        epic_id=epic_id,
        repo_name=repo_name,
        detected_toolchain="python",
        extracted_rules=[
            ExtractedRule(
                rule_id="no-private-ips",
                summary="Keep zero RFC 1918 IPs in tracked repo and use placeholders",
                statement="Never hardcode RFC 1918 LAN IPs or secrets in tracked code; use ${SERVER_HOST}.",
            )
        ],
        slices=[
            PlannedSlice(
                slice_id="slice-1",
                title="Core math helper",
                objective="Create src/pkg/calc.py and unit tests",
                acceptance_criteria=["calc.py exports add()", "Unit test verifies boundary 0 case"],
                dependencies=[],
                estimated_files=["pyproject.toml", "src/pkg/__init__.py", "src/pkg/calc.py", "tests/test_calc.py"],
                toolchain="python",
            ),
            PlannedSlice(
                slice_id="slice-2",
                title="Formatter layer",
                objective="Create src/pkg/fmt.py building on calc",
                acceptance_criteria=["fmt.py formats calc results", "Unit test checks negative numbers"],
                dependencies=["slice-1"],
                estimated_files=["src/pkg/fmt.py", "tests/test_fmt.py"],
                toolchain="python",
            ),
        ],
    )
    edits = {
        "slice-1": {
            "pyproject.toml": '[project]\nname = "adr021-demo"\nversion = "0.1.0"\n',
            "src/pkg/__init__.py": "",
            "src/pkg/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_calc.py": (
                "from pkg.calc import add\n\n"
                "def test_add_boundaries() -> None:\n"
                "    assert add(0, 0) == 0\n"
                "    assert add(-3, 5) == 2\n"
            ),
        },
        "slice-2": {
            "src/pkg/fmt.py": "from pkg.calc import add\n\ndef fmt_sum(a: int, b: int) -> str:\n    return f'sum={add(a, b)}'\n",
            "tests/test_fmt.py": (
                "from pkg.fmt import fmt_sum\n\n"
                "def test_fmt_negative() -> None:\n"
                "    assert fmt_sum(-4, -1) == 'sum=-5'\n"
            ),
        },
    }

    orch = _make_orchestrator(pg_store, neo4j_driver, minio_store)
    created_tasks: list[str] = []
    try:
        returned_plan, report = await orch.run_epic(
            raw_prompt=raw_prompt,
            repository_ref=repo_ref,
            auto_merge=True,
            precomputed_plan=plan,
            bindings_file=bindings_file,
            state_file=state_file,
            slice_planned_edits=edits,
        )
        created_tasks = [s.task_id for s in report.slices]
        assert returned_plan.epic_id == epic_id
        assert report.overall_verdict == Verdict.PASS
        assert report.status == "COMPLETED"
        assert report.execution_order == ["slice-1", "slice-2"]
        assert len(report.slices) == 2
        assert all(s.workflow_state == WorkflowState.APPROVED for s in report.slices)
        assert all(s.merge_commit is not None for s in report.slices)
        assert all(len(s.usage_telemetry) >= 3 for s in report.slices)

        # Verify MinIO scrubbed prompt evidence never stored the raw RFC 1918 IP
        assert report.prompt_evidence_uri is not None
        bucket_prefix = f"s3://{minio_store.bucket}/"
        obj_name = report.prompt_evidence_uri.removeprefix(bucket_prefix)
        raw_minio_text = minio_store._client.get_object(minio_store.bucket, obj_name).read().decode("utf-8")
        assert priv_server not in raw_minio_text
        assert "${SERVER_HOST}" in raw_minio_text

        # Verify seeded Neo4j rule stays ACTIVE and non-stale after merges!
        retrieval = RetrievalAPI(neo4j_driver, orch._neo4j)
        hits = retrieval.retrieve(
            RetrievalRequest(
                query=MemoryQuery(
                    query_text="RFC 1918 placeholder rule",
                    org=_TEST_ORG,
                    repository=repo_name,
                )
            )
        ).hits
        assert any(h.entry.memory_id in report.seeded_rule_urns and not h.is_stale for h in hits)

        # Verify main branch actually received both merged slices
        assert (repo_dir / "src" / "pkg" / "fmt.py").is_file()
        assert stat.S_IMODE(bindings_file.stat().st_mode) == 0o600
    finally:
        _cleanup_adr021_records(pg_store, neo4j_driver, created_tasks, repo_name)


@pytest.mark.asyncio
async def test_adr021_fail_fast_circuit_breaker_and_resume_from_slice_and_followup(
    pg_store: PostgresStateStore,
    neo4j_driver: Any,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    uid = str(ULID()).lower()[:8]
    epic_id = f"adr021-res-{uid}"
    repo_name = f"adr021-res-repo-{uid}"
    repo_dir = tmp_path / repo_name
    bindings_file = tmp_path / f"{repo_name}-bindings.yaml"
    state_file = tmp_path / f"{repo_name}-state.json"
    repo_ref = RepositoryRef(
        org=_TEST_ORG,
        domain=_TEST_DOMAIN,
        team=_TEST_TEAM,
        repo_name=repo_name,
        repo_path=str(repo_dir),
        base_branch="main",
        bootstrap_if_empty=True,
        toolchain="python",
    )

    plan = EpicPlan(
        epic_id=epic_id,
        repo_name=repo_name,
        detected_toolchain="python",
        slices=[
            PlannedSlice(
                slice_id="slice-1",
                title="Base module",
                objective="Create base module",
                acceptance_criteria=["Base passes build", "Unit test verifies base"],
                dependencies=[],
                estimated_files=["pyproject.toml", "src/base.py", "tests/test_base.py"],
                toolchain="python",
            ),
            PlannedSlice(
                slice_id="slice-2",
                title="Extension module",
                objective="Create extension module",
                acceptance_criteria=["Ext passes build", "Unit test verifies ext"],
                dependencies=["slice-1"],
                estimated_files=["src/ext.py", "tests/test_ext.py"],
                toolchain="python",
            ),
        ],
    )
    edits = {
        "slice-1": {
            "pyproject.toml": '[project]\nname = "adr021-res"\nversion = "0.1.0"\n',
            "src/base.py": "def ok() -> bool:\n    return True\n",
            "tests/test_base.py": "from base import ok\ndef test_ok() -> None:\n    assert ok() is True\n",
        },
        "slice-2": {
            "src/ext.py": "from base import ok\ndef ext_ok() -> bool:\n    return ok()\n",
            "tests/test_ext.py": "from ext import ext_ok\ndef test_ext_ok() -> None:\n    assert ext_ok() is True\n",
        },
    }

    orch = _make_orchestrator(pg_store, neo4j_driver, minio_store)
    created_tasks: list[str] = []
    try:
        # Force slice-2 QA failure across all 3 cycles -> triggers circuit breaker
        _, fail_report = await orch.run_epic(
            raw_prompt="Two-slice test repo",
            repository_ref=repo_ref,
            precomputed_plan=plan,
            bindings_file=bindings_file,
            state_file=state_file,
            slice_planned_edits=edits,
            slice_qa_decisions={
                "slice-2": [
                    {"force_verdict": "FAIL", "force_findings": [{"severity": "error", "summary": "Simulated QA failure"}]},
                    {"force_verdict": "FAIL", "force_findings": [{"severity": "error", "summary": "Simulated QA failure"}]},
                    {"force_verdict": "FAIL", "force_findings": [{"severity": "error", "summary": "Simulated QA failure"}]},
                ]
            },
        )
        created_tasks.extend(s.task_id for s in fail_report.slices)
        assert fail_report.overall_verdict == Verdict.FAIL
        assert fail_report.failed_slice_id == "slice-2"
        assert fail_report.slices[0].workflow_state == WorkflowState.APPROVED
        assert fail_report.slices[1].workflow_state == WorkflowState.QA_FAILED
        slice1_task_id = fail_report.slices[0].task_id

        # Resume cleanly from slice-2 without re-running slice-1
        _, ok_report = await orch.run_epic(
            raw_prompt="Resume from slice-2",
            repository_ref=repo_ref,
            resume_from="slice-2",
            bindings_file=bindings_file,
            state_file=state_file,
            slice_planned_edits=edits,
        )
        created_tasks.extend(s.task_id for s in ok_report.slices)
        assert ok_report.overall_verdict == Verdict.PASS
        assert ok_report.slices[0].task_id == slice1_task_id
        assert ok_report.slices[1].workflow_state == WorkflowState.APPROVED

        # Follow-up prompt on existing repo via EpicPlanner auto-selects 1-slice plan
        f_plan, f_report = await orch.run_epic(
            raw_prompt="Add minor helper docstring",
            repository_ref=repo_ref,
            plan_only=True,
            bindings_file=bindings_file,
            epic_id=f"adr021-fu-{uid}",
        )
        created_tasks.append(f"{f_plan.epic_id}-plan")
        assert len(f_plan.slices) == 1
        assert f_report.status == "PLANNED_ONLY"
    finally:
        _cleanup_adr021_records(pg_store, neo4j_driver, created_tasks, repo_name)


def test_adr021_cli_standalone_deploy_end_to_end(
    pg_store: PostgresStateStore,
    neo4j_driver: Any,
    minio_store: MinioArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    uid = str(ULID()).lower()[:8]
    repo_name = f"adr021-dep-{uid}"
    repo_dir = tmp_path / repo_name
    repo_dir.mkdir(parents=True)
    (repo_dir / "deploy").mkdir(parents=True)
    (repo_dir / "deploy" / "targets.yaml").write_text(
        """
version: "1.0"
targets:
  staging:
    required_bindings: ["TARGET_HOST", "ARTIFACT_TAG"]
    deploy:
      argv: ["python3", "-c", "import sys; print('deployed', sys.argv[1], sys.argv[2])", "${TARGET_HOST}", "${ARTIFACT_TAG}"]
    verify_version:
      argv: ["python3", "-c", "print('active_version=0.2.0')"]
      version_regex: "active_version=([0-9.]+)"
    rollback:
      argv: ["python3", "-c", "print('rolled_back')"]
""",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "init target repo",
        ],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    bindings_file = tmp_path / f"{repo_name}-bindings.yaml"
    report_out = tmp_path / "deploy_report.json"
    priv_target = _dyn_ip(10, 88, 12, 4)

    monkeypatch.setenv("CONTROL_PLANE_LLM_MODE", "deterministic")
    rc = cli_main(
        [
            "deploy",
            "--repo-dir",
            str(repo_dir),
            "--env",
            "staging",
            "--org",
            _TEST_ORG,
            "--domain",
            _TEST_DOMAIN,
            "--team",
            _TEST_TEAM,
            "--bindings-file",
            str(bindings_file),
            "--prompt",
            f"Target IP: {priv_target}",
            "--set",
            "ARTIFACT_TAG=v0.2.0",
            "--artifact-version",
            "0.2.0",
            "--llm-mode",
            "deterministic",
            "--report-out",
            str(report_out),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err + captured.out
    data = json.loads(report_out.read_text(encoding="utf-8"))
    created_task_id = data["task_id"]
    try:
        assert data["workflow_state"] == WorkflowState.COMPLETED.value
        assert data["deployment_result"] == DeploymentResultStatus.SUCCEEDED.value
        assert data["verification_verdict"] == Verdict.PASS.value
        branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, text=True
        ).strip()
        assert branch == "main"
    finally:
        _cleanup_adr021_records(pg_store, neo4j_driver, [created_task_id], repo_name)
