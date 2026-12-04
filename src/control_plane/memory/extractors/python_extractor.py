"""Python AST TopologyExtractor refactored from TopologySyncWorker (ADR-013, ADR-019)."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from control_plane.domain.ontology import NodeLabel, RelationshipType
from control_plane.domain.urns import build_urn
from control_plane.memory.extractors.base import ExtractedTopology

_IGNORED_PARTS = {".git", ".venv", "__pycache__", "build", "dist", "node_modules"}


class PythonTopologyExtractor:
    """Deterministic Python AST extractor for components, modules, interfaces, tests, and imports."""

    @property
    def extractor_id(self) -> str:
        return "python"

    def detect(self, repo_root: Path) -> bool:
        for py_file in repo_root.rglob("*.py"):
            rel = py_file.relative_to(repo_root)
            if any(part in _IGNORED_PARTS for part in rel.parts):
                continue
            return True
        return False

    def extract(
        self,
        repo_root: Path,
        *,
        repo_urn: str,
        repo_name: str,
        org: str,
        domain: str,
        team: str,
    ) -> ExtractedTopology:
        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []
        module_index: dict[str, str] = {}
        component_index: dict[str, str] = {}
        parsed_modules: list[tuple[Path, str, ast.Module, bool]] = []

        for py_file in sorted(repo_root.rglob("*.py")):
            rel = py_file.relative_to(repo_root)
            if any(part in _IGNORED_PARTS for part in rel.parts):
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
                    natural_key=f"test:{repo_name}:{rel_posix}",
                )
                nodes[test_urn] = {
                    "id": test_urn,
                    "label": NodeLabel.TEST.value,
                    "name": rel.stem,
                    "file_path": rel_posix,
                    "repository": repo_name,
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
                        natural_key=f"component:{repo_name}:{comp_name}",
                    )
                    component_index[comp_name] = comp_urn
                    nodes[comp_urn] = {
                        "id": comp_urn,
                        "label": NodeLabel.COMPONENT.value,
                        "name": comp_name,
                        "file_path": rel.parent.as_posix(),
                        "repository": repo_name,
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
                    natural_key=f"module:{repo_name}:{rel_posix}",
                )
                module_index[mod_dotted] = mod_urn
                nodes[mod_urn] = {
                    "id": mod_urn,
                    "label": NodeLabel.MODULE.value,
                    "name": mod_dotted,
                    "file_path": rel_posix,
                    "component": comp_name,
                    "repository": repo_name,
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
                            natural_key=f"interface:{repo_name}:{rel_posix}:{node.name}",
                        )
                        nodes[iface_urn] = {
                            "id": iface_urn,
                            "label": NodeLabel.INTERFACE.value,
                            "name": node.name,
                            "symbol_name": f"{mod_dotted}.{node.name}",
                            "file_path": rel_posix,
                            "repository": repo_name,
                        }
                        edges.append(
                            {
                                "from_id": mod_urn,
                                "rel": RelationshipType.EXPOSES.value,
                                "to_id": iface_urn,
                            }
                        )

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

        return ExtractedTopology(
            nodes=nodes,
            edges=edges,
            components=sorted(component_index.keys()),
        )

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
