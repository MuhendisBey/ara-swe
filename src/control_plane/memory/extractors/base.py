"""Pluggable TopologyExtractor port and registry (ADR-013, ADR-019)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field


class ExtractedTopology(BaseModel):
    model_config = ConfigDict(extra="forbid")

    nodes: dict[str, dict[str, Any]] = Field(default_factory=dict)
    edges: list[dict[str, Any]] = Field(default_factory=list)
    components: list[str] = Field(default_factory=list)


class TopologyExtractor(Protocol):
    @property
    def extractor_id(self) -> str: ...

    def detect(self, repo_root: Path) -> bool: ...

    def extract(
        self,
        repo_root: Path,
        *,
        repo_urn: str,
        repo_name: str,
        org: str,
        domain: str,
        team: str,
    ) -> ExtractedTopology: ...


class TopologyExtractorRegistry:
    """Registry that runs all matching language extractors on a repository."""

    def __init__(self, extractors: list[TopologyExtractor] | None = None) -> None:
        self._extractors: list[TopologyExtractor] = list(extractors or [])

    def register(self, extractor: TopologyExtractor) -> None:
        self._extractors = [
            ex for ex in self._extractors if ex.extractor_id != extractor.extractor_id
        ]
        self._extractors.append(extractor)

    def extract_all(
        self,
        repo_root: Path,
        *,
        repo_urn: str,
        repo_name: str,
        org: str,
        domain: str,
        team: str,
    ) -> ExtractedTopology:
        merged_nodes: dict[str, dict[str, Any]] = {}
        merged_edges: list[dict[str, Any]] = []
        merged_components: set[str] = set()

        for extractor in self._extractors:
            if not extractor.detect(repo_root):
                continue
            part = extractor.extract(
                repo_root,
                repo_urn=repo_urn,
                repo_name=repo_name,
                org=org,
                domain=domain,
                team=team,
            )
            merged_nodes.update(part.nodes)
            merged_edges.extend(part.edges)
            merged_components.update(part.components)

        return ExtractedTopology(
            nodes=merged_nodes,
            edges=merged_edges,
            components=sorted(merged_components),
        )
