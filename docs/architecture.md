# Architecture Overview (`v1.3` — Polyglot & Graph Intelligence)

## 1. Executive Big Picture & Dual Mission

The **Agent Runtime-Agnostic Software Engineering Control Plane** solves two structural problems at once:

1. **Vendor- & Runtime-Agnostic Software Delivery (`ADR-001`–`ADR-009`, `ADR-018`–`ADR-021`):**
   - Decouples canonical task state (`TaskState`), safety policies (`Hard Ceiling YAML > Neo4j`), git/path sandboxing (`LocalBranchWorkspace`), and portable execution checkpoints (`PortableCheckpoint`) from any single coding agent, IDE, or LLM vendor.
   - Enables deterministic routing across Google ADK Native (`adk_native`) and programmatic external runtimes (`antigravity`, `copilot`, `claude_code`, `codex`) with Warm, Cold, and Cross-Runtime resume and automatic mid-task failover.
2. **Federated Engineering Knowledge Fabric Team-Node (`ADR-010`–`ADR-017`, `IMP-GRA-02`, `IMP-GRA-03`):**
   - Treats every software delivery task as a **knowledge-producing event** rather than disposable chat history.
   - Automatically indexes polyglot repository topology (`TopologySyncWorker` via Git, manifests, Python AST, TypeScript/Tizen, `TreeSitterTopologyExtractor` for Rust/C/C++/Bash/Perl, and optional compiler-verified `ScipTopologyExtractor`) and converts QA-validated execution outcomes into **cryptographically evidenced (`SHA-256` `EvidenceRef`), ontology-typed (`Ontology V1` `1.0.0`), URN-addressed (`urn:kfabric:<org>:<domain>:<team>:<type>:<ulid>`)** knowledge nodes in Neo4j—ready for future federated team-to-hub sharing without rewriting V1 contracts.

---

## 2. C4 Level 1 — System Context

```mermaid
flowchart TD
    User["Engineering Request (TaskRequest)"] --> CP["Software Engineering Control Plane (Google ADK + Supervisor)"]
    CP --> PG["PostgreSQL 16 (TaskState, EventLog, Checkpoints, Outbox)"]
    CP --> Neo4j["Neo4j 5.26 (Engineering Knowledge Graph, Full-Text & Vector Indexes)"]
    CP --> MinIO["MinIO Object Storage (Immutable Logs, Diffs, Reports, SHA-256)"]
    CP --> Repo["Target Git Repository (LocalBranchWorkspace: agent/task-<id>)"]
```

## 3. C4 Level 2 — Control Plane & Persistence Boundaries

```mermaid
flowchart TD
    Sup["Supervisor (Single Writer)"] -->|"Atomic Tx + Outbox"| PG["PostgreSQL"]
    Sup -->|"Read / What-If Simulate"| Ret["Retrieval API + Ephemeral Overlay"]
    Ret -->|"Parameterized Templates Only"| Neo4j["Neo4j Knowledge Graph"]
    Sup -->|"Role-Specific ContextPack"| Ctx["ContextComposer"]
    Sup -->|"Deterministic Routing"| Router["RuntimeRouter"]
    Router --> ADK["ADK Native Reference Runtime"]
    Router --> Ext["Programmatic External Runtimes"]
    ADK --> Tools["ToolRegistry + ToolPolicyEngine"]
    Ext --> Tools
    Tools --> WS["LocalBranchWorkspace"]
    Tools -->|"graph_explore / graph_impact"| Ret
    Tools -->|"Offload >4KB + SHA-256"| MinIO["MinIO"]
    PG -->|"Async Idempotent Pull"| Worker["KnowledgeIngestionWorker"]
    Worker -->|"MERGE + ProcessedOutboxEvent"| Neo4j
    Topo["TopologySyncWorker (Polyglot AST/Tree-sitter + optional SCIP)"] -->|"MERGE Topology"| Neo4j
```

## 4. C4 Level 3 — Workflow State Machine & Consistency Boundary (`ADR-014`)

```mermaid
stateDiagram-v2
    [*] --> RECEIVED
    RECEIVED --> PLANNED
    PLANNED --> IMPLEMENTING
    IMPLEMENTING --> IMPLEMENTED
    IMPLEMENTED --> QA_VALIDATING
    QA_VALIDATING --> QA_FAILED
    QA_FAILED --> IMPLEMENTING
    QA_VALIDATING --> REVIEWING
    REVIEWING --> CHANGES_REQUESTED
    CHANGES_REQUESTED --> IMPLEMENTING
    REVIEWING --> APPROVED
    APPROVED --> DEPLOYING
    DEPLOYING --> DEPLOYED
    DEPLOYED --> VERIFYING
    VERIFYING --> COMPLETED
    DEPLOYED --> ROLLBACK_REQUIRED
    VERIFYING --> ROLLBACK_REQUIRED
```

### Intra-Task vs. Cross-Task Boundary (`ADR-011`, `ADR-014`, `ADR-016`)
- **Intra-Task Truth (Synchronous -> PostgreSQL + MinIO):** `Developer -> QA -> Reviewer -> Deployment -> ProductionVerifier` handoffs always read canonical `TaskState`, `ArtifactManifest`, `EventLog`, and `PortableCheckpoint` directly from PostgreSQL and MinIO. Role transitions never block waiting on the Neo4j outbox.
- **Cross-Task Memory & Topology (Asynchronous -> Neo4j):** `Supervisor` commits operational state + `transactional_outbox` atomically in PostgreSQL (no dual-write). `KnowledgeIngestionWorker` drains the outbox idempotently into Neo4j using `ProcessedOutboxEvent`.
- **In-Flight Graph Projection (`EphemeralOverlaySimulator`):** Before code is merged to `main`, `RetrievalAPI` (and agent-facing `CodeGraphToolProvider.graph_impact`) projects `ScenarioDelta` (`changed_files`, `modified_symbols`) in memory over a bounded Neo4j subgraph traversing `DEPENDS_ON`, `CALLS`, `TESTED_BY`, `APPLIES_TO`, `CONTAINS`, `EXPOSES`, `CAUSED`, `REQUIRES`, and `ENFORCED_BY` (`max_depth <= 3`, `max_nodes <= 50`, `max_paths <= 100`) and tags impacted hits as `SIMULATED_IMPACT` without mutating Neo4j.

---

## 5. End-to-End Lifecycle Data Flow

1. **Ingest & Topology Sync (`RECEIVED`):** `TopologySyncWorker` scans the target Git repo (`git` + manifests + `PythonTopologyExtractor`, `TypeScriptTopologyExtractor`, `TreeSitterTopologyExtractor`, and optional `ScipTopologyExtractor` when `--scip-index` / `scip_index_path` is provided) and upserts `Repository`, `Commit`, `Component`, `Module`, `Interface`, `Dependency`, `Test`, and `Pipeline` nodes into Neo4j without pruning baseline modules absent from a partial SCIP index.
2. **Retrieval & Context Composition (`PLANNED`):** `Supervisor` queries `RetrievalAPI` (hybrid Neo4j vector + full-text + topology resolution + optional `ScenarioDelta`), filters out unvalidated/unbound rules (`deny_unvalidated_lessons: true`, `binding_valid = true`), and builds a token-budgeted `ContextPack` via `ContextComposer`.
3. **Deterministic Runtime Routing (`IMPLEMENTING`):** `RuntimeRouter` inspects healthy programmatic runtimes, merges native + injected tool capabilities minus YAML/Neo4j denied capabilities (`EffectiveCapabilities`), matches mandatory profile requirements against `ordered_candidates`, and falls back to `adk_native` when external runtimes are unavailable or fail mid-task.
4. **Sandboxed Implementation, Graph Discovery & Large-Output Offloading (`IMPLEMENTED`):** Agents can call `CodeGraphToolProvider` (`graph_explore` / `graph_impact`, UTF-8 `<= 3500` bytes with live-disk snippets) before wide filesystem reads. All filesystem, git, shell, build, and test calls execute through `LocalBranchWorkspace` on isolated branch `agent/task-<task_id>` (protecting `main`/`master` and jailing paths to `workspace_root`). `ToolRegistry` stores outputs >4 KB in MinIO (`SHA-256` verified) while preserving small control metadata (`has_changes`, `passed`, `commit_sha`).
5. **Independent QA & Bounded Review Loops (`QA_VALIDATING` -> `REVIEWING` -> `APPROVED`):** QA and Reviewer execute independently (with fail-closed verdict parsing in live LLM mode) and loop back to `IMPLEMENTING` up to `max_review_fix_iterations=3`. Optional specialist delegation (`repository_explorer`, `debugger`, `test_explorer`, `api_specialist`) is guarded by `DelegationGuard` (`max_depth=2`, `max_children_per_parent=3`, `max_total_agents_per_task=12`).
6. **Uncached Deploy & Production Verification (`DEPLOYING` -> `VERIFYING` -> `COMPLETED | ROLLBACK_REQUIRED`):** Deployment resolves `UNKNOWN` outcomes via uncached `verify_target_version`; Production Verifier runs uncached HTTP, Playwright browser, and observability SLO checks and triggers `rollback_release` + `ROLLBACK_REQUIRED` on failure.
7. **Evidence-Backed Memory Ingestion (`COMPLETED`):** `RuntimeMemoryExtractor` extracts `MemoryCandidate`s linked to MinIO `ArtifactRef` (`SHA-256`). `MemoryPolicy` rejects claims lacking evidence and promotes QA-confirmed entries through `MemoryManager` (Install-Time Binding Gate) -> `transactional_outbox` -> `KnowledgeIngestionWorker` -> Neo4j.

---

## 6. Module Map (9 Architectural Layers)

| Layer | Responsibility | Key Modules |
| :--- | :--- | :--- |
| Domain | Pure Pydantic v2 contracts, URNs (`urn:kfabric:...`), Ontology V1 (`1.0.0`), errors | `src/control_plane/domain/` |
| Persistence | Single-writer PG store (`version` optimistic lock), checkpoints, telemetry, outbox | `src/control_plane/persistence/` |
| Security | 0-LLM RFC 1918 / secret prompt scrubber & local `0o600` `LocalBindingManifest` store | `src/control_plane/security/` |
| Memory | Neo4j provider, Topology Sync (`Python`/`TS`/`TreeSitter`/`ScipTopologyExtractor`), Binding Gate, `SkillRegistry`, `MarkdownSkillImporter`, built-in contracts | `src/control_plane/memory/`, `extractors/treesitter_extractor.py`, `extractors/scip_extractor.py` |
| Retrieval | Closed Cypher templates (multi-tenant `org` + scope, directional callers/deps/tests), Entity Resolution, Overlay Simulator (`CALLS`), Reranker | `src/control_plane/retrieval/` |
| Context | Role-specific `ContextComposer` (`retry_delta` + built-in contract hits), CP compaction, `PortableCheckpoint` | `src/control_plane/context/` |
| Runtimes | `RuntimeRouter`, `EffectiveCapabilities`, `ADKNativeRuntime` (`before_model_callback` compaction, typed `graph_explore`/`graph_impact`), programmatic adapters | `src/control_plane/runtimes/` |
| Tools | `LocalBranchWorkspace`, `CodeGraphToolProvider`, self-bounded FS + allowlisted `read_artifact` + polyglot Dockerized toolchains + `DeclarativeDeployProvider` + `McpToolProvider` | `src/control_plane/tools/`, `providers/code_graph.py` |
| Orchestration | State machine, `BudgetEnforcer`, `DelegationGuard`, `EpicOrchestrator`, `InProcessMessageBus` | `src/control_plane/orchestration/` |
| Agents & CLI | `Supervisor`, read-only `EpicPlanner`, `control-plane` CLI (`run`, `deploy`, `skill import`, `topology sync`), ADK `root_agent` | `src/control_plane/agents/`, `cli.py`, `agent.py` |

---

## 7. Agent Profiles & Bounded Delegation (`config/profiles/*.yaml`)

| Profile | Default `llm_model` | Reasoning Tier | Token Budget | `required_capabilities` | `ordered_candidates` | `can_spawn` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `supervisor` | `gemini-4-carbon` | `high` | *(orchestrator)* | — | — | Dispatches all lifecycle roles |
| `planner` | `gemini-4-carbon` | `high` | `48000` | `code_read` | `adk_native`, `claude_code`, `codex`, `antigravity` | `[]` |
| `developer` | `gemini-4-hydrogen` | `high` | `60000` | `code_read`, `code_write`, `shell`, `git`, `build`, `unit_test` | `antigravity`, `copilot`, `claude_code`, `codex`, `adk_native` | `repository_explorer`, `debugger`, `test_explorer`, `api_specialist` |
| `qa` | `gemini-3.8-flash` | `standard` | `32000` | `shell`, `build`, `unit_test`, `static_analysis` | `adk_native`, `antigravity`, `copilot`, `claude_code` | `[]` |
| `reviewer` | `gemini-4-carbon` | `high` | `32000` | `code_read`, `git_diff` | `adk_native`, `claude_code`, `copilot`, `antigravity` | `[]` |
| `deployment` | `gemini-3.8-flash` | `standard` | `24000` | `deployment`, `shell` | `adk_native`, `configured_external` | `[]` |
| `production_verifier` | `gemini-3.8-flash` | `standard` | `24000` | `http`, `browser`, `observability` | `antigravity`, `adk_native` | `[]` |
| `repository_explorer` | `gemini-3.5-flash-lite` | `standard` | `16000` | `code_read` | `adk_native`, `antigravity`, `claude_code` | `[]` |
| `debugger` | `gemini-4-hydrogen` | `high` | `20000` | `code_read`, `shell`, `unit_test` | `adk_native`, `antigravity`, `claude_code` | `[]` |
| `test_explorer` | `gemini-3.5-flash-lite` | `standard` | `16000` | `code_read`, `unit_test` | `adk_native`, `antigravity` | `[]` |
| `api_specialist` | `gemini-3.5-flash-lite` | `standard` | `16000` | `code_read` | `adk_native`, `antigravity` | `[]` |

---

## 8. Runtimes & Built-In Tool Providers

- **Runtimes (`src/control_plane/runtimes/`):**
  - `adk_native` (`ADKNativeRuntime`): Reference runtime powered by Google ADK (`LlmAgent` + `Runner` + shared `InMemorySessionService`), supporting deterministic scriptable mode and live Gemini API execution.
  - Programmatic external adapters (`src/control_plane/runtimes/adapters/`): `AntigravityRuntime` (`antigravity`), `CopilotRuntime` (`copilot`), `ClaudeCodeRuntime` (`claude_code`), `CodexRuntime` (`codex`). External adapters only report healthy when their programmatic SDK/CLI surface is installed/enabled—never via GUI IDE surface scraping (`ADR-005`).
- **Tool Providers (`src/control_plane/tools/providers/`):**
  - Core injected by `Supervisor`: `FilesystemToolProvider` (`code_read` with line windowing, `code_search`, `code_write`, `code_edit`, `list_files`), `CodeGraphToolProvider` (`graph_explore`, `graph_impact` — also injected into `EpicPlanner` when `RetrievalAPI` is configured), `ArtifactReadToolProvider` (ContextPack-allowlisted `read_artifact`), `GitToolProvider` (`git_status`, `git_diff`, `git_commit`), `ShellBuildTestToolProvider` (`run_shell` with `stdin=DEVNULL`, `install_dependencies`, `run_build`, `run_unit_tests`, `run_static_analysis` via Python, TypeScript/Tizen, Rust, C, C++, Bash, and Perl `ToolchainAdapter`s).
  - Pluggable release & verification providers (`extra_tool_providers`): `DeclarativeDeployProvider` (`deploy/targets.yaml`), `ReleaseDeploymentToolProvider`, `PlaywrightBrowserToolProvider` (`browser_check`), `HttpSmokeToolProvider` (`http_healthcheck`), `ObservabilityToolProvider` (`query_metrics`), and `McpToolProvider`.
