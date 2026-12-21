"""Unified Control Plane CLI entrypoint (`control-plane run | deploy | skill import | topology sync`) (ADR-021)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import ControlPlaneSettings
from control_plane.domain.enums import Capability, Verdict, WorkflowState
from control_plane.domain.epic import EpicPlan
from control_plane.domain.task_state import RepositoryRef
from control_plane.memory.providers.neo4j_graph import (
    Neo4jMemoryProvider,
    build_embedding_provider,
)
from control_plane.memory.providers.schema import apply_neo4j_schema, create_neo4j_driver
from control_plane.memory.skill_importer import MarkdownSkillImporter
from control_plane.memory.topology_sync import TopologySyncWorker
from control_plane.orchestration.epic_orchestrator import EpicOrchestrator
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI
from control_plane.security.binding_extractor import load_local_binding_manifest


def _parse_kv_pairs(pairs: list[str] | None) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in pairs or []:
        if "=" not in item:
            raise ValueError(f"Expected KEY=VALUE for --set, got {item!r}")
        key, val = item.split("=", 1)
        parsed[key.strip()] = val.strip()
    return parsed


def _resolve_repo_identity(args: argparse.Namespace, repo_dir: Path) -> RepositoryRef:
    repo_name = getattr(args, "repo_name", None) or repo_dir.name
    return RepositoryRef(
        org=args.org,
        domain=args.domain,
        team=args.team,
        repo_name=repo_name,
        repo_path=str(repo_dir),
        base_branch=args.base_branch,
        bootstrap_if_empty=True,
        toolchain=args.toolchain,
    )


def _add_common_repo_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo-dir", type=Path, required=True, help="Target Git repository path.")
    parser.add_argument("--org", default="default-org", help="Repository org namespace.")
    parser.add_argument("--domain", default="software-engineering", help="Repository domain namespace.")
    parser.add_argument("--team", default="core-platform", help="Repository team namespace.")
    parser.add_argument("--repo-name", default=None, help="Override repository name (defaults to dir name).")
    parser.add_argument("--base-branch", default="main", help="Protected base branch name (default: main).")
    parser.add_argument("--toolchain", default=None, help="Optional explicit toolchain override (python|typescript|tizen|rust|c|cpp|bash|perl).")
    parser.add_argument("--bindings-file", type=Path, default=None, help="Local bindings YAML path (defaults to ~/.control-plane/bindings/<repo>.yaml).")
    parser.add_argument(
        "--set",
        dest="set_bindings",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Explicit local binding parameter override (repeatable).",
    )
    parser.add_argument(
        "--llm-mode",
        choices=("gemini", "deterministic"),
        default=None,
        help="Override CONTROL_PLANE_LLM_MODE for this run.",
    )
    parser.add_argument("--report-out", type=Path, default=None, help="Optional path to write JSON execution report.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="control-plane",
        description="Agent Runtime-Agnostic Software Engineering Control Plane CLI (ADR-021).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser(
        "run",
        help="Scrub prompt bindings, plan vertical slices, seed Neo4j rules, execute Developer->QA->Reviewer, and optionally deploy.",
    )
    _add_common_repo_flags(run_p)
    prompt_grp = run_p.add_mutually_exclusive_group(required=False)
    prompt_grp.add_argument("--prompt", type=str, default=None, help="Inline master prompt text.")
    prompt_grp.add_argument("--prompt-file", type=Path, default=None, help="Path to markdown/text master prompt file.")
    run_p.add_argument("--plan-only", action="store_true", help="Only extract bindings and generate validated EpicPlan.")
    run_p.add_argument("--plan-out", type=Path, default=None, help="Write generated EpicPlan JSON to this path.")
    run_p.add_argument("--plan-file", type=Path, default=None, help="Execute a previously reviewed EpicPlan JSON file.")
    merge_grp = run_p.add_mutually_exclusive_group()
    merge_grp.add_argument("--auto-merge", dest="auto_merge", action="store_true", help="Auto-merge approved slice branches into base branch (default).")
    merge_grp.add_argument("--no-auto-merge", dest="auto_merge", action="store_false", help="Leave approved work on agent/task branches.")
    run_p.set_defaults(auto_merge=True)
    run_p.add_argument("--resume-from", default=None, help="Resume epic execution starting at slice_id.")
    run_p.add_argument(
        "--resume-verification",
        action="store_true",
        help="When resuming a slice with committed work on its branch, skip Developer and resume at QA->Reviewer.",
    )
    run_p.add_argument("--state-file", type=Path, default=None, help="Path to persistent epic state JSON file.")
    run_p.add_argument("--deploy-env", default=None, help="Optional target environment from deploy/targets.yaml to run on the final slice.")
    run_p.add_argument("--max-tokens", type=int, default=2_500_000, help="Per-slice token budget (default: 2500000).")
    run_p.add_argument("--artifact-version", default="0.1.0", help="Artifact version passed to deploy (default: 0.1.0).")

    dep_p = sub.add_parser(
        "deploy",
        help="Execute declarative deploy/targets.yaml deployment and production verification using local bindings.",
    )
    _add_common_repo_flags(dep_p)
    dep_p.add_argument("--env", required=True, help="Target environment name defined in deploy/targets.yaml.")
    dep_p.add_argument("--task-id", default=None, help="Optional existing APPROVED task_id to deploy and verify.")
    dep_p.add_argument("--prompt", type=str, default=None, help="Optional prompt/parameter text to extract updated bindings before deploy.")
    dep_p.add_argument("--healthcheck-url", default=None, help="Optional healthcheck URL override.")
    dep_p.add_argument("--artifact-version", default="0.1.0", help="Artifact version to deploy (default: 0.1.0).")
    dep_p.add_argument("--no-auto-rollback", action="store_true", help="Disable automatic rollback on verification failure.")

    skill_p = sub.add_parser("skill", help="Manage Neo4j-backed reusable Markdown skills.")
    skill_sub = skill_p.add_subparsers(dest="skill_command", required=True)
    imp_p = skill_sub.add_parser(
        "import",
        help="Import a standard SKILL.md (plus scripts/references) into MinIO + Neo4j Procedure with Binding Gate.",
    )
    imp_p.add_argument("skill_md_path", type=Path, help="Path to SKILL.md file.")
    imp_p.add_argument("--org", default="default-org", help="Organization namespace.")
    imp_p.add_argument("--domain", default="software-engineering", help="Domain namespace.")
    imp_p.add_argument("--team", default="core-platform", help="Team namespace.")
    imp_p.add_argument("--repo", default="*", help="Target repository applicability ('*' for global).")
    imp_p.add_argument("--bindings-file", type=Path, default=None, help="Optional LocalBindingManifest YAML.")
    imp_p.add_argument(
        "--set",
        dest="set_bindings",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Explicit binding parameter override (repeatable).",
    )
    imp_p.add_argument("--report-out", type=Path, default=None, help="Optional path to write JSON import report.")

    topo_p = sub.add_parser("topology", help="Synchronize repository topology into Neo4j.")
    topo_sub = topo_p.add_subparsers(dest="topology_command", required=True)
    sync_p = topo_sub.add_parser(
        "sync",
        help="Run baseline AST/TS/Tree-sitter topology sync with optional SCIP index enrichment.",
    )
    sync_p.add_argument("--repo-dir", type=Path, required=True, help="Target Git repository path.")
    sync_p.add_argument("--org", default="default-org", help="Organization namespace.")
    sync_p.add_argument("--domain", default="software-engineering", help="Domain namespace.")
    sync_p.add_argument("--team", default="core-platform", help="Team namespace.")
    sync_p.add_argument("--repo-name", default=None, help="Override repository name (defaults to dir name).")
    sync_p.add_argument(
        "--scip-index",
        type=Path,
        default=None,
        help="Optional path to .scip.json or binary .scip index artifact.",
    )
    sync_p.add_argument("--report-out", type=Path, default=None, help="Optional path to write JSON sync summary.")

    return parser


def _build_orchestrator(
    settings: ControlPlaneSettings,
    llm_mode: str,
    repo_ref: RepositoryRef,
) -> tuple[EpicOrchestrator, Any]:
    pg = PostgresStateStore(settings.postgres_dsn)
    pg.apply_migrations()
    driver = create_neo4j_driver(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    apply_neo4j_schema(driver, vector_dimensions=settings.embedding_dimensions)
    embedder = build_embedding_provider(settings)
    neo4j_provider = Neo4jMemoryProvider(
        driver,
        embedder=embedder,
        org=repo_ref.org,
        domain=repo_ref.domain,
        team=repo_ref.team,
    )
    retrieval = RetrievalAPI(driver, neo4j_provider)
    minio = MinioArtifactStore(
        endpoint=settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        bucket=settings.minio_bucket,
        secure=settings.minio_secure,
    )
    minio.ensure_bucket()
    orch = EpicOrchestrator(
        pg_store=pg,
        neo4j_provider=neo4j_provider,
        retrieval_api=retrieval,
        artifact_store=minio,
        settings=settings,
        llm_mode=llm_mode,
    )
    return orch, driver


def _write_json_if_requested(path: Path | None, payload: str) -> None:
    if path is None:
        return
    resolved = path.expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(payload + "\n", encoding="utf-8")


async def _run_command(args: argparse.Namespace, settings: ControlPlaneSettings, llm_mode: str) -> int:
    precomputed_plan: EpicPlan | None = None
    if args.plan_file is not None:
        precomputed_plan = EpicPlan.model_validate(
            json.loads(args.plan_file.expanduser().read_text(encoding="utf-8"))
        )

    if args.prompt is not None:
        raw_prompt = args.prompt
    elif args.prompt_file is not None:
        raw_prompt = args.prompt_file.expanduser().read_text(encoding="utf-8")
    elif (args.resume_from is not None or args.resume_verification) and args.state_file is not None:
        raw_prompt = f"Resume epic execution from slice {args.resume_from or 'pending'}"
    elif precomputed_plan is not None:
        raw_prompt = f"Execute approved plan {precomputed_plan.epic_id}"
    else:
        print("Error: --prompt or --prompt-file (or --plan-file / --resume-from with --state-file) is required.", file=sys.stderr)
        return 2

    explicit_bindings = _parse_kv_pairs(args.set_bindings)
    repo_dir = args.repo_dir.expanduser().resolve()
    repo_ref = _resolve_repo_identity(args, repo_dir)

    orch, driver = _build_orchestrator(settings, llm_mode, repo_ref)
    try:
        plan, report = await orch.run_epic(
            raw_prompt=raw_prompt,
            repository_ref=repo_ref,
            auto_merge=args.auto_merge,
            plan_only=args.plan_only,
            max_tokens_per_slice=args.max_tokens,
            deploy_env=args.deploy_env,
            bindings_file=args.bindings_file,
            explicit_bindings=explicit_bindings or None,
            artifact_version=args.artifact_version,
            resume_from=args.resume_from,
            resume_verification=args.resume_verification,
            state_file=args.state_file,
            precomputed_plan=precomputed_plan,
        )
    finally:
        driver.close()

    _write_json_if_requested(args.plan_out, plan.model_dump_json(indent=2))
    report_json = report.model_dump_json(indent=2)
    _write_json_if_requested(args.report_out, report_json)
    print(report_json)
    return 0 if report.overall_verdict == Verdict.PASS else 1


async def _deploy_command(args: argparse.Namespace, settings: ControlPlaneSettings, llm_mode: str) -> int:
    explicit_bindings = _parse_kv_pairs(args.set_bindings)
    repo_dir = args.repo_dir.expanduser().resolve()
    repo_ref = _resolve_repo_identity(args, repo_dir)

    orch, driver = _build_orchestrator(settings, llm_mode, repo_ref)
    try:
        record = await orch.deploy_target(
            repository_ref=repo_ref,
            environment=args.env,
            artifact_version=args.artifact_version,
            bindings_file=args.bindings_file,
            explicit_bindings=explicit_bindings or None,
            raw_prompt=args.prompt,
            task_id=args.task_id,
            healthcheck_url=args.healthcheck_url,
            auto_rollback=not args.no_auto_rollback,
        )
    finally:
        driver.close()

    record_json = record.model_dump_json(indent=2)
    _write_json_if_requested(args.report_out, record_json)
    print(record_json)
    return 0 if record.workflow_state == WorkflowState.COMPLETED else 1


def _skill_import_command(args: argparse.Namespace, settings: ControlPlaneSettings) -> int:
    driver = create_neo4j_driver(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    apply_neo4j_schema(driver, vector_dimensions=settings.embedding_dimensions)
    embedder = build_embedding_provider(settings)
    neo4j_provider = Neo4jMemoryProvider(
        driver,
        embedder=embedder,
        org=args.org,
        domain=args.domain,
        team=args.team,
    )
    minio = MinioArtifactStore(
        endpoint=settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        bucket=settings.minio_bucket,
        secure=settings.minio_secure,
    )
    minio.ensure_bucket()
    manifest = (
        load_local_binding_manifest(args.bindings_file, repo_name=args.repo)
        if args.bindings_file is not None
        else None
    )
    explicit_bindings = _parse_kv_pairs(args.set_bindings)
    importer = MarkdownSkillImporter(
        neo4j_provider,
        minio,
        org=args.org,
        domain=args.domain,
        team=args.team,
    )
    try:
        imported = importer.import_skill_md(
            args.skill_md_path,
            repository=args.repo,
            local_binding_manifest=manifest,
            explicit_bindings=explicit_bindings or None,
            available_capabilities=set(Capability),
            activate=True,
        )
    finally:
        driver.close()
    out_json = imported.model_dump_json(indent=2)
    _write_json_if_requested(args.report_out, out_json)
    print(out_json)
    return 0


def _topology_sync_command(args: argparse.Namespace, settings: ControlPlaneSettings) -> int:
    repo_dir = args.repo_dir.expanduser().resolve()
    repo_name = args.repo_name or repo_dir.name
    driver = create_neo4j_driver(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    apply_neo4j_schema(driver, vector_dimensions=settings.embedding_dimensions)
    embedder = build_embedding_provider(settings)
    neo4j_provider = Neo4jMemoryProvider(
        driver,
        embedder=embedder,
        org=args.org,
        domain=args.domain,
        team=args.team,
    )
    worker = TopologySyncWorker(neo4j_provider)
    try:
        summary = worker.sync_repository(
            repo_dir,
            org=args.org,
            domain=args.domain,
            team=args.team,
            repo_name=repo_name,
            scip_index_path=args.scip_index,
        )
    finally:
        driver.close()
    out_json = summary.model_dump_json(indent=2)
    _write_json_if_requested(args.report_out, out_json)
    print(out_json)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = ControlPlaneSettings()

    if args.command == "skill":
        if args.skill_command == "import":
            return _skill_import_command(args, settings)
        parser.error(f"Unknown skill subcommand {args.skill_command!r}")
        return 2

    if args.command == "topology":
        if args.topology_command == "sync":
            return _topology_sync_command(args, settings)
        parser.error(f"Unknown topology subcommand {args.topology_command!r}")
        return 2

    effective_llm_mode = args.llm_mode or settings.llm_mode
    if effective_llm_mode == "gemini" and not os.getenv("GEMINI_API_KEY"):
        print(
            "Error: CONTROL_PLANE_LLM_MODE is 'gemini' but GEMINI_API_KEY is not set. "
            "Export GEMINI_API_KEY or pass --llm-mode deterministic.",
            file=sys.stderr,
        )
        return 2

    if args.command == "run":
        return asyncio.run(_run_command(args, settings, effective_llm_mode))
    if args.command == "deploy":
        return asyncio.run(_deploy_command(args, settings, effective_llm_mode))
    parser.error(f"Unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
