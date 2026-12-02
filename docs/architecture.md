# Architecture Overview (`v1.2 Reconciled`)

## C4 Level 1 — System Context

```mermaid
flowchart TD
    User["Engineering Request"] --> CP["Software Engineering Control Plane (Google ADK + Supervisor)"]
    CP --> PG["PostgreSQL (TaskState, EventLog, Checkpoints, Outbox)"]
    CP --> Neo4j["Neo4j (Engineering Knowledge Graph, Full-Text & Vector Indexes)"]
    CP --> MinIO["MinIO Object Storage (Immutable Logs, Diffs, Reports)"]
    CP --> Repo["Target Git Repository (LocalBranchWorkspace: agent/task-<id>)"]
```

## C4 Level 2 — Control Plane & Persistence Boundaries

```mermaid
flowchart TD
    Sup["Supervisor (Single Writer)"] -->|"Atomic Tx + Outbox"| PG["PostgreSQL"]
    Sup -->|"Read/Simulate"| Ret["Retrieval API + Ephemeral Overlay"]
    Sup -->|"Role-Specific ContextPack"| Ctx["ContextComposer"]
    Sup -->|"Deterministic Routing"| Router["RuntimeRouter"]
    Router --> ADK["ADK Native Reference Runtime"]
    ADK --> Tools["ToolRegistry + PolicyEngine"]
    Tools --> WS["LocalBranchWorkspace"]
    Tools -->|"Put + SHA-256"| MinIO["MinIO"]
    PG -->|"Async Idempotent Pull"| Worker["KnowledgeIngestionWorker"]
    Worker -->|"MERGE + ProcessedOutboxEvent"| Neo4j["Neo4j Knowledge Graph"]
    Topo["TopologySyncWorker (Git + AST)"] -->|"MERGE Topology"| Neo4j
    Ret -->|"Parameterized Templates Only"| Neo4j
```

## C4 Level 3 — Workflow State Machine & Intra/Cross-Task Boundary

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

## Module Map

| Layer | Responsibility | Key Modules |
| :--- | :--- | :--- |
| Domain | Pure Pydantic v2 contracts, URNs, ontology, errors | `src/control_plane/domain/` |
| Persistence | Single-writer PG store, snapshots, & transactional outbox | `src/control_plane/persistence/` |
| Memory | Neo4j provider (`LocalDeterministicEmbedder` / `GeminiEmbeddingProvider`), Topology Sync, Binding Gate, Outbox Worker | `src/control_plane/memory/` |
| Retrieval | Closed Cypher templates (multi-tenant `org` + scope), Entity Resolution, Overlay Simulator, Reranker | `src/control_plane/retrieval/` |
| Context | Role-specific `ContextComposer`, compaction, `PortableCheckpoint` | `src/control_plane/context/` |
| Runtimes | `RuntimeRouter`, `EffectiveCapabilities`, `ADKNativeRuntime`, programmatic adapters (`antigravity`, `copilot`, `claude_code`, `codex`) | `src/control_plane/runtimes/` |
| Tools | `LocalBranchWorkspace`, fs/git/shell/deploy/verify providers, `ToolRegistry` (A8 offloading), `ToolPolicyEngine` | `src/control_plane/tools/` |
| Orchestration | State machine, budgets, `DelegationGuard` (`D06`), policy engine, `MessageBus` | `src/control_plane/orchestration/` |
| Agents | `Supervisor` (bounded loops, failover, warm/cold/cross-runtime resume, deploy/verify) + ADK `root_agent` | `src/control_plane/agents/`, `src/control_plane/agent.py` |
