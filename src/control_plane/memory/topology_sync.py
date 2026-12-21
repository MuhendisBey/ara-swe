"""Deterministic Automated Topology Sync / Repo Indexer (ADR-013, ADR-019 Anti-FDE)."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.ontology import NodeLabel, RelationshipType
from control_plane.domain.urns import build_urn
from control_plane.memory.extractors import (
    ScipTopologyExtractor,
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
    scip_edges_added: int = 0
    scip_warnings: list[str] = Field(default_factory=list)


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
        scip_index_path: str | Path | None = None,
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

        # 1. Manifest dependencies (pyproject.toml, package.json, Cargo.toml, CMakeLists.txt, vcpkg.json, cpanfile)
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

        # 3. Pluggable language TopologyExtractors (Python AST, TypeScript/Tizen, Tree-sitter, etc.)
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
        components_set = set(extracted.components)

        # 4. Optional compiler-verified SCIP overlay (non-destructive merge)
        scip_edges_added = 0
        scip_warnings: list[str] = []
        if scip_index_path is not None:
            scip_extractor = ScipTopologyExtractor(scip_index_path)
            scip_extracted, scip_diag = scip_extractor.extract_with_diagnostics(
                root,
                repo_urn=repo_urn,
                repo_name=name,
                org=org,
                domain=domain,
                team=team,
            )
            scip_warnings.extend(scip_diag.warnings)
            components_set.update(scip_extracted.components)
            for urn, scip_props in scip_extracted.nodes.items():
                if urn in nodes:
                    # Preserve baseline keys (label, name, file_path, component, symbol_name, repository)
                    merged = dict(nodes[urn])
                    for key, value in scip_props.items():
                        if key not in merged or merged[key] in (None, ""):
                            merged[key] = value
                    nodes[urn] = merged
                else:
                    nodes[urn] = dict(scip_props)
            baseline_edge_keys = {(e["from_id"], e["rel"], e["to_id"]) for e in edges}
            for scip_edge in scip_extracted.edges:
                edge_key = (scip_edge["from_id"], scip_edge["rel"], scip_edge["to_id"])
                if edge_key not in baseline_edge_keys:
                    scip_edges_added += 1
                    baseline_edge_keys.add(edge_key)
                edges.append(scip_edge)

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
            components=sorted(components_set),
            interfaces=[n["name"] for n in nodes.values() if n["label"] == NodeLabel.INTERFACE.value],
            tests=[n["file_path"] for n in nodes.values() if n["label"] == NodeLabel.TEST.value],
            scip_edges_added=scip_edges_added,
            scip_warnings=scip_warnings,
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
            try:
                data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            except tomllib.TOMLDecodeError:
                data = {}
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

        cargo_toml = root / "Cargo.toml"
        if cargo_toml.is_file():
            try:
                cargo_data = tomllib.loads(cargo_toml.read_text(encoding="utf-8"))
            except tomllib.TOMLDecodeError:
                cargo_data = {}
            if isinstance(cargo_data, dict):
                for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                    sec_tbl = cargo_data.get(section)
                    if isinstance(sec_tbl, dict):
                        deps.extend(str(k).strip() for k in sec_tbl if str(k).strip())
                ws_deps = (cargo_data.get("workspace") or {}).get("dependencies")
                if isinstance(ws_deps, dict):
                    deps.extend(str(k).strip() for k in ws_deps if str(k).strip())
                targets_tbl = cargo_data.get("target")
                if isinstance(targets_tbl, dict):
                    for target_cfg in targets_tbl.values():
                        if isinstance(target_cfg, dict):
                            for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                                sec_tbl = target_cfg.get(section)
                                if isinstance(sec_tbl, dict):
                                    deps.extend(str(k).strip() for k in sec_tbl if str(k).strip())

        cmake_lists = root / "CMakeLists.txt"
        if cmake_lists.is_file():
            cmake_raw = cmake_lists.read_text(encoding="utf-8", errors="ignore")
            cmake_nc = "\n".join(
                line.split("#", 1)[0] for line in cmake_raw.splitlines()
            )
            for match in re.finditer(
                r"\bfind_package\s*\(\s*([A-Za-z0-9_+-]+)",
                cmake_nc,
                flags=re.IGNORECASE,
            ):
                pkg = match.group(1).strip()
                if pkg:
                    deps.append(pkg)

        vcpkg_json = root / "vcpkg.json"
        if vcpkg_json.is_file():
            try:
                vcpkg_data = json.loads(vcpkg_json.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                vcpkg_data = {}
            if isinstance(vcpkg_data, dict):
                for entry in vcpkg_data.get("dependencies") or []:
                    if isinstance(entry, str) and entry.strip():
                        deps.append(entry.strip())
                    elif isinstance(entry, dict):
                        name = str(entry.get("name", "")).strip()
                        if name:
                            deps.append(name)

        cpanfile = root / "cpanfile"
        if cpanfile.is_file():
            cpan_raw = cpanfile.read_text(encoding="utf-8", errors="ignore")
            cpan_nc = "\n".join(
                line.split("#", 1)[0] for line in cpan_raw.splitlines()
            )
            for match in re.finditer(
                r"""\b(?:requires|test_requires|build_requires)\s+['"]([A-Za-z0-9_:]+)['"]""",
                cpan_nc,
            ):
                pkg = match.group(1).strip()
                if pkg and pkg != "perl":
                    deps.append(pkg)

        return sorted(set(deps))

    @staticmethod
    def _dedupe_edges(edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
        by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        unique: list[dict[str, Any]] = []
        for edge in edges:
            key = (edge["from_id"], edge["rel"], edge["to_id"])
            existing = by_key.get(key)
            if existing is None:
                entry: dict[str, Any] = {
                    "from_id": edge["from_id"],
                    "rel": edge["rel"],
                    "to_id": edge["to_id"],
                }
                if edge.get("props"):
                    entry["props"] = dict(edge["props"])
                by_key[key] = entry
                unique.append(entry)
            elif edge.get("props"):
                merged_props = dict(existing.get("props") or {})
                merged_props.update(edge["props"])
                existing["props"] = merged_props
        return unique
