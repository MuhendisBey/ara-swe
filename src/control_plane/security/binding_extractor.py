"""Generic 0-LLM Prompt Binding Extractor & Secret/LAN-IP Scrubber (ADR-021).

Runs deterministically *before* any raw user prompt reaches MinIO, Neo4j, Git, or
an LLM. Extracts RFC 1918 IPv4 addresses, credentials, and labeled infrastructure
parameters into a local gitignored LocalBindingManifest (mode 0600) and replaces
literal values in the prompt with `${VAR}` placeholders.
"""

from __future__ import annotations

import ipaddress
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.bindings import BindingSlotKind, ConcreteBinding, LocalBindingManifest
from control_plane.domain.errors import BindingValidationError

_RFC1918_NETS = (
    ipaddress.ip_network(f"{10}.0.0.0/8"),
    ipaddress.ip_network(f"{172}.16.0.0/12"),
    ipaddress.ip_network(f"{192}.{168}.0.0/16"),
)

_RFC5737_NETS = (
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
)

_ENV_ASSIGN_RE = re.compile(
    r"\b([A-Z][A-Z0-9_]{2,})\s*=\s*(\"[^\"\n]+\"|'[^'\n]+'|[^\s,;)\]]+)"
)

_LABELED_PARAM_RE = re.compile(
    r"(?i)\b([a-z][a-z0-9_-]*(?:\s+[a-z][a-z0-9_-]*){0,3}\s+"
    r"(?:api[\s_-]?key|ssh[\s_-]?user|ssh[\s_-]?port|app[\s_-]?id|"
    r"ip|host|hostname|port|username|user|password|pass|secret|token|container))\b"
    r"(?:\s*:\s*|\s*=\s*)(\"[^\"\n]+\"|'[^'\n]+'|[^\s,;)\]]+)"
)

_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_PEM_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_HIGH_CONF_TOKEN_RE = re.compile(
    r"\b(?:"
    r"gh[pousr]_[A-Za-z0-9]{16,}|"
    r"AIza[0-9A-Za-z_-]{16,}|"
    r"sk" + r"-[A-Za-z0-9_-]{16,}|"
    r"sk" + r"_[A-Za-z0-9_-]{16,}|"
    r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r")\b"
)

_STOP_PREFIX_WORDS = {
    "a",
    "an",
    "and",
    "are",
    "at",
    "configure",
    "connect",
    "deploy",
    "for",
    "from",
    "in",
    "into",
    "is",
    "my",
    "of",
    "on",
    "or",
    "point",
    "run",
    "send",
    "set",
    "the",
    "to",
    "use",
    "using",
    "with",
}

_SENSITIVE_SLOT_SUFFIXES = ("PASSWORD", "PASS", "SECRET", "TOKEN", "API_KEY", "PRIVATE_KEY")


class ScrubbedPromptResult(BaseModel):
    """Result of deterministic binding extraction and prompt scrubbing."""

    model_config = ConfigDict(extra="forbid")

    scrubbed_prompt: str
    bound_placeholders: list[str] = Field(default_factory=list)
    bindings_path: str
    extracted_count: int = 0
    missing_target_bindings: list[str] = Field(default_factory=list)


def default_bindings_path(repo_name: str) -> Path:
    """Return default per-repo local bindings manifest path outside Git (~/.control-plane/bindings/<repo>.yaml)."""
    safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", repo_name.strip()) or "default"
    return (Path.home() / ".control-plane" / "bindings" / f"{safe_slug}.yaml").resolve()


def is_private_rfc1918_ipv4(value: str) -> bool:
    """Return True strictly for private RFC 1918 IPv4 addresses (excluding loopback and RFC 5737 doc ranges)."""
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return False
    if addr.version != 4:
        return False
    return any(addr in net for net in _RFC1918_NETS)


def _is_doc_or_loopback_ip(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return False
    if addr.version != 4:
        return False
    return addr.is_loopback or any(addr in net for net in _RFC5737_NETS)


def _unquote(raw: str) -> str:
    stripped = raw.strip().rstrip(".,;")
    if len(stripped) >= 2 and (
        (stripped[0] == '"' and stripped[-1] == '"')
        or (stripped[0] == "'" and stripped[-1] == "'")
    ):
        return stripped[1:-1]
    return stripped


def _is_already_placeholder(value: str) -> bool:
    s = value.strip()
    return (s.startswith("${") and s.endswith("}")) or s.startswith("YOUR_")


def _normalize_slot_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", name.strip()).strip("_").upper()
    if not cleaned:
        raise BindingValidationError(f"Invalid empty binding slot name derived from {name!r}")
    if cleaned[0].isdigit():
        cleaned = f"VAR_{cleaned}"
    return cleaned


def load_local_binding_manifest(
    bindings_path: Path,
    *,
    repo_name: str = "default",
) -> LocalBindingManifest:
    """Load LocalBindingManifest YAML from disk, supporting both manifest schema and flat KV YAML."""
    resolved = bindings_path.expanduser().resolve()
    if not resolved.is_file():
        return LocalBindingManifest(
            manifest_id=f"local-bindings-{repo_name}",
            bindings={},
            validated_at=datetime.now(UTC),
            is_valid=True,
        )

    raw_data: Any = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    if isinstance(raw_data, dict) and "bindings" in raw_data and "manifest_id" in raw_data:
        return LocalBindingManifest.model_validate(raw_data)

    if isinstance(raw_data, dict):
        bindings: dict[str, ConcreteBinding] = {}
        for key, val in raw_data.items():
            slot = _normalize_slot_name(str(key))
            bindings[slot] = ConcreteBinding(
                slot_name=slot,
                kind=BindingSlotKind.PARAMETER,
                parameter_value=str(val),
            )
        return LocalBindingManifest(
            manifest_id=f"local-bindings-{repo_name}",
            bindings=bindings,
            validated_at=datetime.now(UTC),
            is_valid=True,
        )

    raise BindingValidationError(
        f"Expected mapping in local bindings YAML {resolved}",
        details={"bindings_path": str(resolved)},
    )


def save_local_binding_manifest(manifest: LocalBindingManifest, bindings_path: Path) -> None:
    """Persist LocalBindingManifest YAML locally with restrictive 0o600 permissions."""
    resolved = bindings_path.expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    payload = yaml.safe_dump(manifest.model_dump(mode="json"), sort_keys=False)
    fd = os.open(resolved, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    finally:
        os.chmod(resolved, 0o600)


def _load_target_required_bindings(targets_yaml_path: Path | None) -> set[str]:
    if targets_yaml_path is None or not targets_yaml_path.is_file():
        return set()
    try:
        parsed = yaml.safe_load(targets_yaml_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return set()
    if not isinstance(parsed, dict):
        return set()
    targets = parsed.get("targets")
    if not isinstance(targets, dict):
        return set()
    required: set[str] = set()
    for cfg in targets.values():
        if isinstance(cfg, dict):
            for key in cfg.get("required_bindings", []) or []:
                required.add(str(key))
    return required


def _candidate_slot_names(raw_label: str) -> list[str]:
    tokens = [t.upper() for t in re.split(r"[\s_-]+", raw_label.strip()) if t]
    # Drop any leading prose/connectors up to the last stop word before the final noun
    last_stop_idx = -1
    for idx in range(len(tokens) - 1):
        if tokens[idx].lower() in _STOP_PREFIX_WORDS:
            last_stop_idx = idx
    if last_stop_idx >= 0 and last_stop_idx < len(tokens) - 1:
        tokens = tokens[last_stop_idx + 1 :]

    if len(tokens) >= 2 and tokens[-2:] == ["API", "KEY"]:
        base_tokens = tokens[:-2]
        direct = "_".join([*base_tokens, "API_KEY"]) if base_tokens else "API_KEY"
        return [direct]
    if len(tokens) >= 2 and tokens[-2:] == ["SSH", "USER"]:
        base_tokens = tokens[:-2]
        direct = "_".join([*base_tokens, "SSH_USER"]) if base_tokens else "SSH_USER"
        return [direct, "_".join([*base_tokens, "USER"]) if base_tokens else "USER"]
    if len(tokens) >= 2 and tokens[-2:] == ["SSH", "PORT"]:
        base_tokens = tokens[:-2]
        direct = "_".join([*base_tokens, "SSH_PORT"]) if base_tokens else "SSH_PORT"
        return [direct]

    kind = tokens[-1]
    prefix = "_".join(tokens[:-1]) if len(tokens) > 1 else ""
    if kind == "IP":
        if prefix:
            ip_form = f"{prefix}_IP"
            host_form = f"{prefix}_HOST"
            # Short device abbreviations (<=3 chars, e.g. TV/VM/DB) stay *_IP; longer host labels prefer *_HOST unless *_IP is required
            if len(prefix) <= 3:
                return [ip_form, host_form]
            return [host_form, ip_form]
        return ["HOST_IP", "TARGET_HOST"]
    if kind in {"HOST", "HOSTNAME"}:
        return [f"{prefix}_HOST" if prefix else "TARGET_HOST"]
    if kind == "USERNAME":
        return [f"{prefix}_USER" if prefix else "TARGET_USER", "_".join(tokens)]
    if kind == "PASS":
        return [f"{prefix}_PASSWORD" if prefix else "PASSWORD", "_".join(tokens)]
    return ["_".join(tokens)]


def _resolve_slot_name(raw_label: str, known_required_slots: set[str]) -> str:
    candidates = _candidate_slot_names(raw_label)
    for cand in candidates:
        if cand in known_required_slots:
            return cand
    if known_required_slots:
        primary = candidates[0]
        suffix_matches = [req for req in sorted(known_required_slots) if req.endswith(f"_{primary}")]
        if len(suffix_matches) == 1:
            return suffix_matches[0]
    return candidates[0]


def _set_binding(
    manifest: LocalBindingManifest,
    slot_name: str,
    value: str,
) -> bool:
    normalized = _normalize_slot_name(slot_name)
    existing = manifest.bindings.get(normalized)
    if existing is not None and existing.parameter_value == value:
        return False
    manifest.bindings[normalized] = ConcreteBinding(
        slot_name=normalized,
        kind=BindingSlotKind.PARAMETER,
        parameter_value=value,
    )
    return True


def _next_generic_slot(prefix: str, manifest: LocalBindingManifest, value: str) -> str:
    for slot, binding in manifest.bindings.items():
        if binding.parameter_value == value:
            return slot
    idx = 1
    while f"{prefix}_{idx}" in manifest.bindings:
        idx += 1
    return f"{prefix}_{idx}"


def _mask_outside_placeholders(text: str, pattern: re.Pattern[str], replacer: Any) -> str:
    """Apply regex substitution without altering existing ${VAR} placeholders."""
    parts = re.split(r"(\$\{[A-Za-z_][A-Za-z0-9_]*\})", text)
    for idx in range(0, len(parts), 2):
        parts[idx] = pattern.sub(replacer, parts[idx])
    return "".join(parts)


def extract_and_scrub_bindings(
    raw_prompt: str,
    repo_name: str,
    *,
    bindings_path: Path | None = None,
    explicit_overrides: dict[str, str] | None = None,
    targets_yaml_path: Path | None = None,
    strict_unlabeled_secrets: bool = False,
) -> ScrubbedPromptResult:
    """Extract RFC 1918 IPs, secrets, and labeled infra params into LocalBindingManifest (0o600) and scrub prompt."""
    target_path = (bindings_path or default_bindings_path(repo_name)).expanduser().resolve()
    manifest = load_local_binding_manifest(target_path, repo_name=repo_name)
    known_required = _load_target_required_bindings(targets_yaml_path)

    extracted_count = 0
    mutated = False
    text = raw_prompt

    # 1. Explicit overrides (--set KEY=VALUE)
    for raw_key, raw_val in (explicit_overrides or {}).items():
        slot = _normalize_slot_name(raw_key)
        val = str(raw_val).strip()
        if not val:
            continue
        if _set_binding(manifest, slot, val):
            extracted_count += 1
            mutated = True

    # 2. Uppercase KEY=VALUE assignments inside prompt
    def _env_repl(match: re.Match[str]) -> str:
        nonlocal extracted_count, mutated
        slot = _normalize_slot_name(match.group(1))
        raw_val = match.group(2)
        val = _unquote(raw_val)
        if _is_already_placeholder(val):
            return match.group(0)
        if _is_doc_or_loopback_ip(val) and not is_private_rfc1918_ipv4(val):
            return match.group(0)
        if _set_binding(manifest, slot, val):
            extracted_count += 1
            mutated = True
        return f"{slot}=${{{slot}}}"

    text = _mask_outside_placeholders(text, _ENV_ASSIGN_RE, _env_repl)

    # 3. Generic natural-language labeled infra / credential parameters
    def _label_repl(match: re.Match[str]) -> str:
        nonlocal extracted_count, mutated
        raw_label = match.group(1)
        raw_val = match.group(2)
        val = _unquote(raw_val)
        if not val or _is_already_placeholder(val):
            return match.group(0)
        lower_label = raw_label.lower().split()[-1]
        if lower_label in {"ip", "host", "hostname"} and _is_doc_or_loopback_ip(val) and not is_private_rfc1918_ipv4(val):
            return match.group(0)
        slot = _resolve_slot_name(raw_label, known_required)
        if _set_binding(manifest, slot, val):
            extracted_count += 1
            mutated = True
        sep = ":" if ":" in match.group(0)[len(raw_label) : match.start(2) - match.start(0)] else "="
        trailing = ""
        if raw_val.endswith((",", ".", ";")):
            trailing = raw_val[-1]
        return f"{raw_label}{sep} ${{{slot}}}{trailing}" if sep == ":" else f"{raw_label}=${{{slot}}}{trailing}"

    text = _mask_outside_placeholders(text, _LABELED_PARAM_RE, _label_repl)

    # 4. Residual literal scrubbing for extracted private IPs and sensitive secrets
    for slot, binding in list(manifest.bindings.items()):
        val = binding.parameter_value or ""
        if not val:
            continue
        is_sensitive_slot = slot.endswith(_SENSITIVE_SLOT_SUFFIXES)
        if is_private_rfc1918_ipv4(val) or (is_sensitive_slot and len(val) >= 6):
            lit_pat = re.compile(re.escape(val))
            text = _mask_outside_placeholders(text, lit_pat, lambda _m, s=slot: f"${{{s}}}")

    # 5. Unlabeled safety net: RFC 1918 IPv4 addresses, PEM private keys, and high-confidence tokens
    def _unlabeled_pem_repl(match: re.Match[str]) -> str:
        nonlocal extracted_count, mutated
        secret = match.group(0)
        if strict_unlabeled_secrets:
            raise BindingValidationError("Prompt contains unlabeled private key block in strict mode")
        slot = _next_generic_slot("PRIVATE_KEY", manifest, secret)
        if _set_binding(manifest, slot, secret):
            extracted_count += 1
            mutated = True
        return f"${{{slot}}}"

    text = _mask_outside_placeholders(text, _PEM_KEY_RE, _unlabeled_pem_repl)

    def _unlabeled_tok_repl(match: re.Match[str]) -> str:
        nonlocal extracted_count, mutated
        tok = match.group(0)
        if strict_unlabeled_secrets:
            raise BindingValidationError("Prompt contains unlabeled secret token in strict mode")
        slot = _next_generic_slot("SECRET_TOKEN", manifest, tok)
        if _set_binding(manifest, slot, tok):
            extracted_count += 1
            mutated = True
        return f"${{{slot}}}"

    text = _mask_outside_placeholders(text, _HIGH_CONF_TOKEN_RE, _unlabeled_tok_repl)

    def _unlabeled_ip_repl(match: re.Match[str]) -> str:
        nonlocal extracted_count, mutated
        candidate = match.group(0)
        if not is_private_rfc1918_ipv4(candidate):
            return candidate
        if strict_unlabeled_secrets:
            raise BindingValidationError(
                "Prompt contains unlabeled private RFC 1918 IPv4 address in strict mode"
            )
        slot = _next_generic_slot("PRIVATE_HOST", manifest, candidate)
        if _set_binding(manifest, slot, candidate):
            extracted_count += 1
            mutated = True
        return f"${{{slot}}}"

    text = _mask_outside_placeholders(text, _IPV4_RE, _unlabeled_ip_repl)

    # Persist manifest when updated or newly populated
    param_map = manifest.parameter_map()
    if mutated or (param_map and not target_path.is_file()):
        manifest.validated_at = datetime.now(UTC)
        manifest.is_valid = True
        save_local_binding_manifest(manifest, target_path)

    bound_keys = sorted(param_map.keys())
    if bound_keys:
        refs = ", ".join(f"${{{k}}}" for k in bound_keys)
        text = (
            f"{text.rstrip()}\n\n"
            f"[Control Plane Binding Manifest Note: Bound placeholders in LocalBindingManifest "
            f"(reference using ${{VAR}}, never literal private IPs/secrets): {refs}]"
        )

    # Final self-audit: guarantee zero RFC 1918 IPv4 tokens survive in scrubbed_prompt
    for ip_match in _IPV4_RE.finditer(text):
        if is_private_rfc1918_ipv4(ip_match.group(0)):
            raise BindingValidationError(
                "Scrubbing audit failed: private IPv4 address remained in scrubbed prompt"
            )

    missing_target = sorted(known_required - set(bound_keys))
    return ScrubbedPromptResult(
        scrubbed_prompt=text,
        bound_placeholders=bound_keys,
        bindings_path=str(target_path),
        extracted_count=extracted_count,
        missing_target_bindings=missing_target,
    )
