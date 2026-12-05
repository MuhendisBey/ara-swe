"""Runtime-agnostic Reviewer criteria traceability gates."""

from __future__ import annotations

from typing import Any

from ulid import ULID

from control_plane.domain.messages import FindingItem


def evaluate_reviewer_criteria(
    acceptance_criteria: list[str],
    parsed_payload: dict[str, Any],
) -> tuple[bool, list[FindingItem]]:
    """Verify every acceptance criterion has an explicit PASS verdict and evidence.

    Returns ``(passed, gate_findings)``. When ``acceptance_criteria`` is empty,
    always returns ``(True, [])`` for backward compatibility.
    """
    if not acceptance_criteria:
        return True, []

    raw_results = parsed_payload.get("criteria_results")
    if not isinstance(raw_results, list) or not raw_results:
        return False, [
            FindingItem(
                finding_id=f"find-{ULID()}",
                severity="error",
                summary=(
                    "Reviewer output missing non-empty 'criteria_results' mapping for "
                    f"{len(acceptance_criteria)} acceptance criteria."
                ),
            )
        ]

    gate_findings: list[FindingItem] = []
    valid_entries = 0

    for idx, entry in enumerate(raw_results, start=1):
        if not isinstance(entry, dict):
            gate_findings.append(
                FindingItem(
                    finding_id=f"find-{ULID()}",
                    severity="error",
                    summary=f"Reviewer criteria_results[{idx}] must be a JSON object.",
                )
            )
            continue

        valid_entries += 1
        criterion = str(entry.get("criterion") or f"criterion #{idx}").strip()
        status = str(entry.get("status", "")).strip().upper()
        evidence = str(entry.get("evidence", "")).strip()

        if status != "PASS":
            detail = f" (evidence: {evidence})" if evidence else " (no evidence provided)"
            gate_findings.append(
                FindingItem(
                    finding_id=f"find-{ULID()}",
                    severity="error",
                    summary=(
                        f"Acceptance criterion not PASS ({status or 'MISSING'}): "
                        f"{criterion}{detail}"
                    ),
                )
            )
        elif not evidence:
            gate_findings.append(
                FindingItem(
                    finding_id=f"find-{ULID()}",
                    severity="error",
                    summary=(
                        f"Acceptance criterion marked PASS without file/test evidence: "
                        f"{criterion}"
                    ),
                )
            )

    if valid_entries < len(acceptance_criteria):
        gate_findings.append(
            FindingItem(
                finding_id=f"find-{ULID()}",
                severity="error",
                summary=(
                    f"Incomplete acceptance criteria coverage: evaluated "
                    f"{valid_entries}/{len(acceptance_criteria)} criteria."
                ),
            )
        )

    return len(gate_findings) == 0, gate_findings
