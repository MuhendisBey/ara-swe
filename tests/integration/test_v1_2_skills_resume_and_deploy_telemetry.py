"""Non-destructive live integration tests for V1.2: MarkdownSkillImporter, --resume-verification & deploy telemetry."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from ulid import ULID

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.cli import main as cli_main
from control_plane.config import ControlPlaneSettings
from control_plane.domain import (
    AgentProfileName,
    BindingValidationError,
    DeploymentResultStatus,
    EpicPlan,
    PlannedSlice,
    RepositoryRef,
    Verdict,
    WorkflowState,
)
from control_plane.memory.contracts import MemoryQuery, MemoryStatus
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider, build_embedding_provider
from control_plane.memory.skill_importer import MarkdownSkillImporter
from control_plane.orchestration.epic_orchestrator import EpicOrchestrator
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest
from control_plane.tools.contracts import ToolExecutionContext
from control_plane.tools.policy import ToolPolicyEngine
from control_plane.tools.providers.artifact_reader import ArtifactReadToolProvider
from control_plane.tools.registry import ToolRegistry

_TEST_ORG = "v12-test-org"
_TEST_DOMAIN = "v12-test-domain"
_TEST_TEAM = "v12-test-team"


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


def _cleanup_v12_records(pg_store: PostgresStateStore, neo4j_driver: Any, repo_name: str = "") -> None:
    with pg_store.connect() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM tasks WHERE task_id LIKE %s OR state_json::text LIKE %s", ("v12-%", f"%{_TEST_ORG}%"))
            cur.execute(
                "DELETE FROM transactional_outbox WHERE idempotency_key LIKE %s OR aggregate_id LIKE %s",
                ("%v12-%", "%v12-%"),
            )
        conn.commit()
    with neo4j_driver.session() as session:
        session.run(
            """
            MATCH (n)
            WHERE n.org = $org OR n.scope_id = $team OR ($repo <> '' AND n.repository = $repo) OR n.id CONTAINS 'v12-'
            DETACH DELETE n
            """,
            org=_TEST_ORG,
            team=_TEST_TEAM,
            repo=repo_name,
        ).consume()


def test_v12_markdown_skill_importer_binding_gate_and_progressive_read(
    pg_store: PostgresStateStore,
    neo4j_driver: Any,
    minio_store: MinioArtifactStore,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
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

    skill_dir = tmp_path / "v12-demo-skill"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "scripts" / "check.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    (skill_dir / "references" / "notes.md").write_text("# Notes\nDetailed ref.\n", encoding="utf-8")
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        """---
name: v12-demo-skill
version: 1.0.0
description: Concise skill summary for progressive disclosure test.
required_bindings:
  - TARGET_ENDPOINT
---
# V12 Demo Skill

## 1. Check target health
Run check.sh against TARGET_ENDPOINT.
""",
        encoding="utf-8",
    )

    importer = MarkdownSkillImporter(
        neo4j_provider,
        minio_store,
        org=_TEST_ORG,
        domain=_TEST_DOMAIN,
        team=_TEST_TEAM,
    )
    report_out = tmp_path / "skill_import_report.json"
    try:
        # 1. Missing required binding fails closed under ADR-017 Binding Gate
        with pytest.raises(BindingValidationError):
            importer.import_skill_md(skill_md, repository="*", activate=True)

        # 2. Import via CLI with --set TARGET_ENDPOINT=... succeeds & stores MinIO artifacts + Neo4j Procedure
        rc = cli_main(
            [
                "skill",
                "import",
                str(skill_md),
                "--org",
                _TEST_ORG,
                "--domain",
                _TEST_DOMAIN,
                "--team",
                _TEST_TEAM,
                "--repo",
                "*",
                "--set",
                "TARGET_ENDPOINT=http://192.0.2.10:8080/healthz",
                "--report-out",
                str(report_out),
            ]
        )
        assert rc == 0, capsys.readouterr().err
        imported = json.loads(report_out.read_text(encoding="utf-8"))
        assert imported["status"] == MemoryStatus.ACTIVE.value
        assert len(imported["companion_artifact_uris"]) == 2

        # 3. Retrieved Procedure contains compact summary + provenance URI, readable via read_artifact
        retrieval = RetrievalAPI(neo4j_driver, neo4j_provider)
        hits = retrieval.retrieve(
            RetrievalRequest(
                query=MemoryQuery(
                    query_text="progressive disclosure skill TARGET_ENDPOINT",
                    org=_TEST_ORG,
                    repository="*",
                )
            )
        ).hits
        proc_hit = next(h for h in hits if h.entry.memory_id == imported["procedure_urn"])
        assert "Progressive disclosure" in proc_hit.entry.statement

        reader = ArtifactReadToolProvider(minio_store)
        reader.allow_uris([imported["primary_artifact_uri"]])
        reg = ToolRegistry(ToolPolicyEngine())
        reg.register_provider(reader)
        res = reg.execute(
            "read_artifact",
            {"uri": imported["primary_artifact_uri"], "start_line": 1, "end_line": 20},
            ToolExecutionContext(
                task_id="v12-skill-read",
                correlation_id="corr-skill-read",
                actor_profile=AgentProfileName.DEVELOPER,
            ),
        )
        assert res.status == "ok"
        assert "Run check.sh against TARGET_ENDPOINT." in res.structured["content"]
    finally:
        _cleanup_v12_records(pg_store, neo4j_driver)


@pytest.mark.asyncio
async def test_v12_resume_verification_skips_developer_and_deploy_records_telemetry(
    pg_store: PostgresStateStore,
    neo4j_driver: Any,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    uid = str(ULID()).lower()[:8]
    epic_id = f"v12-rv-{uid}"
    repo_name = f"v12-rv-repo-{uid}"
    repo_dir = tmp_path / repo_name
    bindings_file = tmp_path / f"{repo_name}-bindings.yaml"
    state_file = tmp_path / f"{repo_name}-state.json"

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
    orch = EpicOrchestrator(
        pg_store=pg_store,
        neo4j_provider=neo4j_provider,
        retrieval_api=retrieval,
        artifact_store=minio_store,
        settings=settings,
        llm_mode="deterministic",
    )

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
                title="Math helper + targets",
                objective="Create src/m.py, tests/test_m.py, and deploy/targets.yaml",
                acceptance_criteria=["m.py exports mul()", "Boundary unit test checks 0 case"],
                dependencies=[],
                estimated_files=["pyproject.toml", "src/m.py", "tests/test_m.py", "deploy/targets.yaml"],
                toolchain="python",
            )
        ],
    )
    targets_yaml = """
version: "1.0"
targets:
  local_preview:
    required_bindings: ["PREVIEW_TAG"]
    deploy:
      argv: ["python3", "-c", "print('deployed', '${PREVIEW_TAG}')"]
    verify_version:
      argv: ["python3", "-c", "print('active_version=0.1.0')"]
      version_regex: "active_version=([0-9.]+)"
    rollback:
      argv: ["python3", "-c", "print('rollback')"]
"""
    edits = {
        "slice-1": {
            "pyproject.toml": '[project]\nname = "v12-rv"\nversion = "0.1.0"\n',
            "src/m.py": "def mul(a: int, b: int) -> int:\n    return a * b\n",
            "tests/test_m.py": "from m import mul\ndef test_mul_zero() -> None:\n    assert mul(5, 0) == 0\n",
            "deploy/targets.yaml": targets_yaml,
        }
    }

    try:
        # 1. Simulate Developer succeeding & committing, then QA failing / budget stopping slice-1
        _, fail_report = await orch.run_epic(
            raw_prompt="Build math helper with PREVIEW_TAG=demo",
            repository_ref=repo_ref,
            auto_merge=False,
            precomputed_plan=plan,
            bindings_file=bindings_file,
            state_file=state_file,
            slice_planned_edits=edits,
            slice_qa_decisions={
                "slice-1": [
                    {"force_verdict": "FAIL", "force_findings": [{"severity": "error", "summary": "Stop before QA pass"}]},
                    {"force_verdict": "FAIL", "force_findings": [{"severity": "error", "summary": "Stop before QA pass"}]},
                    {"force_verdict": "FAIL", "force_findings": [{"severity": "error", "summary": "Stop before QA pass"}]},
                ]
            },
        )
        assert fail_report.overall_verdict == Verdict.FAIL
        assert fail_report.slices[0].commits

        # 2. Resume with resume_verification=True -> Developer is skipped!
        _, ok_report = await orch.run_epic(
            raw_prompt="Resume verification only",
            repository_ref=repo_ref,
            auto_merge=True,
            resume_verification=True,
            bindings_file=bindings_file,
            state_file=state_file,
        )
        assert ok_report.overall_verdict == Verdict.PASS
        assert ok_report.slices[0].workflow_state == WorkflowState.APPROVED
        profiles_executed = [row["profile"] for row in ok_report.slices[0].usage_telemetry]
        assert "developer" not in profiles_executed
        assert "qa" in profiles_executed
        assert "reviewer" in profiles_executed
        assert (repo_dir / "src" / "m.py").is_file()

        # 3. Standalone deploy populates tokens_used, tool_calls, and models_observed
        dep_rec = await orch.deploy_target(
            repository_ref=repo_ref,
            environment="local_preview",
            bindings_file=bindings_file,
            artifact_version="0.1.0",
        )
        assert dep_rec.workflow_state == WorkflowState.COMPLETED
        assert dep_rec.deployment_result == DeploymentResultStatus.SUCCEEDED
        assert dep_rec.tokens_used > 0
        assert dep_rec.tool_calls >= 4
        observed_profiles = {m["profile"] for m in dep_rec.models_observed}
        assert {"deployment", "production_verifier"}.issubset(observed_profiles)
        assert (
            subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, text=True).strip()
            == "main"
        )
    finally:
        _cleanup_v12_records(pg_store, neo4j_driver, repo_name=repo_name)
