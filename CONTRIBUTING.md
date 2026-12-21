# Contributing to ARA-SWE

Thank you for contributing to **ARA-SWE** (`ara-swe` / CLI `control-plane`), licensed under **`AGPL-3.0-only`** (see [LICENSE](LICENSE) and [NOTICE](NOTICE)).

## 1. Local Development Setup

```bash
git clone https://github.com/MuhendisBey/ara-swe.git
cd ara-swe
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
docker compose up -d --wait
```

All tests run deterministically offline without an API key (`CONTROL_PLANE_LLM_MODE=deterministic`, `EMBEDDING_MODE=deterministic`).

## 2. Verification Before Opening a PR

```bash
# Fast offline unit suite (safe: does not touch local databases)
.venv/bin/pytest tests/unit/ -v

# Static lint & import sorting
.venv/bin/ruff check src tests scripts

# Optional: tenant-isolated live Docker/Neo4j E2E suites
.venv/bin/pytest \
  tests/integration/test_v1_3_polyglot_expansion.py \
  tests/integration/test_graph_intelligence_e2e.py -v
```

> **Note:** Running the full `tests/integration/` suite invokes `clean_postgres` / `clean_neo4j` fixtures in `tests/integration/conftest.py`, which truncate existing local tables and graph nodes.

## 3. Non-Negotiable Architectural Invariants

Changes must preserve the core design contracts (`ADR-001`–`ADR-021`, see [docs/architectural_decisions.md](docs/architectural_decisions.md)):

- **Hard-Ceiling Policy Precedence (`ADR-015`):** `YAML > Neo4j`. Retrieved graph rules or lessons can never relax YAML-denied capabilities.
- **No Dual-Write (`ADR-011`):** Commit `TaskState` and `transactional_outbox` atomically in PostgreSQL; drain into Neo4j asynchronously and idempotently via `KnowledgeIngestionWorker`.
- **Single Writer (`ADR-002`):** Only `Supervisor` commits `TaskState` transitions.
- **No Arbitrary Shell or Cypher:** All tool/toolchain/deploy/SCIP invocations must use `shell=False` `argv` arrays validated inside `ExecutionWorkspace`. Graph reads must go through closed parameterized templates in `src/control_plane/retrieval/cypher_templates.py`.
- **Secret & IP Hygiene:** Never commit real secrets, tokens, realistic credential prefixes, private RFC 1918 LAN IPs (`192.168.x.x`, `10.x.x.x`, `172.16-31.x.x`), personal paths, or `audit_*.txt` files. Use explicit placeholders (`YOUR_API_KEY_HERE`) and RFC 5737 documentation IPs (`192.0.2.x`, `198.51.100.x`, `203.0.113.x`).

## 4. Contributor License Agreement (CLA)

All external contributions require signing our Individual Contributor License Agreement ([CLA.md](CLA.md)). On your first Pull Request, include the following comment:

> `I have read the CLA Document and I hereby sign the CLA`
