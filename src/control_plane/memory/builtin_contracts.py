"""Built-in Control Plane schema contracts & automatic Neo4j/ContextPack injection (V1.2)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain.urns import ScopeLevel, build_urn
from control_plane.memory.contracts import (
    EvidenceRef,
    MemoryCandidate,
    MemoryEntry,
    MemoryHit,
    MemoryProvenance,
    MemoryStatus,
    MemoryType,
    RepositoryValidity,
)
from control_plane.memory.manager import MemoryManager
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider

BUILTIN_DEPLOY_TARGETS_EXAMPLE_YAML = """\
version: "1.0"
targets:
  local_preview:
    description: "Example declarative deployment target schema (shell=False argv)"
    required_bindings: ["PREVIEW_CONTAINER", "PREVIEW_PORT"]
    healthcheck_url: "http://127.0.0.1:${PREVIEW_PORT}/healthz"
    ambiguous_exit_codes: [124, 255]
    timeout_seconds: 120
    deploy:
      argv: ["node", "scripts/preview.mjs", "deploy", "${PREVIEW_CONTAINER}", "${PREVIEW_PORT}", "${ARTIFACT_VERSION}"]
    verify_version:
      argv: ["node", "scripts/preview.mjs", "verify", "${PREVIEW_PORT}"]
      version_regex: "active_version=([A-Za-z0-9._-]+)"
    rollback:
      argv: ["node", "scripts/preview.mjs", "rollback", "${PREVIEW_CONTAINER}", "${PREVIEW_PORT}", "${TARGET_VERSION}"]
"""

BUILTIN_QUALITY_GATES_EXAMPLE_YAML = """\
version: "1"
gates:
  - id: tsconfig-strict-true
    description: "Enforce strict compiler mode"
    kind: json_assert
    severity: error
    file: tsconfig.json
    field: compilerOptions.strict
    equals: true
    message: "tsconfig.json compilerOptions.strict must be true."
  - id: no-rfc1918-lan-ip
    description: "Forbid private LAN IP literals in tracked source/docs"
    kind: forbidden_regex
    glob: ["src/**/*.ts", "src/**/*.py", "deploy/**/*.yaml"]
    if_exists: true
    pattern: "\\\\b192\\\\.0\\\\.2\\\\.999\\\\b"
    ignore_line_comments: true
    message: "Replace hardcoded LAN IPs with ${VAR} placeholders or RFC 5737 doc IPs."
"""

_DEPLOY_CONTRACT_STATEMENT = (
    "DeclarativeDeployProvider contract (deploy/targets.yaml, ConfigDict extra='forbid'): "
    "Top-level keys MUST be ONLY `version: \"1.0\"` (string) and `targets: { <env>: { ... } }`. "
    "Each target ONLY accepts keys: `description`, `required_bindings` (list[str]), "
    "`ambiguous_exit_codes` (list[int]), `timeout_seconds` (int >= 1), `healthcheck_url` (optional str with ${VAR}), "
    "`deploy` ({argv: [...]} or {commands: [[...]]}), `verify_version` ({argv: [...], version_regex: str}), "
    "and `rollback` ({argv: [...]}). NEVER invent `runtime`, `host`, `commands: dict`, or shell strings — "
    "use ${VAR} placeholders resolved from LocalBindingManifest plus built-in ${ARTIFACT_VERSION}, ${TARGET_VERSION}, "
    "${ENVIRONMENT}, and ${WORKSPACE_ROOT}."
)

_QUALITY_GATES_CONTRACT_STATEMENT = (
    "QualityGatesFile contract (.control-plane/quality_gates.yaml, ConfigDict extra='forbid'): "
    "Top-level keys MUST be ONLY `version: \"1\"` (string) and `gates: [...]`. "
    "Each gate requires `id`, `kind` ('json_assert' | 'forbidden_regex' | 'required_regex' | 'file_exists'), "
    "and accepts `description`, `severity` ('error' | 'warning'), `if_exists`, `file`, `field`, `equals`, "
    "`case_insensitive`, `glob`, `pattern`, `ignore_case`, `ignore_line_comments`, `exclude_globs`, and `message`."
)


def _contract_specs() -> list[tuple[str, str, str, str]]:
    return [
        (
            "builtin-deploy-targets-contract",
            "Schema contract for deploy/targets.yaml (DeployTargetsFile extra='forbid')",
            _DEPLOY_CONTRACT_STATEMENT + "\n\nExample:\n```yaml\n" + BUILTIN_DEPLOY_TARGETS_EXAMPLE_YAML + "```",
            "builtin://contracts/deploy_targets_yaml",
        ),
        (
            "builtin-quality-gates-contract",
            "Schema contract for .control-plane/quality_gates.yaml (QualityGatesFile extra='forbid')",
            _QUALITY_GATES_CONTRACT_STATEMENT + "\n\nExample:\n```yaml\n" + BUILTIN_QUALITY_GATES_EXAMPLE_YAML + "```",
            "builtin://contracts/quality_gates_yaml",
        ),
    ]


def match_builtin_contract_hits(
    texts_and_paths: list[str],
    *,
    org: str = "default-org",
    domain: str = "software-engineering",
    team: str = "core-platform",
) -> list[MemoryHit]:
    """Deterministically surface matching Control Plane config contracts when objective/files touch them."""
    combined = "\n".join(t.lower() for t in texts_and_paths if t)
    want_deploy = any(
        tok in combined
        for tok in ("deploy/targets.yaml", "targets.yaml", "declarativedeploy", "verify_version")
    )
    want_gates = any(
        tok in combined
        for tok in ("quality_gates.yaml", ".control-plane/quality_gates", "qualitygatesfile")
    )
    wanted: list[tuple[str, str, str, str]] = []
    specs = _contract_specs()
    if want_deploy:
        wanted.append(specs[0])
    if want_gates:
        wanted.append(specs[1])

    hits: list[MemoryHit] = []
    for idx, (cid, summary, statement, uri) in enumerate(wanted):
        digest = hashlib.sha256(statement.encode("utf-8")).hexdigest()
        urn = build_urn(
            org=org,
            domain=domain,
            team=team,
            entity_type="rule",
            natural_key=f"builtin:{cid}",
        )
        entry = MemoryEntry(
            memory_id=urn,
            scope_type=ScopeLevel.L3_ORG,
            scope_id=org,
            type=MemoryType.RULE,
            name=summary[:80],
            statement=statement,
            summary=summary,
            provenance=MemoryProvenance(
                agent_profile="supervisor",
                runtime_id="control_plane_builtin",
                task_id="builtin-contracts",
            ),
            evidence_refs=[
                EvidenceRef(
                    evidence_id=f"ev-{cid}",
                    uri=uri,
                    sha256=digest,
                    summary=summary,
                    kind="builtin_contract",
                )
            ],
            validity=RepositoryValidity(repository="*", branch="*", commit="*"),
            confidence=1.0,
            status=MemoryStatus.ACTIVE,
        )
        hits.append(
            MemoryHit(
                entry=entry,
                score=1.0 - (idx * 0.01),
                authority_level="ORG_CANONICAL",
                source_scope=ScopeLevel.L3_ORG,
                publisher_id="control_plane_builtin",
                provenance_refs=[uri],
                is_stale=False,
            )
        )
    return hits


def seed_builtin_contracts(
    neo4j_provider: Neo4jMemoryProvider,
    artifact_store: MinioArtifactStore,
    *,
    org: str = "default-org",
    domain: str = "software-engineering",
    team: str = "core-platform",
) -> list[str]:
    """Seed built-in platform contract Rules into Neo4j with MinIO evidence."""
    manager = MemoryManager(neo4j_provider, org=org, domain=domain, team=team)
    urns: list[str] = []
    for cid, summary, statement, _uri in _contract_specs():
        art = artifact_store.put_artifact(
            task_id="builtin-contracts",
            name=f"{cid}.md",
            content=statement + "\n",
            content_type="text/markdown; charset=utf-8",
            summary=summary,
        )
        ev = EvidenceRef(
            evidence_id=f"ev-{cid}",
            uri=art.uri,
            sha256=art.sha256 or hashlib.sha256(statement.encode("utf-8")).hexdigest(),
            summary=summary,
            kind="builtin_contract",
        )
        cand = MemoryCandidate(
            candidate_id=cid,
            statement=statement,
            summary=summary,
            type=MemoryType.RULE,
            proposed_scope=ScopeLevel.L3_ORG,
            scope_id=org,
            producer_profile="supervisor",
            runtime_id="control_plane_builtin",
            task_id="builtin-contracts",
            evidence_refs=[ev],
            repository_validity=RepositoryValidity(repository="*", branch="*", commit="*"),
            confidence=1.0,
        )
        res = manager.submit_candidate(
            cand,
            task_id="builtin-contracts",
            qa_confirmed=True,
            activate=True,
        )
        urns.append(res.memory_id)
    return urns


def contract_paths_present(repo_path: str | Path) -> list[str]:
    """Return existing contract file hints for a repo path if present."""
    root = Path(repo_path)
    out: list[str] = []
    if (root / "deploy" / "targets.yaml").is_file():
        out.append("deploy/targets.yaml")
    if (root / ".control-plane" / "quality_gates.yaml").is_file():
        out.append(".control-plane/quality_gates.yaml")
    return out
