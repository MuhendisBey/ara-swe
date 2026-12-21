# Daily Usage, Deployment & Operations Guide

> **Secret Hygiene Notice:** All remote examples use RFC 5737 documentation IPs (`192.0.2.10`) and explicit placeholders (`YOUR_*_HERE`). Never commit `.env`, `deploy.local.env`, real LAN IPs, or private keys into `control-plane/`.

---

## 1. Local Backing Infrastructure (`docker-compose.yml`)

The Control Plane relies on three stateful backing services defined in `control-plane/docker-compose.yml`, all bound to `127.0.0.1` for local development:

```bash
cd control-plane
docker compose up -d --wait
```

| Service | Container Name | Endpoints / Ports | Purpose |
| :--- | :--- | :--- | :--- |
| PostgreSQL 16 | `cp_postgres` | `127.0.0.1:5432` (`control_plane` / `control_plane_local_dev`) | Operational truth (`tasks`, `task_events`, `portable_checkpoints`, `usage_telemetry`, `transactional_outbox`) |
| Neo4j 5.26 Community | `cp_neo4j` | `http://127.0.0.1:7474` (Browser), `bolt://127.0.0.1:7687` (`neo4j` / `neo4j_local_dev`) | Engineering Knowledge Graph + native full-text (`knowledge_text`) & vector (`lesson_embedding`) indexes |
| MinIO (`chainguard/minio`) | `cp_minio` | `127.0.0.1:9000` (S3 API), `http://127.0.0.1:9001` (Console, `minioadmin` / `minioadmin_local_dev`) | Immutable artifact store (raw diffs, >4 KB offloaded tool logs, verification evidence, SHA-256 verified) |

---

## 2. Execution Topology: Host Python Runner vs. Docker Image

- **Local Development Topology:** PostgreSQL, Neo4j, and MinIO run inside Docker Compose, while the Control Plane (`Supervisor` + `LocalBranchWorkspace`) runs from `control-plane/.venv` on the host so it can execute `git`, AST indexing, and `pytest` directly inside target repositories on disk.
- **Container Image (`Dockerfile`):** `control-plane/Dockerfile` packages `src/` and `config/` onto `python:3.12-slim` under non-root `appuser` (verified by importing `control_plane.agent.root_agent`). Remote GitOps deployments mount target repositories / outputs and override `runtime_config.yaml` and `.env` without modifying the image.

### One-Time Python Environment Setup

```bash
cd control-plane
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

---

## 3. Daily Usage Modes

### Mode A — Offline Deterministic Mode (Default, Zero API Keys)
By default (`CONTROL_PLANE_LLM_MODE=deterministic`, `EMBEDDING_MODE=deterministic`), `ADKNativeRuntime` uses `DeterministicADKLlm` and `Neo4jMemoryProvider` uses `LocalDeterministicEmbedder` (`64` dimensions). This tests the entire PostgreSQL + Neo4j + MinIO + Git + ADK spine without external network calls or token spend:

```bash
# Unit suite (safe: preserves live cp_postgres/cp_neo4j data)
control-plane/.venv/bin/pytest control-plane/tests/unit/ -v

# Tenant-isolated live Docker/Neo4j E2E suites (safe: preserves non-test data)
control-plane/.venv/bin/pytest \
  control-plane/tests/integration/test_v1_3_polyglot_expansion.py \
  control-plane/tests/integration/test_graph_intelligence_e2e.py -v

# Full integration suite (WARNING: conftest fixtures truncate cp_postgres/cp_neo4j)
control-plane/.venv/bin/pytest control-plane/tests/ -v

# End-to-end real Git clone vertical slice (I8)
control-plane/.venv/bin/python control-plane/scripts/run_i8_vertical_slice.py \
  --llm-mode deterministic \
  --clone-dir .agent_workspace/i8_target_repo/control-plane
```

### Mode B — Live Gemini Mode (`CONTROL_PLANE_LLM_MODE=gemini`)
To run agents against real Gemini models (using per-profile `llm_model` values from `config/profiles/*.yaml`, or overriding globally with `CONTROL_PLANE_LLM_MODEL`), export `GEMINI_API_KEY` in your shell and set `CONTROL_PLANE_LLM_MODE=gemini`:

```bash
export GEMINI_API_KEY="YOUR_API_KEY_HERE"
export CONTROL_PLANE_LLM_MODE="gemini"
export CONTROL_PLANE_DOCKER_TOOLCHAIN="true"
# Optional global override for all profiles:
# export CONTROL_PLANE_LLM_MODEL="gemini-3.8-flash"

control-plane/.venv/bin/python control-plane/scripts/run_i8_vertical_slice.py \
  --llm-mode gemini \
  --source-repo /path/to/local/git/repo \
  --clone-dir .agent_workspace/live_target_repo
```

Programmatic Python invocation for daily workflows against any local Git repository:

```python
import asyncio
from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import ControlPlaneSettings
from control_plane.domain import RepositoryRef, TaskRequest
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider, build_embedding_provider
from control_plane.memory.providers.schema import apply_neo4j_schema, create_neo4j_driver
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI
from control_plane.tools.providers.deployment_tools import ReleaseDeploymentToolProvider
from control_plane.tools.providers.verification_tools import (
    HttpSmokeToolProvider,
    ObservabilityToolProvider,
    PlaywrightBrowserToolProvider,
)

async def run_change() -> None:
    settings = ControlPlaneSettings()
    pg = PostgresStateStore(settings.postgres_dsn)
    pg.apply_migrations()

    driver = create_neo4j_driver(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    apply_neo4j_schema(driver, vector_dimensions=settings.embedding_dimensions)

    minio = MinioArtifactStore(
        endpoint=settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        bucket=settings.minio_bucket,
        secure=settings.minio_secure,
    )
    minio.ensure_bucket()

    neo4j_provider = Neo4jMemoryProvider(driver, embedder=build_embedding_provider(settings))
    supervisor = Supervisor(
        pg_store=pg,
        neo4j_provider=neo4j_provider,
        retrieval_api=RetrievalAPI(driver, neo4j_provider),
        artifact_store=minio,
        extra_tool_providers=[
            ReleaseDeploymentToolProvider(initial_version="0.1.0"),
            HttpSmokeToolProvider(),
            PlaywrightBrowserToolProvider(),
            ObservabilityToolProvider(),
        ],
    )

    request = TaskRequest(
        objective="Implement feature X with unit tests",
        acceptance_criteria=["Unit tests pass", "main branch untouched"],
        repository_ref=RepositoryRef(
            org="default-org",
            domain="software-engineering",
            team="core-platform",
            repo_name="my-service",
            repo_path="/path/to/local/my-service",
            base_branch="main",
            commit_sha="HEAD",
        ),
        metadata={"test_target": "tests"},  # Scope pytest target when needed (e.g. "tests/unit")
    )

    # Phase 1: RECEIVED -> ... -> APPROVED (or FAILED)
    approved_state = await supervisor.run_to_approval(request)
    # Phase 2: APPROVED -> DEPLOYING -> DEPLOYED -> VERIFYING -> COMPLETED | ROLLBACK_REQUIRED
    if approved_state.execution.current_state.value == "APPROVED":
        final_state = await supervisor.deploy_and_verify(
            approved_state,
            artifact_version="0.1.1-rc1",
            environment="staging",
        )
        print(final_state.execution.current_state, final_state.implementation.branch_name)

asyncio.run(run_change())
```

> **Note on `metadata={"test_target": "..."}`:** When running the Control Plane against a clone of `control-plane` itself, pass `metadata={"test_target": "tests/unit"}` so child `pytest` runs do not execute `tests/integration/conftest.py` (which truncates the live `cp_postgres` / `cp_neo4j` databases mid-task).

### Mode C — Switching Embeddings to `gemini-embedding-2` (`EMBEDDING_MODE=gemini`)
When `EMBEDDING_MODE=gemini`, `build_embedding_provider()` uses `GeminiEmbeddingProvider` (`model_name="gemini-embedding-2"`, Matryoshka `output_dimensionality=768`), whereas deterministic mode defaults to `64` dimensions.

If your local `cp_neo4j` volume was previously initialized with `64`-dimension vectors, Neo4j's `CREATE VECTOR INDEX ... IF NOT EXISTS` will not resize an existing index. Drop and recreate `lesson_embedding` before running with `EMBEDDING_MODE=gemini`:

```cypher
DROP INDEX lesson_embedding IF EXISTS;
```

Then run `apply_neo4j_schema(driver, vector_dimensions=768)` (done automatically on startup when `EMBEDDING_MODE=gemini`).

### Mode D — Google ADK Entrypoint (`root_agent`)
`control-plane/src/control_plane/agent.py` exports `root_agent` (`create_root_agent()`) for standard Google ADK discovery and packaging smoke checks:

```bash
control-plane/.venv/bin/python -c "from control_plane.agent import root_agent; print(root_agent.name)"
```

### Mode E — Unified CLI (`control-plane run`, `deploy`, and `skill import`) (`ADR-021` / `V1.2`)
Run autonomous master-prompt epics, standalone declarative deployments, or `SKILL.md` imports without writing custom runner scripts:

```bash
# 1. Scrub RFC 1918 LAN IPs/secrets into ~/.control-plane/bindings/<repo>.yaml (0600) & plan only
PYTHONPATH=src .venv/bin/python -m control_plane.cli run \
  --repo-dir /path/to/target-repo \
  --prompt-file master_prompt.md \
  --plan-only \
  --plan-out epic_plan.json

# 2. Execute approved plan with auto-merge (or resume at QA/Reviewer with --resume-verification)
PYTHONPATH=src .venv/bin/python -m control_plane.cli run \
  --repo-dir /path/to/target-repo \
  --prompt-file master_prompt.md \
  --plan-file epic_plan.json \
  --auto-merge \
  --max-tokens 2500000

# Resume verification directly on committed branch work without re-running Developer
PYTHONPATH=src .venv/bin/python -m control_plane.cli run \
  --repo-dir /path/to/target-repo \
  --state-file ~/.control-plane/epics/target-repo/<epic_id>_state.json \
  --resume-verification

# 3. Standalone deploy/verify via deploy/targets.yaml + auto-detected 0600 bindings
PYTHONPATH=src .venv/bin/python -m control_plane.cli deploy \
  --repo-dir /path/to/target-repo \
  --env local_preview \
  --artifact-version 0.1.0

# 4. Import an external SKILL.md bundle into Neo4j Procedure + MinIO (progressive disclosure)
PYTHONPATH=src .venv/bin/python -m control_plane.cli skill import /path/to/my-skill/SKILL.md \
  --org default-org --domain software-engineering --team core-platform --repo "*"

# 5. Sync repository topology (baseline polyglot AST/Tree-sitter + optional SCIP index)
PYTHONPATH=src .venv/bin/python -m control_plane.cli topology sync \
  --repo-dir /path/to/target-repo \
  --org default-org \
  --scip-index /path/to/index.scip.json
```

---

## 4. Dual-Repository GitOps Deployment (`../control-plane-ops/`)

Public application code and private operational manifests are kept in **independent sibling repositories** (never Git submodules):

- **`ara-swe` (local `control-plane/`, `AGPL-3.0-only`):** Public-ready source code, tests, `Dockerfile`, and local development Compose stack.
- **`ara-swe-ops` (local `../control-plane-ops/`, `Proprietary`):** Private GitOps repository containing:
  - `justfile` — remote deployment, config sync, rollback, secret editing, status, and log recipes.
  - `.sops.yaml` — SOPS + `age` encryption rules for secrets.
  - `deploy.local.env.example` — template copied to gitignored `deploy.local.env` (`DEPLOY_HOST=deploy@192.0.2.10`, `DEPLOY_DIR=/opt/stacks/control-plane`, `SSH_KEY=~/.ssh/id_ed25519_homelab`, `GHCR_OWNER=your-github-owner`).
  - `stacks/control-plane/compose.yaml` — remote container definition (`ghcr.io/<owner>/control-plane:<tag>`).
  - `stacks/control-plane/runtime_config.yaml` — non-secret runtime/endpoint configuration mounted read-only.
  - `stacks/control-plane/secrets.env.example` — template encrypted into `secrets.env.sops` (`POSTGRES_PASSWORD`, `NEO4J_PASSWORD`, `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`, `GEMINI_API_KEY=YOUR_API_KEY_HERE`).
  - `stacks/control-plane/version.env` — pinned `IMAGE_TAG`.

### Common `just` Operational Recipes

```bash
# List available recipes
just --justfile ../control-plane-ops/justfile --list

# Edit encrypted SOPS secrets (never decrypt to tracked files)
just --justfile ../control-plane-ops/justfile edit-secrets

# Deploy stack (syncs compose/config/version, streams decrypted .env with umask 077, starts container)
just --justfile ../control-plane-ops/justfile deploy tag=v0.1.0

# Sync non-secret runtime_config.yaml only
just --justfile ../control-plane-ops/justfile sync-config

# Roll back to a previous image tag
just --justfile ../control-plane-ops/justfile rollback tag=v0.1.0

# Inspect remote container status & tail logs
just --justfile ../control-plane-ops/justfile ps
just --justfile ../control-plane-ops/justfile logs lines=200
```
