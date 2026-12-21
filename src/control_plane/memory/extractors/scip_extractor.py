"""Optional compiler-verified SCIP TopologyExtractor (IMP-GRA-03, ADR-013, ADR-019)."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import shutil
import subprocess
from pathlib import Path, PureWindowsPath
from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from control_plane.domain.errors import ControlPlaneError
from control_plane.domain.ontology import NodeLabel, RelationshipType
from control_plane.domain.urns import build_urn
from control_plane.memory.extractors.base import ExtractedTopology

SCIP_ROLE_DEFINITION = 0x1
SCIP_ROLE_IMPORT = 0x2
SCIP_ROLE_TEST = 0x20

_SCIP_DEFAULT_FILENAMES = ("index.scip.json", "index.scip")
_DESCRIPTOR_TOKEN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:\(\))?[#.\/]?$")


class ScipToolInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = ""
    version: str = ""
    arguments: list[str] = Field(default_factory=list)


class ScipMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    version: int | str = 0
    tool_info: ScipToolInfo = Field(
        default_factory=ScipToolInfo,
        validation_alias=AliasChoices("toolInfo", "tool_info"),
    )
    project_root: str = Field(
        default="",
        validation_alias=AliasChoices("projectRoot", "project_root"),
    )
    text_document_encoding: int | str = Field(
        default=1,
        validation_alias=AliasChoices("textDocumentEncoding", "text_document_encoding"),
    )


class ScipRelationship(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    symbol: str
    is_reference: bool = Field(
        default=False,
        validation_alias=AliasChoices("isReference", "is_reference"),
    )
    is_implementation: bool = Field(
        default=False,
        validation_alias=AliasChoices("isImplementation", "is_implementation"),
    )
    is_type_definition: bool = Field(
        default=False,
        validation_alias=AliasChoices("isTypeDefinition", "is_type_definition"),
    )
    is_definition: bool = Field(
        default=False,
        validation_alias=AliasChoices("isDefinition", "is_definition"),
    )


class ScipSymbolInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    symbol: str
    documentation: list[str] = Field(default_factory=list)
    relationships: list[ScipRelationship] = Field(default_factory=list)
    kind: int | str = 0
    display_name: str = Field(
        default="",
        validation_alias=AliasChoices("displayName", "display_name"),
    )
    enclosing_symbol: str = Field(
        default="",
        validation_alias=AliasChoices("enclosingSymbol", "enclosing_symbol"),
    )
    signature_documentation: dict[str, Any] | None = Field(
        default=None,
        validation_alias=AliasChoices("signatureDocumentation", "signature_documentation"),
    )


class ScipOccurrence(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    range: list[int] = Field(default_factory=list)
    symbol: str = ""
    symbol_roles: int = Field(
        default=0,
        validation_alias=AliasChoices("symbolRoles", "symbol_roles"),
    )
    enclosing_range: list[int] = Field(
        default_factory=list,
        validation_alias=AliasChoices("enclosingRange", "enclosing_range"),
    )
    enclosing_symbol: str = Field(
        default="",
        validation_alias=AliasChoices("enclosingSymbol", "enclosing_symbol"),
    )
    syntax_kind: int | str = Field(
        default=0,
        validation_alias=AliasChoices("syntaxKind", "syntax_kind"),
    )
    override_documentation: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("overrideDocumentation", "override_documentation"),
    )
    diagnostics: list[dict[str, Any]] = Field(default_factory=list)


class ScipDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    relative_path: str = Field(
        validation_alias=AliasChoices("relativePath", "relative_path"),
    )
    language: str = ""
    text: str | None = None
    occurrences: list[ScipOccurrence] = Field(default_factory=list)
    symbols: list[ScipSymbolInfo] = Field(default_factory=list)
    position_encoding: int | str = Field(
        default=1,
        validation_alias=AliasChoices("positionEncoding", "position_encoding"),
    )


class ScipIndexData(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    metadata: ScipMetadata = Field(default_factory=ScipMetadata)
    documents: list[ScipDocument] = Field(default_factory=list)
    external_symbols: list[ScipSymbolInfo] = Field(
        default_factory=list,
        validation_alias=AliasChoices("externalSymbols", "external_symbols"),
    )


class ScipExtractionDiagnostics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbols_indexed: int = 0
    edges_emitted: int = 0
    skipped_external: int = 0
    unresolved_symbols: int = 0
    warnings: list[str] = Field(default_factory=list)


def normalize_scip_relative_path(raw_path: str) -> str:
    """Normalize SCIP document path to canonical POSIX and reject absolute/traversal paths."""
    if not raw_path or not raw_path.strip():
        raise ControlPlaneError(
            "SCIP document relative_path must not be empty",
            code="INVALID_SCIP_PATH",
        )
    candidate = raw_path.strip().replace("\\", "/")
    if candidate.startswith("/") or PureWindowsPath(raw_path.strip()).is_absolute():
        raise ControlPlaneError(
            f"SCIP document path must be relative, got {raw_path!r}",
            code="INVALID_SCIP_PATH",
        )
    if re.match(r"^[A-Za-z]:", candidate):
        raise ControlPlaneError(
            f"SCIP document path must not include a drive prefix: {raw_path!r}",
            code="INVALID_SCIP_PATH",
        )
    normalized = posixpath.normpath(candidate)
    if normalized in {"", ".", ".."} or normalized.startswith("../") or "/../" in normalized:
        raise ControlPlaneError(
            f"SCIP document path traversal rejected: {raw_path!r}",
            code="INVALID_SCIP_PATH",
        )
    if normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _validate_and_normalize_index(data: dict[str, Any]) -> ScipIndexData:
    index = ScipIndexData.model_validate(data)
    normalized_docs: list[ScipDocument] = []
    for doc in index.documents:
        clean_path = normalize_scip_relative_path(doc.relative_path)
        normalized_docs.append(doc.model_copy(update={"relative_path": clean_path}))
    return index.model_copy(update={"documents": normalized_docs})


def load_scip_index(index_path: str | Path) -> ScipIndexData:
    """Load a SCIP index from `.scip.json`/`.json`, or binary `.scip` via CLI or optional `scip_pb2`."""
    path = Path(index_path).expanduser().resolve()
    if not path.is_file():
        raise ControlPlaneError(
            f"SCIP index file not found: {path}",
            code="SCIP_INDEX_NOT_FOUND",
        )

    lower_name = path.name.lower()
    if lower_name.endswith(".json"):
        try:
            raw_json = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ControlPlaneError(
                f"Invalid SCIP JSON in {path}: {exc}",
                code="INVALID_SCIP_JSON",
            ) from exc
        if not isinstance(raw_json, dict):
            raise ControlPlaneError(
                f"SCIP JSON root must be an object in {path}",
                code="INVALID_SCIP_JSON",
            )
        return _validate_and_normalize_index(raw_json)

    scip_bin = shutil.which("scip")
    if scip_bin:
        proc = subprocess.run(
            [scip_bin, "print", "--json", str(path)],
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise ControlPlaneError(
                f"scip CLI failed to decode {path}: {proc.stderr.strip() or proc.stdout.strip()}",
                code="SCIP_CLI_ERROR",
            )
        try:
            raw_json = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise ControlPlaneError(
                f"scip CLI emitted invalid JSON for {path}: {exc}",
                code="INVALID_SCIP_JSON",
            ) from exc
        return _validate_and_normalize_index(raw_json)

    try:
        import scip_pb2  # type: ignore[import-not-found]
        from google.protobuf.json_format import MessageToDict  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ControlPlaneError(
            f"Cannot decode binary SCIP file {path}: neither 'scip' CLI nor 'google.protobuf' + 'scip_pb2' is available. "
            "Export JSON via 'scip print --json <index.scip> > index.scip.json' or install the 'scip' CLI.",
            code="SCIP_DECODER_UNAVAILABLE",
        ) from exc

    pb_index = scip_pb2.Index()
    pb_index.ParseFromString(path.read_bytes())
    raw_dict = MessageToDict(pb_index, preserving_proto_field_name=True)
    return _validate_and_normalize_index(raw_dict)


def _normalize_range(raw: list[int]) -> tuple[int, int, int, int] | None:
    if len(raw) == 3:
        line, sc, ec = raw
        return (line, sc, line, ec)
    if len(raw) == 4:
        sl, sc, el, ec = raw
        return (sl, sc, el, ec)
    return None


def _range_contains(
    outer: tuple[int, int, int, int],
    inner: tuple[int, int, int, int],
) -> bool:
    return (outer[0], outer[1]) <= (inner[0], inner[1]) and (inner[2], inner[3]) <= (
        outer[2],
        outer[3],
    )


def _range_span_key(rng: tuple[int, int, int, int]) -> tuple[int, int]:
    return (rng[2] - rng[0], rng[3] - rng[1])


def _is_local_symbol(symbol: str) -> bool:
    return symbol.startswith("local ")


def _is_test_path(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    name = parts[-1]
    if parts[0] in {"test", "tests", "t"}:
        return True
    if "__tests__" in parts:
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return True
    return name.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx", ".bats", ".t"))


def _module_name_from_path(rel_posix: str) -> str:
    parts = rel_posix.split("/")
    if parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
    filename = parts[-1]
    if filename == "__init__.py":
        parts = parts[:-1]
    elif "." in filename:
        parts[-1] = filename.rsplit(".", 1)[0]
    return ".".join(parts) or "root"


def _component_name_from_path(rel_posix: str) -> str:
    parts = rel_posix.split("/")
    if parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
    if len(parts) > 1:
        return parts[0]
    return parts[0].rsplit(".", 1)[0]


def _derive_symbol_name(symbol: str, sym_info: ScipSymbolInfo | None) -> str:
    if sym_info is not None and sym_info.display_name.strip():
        return sym_info.display_name.strip()
    if _is_local_symbol(symbol):
        return symbol.replace(" ", "_")
    # Strip trailing descriptor markers like '.', '#', '().'
    tail = symbol.rstrip()
    parts = [p for p in re.split(r"[ /]+", tail) if p]
    descriptor = parts[-1] if parts else tail
    descriptor = descriptor.strip("`")
    tokens = [t for t in re.split(r"[#/]", descriptor) if t]
    leaf = tokens[-1] if tokens else descriptor
    leaf = re.sub(r"\(\)\.?$", "", leaf).rstrip(".")
    match = _DESCRIPTOR_TOKEN_RE.search(leaf)
    return match.group(1) if match else (leaf or symbol)


def _extract_parent_descriptor_token(symbol: str) -> str | None:
    """Extract the penultimate SCIP descriptor token (owner/type) when disambiguating collisions."""
    parts = symbol.split()
    if not parts:
        return None
    descriptor = parts[-1].strip("`")
    tokens = [t for t in re.split(r"[#/]", descriptor) if t]
    if len(tokens) < 2:
        return None
    parent = re.sub(r"\(\)\.?$", "", tokens[-2]).rstrip(".")
    return parent or None


def _resolve_qualified_symbol_name(
    symbol: str,
    *,
    base_name: str,
    enclosing_symbol: str,
    name_counts: dict[str, int],
    doc_symbol_info: dict[tuple[str, str], ScipSymbolInfo],
    rel_posix: str,
    claimed_names: set[str],
) -> str:
    """Keep top-level unique symbols unchanged for AST merge compatibility; qualify scoped/colliding symbols."""
    if not enclosing_symbol and name_counts.get(base_name, 0) <= 1:
        candidate = base_name
    else:
        if enclosing_symbol:
            owner = _derive_symbol_name(
                enclosing_symbol,
                doc_symbol_info.get((rel_posix, enclosing_symbol)),
            )
        else:
            owner = _extract_parent_descriptor_token(symbol) or ""
        candidate = f"{owner}.{base_name}" if owner else base_name

    if candidate in claimed_names:
        digest = hashlib.sha256(symbol.encode("utf-8")).hexdigest()[:8]
        candidate = f"{candidate}_{digest}"
    claimed_names.add(candidate)
    return candidate


def _scip_edge_props(relation_kind: str) -> dict[str, str]:
    return {
        "extractor": "scip",
        "precision": "compiler_verified",
        "relation_kind": relation_kind,
    }


class ScipTopologyExtractor:
    """Optional compiler-verified SCIP extractor producing factual CALLS/DEPENDS_ON/TESTED_BY edges."""

    def __init__(self, index_path: str | Path | None = None) -> None:
        self._index_path = Path(index_path) if index_path is not None else None
        self.last_diagnostics: ScipExtractionDiagnostics | None = None

    @property
    def extractor_id(self) -> str:
        return "scip"

    def _resolve_index_path(self, repo_root: Path) -> Path | None:
        if self._index_path is not None:
            return self._index_path
        for name in _SCIP_DEFAULT_FILENAMES:
            candidate = repo_root / name
            if candidate.is_file():
                return candidate
        return None

    def detect(self, repo_root: Path) -> bool:
        path = self._resolve_index_path(repo_root)
        return path is not None and path.is_file()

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
        topo, _diag = self.extract_with_diagnostics(
            repo_root,
            repo_urn=repo_urn,
            repo_name=repo_name,
            org=org,
            domain=domain,
            team=team,
        )
        return topo

    def extract_with_diagnostics(
        self,
        repo_root: Path,
        *,
        repo_urn: str,
        repo_name: str,
        org: str,
        domain: str,
        team: str,
    ) -> tuple[ExtractedTopology, ScipExtractionDiagnostics]:
        index_path = self._resolve_index_path(repo_root)
        if index_path is None:
            diag = ScipExtractionDiagnostics(warnings=["No SCIP index path configured or found"])
            self.last_diagnostics = diag
            return ExtractedTopology(), diag

        index = load_scip_index(index_path)
        return self.extract_from_index(
            index,
            repo_urn=repo_urn,
            repo_name=repo_name,
            org=org,
            domain=domain,
            team=team,
        )

    def extract_from_index(
        self,
        index: ScipIndexData,
        *,
        repo_urn: str,
        repo_name: str,
        org: str,
        domain: str,
        team: str,
    ) -> tuple[ExtractedTopology, ScipExtractionDiagnostics]:
        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []
        components: dict[str, str] = {}
        warnings: list[str] = []

        doc_mod_urns: dict[str, str] = {}
        doc_is_test: dict[str, bool] = {}
        doc_symbol_info: dict[tuple[str, str], ScipSymbolInfo] = {}
        # Global repo-scoped symbol -> (urn, mod_urn, rel_posix, is_test)
        global_symbols: dict[str, tuple[str, str, str, bool]] = {}
        # Document-scoped local symbol -> (doc_mod_urn, rel_posix, is_test)
        local_symbols: dict[tuple[str, str], tuple[str, str, bool]] = {}
        # Per-document definition ranges for deterministic enclosing caller resolution
        doc_def_ranges: dict[str, list[tuple[tuple[int, int, int, int], str]]] = {}
        external_symbol_set = {ext.symbol for ext in index.external_symbols if ext.symbol}

        # Pass 1: Build document nodes (Module / Test / Component) & symbol tables
        for doc in index.documents:
            rel_posix = normalize_scip_relative_path(doc.relative_path)
            has_test_role = any(bool(occ.symbol_roles & SCIP_ROLE_TEST) for occ in doc.occurrences)
            is_test = _is_test_path(rel_posix) or has_test_role
            doc_is_test[rel_posix] = is_test

            if is_test:
                mod_urn = build_urn(
                    org=org,
                    domain=domain,
                    team=team,
                    entity_type="test",
                    natural_key=f"test:{repo_name}:{rel_posix}",
                )
                stem = rel_posix.rsplit("/", 1)[-1].rsplit(".", 1)[0]
                nodes[mod_urn] = {
                    "id": mod_urn,
                    "label": NodeLabel.TEST.value,
                    "name": stem,
                    "file_path": rel_posix,
                    "repository": repo_name,
                }
                edges.append(
                    {
                        "from_id": repo_urn,
                        "rel": RelationshipType.CONTAINS.value,
                        "to_id": mod_urn,
                        "props": _scip_edge_props("contains"),
                    }
                )
            else:
                comp_name = _component_name_from_path(rel_posix)
                comp_urn = components.get(comp_name)
                if comp_urn is None:
                    comp_urn = build_urn(
                        org=org,
                        domain=domain,
                        team=team,
                        entity_type="component",
                        natural_key=f"component:{repo_name}:{comp_name}",
                    )
                    components[comp_name] = comp_urn
                    comp_path = rel_posix.rsplit("/", 1)[0] if "/" in rel_posix else "."
                    nodes[comp_urn] = {
                        "id": comp_urn,
                        "label": NodeLabel.COMPONENT.value,
                        "name": comp_name,
                        "file_path": comp_path,
                        "repository": repo_name,
                    }
                    edges.append(
                        {
                            "from_id": repo_urn,
                            "rel": RelationshipType.CONTAINS.value,
                            "to_id": comp_urn,
                            "props": _scip_edge_props("contains"),
                        }
                    )

                mod_urn = build_urn(
                    org=org,
                    domain=domain,
                    team=team,
                    entity_type="module",
                    natural_key=f"module:{repo_name}:{rel_posix}",
                )
                nodes[mod_urn] = {
                    "id": mod_urn,
                    "label": NodeLabel.MODULE.value,
                    "name": _module_name_from_path(rel_posix),
                    "file_path": rel_posix,
                    "component": comp_name,
                    "repository": repo_name,
                }
                edges.append(
                    {
                        "from_id": comp_urn,
                        "rel": RelationshipType.CONTAINS.value,
                        "to_id": mod_urn,
                        "props": _scip_edge_props("contains"),
                    }
                )

            doc_mod_urns[rel_posix] = mod_urn
            for sym_info in doc.symbols:
                if sym_info.symbol:
                    doc_symbol_info[(rel_posix, sym_info.symbol)] = sym_info

            def_ranges: list[tuple[tuple[int, int, int, int], str]] = []
            # Pre-scan distinct repo-local global SCIP symbols in this document for collision disambiguation
            doc_base_names: dict[str, str] = {}
            doc_enclosing: dict[str, str] = {}
            name_counts: dict[str, int] = {}
            claimed_names: set[str] = set()
            if not is_test:
                for occ in doc.occurrences:
                    sym = occ.symbol
                    if (
                        not sym
                        or not (occ.symbol_roles & SCIP_ROLE_DEFINITION)
                        or _is_local_symbol(sym)
                        or sym in global_symbols
                    ):
                        continue
                    sym_info = doc_symbol_info.get((rel_posix, sym))
                    if sym not in doc_base_names:
                        base_name = _derive_symbol_name(sym, sym_info)
                        doc_base_names[sym] = base_name
                        name_counts[base_name] = name_counts.get(base_name, 0) + 1
                    if sym not in doc_enclosing:
                        encl_candidate = (
                            sym_info.enclosing_symbol.strip()
                            if sym_info is not None and sym_info.enclosing_symbol.strip()
                            else occ.enclosing_symbol.strip()
                        )
                        if encl_candidate:
                            doc_enclosing[sym] = encl_candidate
                for sym_info in doc.symbols:
                    sym = sym_info.symbol
                    if (
                        not sym
                        or _is_local_symbol(sym)
                        or sym in global_symbols
                        or sym in external_symbol_set
                    ):
                        continue
                    if sym not in doc_base_names:
                        base_name = _derive_symbol_name(sym, sym_info)
                        doc_base_names[sym] = base_name
                        name_counts[base_name] = name_counts.get(base_name, 0) + 1
                    if sym not in doc_enclosing and sym_info.enclosing_symbol.strip():
                        doc_enclosing[sym] = sym_info.enclosing_symbol.strip()

            mod_name = _module_name_from_path(rel_posix)
            for occ in doc.occurrences:
                if not occ.symbol or not (occ.symbol_roles & SCIP_ROLE_DEFINITION):
                    continue
                if _is_local_symbol(occ.symbol):
                    local_symbols[(rel_posix, occ.symbol)] = (mod_urn, rel_posix, is_test)
                    encl = _normalize_range(occ.enclosing_range)
                    if encl is not None:
                        def_ranges.append((encl, occ.symbol))
                    continue

                if occ.symbol in global_symbols:
                    encl = _normalize_range(occ.enclosing_range)
                    if encl is not None:
                        def_ranges.append((encl, occ.symbol))
                    continue

                sym_info = doc_symbol_info.get((rel_posix, occ.symbol))
                if sym_info is None:
                    warnings.append(
                        f"Missing SymbolInformation for definition {occ.symbol!r} in {rel_posix}"
                    )
                sym_name = doc_base_names.get(occ.symbol) or _derive_symbol_name(occ.symbol, sym_info)
                sym_is_test = is_test or bool(occ.symbol_roles & SCIP_ROLE_TEST)
                if is_test:
                    sym_urn = mod_urn
                else:
                    qualified_name = _resolve_qualified_symbol_name(
                        occ.symbol,
                        base_name=sym_name,
                        enclosing_symbol=doc_enclosing.get(occ.symbol, ""),
                        name_counts=name_counts,
                        doc_symbol_info=doc_symbol_info,
                        rel_posix=rel_posix,
                        claimed_names=claimed_names,
                    )
                    sym_urn = build_urn(
                        org=org,
                        domain=domain,
                        team=team,
                        entity_type="interface",
                        natural_key=f"interface:{repo_name}:{rel_posix}:{qualified_name}",
                    )
                    nodes[sym_urn] = {
                        "id": sym_urn,
                        "label": NodeLabel.INTERFACE.value,
                        "name": sym_name,
                        "symbol_name": f"{mod_name}.{qualified_name}",
                        "file_path": rel_posix,
                        "repository": repo_name,
                    }
                    edges.append(
                        {
                            "from_id": mod_urn,
                            "rel": RelationshipType.EXPOSES.value,
                            "to_id": sym_urn,
                            "props": _scip_edge_props("definition"),
                        }
                    )

                global_symbols[occ.symbol] = (sym_urn, mod_urn, rel_posix, sym_is_test)
                encl = _normalize_range(occ.enclosing_range)
                if encl is not None:
                    def_ranges.append((encl, occ.symbol))

            # Fallback: index repo-local symbols declared in doc.symbols[] even if no Definition occurrence was emitted
            for sym_info in doc.symbols:
                sym = sym_info.symbol
                if not sym or _is_local_symbol(sym) or sym in global_symbols or sym in external_symbol_set:
                    continue
                sym_name = doc_base_names.get(sym) or _derive_symbol_name(sym, sym_info)
                if is_test:
                    sym_urn = mod_urn
                else:
                    qualified_name = _resolve_qualified_symbol_name(
                        sym,
                        base_name=sym_name,
                        enclosing_symbol=doc_enclosing.get(sym, ""),
                        name_counts=name_counts,
                        doc_symbol_info=doc_symbol_info,
                        rel_posix=rel_posix,
                        claimed_names=claimed_names,
                    )
                    sym_urn = build_urn(
                        org=org,
                        domain=domain,
                        team=team,
                        entity_type="interface",
                        natural_key=f"interface:{repo_name}:{rel_posix}:{qualified_name}",
                    )
                    nodes[sym_urn] = {
                        "id": sym_urn,
                        "label": NodeLabel.INTERFACE.value,
                        "name": sym_name,
                        "symbol_name": f"{mod_name}.{qualified_name}",
                        "file_path": rel_posix,
                        "repository": repo_name,
                    }
                    edges.append(
                        {
                            "from_id": mod_urn,
                            "rel": RelationshipType.EXPOSES.value,
                            "to_id": sym_urn,
                            "props": _scip_edge_props("symbol_info"),
                        }
                    )
                global_symbols[sym] = (sym_urn, mod_urn, rel_posix, is_test)

            doc_def_ranges[rel_posix] = def_ranges

        # Pass 2: Factual edges from SymbolInformation.relationships and reference Occurrences
        skipped_external = 0
        unresolved_symbols = 0
        emitted_edges = 0

        for doc in index.documents:
            rel_posix = doc.relative_path
            src_mod_urn = doc_mod_urns[rel_posix]
            is_test_doc = doc_is_test[rel_posix]
            def_ranges = doc_def_ranges[rel_posix]

            # 2a. SymbolInformation.relationships (using existing RelationshipType.DEPENDS_ON)
            for sym_info in doc.symbols:
                if not sym_info.symbol or _is_local_symbol(sym_info.symbol):
                    continue
                src_entry = global_symbols.get(sym_info.symbol)
                src_urn = src_entry[0] if src_entry is not None else src_mod_urn
                for rel_item in sym_info.relationships:
                    if not rel_item.symbol:
                        continue
                    if _is_local_symbol(rel_item.symbol):
                        if (rel_posix, rel_item.symbol) not in local_symbols:
                            skipped_external += 1
                        continue
                    target_entry = global_symbols.get(rel_item.symbol)
                    if target_entry is None:
                        skipped_external += 1
                        continue
                    target_urn = target_entry[0]
                    if src_urn == target_urn:
                        continue
                    rel_kind = (
                        "implementation"
                        if rel_item.is_implementation
                        else (
                            "type_definition"
                            if rel_item.is_type_definition
                            else ("reference" if rel_item.is_reference else "relationship")
                        )
                    )
                    edges.append(
                        {
                            "from_id": src_urn,
                            "rel": RelationshipType.DEPENDS_ON.value,
                            "to_id": target_urn,
                            "props": _scip_edge_props(rel_kind),
                        }
                    )
                    emitted_edges += 1

            # 2b. Reference occurrences
            for occ in doc.occurrences:
                if not occ.symbol or (occ.symbol_roles & SCIP_ROLE_DEFINITION):
                    continue

                if _is_local_symbol(occ.symbol):
                    # Document-scoped local symbol: never collide across files, skip cross-graph edge
                    if (rel_posix, occ.symbol) not in local_symbols:
                        skipped_external += 1
                    continue

                target_entry = global_symbols.get(occ.symbol)
                if target_entry is None:
                    skipped_external += 1
                    continue
                target_urn, target_mod_urn, _target_path, _target_is_test = target_entry

                # Pure Import reference -> module-level DEPENDS_ON (or TESTED_BY)
                if occ.symbol_roles & SCIP_ROLE_IMPORT:
                    if src_mod_urn != target_mod_urn:
                        if is_test_doc:
                            edges.append(
                                {
                                    "from_id": target_mod_urn,
                                    "rel": RelationshipType.TESTED_BY.value,
                                    "to_id": src_mod_urn,
                                    "props": _scip_edge_props("import"),
                                }
                            )
                        else:
                            edges.append(
                                {
                                    "from_id": src_mod_urn,
                                    "rel": RelationshipType.DEPENDS_ON.value,
                                    "to_id": target_mod_urn,
                                    "props": _scip_edge_props("import"),
                                }
                            )
                        emitted_edges += 1
                    continue

                # Non-import reference: require deterministic enclosing caller
                caller_sym = occ.enclosing_symbol.strip() if occ.enclosing_symbol else ""
                if not caller_sym:
                    ref_rng = _normalize_range(occ.enclosing_range) or _normalize_range(occ.range)
                    if ref_rng is not None:
                        candidates = [
                            (outer, sym)
                            for outer, sym in def_ranges
                            if _range_contains(outer, ref_rng) and sym != occ.symbol
                        ]
                        if candidates:
                            candidates.sort(key=lambda item: _range_span_key(item[0]))
                            caller_sym = candidates[0][1]

                if not caller_sym:
                    unresolved_symbols += 1
                    continue

                if _is_local_symbol(caller_sym):
                    if (rel_posix, caller_sym) not in local_symbols:
                        unresolved_symbols += 1
                        continue
                    caller_urn = src_mod_urn
                    caller_is_test = is_test_doc
                else:
                    caller_entry = global_symbols.get(caller_sym)
                    if caller_entry is None:
                        unresolved_symbols += 1
                        continue
                    caller_urn, _c_mod, _c_path, caller_is_test = caller_entry

                if caller_urn == target_urn:
                    continue

                if is_test_doc or caller_is_test:
                    edges.append(
                        {
                            "from_id": target_urn,
                            "rel": RelationshipType.TESTED_BY.value,
                            "to_id": src_mod_urn,
                            "props": _scip_edge_props("test_reference"),
                        }
                    )
                    emitted_edges += 1
                    if target_urn != target_mod_urn:
                        edges.append(
                            {
                                "from_id": target_mod_urn,
                                "rel": RelationshipType.TESTED_BY.value,
                                "to_id": src_mod_urn,
                                "props": _scip_edge_props("test_reference"),
                            }
                        )
                        emitted_edges += 1
                else:
                    edges.append(
                        {
                            "from_id": caller_urn,
                            "rel": RelationshipType.CALLS.value,
                            "to_id": target_urn,
                            "props": _scip_edge_props("reference"),
                        }
                    )
                    emitted_edges += 1
                    if src_mod_urn != target_mod_urn:
                        edges.append(
                            {
                                "from_id": src_mod_urn,
                                "rel": RelationshipType.DEPENDS_ON.value,
                                "to_id": target_mod_urn,
                                "props": _scip_edge_props("cross_file_call"),
                            }
                        )
                        emitted_edges += 1

        diag = ScipExtractionDiagnostics(
            symbols_indexed=len(global_symbols),
            edges_emitted=emitted_edges,
            skipped_external=skipped_external,
            unresolved_symbols=unresolved_symbols,
            warnings=warnings,
        )
        self.last_diagnostics = diag
        return (
            ExtractedTopology(
                nodes=nodes,
                edges=edges,
                components=sorted(components.keys()),
            ),
            diag,
        )
