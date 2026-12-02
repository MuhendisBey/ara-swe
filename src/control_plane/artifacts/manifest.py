"""Artifact manifest helpers."""

from __future__ import annotations

from control_plane.domain.artifacts import ArtifactManifest, ArtifactRef


def summarize_manifest(manifest: ArtifactManifest) -> list[dict[str, str | int]]:
    return [
        {
            "artifact_id": ref.artifact_id,
            "uri": ref.uri,
            "sha256": ref.sha256,
            "size_bytes": ref.size_bytes,
            "summary": ref.summary,
        }
        for ref in manifest.refs
    ]


def merge_refs(existing: list[ArtifactRef], additions: list[ArtifactRef]) -> list[ArtifactRef]:
    seen = {ref.artifact_id for ref in existing}
    merged = list(existing)
    for ref in additions:
        if ref.artifact_id not in seen:
            seen.add(ref.artifact_id)
            merged.append(ref)
    return merged
