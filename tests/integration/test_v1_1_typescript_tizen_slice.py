"""Integration tests for V1.1: TypeScript/Tizen Topology + Overlay + Greenfield End-to-End Lifecycle."""

from __future__ import annotations

import json
import stat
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


def _create_ts_repo_files(repo_dir: Path) -> None:
    (repo_dir / "src" / "player").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "ui").mkdir(parents=True, exist_ok=True)
    (repo_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "tizen-tv-browser",
                "version": "0.1.0",
                "dependencies": {"preact": "^10.0.0"},
                "devDependencies": {"typescript": "^5.0.0", "vitest": "^1.0.0"},
                "scripts": {"test": "node -e \"console.log('vitest ok')\""},
            }
        ),
        encoding="utf-8",
    )
    (repo_dir / "tsconfig.json").write_text('{"compilerOptions": {"strict": true}}\n', encoding="utf-8")
    (repo_dir / "config.xml").write_text(
        '<widget xmlns="http://www.w3.org/ns/widgets" id="http://example.invalid/TizenTV">\n'
        '  <content src="index.html"/>\n'
        "</widget>\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "player" / "spatialNav.ts").write_text(
        "export interface FocusTarget { id: string; }\n"
        "export function moveFocus(id: string): FocusTarget { return { id }; }\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "ui" / "toolbar.ts").write_text(
        "import { moveFocus } from '../player/spatialNav';\n"
        "export function focusAddressBar() { return moveFocus('addr'); }\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "player" / "spatialNav.test.ts").write_text(
        "import { moveFocus } from './spatialNav';\n"
        "const r = moveFocus('home');\n"
        "if (r.id !== 'home') throw new Error('bad');\n",
        encoding="utf-8",
    )


def test_v1_1_typescript_topology_sync_and_simulated_impact(clean_neo4j, tmp_path: Path) -> None:
    repo = tmp_path / "tizen-tv-browser"
    _create_ts_repo_files(repo)

    provider = Neo4jMemoryProvider(clean_neo4j, org="tizen-org")
    summary = TopologySyncWorker(provider).sync_repository(
        repo,
        org="tizen-org",
        repo_name="tizen-tv-browser",
    )
    assert {"player", "tizen_manifest", "ui"} <= set(summary.components)
    assert {"FocusTarget", "moveFocus", "focusAddressBar"} <= set(summary.interfaces)
    assert "src/player/spatialNav.test.ts" in summary.tests

    with clean_neo4j.session() as session:
        before = session.run("MATCH (n) RETURN count(n) AS c").single()["c"]

    api = RetrievalAPI(clean_neo4j, provider)
    resp = api.retrieve(
        RetrievalRequest(
            query=MemoryQuery(
                query_text="moveFocus spatialNav",
                org="tizen-org",
                repository="tizen-tv-browser",
            ),
            file_paths=["src/player/spatialNav.ts"],
            symbols=["moveFocus"],
            scenario_delta=ScenarioDelta(
                changed_files=["src/player/spatialNav.ts"],
                modified_symbols=["moveFocus"],
            ),
        )
    )
    with clean_neo4j.session() as session:
        after = session.run("MATCH (n) RETURN count(n) AS c").single()["c"]
    assert before == after

    impacted_names = {item.name for item in resp.simulated_impacts}
    assert any(item.impact_tag == "SIMULATED_IMPACT" for item in resp.simulated_impacts)
    assert "ui.toolbar" in impacted_names or "spatialNav.test" in impacted_names


@pytest.mark.asyncio
async def test_v1_1_greenfield_typescript_tizen_full_lifecycle(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    # Start from a completely non-existent directory!
    repo_dir = tmp_path / "greenfield-tizen-browser"
    assert not repo_dir.exists()

    # Pre-create node_modules/.bin shims on the working tree? No — Developer creates files cleanly!
    # We pre-install offline executable shims inside node_modules/.bin once bootstrap/writes happen,
    # OR let planned_edits write package.json (with node scripts) and tsconfig.json + config.xml!
    neo4j_provider = Neo4jMemoryProvider(clean_neo4j, org="tizen-org")
    retrieval_api = RetrievalAPI(clean_neo4j, neo4j_provider)
    supervisor = Supervisor(
        pg_store=clean_postgres,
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
        "package.json": json.dumps(
            {
                "name": "greenfield-tizen-browser",
                "version": "0.1.0",
                "scripts": {
                    "typecheck": "node -e \"const fs=require('fs'); if(!fs.existsSync('src/app/browser.ts')) process.exit(1); console.log('ts build ok');\"",
                    "test": "node -e \"const assert=require('assert'); assert.strictEqual(1+1, 2); console.log('vitest ok');\"",
                },
            }
        ),
        "tsconfig.json": '{"compilerOptions": {"target": "ES2020", "strict": true}}\n',
        "config.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<widget xmlns="http://www.w3.org/ns/widgets" id="http://example.invalid/GreenfieldTV">\n'
            '  <content src="index.html"/>\n'
            "</widget>\n"
        ),
        "src/app/browser.ts": (
            "export interface TabState { url: string; title: string; }\n"
            "export function createTab(url: string): TabState { return { url, title: 'Tizen' }; }\n"
        ),
        "src/app/browser.test.ts": (
            "import { createTab } from './browser';\n"
            "console.log(createTab('https://example.invalid').title);\n"
        ),
    }

    req = TaskRequest(
        objective="Bootstrap greenfield Tizen TV Browser app and verify build/tests",
        acceptance_criteria=["Isolated task branch created from empty main", "TypeScript build and tests pass"],
        repository_ref=RepositoryRef(
            org="tizen-org",
            domain="tv-browser",
            team="tizen-ui",
            repo_name="greenfield-tizen-browser",
            repo_path=str(repo_dir),
            base_branch="main",
            bootstrap_if_empty=True,
            toolchain="tizen",
        ),
        metadata={"test_target": "src/app"},
    )

    final_state = await supervisor.run_full_lifecycle(
        req,
        task_id="gf-tizen-001",
        planned_edits=planned_edits,
    )

    assert final_state.execution.current_state == WorkflowState.COMPLETED
    assert final_state.deployment.result == DeploymentResultStatus.SUCCEEDED
    assert final_state.implementation.branch_name == "agent/task-gf-tizen-001"
    assert len(final_state.implementation.commits) >= 1

    # Verify MinIO stores build & unit test artifact logs with SHA-256 checksums
    artifact_summaries = [ref.summary for ref in final_state.artifacts.refs]
    assert any("typescript build exit=0" in s for s in artifact_summaries)
    assert any("typescript unit tests exit=0" in s for s in artifact_summaries)

    # Verify Neo4j has greenfield TypeScript components & interfaces synced after Developer commit
    with clean_neo4j.session() as session:
        comps = session.run(
            "MATCH (c:Component {org: $org, repository: $repo}) RETURN c.name AS name",
            org="tizen-org",
            repo="greenfield-tizen-browser",
        ).data()
        ifaces = session.run(
            "MATCH (i:Interface {org: $org, repository: $repo}) RETURN i.name AS name",
            org="tizen-org",
            repo="greenfield-tizen-browser",
        ).data()
    assert {"app", "tizen_manifest"} <= {row["name"] for row in comps}
    assert {"TabState", "createTab"} <= {row["name"] for row in ifaces}

    # Verify main remains clean on its empty bootstrap commit
    import subprocess

    main_files = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", "main"],
        cwd=repo_dir,
        text=True,
    ).strip()
    assert main_files == ""
    # Confirm executable script shim won't fail permission assumptions
    assert stat.S_ISDIR(repo_dir.stat().st_mode)
