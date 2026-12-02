"""SHA-256 checksum helpers for immutable artifacts."""

from __future__ import annotations

import hashlib


def compute_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_sha256(data: bytes, expected_sha256: str) -> bool:
    return compute_sha256(data) == expected_sha256.lower()
