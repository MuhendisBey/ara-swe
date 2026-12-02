"""Integration tests for Increment I5: Large output offloading (A8) and Deploy/Verify (S1, S9, S10)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain import (
    AgentProfileName,
    Capability,
    DeploymentResultStatus,
    RepositoryRef,
    TaskRequest,
    Verdict,
    WorkflowState,
)
from control_plane.memory.contracts import ProviderHealth
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI
from control_plane.runtimes.contracts import CancelResult
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult
from control_plane.tools.providers.deployment_tools import ReleaseDeploymentToolProvider
from control_plane.tools.providers.verification_tools import (
    HttpSmokeToolProvider,
    ObservabilityToolProvider,
    PlaywrightBrowserToolProvider,
)
from control_plane.tools.registry import ToolRegistry


def _init_repo(repo_dir: Path) -> str:
    (repo_dir / "src" / "app").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo_dir / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "app" / "svc.py").write_text("def ping() -> str:\n    return 'ok'\n", encoding="utf-8")
    (repo_dir / "tests" / "test_svc.py").write_text(
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))\n"
        "from app.svc import ping\n\ndef test_ping() -> None:\n    assert ping() == 'ok'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "init"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()


class _LargeOutputProvider:
    def provider_id(self) -> str:
        return "large_mcp_stub"

    def health(self) -> ProviderHealth:
        return ProviderHealth(provider_id="large_mcp_stub", healthy=True)

    def capabilities(self) -> set[Capability]:
        return {Capability.OBSERVABILITY}

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="dump_logs",
                canonical_name="dump_logs",
                capability=Capability.OBSERVABILITY,
                description="Emit huge log payload",
            )
        ]

    def execute(self, tool_name: str, typed_input: dict, context: ToolExecutionContext) -> ToolResult:
        return ToolResult(
            tool=tool_name,
            status="ok",
            summary="Huge log dump",
            structured={"lines": ["log-entry-data " * 20 for _ in range(80)]},
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False)


def test_a8_large_tool_output_offloaded_to_minio(minio_store: MinioArtifactStore) -> None:
    reg = ToolRegistry(artifact_store=minio_store, large_output_threshold_bytes=512)
    reg.register_provider(_LargeOutputProvider())
    res = reg.execute(
        "dump_logs",
        {},
        ToolExecutionContext(
            task_id="i5-a8",
            correlation_id="c-a8",
            actor_profile=AgentProfileName.PRODUCTION_VERIFIER,
        ),
    )
    assert res.structured["offloaded"] is True
    assert len(res.artifact_refs) == 1
    raw = minio_store.get_artifact_bytes(res.artifact_refs[0])
    assert b"log-entry-data" in raw


async def test_s1_full_lifecycle_to_completed(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo-s1"
    commit = _init_repo(repo_dir)
    deployer = ReleaseDeploymentToolProvider(deploy_outcomes=[DeploymentResultStatus.SUCCEEDED])
    provider = Neo4jMemoryProvider(clean_neo4j)
    supervisor = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        extra_tool_providers=[
            deployer,
            HttpSmokeToolProvider(check_passes=True),
            PlaywrightBrowserToolProvider(check_passes=True),
            ObservabilityToolProvider(check_passes=True),
        ],
    )
    req = TaskRequest(
        objective="Add pong() helper",
        repository_ref=RepositoryRef(repo_name="app", repo_path=str(repo_dir), commit_sha=commit),
    )
    edits = {
        "src/app/svc.py": "def ping() -> str:\n    return 'ok'\n\ndef pong() -> str:\n    return 'pong'\n",
    }
    final = await supervisor.run_full_lifecycle(
        req,
        task_id="i5-s1",
        planned_edits=edits,
        artifact_version="0.2.0",
    )
    assert final.execution.current_state == WorkflowState.COMPLETED
    assert final.deployment.result == DeploymentResultStatus.SUCCEEDED
    assert final.verification.verdict == Verdict.PASS
    assert len(deployer.deploy_calls) == 1
    assert deployer.active_version == "0.2.0"


async def test_s9_unknown_deployment_verifies_target_before_retry_and_s10_rollback(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    # S9: Ambiguous UNKNOWN when target ALREADY updated -> verify prevents duplicate deploy!
    repo_dir = tmp_path / "repo-s9"
    commit = _init_repo(repo_dir)
    deployer_s9 = ReleaseDeploymentToolProvider(
        initial_version="0.1.0",
        deploy_outcomes=[DeploymentResultStatus.UNKNOWN],
        version_already_updated_on_unknown=True,
    )
    provider = Neo4jMemoryProvider(clean_neo4j)
    sup_s9 = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        extra_tool_providers=[
            deployer_s9,
            HttpSmokeToolProvider(check_passes=True),
            PlaywrightBrowserToolProvider(check_passes=True),
            ObservabilityToolProvider(check_passes=True),
        ],
    )
    res_s9 = await sup_s9.run_full_lifecycle(
        TaskRequest(
            objective="Deploy with ambiguous ack",
            repository_ref=RepositoryRef(repo_name="app-s9", repo_path=str(repo_dir), commit_sha=commit),
        ),
        task_id="i5-s9",
        planned_edits={"src/app/svc.py": "def ping() -> str:\n    return 'ok'\n\ndef ping2() -> str:\n    return 'ok2'\n"},
        artifact_version="0.2.1",
    )
    assert res_s9.execution.current_state == WorkflowState.COMPLETED
    assert len(deployer_s9.verify_calls) == 1
    assert len(deployer_s9.deploy_calls) == 1  # No duplicate retry because target already at 0.2.1!
    assert any(e.event_type == "DEPLOYMENT_STATUS_UNKNOWN" for e in clean_postgres.get_events("i5-s9"))

    # S10: Production smoke fails -> ROLLBACK_REQUIRED + rollback executed
    repo_dir10 = tmp_path / "repo-s10"
    commit10 = _init_repo(repo_dir10)
    deployer_s10 = ReleaseDeploymentToolProvider(
        initial_version="0.1.0",
        deploy_outcomes=[DeploymentResultStatus.SUCCEEDED],
    )
    sup_s10 = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        extra_tool_providers=[
            deployer_s10,
            HttpSmokeToolProvider(check_passes=False),
            PlaywrightBrowserToolProvider(check_passes=True),
            ObservabilityToolProvider(check_passes=True),
        ],
    )
    res_s10 = await sup_s10.run_full_lifecycle(
        TaskRequest(
            objective="Deploy failing smoke check",
            repository_ref=RepositoryRef(repo_name="app-s10", repo_path=str(repo_dir10), commit_sha=commit10),
        ),
        task_id="i5-s10",
        planned_edits={"src/app/svc.py": "def ping() -> str:\n    return 'ok'\n\ndef health() -> str:\n    return 'degraded'\n"},
        artifact_version="0.2.2",
        auto_rollback=True,
    )
    assert res_s10.execution.current_state == WorkflowState.ROLLBACK_REQUIRED
    assert res_s10.deployment.result == DeploymentResultStatus.ROLLED_BACK
    assert deployer_s10.active_version == "0.1.0"
    assert len(deployer_s10.rollback_calls) == 1
