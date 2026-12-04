"""Neo4j-Backed Living Skill / Procedure Registry (ADR-012, ADR-017, ADR-020)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field
from ulid import ULID

from control_plane.config import CONFIG_DIR
from control_plane.domain.bindings import (
    AbstractContract,
    LocalBindingManifest,
    RequiredBindingSlot,
)
from control_plane.domain.enums import Capability
from control_plane.domain.errors import BindingValidationError
from control_plane.domain.urns import ScopeLevel, build_urn
from control_plane.memory.contracts import (
    AutomationLevel,
    EvidenceRef,
    MemoryCandidate,
    MemoryEntry,
    MemoryProvenance,
    MemoryStatus,
    MemoryType,
    MemoryWriteResult,
    RepositoryValidity,
)
from control_plane.memory.manager import MemoryManager
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider


class SkillSpec(BaseModel):
    """Declarative reusable Skill specification ingested as a Neo4j Procedure (ADR-020)."""

    model_config = ConfigDict(extra="forbid")

    skill_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    version: str = "1.0.0"
    summary: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    scope_type: ScopeLevel = ScopeLevel.L1_TEAM
    scope_id: str = "default"
    automation_level: AutomationLevel = AutomationLevel.SKILL_PROCEDURE
    ordered_steps: list[str] = Field(default_factory=list)
    verification_checks: list[str] = Field(default_factory=list)
    required_bindings: list[RequiredBindingSlot] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class SkillRegistry:
    """Ingests declarative Skill specs into Neo4j via MemoryManager + Binding Gate and attaches field lessons."""

    def __init__(
        self,
        neo4j_provider: Neo4jMemoryProvider,
        memory_manager: MemoryManager | None = None,
        *,
        org: str = "default-org",
        domain: str = "software-engineering",
        team: str = "core-platform",
    ) -> None:
        self._provider = neo4j_provider
        self._manager = memory_manager or MemoryManager(
            neo4j_provider, org=org, domain=domain, team=team
        )
        self._org = org
        self._domain = domain
        self._team = team

    @staticmethod
    def load_skill_file(path: str | Path) -> SkillSpec:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return SkillSpec.model_validate(raw)

    @classmethod
    def load_skills_dir(cls, directory: str | Path | None = None) -> list[SkillSpec]:
        skills_dir = Path(directory) if directory is not None else (CONFIG_DIR / "skills")
        if not skills_dir.is_dir():
            return []
        return [cls.load_skill_file(p) for p in sorted(skills_dir.glob("*.yaml"))]

    @staticmethod
    def _spec_evidence(spec: SkillSpec) -> EvidenceRef:
        canonical = json.dumps(spec.model_dump(mode="json"), sort_keys=True)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return EvidenceRef(
            evidence_id=f"ev-skill-{spec.skill_id}-{digest[:12]}",
            uri=f"skill://{spec.skill_id}@{spec.version}",
            sha256=digest,
            summary=f"Declarative SkillSpec {spec.skill_id} v{spec.version}",
            kind="skill_spec",
        )

    def register_skill(
        self,
        spec: SkillSpec,
        *,
        task_id: str | None = None,
        repository: str = "*",
        commit: str = "HEAD",
        local_binding_manifest: LocalBindingManifest | None = None,
        available_capabilities: set[Capability] | None = None,
        activate: bool = True,
        supersedes_memory_id: str | None = None,
    ) -> MemoryWriteResult:
        eff_task = task_id or f"skill-{spec.skill_id}-v{spec.version}"
        cand = MemoryCandidate(
            candidate_id=f"proc-{spec.skill_id}-v{spec.version}",
            statement=spec.statement,
            summary=f"[{spec.skill_id}] {spec.summary}",
            type=MemoryType.PROCEDURE,
            proposed_scope=spec.scope_type,
            scope_id=spec.scope_id,
            producer_profile="deployment",
            runtime_id="adk_native",
            task_id=eff_task,
            evidence_refs=[self._spec_evidence(spec)],
            repository_validity=RepositoryValidity(repository=repository, commit=commit),
            confidence=0.95,
            abstract_contract=AbstractContract(
                statement=spec.statement,
                ordered_steps=list(spec.ordered_steps),
                verification_checks=list(spec.verification_checks),
                required_bindings=list(spec.required_bindings),
            ),
            local_binding_manifest=local_binding_manifest,
            automation_level=spec.automation_level,
        )
        res = self._manager.submit_candidate(
            cand,
            task_id=eff_task,
            qa_confirmed=True,
            available_capabilities=available_capabilities,
            activate=activate,
        )
        if supersedes_memory_id and res.written:
            new_entry = self._provider.get_by_id(res.memory_id)
            if new_entry is not None:
                self._provider.supersede(supersedes_memory_id, new_entry)
        return res

    def record_skill_lesson(
        self,
        *,
        procedure_urn: str,
        lesson_id: str,
        statement: str,
        summary: str,
        task_id: str,
        evidence_refs: list[EvidenceRef],
        repository: str = "*",
        commit: str = "HEAD",
        files: list[str] | None = None,
        scope_type: ScopeLevel = ScopeLevel.L1_TEAM,
        scope_id: str = "default",
        memory_type: MemoryType = MemoryType.LESSON,
        qa_confirmed: bool = True,
        activate: bool = True,
    ) -> MemoryWriteResult:
        cand = MemoryCandidate(
            candidate_id=lesson_id,
            statement=statement,
            summary=summary,
            type=memory_type,
            proposed_scope=scope_type,
            scope_id=scope_id,
            producer_profile="qa",
            runtime_id="adk_native",
            task_id=task_id,
            evidence_refs=evidence_refs,
            repository_validity=RepositoryValidity(
                repository=repository,
                commit=commit,
                files=list(files or []),
            ),
            confidence=0.92,
            applies_to_urns=[procedure_urn],
        )
        return self._manager.submit_candidate(
            cand,
            task_id=task_id,
            qa_confirmed=qa_confirmed,
            activate=activate,
        )

    def promote_automation_level(
        self,
        procedure_urn: str,
        *,
        new_level: AutomationLevel,
        evidence_ref: EvidenceRef,
        updated_statement: str | None = None,
    ) -> MemoryWriteResult:
        current: MemoryEntry | None = self._provider.get_by_id(procedure_urn)
        if current is None:
            raise BindingValidationError(
                f"Cannot promote missing procedure {procedure_urn!r}",
                details={"procedure_urn": procedure_urn},
            )
        new_urn = build_urn(
            org=self._org,
            domain=self._domain,
            team=self._team,
            entity_type=MemoryType.PROCEDURE.value.lower(),
            natural_key=f"promoted:{new_level.value}:{ULID()}",
        )
        promoted = current.model_copy(
            update={
                "memory_id": new_urn,
                "statement": updated_statement or current.statement,
                "automation_level": new_level,
                "status": MemoryStatus.ACTIVE,
                "evidence_refs": [*current.evidence_refs, evidence_ref],
                "provenance": MemoryProvenance(
                    agent_profile=current.provenance.agent_profile,
                    runtime_id=current.provenance.runtime_id,
                    task_id=f"promote-{ULID()}",
                    publisher_id=current.provenance.publisher_id,
                ),
            }
        )
        return self._provider.supersede(procedure_urn, promoted)
