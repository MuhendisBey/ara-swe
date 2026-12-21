"""Template-based Hybrid GraphRAG Retrieval API (ADR-011, ADR-012, ADR-016)."""

from __future__ import annotations

from typing import Any

from neo4j import Driver
from pydantic import BaseModel, ConfigDict, Field

from control_plane.memory.contracts import (
    MemoryHit,
    MemoryQuery,
    MemoryStatus,
    MemoryType,
    ProviderHealth,
)
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider, _scope_authority_label
from control_plane.memory.validity import evaluate_entry_validity
from control_plane.retrieval.cypher_templates import CYPHER_TEMPLATES, QueryTemplateId
from control_plane.retrieval.entity_resolution import EntityResolver, ResolvedEntity
from control_plane.retrieval.overlay_simulator import (
    ALLOWED_OVERLAY_EDGES,
    ALLOWED_OVERLAY_NODES,
    EphemeralOverlaySimulator,
    GraphEdgeSnapshot,
    GraphNodeSnapshot,
    ScenarioDelta,
    SimulatedImpactItem,
    SubgraphSnapshot,
)
from control_plane.retrieval.reranker import rerank_hits


class RetrievalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: MemoryQuery
    file_paths: list[str] = Field(default_factory=list)
    symbols: list[str] = Field(default_factory=list)
    scenario_delta: ScenarioDelta | None = None
    max_depth: int = Field(ge=1, le=3, default=3)
    max_nodes: int = Field(ge=1, le=50, default=50)
    max_paths: int = Field(ge=1, le=100, default=100)


class DirectionalNeighbor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    urn: str
    label: str
    name: str
    file_path: str | None = None
    hop_distance: int = 1
    rel_types: list[str] = Field(default_factory=list)


class AffectedTestItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    urn: str
    name: str
    file_path: str | None = None
    hop_distance: int = 1


class RetrievalResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hits: list[MemoryHit] = Field(default_factory=list)
    resolved_entities: list[ResolvedEntity] = Field(default_factory=list)
    simulated_impacts: list[SimulatedImpactItem] = Field(default_factory=list)


class RetrievalAPI:
    """Server-side template-based Neo4j retrieval + Ephemeral Graph Overlay (never exposes raw Cypher)."""

    def __init__(self, driver: Driver, provider: Neo4jMemoryProvider) -> None:
        self._driver = driver
        self._provider = provider
        self._resolver = EntityResolver(driver)

    def health(self) -> ProviderHealth:
        return self._provider.health()

    def find_dependents(
        self,
        *,
        seed_urns: list[str],
        org: str = "default-org",
        repository: str | None = None,
        limit: int = 20,
    ) -> list[DirectionalNeighbor]:
        if not seed_urns:
            return []
        bounded_limit = max(1, min(50, int(limit)))
        with self._driver.session() as session:
            rows = session.run(
                CYPHER_TEMPLATES[QueryTemplateId.DIRECTIONAL_DEPENDENTS],
                seed_urns=seed_urns,
                org=org,
                repository=repository,
                limit=bounded_limit,
            ).data()
        return [
            DirectionalNeighbor(
                urn=row["urn"],
                label=row.get("label") or "Module",
                name=row.get("name") or row["urn"],
                file_path=row.get("file_path"),
                hop_distance=int(row.get("hop_distance") or 1),
                rel_types=list(row.get("rel_types") or []),
            )
            for row in rows
        ]

    def find_dependencies(
        self,
        *,
        seed_urns: list[str],
        org: str = "default-org",
        repository: str | None = None,
        limit: int = 20,
    ) -> list[DirectionalNeighbor]:
        if not seed_urns:
            return []
        bounded_limit = max(1, min(50, int(limit)))
        with self._driver.session() as session:
            rows = session.run(
                CYPHER_TEMPLATES[QueryTemplateId.DIRECTIONAL_DEPENDENCIES],
                seed_urns=seed_urns,
                org=org,
                repository=repository,
                limit=bounded_limit,
            ).data()
        return [
            DirectionalNeighbor(
                urn=row["urn"],
                label=row.get("label") or "Module",
                name=row.get("name") or row["urn"],
                file_path=row.get("file_path"),
                hop_distance=int(row.get("hop_distance") or 1),
                rel_types=list(row.get("rel_types") or []),
            )
            for row in rows
        ]

    def find_affected_tests(
        self,
        *,
        seed_urns: list[str],
        org: str = "default-org",
        repository: str | None = None,
        limit: int = 20,
    ) -> list[AffectedTestItem]:
        if not seed_urns:
            return []
        bounded_limit = max(1, min(50, int(limit)))
        with self._driver.session() as session:
            rows = session.run(
                CYPHER_TEMPLATES[QueryTemplateId.AFFECTED_TESTS],
                seed_urns=seed_urns,
                org=org,
                repository=repository,
                limit=bounded_limit,
            ).data()
        return [
            AffectedTestItem(
                urn=row["urn"],
                name=row.get("name") or row["urn"],
                file_path=row.get("file_path"),
                hop_distance=int(row.get("hop_distance") or 1),
            )
            for row in rows
        ]

    def retrieve(self, request: RetrievalRequest) -> RetrievalResponse:
        query = request.query
        allowed_statuses = (
            [MemoryStatus.VALIDATED.value, MemoryStatus.PROMOTED.value, MemoryStatus.ACTIVE.value]
            if query.deny_unvalidated_lessons
            else [
                MemoryStatus.CANDIDATE.value,
                MemoryStatus.CORROBORATED.value,
                MemoryStatus.VALIDATED.value,
                MemoryStatus.PROMOTED.value,
                MemoryStatus.ACTIVE.value,
                MemoryStatus.STALE.value,
            ]
        )
        allowed_scopes = [s.value for s in query.allowed_scopes]

        # 1. Entity resolution
        delta_files = request.scenario_delta.changed_files if request.scenario_delta else []
        delta_symbols = request.scenario_delta.modified_symbols if request.scenario_delta else []
        all_files = sorted(set(request.file_paths) | set(delta_files))
        all_symbols = sorted(set(request.symbols) | set(delta_symbols))

        resolved_entities = self._resolver.resolve(
            org=query.org,
            repository=query.repository,
            file_paths=all_files,
            symbols=all_symbols,
            query_text=query.query_text,
        )
        seed_urns = [e.urn for e in resolved_entities]

        # 2. Vector + fulltext + active rules/procedures via closed parameterized templates
        embedding = self._provider.embedder.embed(query.query_text)
        ft_query = self._provider.format_fulltext_query(query.query_text)
        hits_by_id: dict[str, MemoryHit] = {}
        semantic_scores: dict[str, float] = {}

        with self._driver.session() as session:
            vec_rows = session.run(
                CYPHER_TEMPLATES[QueryTemplateId.VECTOR_LESSON_SEARCH],
                k=max(query.limit * 2, 10),
                embedding=embedding,
                org=query.org,
                allowed_scopes=allowed_scopes,
                allowed_statuses=allowed_statuses,
                repository=query.repository,
            ).data()
            ft_rows: list[dict[str, Any]] = []
            if ft_query:
                ft_rows = session.run(
                    CYPHER_TEMPLATES[QueryTemplateId.FULLTEXT_KNOWLEDGE_SEARCH],
                    ft_query=ft_query,
                    org=query.org,
                    allowed_scopes=allowed_scopes,
                    allowed_statuses=allowed_statuses,
                    repository=query.repository,
                    limit=max(query.limit * 2, 10),
                ).data()
            rule_rows = session.run(
                CYPHER_TEMPLATES[QueryTemplateId.ACTIVE_RULES_AND_PROCEDURES],
                org=query.org,
                allowed_scopes=allowed_scopes,
                allowed_statuses=allowed_statuses,
                repository=query.repository,
                limit=query.limit,
            ).data()

            for row in vec_rows:
                entry = self._provider.record_to_entry(row["n"], row["evidences"], row["targets"])
                semantic_scores[entry.memory_id] = float(row["score"])
                self._merge_hit(hits_by_id, entry, float(row["score"]), query)

            for row in ft_rows + rule_rows:
                entry = self._provider.record_to_entry(row["n"], row["evidences"], row["targets"])
                self._merge_hit(hits_by_id, entry, float(row["score"]), query)

            # Pull field Lessons / Incidents linked via APPLIES_TO to retrieved Procedures (ADR-020)
            proc_urns = [
                urn
                for urn, hit in hits_by_id.items()
                if hit.entry.type == MemoryType.PROCEDURE
            ]
            linked_proc_exp_urns: set[str] = set()
            if proc_urns:
                linked_rows = session.run(
                    CYPHER_TEMPLATES[QueryTemplateId.LINKED_EXPERIENCE_FOR_PROCEDURES],
                    procedure_urns=proc_urns,
                    org=query.org,
                    allowed_scopes=allowed_scopes,
                    allowed_statuses=allowed_statuses,
                    repository=query.repository,
                    limit=max(query.limit * 2, 10),
                ).data()
                for row in linked_rows:
                    entry = self._provider.record_to_entry(row["n"], row["evidences"], row["targets"])
                    self._merge_hit(hits_by_id, entry, float(row["score"]), query)
                    linked_proc_exp_urns.add(entry.memory_id)

            # 3. Bounded traversal + Ephemeral What-If Overlay (ADR-016)
            simulated_impacts: list[SimulatedImpactItem] = []
            if seed_urns:
                subgraph = self._fetch_bounded_subgraph(
                    session,
                    seed_urns=seed_urns,
                    org=query.org,
                    repository=query.repository,
                    resolved_entities=resolved_entities,
                    max_nodes=request.max_nodes,
                    max_paths=request.max_paths,
                )
                if request.scenario_delta is not None:
                    simulator = EphemeralOverlaySimulator(
                        max_depth=request.max_depth,
                        max_nodes=request.max_nodes,
                        max_paths=request.max_paths,
                    )
                    simulated_impacts = simulator.simulate(subgraph, request.scenario_delta)

        # Boost graph proximity for knowledge nodes directly linked to impacted topology or retrieved procedures
        impacted_urns = {item.urn for item in simulated_impacts} | set(seed_urns)
        graph_prox: dict[str, float] = {}
        for urn, hit in hits_by_id.items():
            if urn in linked_proc_exp_urns or set(hit.entry.applies_to_urns) & impacted_urns or urn in impacted_urns:
                graph_prox[urn] = 1.0
                if urn in impacted_urns:
                    hits_by_id[urn] = hit.model_copy(update={"impact_tag": "SIMULATED_IMPACT"})

        reranked = rerank_hits(
            list(hits_by_id.values()),
            query_text=query.query_text,
            allowed_scopes=query.allowed_scopes,
            semantic_scores=semantic_scores,
            graph_proximity_scores=graph_prox,
        )

        return RetrievalResponse(
            hits=reranked[: query.limit],
            resolved_entities=resolved_entities,
            simulated_impacts=simulated_impacts,
        )

    @staticmethod
    def _merge_hit(
        hits_by_id: dict[str, MemoryHit],
        entry: Any,
        raw_score: float,
        query: MemoryQuery,
    ) -> None:
        validity = evaluate_entry_validity(
            entry,
            current_repo=query.repository,
            current_commit=query.current_commit,
            changed_files=query.changed_files,
        )
        hit = MemoryHit(
            entry=entry,
            score=raw_score,
            authority_level=_scope_authority_label(entry.scope_type),
            source_scope=entry.scope_type,
            publisher_id=entry.provenance.publisher_id,
            provenance_refs=[ev.uri for ev in entry.evidence_refs],
            is_stale=validity.is_stale,
            staleness_reason=validity.reason,
        )
        existing = hits_by_id.get(entry.memory_id)
        if existing is None or hit.score > existing.score:
            hits_by_id[entry.memory_id] = hit

    @staticmethod
    def _fetch_bounded_subgraph(
        session: Any,
        *,
        seed_urns: list[str],
        org: str,
        repository: str | None,
        resolved_entities: list[ResolvedEntity],
        max_nodes: int,
        max_paths: int,
    ) -> SubgraphSnapshot:
        nodes: dict[str, GraphNodeSnapshot] = {
            e.urn: GraphNodeSnapshot(
                urn=e.urn,
                label=e.label,
                name=e.name,
                file_path=e.file_path,
                symbol_name=e.symbol_name,
                properties=e.properties,
            )
            for e in resolved_entities
        }
        edges: list[GraphEdgeSnapshot] = []
        seen_edges: set[tuple[str, str, str]] = set()

        rows = session.run(
            CYPHER_TEMPLATES[QueryTemplateId.BOUNDED_SUBGRAPH_FETCH],
            seed_urns=seed_urns,
            org=org,
            repository=repository,
            allowed_edges=sorted(ALLOWED_OVERLAY_EDGES),
            allowed_nodes=sorted(ALLOWED_OVERLAY_NODES),
            max_paths=max_paths,
            max_nodes=max_nodes,
        ).data()

        for row in rows:
            nid = row["node_id"]
            if nid and nid not in nodes:
                props = dict(row["node_props"])
                props.pop("embedding", None)
                lbl = row["node_labels"][0] if row["node_labels"] else "Component"
                nodes[nid] = GraphNodeSnapshot(
                    urn=nid,
                    label=lbl,
                    name=props.get("name", nid),
                    file_path=props.get("file_path"),
                    symbol_name=props.get("symbol_name"),
                    properties=props,
                )
            for rel in row["rels"]:
                key = (rel["from_id"], rel["rel_type"], rel["to_id"])
                if key not in seen_edges:
                    seen_edges.add(key)
                    edges.append(
                        GraphEdgeSnapshot(
                            from_urn=rel["from_id"],
                            rel_type=rel["rel_type"],
                            to_urn=rel["to_id"],
                        )
                    )
        return SubgraphSnapshot(nodes=nodes, edges=edges)
