#!/usr/bin/env python3
"""Executable, fail-fast 5-slice pipeline runner for Samsung 65QN95B (Tizen 6.5) Split-Browser / WebRTC Thin-Client."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import CONFIG_DIR, ControlPlaneSettings
from control_plane.domain import (
    BindingSlotKind,
    Capability,
    ConcreteBinding,
    LocalBindingManifest,
    RepositoryRef,
    TaskRequest,
    WorkflowState,
)
from control_plane.domain.urns import ScopeLevel
from control_plane.memory.contracts import (
    EvidenceRef,
    MemoryCandidate,
    MemoryQuery,
    MemoryType,
    RepositoryValidity,
)
from control_plane.memory.manager import MemoryManager
from control_plane.memory.providers.neo4j_graph import (
    Neo4jMemoryProvider,
    build_embedding_provider,
)
from control_plane.memory.providers.schema import apply_neo4j_schema, create_neo4j_driver
from control_plane.memory.skill_registry import SkillRegistry
from control_plane.memory.topology_sync import TopologySyncWorker
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.overlay_simulator import ScenarioDelta
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest

SCRIPT_DIR = Path(__file__).resolve().parent
CONTROL_PLANE_ROOT = SCRIPT_DIR.parent
UMBRELLA_DIR = CONTROL_PLANE_ROOT.parent
DEFAULT_REPO_DIR = UMBRELLA_DIR.parent / "tizen-split-browser"
DEFAULT_REPORT_PATH = (
    UMBRELLA_DIR / ".agent_workspace" / "live_runs" / "split_browser_pipeline_report.json"
)

ORG = "intelligent-home"
DOMAIN = "media-devices"
TEAM = "tizen-browser"
REPO_NAME = "tizen-split-browser"

_DEFAULT_GITIGNORE = """node_modules/
dist/
coverage/
.env
.env.*
!.env.example
*.local.*
.DS_Store
"""

_MONOREPO_QUALITY_GATES_YAML = r"""version: "1"
gates:
  - id: tsconfig-target-es2019
    description: Tizen 6.5 (Chromium 85) requires ES2019 compilation target.
    kind: json_assert
    file: tsconfig.json
    field: compilerOptions.target
    equals: ES2019
    case_insensitive: true
    message: tsconfig.json compilerOptions.target must be ES2019.

  - id: tsconfig-strict-true
    description: Enforce strict TypeScript across workspace.
    kind: json_assert
    file: tsconfig.json
    field: compilerOptions.strict
    equals: true
    message: tsconfig.json compilerOptions.strict must be true.

  - id: no-post-chromium85-js-apis
    description: Forbid .at(), Object.hasOwn(), and structuredClone() unsupported on Tizen 6.5 Chromium 85.
    kind: forbidden_regex
    glob:
      - "packages/**/*.ts"
      - "apps/tizen-client/**/*.ts"
      - "apps/tizen-client/**/*.tsx"
    pattern: "(?:\\.at\\(|Object\\.hasOwn\\(|structuredClone\\()"
    ignore_line_comments: true
    message: Post-Chromium 85 API detected (.at(), Object.hasOwn(), or structuredClone()).

  - id: no-css-backdrop-filter
    description: Forbid CSS backdrop-filter in Tizen client stylesheets.
    kind: forbidden_regex
    glob: "apps/tizen-client/**/*.css"
    pattern: "backdrop-filter\\s*:"
    ignore_case: true
    ignore_line_comments: true
    message: CSS backdrop-filter is forbidden on Tizen 6.5 Chromium 85.

  - id: no-module-script-in-dist
    description: Classic IIFE output required over file:// (no type="module").
    kind: forbidden_regex
    glob:
      - "dist/index.html"
      - "apps/tizen-client/dist/index.html"
    if_exists: true
    pattern: "type\\s*=\\s*[\"']module[\"']"
    ignore_case: true
    message: Built dist/index.html must not include type="module".

  - id: no-rfc1918-lan-ip
    description: Enforce secret/IP hygiene (no private RFC 1918 LAN IPs in source or infra docs).
    kind: forbidden_regex
    glob:
      - "packages/**/*.ts"
      - "apps/**/*.ts"
      - "infra/**/*.yml"
      - "infra/**/*.yaml"
      - "infra/**/*.md"
      - "*.md"
    if_exists: true
    pattern: "\\b(?:192\\.168\\.\\d+\\.\\d+|10\\.\\d+\\.\\d+\\.\\d+|172\\.(?:1[6-9]|2\\d|3[01])\\.\\d+\\.\\d+)\\b"
    ignore_line_comments: true
    message: Do not hardcode RFC 1918 LAN IPs; use ${PROXMOX_HOST} env placeholders or RFC 5737 IPs (192.0.2.10).
"""


@dataclass(frozen=True)
class SliceSpec:
    index: int
    base_task_id: str
    title: str
    objective: str
    acceptance_criteria: list[str]
    target_files: list[str]


SLICE_SPECS: list[SliceSpec] = [
    SliceSpec(
        index=1,
        base_task_id="split-browser-t1",
        title="Monorepo Bootstrap, Shared Protocol & Command Pattern",
        objective=(
            "Task 1 of 5 (Monorepo Bootstrap, Shared Protocol & Command Pattern):\n"
            "Bootstrap the clean TypeScript + Vite + Vitest monorepo workspace while preserving existing `.gitignore` and `.control-plane/quality_gates.yaml`.\n"
            "Create or update ONLY the files scoped to this slice via `code_write`:\n"
            "1. `package.json`: name `tizen-split-browser`, `private: true`, `type: \"module\"`, scripts:\n"
            "   - `\"build\": \"tsc --noEmit\"`\n"
            "   - `\"test\": \"vitest run\"`\n"
            "   - devDependencies: `\"typescript\": \"^5.6.3\"`, `\"vite\": \"^5.4.11\"`, `\"vitest\": \"^2.1.8\"`, `\"@types/node\": \"^20.17.0\"`\n"
            "2. `tsconfig.json`: strict TypeScript with `\"target\": \"ES2019\"`, `\"strict\": true`, `\"module\": \"ESNext\"`, `\"moduleResolution\": \"Bundler\"`, `\"lib\": [\"ES2019\", \"DOM\"]`, `\"noEmit\": true`, `\"skipLibCheck\": true`, `\"baseUrl\": \".\"`, `\"paths\": {\"@split-browser/protocol\": [\"packages/protocol/src/index.ts\"], \"@split-browser/protocol/*\": [\"packages/protocol/src/*\"]}`, `\"include\": [\"packages\", \"apps\", \"vitest.config.ts\"]`.\n"
            "3. `vitest.config.ts`: Vitest config with `include: [\"packages/**/tests/**/*.test.ts\", \"apps/**/tests/**/*.test.ts\"]` and resolve alias `@split-browser/protocol` -> `./packages/protocol/src/index.ts`.\n"
            "4. `packages/protocol/src/constants.ts`: Centralized non-magic constants (`MIN_NORM_COORD = 0`, `MAX_NORM_COORD = 1`, `LONG_PRESS_MS = 500`, `EDGE_HOTZONE_TOP = 0.05`, `EDGE_HOTZONE_BOTTOM = 0.95`, `WHEEL_DELTA_Y = 120`, and `TIZEN_KEY_CODES` mapping `UP`, `DOWN`, `LEFT`, `RIGHT`, `ENTER`, `RETURN/BACK=10009`, `CH_UP`, `CH_DOWN`, `PLAY_PAUSE`, `YELLOW`).\n"
            "5. `packages/protocol/src/messages.ts`: Typed discriminated unions (`PointerEventMessage`, `WheelEventMessage`, `ImeMessage` with `IME_OPEN`/`IME_CLOSE`/`IME_TEXT_SYNC`, `ShortcutMessage`), helper `clampNormalizedCoord(value: number): number` clamping `-0.5 -> 0` and `1.5 -> 1` (rejecting NaN/Infinity), and runtime validator `parseProtocolMessage(raw: unknown)` returning typed union or throwing descriptive validation error on malformed payloads.\n"
            "6. `packages/protocol/src/commands.ts`: Command Pattern classes/factories (`OpenInNewTabCommand`, `RefreshOrBackCommand`, `CloseTabCommand`, `PageScrollCommand`) with pure `serialize()` / `deserializeCommand()` round-trip helpers.\n"
            "7. `packages/protocol/src/index.ts`: Barrel re-exporting constants, messages, and commands.\n"
            "8. `packages/protocol/tests/protocol.test.ts`: Comprehensive Vitest unit tests covering boundary clamping (`-0.5 -> 0`, `1.5 -> 1`, `NaN` rejection), invalid message rejection, and command round-trip `serialize()`/`deserializeCommand()`.\n"
            "Respect ES2019 / Chromium 85 rules (no `.at()`, `Object.hasOwn()`, `structuredClone()`). Run `install_dependencies`, `run_build`, and `run_unit_tests(target=\".\")`, then `git_commit`."
        ),
        acceptance_criteria=[
            "Root package.json, vitest.config.ts, and strict ES2019 tsconfig.json with @split-browser/protocol paths alias compile cleanly via npm run build",
            "packages/protocol/src/constants.ts centralizes LONG_PRESS_MS=500, EDGE_HOTZONE_TOP=0.05, EDGE_HOTZONE_BOTTOM=0.95, WHEEL_DELTA_Y=120, and Tizen key codes without magic numbers",
            "PointerEventMessage clamps out-of-range coordinates (-0.5 -> 0, 1.5 -> 1) and rejects non-finite coordinates and malformed payloads with explicit unit tests",
            "Command Pattern classes (OpenInNewTabCommand, RefreshOrBackCommand, CloseTabCommand, PageScrollCommand) pass pure serialize/deserialize round-trip unit tests",
        ],
        target_files=[
            "package.json",
            "tsconfig.json",
            "vitest.config.ts",
            "packages/protocol/src/constants.ts",
            "packages/protocol/src/messages.ts",
            "packages/protocol/src/commands.ts",
            "packages/protocol/src/index.ts",
            "packages/protocol/tests/protocol.test.ts",
        ],
    ),
    SliceSpec(
        index=2,
        base_task_id="split-browser-t2",
        title="Tizen Remote Input Core (LongPressTimer + StateMachine)",
        objective=(
            "Task 2 of 5 (Tizen Remote Input Core — LongPressTimer & InputModeStateMachine):\n"
            "Build the Tizen TV remote input handling modules importing shared types and constants from `@split-browser/protocol`:\n"
            "1. `apps/tizen-client/src/input/longPressTimer.ts`: `LongPressTimerController` using explicit app-layer `setTimeout(LONG_PRESS_MS)` (`500ms`) that ignores OS auto-repeat events (`event.repeat === true`); releasing key (`handleKeyUp`) before `500ms` cancels timer and emits `'left_click'`; holding `>= 500ms` fires `'long_press'` (opening context menu) without emitting `'left_click'` on release.\n"
            "2. `apps/tizen-client/src/input/inputStateMachine.ts`: `InputModeStateMachine` implementing State Pattern (`CURSOR_MODE` vs `CONTEXT_MENU_MODE`), a compact 3-item context menu (`Open in New Tab`, `Refresh / Back`, `Close Tab`) dispatching typed `@split-browser/protocol` Commands, `Back` (`10009` / `Escape`) closing menu in `CONTEXT_MENU_MODE`, and physical remote shortcuts in `CURSOR_MODE` (`CH+`/`CH-` -> `PageUp`/`PageDown`, `Play/Pause` -> `Space`, `Yellow` -> manual `IME_OPEN` toggle).\n"
            "3. `apps/tizen-client/tests/input.test.ts`: Vitest unit tests using `vi.useFakeTimers()` explicitly testing `499ms` release (emits `'left_click'`, stays in `CURSOR_MODE`) vs `500ms` hold (transitions to `CONTEXT_MENU_MODE`, zero `'left_click'`), ignoring repeated `keydown` with `repeat: true`, and strict `CURSOR_MODE` vs `CONTEXT_MENU_MODE` navigation/shortcut isolation.\n"
            "Run `run_build` and `run_unit_tests(target=\".\")`, then `git_commit`."
        ),
        acceptance_criteria=[
            "LongPressTimerController ignores OS repeat=true events and verifies 499ms short press emits left_click while 500ms hold triggers long_press without left_click via vi.useFakeTimers() unit tests",
            "InputModeStateMachine enforces CURSOR_MODE vs CONTEXT_MENU_MODE isolation with 3 menu commands (Open in New Tab, Refresh / Back, Close Tab) and Back closing menu",
            "Physical remote shortcuts (CH+/CH- -> PageUp/PageDown, Play/Pause -> Space, Yellow -> manual IME trigger) have explicit unit tests",
        ],
        target_files=[
            "apps/tizen-client/src/input/longPressTimer.ts",
            "apps/tizen-client/src/input/inputStateMachine.ts",
            "apps/tizen-client/tests/input.test.ts",
        ],
    ),
    SliceSpec(
        index=3,
        base_task_id="split-browser-t3",
        title="Tizen 4K WebRTC Thin-Client HUD, Cursor, EdgeScroll & IME Bridge",
        objective=(
            "Task 3 of 5 (Tizen 4K WebRTC Thin-Client HUD & Engines):\n"
            "Implement the Tizen 6.5 UI/WebRTC thin-client engines using `@split-browser/protocol` and clean SRP separation:\n"
            "1. `apps/tizen-client/src/ui/cursorEngine.ts`: `CursorEngine` mapping normalized `(0..1)` coordinates onto `3840x2160` viewport using GPU `transform: translate3d(...)`.\n"
            "2. `apps/tizen-client/src/ui/edgeScrollEngine.ts`: `EdgeScrollEngine` monitoring `Y >= EDGE_HOTZONE_BOTTOM` (`0.95`) and `Y <= EDGE_HOTZONE_TOP` (`0.05`); when directional key remains held in hotzone, pumps `WheelEventMessage` (`deltaY: +120` or `-120`) via `requestAnimationFrame` and stops immediately via `cancelAnimationFrame` on keyup or leaving hotzone.\n"
            "3. `apps/tizen-client/src/ui/imeProxyBridge.ts`: `ImeProxyBridge` binding `#tizen-ime-trap` (`focus()` strictly on incoming `IME_OPEN`, setting input value from `currentValue`; `blur()` on `IME_CLOSE`; streaming edits as `IME_TEXT_SYNC`; NEVER calling `focus()` on local clicks).\n"
            "4. `apps/tizen-client/src/ui/contextMenuUi.ts`: Renders 3–4 compact menu items (`Open in New Tab`, `Refresh / Back`, `Close Tab`) driven by `InputModeStateMachine` state.\n"
            "5. `apps/tizen-client/src/bridge/webrtcBridge.ts`: Bridge/Proxy abstraction managing WebRTC `<video>` stream attach and DataChannel/WebSocket typed command/message transport.\n"
            "6. `apps/tizen-client/index.html`, `apps/tizen-client/config.xml` (valid Samsung Tizen 6.5 `<widget>` manifest with `tv-samsung` profile, `hwkey-event=\"enable\"`, internet & `tv.inputdevice` privileges), and `apps/tizen-client/styles/hud.css` (zero `backdrop-filter`!).\n"
            "7. `apps/tizen-client/tests/hud.test.ts`: Vitest unit tests verifying `Y = 0.94` does NOT emit scroll, `Y = 0.95` pumps `deltaY: +120` via rAF, keyup immediately calls `cancelAnimationFrame`, and `ImeProxyBridge` never focuses `#tizen-ime-trap` on local click without `IME_OPEN`.\n"
            "Respect ES2019 / Chromium 85 gates. Run `run_build` and `run_unit_tests(target=\".\")`, then `git_commit`."
        ),
        acceptance_criteria=[
            "CursorEngine maps normalized 0..1 coordinates to 3840x2160 translate3d transform cleanly",
            "EdgeScrollEngine boundary tests prove Y=0.94 does not scroll, Y=0.95 emits deltaY=+120 (Y=0.05 emits -120) via rAF, and keyup cancels rAF immediately",
            "ImeProxyBridge unit tests prove local clicks NEVER focus #tizen-ime-trap without explicit IME_OPEN and focus/blur track IME_OPEN/IME_CLOSE with IME_TEXT_SYNC",
            "apps/tizen-client/config.xml is valid Tizen 6.5 widget XML and styles/hud.css uses zero backdrop-filter",
        ],
        target_files=[
            "apps/tizen-client/src/ui/cursorEngine.ts",
            "apps/tizen-client/src/ui/edgeScrollEngine.ts",
            "apps/tizen-client/src/ui/imeProxyBridge.ts",
            "apps/tizen-client/src/ui/contextMenuUi.ts",
            "apps/tizen-client/src/bridge/webrtcBridge.ts",
            "apps/tizen-client/index.html",
            "apps/tizen-client/config.xml",
            "apps/tizen-client/styles/hud.css",
            "apps/tizen-client/tests/hud.test.ts",
        ],
    ),
    SliceSpec(
        index=4,
        base_task_id="split-browser-t4",
        title="Chrome DOM Focus-Tracker Extension (Observer Pattern)",
        objective=(
            "Task 4 of 5 (Chrome DOM Focus-Tracker Extension — MV3 Observer):\n"
            "Implement the headless Chrome DOM Focus-Tracker content script that decides remotely when the Tizen TV IME should open or close:\n"
            "1. `apps/chrome-extension/manifest.json`: Manifest V3 extension (`manifest_version: 3`) registering the Focus-Tracker content script across `<all_urls>`.\n"
            "2. `apps/chrome-extension/src/focusObserver.ts`: Observer Pattern attaching `focusin` and `focusout` listeners to an injected Document-like target (DOM abstraction so tests run in pure Node Vitest without jsdom if unavailable). Inspects `event.target`: emits `IME_OPEN` with `currentValue` ONLY for text-editable elements (`TEXTAREA`, `isContentEditable === true`, or `INPUT` whose `type` is in `['text','search','url','email','password','tel','number']` / omitted — explicitly EXCLUDING `checkbox`, `radio`, `button`, `submit`, `range`, `file`). Emits `IME_CLOSE` on `focusout` only when transitioning out of an active editable element. Export a clean `detach()` handle.\n"
            "3. `apps/chrome-extension/tests/focusObserver.test.ts`: Vitest unit tests with clean DOM doubles proving `<button>`, `<a>`, `<div>`, `<video>`, and `<input type=\"checkbox\">` NEVER emit `IME_OPEN`, while `<input type=\"text\">`, `<textarea>`, and `contentEditable` elements emit `IME_OPEN` with `currentValue` and matching `IME_CLOSE` on `focusout`.\n"
            "Run `run_build` and `run_unit_tests(target=\".\")`, then `git_commit`."
        ),
        acceptance_criteria=[
            "apps/chrome-extension/manifest.json defines a valid MV3 content_scripts configuration",
            "FocusObserver emits IME_OPEN with currentValue ONLY for text-like INPUT, TEXTAREA, and isContentEditable targets and emits IME_CLOSE on focusout",
            "Unit tests prove <button>, <a>, <div>, <video>, and <input type='checkbox'> never trigger IME_OPEN while text inputs, textareas, and contentEditable elements do",
        ],
        target_files=[
            "apps/chrome-extension/manifest.json",
            "apps/chrome-extension/src/focusObserver.ts",
            "apps/chrome-extension/tests/focusObserver.test.ts",
        ],
    ),
    SliceSpec(
        index=5,
        base_task_id="split-browser-t5",
        title="Proxmox WebRTC Stack + Protocol ToggleFullscreenCommand Impact",
        objective=(
            "Task 5 of 5 (Proxmox WebRTC Stack + Cross-Package Protocol Extension):\n"
            "1. `infra/proxmox/docker-compose.yml` & `infra/proxmox/README.md`: Proxmox Docker LXC Compose stack running a headless Chromium WebRTC streamer (`m1k1o/neko` chromium image with uBlock Origin + mounted `../../apps/chrome-extension`, explicit `NEKO_WEBRTC_EPR` / UDP port range, and 1080p/4K display env vars).\n"
            "   CRITICAL SECRET/IP HYGIENE: NEVER write real LAN IPs (`192.168.x.x`, `10.x.x.x`, `172.16-31.x.x`) anywhere in Compose or README! Use environment variables (`${PROXMOX_HOST}`, `${WEBRTC_NAT1TO1}`) and RFC 5737 documentation IPs (`192.0.2.10`) in examples.\n"
            "2. Cross-package protocol extension exercising downstream impact across `packages/protocol` -> `apps/tizen-client`:\n"
            "   - Add `ToggleFullscreenCommand` (`type: 'TOGGLE_FULLSCREEN'`) to `packages/protocol/src/commands.ts` (and export via `packages/protocol/src/index.ts`).\n"
            "   - Wire `'Toggle Fullscreen'` command handling into `apps/tizen-client/src/input/inputStateMachine.ts` and `apps/tizen-client/src/bridge/webrtcBridge.ts`.\n"
            "   - Extend unit tests in `packages/protocol/tests/protocol.test.ts` and `apps/tizen-client/tests/input.test.ts` covering `ToggleFullscreenCommand` serialization round-trip and dispatch.\n"
            "Run `run_build` and `run_unit_tests(target=\".\")`, then `git_commit`."
        ),
        acceptance_criteria=[
            "infra/proxmox/docker-compose.yml and infra/proxmox/README.md configure headless WebRTC Chromium + Chrome extension mount with zero hardcoded RFC 1918 LAN IPs (only ${VAR} placeholders or RFC 5737 192.0.2.x)",
            "ToggleFullscreenCommand is implemented in packages/protocol/src/commands.ts, exported from @split-browser/protocol, and wired into apps/tizen-client",
            "Protocol and tizen-client unit tests pass verifying ToggleFullscreenCommand round-trip serialization and dispatch",
        ],
        target_files=[
            "infra/proxmox/docker-compose.yml",
            "infra/proxmox/README.md",
            "packages/protocol/src/commands.ts",
            "packages/protocol/src/index.ts",
            "packages/protocol/tests/protocol.test.ts",
            "apps/tizen-client/src/input/inputStateMachine.ts",
            "apps/tizen-client/src/bridge/webrtcBridge.ts",
            "apps/tizen-client/tests/input.test.ts",
        ],
    ),
]


def _run_git(repo_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        check=check,
        text=True,
        capture_output=True,
    )


def _ensure_repo_and_quality_gates(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    if not (repo_dir / ".git").exists():
        _run_git(repo_dir, "init", "-b", "main")

    # Refuse nested git inside control-plane repo
    if CONTROL_PLANE_ROOT in repo_dir.resolve().parents:
        raise RuntimeError(
            f"Refusing to create nested target Git repository inside {CONTROL_PLANE_ROOT}: {repo_dir}"
        )

    gitignore = repo_dir / ".gitignore"
    if not gitignore.is_file():
        gitignore.write_text(_DEFAULT_GITIGNORE, encoding="utf-8")

    qg_path = repo_dir / ".control-plane" / "quality_gates.yaml"
    qg_path.parent.mkdir(parents=True, exist_ok=True)
    if not qg_path.is_file():
        qg_path.write_text(_MONOREPO_QUALITY_GATES_YAML, encoding="utf-8")

    head_check = _run_git(repo_dir, "rev-parse", "--verify", "HEAD", check=False)
    status = _run_git(repo_dir, "status", "--porcelain")
    if head_check.returncode != 0 or status.stdout.strip():
        _run_git(repo_dir, "checkout", "-B", "main")
        _run_git(repo_dir, "add", ".gitignore", ".control-plane/quality_gates.yaml")
        _run_git(
            repo_dir,
            "-c",
            "user.name=Control Plane Bootstrap",
            "-c",
            "user.email=bootstrap@control-plane.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "chore: bootstrap tizen-split-browser repository and quality gates",
        )


def _seed_split_browser_knowledge(
    neo4j_provider: Neo4jMemoryProvider,
    minio: MinioArtifactStore,
) -> dict[str, Any]:
    skill_registry = SkillRegistry(
        neo4j_provider,
        org=ORG,
        domain=DOMAIN,
        team=TEAM,
    )
    spec = SkillRegistry.load_skill_file(CONFIG_DIR / "skills" / "tizen_wgt_deploy.yaml")
    manifest = LocalBindingManifest(
        manifest_id="bind-split-browser-tizen-skill",
        bindings={
            "deploy_capability": ConcreteBinding(
                slot_name="deploy_capability",
                kind=BindingSlotKind.TOOL_CAPABILITY,
                target_capability=Capability.DEPLOYMENT,
                target_tool_provider="declarative_deployer",
            ),
            "TV_IP": ConcreteBinding(
                slot_name="TV_IP",
                kind=BindingSlotKind.PARAMETER,
                parameter_value="192.0.2.50",
            ),
            "TIZEN_APP_ID": ConcreteBinding(
                slot_name="TIZEN_APP_ID",
                kind=BindingSlotKind.PARAMETER,
                parameter_value="SplitBrwsr.App",
            ),
        },
        is_valid=True,
    )
    proc_res = skill_registry.register_skill(
        spec,
        task_id="split-browser-seed",
        repository="*",
        local_binding_manifest=manifest,
        available_capabilities={Capability.DEPLOYMENT, Capability.BUILD},
        activate=True,
    )

    manager = MemoryManager(neo4j_provider, org=ORG, domain=DOMAIN, team=TEAM)
    rule_defs = [
        (
            "split-browser-rule-chromium85",
            MemoryType.RULE,
            "Tizen 6.5 / Chromium 85 target: ES2019 strict TS, IIFE without type=module, zero .at/Object.hasOwn/structuredClone/backdrop-filter",
            (
                "Tizen 6.5 / Chromium 85 Target Rule: tsconfig.json MUST target ES2019 with strict=true; "
                "production Vite bundles MUST emit classic IIFE without <script type='module'>; "
                "forbid .at(), Object.hasOwn(), structuredClone(), and CSS backdrop-filter."
            ),
        ),
        (
            "split-browser-rule-solid-kiss",
            MemoryType.RULE,
            "SOLID / KISS / Zero Magic Numbers across Split-Browser modules",
            (
                "SOLID / KISS / Zero Magic Numbers Rule: Keep strict separation of concerns using State, "
                "Command, Observer, and Bridge/Proxy patterns; forbid God Objects and global mutable state; "
                "centralize constants (500ms, 0.95, 0.05, 120, Tizen key codes) in @split-browser/protocol."
            ),
        ),
        (
            "split-browser-lesson-ime-proxy",
            MemoryType.LESSON,
            "Shadow Input IME Proxy: never open TV keyboard on local click; only IME_OPEN / IME_CLOSE",
            (
                "Shadow Input IME Proxy Rule: The Tizen TV client MUST NEVER focus #tizen-ime-trap or open the "
                "virtual keyboard on a local click by itself; only focus on explicit IME_OPEN from the Chrome "
                "DOM Focus-Tracker (INPUT, TEXTAREA, isContentEditable) and blur on IME_CLOSE."
            ),
        ),
    ]

    seeded_urns: list[dict[str, str]] = [
        {"type": "Procedure", "urn": proc_res.memory_id, "status": proc_res.status.value}
    ]
    for cid, mtype, summary, statement in rule_defs:
        art = minio.put_artifact(
            task_id="split-browser-seed",
            name=f"{cid}.txt",
            content=statement + "\n",
            summary=summary,
        )
        ev = EvidenceRef(
            evidence_id=f"ev-{cid}",
            uri=art.uri,
            sha256=art.sha256 or hashlib.sha256(statement.encode("utf-8")).hexdigest(),
            summary=summary,
        )
        candidate = MemoryCandidate(
            candidate_id=cid,
            statement=statement,
            summary=summary,
            type=mtype,
            proposed_scope=ScopeLevel.L1_TEAM,
            scope_id=TEAM,
            producer_profile="supervisor",
            runtime_id="control_plane_seed",
            task_id="split-browser-seed",
            evidence_refs=[ev],
            repository_validity=RepositoryValidity(
                repository="*",
                branch="*",
                commit="*",
            ),
            confidence=0.95,
            applies_to_urns=[proc_res.memory_id],
        )
        write_res = manager.submit_candidate(
            candidate,
            task_id="split-browser-seed",
            qa_confirmed=True,
            activate=True,
        )
        seeded_urns.append(
            {
                "type": mtype.value,
                "urn": write_res.memory_id,
                "status": write_res.status.value,
            }
        )

    return {"procedure_urn": proc_res.memory_id, "seeded_entries": seeded_urns}


def _query_task_events(pg: PostgresStateStore, task_id: str, *, limit: int = 5) -> list[dict[str, Any]]:
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT state_version, event_type, actor, payload, occurred_at
            FROM task_events
            WHERE task_id = %s
            ORDER BY state_version DESC
            LIMIT %s
            """,
            (task_id, limit),
        )
        rows = [dict(r) for r in cur.fetchall()]
    for row in rows:
        if row.get("occurred_at") is not None:
            row["occurred_at"] = str(row["occurred_at"])
    return rows


def _query_task_telemetry(pg: PostgresStateStore, task_id: str) -> list[dict[str, Any]]:
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT profile, runtime_id, tokens_used, tool_calls, duration_ms, cost_usd, recorded_at
            FROM usage_telemetry
            WHERE task_id = %s
            ORDER BY recorded_at ASC
            """,
            (task_id,),
        )
        tel_rows = [dict(r) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT state_version, event_type, payload
            FROM task_events
            WHERE task_id = %s AND (payload ? 'model_used')
            ORDER BY state_version ASC
            """,
            (task_id,),
        )
        model_events = [dict(r) for r in cur.fetchall()]

    model_by_profile: dict[str, list[dict[str, Any]]] = {}
    for ev in model_events:
        payload = ev.get("payload") or {}
        prof = str(payload.get("profile") or "")
        if prof:
            model_by_profile.setdefault(prof, []).append(
                {
                    "model_used": payload.get("model_used"),
                    "model_escalated": bool(payload.get("model_escalated", False)),
                    "event_type": ev.get("event_type"),
                }
            )

    seen_counts: dict[str, int] = {}
    for row in tel_rows:
        prof = row["profile"]
        idx = seen_counts.get(prof, 0)
        seen_counts[prof] = idx + 1
        matches = model_by_profile.get(prof, [])
        if idx < len(matches):
            row["model_used"] = matches[idx]["model_used"]
            row["model_escalated"] = matches[idx]["model_escalated"]
        elif matches:
            row["model_used"] = matches[-1]["model_used"]
            row["model_escalated"] = matches[-1]["model_escalated"]
        else:
            row["model_used"] = None
            row["model_escalated"] = False
        if row.get("recorded_at") is not None:
            row["recorded_at"] = str(row["recorded_at"])
    return tel_rows


def _verify_artifacts(minio: MinioArtifactStore, refs: list[Any]) -> dict[str, Any]:
    verified = 0
    failed: list[dict[str, str]] = []
    for ref in refs:
        try:
            minio.get_artifact_bytes(ref)
            verified += 1
        except Exception as exc:  # noqa: BLE001
            failed.append({"artifact_id": ref.artifact_id, "error": str(exc)})
    return {"total": len(refs), "verified_sha256": verified, "failed": failed}


def _collect_neo4j_snapshot(driver: Any) -> dict[str, Any]:
    with driver.session() as session:
        topo_counts = session.run(
            """
            MATCH (n)
            WHERE n.org = $org AND n.repository = $repo
            RETURN labels(n)[0] AS label, count(n) AS count
            ORDER BY label
            """,
            org=ORG,
            repo=REPO_NAME,
        ).data()
        memories = session.run(
            """
            MATCH (m)
            WHERE m.org = $org AND (m:Procedure OR m:Rule OR m:Lesson)
            RETURN labels(m)[0] AS label, coalesce(m.id, m.memory_id) AS urn, m.status AS status, m.summary AS summary
            ORDER BY label, urn
            """,
            org=ORG,
        ).data()
    return {"topology_counts": topo_counts, "knowledge_entries": memories}


def _build_task_record(
    *,
    slice_spec: SliceSpec,
    task_id: str,
    state: Any,
    telemetry: list[dict[str, Any]],
    artifact_check: dict[str, Any],
) -> dict[str, Any]:
    return {
        "slice": slice_spec.index,
        "task_id": task_id,
        "title": slice_spec.title,
        "workflow_state": state.execution.current_state.value,
        "version": state.identity.version,
        "branch_name": state.implementation.branch_name,
        "changed_files": state.implementation.changed_files,
        "commits": state.implementation.commits,
        "qa_verdict": state.qa.verdict.value,
        "review_decision": state.review.decision.value,
        "tokens_used": state.budgets.tokens_used,
        "tool_calls": state.budgets.tool_calls,
        "telemetry": telemetry,
        "artifacts": artifact_check,
        "qa_findings": [f.model_dump(mode="json") for f in state.qa.findings],
        "review_findings": [f.model_dump(mode="json") for f in state.review.findings],
    }


def _merge_branch_into_main(repo_dir: Path, branch_name: str, task_id: str) -> str:
    _run_git(repo_dir, "checkout", "main")
    _run_git(
        repo_dir,
        "-c",
        "user.name=Control Plane Merge",
        "-c",
        "user.email=merge@control-plane.invalid",
        "merge",
        "--no-ff",
        branch_name,
        "-m",
        f"Merge {branch_name} ({task_id})",
    )
    return _run_git(repo_dir, "rev-parse", "HEAD").stdout.strip()


def _write_report(report_path: Path, report: dict[str, Any]) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")


async def run_pipeline(args: argparse.Namespace) -> int:
    os.environ["CONTROL_PLANE_LLM_MODE"] = args.llm_mode
    os.environ["CONTROL_PLANE_DOCKER_TOOLCHAIN"] = "true"
    os.environ.setdefault("CONTROL_PLANE_NODE_IMAGE", "node:20-bookworm-slim")

    repo_dir = args.repo_dir.resolve()
    report_path = args.report_path.resolve()

    _ensure_repo_and_quality_gates(repo_dir)

    settings = ControlPlaneSettings()
    pg = PostgresStateStore(settings.postgres_dsn)
    pg.apply_migrations()

    driver = create_neo4j_driver(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    apply_neo4j_schema(driver, vector_dimensions=settings.embedding_dimensions)
    embedder = build_embedding_provider(settings)
    neo4j_provider = Neo4jMemoryProvider(driver, org=ORG, embedder=embedder)
    retrieval_api = RetrievalAPI(driver, neo4j_provider)
    topo_worker = TopologySyncWorker(neo4j_provider)

    minio = MinioArtifactStore(
        endpoint=settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        bucket=settings.minio_bucket,
        secure=settings.minio_secure,
    )
    minio.ensure_bucket()

    report: dict[str, Any] = {
        "started_at": datetime.now(UTC).isoformat(),
        "repo_dir": str(repo_dir),
        "llm_mode": args.llm_mode,
        "docker_toolchain": True,
        "auto_merge": args.auto_merge,
        "max_tokens": args.max_tokens,
        "seeding": None,
        "tasks": [],
        "simulated_impact_task5": None,
        "neo4j_snapshot": None,
        "status": "RUNNING",
    }

    try:
        if not args.skip_seed:
            seed_info = _seed_split_browser_knowledge(neo4j_provider, minio)
            report["seeding"] = seed_info
            print(f"[SEED] Active Procedure={seed_info['procedure_urn']}", flush=True)

        if args.only_task is not None:
            selected_slices = [s for s in SLICE_SPECS if s.index == args.only_task]
        else:
            selected_slices = [s for s in SLICE_SPECS if s.index >= args.from_task]
            # Backfill prior slices already recorded in PostgreSQL when resuming via --from-task > 1
            for prior_spec in [s for s in SLICE_SPECS if s.index < args.from_task]:
                prior_task_id = (
                    f"{prior_spec.base_task_id}-{args.run_suffix}"
                    if args.run_suffix
                    else prior_spec.base_task_id
                )
                prior_state = pg.get_task(prior_task_id)
                if prior_state is not None:
                    prior_tel = _query_task_telemetry(pg, prior_task_id)
                    prior_art = _verify_artifacts(minio, prior_state.artifacts.refs)
                    report["tasks"].append(
                        _build_task_record(
                            slice_spec=prior_spec,
                            task_id=prior_task_id,
                            state=prior_state,
                            telemetry=prior_tel,
                            artifact_check=prior_art,
                        )
                    )

        supervisor = Supervisor(
            pg_store=pg,
            neo4j_provider=neo4j_provider,
            retrieval_api=retrieval_api,
            artifact_store=minio,
        )

        for slice_spec in selected_slices:
            task_id = (
                f"{slice_spec.base_task_id}-{args.run_suffix}"
                if args.run_suffix
                else slice_spec.base_task_id
            )
            print(f"\n=== [{slice_spec.index}/5] {task_id}: {slice_spec.title} ===", flush=True)

            pre_impact: list[dict[str, Any]] | None = None
            if slice_spec.index == 5:
                impact_resp = retrieval_api.retrieve(
                    RetrievalRequest(
                        query=MemoryQuery(
                            query_text="ToggleFullscreenCommand cross-package protocol impact",
                            org=ORG,
                            repository=REPO_NAME,
                        ),
                        file_paths=[
                            "packages/protocol/src/commands.ts",
                            "packages/protocol/src/index.ts",
                        ],
                        scenario_delta=ScenarioDelta(
                            changed_files=[
                                "packages/protocol/src/commands.ts",
                                "packages/protocol/src/index.ts",
                            ],
                            modified_symbols=["ToggleFullscreenCommand"],
                        ),
                    )
                )
                pre_impact = impact_resp.simulated_impacts
                print(f"[WHAT-IF] Task 5 pre-flight SIMULATED_IMPACT count={len(pre_impact)}", flush=True)

            request = TaskRequest(
                objective=slice_spec.objective,
                acceptance_criteria=slice_spec.acceptance_criteria,
                repository_ref=RepositoryRef(
                    org=ORG,
                    domain=DOMAIN,
                    team=TEAM,
                    repo_name=REPO_NAME,
                    repo_path=str(repo_dir),
                    base_branch="main",
                    bootstrap_if_empty=True,
                    toolchain="tizen",
                ),
                metadata={"test_target": "."},
            )

            state = await supervisor.run_to_approval(
                request,
                task_id=task_id,
                max_tokens=args.max_tokens,
            )

            telemetry = _query_task_telemetry(pg, task_id)
            artifact_check = _verify_artifacts(minio, state.artifacts.refs)

            task_record = _build_task_record(
                slice_spec=slice_spec,
                task_id=task_id,
                state=state,
                telemetry=telemetry,
                artifact_check=artifact_check,
            )

            if state.execution.current_state != WorkflowState.APPROVED:
                last_events = _query_task_events(pg, task_id, limit=5)
                task_record["last_events"] = last_events
                report["tasks"].append(task_record)
                report["status"] = f"FAILED_AT_TASK_{slice_spec.index}"
                report["finished_at"] = datetime.now(UTC).isoformat()
                _write_report(report_path, report)

                print(
                    f"\n[CIRCUIT BREAKER] {task_id} stopped in state={state.execution.current_state.value} "
                    f"(version={state.identity.version})",
                    file=sys.stderr,
                )
                print("Last 5 PostgreSQL events:", json.dumps(last_events, indent=2), file=sys.stderr)
                print("QA findings:", json.dumps(task_record["qa_findings"], indent=2), file=sys.stderr)
                print(
                    "Review findings:",
                    json.dumps(task_record["review_findings"], indent=2),
                    file=sys.stderr,
                )
                return 1

            if args.auto_merge and state.implementation.branch_name:
                merge_sha = _merge_branch_into_main(
                    repo_dir, state.implementation.branch_name, task_id
                )
                topo_summary = topo_worker.sync_repository(
                    repo_dir,
                    org=ORG,
                    domain=DOMAIN,
                    team=TEAM,
                    repo_name=REPO_NAME,
                )
                task_record["merged_commit"] = merge_sha
                task_record["topology_sync"] = {
                    "nodes_upserted": topo_summary.nodes_upserted,
                    "edges_upserted": topo_summary.edges_upserted,
                    "components": topo_summary.components,
                    "interfaces_count": len(topo_summary.interfaces),
                    "tests_count": len(topo_summary.tests),
                }
                print(
                    f"[MERGE+SYNC] main={merge_sha[:10]} nodes={topo_summary.nodes_upserted} "
                    f"edges={topo_summary.edges_upserted}",
                    flush=True,
                )

            if slice_spec.index == 5:
                report["simulated_impact_task5"] = {
                    "pre_merge_impacts": pre_impact,
                }

            report["tasks"].append(task_record)

        report["neo4j_snapshot"] = _collect_neo4j_snapshot(driver)
        report["status"] = "COMPLETED"
        report["finished_at"] = datetime.now(UTC).isoformat()
        _write_report(report_path, report)
        print(f"\n[DONE] Consolidated report written to {report_path}", flush=True)
        return 0
    finally:
        driver.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Fail-fast 5-slice Control Plane pipeline runner for Samsung 65QN95B "
            "(Tizen 6.5) Split-Browser / WebRTC Thin-Client."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--repo-dir",
        type=Path,
        default=DEFAULT_REPO_DIR,
        help="Independent greenfield Git target directory.",
    )
    parser.add_argument(
        "--report-path",
        type=Path,
        default=DEFAULT_REPORT_PATH,
        help="Destination path for consolidated JSON pipeline report.",
    )
    parser.add_argument(
        "--only-task",
        type=int,
        choices=[1, 2, 3, 4, 5],
        default=None,
        help="Run only a single slice (1..5), useful for smoke testing Task 1.",
    )
    parser.add_argument(
        "--from-task",
        type=int,
        choices=[1, 2, 3, 4, 5],
        default=1,
        help="Start sequentially from slice N through 5 (ignored when --only-task is set).",
    )
    parser.add_argument(
        "--auto-merge",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Merge APPROVED agent/task-* branches into local main and re-sync Neo4j topology.",
    )
    parser.add_argument(
        "--skip-seed",
        action="store_true",
        help="Skip Neo4j Living Skill and architectural Rule seeding.",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=1500000,
        help="Per-task cumulative token budget passed to Supervisor.run_to_approval.",
    )
    parser.add_argument(
        "--llm-mode",
        choices=["gemini", "deterministic"],
        default="gemini",
        help="LLM execution mode (fails fast if 'gemini' without GEMINI_API_KEY).",
    )
    parser.add_argument(
        "--run-suffix",
        type=str,
        default="",
        help="Optional suffix appended to split-browser-t<N> task IDs for isolated re-runs.",
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    # Fail-fast preflight BEFORE touching PostgreSQL, Neo4j, MinIO, or filesystem
    if args.llm_mode == "gemini" and not os.getenv("GEMINI_API_KEY"):
        print(
            "ERROR: --llm-mode=gemini requires GEMINI_API_KEY to be set in the environment. "
            "Source .agent_workspace/live.env or export GEMINI_API_KEY before running.",
            file=sys.stderr,
        )
        sys.exit(1)

    exit_code = asyncio.run(run_pipeline(args))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
