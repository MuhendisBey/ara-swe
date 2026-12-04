"""TypeScript / TSX / Tizen Web TopologyExtractor (ADR-013, ADR-019)."""

from __future__ import annotations

import json
import posixpath
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from control_plane.domain.ontology import NodeLabel, RelationshipType
from control_plane.domain.urns import build_urn
from control_plane.memory.extractors.base import ExtractedTopology

_IGNORED_PARTS = {
    ".git",
    "node_modules",
    "dist",
    "build",
    "coverage",
    ".venv",
    "venv",
    ".tizen",
}

_TS_EXTENSIONS = (".ts", ".tsx")
_EXPORT_DECL_RE = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:abstract\s+)?(?:async\s+)?"
    r"(?:class|interface|type|enum|function|const|let)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
    re.MULTILINE,
)
_EXPORT_NAMED_BLOCK_RE = re.compile(r"^\s*export\s*\{([^}]+)\}(?!\s*from\b)", re.MULTILINE)
_IMPORT_FROM_RE = re.compile(
    r"""(?:import|export)\s+(?:type\s+)?(?:[\s\S]*?\s+from\s+)?['"]([^'"]+)['"]""",
    re.MULTILINE,
)
_IMPORT_SIDE_EFFECT_RE = re.compile(r"""^\s*import\s+['"]([^'"]+)['"]""", re.MULTILINE)
_HTML_SCRIPT_SRC_RE = re.compile(r"""<script[^>]+src=['"]([^'"]+)['"]""", re.IGNORECASE)


def _strip_comments(source: str) -> str:
    # Preserve quoted strings while stripping // line and /* block */ comments
    pattern = re.compile(r"""('(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`|//[^\n]*|/\*[\s\S]*?\*/)""")
    return pattern.sub(
        lambda m: "" if m.group(0).startswith(("//", "/*")) else m.group(0),
        source,
    )


def _strip_jsonc(raw: str) -> str:
    cleaned = _strip_comments(raw)
    return re.sub(r",\s*([}\]])", r"\1", cleaned)


class TypeScriptTopologyExtractor:
    """Static regex/AST-lightweight TypeScript + TSX + Tizen config.xml extractor."""

    @property
    def extractor_id(self) -> str:
        return "typescript"

    def detect(self, repo_root: Path) -> bool:
        if (repo_root / "config.xml").is_file() or (repo_root / "tsconfig.json").is_file():
            return True
        return bool(self._iter_ts_files(repo_root))

    @staticmethod
    def _iter_ts_files(repo_root: Path) -> list[Path]:
        found: list[Path] = []
        for ext in _TS_EXTENSIONS:
            for file_path in repo_root.rglob(f"*{ext}"):
                rel = file_path.relative_to(repo_root)
                if any(part in _IGNORED_PARTS for part in rel.parts):
                    continue
                if file_path.name.endswith(".d.ts"):
                    continue
                found.append(file_path)
        return sorted(set(found))

    @staticmethod
    def _is_test_file(rel: Path) -> bool:
        name = rel.name
        if name.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx")):
            return True
        if "__tests__" in rel.parts:
            return True
        return bool(rel.parts and rel.parts[0] in {"test", "tests"})

    @staticmethod
    def _to_dotted_module(rel: Path) -> str:
        parts = list(rel.parts)
        if parts[0] == "src" and len(parts) > 1:
            parts = parts[1:]
        last = parts[-1]
        for suffix in (".test.tsx", ".test.ts", ".spec.tsx", ".spec.ts", ".tsx", ".ts"):
            if last.endswith(suffix):
                last = last[: -len(suffix)]
                break
        if last == "index" and len(parts) > 1:
            parts = parts[:-1]
        else:
            parts[-1] = last
        return ".".join(parts) or "root"

    @staticmethod
    def _component_name(rel: Path) -> str:
        parts = list(rel.parts)
        if parts[0] == "src" and len(parts) > 1:
            parts = parts[1:]
        if len(parts) > 1:
            return parts[0]
        stem = rel.name
        for suffix in (".tsx", ".ts"):
            if stem.endswith(suffix):
                stem = stem[: -len(suffix)]
                break
        return stem

    @staticmethod
    def _extract_exported_symbols(cleaned_source: str) -> list[str]:
        symbols: list[str] = []
        seen: set[str] = set()
        for match in _EXPORT_DECL_RE.finditer(cleaned_source):
            sym = match.group(1)
            if sym not in seen:
                seen.add(sym)
                symbols.append(sym)
        for match in _EXPORT_NAMED_BLOCK_RE.finditer(cleaned_source):
            for chunk in match.group(1).split(","):
                part = chunk.strip()
                if not part:
                    continue
                if " as " in part:
                    part = part.split(" as ")[-1].strip()
                if re.match(r"^[A-Za-z_$][A-Za-z0-9_$]*$", part) and part not in seen:
                    seen.add(part)
                    symbols.append(part)
        return symbols

    @staticmethod
    def _extract_import_specifiers(cleaned_source: str) -> list[str]:
        specs: list[str] = []
        for match in _IMPORT_FROM_RE.finditer(cleaned_source):
            specs.append(match.group(1))
        for match in _IMPORT_SIDE_EFFECT_RE.finditer(cleaned_source):
            specs.append(match.group(1))
        return list(dict.fromkeys(specs))

    @staticmethod
    def _load_tsconfig_paths(repo_root: Path) -> tuple[str, dict[str, list[str]]]:
        tsconfig = repo_root / "tsconfig.json"
        if not tsconfig.is_file():
            return "", {}
        try:
            data = json.loads(_strip_jsonc(tsconfig.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            return "", {}
        opts = data.get("compilerOptions", {}) if isinstance(data, dict) else {}
        base_url = str(opts.get("baseUrl", "")).strip("./")
        paths = opts.get("paths", {})
        if not isinstance(paths, dict):
            return base_url, {}
        return base_url, {
            str(k): [str(v) for v in vals]
            for k, vals in paths.items()
            if isinstance(vals, list)
        }

    @staticmethod
    def _resolve_specifier(
        spec: str,
        *,
        from_rel_posix: str,
        file_urn_by_rel: dict[str, str],
        base_url: str,
        ts_paths: dict[str, list[str]],
    ) -> str | None:
        candidates: list[str] = []

        if spec.startswith((".", "/")):
            base_dir = posixpath.dirname(from_rel_posix)
            joined = spec.lstrip("/") if spec.startswith("/") else posixpath.normpath(posixpath.join(base_dir, spec))
            candidates.append(joined)
        else:
            for pattern, targets in ts_paths.items():
                if pattern.endswith("/*") and spec.startswith(pattern[:-1]):
                    suffix = spec[len(pattern[:-1]) :]
                    for target_pat in targets:
                        replaced = target_pat[:-1] + suffix if target_pat.endswith("/*") else target_pat
                        prefixed = posixpath.normpath(posixpath.join(base_url, replaced)) if base_url else posixpath.normpath(replaced)
                        candidates.append(prefixed.lstrip("./"))
                elif pattern == spec:
                    for target_pat in targets:
                        prefixed = posixpath.normpath(posixpath.join(base_url, target_pat)) if base_url else posixpath.normpath(target_pat)
                        candidates.append(prefixed.lstrip("./"))
            if base_url:
                candidates.append(posixpath.normpath(posixpath.join(base_url, spec)).lstrip("./"))

        for cand in candidates:
            # Handle ESM TypeScript imports referencing .js/.jsx
            stem = cand
            for js_ext in (".js", ".jsx", ".mjs", ".cjs"):
                if stem.endswith(js_ext):
                    stem = stem[: -len(js_ext)]
                    break
            probe_paths = [
                cand,
                f"{stem}.ts",
                f"{stem}.tsx",
                f"{stem}/index.ts",
                f"{stem}/index.tsx",
            ]
            for probe in probe_paths:
                norm = posixpath.normpath(probe).lstrip("./")
                if norm in file_urn_by_rel:
                    return file_urn_by_rel[norm]
        return None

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
        component_index: dict[str, str] = {}
        file_urn_by_rel: dict[str, str] = {}
        parsed_files: list[tuple[str, bool, str, str]] = []  # (rel_posix, is_test, urn, cleaned_src)

        for ts_file in self._iter_ts_files(repo_root):
            rel = ts_file.relative_to(repo_root)
            rel_posix = rel.as_posix()
            is_test = self._is_test_file(rel)
            mod_dotted = self._to_dotted_module(rel)
            try:
                raw_source = ts_file.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            cleaned = _strip_comments(raw_source)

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
                    "language": "typescript",
                }
                edges.append(
                    {
                        "from_id": repo_urn,
                        "rel": RelationshipType.CONTAINS.value,
                        "to_id": test_urn,
                    }
                )
                file_urn_by_rel[rel_posix] = test_urn
                parsed_files.append((rel_posix, True, test_urn, cleaned))
                continue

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
                    "language": "typescript",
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
            file_urn_by_rel[rel_posix] = mod_urn
            nodes[mod_urn] = {
                "id": mod_urn,
                "label": NodeLabel.MODULE.value,
                "name": mod_dotted,
                "file_path": rel_posix,
                "component": comp_name,
                "repository": repo_name,
                "language": "typescript",
            }
            edges.append(
                {
                    "from_id": comp_urn,
                    "rel": RelationshipType.CONTAINS.value,
                    "to_id": mod_urn,
                }
            )
            parsed_files.append((rel_posix, False, mod_urn, cleaned))

            for symbol in self._extract_exported_symbols(cleaned):
                iface_urn = build_urn(
                    org=org,
                    domain=domain,
                    team=team,
                    entity_type="interface",
                    natural_key=f"interface:{repo_name}:{rel_posix}:{symbol}",
                )
                nodes[iface_urn] = {
                    "id": iface_urn,
                    "label": NodeLabel.INTERFACE.value,
                    "name": symbol,
                    "symbol_name": f"{mod_dotted}.{symbol}",
                    "file_path": rel_posix,
                    "repository": repo_name,
                    "language": "typescript",
                }
                edges.append(
                    {
                        "from_id": mod_urn,
                        "rel": RelationshipType.EXPOSES.value,
                        "to_id": iface_urn,
                    }
                )

        base_url, ts_paths = self._load_tsconfig_paths(repo_root)
        for rel_posix, is_test, src_urn, cleaned in parsed_files:
            for spec in self._extract_import_specifiers(cleaned):
                target_urn = self._resolve_specifier(
                    spec,
                    from_rel_posix=rel_posix,
                    file_urn_by_rel=file_urn_by_rel,
                    base_url=base_url,
                    ts_paths=ts_paths,
                )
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

        # Tizen config.xml entrypoint & script wiring
        config_xml = repo_root / "config.xml"
        if config_xml.is_file():
            try:
                root_el = ET.fromstring(config_xml.read_text(encoding="utf-8"))
            except ET.ParseError:
                root_el = None
            if root_el is not None:
                manifest_comp = "tizen_manifest"
                manifest_urn = build_urn(
                    org=org,
                    domain=domain,
                    team=team,
                    entity_type="component",
                    natural_key=f"component:{repo_name}:{manifest_comp}",
                )
                component_index[manifest_comp] = manifest_urn
                nodes[manifest_urn] = {
                    "id": manifest_urn,
                    "label": NodeLabel.COMPONENT.value,
                    "name": manifest_comp,
                    "file_path": "config.xml",
                    "repository": repo_name,
                    "widget_id": root_el.attrib.get("id", ""),
                    "language": "tizen",
                }
                edges.append(
                    {
                        "from_id": repo_urn,
                        "rel": RelationshipType.CONTAINS.value,
                        "to_id": manifest_urn,
                    }
                )
                content_src = ""
                for child in root_el:
                    if child.tag.endswith("content") and child.attrib.get("src"):
                        content_src = child.attrib["src"].lstrip("./")
                        break
                if content_src and (repo_root / content_src).is_file():
                    html_text = (repo_root / content_src).read_text(
                        encoding="utf-8", errors="ignore"
                    )
                    for script_src in _HTML_SCRIPT_SRC_RE.findall(html_text):
                        target_urn = self._resolve_specifier(
                            script_src if script_src.startswith(".") else f"./{script_src}",
                            from_rel_posix=content_src,
                            file_urn_by_rel=file_urn_by_rel,
                            base_url=base_url,
                            ts_paths=ts_paths,
                        )
                        if target_urn is not None:
                            edges.append(
                                {
                                    "from_id": manifest_urn,
                                    "rel": RelationshipType.DEPENDS_ON.value,
                                    "to_id": target_urn,
                                }
                            )

        return ExtractedTopology(
            nodes=nodes,
            edges=edges,
            components=sorted(component_index.keys()),
        )
