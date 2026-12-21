# Architectural Roadmap (`V1.3+` Next Horizon)

> **Baseline State:** Increments `I0`–`I8`, `V1.1` (`ADR-019`, `ADR-020`, `ADR-021`), `V1.2` (ADK in-turn `before_model_callback` compaction, wide-block `code_read`/`code_search`/`code_edit`/`read_artifact`, `retry_delta` tightening, `--resume-verification`, built-in config contract rules, `MarkdownSkillImporter`, and `deploy_and_verify` telemetry), and `V1.3` (**Objective 1 — Universal Polyglot Expansion** for `Rust`, `C`, `C++`, `Bash`, and `Perl`) are complete and verified.

This roadmap tracks the **4 architectural objectives** in priority order (Objective 1 complete; Objectives 2–4 active).

---

## Objective 1 — Universal Polyglot Expansion (`ADR-019` Next Horizon) — **Completed (`V1.3`)**
- **Status:** `[x] Complete (V1.3)`
- **Goal:** Extend static topology extraction and isolated build/test/lint execution beyond `Python` and `TypeScript/Tizen`.
- **Delivered Scope:**
  - Implemented `TreeSitterTopologyExtractor` (`extractor_id="treesitter_polyglot"`, `src/control_plane/memory/extractors/treesitter_extractor.py`) supporting `Rust` (including crate/module imports and inline `#[cfg(test)]` / `#[test]` targets), `C`, `C++` (paired header/source propagation and `#include` edges), `Bash` (`source`/`.` edges and `.bats`/test scripts), and `Perl` (`package`/`sub` interfaces, `use`/`require` edges, and `t/*.t` tests) alongside the Python AST and TypeScript/Tizen extractors.
  - Extended `TopologySyncWorker._extract_dependencies` (`src/control_plane/memory/topology_sync.py`) to index dependencies from `Cargo.toml`, `CMakeLists.txt` (`find_package`), `vcpkg.json`, and `cpanfile` in addition to `pyproject.toml` and `package.json`.
  - Added five `shell=False` `argv` `ToolchainAdapter` implementations (`RustToolchainAdapter`, `CToolchainAdapter`, `CppToolchainAdapter`, `BashToolchainAdapter`, `PerlToolchainAdapter`) plus shared Docker isolation (`src/control_plane/tools/toolchains/docker_runner.py`, `CONTROL_PLANE_DOCKER_TOOLCHAIN=true`) enforcing `workspace.resolve_path(target)` path-jail checks and non-root container UID/GID execution.
- **Verification Summary:**
  - Unit suites (`tests/unit/test_v1_3_treesitter_topology.py`, `tests/unit/test_v1_3_polyglot_toolchains.py`) and tenant-scoped live Docker/Neo4j/PostgreSQL/MinIO integration suite (`tests/integration/test_v1_3_polyglot_expansion.py`) verify cross-language `TopologySyncWorker` -> Neo4j ingestion, zero-mutation `EphemeralOverlaySimulator` (`SIMULATED_IMPACT`), and end-to-end greenfield `C++` (`gcc:14-bookworm`) and `Rust` (`rust:1-slim-bookworm`) `Supervisor.run_full_lifecycle` runs with zero host toolchain pollution and preserved live pilot data.

### Completed Graph Intelligence Enhancements (`IMP-GRA-02` & `IMP-GRA-03`)
- **Single-Call Compound Discovery (`IMP-GRA-02`, `CodeGraphToolProvider`):** Added closed parameterized Cypher templates (`DIRECTIONAL_DEPENDENTS`, `DIRECTIONAL_DEPENDENCIES`, `AFFECTED_TESTS`), enabled `CALLS` traversal in `ALLOWED_OVERLAY_EDGES`, exposed `graph_explore` and `graph_impact` (reusing `Capability.CODE_READ`, UTF-8 `<= 3500`-byte cap, live-disk snippets, typed `ADKNativeRuntime` `FunctionTool` bindings), and wired tenant-scoped registration into `Supervisor` and `EpicPlanner`.
- **Optional Compiler-Verified SCIP Layer (`IMP-GRA-03`, `ScipTopologyExtractor`):** Added zero-new-mandatory-dependency `.scip.json` / CLI / optional `scip_pb2` loader and factual `CALLS`/`DEPENDS_ON`/`TESTED_BY` extractor merged non-destructively in `TopologySyncWorker.sync_repository(..., scip_index_path=...)` (with edge-property enrichment in `_dedupe_edges`) and `control-plane topology sync --scip-index`. Verified by `tests/unit/test_code_graph_tool.py`, `tests/unit/test_scip_extractor.py`, and tenant-isolated `tests/integration/test_graph_intelligence_e2e.py`.

### Follow-Up Backlog — Objective 1.1: Java & JavaScript Expansion
- **JavaScript (`.js`, `.jsx`, `.mjs`, `.cjs`):** `TypeScriptTopologyExtractor` currently scans only `(".ts", ".tsx")`; extend extraction (via `TypeScriptTopologyExtractor` or `tree-sitter-javascript`) to index pure/hybrid JavaScript modules, CommonJS `require()` / `module.exports`, and JS test files (`TypeScriptToolchainAdapter` already executes Node/npm/Vitest/Jest/ESLint). Optionally upgrade `TypeScriptTopologyExtractor` from regex to `tree-sitter-typescript` for complex re-export edge cases.
- **Java (`.java`, `pom.xml`, `build.gradle` / `build.gradle.kts`):** Add `tree-sitter-java` support to `TreeSitterTopologyExtractor` (`package`/`import` edges, `public class`/`interface`/`record`/`enum` interfaces, JUnit `*Test.java` tests), extend `TopologySyncWorker._extract_dependencies` for Maven/Gradle manifests, and implement a `shell=False` Docker-isolated `JavaToolchainAdapter` (e.g., `maven:3.9-eclipse-temurin-21` / Gradle).
- **Already Covered (No Action Needed):** `Python` (`PythonTopologyExtractor` using stdlib `ast.parse` + `PythonToolchainAdapter`) and `TypeScript/Tizen` (`TypeScriptTopologyExtractor` + `TypeScriptToolchainAdapter`).

---

## Objective 2 — Live External MCP Server Integration (`ADR-020`)
- **Goal:** Move `McpToolProvider` from deterministic smoke-transport validation to live external Stdio / Streamable HTTP MCP server orchestration inside `ADKNativeRuntime` and `Supervisor`.
- **Scope:**
  - Connect real external MCP servers declared in `config/mcp_servers.yaml` (e.g., repository/issue trackers, documentation lookups, or custom domain tool servers) while keeping `ToolPolicyEngine` capability ceilings (`YAML > Neo4j`) and idempotency enforcement intact.
  - Ensure large external MCP tool payloads route cleanly through `ToolRegistry` MinIO offloading (`ArtifactRef` + `read_artifact` allowlist) and ADK in-turn compaction.
  - Cover failure modes: MCP server startup timeout, health-check degradation (`ProviderHealth`), and policy denial of mutating external MCP tools for read-only profiles (`Planner`, `QA`, `Reviewer`).
- **Exit Criteria:**
  - Live `McpToolProvider` round-trip verified in an integration test and a live Gemini 4 CLI slice with full `ToolResult` + MinIO provenance.

---

## Objective 3 — Live External Runtime & Cross-Runtime Failover Validation (`I6` / `ADR-005`–`ADR-007`)
- **Goal:** Prove seamless runtime portability and mid-task failover beyond `adk_native` using real programmatic external coding agents.
- **Scope:**
  - Execute real end-to-end tasks against one or more programmatic external runtime adapters (`codex`, `claude_code`, `copilot`, `antigravity`) via `RuntimeRouter`.
  - Exercise **Warm**, **Cold**, and **Cross-Runtime** resume (e.g., `external_runtime -> adk_native` or `adk_native -> external_runtime`) using PostgreSQL `PortableCheckpoint` and role-specific `ContextPack` without leaking raw runtime transcripts into Neo4j.
  - Capture comparable `usage_telemetry` (`tokens_used`, `tool_calls`, `duration_ms`, `model_used`) across runtimes in PostgreSQL (`ADR-008` passive telemetry).
- **Exit Criteria:**
  - Reproducible live failover test demonstrating `IMPLEMENTING -> QA_VALIDATING -> APPROVED` across two distinct runtimes with preserved Git branch state and clean `TaskState` versioning.

---

## Objective 4 — Public Release Readiness, Remote Hygiene & Pilot Graduation
- **Goal:** Prepare `control-plane` for public remote hosting (`origin`) and graduate active external pilots safely.
- **Scope:**
  - Run a pre-publication audit over `git ls-files`, `.gitignore`, `.dockerignore`, and full Git history to verify zero secrets, realistic token prefixes, RFC 1918 LAN IPs, or workstation paths.
  - Configure `origin` remote for `control-plane` (keeping private GitOps/secrets strictly isolated in `control-plane-ops` and `~/.control-plane/bindings/`), verify independent package/registry visibility (`Private` unless explicitly opened), and push `main` + `v0.1.0` / `v0.2.0` tags.
  - On explicit user approval for physical targets, graduate active pilot workflows (such as `control-plane deploy` to physical target hardware after `.wgt` packaging) and benchmark post-`fa2a92a` wide-block `code_read` (`150–300` lines/call) tool-call reductions on subsequent incremental slices.
- **Exit Criteria:**
  - Clean remote repository push with zero hygiene findings and documented benchmark telemetry in `docs/deployment.md` / `docs/specs/MASTER_SPEC_v1.2.md`.
