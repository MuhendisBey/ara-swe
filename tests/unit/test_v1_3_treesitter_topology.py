"""Unit tests for V1.3: Polyglot TreeSitterTopologyExtractor, Manifest Dependencies, and Overlay Simulation (ADR-019)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from control_plane.domain import NodeLabel, RelationshipType
from control_plane.memory.extractors import (
    ExtractedTopology,
    TreeSitterTopologyExtractor,
    build_default_extractor_registry,
)
from control_plane.memory.topology_sync import TopologySyncWorker
from control_plane.retrieval.overlay_simulator import (
    EphemeralOverlaySimulator,
    GraphEdgeSnapshot,
    GraphNodeSnapshot,
    ScenarioDelta,
    SubgraphSnapshot,
)

REPO_URN = "urn:kfabric:acme:eng:core:repository:01ARZ3NDEKTSV4RRFFQ69G5FAV"


def _to_subgraph(extracted: ExtractedTopology) -> SubgraphSnapshot:
    snap_nodes: dict[str, GraphNodeSnapshot] = {}
    for urn, props in extracted.nodes.items():
        snap_nodes[urn] = GraphNodeSnapshot(
            urn=urn,
            label=props["label"],
            name=props["name"],
            file_path=props.get("file_path"),
            symbol_name=props.get("symbol_name"),
            properties=props,
        )
    snap_edges = [
        GraphEdgeSnapshot(
            from_urn=edge["from_id"],
            rel_type=edge["rel"],
            to_urn=edge["to_id"],
        )
        for edge in extracted.edges
        if edge["from_id"] in snap_nodes and edge["to_id"] in snap_nodes
    ]
    return SubgraphSnapshot(nodes=snap_nodes, edges=snap_edges)


def _edge_triples_by_file_or_name(extracted: ExtractedTopology) -> set[tuple[str, str, str]]:
    triples: set[tuple[str, str, str]] = set()
    for edge in extracted.edges:
        src = extracted.nodes.get(edge["from_id"])
        dst = extracted.nodes.get(edge["to_id"])
        if src is None or dst is None:
            continue
        triples.add((src["name"], edge["rel"], dst["name"]))
        src_fp = src.get("file_path")
        dst_fp = dst.get("file_path")
        if src_fp and dst_fp:
            triples.add((src_fp, edge["rel"], dst_fp))
    return triples


def _nodes_by_label(extracted: ExtractedTopology, label: NodeLabel) -> list[dict[str, Any]]:
    return [n for n in extracted.nodes.values() if n["label"] == label.value]


def test_extractor_contract_detection_and_ignored_directories(tmp_path: Path) -> None:
    ex = TreeSitterTopologyExtractor()
    assert ex.extractor_id == "treesitter_polyglot"
    assert ex.SUPPORTED_LANGUAGES == ("rust", "c", "cpp", "bash", "perl")

    empty_repo = tmp_path / "empty"
    empty_repo.mkdir()
    # Files inside ignored directories must NOT trigger detection or extraction
    for ignored in (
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
    ):
        ign_dir = empty_repo / ignored
        ign_dir.mkdir(parents=True)
        (ign_dir / "ignored.rs").write_text("pub fn ghost() {}\n", encoding="utf-8")
    assert ex.detect(empty_repo) is False

    # Manifest-only detection works for Cargo.toml, CMakeLists.txt, and cpanfile
    for idx, manifest in enumerate(("Cargo.toml", "CMakeLists.txt", "cpanfile")):
        m_repo = tmp_path / f"manifest_{idx}"
        m_repo.mkdir()
        (m_repo / manifest).write_text("# manifest\n", encoding="utf-8")
        assert ex.detect(m_repo) is True


def test_rust_topology_interfaces_use_mod_and_inline_tests(tmp_path: Path) -> None:
    repo = tmp_path / "telemetry-core"
    (repo / "src" / "engine").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "Cargo.toml").write_text(
        '[package]\nname = "telemetry-core"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (repo / "src" / "lib.rs").write_text(
        """
        pub mod engine;
        pub struct CoreConfig {
            pub workers: usize,
        }
        fn private_bootstrap() {}

        #[cfg(test)]
        mod tests {
            use super::*;

            #[test]
            fn inline_config_smoke() {
                let _c = CoreConfig { workers: 2 };
            }
        }
        """,
        encoding="utf-8",
    )
    (repo / "src" / "engine.rs").write_text(
        """
        pub mod worker;
        use crate::CoreConfig;

        pub trait Runner {
            fn step(&self) -> bool;
        }
        pub enum EngineMode {
            Realtime,
            Batch,
        }
        pub type EngineResult<T> = Result<T, String>;
        pub const MAX_BATCH: usize = 64;

        pub fn start_engine(_cfg: &CoreConfig) -> EngineMode {
            EngineMode::Realtime
        }

        fn internal_tick() {}
        """,
        encoding="utf-8",
    )
    (repo / "src" / "engine" / "worker.rs").write_text(
        """
        use super::{start_engine, EngineMode};

        pub fn spawn_worker() -> EngineMode {
            let _ = start_engine;
            EngineMode::Batch
        }
        """,
        encoding="utf-8",
    )
    (repo / "tests" / "engine_test.rs").write_text(
        """
        use telemetry_core::engine::start_engine;
        use telemetry_core::CoreConfig;

        #[test]
        fn integration_starts_engine() {
            let cfg = CoreConfig { workers: 4 };
            let _ = start_engine(&cfg);
        }
        """,
        encoding="utf-8",
    )

    ex = TreeSitterTopologyExtractor()
    assert ex.detect(repo) is True
    extracted = ex.extract(
        repo,
        repo_urn=REPO_URN,
        repo_name="telemetry-core",
        org="acme",
        domain="eng",
        team="core",
    )

    modules = {m["file_path"]: m for m in _nodes_by_label(extracted, NodeLabel.MODULE)}
    assert set(modules.keys()) == {"src/lib.rs", "src/engine.rs", "src/engine/worker.rs"}
    assert all(m["language"] == "rust" for m in modules.values())

    ifaces = {i["name"] for i in _nodes_by_label(extracted, NodeLabel.INTERFACE)}
    assert {
        "engine",
        "CoreConfig",
        "worker",
        "Runner",
        "EngineMode",
        "EngineResult",
        "MAX_BATCH",
        "start_engine",
        "spawn_worker",
    } <= ifaces
    assert "private_bootstrap" not in ifaces
    assert "internal_tick" not in ifaces
    assert "inline_config_smoke" not in ifaces

    tests = {t["name"]: t for t in _nodes_by_label(extracted, NodeLabel.TEST)}
    assert "engine_test" in tests
    assert tests["engine_test"]["file_path"] == "tests/engine_test.rs"
    assert "lib#inline" in tests
    assert tests["lib#inline"]["file_path"] == "src/lib.rs"

    triples = _edge_triples_by_file_or_name(extracted)
    assert ("src/lib.rs", RelationshipType.DEPENDS_ON.value, "src/engine.rs") in triples
    assert ("src/engine.rs", RelationshipType.DEPENDS_ON.value, "src/lib.rs") in triples
    assert ("src/engine.rs", RelationshipType.DEPENDS_ON.value, "src/engine/worker.rs") in triples
    assert ("src/engine/worker.rs", RelationshipType.DEPENDS_ON.value, "src/engine.rs") in triples
    assert ("engine", RelationshipType.TESTED_BY.value, "engine_test") in triples
    assert ("lib", RelationshipType.TESTED_BY.value, "lib#inline") in triples


def test_c_topology_headers_typedefs_and_header_source_test_propagation(tmp_path: Path) -> None:
    repo = tmp_path / "c-packet"
    (repo / "include").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "include" / "packet.h").write_text(
        """
        #ifndef PACKET_H
        #define PACKET_H

        typedef struct {
            int magic;
            int length;
        } PacketHeader;

        struct PacketBuffer {
            unsigned char *data;
        };

        enum PacketStatus {
            PKT_OK = 0,
            PKT_BAD = 1
        };

        int packet_validate(const PacketHeader *hdr);

        #endif
        """,
        encoding="utf-8",
    )
    (repo / "src" / "packet.c").write_text(
        """
        #include "packet.h"

        static int check_magic(int m) {
            return m == 0x42;
        }

        int packet_validate(const PacketHeader *hdr) {
            return hdr != 0 && check_magic(hdr->magic);
        }
        """,
        encoding="utf-8",
    )
    (repo / "tests" / "packet_test.c").write_text(
        """
        #include "packet.h"

        int main(void) {
            PacketHeader h = {0x42, 16};
            return packet_validate(&h) ? 0 : 1;
        }
        """,
        encoding="utf-8",
    )

    extracted = TreeSitterTopologyExtractor().extract(
        repo,
        repo_urn=REPO_URN,
        repo_name="c-packet",
        org="acme",
        domain="eng",
        team="core",
    )

    modules = {m["file_path"]: m for m in _nodes_by_label(extracted, NodeLabel.MODULE)}
    assert modules["include/packet.h"]["language"] == "c"
    assert modules["src/packet.c"]["language"] == "c"

    ifaces = {i["name"] for i in _nodes_by_label(extracted, NodeLabel.INTERFACE)}
    assert {"PacketHeader", "PacketBuffer", "PacketStatus", "packet_validate"} <= ifaces
    assert "check_magic" not in ifaces

    triples = _edge_triples_by_file_or_name(extracted)
    assert ("src/packet.c", RelationshipType.DEPENDS_ON.value, "include/packet.h") in triples
    assert ("include/packet.h", RelationshipType.TESTED_BY.value, "tests/packet_test.c") in triples
    # Same-stem C implementation inherits TESTED_BY from its paired header
    assert ("src/packet.c", RelationshipType.TESTED_BY.value, "tests/packet_test.c") in triples


def test_cpp_topology_header_classification_classes_and_includes(tmp_path: Path) -> None:
    repo = tmp_path / "cpp-media"
    (repo / "include").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "include" / "codec.hpp").write_text(
        """
        #pragma once
        namespace media {
            enum class PixelFmt { YUV420, RGB24 };
            struct FrameMeta { int width; int height; };
            class VideoCodec {
            public:
                int encode(const FrameMeta& meta);
            };
            int default_bitrate(PixelFmt fmt);
        }
        """,
        encoding="utf-8",
    )
    # .h paired with .cpp must be classified as "cpp"
    (repo / "include" / "pipeline.h").write_text(
        """
        #ifndef PIPELINE_H
        #define PIPELINE_H
        #include "codec.hpp"
        namespace media {
            class TranscodePipeline {
            public:
                int process();
            };
        }
        #endif
        """,
        encoding="utf-8",
    )
    (repo / "src" / "codec.cpp").write_text(
        """
        #include "codec.hpp"
        static int clamp_internal(int x) { return x > 0 ? x : 0; }
        namespace media {
            int default_bitrate(PixelFmt fmt) {
                return clamp_internal(fmt == PixelFmt::RGB24 ? 8000 : 4000);
            }
        }
        """,
        encoding="utf-8",
    )
    (repo / "src" / "pipeline.cpp").write_text(
        """
        #include "pipeline.h"
        #include "codec.hpp"
        namespace media {
            int TranscodePipeline::process() { return default_bitrate(PixelFmt::YUV420); }
        }
        """,
        encoding="utf-8",
    )
    (repo / "tests" / "codec_test.cpp").write_text(
        """
        #include "codec.hpp"
        int main() {
            return media::default_bitrate(media::PixelFmt::YUV420) == 4000 ? 0 : 1;
        }
        """,
        encoding="utf-8",
    )

    extracted = TreeSitterTopologyExtractor().extract(
        repo,
        repo_urn=REPO_URN,
        repo_name="cpp-media",
        org="acme",
        domain="eng",
        team="core",
    )

    modules = {m["file_path"]: m for m in _nodes_by_label(extracted, NodeLabel.MODULE)}
    assert modules["include/pipeline.h"]["language"] == "cpp"
    assert modules["include/codec.hpp"]["language"] == "cpp"
    assert modules["src/codec.cpp"]["language"] == "cpp"

    ifaces = {i["name"] for i in _nodes_by_label(extracted, NodeLabel.INTERFACE)}
    assert {"PixelFmt", "FrameMeta", "VideoCodec", "TranscodePipeline", "default_bitrate"} <= ifaces
    assert "clamp_internal" not in ifaces

    triples = _edge_triples_by_file_or_name(extracted)
    assert ("src/pipeline.cpp", RelationshipType.DEPENDS_ON.value, "include/pipeline.h") in triples
    assert ("src/pipeline.cpp", RelationshipType.DEPENDS_ON.value, "include/codec.hpp") in triples
    assert ("pipeline", RelationshipType.DEPENDS_ON.value, "codec") in triples
    assert ("src/codec.cpp", RelationshipType.TESTED_BY.value, "tests/codec_test.cpp") in triples


def test_bash_and_perl_topology_extraction(tmp_path: Path) -> None:
    repo = tmp_path / "ops-toolkit"
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "lib" / "Audit").mkdir(parents=True)
    (repo / "t").mkdir(parents=True)

    (repo / "scripts" / "lib.sh").write_text(
        """#!/usr/bin/env bash
        log_event() {
            echo "$1"
        }
        function verify_env {
            return 0
        }
        """,
        encoding="utf-8",
    )
    (repo / "scripts" / "deploy.sh").write_text(
        """#!/usr/bin/env bash
        source "$(dirname "$0")/lib.sh"
        run_rollout() {
            log_event "deploying"
        }
        """,
        encoding="utf-8",
    )
    (repo / "tests" / "deploy.bats").write_text(
        """#!/usr/bin/env bats
        load "../scripts/lib"
        @test "verify_env succeeds" {
            run verify_env
        }
        """,
        encoding="utf-8",
    )
    (repo / "tests" / "test_deploy.sh").write_text(
        """#!/usr/bin/env bash
        . ./scripts/deploy.sh
        run_rollout
        """,
        encoding="utf-8",
    )

    (repo / "cpanfile").write_text("requires 'JSON::PP';\n", encoding="utf-8")
    (repo / "lib" / "Audit" / "Formatter.pm").write_text(
        """
        package Audit::Formatter;
        use strict;
        sub format_entry {
            my ($msg) = @_;
            return "[AUDIT] $msg";
        }
        1;
        """,
        encoding="utf-8",
    )
    (repo / "lib" / "Audit" / "Log.pm").write_text(
        """
        package Audit::Log;
        use strict;
        use warnings;
        use Audit::Formatter;
        sub record_audit {
            my ($msg) = @_;
            return Audit::Formatter::format_entry($msg);
        }
        1;
        """,
        encoding="utf-8",
    )
    (repo / "t" / "log.t").write_text(
        """
        use strict;
        use Test::More;
        use Audit::Log;
        ok(Audit::Log::record_audit("boot"));
        done_testing();
        """,
        encoding="utf-8",
    )

    extracted = TreeSitterTopologyExtractor().extract(
        repo,
        repo_urn=REPO_URN,
        repo_name="ops-toolkit",
        org="acme",
        domain="eng",
        team="core",
    )

    modules = {m["file_path"]: m for m in _nodes_by_label(extracted, NodeLabel.MODULE)}
    assert modules["scripts/lib.sh"]["language"] == "bash"
    assert modules["scripts/deploy.sh"]["language"] == "bash"
    assert modules["lib/Audit/Formatter.pm"]["language"] == "perl"
    assert modules["lib/Audit/Log.pm"]["language"] == "perl"

    ifaces = {i["name"] for i in _nodes_by_label(extracted, NodeLabel.INTERFACE)}
    assert {"log_event", "verify_env", "run_rollout"} <= ifaces
    assert {"Audit::Formatter", "format_entry", "Audit::Log", "record_audit"} <= ifaces

    triples = _edge_triples_by_file_or_name(extracted)
    assert ("scripts/deploy.sh", RelationshipType.DEPENDS_ON.value, "scripts/lib.sh") in triples
    assert ("scripts/lib.sh", RelationshipType.TESTED_BY.value, "tests/deploy.bats") in triples
    assert ("scripts/deploy.sh", RelationshipType.TESTED_BY.value, "tests/test_deploy.sh") in triples
    assert ("lib/Audit/Log.pm", RelationshipType.DEPENDS_ON.value, "lib/Audit/Formatter.pm") in triples
    assert ("lib/Audit/Log.pm", RelationshipType.TESTED_BY.value, "t/log.t") in triples


def test_mixed_polyglot_registry_and_ephemeral_overlay_simulated_impact(tmp_path: Path) -> None:
    repo = tmp_path / "polyglot-stack"
    (repo / "src").mkdir(parents=True)
    (repo / "include").mkdir(parents=True)
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    # Python slice
    (repo / "src" / "orchestrator.py").write_text(
        "def dispatch_job(name: str) -> str:\n    return name\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_orchestrator.py").write_text(
        "from orchestrator import dispatch_job\n\ndef test_dispatch():\n    assert dispatch_job('a') == 'a'\n",
        encoding="utf-8",
    )
    # Rust slice
    (repo / "Cargo.toml").write_text('[package]\nname = "poly-rs"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "src" / "engine.rs").write_text("pub fn compute_hash() -> u64 { 42 }\n", encoding="utf-8")
    (repo / "tests" / "engine_test.rs").write_text(
        "use poly_rs::engine::compute_hash;\n#[test]\nfn t() { assert_eq!(compute_hash(), 42); }\n",
        encoding="utf-8",
    )
    # C++ slice
    (repo / "include" / "codec.hpp").write_text(
        "class PacketCodec { public: int encode(); };\n",
        encoding="utf-8",
    )
    (repo / "src" / "codec.cpp").write_text(
        '#include "codec.hpp"\nint PacketCodec::encode() { return 1; }\n',
        encoding="utf-8",
    )
    (repo / "tests" / "codec_test.cpp").write_text(
        '#include "codec.hpp"\nint main() { PacketCodec c; return c.encode() - 1; }\n',
        encoding="utf-8",
    )
    # Bash slice
    (repo / "scripts" / "common.sh").write_text("check_health() { return 0; }\n", encoding="utf-8")
    (repo / "scripts" / "run.sh").write_text("source ./common.sh\nboot_all() { check_health; }\n", encoding="utf-8")
    (repo / "tests" / "test_run.sh").write_text("source ../scripts/run.sh\nboot_all\n", encoding="utf-8")

    registry = build_default_extractor_registry()
    extracted = registry.extract_all(
        repo,
        repo_urn=REPO_URN,
        repo_name="polyglot-stack",
        org="acme",
        domain="eng",
        team="core",
    )

    assert {"orchestrator", "engine", "codec", "scripts"} <= set(extracted.components)

    subgraph = _to_subgraph(extracted)
    simulator = EphemeralOverlaySimulator(max_depth=3, max_nodes=50, max_paths=100)

    # 1. C++ source change propagates SIMULATED_IMPACT to paired header, interface, component, and C++ test
    cpp_impacts = simulator.simulate(subgraph, ScenarioDelta(changed_files=["src/codec.cpp"]))
    assert cpp_impacts
    assert all(item.impact_tag == "SIMULATED_IMPACT" for item in cpp_impacts)
    cpp_impact_names = {item.name for item in cpp_impacts}
    assert {"codec", "codec.hpp", "PacketCodec", "codec_test"} <= cpp_impact_names

    # 2. Bash shared library change propagates SIMULATED_IMPACT to dependent deploy script, its interface, and its test
    bash_impacts = simulator.simulate(subgraph, ScenarioDelta(changed_files=["scripts/common.sh"]))
    bash_impact_names = {item.name for item in bash_impacts}
    assert {"scripts", "scripts.run", "boot_all", "test_run"} <= bash_impact_names

    # 3. Rust symbol modification propagates SIMULATED_IMPACT to module, component, and integration test
    rust_impacts = simulator.simulate(subgraph, ScenarioDelta(modified_symbols=["compute_hash"]))
    rust_impact_names = {item.name for item in rust_impacts}
    assert {"engine", "engine_test"} <= rust_impact_names


def test_topology_sync_extracts_polyglot_manifest_dependencies(tmp_path: Path) -> None:
    repo = tmp_path / "manifests"
    repo.mkdir()

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["pydantic>=2.10", "httpx[http2]==0.27.0"]\n',
        encoding="utf-8",
    )
    (repo / "package.json").write_text(
        '{"dependencies": {"vite": "^5.0.0"}, "devDependencies": {"vitest": "^2.0.0"}}',
        encoding="utf-8",
    )
    (repo / "Cargo.toml").write_text(
        """
        [package]
        name = "sys-agent"
        version = "0.1.0"

        [dependencies]
        serde = { version = "1.0", features = ["derive"] }
        tokio = "1.40"

        [dev-dependencies]
        tempfile = "3.12"

        [build-dependencies]
        cc = "1.1"
        """,
        encoding="utf-8",
    )
    (repo / "CMakeLists.txt").write_text(
        """
        cmake_minimum_required(VERSION 3.20)
        project(sys_codec CXX)
        # find_package(IgnoredInComment REQUIRED)
        find_package(Threads REQUIRED)
        find_package(OpenSSL 3.0 QUIET)
        """,
        encoding="utf-8",
    )
    (repo / "vcpkg.json").write_text(
        """
        {
          "name": "sys-codec",
          "version-string": "0.1.0",
          "dependencies": [
            "fmt",
            { "name": "zlib", "features": [] }
          ]
        }
        """,
        encoding="utf-8",
    )
    (repo / "cpanfile").write_text(
        """
        requires 'perl', '5.036';
        # requires 'Commented::Out';
        requires 'Moo', '2.005';
        on 'test' => sub {
            requires 'Test::More', '1.302';
            test_requires 'Test::Fatal';
        };
        """,
        encoding="utf-8",
    )

    deps = TopologySyncWorker._extract_dependencies(repo)
    assert set(deps) == {
        "pydantic",
        "httpx",
        "vite",
        "vitest",
        "serde",
        "tokio",
        "tempfile",
        "cc",
        "Threads",
        "OpenSSL",
        "fmt",
        "zlib",
        "Moo",
        "Test::More",
        "Test::Fatal",
    }
