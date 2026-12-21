"""Tenant-isolated live Neo4j integration tests for IMP-GRA-02 & IMP-GRA-03.

IMPORTANT LIVE DATA PRESERVATION:
Runs against live `cp_neo4j` without invoking `clean_neo4j` or `clean_postgres`.
All created nodes/edges are strictly scoped to `org = "graph-intel-e2e-org"` or
`org = "graph-intel-other-org"` and cleaned up after each test. Assertions verify
before and after that non-test Neo4j node/edge counts remain 100% untouched.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from control_plane.agents.planner import ReadOnlyRepoWorkspace
from control_plane.domain.enums import AgentProfileName
from control_plane.domain.urns import ScopeLevel, build_urn
from control_plane.memory.contracts import (
    MemoryEntry,
    MemoryProvenance,
    MemoryStatus,
    MemoryType,
    RepositoryValidity,
)
from control_plane.memory.extractors.scip_extractor import SCIP_ROLE_DEFINITION
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.memory.topology_sync import TopologySyncWorker
from control_plane.retrieval.retrieval_api import RetrievalAPI
from control_plane.tools.contracts import ToolExecutionContext
from control_plane.tools.providers.code_graph import CodeGraphToolProvider

TEST_ORG = "graph-intel-e2e-org"
OTHER_ORG = "graph-intel-other-org"


def _count_non_test_neo4j(neo4j_driver) -> tuple[int, int]:
    pred = f"coalesce(n.org, '') IN ['{TEST_ORG}', '{OTHER_ORG}']"
    pred_a = f"coalesce(a.org, '') IN ['{TEST_ORG}', '{OTHER_ORG}']"
    pred_b = f"coalesce(b.org, '') IN ['{TEST_ORG}', '{OTHER_ORG}']"
    with neo4j_driver.session() as session:
        nodes = session.run(f"MATCH (n) WHERE NOT {pred} RETURN count(n) AS c").single()["c"]
        edges = session.run(
            f"MATCH (a)-[r]->(b) WHERE NOT {pred_a} AND NOT {pred_b} RETURN count(r) AS c"
        ).single()["c"]
    return int(nodes), int(edges)


def _cleanup_test_orgs(neo4j_driver) -> None:
    with neo4j_driver.session() as session:
        session.run(
            "MATCH (n) WHERE coalesce(n.org, '') IN $orgs DETACH DELETE n",
            orgs=[TEST_ORG, OTHER_ORG],
        ).consume()


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "init",
        ],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


def _build_demo_repo_with_scip(repo_dir: Path) -> Path:
    (repo_dir / "src" / "app").mkdir(parents=True)
    (repo_dir / "tests").mkdir(parents=True)

    (repo_dir / "src" / "app" / "core.py").write_text(
        "def compute_total(price: int) -> int:\n    return price * 2\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "app" / "service.py").write_text(
        "from app.core import compute_total\n\n"
        "def run_checkout(price: int) -> int:\n    return compute_total(price)\n",
        encoding="utf-8",
    )
    # Extra module absent from partial SCIP index
    (repo_dir / "src" / "app" / "extra.py").write_text(
        "def helper() -> str:\n    return 'ok'\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_service.py").write_text(
        "from app.service import run_checkout\n\n"
        "def test_checkout():\n    assert run_checkout(5) == 10\n",
        encoding="utf-8",
    )
    _init_git_repo(repo_dir)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "feat: demo"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    scip_payload = {
        "metadata": {"version": 0, "toolInfo": {"name": "scip-python", "version": "0.6.0"}},
        "documents": [
            {
                "relativePath": "src/app/core.py",
                "language": "python",
                "symbols": [
                    {"symbol": "scip-python demo 1.0 app/core/compute_total().", "displayName": "compute_total"}
                ],
                "occurrences": [
                    {
                        "range": [0, 4, 0, 17],
                        "enclosingRange": [0, 0, 2, 20],
                        "symbol": "scip-python demo 1.0 app/core/compute_total().",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    }
                ],
            },
            {
                "relativePath": "src/app/service.py",
                "language": "python",
                "symbols": [
                    {"symbol": "scip-python demo 1.0 app/service/run_checkout().", "displayName": "run_checkout"}
                ],
                "occurrences": [
                    {
                        "range": [2, 4, 2, 16],
                        "enclosingRange": [2, 0, 4, 32],
                        "symbol": "scip-python demo 1.0 app/service/run_checkout().",
                        "symbolRoles": SCIP_ROLE_DEFINITION,
                    },
                    {
                        "range": [3, 11, 3, 24],
                        "enclosingRange": [3, 11, 3, 24],
                        "symbol": "scip-python demo 1.0 app/core/compute_total().",
                        "symbolRoles": 0,
                    },
                ],
            },
        ],
    }
    scip_path = repo_dir / "index.scip.json"
    scip_path.write_text(json.dumps(scip_payload), encoding="utf-8")
    return scip_path


def test_graph_intelligence_scip_merge_and_code_graph_e2e(neo4j_driver, tmp_path: Path) -> None:
    _cleanup_test_orgs(neo4j_driver)
    before_counts = _count_non_test_neo4j(neo4j_driver)
    try:
        repo_a = tmp_path / "repo_a"
        repo_a.mkdir()
        scip_path = _build_demo_repo_with_scip(repo_a)

        repo_b = tmp_path / "repo_b"
        repo_b.mkdir()
        (repo_b / "src" / "app").mkdir(parents=True)
        (repo_b / "src" / "app" / "core.py").write_text("def compute_total(x):\n    return x\n", encoding="utf-8")
        (repo_b / "src" / "app" / "other.py").write_text(
            "from app.core import compute_total\n", encoding="utf-8"
        )
        _init_git_repo(repo_b)

        provider_a = Neo4jMemoryProvider(neo4j_driver, org=TEST_ORG)
        worker_a = TopologySyncWorker(provider_a)
        summary = worker_a.sync_repository(
            repo_a,
            org=TEST_ORG,
            repo_name="demo-a",
            scip_index_path=scip_path,
        )
        assert summary.scip_edges_added >= 1

        # Seed second org to verify strict tenant isolation
        provider_b = Neo4jMemoryProvider(neo4j_driver, org=OTHER_ORG)
        TopologySyncWorker(provider_b).sync_repository(repo_b, org=OTHER_ORG, repo_name="demo-b")

        # Seed ACTIVE Rule and unvalidated CANDIDATE Lesson
        core_mod_urn = build_urn(
            org=TEST_ORG,
            domain="software-engineering",
            team="core-platform",
            entity_type="module",
            natural_key="module:demo-a:src/app/core.py",
        )
        core_iface_urn = build_urn(
            org=TEST_ORG,
            domain="software-engineering",
            team="core-platform",
            entity_type="interface",
            natural_key="interface:demo-a:src/app/core.py:compute_total",
        )
        comp_urn = build_urn(
            org=TEST_ORG,
            domain="software-engineering",
            team="core-platform",
            entity_type="component",
            natural_key="component:demo-a:app",
        )
        provider_a.store(
            MemoryEntry(
                memory_id=build_urn(
                    org=TEST_ORG,
                    domain="software-engineering",
                    team="core-platform",
                    entity_type="rule",
                    natural_key="rule:compute-total-nonneg",
                ),
                scope_type=ScopeLevel.L1_TEAM,
                scope_id="team-core",
                type=MemoryType.RULE,
                name="compute_total non-negative",
                statement="compute_total must handle zero and negative inputs cleanly",
                summary="compute_total handles zero/negative inputs",
                provenance=MemoryProvenance(
                    agent_profile="reviewer",
                    runtime_id="adk_native",
                    task_id="t-1",
                ),
                validity=RepositoryValidity(repository="demo-a", branch="main", commit="HEAD"),
                confidence=0.95,
                status=MemoryStatus.ACTIVE,
                applies_to_urns=[core_mod_urn],
            )
        )
        provider_a.store(
            MemoryEntry(
                memory_id=build_urn(
                    org=TEST_ORG,
                    domain="software-engineering",
                    team="core-platform",
                    entity_type="lesson",
                    natural_key="lesson:candidate-secret",
                ),
                scope_type=ScopeLevel.L1_TEAM,
                scope_id="team-core",
                type=MemoryType.LESSON,
                name="unvalidated guess",
                statement="CANDIDATE_LEAK_TOKEN compute_total",
                summary="CANDIDATE_LEAK_TOKEN",
                provenance=MemoryProvenance(
                    agent_profile="developer",
                    runtime_id="adk_native",
                    task_id="t-1",
                ),
                validity=RepositoryValidity(repository="demo-a", branch="main", commit="HEAD"),
                confidence=0.4,
                status=MemoryStatus.CANDIDATE,
                applies_to_urns=[core_mod_urn],
            )
        )

        # Verify SCIP props & preserved baseline module in Neo4j
        with neo4j_driver.session() as session:
            extra_exists = session.run(
                "MATCH (m:Module {org: $org, file_path: 'src/app/extra.py'}) RETURN count(m) AS c",
                org=TEST_ORG,
            ).single()["c"]
            assert extra_exists == 1

            calls_row = session.run(
                """
                MATCH (a)-[r:CALLS]->(b)
                WHERE a.org = $org AND b.org = $org
                RETURN r.extractor AS extractor, r.precision AS precision, a.name AS caller, b.name AS callee
                """,
                org=TEST_ORG,
            ).single()
            assert calls_row is not None
            assert calls_row["extractor"] == "scip"
            assert calls_row["precision"] == "compiler_verified"
            assert calls_row["caller"] == "run_checkout"
            assert calls_row["callee"] == "compute_total"

        retrieval = RetrievalAPI(neo4j_driver, provider_a)

        # 1. DIRECTIONAL_DEPENDENTS returns callers (not callees) and isolates tenant
        dependents = retrieval.find_dependents(
            seed_urns=[core_mod_urn], org=TEST_ORG, repository="demo-a"
        )
        dep_names = {d.name for d in dependents}
        assert "app.service" in dep_names
        assert "app.other" not in dep_names

        # 2. AFFECTED_TESTS resolves transitive test from Module, Interface, AND Component seeds
        for seed in (core_mod_urn, core_iface_urn, comp_urn):
            tests = retrieval.find_affected_tests(
                seed_urns=[seed], org=TEST_ORG, repository="demo-a"
            )
            assert any(t.file_path == "tests/test_service.py" for t in tests), (
                f"Expected test_service.py for seed {seed}, got {tests}"
            )

        # 3. CodeGraphToolProvider live-disk edit after sync (no re-sync!)
        (repo_a / "src" / "app" / "core.py").write_text(
            "def compute_total(price: int) -> int:\n    return price * 3  # LIVE_EDIT_MARKER\n",
            encoding="utf-8",
        )
        cg = CodeGraphToolProvider(
            retrieval,
            ReadOnlyRepoWorkspace(repo_a),
            org=TEST_ORG,
            repository="demo-a",
        )
        ctx = ToolExecutionContext(
            task_id="t-e2e",
            correlation_id="c-e2e",
            actor_profile=AgentProfileName.DEVELOPER,
        )
        explore_res = cg.execute(
            "graph_explore",
            {"query": "compute_total", "files": ["src/app/core.py"], "include_snippets": True},
            ctx,
        )
        assert explore_res.status == "ok"
        assert len(json.dumps(explore_res.structured, sort_keys=True).encode("utf-8")) <= 3500
        assert "LIVE_EDIT_MARKER" in explore_res.structured["snippets"][0]["content"]
        assert "CANDIDATE_LEAK_TOKEN" not in json.dumps(explore_res.structured)
        assert any(k["type"] == "Rule" for k in explore_res.structured["knowledge"])

        # 4. Snapshot Neo4j counts for TEST_ORG before graph_impact to prove zero mutation
        with neo4j_driver.session() as session:
            org_nodes_before = session.run(
                "MATCH (n {org: $org}) RETURN count(n) AS c", org=TEST_ORG
            ).single()["c"]
            org_edges_before = session.run(
                "MATCH (a {org: $org})-[r]->(b {org: $org}) RETURN count(r) AS c", org=TEST_ORG
            ).single()["c"]

        impact_res = cg.execute("graph_impact", {"changed_files": ["src/app/core.py"]}, ctx)
        assert impact_res.status == "ok"
        assert any(i["impact_tag"] == "SIMULATED_IMPACT" for i in impact_res.structured["simulated_impacts"])
        assert any(t["file_path"] == "tests/test_service.py" for t in impact_res.structured["affected_tests"])

        with neo4j_driver.session() as session:
            org_nodes_after = session.run(
                "MATCH (n {org: $org}) RETURN count(n) AS c", org=TEST_ORG
            ).single()["c"]
            org_edges_after = session.run(
                "MATCH (a {org: $org})-[r]->(b {org: $org}) RETURN count(r) AS c", org=TEST_ORG
            ).single()["c"]
        assert org_nodes_after == org_nodes_before
        assert org_edges_after == org_edges_before
    finally:
        _cleanup_test_orgs(neo4j_driver)
        after_counts = _count_non_test_neo4j(neo4j_driver)
        assert after_counts == before_counts
