"""MemoryManager and Install-Time Interface Binding Gate (ADR-010, ADR-017 / D35)."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from control_plane.domain.bindings import BindingSlotKind, LocalBindingManifest
from control_plane.domain.enums import Capability
from control_plane.domain.errors import BindingValidationError
from control_plane.domain.urns import build_urn
from control_plane.memory.contracts import (
    MemoryCandidate,
    MemoryEntry,
    MemoryHit,
    MemoryProvenance,
    MemoryQuery,
    MemoryStatus,
    MemoryWriteResult,
)
from control_plane.memory.policy import MemoryPolicy
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider


class MemoryManager:
    """Coordinates MemoryPolicy, Install-Time Binding Gate, and Neo4jMemoryProvider."""

    def __init__(
        self,
        provider: Neo4jMemoryProvider,
        *,
        policy: MemoryPolicy | None = None,
        org: str = "default-org",
        domain: str = "software-engineering",
        team: str = "core-platform",
    ) -> None:
        self._provider = provider
        self._policy = policy or MemoryPolicy()
        self._org = org
        self._domain = domain
        self._team = team

    def validate_binding_manifest(
        self,
        entry: MemoryEntry,
        *,
        available_capabilities: set[Capability],
    ) -> LocalBindingManifest:
        """ADR-017 Activation Gate: verify every required binding slot against Neo4j & ToolProviders."""
        contract = entry.abstract_contract
        manifest = entry.local_binding_manifest
        if contract is None or not contract.required_bindings:
            return manifest or LocalBindingManifest(
                manifest_id=f"bind-{entry.memory_id.rsplit(':', 1)[-1]}",
                validated_at=datetime.now(UTC),
                is_valid=True,
                validation_errors=[],
            )

        errors: list[str] = []
        if manifest is None:
            errors.append("Missing LocalBindingManifest for abstract_contract")
            return LocalBindingManifest(
                manifest_id=f"bind-{entry.memory_id.rsplit(':', 1)[-1]}",
                validated_at=datetime.now(UTC),
                is_valid=False,
                validation_errors=errors,
            )

        for slot in contract.required_bindings:
            concrete = manifest.bindings.get(slot.slot_name)
            if concrete is None:
                errors.append(f"Unbound required slot {slot.slot_name!r}")
                continue
            if concrete.kind != slot.kind:
                errors.append(
                    f"Slot {slot.slot_name!r} kind mismatch: expected {slot.kind.value}, got {concrete.kind.value}"
                )
                continue

            if slot.kind == BindingSlotKind.NEO4J_ENTITY:
                if not concrete.target_urn:
                    errors.append(f"Slot {slot.slot_name!r} missing target_urn")
                elif not self._provider.entity_exists(concrete.target_urn, slot.expected_label):
                    errors.append(
                        f"Slot {slot.slot_name!r} target_urn {concrete.target_urn!r} not found in Neo4j"
                    )
            elif slot.kind == BindingSlotKind.TOOL_CAPABILITY:
                cap = concrete.target_capability or slot.expected_capability
                if cap is None or cap not in available_capabilities:
                    errors.append(
                        f"Slot {slot.slot_name!r} capability {cap!r} unavailable in healthy ToolProviders"
                    )
            elif slot.kind == BindingSlotKind.PARAMETER:
                val = concrete.parameter_value
                if val is None or not val.strip():
                    errors.append(f"Slot {slot.slot_name!r} missing non-empty parameter_value")
                elif any(ch in val for ch in ("\n", "\r", "\x00")) or ("${" in val and "}" in val):
                    errors.append(
                        f"Slot {slot.slot_name!r} parameter_value contains unsafe control chars or unresolved placeholder"
                    )
                elif slot.validation_pattern and not re.fullmatch(slot.validation_pattern, val):
                    errors.append(
                        f"Slot {slot.slot_name!r} parameter_value {val!r} failed pattern {slot.validation_pattern!r}"
                    )

        return LocalBindingManifest(
            manifest_id=manifest.manifest_id,
            bindings=manifest.bindings,
            validated_at=datetime.now(UTC),
            is_valid=len(errors) == 0,
            validation_errors=errors,
        )

    def submit_candidate(
        self,
        candidate: MemoryCandidate,
        *,
        task_id: str,
        qa_confirmed: bool = False,
        available_capabilities: set[Capability] | None = None,
        activate: bool = False,
    ) -> MemoryWriteResult:
        decision = self._policy.evaluate_candidate(candidate, qa_confirmed=qa_confirmed)
        urn = build_urn(
            org=self._org,
            domain=self._domain,
            team=self._team,
            entity_type=candidate.type.value.lower(),
            natural_key=f"{task_id}:{candidate.candidate_id}",
        )
        entry = MemoryEntry(
            memory_id=urn,
            scope_type=candidate.proposed_scope,
            scope_id=candidate.scope_id,
            type=candidate.type,
            name=(candidate.summary or candidate.statement)[:80],
            statement=candidate.statement,
            summary=candidate.summary or candidate.statement,
            provenance=MemoryProvenance(
                agent_profile=candidate.producer_profile,
                runtime_id=candidate.runtime_id,
                task_id=task_id,
            ),
            evidence_refs=candidate.evidence_refs,
            validity=candidate.repository_validity,
            confidence=candidate.confidence,
            status=decision.target_status,
            shareability=decision.shareability,
            classification=decision.classification,
            conflict_status=self._policy.resolve_conflict_status(bool(candidate.conflicts_with)),
            applies_to_urns=candidate.applies_to_urns,
            abstract_contract=candidate.abstract_contract,
            local_binding_manifest=candidate.local_binding_manifest,
            automation_level=candidate.automation_level,
        )

        if not decision.accepted:
            # Persist rejected audit record as non-active or return rejected result
            self._provider.store(entry)
            return MemoryWriteResult(
                memory_id=urn,
                status=MemoryStatus.REJECTED,
                written=False,
                reason=decision.reason,
            )

        checked_manifest = self.validate_binding_manifest(
            entry,
            available_capabilities=available_capabilities or set(),
        )
        entry = entry.model_copy(
            update={
                "local_binding_manifest": checked_manifest,
                "binding_valid": checked_manifest.is_valid,
            }
        )

        if activate:
            if not checked_manifest.is_valid:
                # Persist non-active entry with binding_valid=False so it cannot enter ContextPack
                entry = entry.model_copy(update={"status": MemoryStatus.CANDIDATE})
                self._provider.store(entry)
                raise BindingValidationError(
                    f"Install-Time Binding Gate blocked activation of {urn}: {checked_manifest.validation_errors}",
                    details={"errors": checked_manifest.validation_errors, "memory_id": urn},
                )
            if decision.target_status in {MemoryStatus.VALIDATED, MemoryStatus.PROMOTED}:
                entry = entry.model_copy(update={"status": MemoryStatus.ACTIVE})

        result = self._provider.store(entry)
        for conflicting_urn in candidate.conflicts_with:
            self._provider.record_conflict(urn, conflicting_urn, reason="Detected during memory ingestion")
        return result

    def search(self, query: MemoryQuery) -> list[MemoryHit]:
        return self._provider.search(query)
