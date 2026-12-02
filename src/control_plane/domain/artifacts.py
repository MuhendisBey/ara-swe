"""Artifact reference and manifest contracts (URI + SHA-256 + compact summary)."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ArtifactRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: str
    uri: str
    sha256: str = Field(min_length=64, max_length=64)
    content_type: str = "application/octet-stream"
    size_bytes: int = Field(ge=0)
    summary: str = Field(max_length=2048)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    markings: list[str] = Field(default_factory=list)  # V2 CBAC hook

    @field_validator("sha256")
    @classmethod
    def _validate_sha256_hex(cls, value: str) -> str:
        lowered = value.lower()
        if any(ch not in "0123456789abcdef" for ch in lowered):
            raise ValueError("sha256 must be a 64-character hexadecimal string")
        return lowered


class ArtifactManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refs: list[ArtifactRef] = Field(default_factory=list)

    def add(self, ref: ArtifactRef) -> None:
        if all(existing.artifact_id != ref.artifact_id for existing in self.refs):
            self.refs.append(ref)

    def get(self, artifact_id: str) -> ArtifactRef | None:
        for ref in self.refs:
            if ref.artifact_id == artifact_id:
                return ref
        return None
