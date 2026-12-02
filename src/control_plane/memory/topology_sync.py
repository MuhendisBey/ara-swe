"""Deterministic Automated Topology Sync / Repo Indexer (ADR-013 / D31 Anti-FDE)."""

from __future__ import annotations

import ast
import json
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.ontology import NodeLabel, RelationshipType
from control_plane.domain.urns import build_urn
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
    """Deterministic Git + build manifest + Python AST indexer populating Neo4j topology."""

    def __init__(self, neo4j_provider: Neo4jMemoryProvider) -> None:
        self._provider = neo4j_provider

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

        # 3. Python AST extraction for components, modules, interfaces, and tests
        module_index: dict[str, str] = {}
        component_index: dict[str, str] = {}
        parsed_modules: list[tuple[Path, str, ast.Module, bool]] = []

        for py_file in sorted(root.rglob("*.py")):
            rel = py_file.relative_to(root)
            if any(part in {".git", ".venv", "__pycache__", "build", "dist"} for part in rel.parts):
                continue
            rel_posix = rel.as_posix()
            is_test = rel.parts[0] == "tests" or rel.name.startswith("test_")
            mod_dotted = self._to_dotted_module(rel)
            try:
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel_posix)
            except SyntaxError:
                continue
            parsed_modules.append((rel, mod_dotted, tree, is_test))

            if is_test:
                test_urn = build_urn(
                    org=org,
                    domain=domain,
                    team=team,
                    entity_type="test",
                    natural_key=f"test:{name}:{rel_posix}",
                )
                nodes[test_urn] = {
                    "id": test_urn,
                    "label": NodeLabel.TEST.value,
                    "name": rel.stem,
                    "file_path": rel_posix,
                    "repository": name,
                }
                edges.append(
                    {
                        "from_id": repo_urn,
                        "rel": RelationshipType.CONTAINS.value,
                        "to_id": test_urn,
                    }
                )
                module_index[mod_dotted] = test_urn
            else:
                comp_name = self._component_name(rel)
                comp_urn = component_index.get(comp_name)
                if comp_urn is None:
                    comp_urn = build_urn(
                        org=org,
                        domain=domain,
                        team=team,
                        entity_type="component",
                        natural_key=f"component:{name}:{comp_name}",
                    )
                    component_index[comp_name] = comp_urn
                    nodes[comp_urn] = {
                        "id": comp_urn,
                        "label": NodeLabel.COMPONENT.value,
                        "name": comp_name,
                        "file_path": rel.parent.as_posix(),
                        "repository": name,
                    }
                    edges.append(
                        {
                            "from_id": repo_urn,
                            "rel": RelationshipType.CONTAINS.value,
                            "to_id": comp_urn,
                        }
                    )

                mod_urn = build_urn(
                    org=org,
                    domain=domain,
                    team=team,
                    entity_type="module",
                    natural_key=f"module:{name}:{rel_posix}",
                )
                module_index[mod_dotted] = mod_urn
                nodes[mod_urn] = {
                    "id": mod_urn,
                    "label": NodeLabel.MODULE.value,
                    "name": mod_dotted,
                    "file_path": rel_posix,
                    "component": comp_name,
                    "repository": name,
                }
                edges.append(
                    {
                        "from_id": comp_urn,
                        "rel": RelationshipType.CONTAINS.value,
                        "to_id": mod_urn,
                    }
                )

                for node in tree.body:
                    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        if node.name.startswith("_"):
                            continue
                        iface_urn = build_urn(
                            org=org,
                            domain=domain,
                            team=team,
                            entity_type="interface",
                            natural_key=f"interface:{name}:{rel_posix}:{node.name}",
                        )
                        nodes[iface_urn] = {
                            "id": iface_urn,
                            "label": NodeLabel.INTERFACE.value,
                            "name": node.name,
                            "symbol_name": f"{mod_dotted}.{node.name}",
                            "file_path": rel_posix,
                            "repository": name,
                        }
                        edges.append(
                            {
                                "from_id": mod_urn,
                                "rel": RelationshipType.EXPOSES.value,
                                "to_id": iface_urn,
                            }
                        )

        # 4. Internal import edges (DEPENDS_ON and TESTED_BY)
        for _rel, mod_dotted, tree, is_test in parsed_modules:
            src_urn = module_index.get(mod_dotted)
            if src_urn is None:
                continue
            imported = self._extract_imports(tree)
            for target_mod in imported:
                target_urn = self._match_module(target_mod, module_index)
                if target_urn is None or target_urn == src_urn:
                    continue
                if is_test:
                    edges.append(
                        {
                            "from_id": target_urn,
                            "rel": RelationshipType.TESTED_BY.value,
                            "to_id": src_urn,
                        }
                    )
                    # Also link component -> TESTED_BY -> test
                    target_comp = nodes.get(target_urn, {}).get("component")
                    if target_comp and target_comp in component_index:
                        edges.append(
                            {
                                "from_id": component_index[target_comp],
                                "rel": RelationshipType.TESTED_BY.value,
                                "to_id": src_urn,
                            }
                        )
                else:
                    edges.append(
                        {
                            "from_id": src_urn,
                            "rel": RelationshipType.DEPENDS_ON.value,
                            "to_id": target_urn,
                        }
                    )
                    src_comp = nodes.get(src_urn, {}).get("component")
                    dst_comp = nodes.get(target_urn, {}).get("component")
                    if src_comp and dst_comp and src_comp != dst_comp:
                        edges.append(
                            {
                                "from_id": component_index[src_comp],
                                "rel": RelationshipType.DEPENDS_ON.value,
                                "to_id": component_index[dst_comp],
                            }
                        )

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
            components=sorted(component_index.keys()),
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
            data = json.loads(package_json.read_text(encoding="utf-8"))
            deps.extend(list(data.get("dependencies", {}).keys()))
        return sorted(set(deps))

    @staticmethod
    def _to_dotted_module(rel: Path) -> str:
        parts = list(rel.parts)
        if parts[0] == "src" and len(parts) > 1:
            parts = parts[1:]
        if parts[-1] == "__init__.py":
            parts = parts[:-1]
        elif parts[-1].endswith(".py"):
            parts[-1] = parts[-1][:-3]
        return ".".join(parts) or "root"

    @staticmethod
    def _component_name(rel: Path) -> str:
        parts = list(rel.parts)
        if parts[0] == "src" and len(parts) > 1:
            parts = parts[1:]
        return parts[0] if len(parts) > 1 else rel.stem

    @staticmethod
    def _extract_imports(tree: ast.Module) -> set[str]:
        targets: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    targets.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                targets.add(node.module)
        return targets

    @staticmethod
    def _match_module(imported: str, module_index: dict[str, str]) -> str | None:
        if imported in module_index:
            return module_index[imported]
        parts = imported.split(".")
        while len(parts) > 1:
            parts.pop()
            prefix = ".".join(parts)
            if prefix in module_index:
                return module_index[prefix]
        return None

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
