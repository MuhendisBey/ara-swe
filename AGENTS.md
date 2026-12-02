# control-plane — Engineering & Continuity Guide (`v0.1.0`)

**Status:** Increments `I0`–`I3` implemented and verified against live PostgreSQL, Neo4j, and MinIO (`22/22` tests passing).

## Non-Negotiable Guardrails
- **Secret Hygiene:** Zero real secrets, realistic token prefixes, RFC 1918 LAN IPs, or personal workstation paths in tracked files.
- **No Dual-Write (`ADR-011`):** Commit `TaskState` + `transactional_outbox` atomically in PostgreSQL; `KnowledgeIngestionWorker` writes idempotently to Neo4j.
- **Single Writer (`ADR-002`):** Only `Supervisor` (`writer_id="supervisor"`) commits `TaskState` transitions.
- **No Arbitrary Cypher (`ADR-011`):** All graph reads run through parameterized templates in `src/control_plane/retrieval/cypher_templates.py`.
- **Policy Precedence (`ADR-015`):** `Hard Platform Policy (YAML) > Owner-Approved Binding Policy (Neo4j) > Local Rule (Neo4j)`.
- **Branch & Path Safety (`ADR-018`):** `LocalBranchWorkspace` isolates mutations on `agent/task-<task_id>`, blocks writes to `main`/`master`, and enforces a `workspace_root` path jail.

## Verification Commands
```bash
docker compose up -d --wait
.venv/bin/pytest -v
.venv/bin/ruff check src tests
.venv/bin/python -c "from control_plane.agent import root_agent; print(root_agent.name)"
```

## Pending Backlog
- `I4`: Bounded review/fix loops (`max_review_fix_iterations=3`) and bounded child specialist delegation (`D06`).
- `I5`: Tool composition edge cases and mock Deployment + Production Verifier (`COMPLETED` / `ROLLBACK_REQUIRED` / `UNKNOWN`).
- `I6`: External runtime adapters + Warm/Cold/Cross-Runtime resume + Anti-Lock-In dependency test.
- `I7`: Consolidated acceptance suite (`S1–S15`, `A1–A11`, `M1–M12`, `V1–V6`).
- `I8`: Real local Git repository vertical slice.
