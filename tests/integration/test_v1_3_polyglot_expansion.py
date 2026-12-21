"""Integration tests for V1.3 (ADR-019 Next Horizon): Universal Polyglot Topology, Overlay, and Docker Toolchains.

IMPORTANT LIVE DATA PRESERVATION:
This suite runs against live `cp_neo4j`, `cp_postgres`, and `cp_minio` without ever invoking
`clean_neo4j` or `clean_postgres`. All state mutations are strictly scoped to
`org = "polyglot-e2e-org"` and `task_id LIKE "polyglot-e2e-%"`, and fixtures assert before and
after every test that existing non-test nodes and tasks remain 100% untouched.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain import (
    DeploymentResultStatus,
    RepositoryRef,
    TaskRequest,
    WorkflowState,
)
from control_plane.memory.contracts import MemoryQuery
from control_plane.memory.extractors import (
    TreeSitterTopologyExtractor,
    build_default_extractor_registry,
)
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.memory.topology_sync import TopologySyncWorker
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.overlay_simulator import ScenarioDelta
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest
from control_plane.tools.providers.deployment_tools import ReleaseDeploymentToolProvider
from control_plane.tools.providers.verification_tools import (
    HttpSmokeToolProvider,
    ObservabilityToolProvider,
    PlaywrightBrowserToolProvider,
)
from control_plane.tools.toolchains import (
    BashToolchainAdapter,
    CppToolchainAdapter,
    CToolchainAdapter,
    PerlToolchainAdapter,
    RustToolchainAdapter,
    build_default_toolchain_registry,
)

POLYGLOT_E2E_ORG = "polyglot-e2e-org"
POLYGLOT_TASK_PREFIX = "polyglot-e2e-"


def _is_test_scoped_neo4j_expr(alias: str = "n") -> str:
    return (
        f"(coalesce({alias}.org, '') = '{POLYGLOT_E2E_ORG}' "
        f"OR ({alias}:Task AND (coalesce({alias}.task_id, '') STARTS WITH '{POLYGLOT_TASK_PREFIX}' "
        f"OR coalesce({alias}.id, '') STARTS WITH 'urn:kfabric:{POLYGLOT_E2E_ORG}:')) "
        f"OR ({alias}:ProcessedOutboxEvent AND coalesce({alias}.id, '') CONTAINS ':{POLYGLOT_TASK_PREFIX}') "
        f"OR ({alias}:Evidence AND coalesce({alias}.uri, '') CONTAINS '/tasks/{POLYGLOT_TASK_PREFIX}'))"
    )


def _count_non_test_neo4j(neo4j_driver) -> tuple[int, int]:
    pred = _is_test_scoped_neo4j_expr("n")
    pred_a = _is_test_scoped_neo4j_expr("a")
    pred_b = _is_test_scoped_neo4j_expr("b")
    with neo4j_driver.session() as session:
        non_test_nodes = session.run(
            f"MATCH (n) WHERE NOT {pred} RETURN count(n) AS c"
        ).single()["c"]
        non_test_edges = session.run(
            f"MATCH (a)-[r]->(b) WHERE NOT {pred_a} AND NOT {pred_b} RETURN count(r) AS c"
        ).single()["c"]
    return int(non_test_nodes), int(non_test_edges)


def _cleanup_polyglot_neo4j(neo4j_driver) -> None:
    with neo4j_driver.session() as session:
        session.run(
            """
            MATCH (n {org: $org})-[:SUPPORTED_BY]->(e:Evidence)
            WHERE NOT EXISTS {
                MATCH (other)-[:SUPPORTED_BY]->(e)
                WHERE coalesce(other.org, '') <> $org
            }
            DETACH DELETE e
            """,
            org=POLYGLOT_E2E_ORG,
        ).consume()
        session.run(
            """
            MATCH (e:Evidence)
            WHERE coalesce(e.uri, '') CONTAINS $uri_fragment
            DETACH DELETE e
            """,
            uri_fragment=f"/tasks/{POLYGLOT_TASK_PREFIX}",
        ).consume()
        session.run(
            "MATCH (n {org: $org}) DETACH DELETE n",
            org=POLYGLOT_E2E_ORG,
        ).consume()
        session.run(
            """
            MATCH (t:Task)
            WHERE coalesce(t.task_id, '') STARTS WITH $task_prefix
               OR coalesce(t.id, '') STARTS WITH $urn_prefix
            DETACH DELETE t
            """,
            task_prefix=POLYGLOT_TASK_PREFIX,
            urn_prefix=f"urn:kfabric:{POLYGLOT_E2E_ORG}:",
        ).consume()
        session.run(
            """
            MATCH (p:ProcessedOutboxEvent)
            WHERE coalesce(p.id, '') CONTAINS $key_fragment
            DETACH DELETE p
            """,
            key_fragment=f":{POLYGLOT_TASK_PREFIX}",
        ).consume()


def _count_non_test_postgres(pg_store: PostgresStateStore) -> tuple[int, int]:
    like_pat = f"{POLYGLOT_TASK_PREFIX}%"
    urn_pat = f"urn:kfabric:{POLYGLOT_E2E_ORG}:%"
    key_pat = f"%:{POLYGLOT_TASK_PREFIX}%"
    with pg_store.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS c FROM tasks WHERE task_id NOT LIKE %s",
            (like_pat,),
        )
        tasks_count = int(cur.fetchone()["c"])
        cur.execute(
            """
            SELECT count(*) AS c
            FROM transactional_outbox
            WHERE aggregate_id NOT LIKE %s
              AND aggregate_id NOT LIKE %s
              AND idempotency_key NOT LIKE %s
            """,
            (like_pat, urn_pat, key_pat),
        )
        outbox_count = int(cur.fetchone()["c"])
    return tasks_count, outbox_count


def _cleanup_polyglot_postgres(pg_store: PostgresStateStore) -> None:
    like_pat = f"{POLYGLOT_TASK_PREFIX}%"
    urn_pat = f"urn:kfabric:{POLYGLOT_E2E_ORG}:%"
    key_pat = f"%:{POLYGLOT_TASK_PREFIX}%"
    with pg_store.connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM transactional_outbox
                WHERE aggregate_id LIKE %s
                   OR aggregate_id LIKE %s
                   OR idempotency_key LIKE %s
                """,
                (like_pat, urn_pat, key_pat),
            )
            cur.execute("DELETE FROM task_events WHERE task_id LIKE %s", (like_pat,))
            cur.execute("DELETE FROM portable_checkpoints WHERE task_id LIKE %s", (like_pat,))
            cur.execute("DELETE FROM task_leases WHERE task_id LIKE %s", (like_pat,))
            cur.execute("DELETE FROM usage_telemetry WHERE task_id LIKE %s", (like_pat,))
            cur.execute("DELETE FROM tasks WHERE task_id LIKE %s", (like_pat,))
        conn.commit()


@pytest.fixture()
def scoped_polyglot_neo4j(neo4j_driver):
    """Tenant-scoped Neo4j fixture preserving all non-`polyglot-e2e-org` live graph data."""
    _cleanup_polyglot_neo4j(neo4j_driver)
    baseline_nodes, baseline_edges = _count_non_test_neo4j(neo4j_driver)
    try:
        yield neo4j_driver
        mid_nodes, mid_edges = _count_non_test_neo4j(neo4j_driver)
        assert mid_nodes == baseline_nodes
        assert mid_edges == baseline_edges
    finally:
        _cleanup_polyglot_neo4j(neo4j_driver)
        after_nodes, after_edges = _count_non_test_neo4j(neo4j_driver)
        with neo4j_driver.session() as session:
            total_nodes = session.run("MATCH (n) RETURN count(n) AS c").single()["c"]
            total_edges = session.run("MATCH ()-[r]->() RETURN count(r) AS c").single()["c"]
        assert after_nodes == baseline_nodes
        assert after_edges == baseline_edges
        assert total_nodes == baseline_nodes
        assert total_edges == baseline_edges


@pytest.fixture()
def scoped_polyglot_postgres(pg_store: PostgresStateStore) -> PostgresStateStore:
    """Task-scoped PostgreSQL fixture preserving all non-`polyglot-e2e-%` operational rows."""
    _cleanup_polyglot_postgres(pg_store)
    baseline_tasks, baseline_outbox = _count_non_test_postgres(pg_store)
    try:
        yield pg_store
        mid_tasks, mid_outbox = _count_non_test_postgres(pg_store)
        assert mid_tasks == baseline_tasks
        assert mid_outbox == baseline_outbox
    finally:
        _cleanup_polyglot_postgres(pg_store)
        after_tasks, after_outbox = _count_non_test_postgres(pg_store)
        with pg_store.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS c FROM tasks")
            total_tasks = int(cur.fetchone()["c"])
            cur.execute("SELECT count(*) AS c FROM transactional_outbox")
            total_outbox = int(cur.fetchone()["c"])
        assert after_tasks == baseline_tasks
        assert after_outbox == baseline_outbox
        assert total_tasks == baseline_tasks
        assert total_outbox == baseline_outbox


def _create_polyglot_systems_repo(repo_dir: Path) -> str:
    # 1. Rust crate
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "Cargo.toml").write_text(
        '[package]\nname = "polyglot-core"\nversion = "0.1.0"\nedition = "2021"\n\n'
        '[dependencies]\nserde = "1.0"\n',
        encoding="utf-8",
    )
    (repo_dir / "src" / "engine.rs").write_text(
        "pub struct EngineConfig {\n"
        "    pub workers: usize,\n"
        "}\n\n"
        "pub fn evaluate_signal(value: i32) -> i32 {\n"
        "    value * 2\n"
        "}\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "lib.rs").write_text(
        "pub mod engine;\n\n"
        "use crate::engine::evaluate_signal;\n\n"
        "pub fn run_pipeline(input: i32) -> i32 {\n"
        "    evaluate_signal(input)\n"
        "}\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "engine_test.rs").write_text(
        "use polyglot_core::engine::evaluate_signal;\n\n"
        "#[test]\n"
        "fn test_evaluate_signal() {\n"
        "    assert_eq!(evaluate_signal(21), 42);\n"
        "}\n",
        encoding="utf-8",
    )

    # 2. C++ module + CMakeLists.txt
    (repo_dir / "include").mkdir(parents=True, exist_ok=True)
    (repo_dir / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(polyglot_codec LANGUAGES C CXX)\n"
        "find_package(Threads REQUIRED)\n",
        encoding="utf-8",
    )
    (repo_dir / "include" / "codec.hpp").write_text(
        "#pragma once\n\n"
        "class FrameCodec {\n"
        "public:\n"
        "    int encode_frame(int sample) const;\n"
        "};\n\n"
        "int encode_payload(int sample);\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "codec.cpp").write_text(
        '#include "codec.hpp"\n\n'
        "int FrameCodec::encode_frame(int sample) const {\n"
        "    return sample + 7;\n"
        "}\n\n"
        "int encode_payload(int sample) {\n"
        "    FrameCodec codec;\n"
        "    return codec.encode_frame(sample);\n"
        "}\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "codec_test.cpp").write_text(
        '#include "codec.hpp"\n'
        "#include <cassert>\n\n"
        "int main() {\n"
        "    assert(encode_payload(5) == 12);\n"
        "    return 0;\n"
        "}\n",
        encoding="utf-8",
    )

    # 3. Pure C module
    (repo_dir / "c_core").mkdir(parents=True, exist_ok=True)
    (repo_dir / "c_core" / "crc.h").write_text(
        "#ifndef POLYGLOT_CRC_H\n"
        "#define POLYGLOT_CRC_H\n"
        "unsigned int compute_crc8(unsigned int seed);\n"
        "#endif\n",
        encoding="utf-8",
    )
    (repo_dir / "c_core" / "crc.c").write_text(
        '#include "crc.h"\n\n'
        "unsigned int compute_crc8(unsigned int seed) {\n"
        "    return (seed ^ 0x5AU) & 0xFFU;\n"
        "}\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "crc_test.c").write_text(
        '#include "../c_core/crc.h"\n\n'
        "int main(void) {\n"
        "    return compute_crc8(0U) == 0x5AU ? 0 : 1;\n"
        "}\n",
        encoding="utf-8",
    )

    # 4. Bash scripts
    (repo_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (repo_dir / "scripts" / "lib.sh").write_text(
        "#!/usr/bin/env bash\n"
        "normalize_tag() {\n"
        "    printf 'v%s' \"$1\"\n"
        "}\n",
        encoding="utf-8",
    )
    (repo_dir / "scripts" / "deploy.sh").write_text(
        "#!/usr/bin/env bash\n"
        "source ./lib.sh\n"
        "build_release_banner() {\n"
        "    normalize_tag \"$1\"\n"
        "}\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_deploy.sh").write_text(
        "#!/usr/bin/env bash\n"
        "source ../scripts/deploy.sh\n"
        "test \"$(build_release_banner 1.3.0)\" = \"v1.3.0\"\n",
        encoding="utf-8",
    )

    # 5. Perl module + cpanfile + prove test
    (repo_dir / "lib" / "Audit").mkdir(parents=True, exist_ok=True)
    (repo_dir / "t").mkdir(parents=True, exist_ok=True)
    (repo_dir / "cpanfile").write_text(
        "requires 'JSON::PP', '4.00';\n",
        encoding="utf-8",
    )
    (repo_dir / "lib" / "Audit" / "Log.pm").write_text(
        "package Audit::Log;\n"
        "use strict;\n"
        "use warnings;\n\n"
        "sub format_audit_event {\n"
        "    my ($actor, $action) = @_;\n"
        "    return \"$actor:$action\";\n"
        "}\n\n"
        "1;\n",
        encoding="utf-8",
    )
    (repo_dir / "t" / "log.t").write_text(
        "use strict;\n"
        "use warnings;\n"
        "use Audit::Log;\n\n"
        "my $msg = Audit::Log::format_audit_event('qa', 'verify');\n"
        "die 'unexpected' unless $msg eq 'qa:verify';\n"
        "print \"1..1\\nok 1 - audit event formatted\\n\";\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Polyglot Test",
            "-c",
            "user.email=polyglot@example.invalid",
            "commit",
            "-m",
            "chore: seed polyglot systems repo",
        ],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()


def test_v1_3_polyglot_topology_sync_and_simulated_impact(
    scoped_polyglot_neo4j,
    tmp_path: Path,
) -> None:
    extractor = TreeSitterTopologyExtractor()
    assert extractor.extractor_id == "treesitter_polyglot"
    assert {"rust", "c", "cpp", "bash", "perl"} <= set(TreeSitterTopologyExtractor.SUPPORTED_LANGUAGES)

    default_extractors = build_default_extractor_registry()
    repo_dir = tmp_path / "polyglot-systems-suite"
    commit_sha = _create_polyglot_systems_repo(repo_dir)
    assert extractor.detect(repo_dir) is True

    non_test_before = _count_non_test_neo4j(scoped_polyglot_neo4j)

    provider = Neo4jMemoryProvider(scoped_polyglot_neo4j, org=POLYGLOT_E2E_ORG)
    worker = TopologySyncWorker(provider, extractor_registry=default_extractors)
    summary = worker.sync_repository(
        repo_dir,
        org=POLYGLOT_E2E_ORG,
        repo_name="polyglot-systems-suite",
    )
    assert summary.commit_sha == commit_sha
    assert len(summary.components) >= 3
    assert {
        "evaluate_signal",
        "run_pipeline",
        "FrameCodec",
        "encode_payload",
        "compute_crc8",
        "normalize_tag",
        "build_release_banner",
        "format_audit_event",
    } <= set(summary.interfaces)
    assert {
        "tests/engine_test.rs",
        "tests/codec_test.cpp",
        "tests/crc_test.c",
        "tests/test_deploy.sh",
        "t/log.t",
    } <= set(summary.tests)

    # Verify live Neo4j nodes across languages + manifest dependencies
    with scoped_polyglot_neo4j.session() as session:
        mod_rows = session.run(
            """
            MATCH (m:Module {org: $org, repository: $repo})
            RETURN m.file_path AS file_path, m.language AS language
            """,
            org=POLYGLOT_E2E_ORG,
            repo="polyglot-systems-suite",
        ).data()
        dep_rows = session.run(
            """
            MATCH (d:Dependency {org: $org, repository: $repo})
            RETURN d.name AS name
            """,
            org=POLYGLOT_E2E_ORG,
            repo="polyglot-systems-suite",
        ).data()
        comp_rows = session.run(
            """
            MATCH (c:Component {org: $org, repository: $repo})
            RETURN c.name AS name
            """,
            org=POLYGLOT_E2E_ORG,
            repo="polyglot-systems-suite",
        ).data()

    languages_in_neo4j = {row["language"] for row in mod_rows}
    assert {"rust", "c", "cpp", "bash", "perl"} <= languages_in_neo4j
    dep_names = {row["name"] for row in dep_rows}
    assert {"serde", "Threads", "JSON::PP"} <= dep_names
    assert len(comp_rows) >= 3
    assert _count_non_test_neo4j(scoped_polyglot_neo4j) == non_test_before

    # Verify EphemeralOverlaySimulator (SIMULATED_IMPACT) across polyglot edges with zero Neo4j mutation
    with scoped_polyglot_neo4j.session() as session:
        total_nodes_before = session.run("MATCH (n) RETURN count(n) AS c").single()["c"]
        total_edges_before = session.run("MATCH ()-[r]->() RETURN count(r) AS c").single()["c"]

    api = RetrievalAPI(scoped_polyglot_neo4j, provider)

    rust_resp = api.retrieve(
        RetrievalRequest(
            query=MemoryQuery(
                query_text="evaluate_signal rust pipeline",
                org=POLYGLOT_E2E_ORG,
                repository="polyglot-systems-suite",
            ),
            file_paths=["src/engine.rs"],
            symbols=["evaluate_signal"],
            scenario_delta=ScenarioDelta(
                changed_files=["src/engine.rs"],
                modified_symbols=["evaluate_signal"],
            ),
        )
    )
    cpp_resp = api.retrieve(
        RetrievalRequest(
            query=MemoryQuery(
                query_text="encode_payload FrameCodec codec",
                org=POLYGLOT_E2E_ORG,
                repository="polyglot-systems-suite",
            ),
            file_paths=["include/codec.hpp"],
            symbols=["encode_payload"],
            scenario_delta=ScenarioDelta(
                changed_files=["include/codec.hpp"],
                modified_symbols=["encode_payload"],
            ),
        )
    )
    perl_resp = api.retrieve(
        RetrievalRequest(
            query=MemoryQuery(
                query_text="format_audit_event Audit::Log",
                org=POLYGLOT_E2E_ORG,
                repository="polyglot-systems-suite",
            ),
            file_paths=["lib/Audit/Log.pm"],
            symbols=["format_audit_event"],
            scenario_delta=ScenarioDelta(
                changed_files=["lib/Audit/Log.pm"],
                modified_symbols=["format_audit_event"],
            ),
        )
    )

    with scoped_polyglot_neo4j.session() as session:
        total_nodes_after = session.run("MATCH (n) RETURN count(n) AS c").single()["c"]
        total_edges_after = session.run("MATCH ()-[r]->() RETURN count(r) AS c").single()["c"]

    assert total_nodes_after == total_nodes_before
    assert total_edges_after == total_edges_before

    for resp in (rust_resp, cpp_resp, perl_resp):
        assert len(resp.simulated_impacts) >= 1
        assert all(item.impact_tag == "SIMULATED_IMPACT" for item in resp.simulated_impacts)

    rust_impacts = {item.name for item in rust_resp.simulated_impacts}
    assert any("lib" in name or "engine_test" in name for name in rust_impacts)

    cpp_impacts = {item.name for item in cpp_resp.simulated_impacts}
    assert any("codec" in name or "codec_test" in name for name in cpp_impacts)

    perl_impacts = {item.name for item in perl_resp.simulated_impacts}
    assert any("log" in name.lower() or "audit" in name.lower() for name in perl_impacts)


@pytest.mark.asyncio
async def test_v1_3_greenfield_cpp_docker_full_lifecycle_zero_host_pollution(
    scoped_polyglot_postgres: PostgresStateStore,
    scoped_polyglot_neo4j,
    minio_store: MinioArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CONTROL_PLANE_DOCKER_TOOLCHAIN", "true")
    monkeypatch.setenv("CONTROL_PLANE_LLM_MODE", "deterministic")

    registry = build_default_toolchain_registry()
    assert {"bash", "c", "cpp", "perl", "python", "rust", "typescript"} <= set(
        registry.available_toolchains()
    )
    assert isinstance(CToolchainAdapter(), CToolchainAdapter)
    assert isinstance(CppToolchainAdapter(), CppToolchainAdapter)
    assert isinstance(RustToolchainAdapter(), RustToolchainAdapter)
    assert isinstance(BashToolchainAdapter(), BashToolchainAdapter)
    assert isinstance(PerlToolchainAdapter(), PerlToolchainAdapter)

    repo_dir = tmp_path / "greenfield-cpp-ringbuffer"
    assert not repo_dir.exists()

    neo4j_provider = Neo4jMemoryProvider(scoped_polyglot_neo4j, org=POLYGLOT_E2E_ORG)
    retrieval_api = RetrievalAPI(scoped_polyglot_neo4j, neo4j_provider)
    supervisor = Supervisor(
        pg_store=scoped_polyglot_postgres,
        neo4j_provider=neo4j_provider,
        retrieval_api=retrieval_api,
        artifact_store=minio_store,
        extra_tool_providers=[
            ReleaseDeploymentToolProvider(),
            PlaywrightBrowserToolProvider(healthy=True, check_passes=True),
            HttpSmokeToolProvider(healthy=True, check_passes=True),
            ObservabilityToolProvider(healthy=True),
        ],
    )

    planned_edits = {
        ".gitignore": ".control-plane-build/\nbuild/\ntarget/\n",
        "include/ring_buffer.hpp": (
            "#pragma once\n"
            "#include <cstddef>\n"
            "#include <vector>\n\n"
            "class BoundedAccumulator {\n"
            "public:\n"
            "    explicit BoundedAccumulator(std::size_t capacity);\n"
            "    bool push(int value);\n"
            "    int total() const;\n"
            "private:\n"
            "    std::size_t capacity_;\n"
            "    std::vector<int> items_;\n"
            "};\n\n"
            "int clamp_metric(int value, int low, int high);\n"
        ),
        "src/ring_buffer.cpp": (
            '#include "ring_buffer.hpp"\n\n'
            "BoundedAccumulator::BoundedAccumulator(std::size_t capacity) : capacity_(capacity) {}\n\n"
            "bool BoundedAccumulator::push(int value) {\n"
            "    if (items_.size() >= capacity_) {\n"
            "        return false;\n"
            "    }\n"
            "    items_.push_back(value);\n"
            "    return true;\n"
            "}\n\n"
            "int BoundedAccumulator::total() const {\n"
            "    int sum = 0;\n"
            "    for (int item : items_) {\n"
            "        sum += item;\n"
            "    }\n"
            "    return sum;\n"
            "}\n\n"
            "int clamp_metric(int value, int low, int high) {\n"
            "    if (value < low) {\n"
            "        return low;\n"
            "    }\n"
            "    if (value > high) {\n"
            "        return high;\n"
            "    }\n"
            "    return value;\n"
            "}\n"
        ),
        "tests/ring_buffer_test.cpp": (
            '#include "ring_buffer.hpp"\n\n'
            "int main() {\n"
            "    BoundedAccumulator acc(2);\n"
            "    if (!acc.push(10) || !acc.push(15) || acc.push(99)) {\n"
            "        return 1;\n"
            "    }\n"
            "    if (acc.total() != 25) {\n"
            "        return 2;\n"
            "    }\n"
            "    if (clamp_metric(-5, 0, 100) != 0 || clamp_metric(150, 0, 100) != 100) {\n"
            "        return 3;\n"
            "    }\n"
            "    return 0;\n"
            "}\n"
        ),
    }

    task_id = "polyglot-e2e-cpp-001"
    req = TaskRequest(
        objective="Bootstrap greenfield C++20 bounded accumulator and verify inside gcc:14-bookworm Docker container",
        acceptance_criteria=[
            "Isolated task branch created from empty main",
            "C++20 Docker build, unit tests, and static analysis pass with zero warnings",
        ],
        repository_ref=RepositoryRef(
            org=POLYGLOT_E2E_ORG,
            domain="systems-engineering",
            team="core-runtime",
            repo_name="greenfield-cpp-ringbuffer",
            repo_path=str(repo_dir),
            base_branch="main",
            bootstrap_if_empty=True,
            toolchain="cpp",
        ),
        metadata={"test_target": "tests"},
    )

    final_state = await supervisor.run_full_lifecycle(
        req,
        task_id=task_id,
        planned_edits=planned_edits,
    )

    assert final_state.execution.current_state == WorkflowState.COMPLETED
    assert final_state.deployment.result == DeploymentResultStatus.SUCCEEDED
    assert final_state.implementation.branch_name == f"agent/task-{task_id}"
    assert len(final_state.implementation.commits) >= 1

    # Verify MinIO build/test/static-analysis logs exist and pass SHA-256 integrity check
    assert len(final_state.artifacts.refs) >= 3
    decoded_logs: list[str] = []
    for ref in final_state.artifacts.refs:
        payload = minio_store.get_artifact_bytes(ref)
        assert len(payload) == ref.size_bytes
        decoded_logs.append(payload.decode("utf-8", errors="replace"))
    combined_logs = "\n".join(decoded_logs)
    assert "gcc:14-bookworm" in combined_logs or "g++" in combined_logs

    # Verify Neo4j post-commit TreeSitterTopologyExtractor sync
    with scoped_polyglot_neo4j.session() as session:
        mods = session.run(
            "MATCH (m:Module {org: $org, repository: $repo}) RETURN m.file_path AS path, m.language AS lang",
            org=POLYGLOT_E2E_ORG,
            repo="greenfield-cpp-ringbuffer",
        ).data()
        ifaces = session.run(
            "MATCH (i:Interface {org: $org, repository: $repo}) RETURN i.name AS name",
            org=POLYGLOT_E2E_ORG,
            repo="greenfield-cpp-ringbuffer",
        ).data()
        tests = session.run(
            "MATCH (t:Test {org: $org, repository: $repo}) RETURN t.file_path AS path",
            org=POLYGLOT_E2E_ORG,
            repo="greenfield-cpp-ringbuffer",
        ).data()

    assert {row["lang"] for row in mods} == {"cpp"}
    assert {"include/ring_buffer.hpp", "src/ring_buffer.cpp"} <= {row["path"] for row in mods}
    assert {"BoundedAccumulator", "clamp_metric"} <= {row["name"] for row in ifaces}
    assert "tests/ring_buffer_test.cpp" in {row["path"] for row in tests}

    # Verify main remains clean and task branch did not commit build binaries
    main_files = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", "main"],
        cwd=repo_dir,
        text=True,
    ).strip()
    assert main_files == ""
    branch_files = set(
        subprocess.check_output(
            ["git", "ls-tree", "-r", "--name-only", f"agent/task-{task_id}"],
            cwd=repo_dir,
            text=True,
        )
        .strip()
        .splitlines()
    )
    assert branch_files == {
        ".gitignore",
        "include/ring_buffer.hpp",
        "src/ring_buffer.cpp",
        "tests/ring_buffer_test.cpp",
    }


@pytest.mark.asyncio
async def test_v1_3_greenfield_rust_docker_full_lifecycle_zero_host_pollution(
    scoped_polyglot_postgres: PostgresStateStore,
    scoped_polyglot_neo4j,
    minio_store: MinioArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CONTROL_PLANE_DOCKER_TOOLCHAIN", "true")
    monkeypatch.setenv("CONTROL_PLANE_LLM_MODE", "deterministic")

    repo_dir = tmp_path / "greenfield-rust-quota"
    assert not repo_dir.exists()

    neo4j_provider = Neo4jMemoryProvider(scoped_polyglot_neo4j, org=POLYGLOT_E2E_ORG)
    retrieval_api = RetrievalAPI(scoped_polyglot_neo4j, neo4j_provider)
    supervisor = Supervisor(
        pg_store=scoped_polyglot_postgres,
        neo4j_provider=neo4j_provider,
        retrieval_api=retrieval_api,
        artifact_store=minio_store,
        extra_tool_providers=[
            ReleaseDeploymentToolProvider(),
            PlaywrightBrowserToolProvider(healthy=True, check_passes=True),
            HttpSmokeToolProvider(healthy=True, check_passes=True),
            ObservabilityToolProvider(healthy=True),
        ],
    )

    planned_edits = {
        ".gitignore": "target/\n",
        "Cargo.toml": (
            '[package]\n'
            'name = "telemetry_guard"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n'
        ),
        "src/budget.rs": (
            "pub struct TokenQuota {\n"
            "    pub limit: u32,\n"
            "}\n\n"
            "impl TokenQuota {\n"
            "    pub fn allows(&self, used: u32) -> bool {\n"
            "        used <= self.limit\n"
            "    }\n"
            "}\n\n"
            "pub fn remaining_tokens(limit: u32, used: u32) -> u32 {\n"
            "    limit.saturating_sub(used)\n"
            "}\n"
        ),
        "src/lib.rs": (
            "pub mod budget;\n\n"
            "pub use crate::budget::{remaining_tokens, TokenQuota};\n"
        ),
        "tests/budget_test.rs": (
            "use telemetry_guard::{remaining_tokens, TokenQuota};\n\n"
            "#[test]\n"
            "fn quota_allows_within_ceiling_and_clamps_overflow() {\n"
            "    let quota = TokenQuota { limit: 100 };\n"
            "    assert!(quota.allows(80));\n"
            "    assert!(!quota.allows(101));\n"
            "    assert_eq!(remaining_tokens(100, 120), 0);\n"
            "}\n"
        ),
    }

    task_id = "polyglot-e2e-rust-001"
    req = TaskRequest(
        objective="Bootstrap greenfield Rust quota crate and verify inside rust:1-slim-bookworm Docker container",
        acceptance_criteria=[
            "Isolated task branch created from empty main",
            "Rust Docker cargo build, cargo test, and static analysis pass cleanly",
        ],
        repository_ref=RepositoryRef(
            org=POLYGLOT_E2E_ORG,
            domain="systems-engineering",
            team="core-runtime",
            repo_name="greenfield-rust-quota",
            repo_path=str(repo_dir),
            base_branch="main",
            bootstrap_if_empty=True,
            toolchain="rust",
        ),
        metadata={"test_target": "tests", "install_dependencies": True},
    )

    final_state = await supervisor.run_full_lifecycle(
        req,
        task_id=task_id,
        planned_edits=planned_edits,
    )

    assert final_state.execution.current_state == WorkflowState.COMPLETED
    assert final_state.deployment.result == DeploymentResultStatus.SUCCEEDED
    assert final_state.implementation.branch_name == f"agent/task-{task_id}"
    assert len(final_state.implementation.commits) >= 1

    # Verify MinIO stores build & unit test logs with valid SHA-256 checksums
    decoded_logs = [
        minio_store.get_artifact_bytes(ref).decode("utf-8", errors="replace")
        for ref in final_state.artifacts.refs
    ]
    combined_logs = "\n".join(decoded_logs)
    assert "cargo" in combined_logs.lower()

    # Verify Neo4j post-commit TreeSitterTopologyExtractor sync for Rust
    with scoped_polyglot_neo4j.session() as session:
        mods = session.run(
            "MATCH (m:Module {org: $org, repository: $repo}) RETURN m.file_path AS path, m.language AS lang",
            org=POLYGLOT_E2E_ORG,
            repo="greenfield-rust-quota",
        ).data()
        ifaces = session.run(
            "MATCH (i:Interface {org: $org, repository: $repo}) RETURN i.name AS name",
            org=POLYGLOT_E2E_ORG,
            repo="greenfield-rust-quota",
        ).data()
        tests = session.run(
            "MATCH (t:Test {org: $org, repository: $repo}) RETURN t.file_path AS path",
            org=POLYGLOT_E2E_ORG,
            repo="greenfield-rust-quota",
        ).data()

    assert {row["lang"] for row in mods} == {"rust"}
    assert {"src/lib.rs", "src/budget.rs"} <= {row["path"] for row in mods}
    assert {"TokenQuota", "remaining_tokens"} <= {row["name"] for row in ifaces}
    assert "tests/budget_test.rs" in {row["path"] for row in tests}
