"""Integration tests for Increment I1 against live PostgreSQL + Neo4j (V1, V2, V4, M6, M7, M10)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from ulid import ULID

from control_plane.domain import (
    AbstractContract,
    BindingSlotKind,
    BindingValidationError,
    Capability,
    ConcreteBinding,
    ConflictStatus,
    LocalBindingManifest,
    NodeLabel,
    RepositoryRef,
    RequiredBindingSlot,
    ScopeLevel,
    TaskIdentity,
    TaskRequest,
    TaskState,
    WorkflowState,
    build_urn,
)
from control_plane.memory.contracts import (
    EvidenceRef,
    MemoryCandidate,
    MemoryEntry,
    MemoryProvenance,
    MemoryQuery,
    MemoryStatus,
    MemoryType,
    RepositoryValidity,
)
from control_plane.memory.ingestion_worker import KnowledgeIngestionWorker
from control_plane.memory.manager import MemoryManager
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.memory.topology_sync import TopologySyncWorker
from control_plane.persistence.outbox import build_outbox_record
from control_plane.persistence.postgres_state import PostgresStateStore


def _init_synthetic_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo-calc"\nversion = "0.1.0"\ndependencies = ["pydantic>=2.0"]\n',
        encoding="utf-8",
    )
    (repo_dir / "src" / "demo_calc").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "demo_calc" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "demo_calc" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests" / "test_math_ops.py").write_text(
        "from demo_calc.math_ops import add\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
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
            "init synthetic repo",
        ],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()


def test_v2_topology_sync_automated_and_idempotent(clean_neo4j, tmp_path: Path) -> None:
    repo_dir = tmp_path / "demo-calc"
    _init_synthetic_repo(repo_dir)

    provider = Neo4jMemoryProvider(clean_neo4j)
    syncer = TopologySyncWorker(provider)
    summary1 = syncer.sync_repository(repo_dir, repo_name="demo-calc")

    assert "demo_calc" in summary1.components
    assert "add" in summary1.interfaces
    assert "tests/test_math_ops.py" in summary1.tests

    # Commit a new interface and verify Topology Sync updates Neo4j automatically
    (repo_dir / "src" / "demo_calc" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\ndef multiply(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "add multiply"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    summary2 = syncer.sync_repository(repo_dir, repo_name="demo-calc")
    assert "multiply" in summary2.interfaces

    with clean_neo4j.session() as session:
        iface_count = session.run(
            "MATCH (r:Repository {name: 'demo-calc'})-[:CONTAINS*1..3]->(m:Module)-[:EXPOSES]->(i:Interface) RETURN count(DISTINCT i) AS c"
        ).single()["c"]
        tested_edges = session.run(
            "MATCH (m:Module)-[:TESTED_BY]->(t:Test) RETURN count(t) AS c"
        ).single()["c"]
    assert iface_count == 2
    assert tested_edges >= 1


def test_v1_outbox_atomicity_and_replay_idempotency(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
) -> None:
    pg_store = clean_postgres
    task_id = f"t-{ULID()}"
    corr_id = f"c-{ULID()}"
    state = TaskState(
        identity=TaskIdentity(task_id=task_id, correlation_id=corr_id, version=1),
        request=TaskRequest(
            objective="Verify outbox idempotency",
            repository_ref=RepositoryRef(repo_name="demo-calc", repo_path="/tmp/demo"),
        ),
    )
    pg_store.create_task(writer_id="supervisor", initial_state=state)

    lesson_urn = build_urn(
        org="default-org",
        domain="software-engineering",
        team="core-platform",
        entity_type="lesson",
        natural_key=f"outbox-lesson:{task_id}",
    )
    entry = MemoryEntry(
        memory_id=lesson_urn,
        scope_type=ScopeLevel.L1_TEAM,
        scope_id="repo:demo-calc",
        type=MemoryType.LESSON,
        name="Idempotent Outbox Lesson",
        statement="Always run pytest before reviewer handoff",
        summary="Run pytest before review",
        provenance=MemoryProvenance(
            agent_profile="qa",
            runtime_id="adk_native",
            task_id=task_id,
        ),
        evidence_refs=[
            EvidenceRef(
                evidence_id=f"ev-{ULID()}",
                uri="s3://control-plane-artifacts/tasks/t1/pytest.log",
                sha256="b" * 64,
                summary="pytest log",
            )
        ],
        validity=RepositoryValidity(repository="demo-calc", commit="abc1234"),
        status=MemoryStatus.ACTIVE,
    )

    idem_key = f"memory.upsert:{task_id}"
    next_state = state.model_copy(deep=True)
    next_state.identity.version = 2
    next_state.execution.current_state = WorkflowState.PLANNED
    outbox = build_outbox_record(
        topic="memory.entry.upserted",
        aggregate_type="Lesson",
        aggregate_id=lesson_urn,
        idempotency_key=idem_key,
        payload={"entry": entry.model_dump(mode="json")},
    )
    pg_store.commit_state_transition(
        writer_id="supervisor",
        expected_version=1,
        new_state=next_state,
        outbox_records=[outbox],
    )

    provider = Neo4jMemoryProvider(clean_neo4j)
    worker = KnowledgeIngestionWorker(pg_store, provider)
    res1 = worker.process_pending_batch()
    assert res1["applied"] == 1

    # Replay the exact same idempotency_key directly — must be deduped with 0 duplicates
    replayed = provider.apply_outbox_event_idempotent(
        idempotency_key=idem_key,
        topic="memory.entry.upserted",
        payload={"entry": entry.model_dump(mode="json")},
    )
    assert replayed is False

    with clean_neo4j.session() as session:
        lesson_count = session.run("MATCH (n:Lesson {id: $id}) RETURN count(n) AS c", id=lesson_urn).single()["c"]
        ev_count = session.run(
            "MATCH (n:Lesson {id: $id})-[:SUPPORTED_BY]->(e:Evidence) RETURN count(e) AS c",
            id=lesson_urn,
        ).single()["c"]
    assert lesson_count == 1
    assert ev_count == 1


def test_v4_binding_gate_m6_m7_and_m10_conflicts(clean_neo4j, tmp_path: Path) -> None:
    repo_dir = tmp_path / "demo-calc"
    commit = _init_synthetic_repo(repo_dir)
    provider = Neo4jMemoryProvider(clean_neo4j)
    TopologySyncWorker(provider).sync_repository(repo_dir, repo_name="demo-calc")
    manager = MemoryManager(provider)

    # M6: Unvalidated / evidence-free candidate cannot be returned by deny_unvalidated_lessons=True
    ev = EvidenceRef(
        evidence_id=f"ev-{ULID()}",
        uri="s3://control-plane-artifacts/tasks/t1/qa.log",
        sha256="c" * 64,
        summary="QA test report",
    )
    unvalidated = MemoryCandidate(
        candidate_id="cand-unval",
        statement="Speculative caching idea without QA confirmation",
        summary="Speculative caching",
        type=MemoryType.LESSON,
        producer_profile="developer",
        runtime_id="adk_native",
        task_id="t-1",
        evidence_refs=[ev],
        repository_validity=RepositoryValidity(repository="demo-calc", commit=commit),
        confidence=0.4,
    )
    manager.submit_candidate(unvalidated, task_id="t-1", qa_confirmed=False)

    # M7: QA-confirmed candidate IS promoted and searchable
    validated = MemoryCandidate(
        candidate_id="cand-val",
        statement="Keep math_ops.add pure and covered by unit tests",
        summary="Keep add pure",
        type=MemoryType.LESSON,
        producer_profile="qa",
        runtime_id="adk_native",
        task_id="t-1",
        evidence_refs=[ev],
        repository_validity=RepositoryValidity(repository="demo-calc", commit=commit),
        confidence=0.9,
    )
    val_res = manager.submit_candidate(validated, task_id="t-1", qa_confirmed=True, activate=True)
    assert val_res.status == MemoryStatus.ACTIVE

    hits = manager.search(MemoryQuery(query_text="math_ops add pure caching", deny_unvalidated_lessons=True))
    hit_ids = {h.entry.memory_id for h in hits}
    assert val_res.memory_id in hit_ids
    assert all(h.entry.status in {MemoryStatus.VALIDATED, MemoryStatus.PROMOTED, MemoryStatus.ACTIVE} for h in hits)

    # V4: Install-Time Binding Gate blocks Rule with unresolved Neo4j entity slot
    missing_urn = build_urn(
        org="default-org",
        domain="software-engineering",
        team="core-platform",
        entity_type="interface",
        natural_key="nonexistent-interface",
    )
    rule_cand = MemoryCandidate(
        candidate_id="rule-unbound",
        statement="Verify target interface before deployment",
        summary="Verify interface rule",
        type=MemoryType.RULE,
        producer_profile="qa",
        runtime_id="adk_native",
        task_id="t-1",
        evidence_refs=[ev],
        repository_validity=RepositoryValidity(repository="demo-calc", commit=commit),
        confidence=0.95,
        abstract_contract=AbstractContract(
            statement="Verify interface",
            required_bindings=[
                RequiredBindingSlot(
                    slot_name="target_interface",
                    kind=BindingSlotKind.NEO4J_ENTITY,
                    expected_label=NodeLabel.INTERFACE,
                )
            ],
        ),
        local_binding_manifest=LocalBindingManifest(
            manifest_id="bind-1",
            bindings={
                "target_interface": ConcreteBinding(
                    slot_name="target_interface",
                    kind=BindingSlotKind.NEO4J_ENTITY,
                    target_urn=missing_urn,
                )
            },
        ),
    )
    with pytest.raises(BindingValidationError):
        manager.submit_candidate(
            rule_cand,
            task_id="t-1",
            qa_confirmed=True,
            available_capabilities={Capability.UNIT_TEST},
            activate=True,
        )

    # Ensure the blocked rule is NOT returned when searching
    rule_hits = manager.search(MemoryQuery(query_text="Verify target interface deployment", deny_unvalidated_lessons=True))
    assert all("Verify target interface" not in h.entry.statement for h in rule_hits)

    # M10: Conflicting memory entries retained explicitly with CONTRADICTED_BY
    conflicting = MemoryCandidate(
        candidate_id="cand-conflict",
        statement="Allow stateful caching inside math_ops.add",
        summary="Conflict add rule",
        type=MemoryType.LESSON,
        producer_profile="qa",
        runtime_id="adk_native",
        task_id="t-2",
        evidence_refs=[ev],
        repository_validity=RepositoryValidity(repository="demo-calc", commit=commit),
        confidence=0.85,
        conflicts_with=[val_res.memory_id],
    )
    conf_res = manager.submit_candidate(conflicting, task_id="t-2", qa_confirmed=True, activate=True)
    with clean_neo4j.session() as session:
        edge_count = session.run(
            "MATCH (a:Lesson {id: $a})-[:CONTRADICTED_BY]->(b:Lesson {id: $b}) RETURN count(*) AS c",
            a=conf_res.memory_id,
            b=val_res.memory_id,
        ).single()["c"]
    assert edge_count == 1
    old_loaded = provider.get_by_id(val_res.memory_id)
    assert old_loaded is not None
    assert old_loaded.conflict_status == ConflictStatus.CONTRADICTORY
