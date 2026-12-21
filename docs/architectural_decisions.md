# Architectural Decision Records (`ADR-001`–`ADR-021`)

All records consolidate the `v1.2 Reconciled` specification (`D01`–`D36`) plus V1.1–V1.3 `ADR-019`, `ADR-020`, and `ADR-021`.

## ADR-001 (D01): Google ADK as Control-Plane Framework
- **Context:** The Control Plane needs deterministic multi-agent orchestration, typed tool interfaces, and session/runner abstractions.
- **Decision:** Use Google ADK (`google-adk`) with a standard `src/control_plane/` Python layout (`src/control_plane/agent.py` exporting `root_agent`), keeping domain contracts independent of ADK internals.
- **Consequences:** Enables `adk_native` execution and clean Python packaging without polluting the repository root.

## ADR-002 (D02): Supervisor Single-Writer of `TaskState`
- **Context:** Concurrent or direct mutations from worker roles cause split-brain state.
- **Decision:** `Supervisor` is the sole logical writer of `TaskState` (`writer_id == "supervisor"` enforced in `PostgresStateStore`) with optimistic concurrency (`version`).

## ADR-003 (D03–D05): Structured Envelopes Over Shared Conversations
- **Decision:** Roles exchange typed `AgentMessage` work orders, findings, and `ArtifactRef`s. Raw conversation logs are never durable memory. Developer writes production + test code; QA and Reviewer validate independently.

## ADR-004 (D08): `ADK Native` Mandatory Reference Runtime
- **Decision:** `ADKNativeRuntime` (`adk_native`) proves full lifecycle operation with zero external coding agents or IDEs.

## ADR-005 (D09–D10): Programmatic External Runtimes Only
- **Decision:** External coding runtimes (`antigravity`, `copilot`, `claude_code`, `codex`) integrate only via programmatic SDK/CLI/ACP interfaces. GUI IDE extensions without programmatic surfaces are marked unavailable.

## ADR-006 (D14): Deterministic V1 Routing
- **Decision:** Discover healthy programmatic runtimes and tool providers, compute `EffectiveCapabilities`, match profile requirements against `ordered_candidates`, fall back to `adk_native`, or raise `CapabilityUnavailableError`.

## ADR-007 (D16, D23–D24): Three Resume Modes & Compaction Separation
- **Decision:** Support Warm, Cold, and Cross-Runtime resume using PostgreSQL `PortableCheckpoint` and role-specific `ContextPack`. Runtime compaction and Control Plane compaction remain strictly separated.

## ADR-008 (D15): Runtime Scoring Deferred Beyond V1
- **Decision:** Persist passive usage telemetry (`usage_telemetry` + `RuntimeInvocationState` fields) with zero runtime scoring logic in V1.

## ADR-009 (D11–D13, D17–D18): Portable `ToolProvider` & `MessageBus` Ports
- **Decision:** `EffectiveCapabilities = (RuntimeNative U InjectedToolProviders) - PolicyDenied`. Enforce deterministic duplicate-tool precedence (`ToolPolicyEngine`) and dual outputs (compact `ToolResult` + MinIO `ArtifactRef`).

## ADR-010 (D19–D22, D25–D27): Evidence-Backed Memory Governance
- **Decision:** All cross-task memory flows through `RuntimeMemoryExtractor -> MemoryCandidate -> MemoryPolicy -> MemoryManager -> Neo4jMemoryProvider`. Unsupported claims are rejected or blocked (`deny_unvalidated_lessons: true`).

## ADR-011 (D28–D29): Neo4j-First Persistence Spine & No Dual-Write
- **Context:** Superseded `local_sql.py`; renumbered from duplicate `ADR-004` in Neo4j-First spec.
- **Decision:** PostgreSQL owns operational state + `transactional_outbox`; Neo4j owns the Engineering Knowledge Graph + native full-text/vector indexes (no Qdrant/OpenSearch in V1); MinIO owns immutable large artifacts. `KnowledgeIngestionWorker` consumes the outbox idempotently (`ProcessedOutboxEvent`). Agents never issue arbitrary Cypher.

## ADR-012 (D30): Federated Knowledge Fabric Readiness
- **Decision:** Enforce `urn:kfabric:<org>:<domain>:<team>:<type>:<ulid>` IDs, `ScopeLevel` (`L0`–`L4`), `shareability`, `classification`, `ontology_version`, `SUPPORTED_BY -> Evidence`, `CONTRADICTED_BY` / `SUPERSEDES` conflict edges, and authority-aware `MemoryHit` responses.

## ADR-013 (D31): Automated Topology Sync (Anti-FDE, Extended in V1.3 & `IMP-GRA-03`)
- **Decision:** `TopologySyncWorker` automatically populates `Repository`, `Commit`, `Component`, `Module`, `Interface`, `Dependency`, `Test`, and `Pipeline` nodes from Git, manifests (`pyproject.toml`, `package.json`, `Cargo.toml`, `CMakeLists.txt`, `vcpkg.json`, `cpanfile`), pluggable language extractors (`PythonTopologyExtractor`, `TypeScriptTopologyExtractor`, `TreeSitterTopologyExtractor` for Rust/C/C++/Bash/Perl), and optional compiler-verified `ScipTopologyExtractor` (`scip_index_path` / `--scip-index`, non-destructive merge preserving baseline AST modules and enriching colliding edges with SCIP `props`).

## ADR-014 (D32): Intra-Task vs. Cross-Task Consistency Boundary
- **Decision:** Intra-task truth (`Developer -> QA -> Reviewer`) is read synchronously from PostgreSQL `TaskState` + `ArtifactManifest`. Cross-task knowledge is read from Neo4j.

## ADR-015 (D33): Hard Ceiling Policy Precedence
- **Decision:** `Hard Platform Policy (YAML) > Owner-Approved Binding Policy (Neo4j) > Local Validated Rule/Lesson (Neo4j)`. Neo4j rules cannot relax YAML-denied capabilities.

## ADR-016 (D34): Ephemeral Graph Overlay ("What-If" Simulation)
- **Decision:** `RetrievalAPI` projects `ScenarioDelta` (`changed_files`, `modified_symbols`) in memory over a bounded Neo4j subgraph (`max_depth <= 3`, `max_nodes <= 50`, `max_paths <= 100`, including `CALLS` alongside `DEPENDS_ON` and `TESTED_BY`) without mutating live Neo4j, tagging downstream impacts as `SIMULATED_IMPACT`. Exposed directly to agents via `CodeGraphToolProvider.graph_impact` (`IMP-GRA-02`).

## ADR-017 (D35): Install-Time Interface Binding Contract
- **Decision:** Reusable `Rule` and `Procedure` nodes separate `abstract_contract` from `local_binding_manifest` and are blocked from `ACTIVE` status and `ContextPack` inclusion until all required slots validate against Neo4j and healthy `ToolProvider`s.

## ADR-018 (D36): `ExecutionWorkspace` Port & V1 `LocalBranchWorkspace`
- **Decision:** All filesystem, git, shell, and test providers execute exclusively through `ExecutionWorkspace`. V1 `LocalBranchWorkspace` isolates work onto `agent/task-<task_id>`, blocks mutations on `main`/`master`, enforces a strict `workspace_root` path jail, and serializes writes.

## ADR-019: Polyglot `ToolchainAdapter` & `TopologyExtractor` Ports + Greenfield Bootstrap (V1.1, Extended in V1.3)
- **Context:** Supporting multi-language repositories (Python, TypeScript/Tizen Web, compiled systems languages `Rust`/`C`/`C++`, and operational scripting languages `Bash`/`Perl`) and empty greenfield directories should not leak language assumptions into `Supervisor`, `ShellBuildTestToolProvider`, or `TopologySyncWorker`, nor pollute the Control Plane host with language compilers.
- **Decision (V1.1 Foundation):** Introduce `ToolchainAdapter` / `ToolchainRegistry` (`src/control_plane/tools/toolchains/`) and `TopologyExtractor` / `TopologyExtractorRegistry` (`src/control_plane/memory/extractors/`), shipping Python and TypeScript/Tizen Web adapters first, plus `bootstrap_if_empty` and `toolchain` options on `RepositoryRef` and `LocalBranchWorkspace` with umbrella-repo protection.
- **Decision (V1.3 Universal Polyglot Expansion):**
  - **Static Polyglot AST & Manifest Indexing:** Ship `TreeSitterTopologyExtractor` (`extractor_id="treesitter_polyglot"`) covering `rust`, `c`, `cpp`, `bash`, and `perl` (`Component`, `Module`, `Interface`, `Test`, intra-repo `DEPENDS_ON` / `TESTED_BY`, Rust inline `#[cfg(test)]`/`#[test]` targets, and paired C/C++ header/implementation propagation), and extend `TopologySyncWorker` dependency extraction to `Cargo.toml`, `CMakeLists.txt`, `vcpkg.json`, and `cpanfile`.
  - **Zero-Host-Pollution `shell=False` Systems Toolchains:** Ship `RustToolchainAdapter` (`rust:1-slim-bookworm` with `CARGO_HOME=/tmp/cargo` and offline zero-dependency `cargo fetch` skip), `CToolchainAdapter` and `CppToolchainAdapter` (`gcc:14-bookworm`, supporting `CMakeLists.txt`, `Makefile`, and zero-config direct `gcc`/`g++` builds into `.control-plane-build/`), `BashToolchainAdapter` (`debian:bookworm-slim`), and `PerlToolchainAdapter` (`perl:5.40-slim`). All adapters execute strictly via `workspace.run_argv` (`shell=False`), validate `workspace.resolve_path(target)` against path-jail escapes, and wrap commands in non-root `docker run --rm --init` containers via `docker_runner.py` when `CONTROL_PLANE_DOCKER_TOOLCHAIN=true`.

## ADR-020: Universal MCP Bridge, Declarative Deploy Contract & Living Neo4j Skill/Procedure Lifecycle (V1.1)
- **Context:** Supporting heterogeneous deployment targets (Samsung Tizen TV, Proxmox Docker LXC, Kubernetes, Raspberry Pi) by writing bespoke Python `ToolProvider` classes per target breaks runtime/domain decoupling and invites secret/IP leakage.
- **Decision:** Separate external integrations into three generic layers: `McpToolProvider` (`config/mcp_servers.yaml`) for Agent-to-Tool MCP integrations, `DeclarativeDeployProvider` (`<workspace>/deploy/targets.yaml`, strictly `shell=False` `argv` with validated `${VAR}` parameter bindings), and Neo4j-backed `SkillRegistry` (`config/skills/*.yaml`) storing versioned `Procedure` nodes gated by `ADR-017` `LocalBindingManifest` and enriched by `APPLIES_TO` field `Lesson`/`Incident` nodes.

## ADR-021: Autonomous Master-Prompt Planner, Binding Scrubber, Epic Orchestrator & Unified CLI (V1.1–V1.2)
- **Context:** Driving greenfield multi-slice repositories and standalone deployments via per-project Python scripts adds friction and invites accidental leakage of real LAN IPs or credentials into prompts, MinIO, Neo4j, or tracked Git files. Meanwhile, long ADK tool loops and schema blind spots inflate token spend.
- **Decision:**
  - **Scrubbing Before Storage/LLM (`security/binding_extractor.py`):** Extract RFC 1918 IPv4 addresses, tokens, and labeled/KV infra params into `~/.control-plane/bindings/<repo>.yaml` (`0o600`) deterministically (0-LLM), substituting `${VAR}` placeholders while preserving RFC 5737 doc ranges.
  - **Runtime-Agnostic Read-Only Planner (`agents/planner.py`):** Execute `AgentProfileName.PLANNER` through `RuntimeRouter`, enforcing read-only workspace access and deterministic DAG validation (`validate_epic_plan`).
  - **Orchestrator, CLI & V1.2 Efficiency (`orchestration/epic_orchestrator.py`, `cli.py`):** Expose `control-plane run` (`--plan-only`, `--plan-file`, `--resume-from`, `--resume-verification`, `--deploy-env`), `control-plane deploy`, `control-plane skill import` (`MarkdownSkillImporter` with MinIO progressive disclosure), and `control-plane topology sync --scip-index`. Pair with self-bounded `code_read(start_line, end_line)`, `code_search`, `code_edit`, allowlisted `read_artifact`, `before_model_callback` sliding-window `FunctionResponse` compaction, `retry_delta` context tightening, built-in `DeployTargetsFile`/`QualityGatesFile` contract injection, and deploy/verify budget + `model_used` telemetry consistency.

## Graph Intelligence Extensions (`IMP-GRA-02` & `IMP-GRA-03`)
- **`CodeGraphToolProvider` (`IMP-GRA-02`, `src/control_plane/tools/providers/code_graph.py`):** Exposes two read-only compound tools (`graph_explore`, `graph_impact`) reusing `Capability.CODE_READ` (zero new enum values), backed by three closed parameterized Cypher templates (`DIRECTIONAL_DEPENDENTS`, `DIRECTIONAL_DEPENDENCIES`, `AFFECTED_TESTS` in `retrieval/cypher_templates.py`), `CALLS` traversal in `ALLOWED_OVERLAY_EDGES` (`overlay_simulator.py`), strict tenant/repo isolation (`$org`, `$repository`, `$limit`), UTF-8 `<= 3500`-byte output budgeting, live-disk snippet reads strictly inside `ExecutionWorkspace`, fail-closed path-traversal checks, graceful Neo4j outage errors, and explicit typed `FunctionTool` bindings in `ADKNativeRuntime`.
- **`ScipTopologyExtractor` (`IMP-GRA-03`, `src/control_plane/memory/extractors/scip_extractor.py`):** Zero-new-mandatory-dependency optional layer (strictly opt-in; not added to `build_default_extractor_registry()`). Loads `.scip.json`/`.json` directly via `json.loads`, binary `.scip` via `scip` CLI (`shell=False`), or optional `scip_pb2` hook; normalizes document paths and rejects traversal/absolute paths; scopes `local *` symbols per file; tolerates missing `SymbolInformation` entries; emits factual `CALLS`/`DEPENDS_ON`/`TESTED_BY` edges with `extractor="scip"` and `precision="compiler_verified"`; and merges non-destructively in `TopologySyncWorker.sync_repository(..., scip_index_path=...)` (enriching colliding edge `props` via `_dedupe_edges`) and `control-plane topology sync --scip-index`.
