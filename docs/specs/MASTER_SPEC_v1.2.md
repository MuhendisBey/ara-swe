# Master Specification — Agent Runtime-Agnostic Software Engineering Control Plane (`v1.2 Reconciled`)

## 1. Mission & Role
The **Agent Runtime-Agnostic Software Engineering Control Plane** (`v1.2 Reconciled`) transforms a software change request into an evidence-backed, auditable engineering lifecycle:
`RECEIVED -> PLANNED -> IMPLEMENTING -> IMPLEMENTED -> QA_VALIDATING -> (QA_FAILED -> IMPLEMENTING) | REVIEWING -> (CHANGES_REQUESTED -> IMPLEMENTING) | APPROVED -> DEPLOYING -> DEPLOYED -> VERIFYING -> COMPLETED | ROLLBACK_REQUIRED | FAILED`

It is backed by a **Neo4j-first Engineering Knowledge Graph**, **PostgreSQL operational store**, and **Object Storage**, designed from day one to connect cleanly to a future **Federated AI Engineering Knowledge Fabric**.

---

## 2. Normative Scope, Precedence & Superseded Decisions
1. **Master Specification (`v1.2 Reconciled`)** — authoritative for `ADR-001`–`ADR-018` and `D01`–`D36`.
2. **Master Spec v1.0 Baseline + v1.1 Portable Memory & Context Architecture** — authoritative for control-plane contracts, roles, bounded delegation, programmatic runtimes, tool providers, and warm/cold/cross-runtime resume, **EXCEPT** where superseded below.
3. **Neo4j-First Experience, Memory and Knowledge Architecture V1.0** — authoritative for persistence boundaries, Knowledge Ontology V1, transactional outbox, hybrid GraphRAG retrieval, and security/governance.
4. **Federated AI Engineering Knowledge Fabric V1.0** — normative in V1.0 **ONLY** for team-node readiness contracts (global IDs, `L0`–`L4` scopes, shareability labels, ontology versioning, provenance, and authority-aware retrieval responses). **Do NOT build the central Knowledge Hub or Marketplace in V1.0.**
5. **Archived / Non-Normative Material:** Ignore historical Appendix A (v1.1) and Appendix B (v1.2), including outdated paths such as `src/delivery_agents/`.

**Explicitly Superseded:**
- `providers/local_sql.py` (from Master v1.1 Section 10) is **SUPERSEDED** by **ADR-011 / D28**. Neo4j is the authoritative V1.0 `MemoryProvider` and Knowledge Graph backend.
- The duplicate `ADR-004` label in the Neo4j-First specification is renumbered to **ADR-011**; **ADR-004** remains *"ADK Native is the mandatory Reference Runtime"*.

---

## 3. Unified ADR Register (`ADR-001`–`ADR-018`) & Decisions (`D01`–`D36`)

### Preserved Baseline Decisions (`D01`–`D27`)
- **ADR-001 (D01):** Google ADK is the control-plane framework.
- **ADR-002 (D02):** Supervisor is the logical single writer of `TaskState` and owns planning, routing, transitions, budgets, retries, cancellation, and termination.
- **ADR-003 (D03–D05):** Structured work orders, findings, responses, and artifact refs replace shared conversations. `TaskState`, `EventLog`, and `ArtifactManifest` are canonical task truth; conversation history is never durable memory. Developer writes production + test code; QA and Reviewer independently validate.
- **ADR-004 (D08):** `ADK Native` is the mandatory Reference Runtime, proving end-to-end operation with zero external coding agents or IDEs.
- **ADR-005 (D09–D10):** External coding runtimes (`Antigravity`, `GitHub Copilot`, `Claude Code`, `Codex`) are optional programmatic plugins via SDK/CLI/ACP. Never automate or depend on graphical IDE surfaces (installed VS Code Copilot without SDK/CLI is NOT a valid `CopilotRuntime`).
- **ADR-006 (D14):** V1 routing is strictly deterministic: discover healthy programmatic runtimes & tool providers -> compute effective capabilities -> filter mandatory profile capabilities -> apply profile-specific ordered candidates -> fallback to `ADK Native` -> return explicit `CAPABILITY_UNAVAILABLE` if mandatory capabilities remain missing (never silently weaken quality gates).
- **ADR-007 (D16, D23–D24):** Support three distinct resume modes: **Warm Resume** (same runtime, same session), **Cold Resume** (same runtime, new session from canonical checkpoint + `ContextPack`), and **Cross-Runtime Resume** (different runtime from canonical checkpoint + `ContextPack`, never transferring vendor conversation logs). Keep runtime compaction and Control Plane compaction strictly separate; role transitions always use Control Plane compaction.
- **ADR-008 (D15):** Runtime scoring is **strictly deferred beyond V1**. Retain telemetry fields and ADR only; zero scoring logic or fabricated score data in V1.
- **ADR-009 (D11–D13, D17–D18):** Programmatic runtime surfaces and a portable `ToolProvider` layer are mandatory. `EffectiveCapabilities = (RuntimeNative U InjectedToolProviders) - PolicyDenied`. Record capability provenance and enforce deterministic duplicate-tool precedence. MCP is strictly Agent-to-Tool (never Agent-to-Agent messaging and never owner of `TaskState`); `MessageBus` port allows future NATS/A2A while V1 uses in-process dispatch + durable event log (`D07`). Every tool output emits both structured `ToolResult` and raw artifact reference.
- **ADR-010 (D19–D22, D25–D27):** `RuntimeSessionMemory` is execution-local optimization only. All cross-task writes flow through `RuntimeMemoryExtractor -> MemoryCandidate[] -> evidence validation -> scope/code-state validity (repo/branch/commit/files/symbols) -> deduplication/conflict detection -> MemoryPolicy -> MemoryProvider`. Speculation or raw transcripts are never promoted to `ACTIVE` memory. Vendor memory APIs never leak into domain or orchestration layers.

### Reconciled & New V1.0 Decisions (`D28`–`D36`)
- **ADR-011 / D28–D29 (Neo4j-First Persistence Spine):**
  - **PostgreSQL:** Authoritative operational Control Plane store (`TaskState`, `EventLog`, checkpoints, leases, retries, usage telemetry, and transactional outbox).
  - **Neo4j:** Authoritative Engineering Knowledge Graph behind `MemoryProvider`, `Knowledge API`, and `Retrieval API` (entities, typed relationships, validated lessons, rules, procedures, evidence links, and V1 native full-text + vector indexes; **NO Qdrant or OpenSearch in V1**).
  - **Object Storage (MinIO in local Docker Compose):** Immutable large execution artifacts, raw tool logs, diffs, test reports, and evidence blobs referenced by URI + SHA-256 checksum.
  - **No Dual-Write:** Never write to PostgreSQL and Neo4j in the same request. Commit operational state + outbox event atomically in PostgreSQL; consume asynchronously via an idempotent `Knowledge Ingestion Worker` (`idempotency_key` + deterministic natural-key `MERGE`).
  - **No Direct Agent DB Access:** Agents never hold Neo4j credentials or execute arbitrary Cypher. All graph reads use parameterized query templates / DSL inside `Retrieval API` with server-side tenant/scope filtering.
- **ADR-012 / D30 (Federated Knowledge Fabric Readiness):**
  - Every Neo4j knowledge node uses a globally unique stable URN (`urn:kfabric:<org>:<domain>:<team>:<type>:<ulid>`); internal DB IDs are never exposed.
  - Use a 5-tier `ScopeLevel` enum (`L0_EXECUTION`, `L1_TEAM`, `L2_DOMAIN`, `L3_ORG`, `L4_EXTERNAL`); V1 writes default to `L0` or `L1`.
  - Every `Lesson`, `Procedure`, and `Rule` carries `shareability` (`LOCAL_ONLY | CANDIDATE_SHAREABLE | SANITIZED_READY`), `classification` (`RESTRICTED | INTERNAL | SHAREABLE`), mandatory `ontology_version`, and navigable provenance (`SUPPORTED_BY` -> `Evidence` URI/hash).
  - Retain conflicting entries explicitly via `CONTRADICTED_BY` / `SUPERSEDES` edges and typed conflict states (`consistent`, `context_dependent`, `contradictory`, `superseded`, `unresolved`).
  - `Retrieval API` responses include `authority_level`, `source_scope`, `publisher_id`, and `provenance_refs` so `ContextComposer` requires zero contract changes when federated retrieval is added later.
- **ADR-013 / D31 (Automated Topology Sync / Repo Indexer — Anti-FDE Invariant):**
  - Engineering topology nodes (`Repository`, `Component`, `Module`, `Interface`, `Dependency`, `Test`, `Pipeline`) and edges (`CONTAINS`, `DEPENDS_ON`, `EXPOSES`, `TESTED_BY`) MUST be populated automatically by a deterministic `Topology Sync` worker parsing Git commits, build manifests (`pyproject.toml`, `pom.xml`, `package.json`, etc.), and lightweight AST/static extractors.
  - Execution traces enrich only the experience layer (`Observation`, `Failure`, `Incident`, `Lesson`, `Evidence`). Never rely on manual human graph curation to keep topology current.
- **ADR-014 / D32 (Intra-Task vs. Cross-Task Consistency Boundary):**
  - **Intra-task truth** (current diffs, test results, review findings, active state across `Developer -> QA -> Reviewer`) is read synchronously from PostgreSQL `TaskState` + `ArtifactManifest`.
  - **Cross-task memory and topology** are read from Neo4j. Role handoffs never block waiting on the Neo4j outbox freshness window (`< 60s`). Current in-flight task mutations are projected onto Neo4j topology via `Ephemeral Graph Overlay` (`ADR-016`).
- **ADR-015 / D33 (Hard Ceiling Policy Precedence):**
  - GitOps-managed YAML policies (`config/tool_policies.yaml`, `config/runtime_policies.yaml`) are the immutable **Hard Ceiling**.
  - Neo4j `Policy`, `Rule`, and `Guardrail` nodes are strictly **additive engineering constraints**; they can never relax a YAML-denied capability or exceed task budgets.
  - Precedence: `Hard Platform Policy (YAML) > Owner-Approved Binding Policy (Neo4j) > Local Validated Rule/Lesson (Neo4j)`.
- **ADR-016 / D34 (Ephemeral Graph Overlay / "What-If" Simulation):**
  - `Retrieval API` accepts an optional `scenario_delta` derived from `TaskState.implementation` (`changed_files`, modified interfaces/symbols, candidate changes).
  - Without branching or mutating live Neo4j data, `Retrieval API` overlays this delta in memory during bounded traversal (`max_depth <= 3`, `max_nodes <= 50`, `max_paths <= 100`) to compute downstream impacted `Component`, `Interface`, `Test`, `Rule`, and `Incident` nodes, emitting them into `ContextPack` tagged as `SIMULATED_IMPACT`.
- **ADR-017 / D35 (Install-Time Interface Binding Contract):**
  - Every reusable `Procedure`, `Rule`, and future `KnowledgePackage` separates:
    1. `abstract_contract`: generalized `statement` + `required_bindings` (abstract slots such as `target_interface`, `verification_command`, `target_component`).
    2. `local_binding_manifest`: concrete mappings to local Neo4j node IDs and `ToolProvider` capabilities.
  - **Activation Gate:** A reusable rule/procedure cannot transition to `ACTIVE` or enter an agent's `ContextPack` until all `required_bindings` validate against existing Neo4j entities and healthy `ToolProvider` definitions.
- **ADR-018 / D36 (`ExecutionWorkspace` Port & V1 `LocalBranchWorkspace`):**
  - `filesystem`, `git`, `shell`, and `build_test` ToolProviders operate exclusively through an `ExecutionWorkspace` port (never raw hardcoded paths).
  - V1 implements `LocalBranchWorkspace`: creates/checks out an isolated task branch (`agent/task-<task_id>`), never writes directly to `main`/`master`, enforces single-writer serialization on repository mutations (while allowing parallel read-only discovery/QA), enforces a strict `workspace_root` path jail, and blocks forbidden shell/git commands via `tool_policies.yaml`.
- **ADR-019 (Polyglot `ToolchainAdapter` & `TopologyExtractor` Ports + Greenfield Bootstrap — V1.1):**
  - Build/test/lint execution inside `ShellBuildTestToolProvider` and language indexing inside `TopologySyncWorker` are decoupled behind pluggable `ToolchainAdapter` (`tools/toolchains/`) and `TopologyExtractor` (`memory/extractors/`) ports, shipping Python and TypeScript/Tizen Web adapters in V1.1 while preserving identical `ToolResult`, MinIO artifact, and Ontology V1 URN contracts.
  - `LocalBranchWorkspace` supports optional greenfield repository bootstrap (`bootstrap_if_empty=True` on `RepositoryRef`), safely initializing `git init -b <base_branch>` with an empty anchor commit (and refusing nested-repo umbrella directories per workspace rules) before isolating edits on `agent/task-<task_id>`.
- **ADR-020 (Universal MCP Bridge, Declarative Deploy Contract & Living Neo4j Skill/Procedure Lifecycle — V1.1):**
  - **Hands (`McpToolProvider`):** Generic Agent-to-Tool MCP bridge (`tools/providers/mcp_bridge.py`, `config/mcp_servers.yaml`) registering discovered MCP server tools through `ToolRegistry` so YAML Hard Ceiling, duplicate-tool precedence, `idempotency_key`, and `>4KB` MinIO SHA-256 offloading apply uniformly without custom per-integration Python classes.
  - **Niche CLI (`DeclarativeDeployProvider`):** Generic `Capability.DEPLOYMENT` provider (`tools/providers/declarative_deploy.py`) reading `<workspace>/deploy/targets.yaml`, strictly resolving `${VAR}` placeholders from validated `LocalBindingManifest` / parameter bindings, executing `shell=False` `argv` arrays through `LocalBranchWorkspace.validate_command`, and preserving `UNKNOWN -> verify_target_version` semantics (`S9`).
  - **Brain (`SkillRegistry`):** Reusable deployment/engineering skills (`config/skills/*.yaml`) are ingested into Neo4j (`memory/skill_registry.py`) as versioned `Procedure` nodes (`MemoryType.PROCEDURE`) via `MemoryManager` + `ADR-017` Install-Time Binding Gate (`BindingSlotKind.PARAMETER`, `TOOL_CAPABILITY`, `NEO4J_ENTITY`), attaching observed `Lesson`/`Incident` entries via `APPLIES_TO` edges and tracking automation progression (`automation_level`: `skill_procedure | deterministic_script | ci_enforced`) across `SUPERSEDES` edges.
- **ADR-021 (Autonomous Master-Prompt Planner, Epic Orchestrator, Generic Prompt Binding Extractor & CLI — V1.1–V1.2):**
  - **0-LLM Secret & LAN-IP Binding Extractor (`security/binding_extractor.py`):** Deterministically extracts private RFC 1918 IPv4 addresses, credentials, `KEY=VALUE` assignments, and labeled infrastructure parameters *before* raw prompts reach MinIO, Neo4j, Git, or any LLM, persisting a local `0o600` `LocalBindingManifest` at `~/.control-plane/bindings/<repo>.yaml` and scrubbing literal values into `${VAR}` placeholders while preserving RFC 5737 doc examples (`192.0.2.x`, `198.51.100.x`, `203.0.113.x`).
  - **Runtime-Agnostic Planner (`agents/planner.py`, `config/profiles/planner.yaml`):** `AgentProfileName.PLANNER` (`required_capabilities: [code_read]`, enforced read-only workspace access) routes through `RuntimeRouter` + `WorkerRuntime` to decompose greenfield prompts into topologically ordered vertical slices (target `<= 5` `estimated_files` each; single-slice for brownfield follow-ups) with extracted invariant `Rule`s and explicit negative/boundary `acceptance_criteria`, validated by 0-LLM `validate_epic_plan` (DAG cycle, dependency, criteria, file-budget, and parallel overlap checks).
  - **Epic Orchestrator, CLI, Tool Ergonomics & Progressive Contracts (`orchestration/epic_orchestrator.py`, `cli.py`, V1.2):** Seeds `ExtractedRule` + built-in `DeployTargetsFile`/`QualityGatesFile` contracts (`memory/builtin_contracts.py`) into Neo4j (`RepositoryValidity("*")`), exposes `control-plane run` (`--resume-verification` inheriting committed branch work directly into `QA_VALIDATING -> REVIEWING`), `control-plane deploy` (standalone `Supervisor.run_standalone_deploy` with full budget & `model_used` telemetry), and `control-plane skill import` (`memory/skill_importer.py` archiving full `SKILL.md` in MinIO with compact Neo4j `Procedure` summary). Tool ergonomics preserve `>4KB` offloading for unbounded tools (`A8`) while marking windowed `code_read(start_line, end_line)`, `code_search`, `code_edit`, and allowlisted `read_artifact` as self-bounded, backed by `before_model_callback` sliding-window `FunctionResponse` compaction and `retry_delta` context tightening.
- **Graph Intelligence Extensions (`IMP-GRA-02` & `IMP-GRA-03` — Optional `ADR-013`/`ADR-019` Enhancement):**
  - **`CodeGraphToolProvider` (`IMP-GRA-02`, `tools/providers/code_graph.py`):** Exposes two read-only compound tools (`graph_explore`, `graph_impact`) reusing `Capability.CODE_READ` (zero new enum values), backed by closed parameterized Cypher templates (`DIRECTIONAL_DEPENDENTS`, `DIRECTIONAL_DEPENDENCIES`, `AFFECTED_TESTS` in `retrieval/cypher_templates.py`), `CALLS` traversal in `ALLOWED_OVERLAY_EDGES` (`retrieval/overlay_simulator.py`), UTF-8 `<= 3500`-byte output budgeting, live-disk snippet reads strictly inside `ExecutionWorkspace`, and explicit typed `FunctionTool` bindings in `ADKNativeRuntime`.
  - **`ScipTopologyExtractor` (`IMP-GRA-03`, `memory/extractors/scip_extractor.py`):** Zero-new-mandatory-dependency optional layer loading `.scip.json`/`.json` directly (or binary `.scip` via `scip` CLI `shell=False` / optional `scip_pb2` hook), normalizing document paths against traversal, scoping `local *` symbols per file, emitting factual `CALLS`/`DEPENDS_ON`/`TESTED_BY` edges with `extractor="scip"` / `precision="compiler_verified"`, and merging non-destructively onto baseline AST/TS/Tree-sitter topology in `TopologySyncWorker.sync_repository(..., scip_index_path=...)` and `control-plane topology sync --scip-index`.

---

## 4. Core Operational Limits, Ontology & Retrieval Invariants
- **Bounded Delegation (`D06`):** `max_depth = 2`, `max_children_per_parent = 3`, `max_total_agents_per_task = 12`, `max_review_fix_iterations = 3`, `max_parallel_invocations = 4`, `max_tool_calls_per_child = 25`, `max_child_wall_time = 8 min`, child spawn budget `<= 35%` of task token budget. Reject duplicate active/completed specialist spawns. Stop new child spawns and trigger compaction at `80%` token budget. Max `2` concurrent high-reasoning invocations per task.
- **Ontology Discipline:** Enforce typed relationships (`CONTAINS`, `DEPENDS_ON`, `CALLS`, `EXPOSES`, `TESTED_BY`, `MODIFIES`, `CAUSED`, `RESOLVED_BY`, `DERIVED_FROM`, `SUPPORTED_BY`, `CONTRADICTED_BY`, `APPLIES_TO`, `REQUIRES`, `PROMOTED_TO`, `SUPERSEDES`, `ENFORCED_BY`). Generic `RELATED_TO` edges are forbidden.
- **Memory Lifecycle:** `Candidate -> Corroborated -> Validated -> Promoted` (plus `Rejected`, `Stale`, `Deprecated`). Unvalidated (`Candidate`/`Corroborated`) lessons MUST NEVER enter production coding-agent `ContextPack` (`deny_unvalidated_lessons: true`).
- **Hybrid GraphRAG:** Combine task normalization, entity resolution, hard server-side filtering (tenant/scope/status/validity), parallel candidate generation (Neo4j vector + full-text + bounded traversal), evidence-aware reranking, and token-budgeted `ContextPack` packaging with provenance. Store `embedding_model` and `embedding_version` explicitly on embedded nodes.
- **Caching & Idempotency:** Never cache deployment or production verification. Side-effect tools require `idempotency_key`. On ambiguous deployment status, mark `UNKNOWN` and verify target version before retry.

---

## 5. Explicitly Deferred Roadmap (DO NOT IMPLEMENT IN V1 — Zero-Cost Hooks Only)
1. **Runtime Scoring (`ADR-008`):** Keep telemetry fields and ADR only.
2. **Central Federated Knowledge Hub / Package Registry / Domain Curator:** Keep `ADR-012` metadata and clean outbox event envelopes only.
3. **Kinetic Ontology (Ontology-Bound Action Preconditions):** Keep optional `target_entity_ids: list[str] = []` on `ToolResult` and `Action` audit events only.
4. **Sticky Security Markings (CBAC Propagation Engine):** Keep optional `markings: list[str] = []` on Neo4j knowledge nodes and `ArtifactManifest` only.
5. **Apollo Recalls & Release Channels:** Reserve `release_channel` (`canary | fast | stable`) and `RECALLED` lifecycle enum values in contract definitions only.
6. **Eval-Gated Promotion (AIP Evals):** Persist structured `ExecutionTrace` summaries and maintain a golden retrieval test dataset; keep promotion gated by deterministic tests + human approval in V1.
7. **Advanced Execution Infrastructure (`GitWorktreeWorkspace`, Ephemeral Container/MicroVM Sandboxes, Distributed NATS/A2A Horizontal Workers):** Keep `ExecutionWorkspace` and `MessageBus` ports clean; implement only `LocalBranchWorkspace` and in-process dispatch in V1.
8. **Additional Polyglot Language Packs (`Rust`, `C`, `C++`, `Bash`, `Perl`) & Universal `TreeSitterTopologyExtractor` (`ADR-019`):** Beyond V1.1's `Python` and `TypeScript/Tizen` adapters, add dedicated `ToolchainAdapter` implementations (`Cargo`, `CMake/Make/Clang/GCC`, `ShellCheck/bats`, `perl -c/prove`) paired with a universal `TreeSitterTopologyExtractor` implementing the `TopologyExtractor` protocol for Neo4j AST topology extraction without altering domain or graph contracts.

---

## 6. Normative Spec Addendum (`v1.2 Reconciled`)

### A. Core Domain & Interface Contracts

#### 1. Workflow States
`RECEIVED -> PLANNED -> IMPLEMENTING -> IMPLEMENTED -> QA_VALIDATING -> (QA_FAILED -> IMPLEMENTING) | REVIEWING -> (CHANGES_REQUESTED -> IMPLEMENTING) | APPROVED -> DEPLOYING -> DEPLOYED -> VERIFYING -> COMPLETED | ROLLBACK_REQUIRED | FAILED`

#### 2. TaskState Schema
- `identity`: `task_id`, `correlation_id`, `version`
- `request`: `objective`, `acceptance_criteria`, `repository_ref`
- `plan`: `steps`, `dependencies`, `selected_profiles`, `risk`
- `execution`: `current_state`, `active_invocations`, `attempt_counters`
- `implementation`: `commits`, `changed_files`, `assumptions`, `developer_tests`
- `qa`: `checks`, `findings`, `verdict`
- `review`: `findings`, `decision`, `iteration`
- `deployment`: `artifact_version`, `environment`, `result`
- `verification`: `smoke_tests`, `telemetry_checks`, `verdict`
- `budgets`: `tokens`, `wall_time`, `child_count`, `tool_calls`
- `artifacts`: manifest references (URI + SHA-256 hash + summary; never embed large raw payloads)
- `audit`: `timestamps`, `events`
- `runtime_invocation`: `runtime_id`, `runtime_session_id` (opaque), `resume_mode (warm | cold | cross_runtime)`, `status (ACTIVE | PAUSED | INTERRUPTED | COMPLETED)`, `context_tokens_reported?`, `runtime_compactions?`, `last_checkpoint_event`, `portable_checkpoint_ref`

#### 3. AgentMessage Envelope
`message_id`, `task_id`, `correlation_id`, `causation_id`, `sender_profile`, `recipient_profile`, `message_type` (`WORK_ORDER`, `FIX_REQUEST`, `FIX_RESPONSE`, `QA_RESULT`, `REVIEW_FINDING`, `SPECIALIST_QUESTION`, `SPECIALIST_ANSWER`), `objective`, `context_refs`, `artifact_refs`, `requested_action`, `budget {max_tokens, max_seconds}`.

#### 4. Programmatic Runtime & Tool Contracts
- **WorkerRuntime:** `runtime_id() -> str`, `health() -> RuntimeHealth`, `capabilities() -> RuntimeCapabilities`, `invoke(profile, context_pack, budget) -> AgentResult`, `resume(checkpoint, context_pack) -> AgentResult`, `cancel(invocation_id) -> CancelResult`.
- **ToolProvider:** `provider_id() -> str`, `health() -> ProviderHealth`, `capabilities() -> set[Capability]`, `tool_definitions(profile) -> list[ToolDefinition]`, `execute(tool_name, typed_input, context) -> ToolResult`, `cancel(tool_call_id) -> CancelResult`.
- **ToolResult:** `tool`, `status`, `exit_code | http_status`, `duration_ms`, `summary`, `retryable`, `structured`, `artifact_refs`, `target_entity_ids: list[str] = []` (V2 Kinetic hook).
- **MemoryProvider:** `store(candidate_or_entry) -> MemoryWriteResult`, `search(query) -> list[MemoryHit]`, `invalidate(memory_id, reason)`, `supersede(old_id, new_entry)`, `compact(scope)`, `health() -> ProviderHealth`.
- **MemoryEntry:** `memory_id` (`urn:kfabric:<org>:<domain>:<team>:<type>:<ulid>`), `scope_type (L0_EXECUTION..L4_EXTERNAL)`, `scope_id`, `type`, `statement`, `summary`, `provenance {agent_profile, runtime_id, task_id}`, `evidence_refs`, `validity {repository, branch, commit, files, symbols, observed_at, valid_from, valid_until}`, `confidence`, `status (CANDIDATE | CORROBORATED | VALIDATED | PROMOTED | ACTIVE | STALE | SUPERSEDED | REJECTED | DEPRECATED | RECALLED)`, `shareability (LOCAL_ONLY | CANDIDATE_SHAREABLE | SANITIZED_READY)`, `classification (RESTRICTED | INTERNAL | SHAREABLE)`, `ontology_version`, `conflict_status (consistent | context_dependent | contradictory | superseded | unresolved)`, `supersedes`, `superseded_by`, `markings: list[str] = []` (V2 CBAC hook), `release_channel: str | None = None` (V2 Apollo hook).
- **MemoryCandidate:** `candidate_id`, `statement`, `type`, `proposed_scope`, `producer_profile`, `runtime_id`, `source_session_id`, `evidence_refs`, `repository_validity`, `confidence`, `proposed_expiration`, `conflicts_with[]`, `required_validation[]`.

#### 5. Profile Capabilities & Deterministic Ordered Candidates (V1)
- **Planner:** required `[code_read]` | ordered `[adk_native, claude_code, codex, antigravity]` | `context_token_budget: 48000` (read-only)
- **Developer:** required `[code_read, code_write, shell, git, build, unit_test]` | ordered `[antigravity, copilot, claude_code, codex, adk_native]` | `can_spawn: [repository_explorer, debugger, test_explorer, api_specialist]` | `context_token_budget: 60000`
- **QA:** required `[shell, build, unit_test, static_analysis]` | ordered `[adk_native, antigravity, copilot, claude_code]`
- **Reviewer:** required `[code_read, git_diff]` | ordered `[adk_native, claude_code, copilot, antigravity]`
- **Deployment:** required `[deployment, shell]` | ordered `[adk_native, configured_external]`
- **Production Verifier:** required `[http, browser, observability]` | ordered `[antigravity, adk_native]` (with injected Playwright/HTTP/Prometheus providers)

---

### B. Neo4j-First Ontology V1 & Hybrid Retrieval Defaults

#### 1. Node Labels
- **Engineering:** `Organization, Project, Repository, Component, Module, Package, Service, Interface, Dependency, Test, Pipeline, Environment`
- **Work:** `Task, Change, PullRequest, Commit, Execution, Action`
- **Experience:** `Observation, Failure, Incident, Lesson, Evidence`
- **Control:** `Procedure, Rule, Policy, Guardrail, AgentProfile, Tool`
- **Lifecycle:** `Validation, Promotion, Deprecation`

#### 2. Required V1 Constraints & Indexes
- Unique constraints on `id` for `Lesson`, `Component`, `Repository`, `Interface`, `Test`, `Procedure`, `Rule`, `Policy`, `Evidence`.
- Full-text index `knowledge_text` on `Lesson | Procedure | Rule | Incident` over `[statement, summary, name]`.
- Vector index `lesson_embedding` on `Lesson(embedding)` using `cosine` similarity (dimensions matched to configured embedding model; always store `embedding_model` and `embedding_version`).

#### 3. Bounded Graph Policy & Hybrid Scoring Defaults
- `max_depth: 3`, `max_nodes: 50`, `max_paths: 100`, `deny_unvalidated_lessons: true`.
- `allowed_nodes: [Component, Interface, Test, Lesson, Rule, Incident, Procedure]`
- `allowed_edges: [DEPENDS_ON, TESTED_BY, APPLIES_TO, CAUSED, REQUIRES, ENFORCED_BY]`
- `final_score = 0.25*semantic_relevance + 0.10*lexical_relevance + 0.20*scope_match + 0.15*evidence_strength + 0.10*confidence + 0.10*historical_utility + 0.05*recency + 0.05*graph_proximity - contradiction_penalty - staleness_penalty`

---

### C. Consolidated Acceptance Scenarios

#### Core Control Plane Scenarios (`S1–S15`)
| ID | Scenario | Expected Outcome |
| :--- | :--- | :--- |
| S1 | Simple change, tests pass, review approves | Workflow reaches `COMPLETED` |
| S2 | Developer tests fail | Remain in or re-enter `IMPLEMENTING` |
| S3 | QA detects regression | Typed `FIX_REQUEST` routed to Developer with evidence refs |
| S4 | Reviewer requests changes twice | Approve on fix or stop cleanly at `max_review_fix_iterations = 3` |
| S5 | Depth-3 child spawn requested | Rejected with policy audit event |
| S6 | Duplicate specialist request | Reuse active or completed specialist result; no duplicate spawn |
| S7 | Context exceeds token budget (or >= 80%) | Stop new spawns; compaction preserves essential refs & unresolved findings |
| S8 | Supervisor crash after QA | Resume from durable PostgreSQL checkpoint without redoing safe work |
| S9 | Ambiguous deployment result | Mark `UNKNOWN`; verify target version before any retry |
| S10 | Production smoke fails | Transition to `ROLLBACK_REQUIRED` / trigger configured rollback |
| S11 | VS Code Copilot installed only; no SDK/CLI | `CopilotRuntime` marked unavailable; router selects next candidate / ADK Native |
| S12 | Runtime lacks browser; Playwright provider healthy | Effective `browser` capability available with provenance |
| S13 | Provider unhealthy or policy-denied | Explicit missing capability (`CAPABILITY_UNAVAILABLE`) or alternate source |
| S14 | Graphical IDE closes mid-task | Programmatic runtime continues unaffected |
| S15 | External runtime fails mid-task | Persist partial artifacts, checkpoint, compact cross-runtime resume |

#### Runtime & Tool Composition Scenarios (`A1–A11`)
| ID | Scenario | Expected Outcome |
| :--- | :--- | :--- |
| A1 | ADK Native only (no external runtimes) | End-to-end `COMPLETED` |
| A2 | Antigravity unavailable | `ADK Native` selected deterministically |
| A3 | VS Code Copilot extension only; no SDK/CLI | `CopilotRuntime` unavailable |
| A4 | Runtime lacks browser; Playwright healthy | Effective browser capability resolved via Playwright |
| A5 | Browser provider unhealthy | Alternate runtime or explicit missing capability |
| A6 | Native and injected provider expose same canonical tool | Deterministic `ToolPolicy` precedence; no duplicate registration |
| A7 | YAML policy denies deploy | `deployment` removed from `EffectiveCapabilities` |
| A8 | Large MCP / tool output | Raw output persisted to Object Storage + compact structured `ToolResult` |
| A9 | IDE closes | Programmatic runtime continues |
| A10 | Runtime fails mid-task | Compact cross-runtime resume |
| A11 | Depth-3 child requested | Spawn rejected |

*(Assertions for A1–A11 must verify state version, event causation chain, capability provenance, selected runtime/tool provider, budget counters, artifact SHA-256 hashes, and absence of unrelated conversation history.)*

#### Portable Memory & Resume Scenarios (`M1–M12`)
| ID | Scenario | Expected Outcome |
| :--- | :--- | :--- |
| M1 | Same runtime session survives pause | Warm resume using opaque session ID; no full `ContextPack` replay |
| M2 | Session missing after pause | Cold resume from canonical PostgreSQL checkpoint + artifacts |
| M3 | Vendor runtime unavailable | Cross-runtime resume with identical `TaskState` truth |
| M4 | Runtime compacts its own session | Workflow continues; typed portable checkpoint remains intact |
| M5 | Developer completes 90K-token session | QA receives compact role-specific `ContextPack`, never raw transcript |
| M6 | Agent states unsupported suspicion | `MemoryCandidate` rejected or stays unpromoted (`deny_unvalidated_lessons`) |
| M7 | QA evidence confirms repository rule | Candidate promoted per `MemoryPolicy` with provenance |
| M8 | Current commit differs from memory commit | Entry flagged/retrieved as stale candidate |
| M9 | Optional vendor memory backend unavailable | Task continues cleanly from PostgreSQL + Neo4j + artifacts |
| M10 | Conflicting memory entries | Both retained with explicit conflict status (`CONTRADICTED_BY`) and evidence |
| M11 | All vendor-specific sessions deleted | Cold resume still succeeds (Anti-Lock-In Dependency Test) |
| M12 | Role boundary on same vendor runtime | Fresh role-specific `ContextPack`; no shared full conversation |

#### Reconciled v1.2 Scenarios (`V1–V6` — Neo4j, Overlay, Binding & Workspace)
| ID | Scenario | Expected Outcome |
| :--- | :--- | :--- |
| V1 | Outbox atomicity & idempotency | PostgreSQL commits state + outbox atomically; replaying same `idempotency_key` causes zero duplicate Neo4j nodes/edges |
| V2 | Automated Topology Sync | Synthetic repo commit updates `Component`/`Interface`/`Test` graph automatically with zero manual curation |
| V3 | Ephemeral Graph Overlay (What-If) | In-flight PR `changed_files` computes downstream `SIMULATED_IMPACT` in `Retrieval API` without mutating live Neo4j |
| V4 | Install-Time Binding Gate | Reusable `Rule`/`Procedure` with unresolved `required_bindings` is blocked from `ACTIVE` status and excluded from `ContextPack` |
| V5 | Hard Ceiling Precedence | Neo4j `Policy`/`Rule` attempting to allow a YAML-denied capability is rejected (`YAML > Neo4j`) |
| V6 | `LocalBranchWorkspace` safety | Task creates isolated `agent/task-<task_id>` branch, never mutates `main`, blocks path traversal outside `workspace_root` |

---

## 7. Canonical Repository Blueprint (`src/control_plane/`)
```text
src/control_plane/
├── cli.py                   # Unified `control-plane run`, `deploy`, `skill import` & `topology sync` CLI entrypoint (ADR-021)
├── domain/                  # TaskState, EpicPlan, AgentMessage, WorkOrders, Results, URNs, ScopeLevel, BindingManifest
├── agents/                  # supervisor, planner, developer, qa, reviewer, deployment, production_verifier
├── orchestration/           # state_machine, delegation, budgets, policy_engine, message_bus, epic_orchestrator
├── security/                # 0-LLM prompt binding extractor & RFC 1918 / secret scrubber (ADR-021)
├── persistence/             # postgres_state, outbox, migrations/
├── memory/
│   ├── contracts.py         # MemoryProvider port, MemoryEntry, MemoryCandidate, ValidationState
│   ├── manager.py           # search, write, invalidate, supersede, binding_gate
│   ├── policy.py            # promotion, scope, expiry, conflict, shareability rules
│   ├── extractor.py         # execution trace -> MemoryCandidate[]
│   ├── validity.py          # repo/branch/commit staleness detection
│   ├── ingestion_worker.py  # idempotent PostgreSQL outbox -> Neo4j writer
│   ├── topology_sync.py     # deterministic Git/manifest/extractor -> Neo4j topology indexer
│   ├── skill_registry.py    # Neo4j-backed Living Skill/Procedure lifecycle & Binding Gate (ADR-020)
│   ├── skill_importer.py    # Markdown SKILL.md -> MinIO progressive disclosure & Neo4j Procedure importer (V1.2)
│   ├── builtin_contracts.py # Canonical DeployTargetsFile & QualityGatesFile schema contracts (V1.2)
│   ├── extractors/          # TopologyExtractor port, Python, TypeScript/Tizen, Tree-sitter & optional SCIP extractors (ADR-019, IMP-GRA-03)
│   └── providers/
│       └── neo4j_graph.py   # authoritative V1 Neo4j graph + full-text + vector provider
├── retrieval/               # retrieval_api, entity_resolution, cypher_templates, overlay_simulator, reranker
├── context/                 # context_builder, compaction, portable_checkpoint
├── runtimes/                # contracts, router, capability_registry, session_metadata, adk_native, adapters/
├── tools/                   # contracts, registry, policy, workspace, toolchains/, providers/ (incl. code_graph, mcp_bridge, declarative_deploy)
├── artifacts/               # object_store (MinIO/S3), manifest, checksums
└── observability/           # structured events, metrics, audit log
```
