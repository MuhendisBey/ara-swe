# Knowledge Governance, Inspection, Versioning & Federation Guide

A core purpose of this Control Plane is to act as a **Federated AI Engineering Knowledge Fabric Team-Node (`ADR-010`–`ADR-017`)**. Instead of losing engineering discoveries inside ephemeral chat sessions, completed tasks produce **evidenced, tenant-scoped, portable knowledge graphs**.

---

## 1. Where Your Data Lives & How to Inspect It

### A. Neo4j Knowledge Graph (`http://127.0.0.1:7474` / `bolt://127.0.0.1:7687`)
Login with `neo4j` / `neo4j_local_dev` in Neo4j Browser (`http://127.0.0.1:7474`) or `cypher-shell`.

1. **Inspect validated/active lessons, rules, procedures, and their SHA-256 evidence:**
```cypher
MATCH (m)
WHERE m:Lesson OR m:Rule OR m:Procedure OR m:Incident OR m:Observation OR m:Failure
OPTIONAL MATCH (m)-[:SUPPORTED_BY]->(ev:Evidence)
OPTIONAL MATCH (m)-[:APPLIES_TO]->(target)
RETURN m.id AS urn,
       m.org AS org,
       m.scope_type AS scope,
       m.memory_type AS type,
       m.status AS status,
       m.shareability AS shareability,
       m.classification AS classification,
       m.conflict_status AS conflict_status,
       m.binding_valid AS binding_valid,
       m.task_id AS task_id,
       m.statement AS statement,
       collect(DISTINCT ev.uri) AS evidence_uris,
       collect(DISTINCT ev.sha256) AS evidence_sha256,
       collect(DISTINCT target.id) AS applies_to
ORDER BY m.observed_at DESC;
```

2. **Inspect automated repository topology (`TopologySyncWorker`):**
```cypher
MATCH (r:Repository)-[:CONTAINS*1..2]->(n)
OPTIONAL MATCH (n)-[rel:DEPENDS_ON|CALLS|TESTED_BY|EXPOSES]->(m)
RETURN r.name AS repo, labels(n) AS labels, n.id AS urn, n.name AS name, type(rel) AS edge, m.name AS target
LIMIT 100;
```

3. **Inspect knowledge versions (`SUPERSEDES`) and explicit conflicts (`CONTRADICTED_BY`):**
```cypher
MATCH (a)-[r:SUPERSEDES|CONTRADICTED_BY]->(b)
RETURN a.id AS from_urn, type(r) AS relation, r.reason AS reason, b.id AS to_urn, a.status AS from_status, b.status AS to_status;
```

4. **Inspect idempotent outbox ledger inside Neo4j (`ProcessedOutboxEvent`):**
```cypher
MATCH (p:ProcessedOutboxEvent)
RETURN p.id AS idempotency_key, p.topic AS topic, p.processed_at AS processed_at
ORDER BY p.processed_at DESC
LIMIT 50;
```

5. **Inspect compiler-verified SCIP edges (`ScipTopologyExtractor`, `IMP-GRA-03`):**
```cypher
MATCH (a)-[r:CALLS|DEPENDS_ON|TESTED_BY]->(b)
WHERE r.extractor = 'scip'
RETURN labels(a)[0] AS from_label, a.name AS from_name,
       type(r) AS rel, r.precision AS precision, r.relation_kind AS relation_kind,
       labels(b)[0] AS to_label, b.name AS to_name
LIMIT 100;
```

### B. PostgreSQL Operational Store (`127.0.0.1:5432`)
Connect via `docker exec -it cp_postgres psql -U control_plane -d control_plane`:

```sql
-- 1. Active & completed task lifecycle states
SELECT task_id, current_state, version, updated_at FROM tasks ORDER BY updated_at DESC;

-- 2. Audit log of state transitions and tool/actor events
SELECT task_id, state_version, event_type, actor, occurred_at FROM task_events ORDER BY occurred_at DESC LIMIT 50;

-- 3. Outbox delivery health (PENDING / PROCESSED / FAILED DLQ)
SELECT status, COUNT(*), MAX(attempts) AS max_attempts FROM transactional_outbox GROUP BY status;

-- 4. Portable cross-runtime checkpoints & passive usage telemetry (ADR-008: zero scoring)
SELECT task_id, state_version, workflow_state, created_at FROM portable_checkpoints ORDER BY created_at DESC LIMIT 20;
SELECT task_id, profile, runtime_id, tokens_used, tool_calls, duration_ms FROM usage_telemetry ORDER BY recorded_at DESC LIMIT 30;
```

### C. MinIO Evidence & Artifact Store (`http://127.0.0.1:9001`)
Open `http://127.0.0.1:9001` (`minioadmin` / `minioadmin_local_dev`) and browse bucket `control-plane-artifacts` (`tasks/<task_id>/...`) for raw diffs, build logs, test reports, and >4 KB offloaded tool outputs. Integrity can always be cryptographically re-verified against PostgreSQL `ArtifactManifest` / Neo4j `Evidence.sha256` using `MinioArtifactStore.get_artifact_bytes(ref)`.

---

## 2. Memory Governance & Promotion Gates (`ADR-010`, `ADR-012`, `ADR-015`, `ADR-017`)

Every node stored by `MemoryManager` (`src/control_plane/memory/manager.py`) and `MemoryPolicy` (`src/control_plane/memory/policy.py`) passes through explicit governance gates:

1. **Mandatory Evidence Gate (`EvidenceRef` + SHA-256):**
   - `MemoryCandidate`s without verifiable `evidence_refs` are automatically classified `MemoryStatus.REJECTED` (`written=False` for active recall). Speculation and raw transcripts never enter `ACTIVE` memory.
2. **Validation Lifecycle (`MemoryStatus`):**
   - `CANDIDATE` -> `CORROBORATED` (has artifact evidence, not yet QA-confirmed) -> `VALIDATED` (QA-confirmed) -> `PROMOTED` / `ACTIVE` -> (`STALE` | `SUPERSEDED` | `DEPRECATED` | `RECALLED`).
   - Retrieval defaults to `deny_unvalidated_lessons=True` (`VECTOR_LESSON_SEARCH` & `FULLTEXT_KNOWLEDGE_SEARCH` only return `VALIDATED`, `PROMOTED`, `ACTIVE`).
3. **5-Tier Federated Scope & Authority Mapping (`ScopeLevel`):**
   - `L0_EXECUTION` (`EXECUTION_LOCAL`) — task-local workspace observations
   - `L1_TEAM` (`TEAM_LOCAL`) — default team node scope for validated lessons
   - `L2_DOMAIN` (`DOMAIN_CURATED`) — domain-level patterns (`CANDIDATE_SHAREABLE` when QA-confirmed)
   - `L3_ORG` (`ORG_CANONICAL`) — organization-wide canonical standards
   - `L4_EXTERNAL` (`EXTERNAL_STANDARD`) — imported external specifications
4. **Shareability, Classification & Multi-Tenant Isolation:**
   - `shareability`: `LOCAL_ONLY` (default), `CANDIDATE_SHAREABLE` (for QA-confirmed `L1`/`L2`), `SANITIZED_READY` (approved for federated publishing).
   - `classification`: `RESTRICTED`, `INTERNAL`, `SHAREABLE`.
   - Every Cypher template filters strictly on `n.org = $org` and `n.scope_type IN $allowed_scopes`.
5. **Install-Time Interface Binding Gate (`ADR-017`):**
   - Reusable `Rule` and `Procedure` entries separate their portable `AbstractContract` (`statement`, `required_bindings` of kind `NEO4J_ENTITY` or `TOOL_CAPABILITY`) from a local environment's `LocalBindingManifest`.
   - `MemoryManager.validate_binding_manifest()` checks that every referenced Neo4j entity URN exists and every required tool capability is healthy locally. Unbound rules are saved with `binding_valid=False` (non-`ACTIVE`) and excluded from `ContextPack` retrieval.

---

## 3. Ontology, Validity, Versioning & Conflict Handling

- **Global Collision-Free URNs (`src/control_plane/domain/urns.py`):**
  - Every entity uses `urn:kfabric:<org>:<domain>:<team>:<type>:<26-char-ULID>` (`build_urn()` / deterministic SHA-256 -> Crockford Base32 `deterministic_ulid()`). Internal Neo4j integer IDs are never exposed.
- **Strictly Typed Ontology (`src/control_plane/domain/ontology.py`, `ONTOLOGY_VERSION_V1 = "1.0.0"`):**
  - 30+ node labels across Engineering, Work, Experience, Control, and Lifecycle layers; 16 typed relationships (`CONTAINS`, `DEPENDS_ON`, `CALLS`, `EXPOSES`, `TESTED_BY`, `MODIFIES`, `CAUSED`, `RESOLVED_BY`, `DERIVED_FROM`, `SUPPORTED_BY`, `CONTRADICTED_BY`, `APPLIES_TO`, `REQUIRES`, `PROMOTED_TO`, `SUPERSEDES`, `ENFORCED_BY`). Generic `RELATED_TO` is explicitly rejected.
- **Code-State Validity & Staleness (`src/control_plane/memory/validity.py`):**
  - Each `MemoryEntry` stores `RepositoryValidity` (`repository`, `branch`, `commit`, `files`, `symbols`, `valid_from`, `valid_until`).
  - During retrieval (`RetrievalAPI`), `evaluate_entry_validity()` compares cached memory against the current commit, modified files, and expiration timestamps. Stale memories are flagged `is_stale=True` (and can be persisted as `STALE` via `Neo4jMemoryProvider.invalidate()`).
- **Version Lineage & Conflict Preservation:**
  - Updating knowledge creates a new version via `Neo4jMemoryProvider.supersede(old_id, new_entry)`, marking `old` as `SUPERSEDED` and adding `(new)-[:SUPERSEDES]->(old)`.
  - Conflicting discoveries are **never silently overwritten**; `Neo4jMemoryProvider.record_conflict(a, b)` retains both nodes with `conflict_status="contradictory"` linked by `[:CONTRADICTED_BY]` edges so `ContextComposer` surfaces both viewpoints to humans/agents.

---

## 4. Portability: Exporting, Importing & Versioning Knowledge Snapshots

Because every `MemoryEntry` carries its own URN, `ontology_version`, `embedding_model`, `EvidenceRef` digests, and `AbstractContract`, you can export an entire organization's knowledge graph to a versioned JSON snapshot (for GitOps archiving, backup/restore verification, or cross-node migration) and import it idempotently onto another Neo4j team node:

```python
import json
from pathlib import Path
from control_plane.config import ControlPlaneSettings
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider, build_embedding_provider
from control_plane.memory.providers.schema import apply_neo4j_schema, create_neo4j_driver

settings = ControlPlaneSettings()
driver = create_neo4j_driver(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
apply_neo4j_schema(driver, vector_dimensions=settings.embedding_dimensions)
provider = Neo4jMemoryProvider(driver, embedder=build_embedding_provider(settings))

# Export all org knowledge entries + CONTRADICTED_BY conflict edges
snapshot = provider.export_knowledge_snapshot(org="default-org")
out_file = Path("knowledge_snapshot_default-org_v1.json")
out_file.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")

# Restore idempotently into another node (re-computes local embeddings if needed)
loaded = json.loads(out_file.read_text(encoding="utf-8"))
restored_count = provider.restore_knowledge_snapshot(loaded)
print(f"Restored {restored_count} knowledge entries.")
```

### Cross-Team Sharing Workflow (Preparing for a Future Knowledge Hub)
1. Validate locally on Team Node A until `status == VALIDATED | ACTIVE` with `EvidenceRef` SHA-256 links.
2. Promote shareability from `LOCAL_ONLY` -> `CANDIDATE_SHAREABLE` -> scrub org-internal literals/paths -> `SANITIZED_READY` (`classification: SHAREABLE`).
3. Ensure reusable rules express dependencies via `AbstractContract` (`required_bindings`).
4. Export snapshot (or publish to future hub in V2); Team Node B restores it, attaches its own `LocalBindingManifest`, and passes the `ADR-017` Binding Gate before activation.

### Full-Stack Backup Checklist
- **PostgreSQL:** `pg_dump` of `control_plane` database (preserves `tasks`, `task_events`, `portable_checkpoints`, `transactional_outbox`).
- **Neo4j:** `export_knowledge_snapshot(org=...)` JSON snapshot (portable across Neo4j versions/embedders) + `TopologySyncWorker` re-indexes any Git repo deterministically at any time.
- **MinIO:** `mc mirror` of bucket `control-plane-artifacts` so every `EvidenceRef.uri` remains resolvable and SHA-256 verifiable.
