# Architectural Roadmap (`V1.2+` Next Horizon)

> **Baseline State:** Increments `I0`–`I8`, `V1.1` (`ADR-019`, `ADR-020`, `ADR-021`), and `V1.2` (ADK in-turn `before_model_callback` compaction, wide-block `code_read`/`code_search`/`code_edit`/`read_artifact`, `retry_delta` tightening, `--resume-verification`, built-in config contract rules, `MarkdownSkillImporter`, and `deploy_and_verify` telemetry) are complete and verified.

This roadmap tracks the **next 4 architectural objectives** in priority order.

---

## Objective 1 — Universal Polyglot Expansion (`ADR-019` Next Horizon)
- **Goal:** Extend static topology extraction and isolated build/test/lint execution beyond `Python` and `TypeScript/Tizen`.
- **Scope:**
  - Implement a universal `TreeSitterTopologyExtractor` supporting `Rust`, `C`, `C++`, `Bash`, and `Perl` alongside the existing Python AST and TypeScript extractors.
  - Add corresponding `ToolchainAdapter` implementations in `src/control_plane/tools/toolchain/` with optional Docker container isolation (`CONTROL_PLANE_DOCKER_TOOLCHAIN=true`) and `shell=False` `argv` execution.
  - Validate cross-language `TopologySyncWorker` -> Neo4j graph ingestion and `EphemeralOverlaySimulator` (`SIMULATED_IMPACT`) behavior on polyglot repositories.
- **Exit Criteria:**
  - Unit and integration tests cover `TreeSitterTopologyExtractor` and at least one new compiled/systems toolchain (`Rust` or `C/C++`) end-to-end without host toolchain pollution.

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
