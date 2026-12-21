"""Integration tests for Increment I2 against live Neo4j (Hybrid Retrieval + V3 Overlay)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from ulid import ULID

from control_plane.context.context_builder import ContextComposer
from control_plane.domain import (
    AgentProfileName,
    RepositoryRef,
    ScopeLevel,
    TaskIdentity,
    TaskRequest,
    TaskState,
    WorkflowState,
)
from control_plane.memory.contracts import (
    EvidenceRef,
    MemoryCandidate,
    MemoryQuery,
    MemoryStatus,
    MemoryType,
    RepositoryValidity,
)
from control_plane.memory.manager import MemoryManager
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.memory.topology_sync import TopologySyncWorker
from control_plane.retrieval.overlay_simulator import ScenarioDelta
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest


def _init_multi_component_repo(repo_dir: Path) -> str:
    (repo_dir / "src" / "core").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "api").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "core" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "core" / "pricing.py").write_text(
        "def compute_total(amount: int) -> int:\n    return amount\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "api" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "api" / "checkout.py").write_text(
        "from core.pricing import compute_total\n\ndef checkout(amount: int) -> int:\n    return compute_total(amount)\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_pricing.py").write_text(
        "from core.pricing import compute_total\n\ndef test_compute_total() -> None:\n    assert compute_total(10) == 10\n",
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


def test_v3_hybrid_retrieval_and_ephemeral_overlay_no_neo4j_mutation(clean_neo4j, tmp_path: Path) -> None:
    repo_dir = tmp_path / "shop-app"
    commit = _init_multi_component_repo(repo_dir)

    provider = Neo4jMemoryProvider(clean_neo4j)
    TopologySyncWorker(provider).sync_repository(repo_dir, repo_name="shop-app")

    ev = EvidenceRef(
        evidence_id=f"ev-{ULID()}",
        uri="s3://control-plane-artifacts/tasks/t0/qa.log",
        sha256="e" * 64,
        summary="QA pricing validation",
    )
    manager = MemoryManager(provider)
    validated = manager.submit_candidate(
        MemoryCandidate(
            candidate_id="pricing-lesson",
            statement="Changes to core.pricing.compute_total must verify downstream api.checkout",
            summary="Verify checkout when pricing changes",
            type=MemoryType.LESSON,
            producer_profile="qa",
            runtime_id="adk_native",
            task_id="t0",
            evidence_refs=[ev],
            repository_validity=RepositoryValidity(
                repository="shop-app",
                commit=commit,
                files=["src/core/pricing.py"],
            ),
            confidence=0.92,
        ),
        task_id="t0",
        qa_confirmed=True,
        activate=True,
    )
    assert validated.status == MemoryStatus.ACTIVE

    with clean_neo4j.session() as session:
        before_nodes = session.run("MATCH (n) RETURN count(n) AS c").single()["c"]
        before_rels = session.run("MATCH ()-[r]->() RETURN count(r) AS c").single()["c"]

    api = RetrievalAPI(clean_neo4j, provider)
    response = api.retrieve(
        RetrievalRequest(
            query=MemoryQuery(
                query_text="compute_total pricing checkout",
                repository="shop-app",
                current_commit=commit,
                allowed_scopes=[ScopeLevel.L0_EXECUTION, ScopeLevel.L1_TEAM],
                deny_unvalidated_lessons=True,
            ),
            scenario_delta=ScenarioDelta(
                changed_files=["src/core/pricing.py"],
                modified_symbols=["compute_total"],
            ),
        )
    )

    # Assert Neo4j was NOT mutated by Ephemeral Graph Overlay (V3)
    with clean_neo4j.session() as session:
        after_nodes = session.run("MATCH (n) RETURN count(n) AS c").single()["c"]
        after_rels = session.run("MATCH ()-[r]->() RETURN count(r) AS c").single()["c"]
    assert after_nodes == before_nodes
    assert after_rels == before_rels

    # Verify federated-ready provenance fields (ADR-012)
    assert len(response.hits) >= 1
    top_hit = response.hits[0]
    assert top_hit.authority_level == "TEAM_LOCAL"
    assert top_hit.source_scope == ScopeLevel.L1_TEAM
    assert top_hit.publisher_id == "local-team-node"
    assert ev.uri in top_hit.provenance_refs

    # Verify SIMULATED_IMPACT includes downstream api component/test
    impact_names = {item.name for item in response.simulated_impacts}
    assert all(item.impact_tag == "SIMULATED_IMPACT" for item in response.simulated_impacts)
    assert "test_pricing" in impact_names or "api" in impact_names or "core" in impact_names

    # Compose ContextPack for Reviewer
    task_state = TaskState(
        identity=TaskIdentity(task_id="t-review", correlation_id="c-review", version=4),
        request=TaskRequest(
            objective="Modify compute_total tax handling",
            acceptance_criteria=["pytest passes"],
            repository_ref=RepositoryRef(repo_name="shop-app", repo_path=str(repo_dir), commit_sha=commit),
        ),
    )
    task_state.execution.current_state = WorkflowState.REVIEWING
    task_state.implementation.changed_files = ["src/core/pricing.py"]

    pack = ContextComposer().compose(
        task_state=task_state,
        target_profile=AgentProfileName.REVIEWER,
        retrieval_response=response,
    )
    assert pack.target_profile == AgentProfileName.REVIEWER
    assert len(pack.simulated_impact) == len(response.simulated_impacts)
    assert len(pack.retrieved_knowledge) >= 1
