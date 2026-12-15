"""Tree-sitter polyglot static AST TopologyExtractor for Rust, C, C++, Bash, and Perl (ADR-013, ADR-019)."""

from __future__ import annotations

import ctypes
import posixpath
import re
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import tree_sitter as ts
import tree_sitter_bash as ts_bash
import tree_sitter_c as ts_c
import tree_sitter_cpp as ts_cpp
import tree_sitter_perl as ts_perl
import tree_sitter_rust as ts_rust

from control_plane.domain.ontology import NodeLabel, RelationshipType
from control_plane.domain.urns import build_urn
from control_plane.memory.extractors.base import ExtractedTopology

SUPPORTED_LANGUAGES: tuple[str, ...] = ("rust", "c", "cpp", "bash", "perl")

_IGNORED_PARTS = {
    ".git",
    "node_modules",
    "dist",
    "build",
    "target",
    "CMakeFiles",
    ".control-plane-build",
    "coverage",
    ".venv",
    "venv",
    "__pycache__",
    ".tizen",
}

_MANIFEST_FILENAMES = ("Cargo.toml", "CMakeLists.txt", "cpanfile")

_CPP_IMPL_EXTS = {".cpp", ".cc", ".cxx"}
_CPP_HEADER_EXTS = {".hpp", ".hh", ".hxx"}
_CPP_ALL_EXTS = _CPP_IMPL_EXTS | _CPP_HEADER_EXTS
_C_OR_CPP_IMPL_EXTS = {".c"} | _CPP_IMPL_EXTS
_C_OR_CPP_HEADER_EXTS = {".h"} | _CPP_HEADER_EXTS

_SOURCE_EXTENSIONS = {
    ".rs",
    ".c",
    ".h",
    ".cpp",
    ".cc",
    ".cxx",
    ".hpp",
    ".hh",
    ".hxx",
    ".sh",
    ".bash",
    ".bats",
    ".pl",
    ".pm",
    ".t",
}

_RUST_PUBLIC_ITEM_TYPES = {
    "function_item",
    "struct_item",
    "enum_item",
    "trait_item",
    "type_item",
    "const_item",
    "mod_item",
}

_C_CPP_CONTAINER_TYPES = {
    "translation_unit",
    "preproc_ifdef",
    "preproc_if",
    "preproc_elif",
    "preproc_else",
    "namespace_definition",
    "declaration_list",
    "linkage_specification",
    "export_declaration",
}

_PERL_PRAGMAS = {
    "strict",
    "warnings",
    "utf8",
    "feature",
    "constant",
    "vars",
    "overload",
    "Exporter",
    "Carp",
    "English",
    "lib",
    "FindBin",
}

_SHELL_DYN_PREFIX_RE = re.compile(
    r"^(?:(?:\$\([^)]*\)|\$\{[^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*)/+)+"
)


def _to_ts_language(raw_lang: Any) -> ts.Language:
    if isinstance(raw_lang, int):
        py_capsule_new = ctypes.pythonapi.PyCapsule_New
        py_capsule_new.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p]
        py_capsule_new.restype = ctypes.py_object
        raw_lang = py_capsule_new(raw_lang, b"tree_sitter.Language", None)
    return ts.Language(raw_lang)


@lru_cache(maxsize=8)
def _get_language(lang_name: str) -> ts.Language:
    loaders = {
        "rust": ts_rust.language,
        "c": ts_c.language,
        "cpp": ts_cpp.language,
        "bash": ts_bash.language,
        "perl": ts_perl.language,
    }
    return _to_ts_language(loaders[lang_name]())


def _node_text(node: ts.Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


@dataclass
class _ParsedFileRecord:
    rel: Path
    rel_posix: str
    language: str
    is_test: bool
    urn: str
    mod_name: str
    tree: ts.Tree
    inline_test_urn: str | None = None
    exported_symbols: list[str] = field(default_factory=list)


class TreeSitterTopologyExtractor:
    """Deterministic Tree-sitter AST extractor for Rust, C, C++, Bash, and Perl."""

    SUPPORTED_LANGUAGES: tuple[str, ...] = SUPPORTED_LANGUAGES

    @property
    def extractor_id(self) -> str:
        return "treesitter_polyglot"

    def detect(self, repo_root: Path) -> bool:
        if not repo_root.is_dir():
            return False
        for manifest_name in _MANIFEST_FILENAMES:
            for candidate in repo_root.rglob(manifest_name):
                rel = candidate.relative_to(repo_root)
                if any(part in _IGNORED_PARTS for part in rel.parts):
                    continue
                if candidate.is_file():
                    return True
        return bool(self._discover_source_files(repo_root))

    @staticmethod
    def _discover_source_files(repo_root: Path) -> list[Path]:
        found: list[Path] = []
        for path in repo_root.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(repo_root)
            if any(part in _IGNORED_PARTS for part in rel.parts):
                continue
            if path.suffix.lower() in _SOURCE_EXTENSIONS:
                found.append(path)
        return sorted(found)

    @staticmethod
    def _classify_files(repo_root: Path, files: list[Path]) -> list[tuple[Path, str]]:
        rels = [f.relative_to(repo_root) for f in files]
        cpp_stems = {r.stem for r in rels if r.suffix.lower() in _CPP_ALL_EXTS}
        c_stems = {r.stem for r in rels if r.suffix.lower() == ".c"}
        cpp_dirs = {r.parent for r in rels if r.suffix.lower() in _CPP_ALL_EXTS}
        repo_has_cpp = bool(cpp_stems)

        classified: list[tuple[Path, str]] = []
        for file_path, rel in zip(files, rels, strict=True):
            ext = rel.suffix.lower()
            if ext == ".rs":
                lang = "rust"
            elif ext == ".c":
                lang = "c"
            elif ext in _CPP_ALL_EXTS:
                lang = "cpp"
            elif ext == ".h":
                if (
                    rel.stem in cpp_stems
                    or rel.parent in cpp_dirs
                    or (repo_has_cpp and rel.stem not in c_stems)
                ):
                    lang = "cpp"
                else:
                    lang = "c"
            elif ext in {".sh", ".bash", ".bats"}:
                lang = "bash"
            elif ext in {".pl", ".pm", ".t"}:
                lang = "perl"
            else:
                continue
            classified.append((file_path, lang))
        return classified

    @staticmethod
    def _is_test_file(rel: Path, language: str) -> bool:
        ext = rel.suffix.lower()
        stem = rel.stem
        dir_parts = {p.strip().lower() for p in rel.parts[:-1]}

        if language == "rust":
            return bool(
                dir_parts & {"test", "tests"}
                or stem.endswith("_test")
                or stem.startswith("test_")
            )
        if language in {"c", "cpp"}:
            if ext in _C_OR_CPP_HEADER_EXTS:
                return stem.endswith("_test") or stem.startswith("test_")
            return bool(
                dir_parts & {"test", "tests"}
                or stem.endswith("_test")
                or stem.startswith("test_")
            )
        if language == "bash":
            return bool(
                ext == ".bats"
                or dir_parts & {"test", "tests"}
                or stem.startswith("test_")
                or stem.endswith("_test")
            )
        if language == "perl":
            if ext == ".t":
                return True
            if ext == ".pm":
                return False
            return bool(
                dir_parts & {"t", "test", "tests"}
                or stem.endswith("_test")
                or stem.startswith("test_")
            )
        return False

    @staticmethod
    def _component_name(rel: Path) -> str:
        parts = [p.strip() for p in rel.parts if p.strip()]
        if not parts:
            return rel.stem.strip() or "root"
        if parts[0] in {"crates", "packages", "apps", "services"} and len(parts) >= 3:
            return parts[1]
        if parts[0] in {"src", "include", "lib"} and len(parts) > 1:
            parts = parts[1:]
        raw = parts[0] if len(parts) > 1 else Path(parts[0]).stem
        return raw.strip() or rel.stem.strip() or "root"

    @staticmethod
    def _module_name(rel: Path, language: str) -> str:
        parts = [p.strip() for p in rel.parts if p.strip()]
        if not parts:
            return rel.stem
        if parts[0] in {"crates", "packages", "apps", "services"} and len(parts) >= 3:
            crate = parts[1]
            rest = parts[2:]
            if rest and rest[0] in {"src", "include", "lib"} and len(rest) > 1:
                rest = rest[1:]
            parts = [crate, *rest]
        elif parts[0] in {"src", "include", "lib"} and len(parts) > 1:
            parts = parts[1:]

        last = parts[-1]
        ext = rel.suffix.lower()
        if language in {"c", "cpp"} and ext in _C_OR_CPP_HEADER_EXTS:
            # Preserve header suffix so foo.h / codec.hpp remain distinct from foo.c / codec.cpp
            parts[-1] = last
        else:
            stem = Path(last).stem
            if language == "rust" and stem == "mod" and len(parts) > 1:
                parts = parts[:-1]
            else:
                parts[-1] = stem
        return ".".join(parts) or "root"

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
        parsed_records: list[_ParsedFileRecord] = []

        discovered = self._discover_source_files(repo_root)
        classified = self._classify_files(repo_root, discovered)
        parsers: dict[str, ts.Parser] = {}
        cargo_crates = self._discover_cargo_crates(repo_root)

        for file_path, language in classified:
            rel = file_path.relative_to(repo_root)
            rel_posix = rel.as_posix()
            is_test = self._is_test_file(rel, language)
            mod_name = self._module_name(rel, language)
            try:
                source_bytes = file_path.read_bytes()
            except OSError:
                continue

            parser = parsers.get(language)
            if parser is None:
                parser = ts.Parser(_get_language(language))
                parsers[language] = parser
            tree = parser.parse(source_bytes)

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
                    "language": language,
                }
                edges.append(
                    {
                        "from_id": repo_urn,
                        "rel": RelationshipType.CONTAINS.value,
                        "to_id": test_urn,
                    }
                )
                file_urn_by_rel[rel_posix] = test_urn
                parsed_records.append(
                    _ParsedFileRecord(
                        rel=rel,
                        rel_posix=rel_posix,
                        language=language,
                        is_test=True,
                        urn=test_urn,
                        mod_name=mod_name,
                        tree=tree,
                    )
                )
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
                    "language": language,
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
                "name": mod_name,
                "file_path": rel_posix,
                "component": comp_name,
                "repository": repo_name,
                "language": language,
            }
            edges.append(
                {
                    "from_id": comp_urn,
                    "rel": RelationshipType.CONTAINS.value,
                    "to_id": mod_urn,
                }
            )

            symbols = self._extract_public_interfaces(tree.root_node, language=language, mod_name=mod_name)
            exported_names: list[str] = []
            for sym_name, qualified_symbol in symbols:
                exported_names.append(sym_name)
                iface_urn = build_urn(
                    org=org,
                    domain=domain,
                    team=team,
                    entity_type="interface",
                    natural_key=f"interface:{repo_name}:{rel_posix}:{sym_name}",
                )
                nodes[iface_urn] = {
                    "id": iface_urn,
                    "label": NodeLabel.INTERFACE.value,
                    "name": sym_name,
                    "symbol_name": qualified_symbol,
                    "file_path": rel_posix,
                    "repository": repo_name,
                    "language": language,
                }
                edges.append(
                    {
                        "from_id": mod_urn,
                        "rel": RelationshipType.EXPOSES.value,
                        "to_id": iface_urn,
                    }
                )

            inline_test_urn: str | None = None
            if language == "rust" and self._rust_has_inline_tests(tree.root_node):
                inline_test_urn = build_urn(
                    org=org,
                    domain=domain,
                    team=team,
                    entity_type="test",
                    natural_key=f"test:{repo_name}:{rel_posix}#inline",
                )
                nodes[inline_test_urn] = {
                    "id": inline_test_urn,
                    "label": NodeLabel.TEST.value,
                    "name": f"{rel.stem}#inline",
                    "file_path": rel_posix,
                    "repository": repo_name,
                    "language": "rust",
                }
                edges.extend(
                    [
                        {
                            "from_id": repo_urn,
                            "rel": RelationshipType.CONTAINS.value,
                            "to_id": inline_test_urn,
                        },
                        {
                            "from_id": mod_urn,
                            "rel": RelationshipType.TESTED_BY.value,
                            "to_id": inline_test_urn,
                        },
                        {
                            "from_id": comp_urn,
                            "rel": RelationshipType.TESTED_BY.value,
                            "to_id": inline_test_urn,
                        },
                    ]
                )

            parsed_records.append(
                _ParsedFileRecord(
                    rel=rel,
                    rel_posix=rel_posix,
                    language=language,
                    is_test=False,
                    urn=mod_urn,
                    mod_name=mod_name,
                    tree=tree,
                    inline_test_urn=inline_test_urn,
                    exported_symbols=exported_names,
                )
            )

        # Build helper lookup tables for intra-repo dependency resolution
        rust_symbol_to_modules: dict[tuple[str, str], list[str]] = {}
        for rec in parsed_records:
            if rec.language == "rust" and not rec.is_test:
                crate_dir, _ = self._owning_cargo_crate(rec.rel_posix, cargo_crates)
                for sym in rec.exported_symbols:
                    rust_symbol_to_modules.setdefault((crate_dir, sym), []).append(rec.urn)

        # Pair C/C++ implementation files with matching same-stem headers
        header_to_impl_urns = self._pair_c_cpp_headers_and_sources(
            parsed_records=parsed_records,
            nodes=nodes,
            component_index=component_index,
            edges=edges,
        )

        # Resolve AST-extracted imports / includes / mod / source / use / require edges
        for rec in parsed_records:
            if rec.language == "rust":
                prod_targets, inline_test_targets = self._resolve_rust_references(
                    rec=rec,
                    file_urn_by_rel=file_urn_by_rel,
                    cargo_crates=cargo_crates,
                    rust_symbol_to_modules=rust_symbol_to_modules,
                )
                for target_urn in prod_targets:
                    self._add_dep_or_test_edge(
                        src_urn=rec.urn,
                        target_urn=target_urn,
                        is_test=rec.is_test,
                        nodes=nodes,
                        component_index=component_index,
                        edges=edges,
                    )
                if rec.inline_test_urn is not None:
                    for target_urn in inline_test_targets:
                        self._add_dep_or_test_edge(
                            src_urn=rec.inline_test_urn,
                            target_urn=target_urn,
                            is_test=True,
                            nodes=nodes,
                            component_index=component_index,
                            edges=edges,
                        )
            elif rec.language in {"c", "cpp"}:
                targets = self._resolve_c_cpp_includes(
                    rec=rec,
                    file_urn_by_rel=file_urn_by_rel,
                )
                for target_urn in targets:
                    self._add_dep_or_test_edge(
                        src_urn=rec.urn,
                        target_urn=target_urn,
                        is_test=rec.is_test,
                        nodes=nodes,
                        component_index=component_index,
                        edges=edges,
                    )
                    if rec.is_test and target_urn in header_to_impl_urns:
                        for impl_urn in header_to_impl_urns[target_urn]:
                            self._add_dep_or_test_edge(
                                src_urn=rec.urn,
                                target_urn=impl_urn,
                                is_test=True,
                                nodes=nodes,
                                component_index=component_index,
                                edges=edges,
                            )
            elif rec.language == "bash":
                for target_urn in self._resolve_bash_sources(rec=rec, file_urn_by_rel=file_urn_by_rel):
                    self._add_dep_or_test_edge(
                        src_urn=rec.urn,
                        target_urn=target_urn,
                        is_test=rec.is_test,
                        nodes=nodes,
                        component_index=component_index,
                        edges=edges,
                    )
            elif rec.language == "perl":
                for target_urn in self._resolve_perl_imports(rec=rec, file_urn_by_rel=file_urn_by_rel):
                    self._add_dep_or_test_edge(
                        src_urn=rec.urn,
                        target_urn=target_urn,
                        is_test=rec.is_test,
                        nodes=nodes,
                        component_index=component_index,
                        edges=edges,
                    )

        return ExtractedTopology(
            nodes=nodes,
            edges=edges,
            components=sorted(component_index.keys()),
        )

    @staticmethod
    def _add_dep_or_test_edge(
        *,
        src_urn: str,
        target_urn: str,
        is_test: bool,
        nodes: dict[str, dict[str, Any]],
        component_index: dict[str, str],
        edges: list[dict[str, Any]],
    ) -> None:
        if target_urn == src_urn or target_urn not in nodes:
            return
        if nodes[target_urn].get("label") == NodeLabel.TEST.value:
            return
        if is_test:
            edges.append(
                {
                    "from_id": target_urn,
                    "rel": RelationshipType.TESTED_BY.value,
                    "to_id": src_urn,
                }
            )
            target_comp = nodes[target_urn].get("component")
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

    # ------------------------------------------------------------------
    # Public Interface Extraction (Tree-sitter AST)
    # ------------------------------------------------------------------

    def _extract_public_interfaces(
        self,
        root_node: ts.Node,
        *,
        language: str,
        mod_name: str,
    ) -> list[tuple[str, str]]:
        raw: list[tuple[str, str]]
        if language == "rust":
            raw = self._extract_rust_interfaces(root_node, prefix=mod_name)
        elif language == "c":
            raw = self._extract_c_cpp_interfaces(root_node, language="c", mod_name=mod_name)
        elif language == "cpp":
            raw = self._extract_c_cpp_interfaces(root_node, language="cpp", mod_name=mod_name)
        elif language == "bash":
            raw = self._extract_bash_interfaces(root_node, mod_name=mod_name)
        elif language == "perl":
            raw = self._extract_perl_interfaces(root_node, mod_name=mod_name)
        else:
            raw = []

        deduped: list[tuple[str, str]] = []
        seen: set[str] = set()
        for sym, qualified in raw:
            if sym and sym not in seen:
                seen.add(sym)
                deduped.append((sym, qualified))
        return deduped

    def _extract_rust_interfaces(self, container: ts.Node, *, prefix: str) -> list[tuple[str, str]]:
        results: list[tuple[str, str]] = []
        pending_cfg_test = False
        for child in container.children:
            if not child.is_named:
                continue
            if child.type == "attribute_item":
                if self._is_rust_test_attribute(child):
                    pending_cfg_test = True
                continue

            is_cfg_test_item = pending_cfg_test
            pending_cfg_test = False
            if is_cfg_test_item:
                continue

            if child.type in _RUST_PUBLIC_ITEM_TYPES and self._rust_has_pub_visibility(child):
                name_node = child.child_by_field_name("name")
                if name_node is not None:
                    sym = _node_text(name_node).strip()
                    if sym:
                        results.append((sym, f"{prefix}.{sym}"))
                        if child.type == "mod_item":
                            body = child.child_by_field_name("body")
                            if body is not None:
                                results.extend(
                                    self._extract_rust_interfaces(body, prefix=f"{prefix}.{sym}")
                                )
        return results

    @staticmethod
    def _rust_has_pub_visibility(node: ts.Node) -> bool:
        for child in node.children:
            if child.type == "visibility_modifier":
                return _node_text(child).strip() == "pub"
        return False

    @staticmethod
    def _is_rust_test_attribute(attr_item: ts.Node) -> bool:
        compact = re.sub(r"\s+", "", _node_text(attr_item))
        return bool(
            "cfg(test)" in compact
            or compact in {"#[test]", "#[tokio::test]", "#[async_std::test]"}
            or compact.endswith("::test]")
        )

    def _rust_has_inline_tests(self, root_node: ts.Node) -> bool:
        stack = [root_node]
        while stack:
            curr = stack.pop()
            if curr.type == "attribute_item" and self._is_rust_test_attribute(curr):
                return True
            stack.extend(c for c in curr.children if c.is_named)
        return False

    def _extract_c_cpp_interfaces(
        self,
        root_node: ts.Node,
        *,
        language: str,
        mod_name: str,
    ) -> list[tuple[str, str]]:
        results: list[tuple[str, str]] = []

        def _walk(node: ts.Node, ns_stack: list[str]) -> None:
            for child in node.children:
                if not child.is_named:
                    continue
                ctype = child.type

                if ctype == "namespace_definition":
                    ns_name_node = child.child_by_field_name("name")
                    next_ns = list(ns_stack)
                    if ns_name_node is not None:
                        ns_txt = _node_text(ns_name_node).strip()
                        if ns_txt:
                            next_ns.append(ns_txt)
                    body = child.child_by_field_name("body")
                    if body is not None:
                        _walk(body, next_ns)
                    continue

                if ctype == "template_declaration":
                    _walk(child, ns_stack)
                    continue

                if ctype in _C_CPP_CONTAINER_TYPES:
                    _walk(child, ns_stack)
                    continue

                if ctype == "function_definition":
                    if self._c_cpp_is_static(child):
                        continue
                    fn_name = self._extract_c_cpp_function_name(child)
                    if fn_name:
                        results.append((fn_name, self._qualify_c_cpp(mod_name, ns_stack, fn_name)))
                    continue

                if ctype == "declaration":
                    if self._c_cpp_is_static(child):
                        continue
                    for fn_name in self._extract_c_cpp_prototype_names(child):
                        results.append((fn_name, self._qualify_c_cpp(mod_name, ns_stack, fn_name)))
                    # Handle inline struct/enum definitions inside declarations (e.g. struct Foo { ... } x;)
                    for sub in child.children:
                        if sub.type in {"struct_specifier", "enum_specifier", "class_specifier"}:
                            sym = self._extract_tag_specifier_name(sub)
                            if sym:
                                results.append((sym, self._qualify_c_cpp(mod_name, ns_stack, sym)))
                    continue

                if ctype == "type_definition":
                    for sub in child.children:
                        if sub.type in {"struct_specifier", "enum_specifier", "class_specifier"}:
                            tag_sym = self._extract_tag_specifier_name(sub)
                            if tag_sym:
                                results.append(
                                    (tag_sym, self._qualify_c_cpp(mod_name, ns_stack, tag_sym))
                                )
                    for td_name in self._extract_typedef_names(child):
                        results.append((td_name, self._qualify_c_cpp(mod_name, ns_stack, td_name)))
                    continue

                if ctype == "alias_declaration" and language == "cpp":
                    name_node = child.child_by_field_name("name")
                    if name_node is not None:
                        alias_sym = _node_text(name_node).strip()
                        if alias_sym:
                            results.append(
                                (alias_sym, self._qualify_c_cpp(mod_name, ns_stack, alias_sym))
                            )
                    continue

                if ctype in {"struct_specifier", "enum_specifier"} or (
                    language == "cpp" and ctype == "class_specifier"
                ):
                    sym = self._extract_tag_specifier_name(child)
                    if sym:
                        results.append((sym, self._qualify_c_cpp(mod_name, ns_stack, sym)))

        _walk(root_node, [])
        return results

    @staticmethod
    def _qualify_c_cpp(mod_name: str, ns_stack: list[str], symbol: str) -> str:
        if ns_stack:
            return f"{'::'.join(ns_stack)}::{symbol}"
        return f"{mod_name}.{symbol}"

    @staticmethod
    def _c_cpp_is_static(node: ts.Node) -> bool:
        for child in node.children:
            if child.type == "storage_class_specifier" and _node_text(child).strip() == "static":
                return True
        return False

    @classmethod
    def _extract_c_cpp_function_name(cls, fn_def: ts.Node) -> str | None:
        decl = fn_def.child_by_field_name("declarator")
        if decl is None:
            return None
        fn_decl = cls._find_function_declarator(decl)
        if fn_decl is None:
            return None
        return cls._declarator_symbol_name(fn_decl.child_by_field_name("declarator"))

    @classmethod
    def _extract_c_cpp_prototype_names(cls, decl_node: ts.Node) -> list[str]:
        names: list[str] = []
        for idx, child in enumerate(decl_node.children):
            if decl_node.field_name_for_child(idx) != "declarator":
                continue
            fn_decl = cls._find_function_declarator(child)
            if fn_decl is None:
                continue
            sym = cls._declarator_symbol_name(fn_decl.child_by_field_name("declarator"))
            if sym:
                names.append(sym)
        return names

    @classmethod
    def _find_function_declarator(cls, node: ts.Node) -> ts.Node | None:
        if node.type == "function_declarator":
            return node
        inner = node.child_by_field_name("declarator")
        if inner is not None:
            return cls._find_function_declarator(inner)
        for child in node.children:
            if child.is_named and child.type in {
                "pointer_declarator",
                "reference_declarator",
                "parenthesized_declarator",
                "attributed_declarator",
                "function_declarator",
            }:
                found = cls._find_function_declarator(child)
                if found is not None:
                    return found
        return None

    @classmethod
    def _declarator_symbol_name(cls, node: ts.Node | None) -> str | None:
        if node is None:
            return None
        if node.type in {"identifier", "field_identifier", "type_identifier"}:
            txt = _node_text(node).strip()
            return txt or None
        if node.type == "qualified_identifier":
            txt = re.sub(r"\s+", "", _node_text(node))
            # Skip destructors such as Codec::~Codec
            if "~" in txt:
                return None
            return txt or None
        if node.type in {"destructor_name", "operator_name"}:
            return None
        inner = node.child_by_field_name("declarator")
        if inner is not None:
            return cls._declarator_symbol_name(inner)
        return None

    @staticmethod
    def _extract_tag_specifier_name(spec_node: ts.Node) -> str | None:
        body = spec_node.child_by_field_name("body")
        if body is None:
            return None
        name_node = spec_node.child_by_field_name("name")
        if name_node is None:
            return None
        sym = _node_text(name_node).strip()
        return sym or None

    @classmethod
    def _extract_typedef_names(cls, td_node: ts.Node) -> list[str]:
        names: list[str] = []
        for idx, child in enumerate(td_node.children):
            if td_node.field_name_for_child(idx) != "declarator":
                continue
            sym = cls._unwrap_typedef_declarator(child)
            if sym:
                names.append(sym)
        return names

    @classmethod
    def _unwrap_typedef_declarator(cls, node: ts.Node) -> str | None:
        if node.type in {"type_identifier", "identifier"}:
            txt = _node_text(node).strip()
            return txt or None
        inner = node.child_by_field_name("declarator")
        if inner is not None:
            return cls._unwrap_typedef_declarator(inner)
        for child in node.children:
            if child.is_named:
                res = cls._unwrap_typedef_declarator(child)
                if res:
                    return res
        return None

    @staticmethod
    def _extract_bash_interfaces(root_node: ts.Node, *, mod_name: str) -> list[tuple[str, str]]:
        results: list[tuple[str, str]] = []
        stack = [root_node]
        while stack:
            curr = stack.pop()
            if curr.type == "function_definition":
                name_node = curr.child_by_field_name("name")
                if name_node is None:
                    for ch in curr.children:
                        if ch.type == "word":
                            name_node = ch
                            break
                if name_node is not None:
                    sym = _node_text(name_node).strip()
                    if sym:
                        results.append((sym, f"{mod_name}.{sym}"))
            stack.extend(reversed([c for c in curr.children if c.is_named]))
        return results

    @staticmethod
    def _extract_perl_interfaces(root_node: ts.Node, *, mod_name: str) -> list[tuple[str, str]]:
        results: list[tuple[str, str]] = []
        current_pkg = ""
        stack = [root_node]
        while stack:
            curr = stack.pop()
            if curr.type == "package_statement":
                pkg_node = curr.child_by_field_name("name")
                if pkg_node is not None:
                    pkg_name = _node_text(pkg_node).strip()
                    if pkg_name:
                        current_pkg = pkg_name
                        results.append((pkg_name, pkg_name))
            elif curr.type == "subroutine_declaration_statement":
                sub_node = curr.child_by_field_name("name")
                if sub_node is not None:
                    sub_name = _node_text(sub_node).strip()
                    if sub_name:
                        qualified = (
                            f"{current_pkg}::{sub_name}"
                            if current_pkg
                            else f"{mod_name}.{sub_name}"
                        )
                        results.append((sub_name, qualified))
            stack.extend(reversed([c for c in curr.children if c.is_named]))
        return results

    # ------------------------------------------------------------------
    # Rust Dependency & Module Resolution
    # ------------------------------------------------------------------

    @staticmethod
    def _discover_cargo_crates(repo_root: Path) -> dict[str, str]:
        """Return mapping of crate relative dir ('' for repo root) -> normalized rust crate ident."""
        crates: dict[str, str] = {}
        for cargo_file in sorted(repo_root.rglob("Cargo.toml")):
            rel = cargo_file.relative_to(repo_root)
            if any(part in _IGNORED_PARTS for part in rel.parts):
                continue
            try:
                data = tomllib.loads(cargo_file.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            pkg_name = str((data.get("package") or {}).get("name", "")).strip()
            if pkg_name:
                rel_dir = "" if rel.parent == Path(".") else rel.parent.as_posix()
                crates[rel_dir] = pkg_name.replace("-", "_")
        return crates

    @staticmethod
    def _owning_cargo_crate(rel_posix: str, cargo_crates: dict[str, str]) -> tuple[str, str]:
        best_dir = ""
        best_ident = cargo_crates.get("", "")
        for crate_dir, ident in cargo_crates.items():
            if not crate_dir:
                continue
            if rel_posix.startswith(f"{crate_dir}/") and len(crate_dir) >= len(best_dir):
                best_dir = crate_dir
                best_ident = ident
        return best_dir, best_ident

    def _resolve_rust_references(
        self,
        *,
        rec: _ParsedFileRecord,
        file_urn_by_rel: dict[str, str],
        cargo_crates: dict[str, str],
        rust_symbol_to_modules: dict[tuple[str, str], list[str]],
    ) -> tuple[list[str], list[str]]:
        crate_dir, crate_ident = self._owning_cargo_crate(rec.rel_posix, cargo_crates)
        ident_to_crate_dir = {ident: cdir for cdir, ident in cargo_crates.items() if ident}
        prod_urns: list[str] = []
        test_urns: list[str] = []

        def _walk(container: ts.Node, in_cfg_test: bool) -> None:
            pending_test_attr = False
            for child in container.children:
                if not child.is_named:
                    continue
                if child.type == "attribute_item":
                    if self._is_rust_test_attribute(child):
                        pending_test_attr = True
                    continue

                item_in_test = in_cfg_test or pending_test_attr
                pending_test_attr = False
                bucket = test_urns if item_in_test else prod_urns

                if child.type == "mod_item":
                    body = child.child_by_field_name("body")
                    name_node = child.child_by_field_name("name")
                    if body is None and name_node is not None:
                        submod = _node_text(name_node).strip()
                        resolved = self._resolve_rust_mod_decl(
                            from_rel_posix=rec.rel_posix,
                            submod=submod,
                            file_urn_by_rel=file_urn_by_rel,
                        )
                        if resolved is not None:
                            bucket.append(resolved)
                    elif body is not None:
                        _walk(body, item_in_test)
                elif child.type == "use_declaration":
                    arg = child.child_by_field_name("argument")
                    if arg is not None:
                        for segs in self._expand_rust_use_tree(arg):
                            bucket.extend(
                                self._resolve_rust_use_path(
                                    segs=segs,
                                    from_rel_posix=rec.rel_posix,
                                    crate_dir=crate_dir,
                                    crate_ident=crate_ident,
                                    ident_to_crate_dir=ident_to_crate_dir,
                                    file_urn_by_rel=file_urn_by_rel,
                                    rust_symbol_to_modules=rust_symbol_to_modules,
                                )
                            )
                elif child.type in {"function_item", "impl_item", "block", "declaration_list"}:
                    _walk(child, item_in_test)

        _walk(rec.tree.root_node, False)
        return list(dict.fromkeys(prod_urns)), list(dict.fromkeys(test_urns))

    @classmethod
    def _expand_rust_use_tree(cls, node: ts.Node) -> list[list[str]]:
        ntype = node.type
        if ntype in {"identifier", "crate", "super", "self"}:
            txt = _node_text(node).strip()
            return [[txt]] if txt else []
        if ntype == "use_as_clause":
            path = node.child_by_field_name("path")
            return cls._expand_rust_use_tree(path) if path is not None else []
        if ntype == "use_wildcard":
            for ch in node.children:
                if ch.is_named:
                    return cls._expand_rust_use_tree(ch)
            return []
        if ntype == "scoped_identifier":
            path = node.child_by_field_name("path")
            name = node.child_by_field_name("name")
            if name is None:
                return []
            name_txt = _node_text(name).strip()
            if path is None:
                return [[name_txt]] if name_txt else []
            return [p + [name_txt] for p in cls._expand_rust_use_tree(path) if name_txt]
        if ntype == "use_list":
            merged: list[list[str]] = []
            for ch in node.children:
                if ch.is_named:
                    merged.extend(cls._expand_rust_use_tree(ch))
            return merged
        if ntype == "scoped_use_list":
            path = node.child_by_field_name("path")
            ulist = node.child_by_field_name("list")
            sub_paths = cls._expand_rust_use_tree(ulist) if ulist is not None else []
            if path is None:
                return sub_paths
            prefixes = cls._expand_rust_use_tree(path)
            return [p + s for p in prefixes for s in sub_paths]
        return []

    @staticmethod
    def _resolve_rust_mod_decl(
        *,
        from_rel_posix: str,
        submod: str,
        file_urn_by_rel: dict[str, str],
    ) -> str | None:
        if not submod:
            return None
        base_dir = posixpath.dirname(from_rel_posix)
        base_name = posixpath.basename(from_rel_posix)
        candidates: list[str] = []
        if base_name in {"lib.rs", "main.rs", "mod.rs"}:
            candidates.extend(
                [
                    posixpath.join(base_dir, f"{submod}.rs"),
                    posixpath.join(base_dir, submod, "mod.rs"),
                ]
            )
        else:
            stem = Path(base_name).stem
            candidates.extend(
                [
                    posixpath.join(base_dir, stem, f"{submod}.rs"),
                    posixpath.join(base_dir, stem, submod, "mod.rs"),
                    posixpath.join(base_dir, f"{submod}.rs"),
                    posixpath.join(base_dir, submod, "mod.rs"),
                ]
            )
        for cand in candidates:
            norm = posixpath.normpath(cand).lstrip("./")
            if norm in file_urn_by_rel:
                return file_urn_by_rel[norm]
        return None

    @classmethod
    def _resolve_rust_use_path(
        cls,
        *,
        segs: list[str],
        from_rel_posix: str,
        crate_dir: str,
        crate_ident: str,
        ident_to_crate_dir: dict[str, str],
        file_urn_by_rel: dict[str, str],
        rust_symbol_to_modules: dict[tuple[str, str], list[str]],
    ) -> list[str]:
        cleaned = [s.strip() for s in segs if s.strip() and s.strip() != "self"]
        if not cleaned and segs and segs[0] == "self":
            cleaned = ["self"]
        if not cleaned:
            return []

        head = segs[0].strip()
        target_crate_dir: str | None = None
        rest: list[str] = []
        is_external_crate_ref = False

        if head == "crate":
            target_crate_dir = crate_dir
            rest = [s.strip() for s in segs[1:] if s.strip() and s.strip() != "self"]
        elif head in ident_to_crate_dir or (crate_ident and head == crate_ident):
            target_crate_dir = ident_to_crate_dir.get(head, crate_dir)
            rest = [s.strip() for s in segs[1:] if s.strip() and s.strip() != "self"]
            is_external_crate_ref = True
        elif head == "self":
            target_crate_dir = crate_dir
            logical = cls._rust_logical_module_segments(from_rel_posix, crate_dir)
            rest = logical + [s.strip() for s in segs[1:] if s.strip() and s.strip() != "self"]
        elif head == "super":
            target_crate_dir = crate_dir
            logical = cls._rust_logical_module_segments(from_rel_posix, crate_dir)
            idx = 0
            while idx < len(segs) and segs[idx].strip() == "super":
                if logical:
                    logical.pop()
                idx += 1
            rest = logical + [s.strip() for s in segs[idx:] if s.strip() and s.strip() != "self"]
        else:
            # Relative module use in Rust 2015 / local submod import
            local_mod = cls._resolve_rust_mod_decl(
                from_rel_posix=from_rel_posix,
                submod=head,
                file_urn_by_rel=file_urn_by_rel,
            )
            return [local_mod] if local_mod else []

        src_root = f"{target_crate_dir}/src" if target_crate_dir else "src"
        matched: list[str] = []

        # Try longest module path prefix first under <crate>/src/
        for length in range(len(rest), 0, -1):
            sub_path = "/".join(rest[:length])
            for probe in (f"{src_root}/{sub_path}.rs", f"{src_root}/{sub_path}/mod.rs"):
                norm = posixpath.normpath(probe).lstrip("./")
                if norm in file_urn_by_rel:
                    matched.append(file_urn_by_rel[norm])
                    return matched

        # Fallback to crate entry point (lib.rs / main.rs) + re-exported symbol resolution
        for entry_name in ("lib.rs", "main.rs"):
            entry_probe = posixpath.normpath(f"{src_root}/{entry_name}").lstrip("./")
            if entry_probe in file_urn_by_rel and (is_external_crate_ref or len(rest) <= 1):
                matched.append(file_urn_by_rel[entry_probe])
                break

        if len(rest) == 1:
            sym = rest[0]
            for mod_urn in rust_symbol_to_modules.get((target_crate_dir or "", sym), []):
                if mod_urn not in matched:
                    matched.append(mod_urn)

        return matched

    @staticmethod
    def _rust_logical_module_segments(rel_posix: str, crate_dir: str) -> list[str]:
        src_prefix = f"{crate_dir}/src/" if crate_dir else "src/"
        sub = rel_posix[len(src_prefix) :] if rel_posix.startswith(src_prefix) else rel_posix
        parts = list(Path(sub).parts)
        if not parts:
            return []
        last = parts[-1]
        if last in {"lib.rs", "main.rs"}:
            return parts[:-1]
        if last == "mod.rs":
            return parts[:-1]
        parts[-1] = Path(last).stem
        return parts

    # ------------------------------------------------------------------
    # C & C++ Include & Header/Source Pairing Resolution
    # ------------------------------------------------------------------

    def _pair_c_cpp_headers_and_sources(
        self,
        *,
        parsed_records: list[_ParsedFileRecord],
        nodes: dict[str, dict[str, Any]],
        component_index: dict[str, str],
        edges: list[dict[str, Any]],
    ) -> dict[str, list[str]]:
        headers_by_stem: dict[str, list[_ParsedFileRecord]] = {}
        impls: list[_ParsedFileRecord] = []

        for rec in parsed_records:
            if rec.is_test or rec.language not in {"c", "cpp"}:
                continue
            ext = rec.rel.suffix.lower()
            if ext in _C_OR_CPP_HEADER_EXTS:
                headers_by_stem.setdefault(rec.rel.stem, []).append(rec)
            elif ext in _C_OR_CPP_IMPL_EXTS:
                impls.append(rec)

        header_to_impls: dict[str, list[str]] = {}
        for impl in impls:
            candidates = headers_by_stem.get(impl.rel.stem, [])
            if not candidates:
                continue
            chosen = self._select_matching_headers(impl, candidates)
            for hdr in chosen:
                header_to_impls.setdefault(hdr.urn, []).append(impl.urn)
                self._add_dep_or_test_edge(
                    src_urn=impl.urn,
                    target_urn=hdr.urn,
                    is_test=False,
                    nodes=nodes,
                    component_index=component_index,
                    edges=edges,
                )
        return header_to_impls

    @staticmethod
    def _select_matching_headers(
        impl: _ParsedFileRecord,
        candidates: list[_ParsedFileRecord],
    ) -> list[_ParsedFileRecord]:
        if len(candidates) == 1:
            return candidates
        same_dir = [h for h in candidates if h.rel.parent == impl.rel.parent]
        if same_dir:
            return same_dir

        def _strip_root(rel: Path) -> tuple[str, ...]:
            parts = rel.parts[:-1]
            if parts and parts[0] in {"src", "include"}:
                return parts[1:]
            return parts

        impl_sub = _strip_root(impl.rel)
        same_sub = [h for h in candidates if _strip_root(h.rel) == impl_sub]
        return same_sub or candidates

    @staticmethod
    def _resolve_c_cpp_includes(
        *,
        rec: _ParsedFileRecord,
        file_urn_by_rel: dict[str, str],
    ) -> list[str]:
        includes: list[str] = []
        stack = [rec.tree.root_node]
        while stack:
            curr = stack.pop()
            if curr.type == "preproc_include":
                path_node = curr.child_by_field_name("path")
                if path_node is not None:
                    raw = _node_text(path_node).strip()
                    if len(raw) >= 2 and raw[0] in {'"', "<"} and raw[-1] in {'"', ">"}:
                        includes.append(raw[1:-1].strip())
            stack.extend(reversed([c for c in curr.children if c.is_named]))

        base_dir = posixpath.dirname(rec.rel_posix)
        all_rels = list(file_urn_by_rel.keys())
        resolved: list[str] = []

        for inc in includes:
            if not inc:
                continue
            probes = [
                posixpath.join(base_dir, inc) if base_dir else inc,
                inc,
                f"include/{inc}",
                f"src/{inc}",
            ]
            hit_urn: str | None = None
            for probe in probes:
                norm = posixpath.normpath(probe).lstrip("./")
                if norm in file_urn_by_rel:
                    hit_urn = file_urn_by_rel[norm]
                    break
            if hit_urn is None:
                norm_inc = posixpath.normpath(inc).lstrip("./")
                suffix_matches = [
                    rel_k
                    for rel_k in all_rels
                    if rel_k == norm_inc or rel_k.endswith(f"/{norm_inc}")
                ]
                if len(suffix_matches) == 1:
                    hit_urn = file_urn_by_rel[suffix_matches[0]]
            if hit_urn is not None and hit_urn not in resolved:
                resolved.append(hit_urn)
        return resolved

    # ------------------------------------------------------------------
    # Bash `source` / `.` / Bats `load` Resolution
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_bash_sources(
        *,
        rec: _ParsedFileRecord,
        file_urn_by_rel: dict[str, str],
    ) -> list[str]:
        specs: list[tuple[str, str]] = []
        stack = [rec.tree.root_node]
        while stack:
            curr = stack.pop()
            if curr.type == "command":
                cmd_name_node = curr.child_by_field_name("name")
                cmd_name = _node_text(cmd_name_node).strip() if cmd_name_node is not None else ""
                if cmd_name in {"source", "."} or (
                    cmd_name == "load" and rec.rel.suffix.lower() == ".bats"
                ):
                    for idx, ch in enumerate(curr.children):
                        if curr.field_name_for_child(idx) == "argument":
                            arg_txt = _node_text(ch).strip()
                            if (
                                len(arg_txt) >= 2
                                and arg_txt[0] == arg_txt[-1]
                                and arg_txt[0] in {'"', "'"}
                            ):
                                arg_txt = arg_txt[1:-1].strip()
                            elif ch.type == "string":
                                arg_txt = arg_txt.strip('"')
                            if arg_txt and not arg_txt.startswith("-"):
                                specs.append((cmd_name, arg_txt))
                                break
            stack.extend(reversed([c for c in curr.children if c.is_named]))

        base_dir = posixpath.dirname(rec.rel_posix)
        resolved: list[str] = []
        for cmd_name, raw_spec in specs:
            cleaned = _SHELL_DYN_PREFIX_RE.sub("", raw_spec).strip()
            if not cleaned or cleaned.startswith("$"):
                continue
            raw_candidates = [
                posixpath.join(base_dir, cleaned) if base_dir else cleaned,
                cleaned,
            ]
            probes: list[str] = []
            for cand in raw_candidates:
                probes.append(cand)
                if cmd_name == "load" or not posixpath.splitext(cand)[1]:
                    probes.append(f"{cand}.bash")
                    probes.append(f"{cand}.sh")
            for probe in probes:
                norm = posixpath.normpath(probe).lstrip("./")
                if norm in file_urn_by_rel:
                    urn = file_urn_by_rel[norm]
                    if urn not in resolved:
                        resolved.append(urn)
                    break
        return resolved

    # ------------------------------------------------------------------
    # Perl `use` / `require` / `use_ok` Resolution
    # ------------------------------------------------------------------

    @classmethod
    def _resolve_perl_imports(
        cls,
        *,
        rec: _ParsedFileRecord,
        file_urn_by_rel: dict[str, str],
    ) -> list[str]:
        specs: list[str] = []
        stack = [rec.tree.root_node]
        while stack:
            curr = stack.pop()
            if curr.type == "use_statement":
                mod_node = curr.child_by_field_name("module")
                if mod_node is not None:
                    mod_txt = _node_text(mod_node).strip()
                    if mod_txt in {"parent", "base"}:
                        specs.extend(cls._extract_perl_string_or_qw_tokens(curr))
                    elif mod_txt and mod_txt not in _PERL_PRAGMAS and not mod_txt.startswith("v5"):
                        specs.append(mod_txt)
            elif curr.type == "require_expression":
                for ch in curr.children:
                    if not ch.is_named:
                        continue
                    if ch.type in {"bareword", "package"}:
                        specs.append(_node_text(ch).strip())
                    elif ch.type in {"string_literal", "interpolated_string_literal"}:
                        specs.extend(cls._extract_perl_string_or_qw_tokens(ch))
            elif curr.type == "function_call_expression":
                fn_node = curr.child_by_field_name("function")
                fn_txt = _node_text(fn_node).strip() if fn_node is not None else ""
                if fn_txt in {"use_ok", "require_ok"}:
                    args_node = curr.child_by_field_name("arguments")
                    if args_node is not None:
                        tokens = cls._extract_perl_string_or_qw_tokens(args_node)
                        if tokens:
                            specs.append(tokens[0])
            stack.extend(reversed([c for c in curr.children if c.is_named]))

        base_dir = posixpath.dirname(rec.rel_posix)
        normalized_rel_map = {
            "/".join(part.strip() for part in rel_k.split("/")): urn
            for rel_k, urn in file_urn_by_rel.items()
        }

        resolved: list[str] = []
        for spec in specs:
            cleaned = spec.strip().strip("'\"")
            if not cleaned or cleaned in _PERL_PRAGMAS:
                continue
            mod_rel = (
                cleaned.replace("::", "/") + ".pm"
                if "::" in cleaned or not cleaned.endswith((".pm", ".pl"))
                else cleaned
            )
            probes = [
                f"lib/{mod_rel}",
                mod_rel,
                posixpath.join(base_dir, mod_rel) if base_dir else mod_rel,
                posixpath.join(base_dir, "..", "lib", mod_rel) if base_dir else f"lib/{mod_rel}",
            ]
            hit_urn: str | None = None
            for probe in probes:
                norm = posixpath.normpath(probe).lstrip("./")
                if norm in file_urn_by_rel:
                    hit_urn = file_urn_by_rel[norm]
                    break
                if norm in normalized_rel_map:
                    hit_urn = normalized_rel_map[norm]
                    break
            if hit_urn is None:
                norm_mod = posixpath.normpath(mod_rel).lstrip("./")
                matches = [
                    urn
                    for norm_rel, urn in normalized_rel_map.items()
                    if norm_rel == norm_mod or norm_rel.endswith(f"/{norm_mod}")
                ]
                if len(matches) == 1:
                    hit_urn = matches[0]
            if hit_urn is not None and hit_urn not in resolved:
                resolved.append(hit_urn)
        return resolved

    @staticmethod
    def _extract_perl_string_or_qw_tokens(node: ts.Node) -> list[str]:
        tokens: list[str] = []
        if node.type in {"string_literal", "interpolated_string_literal", "quoted_word_list"}:
            for ch in node.children:
                if ch.type == "string_content":
                    for piece in _node_text(ch).split():
                        if piece:
                            tokens.append(piece.strip("'\""))
            return tokens
        for ch in node.children:
            if ch.is_named:
                tokens.extend(TreeSitterTopologyExtractor._extract_perl_string_or_qw_tokens(ch))
        return tokens
