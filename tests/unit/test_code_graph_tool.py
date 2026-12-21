"""Unit tests for IMP-GRA-02: directional Cypher templates, CodeGraphToolProvider, policy ceiling & ADK binding."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

from control_plane.agents.planner import ReadOnlyRepoWorkspace
from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.domain.urns import ScopeLevel
from control_plane.memory.contracts import (
    MemoryEntry,
    MemoryHit,
    MemoryProvenance,
    MemoryStatus,
    MemoryType,
    ProviderHealth,
    RepositoryValidity,
)
from control_plane.retrieval.cypher_templates import CYPHER_TEMPLATES, QueryTemplateId
from control_plane.retrieval.entity_resolution import ResolvedEntity
from control_plane.retrieval.overlay_simulator import (
    ALLOWED_OVERLAY_EDGES,
    EphemeralOverlaySimulator,
    GraphEdgeSnapshot,
    GraphNodeSnapshot,
    ScenarioDelta,
    SimulatedImpactItem,
    SubgraphSnapshot,
)
from control_plane.retrieval.retrieval_api import (
    AffectedTestItem,
    DirectionalNeighbor,
    RetrievalRequest,
    RetrievalResponse,
)
from control_plane.runtimes.adk_native import ADKNativeRuntime
from control_plane.tools.contracts import ToolExecutionContext
from control_plane.tools.policy import ToolPolicyEngine
from control_plane.tools.providers.code_graph import CodeGraphToolProvider
from control_plane.tools.registry import ToolRegistry


def _make_hit(
    memory_id: str,
    mem_type: MemoryType,
    summary: str,
    *,
    status: MemoryStatus = MemoryStatus.ACTIVE,
) -> MemoryHit:
    entry = MemoryEntry(
        memory_id=memory_id,
        scope_type=ScopeLevel.L1_TEAM,
        scope_id="team-core",
        type=mem_type,
        name=summary[:40],
        statement=summary,
        summary=summary,
        provenance=MemoryProvenance(
            agent_profile="reviewer",
            runtime_id="adk_native",
            task_id="task-1",
        ),
        validity=RepositoryValidity(
            repository="demo-repo",
            branch="main",
            commit="abc123",
        ),
        confidence=0.9,
        status=status,
    )
    return MemoryHit(
        entry=entry,
        score=0.95,
        authority_level="TEAM_LOCAL",
        source_scope=ScopeLevel.L1_TEAM,
        publisher_id="local-team-node",
        provenance_refs=["s3://artifacts/ev1.json"],
        is_stale=False,
    )


class _StubRetrievalAPI:
    def __init__(
        self,
        *,
        healthy: bool = True,
        raise_on_call: Exception | None = None,
        entities: list[ResolvedEntity] | None = None,
        dependencies: list[DirectionalNeighbor] | None = None,
        dependents: list[DirectionalNeighbor] | None = None,
        affected_tests: list[AffectedTestItem] | None = None,
        impacts: list[SimulatedImpactItem] | None = None,
        hits: list[MemoryHit] | None = None,
    ) -> None:
        self.healthy = healthy
        self.raise_on_call = raise_on_call
        self.entities = entities or []
        self.dependencies = dependencies or []
        self.dependents = dependents or []
        self.affected_tests = affected_tests or []
        self.impacts = impacts or []
        self.hits = hits or []
        self.requests: list[RetrievalRequest] = []

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider_id="neo4j_graph",
            healthy=self.healthy,
            message="ok" if self.healthy else "down",
        )

    def retrieve(self, request: RetrievalRequest) -> RetrievalResponse:
        if self.raise_on_call is not None:
            raise self.raise_on_call
        self.requests.append(request)
        filtered_hits = [
            h
            for h in self.hits
            if (
                not request.query.deny_unvalidated_lessons
                or h.entry.status
                in {MemoryStatus.VALIDATED, MemoryStatus.PROMOTED, MemoryStatus.ACTIVE}
            )
        ]
        return RetrievalResponse(
            hits=filtered_hits,
            resolved_entities=self.entities,
            simulated_impacts=self.impacts,
        )

    def find_dependencies(
        self,
        *,
        seed_urns: list[str],
        org: str = "default-org",
        repository: str | None = None,
        limit: int = 20,
    ) -> list[DirectionalNeighbor]:
        if self.raise_on_call is not None:
            raise self.raise_on_call
        return self.dependencies[:limit]

    def find_dependents(
        self,
        *,
        seed_urns: list[str],
        org: str = "default-org",
        repository: str | None = None,
        limit: int = 20,
    ) -> list[DirectionalNeighbor]:
        if self.raise_on_call is not None:
            raise self.raise_on_call
        return self.dependents[:limit]

    def find_affected_tests(
        self,
        *,
        seed_urns: list[str],
        org: str = "default-org",
        repository: str | None = None,
        limit: int = 20,
    ) -> list[AffectedTestItem]:
        if self.raise_on_call is not None:
            raise self.raise_on_call
        return self.affected_tests[:limit]


def _make_ctx(profile: AgentProfileName = AgentProfileName.DEVELOPER) -> ToolExecutionContext:
    return ToolExecutionContext(
        task_id="task-test-1",
        correlation_id="corr-1",
        actor_profile=profile,
    )


def test_cypher_templates_are_parameterized_and_calls_allowed_in_overlay() -> None:
    for tid in (
        QueryTemplateId.DIRECTIONAL_DEPENDENTS,
        QueryTemplateId.DIRECTIONAL_DEPENDENCIES,
        QueryTemplateId.AFFECTED_TESTS,
    ):
        cypher = CYPHER_TEMPLATES[tid]
        assert "$seed_urns" in cypher
        assert "$org" in cypher
        assert "$repository" in cypher
        assert "$limit" in cypher
        assert "DEPENDS_ON|CALLS" in cypher

    assert "[:EXPOSES]->(seed)" in CYPHER_TEMPLATES[QueryTemplateId.DIRECTIONAL_DEPENDENTS]
    assert "[:TESTED_BY]->(t:Test)" in CYPHER_TEMPLATES[QueryTemplateId.AFFECTED_TESTS]
    assert "[:CONTAINS]->(child:Module)" in CYPHER_TEMPLATES[QueryTemplateId.AFFECTED_TESTS]
    assert "CALLS" in ALLOWED_OVERLAY_EDGES


def test_overlay_simulator_traverses_calls_edge() -> None:
    subgraph = SubgraphSnapshot(
        nodes={
            "urn:m1": GraphNodeSnapshot(urn="urn:m1", label="Module", name="core", file_path="src/core.py"),
            "urn:m2": GraphNodeSnapshot(urn="urn:m2", label="Module", name="api", file_path="src/api.py"),
        },
        edges=[GraphEdgeSnapshot(from_urn="urn:m2", rel_type="CALLS", to_urn="urn:m1")],
    )
    sim = EphemeralOverlaySimulator()
    impacts = sim.simulate(subgraph, ScenarioDelta(changed_files=["src/core.py"]))
    assert [i.urn for i in impacts] == ["urn:m2"]
    assert impacts[0].impact_tag == "SIMULATED_IMPACT"
    assert "-CALLS->" in impacts[0].via_path


def test_graph_explore_returns_compact_live_disk_snippets_and_filters_candidates(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    target = src_dir / "service.py"
    target.write_text("def handle():\n    return 'v1'\n", encoding="utf-8")

    # Modify file on disk AFTER "graph sync" without updating stub graph metadata
    target.write_text("def handle():\n    return 'LIVE_V2_EDIT'\n", encoding="utf-8")

    ent_urn = "urn:kfabric:test-org:sw:team:module:service"
    active_rule = _make_hit(
        "urn:kfabric:test-org:sw:team:rule:r1",
        MemoryType.RULE,
        "Always validate input before returning",
        status=MemoryStatus.ACTIVE,
    )
    candidate_lesson = _make_hit(
        "urn:kfabric:test-org:sw:team:lesson:c1",
        MemoryType.LESSON,
        "UNVALIDATED CANDIDATE MUST NOT LEAK",
        status=MemoryStatus.CANDIDATE,
    )
    stub = _StubRetrievalAPI(
        entities=[
            ResolvedEntity(
                urn=ent_urn,
                label="Module",
                name="service",
                file_path="src/service.py",
                properties={"embedding": [0.1] * 64, "huge_blob": "x" * 5000},
            )
        ],
        dependencies=[
            DirectionalNeighbor(
                urn="urn:kfabric:test-org:sw:team:module:db",
                label="Module",
                name="db",
                file_path="src/db.py",
                hop_distance=1,
                rel_types=["CALLS"],
            )
        ],
        dependents=[
            DirectionalNeighbor(
                urn="urn:kfabric:test-org:sw:team:module:handler",
                label="Module",
                name="handler",
                file_path="src/handler.py",
                hop_distance=1,
                rel_types=["DEPENDS_ON"],
            )
        ],
        affected_tests=[
            AffectedTestItem(
                urn="urn:kfabric:test-org:sw:team:test:t_service",
                name="test_service",
                file_path="tests/test_service.py",
                hop_distance=1,
            )
        ],
        hits=[active_rule, candidate_lesson],
    )
    ws = ReadOnlyRepoWorkspace(tmp_path)
    provider = CodeGraphToolProvider(stub, ws, org="test-org", repository="demo-repo")
    res = provider.execute(
        "graph_explore",
        {"query": "handle", "files": ["src/service.py"], "include_snippets": True},
        _make_ctx(),
    )

    assert res.status == "ok"
    assert res.target_entity_ids == [ent_urn]
    assert stub.requests[0].query.deny_unvalidated_lessons is True

    raw_bytes = len(json.dumps(res.structured, sort_keys=True).encode("utf-8"))
    assert raw_bytes <= 3500
    assert "embedding" not in json.dumps(res.structured)
    assert "LIVE_V2_EDIT" in res.structured["snippets"][0]["content"]
    assert res.structured["dependents"][0]["name"] == "handler"
    assert res.structured["dependencies"][0]["name"] == "db"
    assert res.structured["affected_tests"][0]["file_path"] == "tests/test_service.py"
    assert len(res.structured["knowledge"]) == 1
    assert "CANDIDATE" not in json.dumps(res.structured["knowledge"])


def test_graph_explore_byte_budget_handles_multibyte_unicode_and_missing_files(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    big_file = tmp_path / "src" / "unicode_big.py"
    big_file.write_text("\n".join(f"# türkçe açıklama satırı {i} " + ("şğıöüç" * 20) for i in range(120)), encoding="utf-8")

    stub = _StubRetrievalAPI(
        entities=[
            ResolvedEntity(
                urn=f"urn:kfabric:test-org:sw:team:module:m{i}",
                label="Module",
                name=f"mod_{i}",
                file_path="src/unicode_big.py" if i == 0 else f"src/missing_{i}.py",
            )
            for i in range(8)
        ],
        hits=[
            _make_hit(
                f"urn:kfabric:test-org:sw:team:rule:r{i}",
                MemoryType.RULE,
                "Uzun Türkçe kural metni " + ("ğüşiöç" * 25),
            )
            for i in range(5)
        ],
    )
    provider = CodeGraphToolProvider(stub, ReadOnlyRepoWorkspace(tmp_path), org="test-org")
    res = provider.execute(
        "graph_explore",
        {"files": ["src/unicode_big.py", "src/does_not_exist.py"], "include_snippets": True},
        _make_ctx(),
    )
    assert res.status == "ok"
    assert len(json.dumps(res.structured, sort_keys=True).encode("utf-8")) <= 3500


def test_graph_explore_and_impact_reject_path_traversal(tmp_path: Path) -> None:
    provider = CodeGraphToolProvider(_StubRetrievalAPI(), ReadOnlyRepoWorkspace(tmp_path))
    for bad in ("../outside.py", "/etc/passwd", ".git/config"):
        r1 = provider.execute("graph_explore", {"files": [bad]}, _make_ctx())
        assert r1.status == "error"
        assert r1.exit_code == 1
        r2 = provider.execute("graph_impact", {"changed_files": [bad]}, _make_ctx())
        assert r2.status == "error"
        assert r2.exit_code == 1


def test_graph_impact_returns_simulated_impact_and_tests(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")

    stub = _StubRetrievalAPI(
        entities=[
            ResolvedEntity(urn="urn:m:a", label="Module", name="a", file_path="src/a.py"),
        ],
        impacts=[
            SimulatedImpactItem(
                urn="urn:m:b",
                label="Module",
                name="b",
                impact_tag="SIMULATED_IMPACT",
                hop_distance=1,
                via_path=["urn:m:a", "-CALLS->", "urn:m:b"],
            ),
            SimulatedImpactItem(
                urn="urn:t:b",
                label="Test",
                name="test_b",
                impact_tag="SIMULATED_IMPACT",
                hop_distance=2,
                via_path=["urn:m:a", "-CALLS->", "urn:m:b", "-TESTED_BY->", "urn:t:b"],
            ),
        ],
        affected_tests=[
            AffectedTestItem(urn="urn:t:a", name="test_a", file_path="tests/test_a.py", hop_distance=1),
        ],
        hits=[_make_hit("urn:r:1", MemoryType.RULE, "Preserve API backward compatibility")],
    )
    provider = CodeGraphToolProvider(stub, ReadOnlyRepoWorkspace(tmp_path), org="test-org", repository="demo-repo")
    res = provider.execute("graph_impact", {"changed_files": ["src/a.py"]}, _make_ctx())
    assert res.status == "ok"
    assert res.structured["simulated_impacts"][0]["impact_tag"] == "SIMULATED_IMPACT"
    test_names = {t["name"] for t in res.structured["affected_tests"]}
    assert {"test_a", "test_b"} == test_names
    assert len(res.structured["related_rules"]) == 1
    assert set(res.target_entity_ids) == {"urn:m:a", "urn:m:b", "urn:t:b"}
    assert stub.requests[0].scenario_delta is not None
    assert stub.requests[0].scenario_delta.changed_files == ["src/a.py"]


def test_code_graph_handles_neo4j_outage_gracefully(tmp_path: Path) -> None:
    stub = _StubRetrievalAPI(healthy=False, raise_on_call=RuntimeError("Neo4j connection refused"))
    provider = CodeGraphToolProvider(stub, ReadOnlyRepoWorkspace(tmp_path))
    assert provider.health().healthy is False
    res = provider.execute("graph_explore", {"query": "foo"}, _make_ctx())
    assert res.status == "error"
    assert res.retryable is True
    assert "Neo4j connection refused" in res.summary


def test_tool_registry_enforces_yaml_ceiling_on_code_graph(tmp_path: Path) -> None:
    ws = ReadOnlyRepoWorkspace(tmp_path)
    provider = CodeGraphToolProvider(_StubRetrievalAPI(), ws)

    # Denied by tool name
    policy_tool = ToolPolicyEngine(
        {"hard_ceiling": {"denied_tools": ["graph_explore"], "denied_capabilities": []}}
    )
    reg_tool = ToolRegistry(policy_tool)
    reg_tool.register_provider(provider)
    resolved_tool = reg_tool.resolve_tools(AgentProfileName.DEVELOPER)
    assert "graph_explore" not in resolved_tool
    assert "graph_impact" in resolved_tool
    denied_res = reg_tool.execute("graph_explore", {"query": "x"}, _make_ctx())
    assert denied_res.status == "denied"

    # Denied by capability (reuses Capability.CODE_READ)
    policy_cap = ToolPolicyEngine(
        {"hard_ceiling": {"denied_tools": [], "denied_capabilities": [Capability.CODE_READ.value]}}
    )
    reg_cap = ToolRegistry(policy_cap)
    reg_cap.register_provider(provider)
    assert reg_cap.resolve_tools(AgentProfileName.DEVELOPER) == {}

    # Not exposed to DEPLOYMENT / PRODUCTION_VERIFIER profiles
    reg_ok = ToolRegistry(ToolPolicyEngine({"hard_ceiling": {"denied_tools": [], "denied_capabilities": []}}))
    reg_ok.register_provider(provider)
    assert reg_ok.resolve_tools(AgentProfileName.DEPLOYMENT) == {}
    assert "graph_explore" in reg_ok.resolve_tools(AgentProfileName.PLANNER)


def test_adk_native_exposes_typed_graph_function_tools(tmp_path: Path) -> None:
    reg = ToolRegistry(ToolPolicyEngine({"hard_ceiling": {"denied_tools": [], "denied_capabilities": []}}))
    reg.register_provider(CodeGraphToolProvider(_StubRetrievalAPI(), ReadOnlyRepoWorkspace(tmp_path)))
    rt = ADKNativeRuntime(reg, llm_mode="deterministic")
    tools = rt._build_adk_tools(AgentProfileName.DEVELOPER, lambda name, args: {"ok": True})
    by_name: dict[str, Any] = {t.func.__name__: t.func for t in tools}
    assert "graph_explore" in by_name
    assert "graph_impact" in by_name

    explore_params = list(inspect.signature(by_name["graph_explore"]).parameters.keys())
    impact_params = list(inspect.signature(by_name["graph_impact"]).parameters.keys())
    assert explore_params == ["query", "files", "symbols", "include_snippets"]
    assert impact_params == ["changed_files", "modified_symbols"]
    assert "payload_json" not in explore_params
    assert "payload_json" not in impact_params
