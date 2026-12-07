"""Markdown SKILL.md Importer into Neo4j Procedure + MinIO Evidence with Progressive Disclosure (V1.2)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain.bindings import (
    AbstractContract,
    BindingSlotKind,
    ConcreteBinding,
    LocalBindingManifest,
    RequiredBindingSlot,
)
from control_plane.domain.enums import Capability
from control_plane.domain.errors import BindingValidationError
from control_plane.domain.urns import ScopeLevel
from control_plane.memory.contracts import (
    AutomationLevel,
    EvidenceRef,
    MemoryCandidate,
    MemoryStatus,
    MemoryType,
    RepositoryValidity,
)
from control_plane.memory.manager import MemoryManager
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)
_MAX_COMPANION_BYTES = 256 * 1024


class ImportedSkillResult(BaseModel):
    """Structured result emitted after importing a SKILL.md bundle."""

    model_config = ConfigDict(extra="forbid")

    skill_id: str
    name: str
    version: str
    procedure_urn: str
    status: MemoryStatus
    summary: str
    primary_artifact_uri: str
    companion_artifact_uris: list[str] = Field(default_factory=list)
    required_binding_slots: list[str] = Field(default_factory=list)
    binding_errors: list[str] = Field(default_factory=list)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", value.strip().lower()).strip("-")
    return slug or "imported-skill"


def _parse_skill_markdown(text: str, fallback_name: str) -> tuple[dict[str, Any], str]:
    match = _FRONTMATTER_RE.match(text.lstrip("\ufeff"))
    if match:
        meta_raw = yaml.safe_load(match.group(1)) or {}
        if not isinstance(meta_raw, dict):
            raise ValueError("SKILL.md YAML frontmatter must be a mapping")
        return meta_raw, match.group(2).strip()

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    title = fallback_name
    desc = ""
    for ln in lines:
        if ln.startswith("# "):
            title = ln[2:].strip() or title
        elif not ln.startswith("#"):
            desc = ln
            break
    return {"name": title, "description": desc}, text.strip()


def _extract_ordered_steps(body: str) -> list[str]:
    steps: list[str] = []
    for raw_line in body.splitlines():
        ln = raw_line.strip()
        if ln.startswith("## ") or re.match(r"^\d+\.\s+", ln):
            cleaned = re.sub(r"^#+\s*", "", ln)
            steps.append(cleaned[:120])
            if len(steps) >= 8:
                break
    return steps


def _parse_required_bindings(raw_slots: Any) -> list[RequiredBindingSlot]:
    if not raw_slots:
        return []
    slots: list[RequiredBindingSlot] = []
    for item in raw_slots:
        if isinstance(item, str):
            slots.append(
                RequiredBindingSlot(
                    slot_name=item.strip(),
                    kind=BindingSlotKind.PARAMETER,
                    description=f"Parameter {item.strip()} imported from SKILL.md",
                )
            )
        elif isinstance(item, dict):
            slots.append(RequiredBindingSlot.model_validate(item))
    return slots


class MarkdownSkillImporter:
    """Imports external/community SKILL.md packages with ADR-017 Binding Gate & progressive disclosure."""

    def __init__(
        self,
        neo4j_provider: Neo4jMemoryProvider,
        artifact_store: MinioArtifactStore,
        memory_manager: MemoryManager | None = None,
        *,
        org: str = "default-org",
        domain: str = "software-engineering",
        team: str = "core-platform",
    ) -> None:
        self._provider = neo4j_provider
        self._artifacts = artifact_store
        self._manager = memory_manager or MemoryManager(
            neo4j_provider, org=org, domain=domain, team=team
        )
        self._org = org
        self._domain = domain
        self._team = team

    def import_skill_md(
        self,
        skill_md_path: str | Path,
        *,
        repository: str = "*",
        local_binding_manifest: LocalBindingManifest | None = None,
        explicit_bindings: dict[str, str] | None = None,
        available_capabilities: set[Capability] | None = None,
        activate: bool = True,
        raise_on_binding_error: bool = True,
    ) -> ImportedSkillResult:
        resolved_path = Path(skill_md_path).expanduser().resolve()
        if not resolved_path.is_file():
            raise FileNotFoundError(f"SKILL.md file not found: {resolved_path}")

        raw_text = resolved_path.read_text(encoding="utf-8")
        meta, body = _parse_skill_markdown(raw_text, resolved_path.parent.name)

        name = str(meta.get("name") or resolved_path.parent.name).strip()
        skill_id = _slugify(str(meta.get("skill_id") or name))
        version = str(meta.get("version") or "1.0.0").strip()
        description = str(meta.get("description") or name).strip()
        scope_type = ScopeLevel(str(meta.get("scope_type") or ScopeLevel.L1_TEAM.value))
        scope_id = str(meta.get("scope_id") or self._team)
        required_slots = _parse_required_bindings(meta.get("required_bindings"))

        task_key = f"skill-import-{skill_id}-v{version}"
        primary_art = self._artifacts.put_artifact(
            task_id=task_key,
            name=f"{skill_id}_SKILL.md",
            content=raw_text,
            content_type="text/markdown; charset=utf-8",
            summary=f"SKILL.md package {name} ({version})",
        )
        primary_ev = EvidenceRef(
            evidence_id=f"ev-skill-{skill_id}-md",
            uri=primary_art.uri,
            sha256=primary_art.sha256 or hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
            summary=f"Full SKILL.md for {name}",
            kind="skill_markdown",
        )

        companion_evs: list[EvidenceRef] = []
        companion_uris: list[str] = []
        skill_dir = resolved_path.parent
        for sub_name in ("scripts", "references"):
            sub_dir = skill_dir / sub_name
            if not sub_dir.is_dir():
                continue
            for comp_file in sorted(sub_dir.rglob("*")):
                if not comp_file.is_file():
                    continue
                data = comp_file.read_bytes()
                if len(data) > _MAX_COMPANION_BYTES:
                    continue
                rel = comp_file.relative_to(skill_dir).as_posix()
                art = self._artifacts.put_artifact(
                    task_id=task_key,
                    name=f"{skill_id}_{rel.replace('/', '_')}",
                    content=data,
                    summary=f"Companion file {rel} for skill {name}",
                )
                companion_uris.append(art.uri)
                companion_evs.append(
                    EvidenceRef(
                        evidence_id=f"ev-skill-{skill_id}-{len(companion_evs) + 1}",
                        uri=art.uri,
                        sha256=art.sha256 or hashlib.sha256(data).hexdigest(),
                        summary=f"Skill companion {rel}",
                        kind="skill_companion",
                    )
                )

        # Merge explicit --set KEY=VALUE overrides into LocalBindingManifest when provided
        effective_manifest = local_binding_manifest
        if explicit_bindings:
            merged = dict(effective_manifest.bindings) if effective_manifest else {}
            for k, v in explicit_bindings.items():
                slot = k.strip()
                merged[slot] = ConcreteBinding(
                    slot_name=slot,
                    kind=BindingSlotKind.PARAMETER,
                    parameter_value=str(v),
                )
            effective_manifest = LocalBindingManifest(
                manifest_id=(
                    effective_manifest.manifest_id
                    if effective_manifest
                    else f"bind-{skill_id}"
                ),
                bindings=merged,
            )

        ordered_steps = _extract_ordered_steps(body)
        concise_summary = f"[{skill_id}] {description[:180]}"
        progressive_statement = (
            f"{description[:240]} "
            f"(Progressive disclosure: full SKILL.md archived at {primary_art.uri}; "
            "invoke read_artifact(uri=...) when detailed instructions are needed.)"
        )

        cand = MemoryCandidate(
            candidate_id=f"proc-md-{skill_id}-v{version}",
            statement=progressive_statement,
            summary=concise_summary,
            type=MemoryType.PROCEDURE,
            proposed_scope=scope_type,
            scope_id=scope_id,
            producer_profile="supervisor",
            runtime_id="markdown_skill_importer",
            task_id=task_key,
            evidence_refs=[primary_ev, *companion_evs],
            repository_validity=RepositoryValidity(
                repository=repository,
                branch="*",
                commit="*",
            ),
            confidence=0.95,
            abstract_contract=AbstractContract(
                statement=progressive_statement,
                ordered_steps=ordered_steps,
                verification_checks=[],
                required_bindings=required_slots,
            ),
            local_binding_manifest=effective_manifest,
            automation_level=AutomationLevel.SKILL_PROCEDURE,
        )

        try:
            write_res = self._manager.submit_candidate(
                cand,
                task_id=task_key,
                qa_confirmed=True,
                available_capabilities=available_capabilities,
                activate=activate,
            )
            binding_errors: list[str] = []
        except BindingValidationError as exc:
            if raise_on_binding_error:
                raise
            binding_errors = list(exc.details.get("validation_errors") or [str(exc)])
            # Persist candidate as CORROBORATED / binding_valid=False when non-fatal inspection requested
            return ImportedSkillResult(
                skill_id=skill_id,
                name=name,
                version=version,
                procedure_urn="",
                status=MemoryStatus.CORROBORATED,
                summary=concise_summary,
                primary_artifact_uri=primary_art.uri,
                companion_artifact_uris=companion_uris,
                required_binding_slots=[s.slot_name for s in required_slots],
                binding_errors=binding_errors,
            )

        return ImportedSkillResult(
            skill_id=skill_id,
            name=name,
            version=version,
            procedure_urn=write_res.memory_id,
            status=write_res.status,
            summary=concise_summary,
            primary_artifact_uri=primary_art.uri,
            companion_artifact_uris=companion_uris,
            required_binding_slots=[s.slot_name for s in required_slots],
            binding_errors=binding_errors,
        )
