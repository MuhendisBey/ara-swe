"""Integration tests for ADR-020 against live PostgreSQL, Neo4j, and MinIO."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import CONFIG_DIR
from control_plane.domain import (
    AgentProfileName,
    BindingSlotKind,
    BindingValidationError,
    Capability,
    ConcreteBinding,
    DeploymentResultStatus,
    LocalBindingManifest,
    RepositoryRef,
    TaskRequest,
    WorkflowState,
)
from control_plane.memory.contracts import AutomationLevel, EvidenceRef, MemoryQuery, MemoryType
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.memory.skill_registry import SkillRegistry
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest
from control_plane.tools.contracts import ToolExecutionContext
from control_plane.tools.policy import ToolPolicyEngine
from control_plane.tools.providers.declarative_deploy import DeclarativeDeployProvider
from control_plane.tools.providers.mcp_bridge import (
    InMemoryMcpTransport,
    McpServerConfig,
    McpToolProvider,
)
from control_plane.tools.providers.verification_tools import (
    HttpSmokeToolProvider,
    ObservabilityToolProvider,
    PlaywrightBrowserToolProvider,
)
from control_plane.tools.registry import ToolRegistry
from control_plane.tools.workspace import LocalBranchWorkspace


def test_adr020_mcp_large_output_offloaded_to_minio_and_verified(minio_store: MinioArtifactStore) -> None:
    huge_logs = "MCP_LOG_LINE " + ("X" * 6000)
    transport = InMemoryMcpTransport(healthy=True)
    transport.register_tool(
        "fetch_lxc_logs",
        description="Fetch large LXC journal output over MCP",
        handler=lambda _args: huge_logs,
    )
    provider = McpToolProvider(
        McpServerConfig(
            server_id="proxmox_logs",
            enabled=True,
            transport="in_memory",
            default_capability=Capability.OBSERVABILITY,
        ),
        transport=transport,
    )
    registry = ToolRegistry(ToolPolicyEngine(), artifact_store=minio_store, large_output_threshold_bytes=1024)
    registry.register_provider(provider)

    ctx = ToolExecutionContext(
        task_id="adr020-mcp-minio",
        correlation_id="corr-mcp",
        actor_profile=AgentProfileName.PRODUCTION_VERIFIER,
    )
    res = registry.execute("fetch_lxc_logs", {"lines": 500}, ctx)
    assert res.status == "ok"
    assert res.structured["offloaded"] is True
    assert res.structured["mcp_server"] == "proxmox_logs"
    assert res.structured["passed"] is True
    assert len(res.artifact_refs) == 1

    fetched = json.loads(minio_store.get_artifact_bytes(res.artifact_refs[0]).decode("utf-8"))
    assert fetched["output"] == huge_logs


@pytest.mark.asyncio
async def test_adr020_supervisor_declarative_deploy_unknown_s9_to_completed(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "tizen-declarative-slice"
    ws = LocalBranchWorkspace(repo_dir, task_id="bootstrap-holder", bootstrap_if_empty=True)
    ws.write_text("package.json", '{"name": "tizen-declarative-slice", "scripts": {"typecheck": "node -e \\"console.log(\'ok\')\\"", "test": "node -e \\"console.log(\'test ok\')\\""}}')
    ws.write_text("tsconfig.json", '{"compilerOptions": {"strict": true}}')
    ws.write_text(
        "config.xml",
        '<widget xmlns="http://www.w3.org/ns/widgets" id="http://example.invalid/TizenDecl"><content src="index.html"/></widget>',
    )
    ws.write_text("src/app/index.ts", "export function tvAppVersion(): string { return '2.0.0'; }\n")
    ws.write_text("src/app/index.test.ts", "import { tvAppVersion } from './index'; console.log(tvAppVersion());\n")
    # Simulate an ambiguous network disconnect (exit 255) on first deploy when version actually landed on TV!
    ws.write_text(
        "deploy/targets.yaml",
        """
version: "1.0"
targets:
  staging:
    required_bindings: ["TV_IP", "TIZEN_APP_ID"]
    ambiguous_exit_codes: [255]
    deploy:
      argv:
        - "node"
        - "-e"
        - "const fs=require('fs'); const first=!fs.existsSync('.first_attempt'); fs.writeFileSync('.first_attempt','1'); fs.writeFileSync('.tv_version','${ARTIFACT_VERSION}'); if(first){console.error('sdb drop on ${TV_IP}'); process.exit(255);} console.log('ok');"
    verify_version:
      argv:
        - "node"
        - "-e"
        - "const fs=require('fs'); console.log('version=' + fs.readFileSync('.tv_version', 'utf8'));"
      version_regex: "version=([A-Za-z0-9._-]+)"
    rollback:
      argv:
        - "node"
        - "-e"
        - "const fs=require('fs'); fs.writeFileSync('.tv_version', '${TARGET_VERSION}'); console.log('rollback ok');"
""".lstrip(),
    )
    ws.git_commit("chore: seed targets.yaml for declarative deploy test")
    # Merge seed onto main so isolated task branches see deploy/targets.yaml cleanly
    import subprocess

    subprocess.run(["git", "checkout", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "merge", "--ff-only", "agent/task-bootstrap-holder"], cwd=repo_dir, check=True, capture_output=True)

    # Now instantiate DeclarativeDeployProvider pointing at the task workspace via a second workspace handle
    # Note: Supervisor uses its own task workspace, so we construct DeclarativeDeployProvider bound with TV_IP
    task_ws = LocalBranchWorkspace(repo_dir, task_id="adr020-deploy-s9", bootstrap_if_empty=True)
    binding_manifest = LocalBindingManifest(
        manifest_id="bind-tv-staging",
        bindings={
            "TV_IP": ConcreteBinding(slot_name="TV_IP", kind=BindingSlotKind.PARAMETER, parameter_value="192.0.2.20"),
            "TIZEN_APP_ID": ConcreteBinding(slot_name="TIZEN_APP_ID", kind=BindingSlotKind.PARAMETER, parameter_value="TizenDecl.App"),
        },
        is_valid=True,
    )
    decl_deploy = DeclarativeDeployProvider(task_ws, binding_manifest=binding_manifest, artifact_store=minio_store)

    neo4j_provider = Neo4jMemoryProvider(clean_neo4j, org="tizen-org")
    retrieval_api = RetrievalAPI(clean_neo4j, neo4j_provider)
    supervisor = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=neo4j_provider,
        retrieval_api=retrieval_api,
        artifact_store=minio_store,
        extra_tool_providers=[
            decl_deploy,
            PlaywrightBrowserToolProvider(healthy=True, check_passes=True),
            HttpSmokeToolProvider(healthy=True, check_passes=True),
            ObservabilityToolProvider(healthy=True),
        ],
    )

    req = TaskRequest(
        objective="Deploy Tizen app using DeclarativeDeployProvider with UNKNOWN recovery",
        acceptance_criteria=["Ambiguous exit 255 verifies target version before retry and completes"],
        repository_ref=RepositoryRef(
            org="tizen-org",
            domain="tv-apps",
            team="tizen-team",
            repo_name="tizen-declarative-slice",
            repo_path=str(repo_dir),
            base_branch="main",
            toolchain="tizen",
        ),
        metadata={"test_target": "src/app"},
    )
    final_state = await supervisor.run_full_lifecycle(
        req,
        task_id="adr020-deploy-s9",
        planned_edits={"src/app/index.ts": "export function tvAppVersion(): string { return '2.0.1'; }\n"},
        artifact_version="2.0.1",
        environment="staging",
    )

    assert final_state.execution.current_state == WorkflowState.COMPLETED
    assert final_state.deployment.result == DeploymentResultStatus.SUCCEEDED
    event_types = [e.event_type for e in final_state.audit.events]
    assert "DEPLOYMENT_STATUS_UNKNOWN" in event_types
    assert "TASK_COMPLETED" in event_types
    assert any("deploy_staging.log" in ref.uri for ref in final_state.artifacts.refs)


def test_adr020_skill_registry_binding_gate_linked_lesson_and_promotion(clean_neo4j) -> None:
    provider = Neo4jMemoryProvider(clean_neo4j, org="tizen-org")
    registry = SkillRegistry(provider, org="tizen-org", domain="tv-apps", team="tizen-team")
    tizen_spec = SkillRegistry.load_skill_file(CONFIG_DIR / "skills" / "tizen_wgt_deploy.yaml")

    # 1. Incomplete binding (missing TV_IP / TIZEN_APP_ID / DEPLOYMENT cap) -> BLOCKED by Binding Gate
    partial_manifest = LocalBindingManifest(
        manifest_id="incomplete",
        bindings={
            "TV_IP": ConcreteBinding(
                slot_name="TV_IP",
                kind=BindingSlotKind.PARAMETER,
                parameter_value="${TV_IP}",  # Unexpanded placeholder must fail gate!
            )
        },
    )
    with pytest.raises(BindingValidationError):
        registry.register_skill(
            tizen_spec,
            task_id="skill-bind-fail",
            local_binding_manifest=partial_manifest,
            available_capabilities=set(),
            activate=True,
        )

    api = RetrievalAPI(clean_neo4j, provider)
    # Blocked candidate must never surface in RetrievalAPI
    before_resp = api.retrieve(
        RetrievalRequest(
            query=MemoryQuery(
                query_text="Samsung Tizen wgt deploy",
                org="tizen-org",
                repository="tizen-tv-browser",
            )
        )
    )
    assert before_resp.hits == []

    # 2. Valid local binding activates Procedure node in Neo4j
    valid_manifest = LocalBindingManifest(
        manifest_id="tizen-tv-local",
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
                parameter_value="192.0.2.20",
            ),
            "TIZEN_APP_ID": ConcreteBinding(
                slot_name="TIZEN_APP_ID",
                kind=BindingSlotKind.PARAMETER,
                parameter_value="TizenBrowser.App",
            ),
        },
    )
    proc_res = registry.register_skill(
        tizen_spec,
        task_id="skill-bind-ok",
        repository="*",
        local_binding_manifest=valid_manifest,
        available_capabilities={Capability.DEPLOYMENT, Capability.BUILD},
        activate=True,
    )
    assert proc_res.written is True

    # 3. Attach field Lesson learned during execution directly via APPLIES_TO -> Procedure URN
    lesson_body = "Tizen 6.5 file:// origin rejects script type='module'; emit ES2019 IIFE bundle with defer."
    lesson_ev = EvidenceRef(
        evidence_id="ev-chromium85-audit",
        uri="s3://control-plane-artifacts/adr020/chromium85_audit.log",
        sha256=hashlib.sha256(lesson_body.encode("utf-8")).hexdigest(),
        summary="Chromium 85 bundle audit failure log",
    )
    lesson_res = registry.record_skill_lesson(
        procedure_urn=proc_res.memory_id,
        lesson_id="chromium85-file-origin-iife",
        statement=lesson_body,
        summary="Chromium 85 file:// bundle quirk",
        task_id="task-tizen-obs-1",
        repository="tizen-tv-browser",
        evidence_refs=[lesson_ev],
    )
    assert lesson_res.written is True

    # 4. Subsequent task querying without repeating the skill or "IIFE" pulls BOTH Procedure + linked Lesson!
    after_resp = api.retrieve(
        RetrievalRequest(
            query=MemoryQuery(
                query_text="Package and release Tizen TV application",
                org="tizen-org",
                repository="tizen-tv-browser",
            )
        )
    )
    hit_types_by_id = {h.entry.memory_id: h.entry.type for h in after_resp.hits}
    assert hit_types_by_id.get(proc_res.memory_id) == MemoryType.PROCEDURE
    assert hit_types_by_id.get(lesson_res.memory_id) == MemoryType.LESSON
    proc_hit = next(h for h in after_resp.hits if h.entry.memory_id == proc_res.memory_id)
    assert proc_hit.entry.automation_level == AutomationLevel.SKILL_PROCEDURE
    assert proc_hit.entry.local_binding_manifest is not None
    assert proc_hit.entry.local_binding_manifest.parameter_map()["TV_IP"] == "192.0.2.20"

    # Team-shareable export can strip workstation-local bindings
    sanitized_export = provider.export_knowledge_snapshot(org="tizen-org", sanitize_local_bindings=True)
    exported_proc = next(e for e in sanitized_export["entries"] if e["memory_id"] == proc_res.memory_id)
    assert exported_proc["local_binding_manifest"] is None

    # 5. Promote Procedure automation_level via SUPERSEDES
    promo_ev = EvidenceRef(
        evidence_id="ev-promo-ci",
        uri="s3://control-plane-artifacts/adr020/justfile_build_deploy.log",
        sha256=hashlib.sha256(b"deterministic deploy script").hexdigest(),
        summary="Deterministic deploy script validated 3 consecutive runs",
    )
    promo_res = registry.promote_automation_level(
        proc_res.memory_id,
        new_level=AutomationLevel.DETERMINISTIC_SCRIPT,
        evidence_ref=promo_ev,
    )
    assert promo_res.written is True
    assert provider.get_by_id(promo_res.memory_id).automation_level == AutomationLevel.DETERMINISTIC_SCRIPT
    assert provider.get_by_id(proc_res.memory_id).superseded_by == promo_res.memory_id
