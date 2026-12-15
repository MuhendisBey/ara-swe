"""Shared Docker container argv wrapper for zero-host-pollution ToolchainAdapters (ADR-019)."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

NON_INTERACTIVE_ENV: dict[str, str] = {"CI": "true"}

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes"})


def resolve_docker_mode(docker_mode: bool | None = None) -> bool:
    """Resolve explicit docker_mode override or CONTROL_PLANE_DOCKER_TOOLCHAIN env flag."""
    if docker_mode is not None:
        return docker_mode
    return (
        os.getenv("CONTROL_PLANE_DOCKER_TOOLCHAIN", "").strip().lower()
        in _TRUTHY_ENV_VALUES
    )


def is_docker_active(docker_mode: bool) -> bool:
    """Return True when Docker isolation is requested and the docker CLI is available."""
    return docker_mode and shutil.which("docker") is not None


def wrap_docker_argv(
    ws_root: Path,
    argv: list[str],
    *,
    image: str,
    docker_active: bool,
    extra_env: dict[str, str] | None = None,
) -> list[str]:
    """Wrap a shell=False command argv in an ephemeral non-root Docker container invocation."""
    if not docker_active:
        return list(argv)

    resolved_root = ws_root.resolve()
    container_argv = list(argv)
    root_prefix = f"{resolved_root}/"
    if container_argv and container_argv[0].startswith(root_prefix):
        container_argv[0] = "./" + container_argv[0][len(root_prefix) :]

    docker_cmd: list[str] = [
        "docker",
        "run",
        "--rm",
        "--init",
        "-e",
        "CI=true",
        "-e",
        "HOME=/tmp",
    ]
    if extra_env:
        for key, value in extra_env.items():
            docker_cmd.extend(["-e", f"{key}={value}"])

    docker_cmd.extend(
        [
            "-v",
            f"{resolved_root}:/workspace",
            "-w",
            "/workspace",
        ]
    )
    if hasattr(os, "getuid") and hasattr(os, "getgid"):
        docker_cmd.extend(["-u", f"{os.getuid()}:{os.getgid()}"])

    docker_cmd.append(image)
    docker_cmd.extend(container_argv)
    return docker_cmd

