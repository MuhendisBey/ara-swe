"""Deterministic Automated Topology Sync / Repo Indexer (ADR-013, ADR-019 Anti-FDE)."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.ontology import NodeLabel, RelationshipType
from control_plane.domain.urns import build_urn
from control_plane.memory.extractors import (
    TopologyExtractorRegistry,
    build_default_extractor_registry,
)
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider


class TopologySyncSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_urn: str
    commit_sha: str
    branch: str
    nodes_upserted: int
    edges_upserted: int
    components: list[str] = Field(default_factory=list)
    interfaces: list[str] = Field(default_factory=list)
    tests: list[str] = Field(default_factory=list)


class TopologySyncWorker:
    """Deterministic Git + build manifest + pluggable language AST indexer populating Neo4j topology."""

    def __init__(
        self,
        neo4j_provider: Neo4jMemoryProvider,
        *,
        extractor_registry: TopologyExtractorRegistry | None = None,
    ) -> None:
        self._provider = neo4j_provider
        self._extractors = extractor_registry or build_default_extractor_registry()

    def sync_repository(
        self,
        repo_path: str | Path,
        *,
        org: str = "default-org",
        domain: str = "software-engineering",
        team: str = "core-platform",
        repo_name: str | None = None,
    ) -> TopologySyncSummary:
        root = Path(repo_path).resolve()
        name = repo_name or root.name
        branch = self._git(root, "rev-parse", "--abbrev-ref", "HEAD", default="main")
        commit_sha = self._git(root, "rev-parse", "HEAD", default="uncommitted")

        repo_urn = build_urn(
            org=org,
            domain=domain,
            team=team,
            entity_type="repository",
            natural_key=f"repo:{name}",
        )
        commit_urn = build_urn(
            org=org,
            domain=domain,
            team=team,
            entity_type="commit",
            natural_key=f"commit:{name}:{commit_sha}",
        )

        nodes: dict[str, dict[str, Any]] = {
            repo_urn: {
                "id": repo_urn,
                "label": NodeLabel.REPOSITORY.value,
                "name": name,
                "branch": branch,
                "head_commit": commit_sha,
                "path": str(root),
            },
            commit_urn: {
                "id": commit_urn,
                "label": NodeLabel.COMMIT.value,
                "name": commit_sha[:12],
                "sha": commit_sha,
                "branch": branch,
            },
        }
        edges: list[dict[str, Any]] = [
            {
                "from_id": repo_urn,
                "rel": RelationshipType.CONTAINS.value,
                "to_id": commit_urn,
            }
        ]

        # 1. Manifest dependencies (pyproject.toml, package.json)
        for dep_name in self._extract_dependencies(root):
            dep_urn = build_urn(
                org=org,
                domain=domain,
                team=team,
                entity_type="dependency",
                natural_key=f"dep:{name}:{dep_name}",
            )
            nodes[dep_urn] = {
                "id": dep_urn,
                "label": NodeLabel.DEPENDENCY.value,
                "name": dep_name,
                "repository": name,
            }
            edges.append(
                {
                    "from_id": repo_urn,
                    "rel": RelationshipType.DEPENDS_ON.value,
                    "to_id": dep_urn,
                }
            )

        # 2. CI Pipelines
        workflows_dir = root / ".github" / "workflows"
        if workflows_dir.is_dir():
            for wf in sorted(workflows_dir.glob("*.y*ml")):
                wf_urn = build_urn(
                    org=org,
                    domain=domain,
                    team=team,
                    entity_type="pipeline",
                    natural_key=f"pipeline:{name}:{wf.name}",
                )
                nodes[wf_urn] = {
                    "id": wf_urn,
                    "label": NodeLabel.PIPELINE.value,
                    "name": wf.name,
                    "file_path": wf.relative_to(root).as_posix(),
                }
                edges.append(
                    {
                        "from_id": repo_urn,
                        "rel": RelationshipType.CONTAINS.value,
                        "to_id": wf_urn,
                    }
                )

        # 3. Pluggable language TopologyExtractors (Python AST, TypeScript/Tizen, etc.)
        extracted = self._extractors.extract_all(
            root,
            repo_urn=repo_urn,
            repo_name=name,
            org=org,
            domain=domain,
            team=team,
        )
        nodes.update(extracted.nodes)
        edges.extend(extracted.edges)

        deduped_edges = self._dedupe_edges(edges)
        for node_props in nodes.values():
            node_props["org"] = org
            node_props["domain"] = domain
            node_props["team"] = team
        result = self._provider.upsert_topology_batch(
            repo_urn=repo_urn,
            nodes=list(nodes.values()),
            edges=deduped_edges,
            prune_missing_modules=True,
        )
        return TopologySyncSummary(
            repo_urn=repo_urn,
            commit_sha=commit_sha,
            branch=branch,
            nodes_upserted=result["nodes"],
            edges_upserted=result["edges"],
            components=extracted.components,
            interfaces=[n["name"] for n in nodes.values() if n["label"] == NodeLabel.INTERFACE.value],
            tests=[n["file_path"] for n in nodes.values() if n["label"] == NodeLabel.TEST.value],
        )

    @staticmethod
    def _git(root: Path, *args: str, default: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else default

    @staticmethod
    def _extract_dependencies(root: Path) -> list[str]:
        deps: list[str] = []
        pyproject = root / "pyproject.toml"
        if pyproject.is_file():
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            for raw in data.get("project", {}).get("dependencies", []):
                pkg = raw.split(">=")[0].split("==")[0].split("<")[0].split("[")[0].strip()
                if pkg:
                    deps.append(pkg)
        package_json = root / "package.json"
        if package_json.is_file():
            try:
                data = json.loads(package_json.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                data = {}
            if isinstance(data, dict):
                deps.extend(list((data.get("dependencies") or {}).keys()))
                deps.extend(list((data.get("devDependencies") or {}).keys()))
        return sorted(set(deps))

    @staticmethod
    def _dedupe_edges(edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[tuple[str, str, str]] = set()
        unique: list[dict[str, Any]] = []
        for edge in edges:
            key = (edge["from_id"], edge["rel"], edge["to_id"])
            if key not in seen:
                seen.add(key)
                unique.append(edge)
        return unique
