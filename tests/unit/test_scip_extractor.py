"""Unit tests for IMP-GRA-03: ScipTopologyExtractor, zero-dep loader, non-destructive merge & CLI."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from control_plane.cli import build_parser
from control_plane.domain.errors import ControlPlaneError
from control_plane.domain.ontology import RelationshipType
from control_plane.domain.urns import build_urn
from control_plane.memory.extractors.scip_extractor import (
    SCIP_ROLE_DEFINITION,
    SCIP_ROLE_IMPORT,
    SCIP_ROLE_TEST,
    ScipTopologyExtractor,
    load_scip_index,
)
from control_plane.memory.topology_sync import TopologySyncWorker


def _sample_scip_payload() -> dict[str, Any]:
    return {
        "metadata": {
            "version": 0,
            "toolInfo": {"name": "scip-python", "version": "0.6.0"},
            "projectRoot": "file:///repo",
            "textDocumentEncoding": 1,
        },
        "documents": [
            {
                "relativePath": "src/pkg/core.py",
                "language": "python",
                "symbols": [
                    {
                        "symbol": "scip-python python demo 1.0 pkg/core/compute().",
                        "displayName": "compute",
                    },
                    {
                        "symbol": "scip-python python demo 1.0 pkg/core/BaseService#",
                        "displayName": "BaseService",
                    },
                ],
                "occurrences": [
                    {
                        "range": [1, 4, 1, 11],
                        "enclosingRange": [1, 0, 5, 16],
                        "symbol": "scip-python python demo 1.0 pkg/core/compute().",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    # Missing SymbolInformation entry (known scip-python @dataclass / forward-ref case)
                    {
                        "range": [7, 6, 7, 15],
                        "enclosingRange": [7, 0, 10, 20],
                        "symbol": "scip-python python demo 1.0 pkg/core/ConfigDto#",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    # Document-scoped local symbol in core.py
                    {
                        "range": [2, 4, 2, 10],
                        "enclosingRange": [2, 4, 2, 18],
                        "symbol": "local 0",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    # External stdlib symbol reference (should be skipped & counted)
                    {
                        "range": [3, 8, 3, 12],
                        "enclosingRange": [3, 8, 3, 12],
                        "symbol": "scip-python python stdlib 3.12 json/dumps().",
                        "symbolRoles": 0,
                    },
                ],
            },
            {
                "relativePath": "./src/pkg/service.py",
                "language": "python",
                "symbols": [
                    {
                        "symbol": "scip-python python demo 1.0 pkg/service/run_job().",
                        "displayName": "run_job",
                    },
                    {
                        "symbol": "scip-python python demo 1.0 pkg/service/ImplService#",
                        "displayName": "ImplService",
                        "relationships": [
                            {
                                "symbol": "scip-python python demo 1.0 pkg/core/BaseService#",
                                "isImplementation": True,
                            },
                            {
                                "symbol": "scip-python python stdlib 3.12 typing/Protocol#",
                                "isImplementation": True,
                            },
                        ],
                    },
                ],
                "occurrences": [
                    # Import of core.compute
                    {
                        "range": [0, 20, 0, 27],
                        "symbol": "scip-python python demo 1.0 pkg/core/compute().",
                        "symbolRoles": SCIP_ROLE_IMPORT,
                    },
                    {
                        "range": [3, 4, 3, 11],
                        "enclosingRange": [3, 0, 8, 20],
                        "symbol": "scip-python python demo 1.0 pkg/service/run_job().",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    # Cross-file call inside run_job() -> core.compute()
                    {
                        "range": [5, 11, 5, 18],
                        "enclosingRange": [5, 11, 5, 18],
                        "symbol": "scip-python python demo 1.0 pkg/core/compute().",
                        "symbolRoles": 0,
                    },
                    # Same local ID in a different file (must NOT collide or emit cross-file edge)
                    {
                        "range": [4, 4, 4, 9],
                        "enclosingRange": [4, 4, 4, 15],
                        "symbol": "local 0",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    {
                        "range": [6, 4, 6, 9],
                        "symbol": "local 0",
                        "symbolRoles": 0,
                    },
                    # Standalone top-level reference with NO enclosing caller (must NOT fabricate edge)
                    {
                        "range": [20, 0, 20, 7],
                        "symbol": "scip-python python demo 1.0 pkg/core/compute().",
                        "symbolRoles": 0,
                    },
                ],
            },
            {
                "relativePath": "checks/verify_core.py",
                "language": "python",
                "symbols": [
                    {
                        "symbol": "scip-python python demo 1.0 checks/verify_core/check_compute().",
                        "displayName": "check_compute",
                    }
                ],
                "occurrences": [
                    # Non-standard test directory flagged purely via SCIP_ROLE_TEST (0x20)
                    {
                        "range": [2, 4, 2, 17],
                        "enclosingRange": [2, 0, 5, 20],
                        "symbol": "scip-python python demo 1.0 checks/verify_core/check_compute().",
                        "symbolRoles": SCIP_ROLE_DEFINITION | SCIP_ROLE_TEST,
                    },
                    {
                        "range": [3, 11, 3, 18],
                        "enclosingRange": [3, 11, 3, 18],
                        "symbol": "scip-python python demo 1.0 pkg/core/compute().",
                        "symbolRoles": 0,
                    },
                ],
            },
        ],
    }


def test_scip_extractor_resolves_calls_tested_by_and_handles_missing_symbol_info(tmp_path: Path) -> None:
    index_path = tmp_path / "index.scip.json"
    index_path.write_text(json.dumps(_sample_scip_payload()), encoding="utf-8")

    extractor = ScipTopologyExtractor(index_path)
    assert extractor.detect(tmp_path) is True

    repo_urn = build_urn(org="o", domain="d", team="t", entity_type="repository", natural_key="repo:demo")
    extracted, diag = extractor.extract_with_diagnostics(
        tmp_path,
        repo_urn=repo_urn,
        repo_name="demo",
        org="o",
        domain="d",
        team="t",
    )

    assert diag.symbols_indexed >= 5
    assert diag.skipped_external >= 2
    assert diag.unresolved_symbols == 1
    assert any("ConfigDto" in w for w in diag.warnings)

    def urn(etype: str, nkey: str) -> str:
        return build_urn(org="o", domain="d", team="t", entity_type=etype, natural_key=nkey)

    core_mod = urn("module", "module:demo:src/pkg/core.py")
    svc_mod = urn("module", "module:demo:src/pkg/service.py")
    compute_iface = urn("interface", "interface:demo:src/pkg/core.py:compute")
    run_job_iface = urn("interface", "interface:demo:src/pkg/service.py:run_job")
    impl_iface = urn("interface", "interface:demo:src/pkg/service.py:ImplService")
    base_iface = urn("interface", "interface:demo:src/pkg/core.py:BaseService")
    test_node = urn("test", "test:demo:checks/verify_core.py")

    # Missing SymbolInformation dataclass still indexed cleanly
    assert urn("interface", "interface:demo:src/pkg/core.py:ConfigDto") in extracted.nodes
    # Local symbol must NOT become a global Interface node
    assert not any("local_0" in n.get("name", "") for n in extracted.nodes.values())
    # SCIP_ROLE_TEST flags checks/verify_core.py as Test even outside tests/
    assert extracted.nodes[test_node]["label"] == "Test"

    # Cross-file CALLS edge (run_job -> compute) with SCIP metadata
    calls_edges = [
        e
        for e in extracted.edges
        if e["rel"] == RelationshipType.CALLS.value
        and e["from_id"] == run_job_iface
        and e["to_id"] == compute_iface
    ]
    assert len(calls_edges) == 1
    assert calls_edges[0]["props"]["extractor"] == "scip"
    assert calls_edges[0]["props"]["precision"] == "compiler_verified"

    # Cross-file module DEPENDS_ON edge (service.py -> core.py)
    dep_edges = [
        e
        for e in extracted.edges
        if e["rel"] == RelationshipType.DEPENDS_ON.value
        and e["from_id"] == svc_mod
        and e["to_id"] == core_mod
    ]
    assert len(dep_edges) >= 1
    assert dep_edges[0]["props"]["extractor"] == "scip"

    # SymbolInformation.relationships emitted as DEPENDS_ON with relation_kind=implementation
    impl_edges = [
        e
        for e in extracted.edges
        if e["rel"] == RelationshipType.DEPENDS_ON.value
        and e["from_id"] == impl_iface
        and e["to_id"] == base_iface
    ]
    assert len(impl_edges) == 1
    assert impl_edges[0]["props"]["relation_kind"] == "implementation"

    # TESTED_BY edge direction strictly (target)-[:TESTED_BY]->(test)
    tested_edges = [
        e
        for e in extracted.edges
        if e["rel"] == RelationshipType.TESTED_BY.value
        and e["to_id"] == test_node
        and e["from_id"] in {compute_iface, core_mod}
    ]
    assert {e["from_id"] for e in tested_edges} == {compute_iface, core_mod}
    # Standalone reference with no caller produces zero fabricated CALLS from svc_mod
    assert not any(
        e["rel"] == RelationshipType.CALLS.value and e["from_id"] == svc_mod
        for e in extracted.edges
    )


def test_load_scip_index_rejects_path_traversal_and_absolute_paths(tmp_path: Path) -> None:
    for bad in ("../escape.py", "/etc/passwd", "src/../../outside.py", ""):
        p = tmp_path / "bad.scip.json"
        p.write_text(json.dumps({"documents": [{"relativePath": bad}]}), encoding="utf-8")
        with pytest.raises(ControlPlaneError) as exc_info:
            load_scip_index(p)
        assert exc_info.value.code == "INVALID_SCIP_PATH"


def test_load_scip_index_binary_cli_and_missing_decoder_error(tmp_path: Path) -> None:
    bin_path = tmp_path / "index.scip"
    bin_path.write_bytes(b"\x08\x01")

    # Fallback error when neither `scip` CLI nor `scip_pb2` is available
    with (
        patch("control_plane.memory.extractors.scip_extractor.shutil.which", return_value=None),
        pytest.raises(ControlPlaneError) as exc_info,
    ):
        load_scip_index(bin_path)
    assert exc_info.value.code == "SCIP_DECODER_UNAVAILABLE"
    assert "scip print --json" in str(exc_info.value)

    # CLI subprocess path (shell=False)
    fake_proc = subprocess.CompletedProcess(
        args=["scip", "print", "--json", str(bin_path)],
        returncode=0,
        stdout=json.dumps({"documents": [{"relative_path": "src/a.py"}]}),
        stderr="",
    )
    with (
        patch("control_plane.memory.extractors.scip_extractor.shutil.which", return_value="/usr/local/bin/scip"),
        patch("control_plane.memory.extractors.scip_extractor.subprocess.run", return_value=fake_proc) as mock_run,
    ):
        loaded = load_scip_index(bin_path)
    assert loaded.documents[0].relative_path == "src/a.py"
    assert mock_run.call_args.kwargs["shell"] is False


class _CaptureNeo4jProvider:
    def __init__(self) -> None:
        self.nodes: list[dict[str, Any]] = []
        self.edges: list[dict[str, Any]] = []

    def upsert_topology_batch(
        self,
        *,
        repo_urn: str,
        nodes: list[dict[str, Any]],
        edges: list[dict[str, Any]],
        prune_missing_modules: bool = True,
    ) -> dict[str, int]:
        self.nodes = list(nodes)
        self.edges = list(edges)
        return {"nodes": len(nodes), "edges": len(edges)}


def test_topology_sync_merges_scip_non_destructively_and_preserves_props(tmp_path: Path) -> None:
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "core.py").write_text("def compute(x):\n    return x + 1\n", encoding="utf-8")
    (tmp_path / "src" / "pkg" / "service.py").write_text(
        "from pkg.core import compute\n\ndef run_job(x):\n    return compute(x)\n",
        encoding="utf-8",
    )
    # Extra module absent from partial SCIP index (must be preserved!)
    (tmp_path / "src" / "pkg" / "legacy.py").write_text("def old_helper():\n    return 0\n", encoding="utf-8")

    partial_scip = tmp_path / "partial.scip.json"
    partial_scip.write_text(json.dumps(_sample_scip_payload()), encoding="utf-8")

    provider = _CaptureNeo4jProvider()
    worker = TopologySyncWorker(provider)  # type: ignore[arg-type]
    summary = worker.sync_repository(
        tmp_path,
        org="test-org",
        repo_name="demo",
        scip_index_path=partial_scip,
    )

    assert summary.scip_edges_added >= 1
    assert any("ConfigDto" in w for w in summary.scip_warnings)

    file_paths = {n.get("file_path") for n in provider.nodes}
    assert "src/pkg/legacy.py" in file_paths  # Baseline node preserved!

    svc_urn = build_urn(
        org="test-org",
        domain="software-engineering",
        team="core-platform",
        entity_type="module",
        natural_key="module:demo:src/pkg/service.py",
    )
    core_urn = build_urn(
        org="test-org",
        domain="software-engineering",
        team="core-platform",
        entity_type="module",
        natural_key="module:demo:src/pkg/core.py",
    )
    # Colliding baseline DEPENDS_ON edge must retain SCIP props after _dedupe_edges!
    matching_dep = [
        e
        for e in provider.edges
        if e["from_id"] == svc_urn
        and e["to_id"] == core_urn
        and e["rel"] == RelationshipType.DEPENDS_ON.value
    ]
    assert len(matching_dep) == 1
    assert matching_dep[0]["props"]["extractor"] == "scip"
    assert matching_dep[0]["props"]["precision"] == "compiler_verified"


def test_cli_topology_sync_parses_scip_index_flag() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "topology",
            "sync",
            "--repo-dir",
            "/tmp/demo",
            "--org",
            "my-org",
            "--scip-index",
            "/tmp/index.scip.json",
        ]
    )
    assert args.command == "topology"
    assert args.topology_command == "sync"
    assert args.org == "my-org"
    assert args.scip_index == Path("/tmp/index.scip.json")


def test_scip_extractor_disambiguates_colliding_same_file_methods_without_breaking_top_level(
    tmp_path: Path,
) -> None:
    payload: dict[str, Any] = {
        "metadata": {
            "version": 0,
            "toolInfo": {"name": "scip-python", "version": "0.6.0"},
            "projectRoot": "file:///repo",
            "textDocumentEncoding": 1,
        },
        "documents": [
            {
                "relativePath": "src/pkg/widgets.py",
                "language": "python",
                "symbols": [
                    {
                        "symbol": "scip-python python demo 1.0 pkg/widgets/Foo#",
                        "displayName": "Foo",
                    },
                    {
                        "symbol": "scip-python python demo 1.0 pkg/widgets/Foo#reset().",
                        "displayName": "reset",
                        "enclosingSymbol": "scip-python python demo 1.0 pkg/widgets/Foo#",
                    },
                    {
                        "symbol": "scip-python python demo 1.0 pkg/widgets/Bar#",
                        "displayName": "Bar",
                    },
                    {
                        "symbol": "scip-python python demo 1.0 pkg/widgets/Bar#reset().",
                        "displayName": "reset",
                        # Intentionally omit enclosingSymbol to verify descriptor-parent fallback
                    },
                    {
                        "symbol": "scip-python python demo 1.0 pkg/widgets/helper().",
                        "displayName": "helper",
                    },
                    {
                        "symbol": "scip-python python demo 1.0 pkg/widgets/caller().",
                        "displayName": "caller",
                    },
                ],
                "occurrences": [
                    {
                        "range": [0, 6, 0, 9],
                        "enclosingRange": [0, 0, 4, 10],
                        "symbol": "scip-python python demo 1.0 pkg/widgets/Foo#",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    {
                        "range": [1, 8, 1, 13],
                        "enclosingRange": [1, 4, 3, 12],
                        "symbol": "scip-python python demo 1.0 pkg/widgets/Foo#reset().",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    {
                        "range": [6, 6, 6, 9],
                        "enclosingRange": [6, 0, 10, 10],
                        "symbol": "scip-python python demo 1.0 pkg/widgets/Bar#",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    {
                        "range": [7, 8, 7, 13],
                        "enclosingRange": [7, 4, 9, 12],
                        "symbol": "scip-python python demo 1.0 pkg/widgets/Bar#reset().",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    {
                        "range": [12, 4, 12, 10],
                        "enclosingRange": [12, 0, 13, 12],
                        "symbol": "scip-python python demo 1.0 pkg/widgets/helper().",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    {
                        "range": [15, 4, 15, 10],
                        "enclosingRange": [15, 0, 18, 20],
                        "symbol": "scip-python python demo 1.0 pkg/widgets/caller().",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    {
                        "range": [16, 8, 16, 13],
                        "enclosingRange": [16, 8, 16, 13],
                        "symbol": "scip-python python demo 1.0 pkg/widgets/Bar#reset().",
                        "symbolRoles": 0,
                    },
                ],
            }
        ],
    }
    index_path = tmp_path / "widgets.scip.json"
    index_path.write_text(json.dumps(payload), encoding="utf-8")

    repo_urn = build_urn(org="o", domain="d", team="t", entity_type="repository", natural_key="repo:demo")
    extracted, _diag = ScipTopologyExtractor(index_path).extract_with_diagnostics(
        tmp_path,
        repo_urn=repo_urn,
        repo_name="demo",
        org="o",
        domain="d",
        team="t",
    )

    def urn(etype: str, nkey: str) -> str:
        return build_urn(org="o", domain="d", team="t", entity_type=etype, natural_key=nkey)

    mod_urn = urn("module", "module:demo:src/pkg/widgets.py")
    foo_reset = urn("interface", "interface:demo:src/pkg/widgets.py:Foo.reset")
    bar_reset = urn("interface", "interface:demo:src/pkg/widgets.py:Bar.reset")
    helper_urn = urn("interface", "interface:demo:src/pkg/widgets.py:helper")
    caller_urn = urn("interface", "interface:demo:src/pkg/widgets.py:caller")

    assert foo_reset != bar_reset
    assert foo_reset in extracted.nodes
    assert bar_reset in extracted.nodes
    assert extracted.nodes[foo_reset]["symbol_name"] == "pkg.widgets.Foo.reset"
    assert extracted.nodes[bar_reset]["symbol_name"] == "pkg.widgets.Bar.reset"
    assert extracted.nodes[foo_reset]["name"] == "reset"
    assert extracted.nodes[bar_reset]["name"] == "reset"

    # Unique top-level symbol keeps baseline AST URN untouched
    assert helper_urn in extracted.nodes
    assert extracted.nodes[helper_urn]["symbol_name"] == "pkg.widgets.helper"

    # Module EXPOSES both disambiguated methods
    exposed = {
        e["to_id"]
        for e in extracted.edges
        if e["from_id"] == mod_urn and e["rel"] == RelationshipType.EXPOSES.value
    }
    assert {foo_reset, bar_reset, helper_urn, caller_urn}.issubset(exposed)

    # CALLS edge from caller() targets Bar.reset strictly (not Foo.reset)
    call_targets = [
        e["to_id"]
        for e in extracted.edges
        if e["from_id"] == caller_urn and e["rel"] == RelationshipType.CALLS.value
    ]
    assert call_targets == [bar_reset]
