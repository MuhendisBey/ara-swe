# control-plane — Engineering & Continuity Guide (`v0.1.0`)

**Status:** Increments `I0`–`I8` implemented and verified against live PostgreSQL, Neo4j, and MinIO (`S1–S15`, `A1–A11`, `M1–M12`, `V1–V6`, plus real-repository `I8` vertical slice).

## Non-Negotiable Guardrails
- **Secret Hygiene:** Zero real secrets, realistic token prefixes, RFC 1918 LAN IPs, or personal workstation paths in tracked files.
- **No Dual-Write (`ADR-011`):** Commit `TaskState` + `transactional_outbox` atomically in PostgreSQL; `KnowledgeIngestionWorker` writes idempotently to Neo4j with retry (`max_attempts=3`) before dead-lettering.
- **Single Writer (`ADR-002`):** Only `Supervisor` (`writer_id="supervisor"`) commits `TaskState` transitions.
- **No Arbitrary Cypher (`ADR-011`):** All graph reads run through parameterized templates in `src/control_plane/retrieval/cypher_templates.py` enforcing `org`, `scope_type`, `status`, and `binding_valid`.
- **Policy Precedence (`ADR-015`):** `Hard Platform Policy (YAML) > Owner-Approved Binding Policy (Neo4j) > Local Rule (Neo4j)`.
- **Branch & Path Safety (`ADR-018`):** `LocalBranchWorkspace` branches explicitly from `base_branch` (`agent/task-<task_id>`), blocks writes to protected branches, enforces `workspace_root` path jail, and runs `pytest` via `shell=False` `run_argv`.
- **Per-Profile LLM & Embedding Config:** `config/profiles/*.yaml` specifies `llm_model` and `reasoning_tier` (`high` | `standard`); `EMBEDDING_MODE=gemini` enables `GeminiEmbeddingProvider` (`gemini-embedding-2`, Matryoshka `output_dimensionality=768`).

## Verification Commands
```bash
docker compose up -d --wait
.venv/bin/pytest -v
.venv/bin/ruff check src tests scripts
.venv/bin/python scripts/run_i8_vertical_slice.py
.venv/bin/python -c "from control_plane.agent import root_agent; print(root_agent.name)"
```

## Pending Backlog
- Optional live LLM validation (`CONTROL_PLANE_LLM_MODE=gemini` with `GEMINI_API_KEY`) on an isolated external target repository.
