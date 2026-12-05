"""Live Gemini Control Plane Vertical Slice on Tizen TV Browser Workspace.

Executes a full end-to-end engineering lifecycle (`RECEIVED -> COMPLETED`)
with live Gemini models (`CONTROL_PLANE_LLM_MODE=gemini`), Dockerized Node 20
TypeScript/Vite/Vitest builds (`CONTROL_PLANE_DOCKER_TOOLCHAIN=true`),
Neo4j Living Skill/Procedure + Lesson ingestion (`ADR-020`), and local Docker
preview deployment (`nginx:alpine` at `http://127.0.0.1:8088/`) without touching
physical Samsung TV or Proxmox hosts.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import CONFIG_DIR, ControlPlaneSettings, load_profile_config
from control_plane.domain import (
    AgentProfileName,
    BindingSlotKind,
    Capability,
    ConcreteBinding,
    LocalBindingManifest,
    RepositoryRef,
    TaskRequest,
)
from control_plane.memory.contracts import EvidenceRef, MemoryQuery
from control_plane.memory.providers.neo4j_graph import (
    Neo4jMemoryProvider,
    build_embedding_provider,
)
from control_plane.memory.providers.schema import apply_neo4j_schema, create_neo4j_driver
from control_plane.memory.skill_registry import SkillRegistry
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.overlay_simulator import ScenarioDelta
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest
from control_plane.tools.providers.declarative_deploy import DeclarativeDeployProvider
from control_plane.tools.providers.verification_tools import (
    HttpSmokeToolProvider,
    ObservabilityToolProvider,
    PlaywrightBrowserToolProvider,
)
from control_plane.tools.workspace import LocalBranchWorkspace

DEFAULT_TASK_ID = "live-tizen-browser-001"

OBJECTIVE = r"""
Build a clean, greenfield Samsung Tizen 6.5 TV Web Browser MVP in TypeScript + Vite + Vitest,
compatible with Chromium 85 over file:// AND previewable via local Docker nginx on port 8088.

Implement ALL of the following files using code_write:
1. `package.json`: name `tizen-tv-browser`, version `0.1.0`, `type: "module"`, scripts:
   - `"build": "tsc --noEmit && vite build"`
   - `"test": "vitest run"`
   - devDependencies: `"typescript": "^5.6.3"`, `"vite": "^5.4.11"`, `"vitest": "^2.1.8"`
2. `tsconfig.json`: strict TypeScript targeting `ES2019`, `module: "ESNext"`, `moduleResolution: "Bundler"`, `lib: ["ES2019", "DOM"]`, `noEmit: true`, `skipLibCheck: true`, `include: ["src", "tests"]`.
3. `vite.config.ts`: target `es2019`, `cssTarget: "chrome85"`, `base: "./"`, `root: "src"`, `build.outDir: "../dist"`, `emptyOutDir: true`, `modulePreload: false`, `cssCodeSplit: false`, `rollupOptions.output.format: "iife"`, `entryFileNames: "assets/app.js"`, `assetFileNames: "assets/app[extname]"`. Include a small Vite plugin whose `transformIndexHtml` (order `post`) replaces `type="module"` and `crossorigin` so classic `<script defer>` runs cleanly over `file://` in Tizen 6.5 Chromium 85, and whose `closeBundle` copies `config.xml` and creates `dist/version.txt` containing `"0.1.0"`.
4. `config.xml`: valid Samsung Tizen 6.5 `<widget>` manifest with `id="http://tizen-tv-browser.invalid/app"`, `version="0.1.0"`, `<name>Tizen TV Browser</name>`, `<content src="index.html"/>`, `<tizen:application id="TizenBrwsr.App" package="TizenBrwsr" required_version="5.5"/>`, `<tizen:setting hwkey-event="enable" .../>`, internet + `tv.inputdevice` privileges, `<tizen:profile name="tv-samsung"/>`.
5. `src/navigation/spatialNav.ts`: Export pure TypeScript TV remote directional navigation helpers (`Direction`, `FocusableRect`, `NavItem`, `findNextFocusId`) using geometric centroid + overlap scoring for `ArrowUp`, `ArrowDown`, `ArrowLeft`, `ArrowRight`, plus `isBackKey(key, keyCode)` handling `Escape`, `Backspace`, and Tizen remote Back key `10009`.
6. `src/browser/tabManager.ts`: Export pure TypeScript `BrowserTab`, `BookmarkItem`, `TabManager` class handling URL normalization (`example.com` -> `https://example.com`), multiple tabs (`openTab`, `closeTab`, `switchTab`), per-tab back/forward history (`navigate`, `goBack`, `goForward`, `canGoBack`, `canGoForward`), and speed-dial bookmarks (`DEFAULT_BOOKMARKS`). No `?.` or `??` operators anywhere in `src/`!
7. `src/styles/app.css`: Crisp 1080p TV dark UI theme with high-contrast `:focus` / `.is-focused` ring, top toolbar (Back, Forward, Reload, Address Input, Go, New Tab), tab strip, speed-dial grid, status bar, and sandboxed preview frame. Avoid `backdrop-filter`.
8. `src/index.html` & `src/main.ts`: Wire `TabManager` and `SpatialNav` to DOM elements (`address-input`, `btn-back`, `btn-forward`, `btn-reload`, `btn-go`, `btn-new-tab`, `tab-bar`, `speed-dial`, `browser-frame`, `status-banner`), supporting both mouse clicks and TV D-pad `keydown` navigation, and persisting `version.txt` display in status footer.
9. `tests/browser.test.ts`: Comprehensive Vitest unit tests verifying `TabManager` URL normalization, history back/forward, tab open/close/switch, and `SpatialNav` directional selection + Tizen Back keyCode `10009`.
10. `scripts/preview_docker.mjs` & `deploy/targets.yaml`:
   - `scripts/preview_docker.mjs`: Node ES module compatible with Node 16+ (use `import { execFileSync } from "child_process"; import fs from "fs"; import http from "http";` — DO NOT use global `fetch`) using `execFileSync` (strictly NO shell interpolation) supporting commands `deploy <container> <port> <version>`, `verify <port>`, and `rollback <container> <port> <version>`:
     * `deploy` / `rollback`: ignores non-existent container on `docker rm -f <container>` (`try { execFileSync(...) } catch {}`), ensures `dist/` exists, writes `<version>` to `dist/version.txt`, and executes `docker run -d --name <container> -p 127.0.0.1:<port>:80 -v ${process.cwd()}/dist:/usr/share/nginx/html:ro nginx:alpine`, printing `deployed=<version>`.
     * `verify`: uses `http.get(\`http://127.0.0.1:${port}/version.txt\`, ...)` to read HTTP response and prints `active_version=<trimmed_body>`.
   - `deploy/targets.yaml`: declares `targets.local_preview` with `required_bindings: ["PREVIEW_CONTAINER", "PREVIEW_PORT"]`, `deploy` running `["node", "scripts/preview_docker.mjs", "deploy", "${PREVIEW_CONTAINER}", "${PREVIEW_PORT}", "${ARTIFACT_VERSION}"]`, `verify_version` running `["node", "scripts/preview_docker.mjs", "verify", "${PREVIEW_PORT}"]` with `version_regex: "active_version=([A-Za-z0-9._-]+)"`, and `rollback` running `["node", "scripts/preview_docker.mjs", "rollback", "${PREVIEW_CONTAINER}", "${PREVIEW_PORT}", "${TARGET_VERSION}"]`.

After writing files, run `install_dependencies`, `run_build`, and `run_unit_tests(target="tests")` until green, then `git_commit` on the task branch.
""".strip()


def _seed_living_tizen_skill(neo4j_provider: Neo4jMemoryProvider) -> tuple[str, str]:
    skill_registry = SkillRegistry(
        neo4j_provider,
        org="tizen-org",
        domain="tv-browser",
        team="tizen-team",
    )
    spec = SkillRegistry.load_skill_file(CONFIG_DIR / "skills" / "tizen_wgt_deploy.yaml")
    manifest = LocalBindingManifest(
        manifest_id="bind-tizen-local-preview",
        bindings={
            "deploy_capability": ConcreteBinding(
                slot_name="deploy_capability",
                kind=BindingSlotKind.TOOL_CAPABILITY,
                target_capability=Capability.DEPLOYMENT,
                target_tool_provider="declarative_deployer",
            ),
            "TV_IP": ConcreteBinding(
                slot_name="TV_IP",
                kind=BindingSlotKind.PARAMETER,
                parameter_value="127.0.0.1",
            ),
            "TIZEN_APP_ID": ConcreteBinding(
                slot_name="TIZEN_APP_ID",
                kind=BindingSlotKind.PARAMETER,
                parameter_value="TizenBrwsr.App",
            ),
        },
    )
    proc_res = skill_registry.register_skill(
        spec,
        task_id="live-skill-bootstrap",
        repository="*",
        local_binding_manifest=manifest,
        available_capabilities={Capability.DEPLOYMENT, Capability.BUILD},
        activate=True,
    )
    lesson_stmt = (
        "Samsung Tizen 6.5 (Chromium 85) blocks script type='module' over file://, "
        "optional chaining (?.) and nullish coalescing (??) unless transpiled to ES2019 IIFE, "
        "and heavy CSS backdrop-filter blurs degrade TV frame rates."
    )
    lesson_ev = EvidenceRef(
        evidence_id="ev-tizen65-chromium85-audit",
        uri="s3://control-plane-artifacts/skills/chromium85-audit.log",
        sha256=hashlib.sha256(lesson_stmt.encode("utf-8")).hexdigest(),
        summary="Tizen 6.5 Chromium 85 compatibility constraint audit",
    )
    lesson_res = skill_registry.record_skill_lesson(
        procedure_urn=proc_res.memory_id,
        lesson_id="tizen65-chromium85-es2019-iife",
        statement=lesson_stmt,
        summary="Tizen 6.5 Chromium 85 requires ES2019 IIFE without type=module or backdrop-filter",
        task_id="live-skill-bootstrap",
        repository="*",
        evidence_refs=[lesson_ev],
    )
    return proc_res.memory_id, lesson_res.memory_id


def _query_postgres_telemetry(pg: PostgresStateStore, task_id: str) -> list[dict[str, Any]]:
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT profile, runtime_id, tokens_used, tool_calls, duration_ms, recorded_at
            FROM usage_telemetry
            WHERE task_id = %s
            ORDER BY recorded_at ASC
            """,
            (task_id,),
        )
        return [dict(r) for r in cur.fetchall()]


def _print_git_summary(repo_dir: Path) -> None:
    branches = subprocess.check_output(["git", "branch", "-a"], cwd=repo_dir, text=True).strip()
    log_main = subprocess.check_output(
        ["git", "log", "main", "-n", "1", "--oneline"], cwd=repo_dir, text=True
    ).strip()
    log_head = subprocess.check_output(
        ["git", "log", "HEAD", "-n", "3", "--oneline"], cwd=repo_dir, text=True
    ).strip()
    print("=== Git Verification ===")
    print("Branches:\n" + branches)
    print(f"main HEAD: {log_main}")
    print("task HEAD:\n" + log_head)


async def run_live_slice(
    repo_dir: Path,
    *,
    task_id: str,
    port: int,
    resume_deploy: bool = False,
) -> None:
    if not os.getenv("GEMINI_API_KEY"):
        raise RuntimeError("GEMINI_API_KEY must be set in the environment for live execution")

    os.environ["CONTROL_PLANE_LLM_MODE"] = "gemini"
    os.environ["CONTROL_PLANE_DOCKER_TOOLCHAIN"] = "true"
    os.environ.setdefault("CONTROL_PLANE_NODE_IMAGE", "node:20-bookworm-slim")

    settings = ControlPlaneSettings()
    pg = PostgresStateStore(settings.postgres_dsn)
    pg.apply_migrations()

    driver = create_neo4j_driver(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    apply_neo4j_schema(driver, vector_dimensions=settings.embedding_dimensions)
    embedder = build_embedding_provider(settings)
    neo4j_provider = Neo4jMemoryProvider(driver, org="tizen-org", embedder=embedder)
    retrieval_api = RetrievalAPI(driver, neo4j_provider)

    minio = MinioArtifactStore(
        endpoint=settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        bucket=settings.minio_bucket,
        secure=settings.minio_secure,
    )
    minio.ensure_bucket()

    try:
        proc_urn, lesson_urn = _seed_living_tizen_skill(neo4j_provider)
        print(f"Seeded Living Skill Procedure={proc_urn}, Lesson={lesson_urn}")

        task_ws = LocalBranchWorkspace(
            repo_dir,
            task_id=task_id,
            base_branch="main",
            bootstrap_if_empty=True,
        )
        deploy_bindings = LocalBindingManifest(
            manifest_id="bind-local-preview",
            bindings={
                "PREVIEW_CONTAINER": ConcreteBinding(
                    slot_name="PREVIEW_CONTAINER",
                    kind=BindingSlotKind.PARAMETER,
                    parameter_value="tizen-tv-browser-preview",
                ),
                "PREVIEW_PORT": ConcreteBinding(
                    slot_name="PREVIEW_PORT",
                    kind=BindingSlotKind.PARAMETER,
                    parameter_value=str(port),
                ),
                "TV_IP": ConcreteBinding(
                    slot_name="TV_IP",
                    kind=BindingSlotKind.PARAMETER,
                    parameter_value="127.0.0.1",
                ),
                "TIZEN_APP_ID": ConcreteBinding(
                    slot_name="TIZEN_APP_ID",
                    kind=BindingSlotKind.PARAMETER,
                    parameter_value="TizenBrwsr.App",
                ),
            },
            is_valid=True,
        )
        decl_deploy = DeclarativeDeployProvider(
            task_ws,
            binding_manifest=deploy_bindings,
            artifact_store=minio,
        )

        supervisor = Supervisor(
            pg_store=pg,
            neo4j_provider=neo4j_provider,
            retrieval_api=retrieval_api,
            artifact_store=minio,
            extra_tool_providers=[
                decl_deploy,
                HttpSmokeToolProvider(live_http=True, timeout_seconds=10),
                PlaywrightBrowserToolProvider(healthy=True, check_passes=True),
                ObservabilityToolProvider(healthy=True, check_passes=True),
            ],
        )

        request = TaskRequest(
            objective=OBJECTIVE,
            acceptance_criteria=[
                "All changes live solely on agent/task branch; main untouched",
                "npm run build (tsc --noEmit + vite build in node:20 Docker) succeeds and emits ES2019 IIFE dist/",
                "npm test (vitest run in node:20 Docker) passes cleanly",
                "Local Docker nginx preview serves HTTP 200 on http://127.0.0.1:8088/",
            ],
            repository_ref=RepositoryRef(
                org="tizen-org",
                domain="tv-browser",
                team="tizen-team",
                repo_name="tizen-tv-browser",
                repo_path=str(repo_dir),
                base_branch="main",
                bootstrap_if_empty=True,
                toolchain="tizen",
            ),
            metadata={
                "test_target": "tests",
                "healthcheck_url": f"http://127.0.0.1:{port}/",
            },
        )

        if resume_deploy:
            existing_state = pg.get_task(task_id)
            if existing_state is None:
                raise RuntimeError(f"Cannot resume missing task_id={task_id!r}")
            final_state = await supervisor.deploy_and_verify(
                existing_state,
                artifact_version="0.1.0",
                environment="local_preview",
            )
        else:
            final_state = await supervisor.run_full_lifecycle(
                request,
                task_id=task_id,
                max_tokens=1500000,
                artifact_version="0.1.0",
                environment="local_preview",
            )

        print("\n=== Final TaskState Summary ===")
        print(
            json.dumps(
                {
                    "task_id": final_state.identity.task_id,
                    "state": final_state.execution.current_state.value,
                    "version": final_state.identity.version,
                    "branch_name": final_state.implementation.branch_name,
                    "changed_files": final_state.implementation.changed_files,
                    "commits": final_state.implementation.commits,
                    "qa_verdict": final_state.qa.verdict.value,
                    "review_decision": final_state.review.decision.value,
                    "deployment_result": final_state.deployment.result.value,
                    "verification_verdict": final_state.verification.verdict.value,
                    "tokens_used": final_state.budgets.tokens_used,
                    "tool_calls": final_state.budgets.tool_calls,
                    "artifacts_count": len(final_state.artifacts.refs),
                },
                indent=2,
            )
        )

        print("\n=== Usage Telemetry (PostgreSQL) ===")
        for row in _query_postgres_telemetry(pg, task_id):
            prof_cfg = load_profile_config(AgentProfileName(row["profile"]))
            print(
                f"- profile={row['profile']} model={prof_cfg.llm_model} "
                f"tokens={row['tokens_used']} tools={row['tool_calls']} ms={row['duration_ms']}"
            )

        with driver.session() as session:
            topo_counts = session.run(
                """
                MATCH (n)
                WHERE n.org = 'tizen-org' AND n.repository = 'tizen-tv-browser'
                RETURN labels(n)[0] AS label, count(n) AS cnt
                ORDER BY label
                """
            ).data()
        print("\n=== Neo4j Topology (tizen-tv-browser) ===")
        print(json.dumps(topo_counts, indent=2))

        if final_state.implementation.changed_files:
            ret_resp = retrieval_api.retrieve(
                RetrievalRequest(
                    query=MemoryQuery(
                        query_text="Tizen TV browser spatial navigation Chromium 85",
                        org="tizen-org",
                        repository="tizen-tv-browser",
                    ),
                    file_paths=final_state.implementation.changed_files[:3],
                    scenario_delta=ScenarioDelta(
                        changed_files=final_state.implementation.changed_files[:3]
                    ),
                )
            )
            print(f"Retrieval hits={len(ret_resp.hits)}, SIMULATED_IMPACT={len(ret_resp.simulated_impacts)}")

        _print_git_summary(repo_dir)
    finally:
        driver.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run live Gemini Control Plane Tizen TV Browser slice.")
    parser.add_argument("--repo-dir", type=Path, required=True)
    parser.add_argument("--task-id", default=DEFAULT_TASK_ID)
    parser.add_argument("--port", type=int, default=8088)
    parser.add_argument("--resume-deploy", action="store_true")
    args = parser.parse_args()
    asyncio.run(
        run_live_slice(
            args.repo_dir.resolve(),
            task_id=args.task_id,
            port=args.port,
            resume_deploy=args.resume_deploy,
        )
    )


if __name__ == "__main__":
    main()
