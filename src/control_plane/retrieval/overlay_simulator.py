"""Ephemeral Graph Overlay / 'What-If' Simulation (ADR-016 / D34)."""

from __future__ import annotations

from collections import deque
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.ontology import NodeLabel, RelationshipType

ALLOWED_OVERLAY_NODES = frozenset(
    {
        NodeLabel.COMPONENT.value,
        NodeLabel.MODULE.value,
        NodeLabel.INTERFACE.value,
        NodeLabel.TEST.value,
        NodeLabel.LESSON.value,
        NodeLabel.RULE.value,
        NodeLabel.INCIDENT.value,
        NodeLabel.PROCEDURE.value,
    }
)

ALLOWED_OVERLAY_EDGES = frozenset(
    {
        RelationshipType.DEPENDS_ON.value,
        RelationshipType.CALLS.value,
        RelationshipType.TESTED_BY.value,
        RelationshipType.APPLIES_TO.value,
        RelationshipType.CAUSED.value,
        RelationshipType.REQUIRES.value,
        RelationshipType.ENFORCED_BY.value,
        RelationshipType.CONTAINS.value,
        RelationshipType.EXPOSES.value,
    }
)


class ScenarioDelta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    changed_files: list[str] = Field(default_factory=list)
    modified_symbols: list[str] = Field(default_factory=list)
    added_edges: list[tuple[str, RelationshipType, str]] = Field(default_factory=list)


class GraphNodeSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    urn: str
    label: str
    name: str
    file_path: str | None = None
    symbol_name: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)


class GraphEdgeSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_urn: str
    rel_type: str
    to_urn: str


class SubgraphSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    nodes: dict[str, GraphNodeSnapshot] = Field(default_factory=dict)
    edges: list[GraphEdgeSnapshot] = Field(default_factory=list)


class SimulatedImpactItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    urn: str
    label: str
    name: str
    impact_tag: str = "SIMULATED_IMPACT"
    hop_distance: int
    via_path: list[str] = Field(default_factory=list)


class EphemeralOverlaySimulator:
    """In-memory bounded traversal projecting ScenarioDelta without mutating Neo4j (ADR-016)."""

    def __init__(
        self,
        *,
        max_depth: int = 3,
        max_nodes: int = 50,
        max_paths: int = 100,
    ) -> None:
        self.max_depth = min(max_depth, 3)
        self.max_nodes = min(max_nodes, 50)
        self.max_paths = min(max_paths, 100)

    def simulate(
        self,
        subgraph: SubgraphSnapshot,
        delta: ScenarioDelta,
    ) -> list[SimulatedImpactItem]:
        # Build undirected/bidirectional impact adjacency from Neo4j topology + candidate delta edges
        adjacency: dict[str, list[tuple[str, str]]] = {}
        for edge in subgraph.edges:
            if edge.rel_type not in ALLOWED_OVERLAY_EDGES:
                continue
            adjacency.setdefault(edge.from_urn, []).append((edge.to_urn, edge.rel_type))
            adjacency.setdefault(edge.to_urn, []).append((edge.from_urn, edge.rel_type))

        for src, rel, dst in delta.added_edges:
            if rel.value in ALLOWED_OVERLAY_EDGES:
                adjacency.setdefault(src, []).append((dst, rel.value))
                adjacency.setdefault(dst, []).append((src, rel.value))

        # Seed BFS with nodes matching changed_files or modified_symbols
        changed_set = set(delta.changed_files)
        symbol_set = set(delta.modified_symbols)
        seeds: list[str] = []
        for urn, node in subgraph.nodes.items():
            if (node.file_path and node.file_path in changed_set) or (
                node.name in symbol_set or (node.symbol_name and node.symbol_name in symbol_set)
            ):
                seeds.append(urn)

        visited: dict[str, tuple[int, list[str]]] = {}
        queue: deque[tuple[str, int, list[str]]] = deque()
        for seed in seeds:
            visited[seed] = (0, [seed])
            queue.append((seed, 0, [seed]))

        impacts: list[SimulatedImpactItem] = []
        paths_explored = 0

        while queue and len(visited) <= self.max_nodes and paths_explored < self.max_paths:
            current, depth, path = queue.popleft()
            if depth >= self.max_depth:
                continue
            for neighbor, rel_type in adjacency.get(current, []):
                paths_explored += 1
                if paths_explored > self.max_paths:
                    break
                if neighbor in visited:
                    continue
                node = subgraph.nodes.get(neighbor)
                if node is None or node.label not in ALLOWED_OVERLAY_NODES:
                    continue
                new_depth = depth + 1
                new_path = [*path, f"-{rel_type}->", neighbor]
                visited[neighbor] = (new_depth, new_path)
                queue.append((neighbor, new_depth, new_path))
                impacts.append(
                    SimulatedImpactItem(
                        urn=node.urn,
                        label=node.label,
                        name=node.name,
                        impact_tag="SIMULATED_IMPACT",
                        hop_distance=new_depth,
                        via_path=new_path,
                    )
                )
                if len(visited) >= self.max_nodes:
                    break

        return impacts
