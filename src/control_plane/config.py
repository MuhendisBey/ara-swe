"""Runtime configuration and YAML policy loaders."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.enums import AgentProfileName, Capability

# src/control_plane/config.py -> parent.parent.parent is repo root
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"


class ControlPlaneSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    postgres_dsn: str = Field(
        default_factory=lambda: os.getenv(
            "POSTGRES_DSN",
            "postgresql://control_plane:control_plane_local_dev@127.0.0.1:5432/control_plane",
        )
    )
    neo4j_uri: str = Field(default_factory=lambda: os.getenv("NEO4J_URI", "bolt://127.0.0.1:7687"))
    neo4j_user: str = Field(default_factory=lambda: os.getenv("NEO4J_USER", "neo4j"))
    neo4j_password: str = Field(
        default_factory=lambda: os.getenv("NEO4J_PASSWORD", "neo4j_local_dev")
    )
    minio_endpoint: str = Field(default_factory=lambda: os.getenv("MINIO_ENDPOINT", "127.0.0.1:9000"))
    minio_access_key: str = Field(default_factory=lambda: os.getenv("MINIO_ACCESS_KEY", "minioadmin"))
    minio_secret_key: str = Field(
        default_factory=lambda: os.getenv("MINIO_SECRET_KEY", "minioadmin_local_dev")
    )
    minio_bucket: str = Field(
        default_factory=lambda: os.getenv("MINIO_BUCKET", "control-plane-artifacts")
    )
    minio_secure: bool = Field(
        default_factory=lambda: os.getenv("MINIO_SECURE", "false").lower() == "true"
    )
    llm_mode: str = Field(
        default_factory=lambda: os.getenv("CONTROL_PLANE_LLM_MODE", "deterministic")
    )
    llm_model_override: str | None = Field(
        default_factory=lambda: os.getenv("CONTROL_PLANE_LLM_MODEL")
        or os.getenv("CONTROL_PLANE_GEMINI_MODEL")
    )
    embedding_mode: str = Field(
        default_factory=lambda: os.getenv("EMBEDDING_MODE", "deterministic")
    )
    embedding_model: str = Field(
        default_factory=lambda: os.getenv("EMBEDDING_MODEL", "gemini-embedding-2")
    )
    embedding_dimensions: int = Field(
        default_factory=lambda: int(
            os.getenv(
                "EMBEDDING_DIMENSIONS",
                "768" if os.getenv("EMBEDDING_MODE") == "gemini" else "64",
            )
        )
    )


class ProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: AgentProfileName
    required_capabilities: list[Capability]
    ordered_candidates: list[str]
    can_spawn: list[AgentProfileName] = Field(default_factory=list)
    context_token_budget: int = 32000
    max_tool_calls: int = 25
    max_wall_time_seconds: int = 480
    llm_model: str = "gemini-3.8-flash"
    reasoning_tier: Literal["high", "standard"] = "standard"


def load_yaml_file(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise TypeError(f"Expected mapping in YAML config {path}")
    return data


def load_profile_config(
    profile: AgentProfileName | str,
    config_dir: Path = CONFIG_DIR,
) -> ProfileConfig:
    name = profile.value if isinstance(profile, AgentProfileName) else str(profile)
    path = config_dir / "profiles" / f"{name}.yaml"
    return ProfileConfig.model_validate(load_yaml_file(path))


def load_runtime_policies(config_dir: Path = CONFIG_DIR) -> dict[str, Any]:
    return load_yaml_file(config_dir / "runtime_policies.yaml")


def load_tool_policies(config_dir: Path = CONFIG_DIR) -> dict[str, Any]:
    return load_yaml_file(config_dir / "tool_policies.yaml")
