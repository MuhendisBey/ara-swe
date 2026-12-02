"""Federated Knowledge Fabric-ready URN and governance enums/helpers (ADR-012 / D30)."""

from __future__ import annotations

import hashlib
import re
from enum import StrEnum

from pydantic import BaseModel, ConfigDict
from ulid import ULID

from control_plane.domain.errors import ControlPlaneError

_CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_URN_REGEX = re.compile(
    r"^urn:kfabric:([a-z0-9][a-z0-9._-]*):([a-z0-9][a-z0-9._-]*):([a-z0-9][a-z0-9._-]*):([a-z0-9][a-z0-9._-]*):([0-9A-HJKMNP-TV-Z]{26})$"
)


class ScopeLevel(StrEnum):
    L0_EXECUTION = "L0_EXECUTION"
    L1_TEAM = "L1_TEAM"
    L2_DOMAIN = "L2_DOMAIN"
    L3_ORG = "L3_ORG"
    L4_EXTERNAL = "L4_EXTERNAL"


class Shareability(StrEnum):
    LOCAL_ONLY = "LOCAL_ONLY"
    CANDIDATE_SHAREABLE = "CANDIDATE_SHAREABLE"
    SANITIZED_READY = "SANITIZED_READY"


class Classification(StrEnum):
    RESTRICTED = "RESTRICTED"
    INTERNAL = "INTERNAL"
    SHAREABLE = "SHAREABLE"


class ConflictStatus(StrEnum):
    CONSISTENT = "consistent"
    CONTEXT_DEPENDENT = "context_dependent"
    CONTRADICTORY = "contradictory"
    SUPERSEDED = "superseded"
    UNRESOLVED = "unresolved"


class ReleaseChannel(StrEnum):
    CANARY = "canary"
    FAST = "fast"
    STABLE = "stable"


class ParsedUrn(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    raw: str
    org: str
    domain: str
    team: str
    entity_type: str
    ulid: str


def _normalize_segment(value: str, label: str) -> str:
    cleaned = value.strip().lower().replace(" ", "-")
    if not cleaned or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", cleaned):
        raise ControlPlaneError(
            f"Invalid URN segment for {label}: {value!r}",
            code="INVALID_URN",
        )
    return cleaned


def deterministic_ulid(natural_key: str) -> str:
    """Derive a deterministic 26-char Crockford Base32 ULID-compatible identifier from a natural key."""
    digest = hashlib.sha256(natural_key.encode("utf-8")).digest()[:16]
    value = int.from_bytes(digest, "big")
    chars = ["0"] * 26
    for idx in range(25, -1, -1):
        chars[idx] = _CROCKFORD_ALPHABET[value & 0x1F]
        value >>= 5
    # Ensure top timestamp bit fits valid ULID range (0..7 for first Crockford char)
    chars[0] = _CROCKFORD_ALPHABET[int.from_bytes(digest[:1], "big") % 8]
    return "".join(chars)


def build_urn(
    *,
    org: str,
    domain: str,
    team: str,
    entity_type: str,
    ulid_str: str | None = None,
    natural_key: str | None = None,
) -> str:
    """Construct a globally unique URN: urn:kfabric:<org>:<domain>:<team>:<type>:<ulid>."""
    if ulid_str is None:
        ulid_str = deterministic_ulid(natural_key) if natural_key is not None else str(ULID())
    urn = (
        f"urn:kfabric:"
        f"{_normalize_segment(org, 'org')}:"
        f"{_normalize_segment(domain, 'domain')}:"
        f"{_normalize_segment(team, 'team')}:"
        f"{_normalize_segment(entity_type, 'entity_type')}:"
        f"{ulid_str.upper()}"
    )
    validate_urn(urn)
    return urn


def validate_urn(urn: str) -> ParsedUrn:
    """Validate and parse a Knowledge Fabric URN."""
    match = _URN_REGEX.match(urn)
    if not match:
        raise ControlPlaneError(
            f"Invalid Knowledge Fabric URN {urn!r}; expected urn:kfabric:<org>:<domain>:<team>:<type>:<26-char ULID>",
            code="INVALID_URN",
        )
    return ParsedUrn(
        raw=urn,
        org=match.group(1),
        domain=match.group(2),
        team=match.group(3),
        entity_type=match.group(4),
        ulid=match.group(5),
    )
