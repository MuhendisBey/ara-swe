<p align="center">
  <img src="docs/images/logo.jpg" alt="ARA-SWE — Control Plane Logo" width="560">
</p>

# ARA-SWE — Agent Runtime-Agnostic Software Engineering Control Plane (`v0.1.0`)

[![License: AGPL-3.0-only](https://img.shields.io/badge/License-AGPL--3.0--only-blue.svg)](LICENSE)
[![Python >=3.12](https://img.shields.io/badge/Python-%3E%3D3.12-3776AB.svg?logo=python&logoColor=white)](pyproject.toml)
[![Runtime: Google ADK](https://img.shields.io/badge/Runtime-Google%20ADK-4285F4.svg?logo=google&logoColor=white)](src/control_plane/runtimes/adk_native.py)
[![Spine: PostgreSQL · Neo4j · MinIO](https://img.shields.io/badge/Spine-PostgreSQL%20%C2%B7%20Neo4j%20%C2%B7%20MinIO-008CC1.svg)](docker-compose.yml)
[![Release: v0.1.0](https://img.shields.io/badge/Version-v0.1.0-10B981.svg)](pyproject.toml)
<!-- [![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.XXXXXXX.svg)](https://doi.org/10.5281/zenodo.XXXXXXX) -->

Release **`v0.1.0`** (implementing Architecture Milestones `I0–I8` and `V1.1–V1.3`, `ADR-001`–`ADR-021`, `IMP-GRA-02`, and `IMP-GRA-03`): a vendor- and runtime-agnostic orchestration engine and **federated engineering knowledge fabric team-node** built on **Google ADK**, **PostgreSQL**, **Neo4j**, and **MinIO**. It decouples canonical task state, hard-ceiling safety policies, Git/path sandboxing, and portable checkpoints from any single coding agent or LLM provider—while turning every delivery cycle into evidenced, URN-addressed, ontology-typed graph knowledge.

![Software Engineering Control Plane Architecture Banner](docs/images/banner.jpg)

*AI-generated conceptual render illustrating the multi-agent engineering control plane and Neo4j knowledge graph topology.*

> [!NOTE]
> **Public-Safe & GitOps Separation:** This repository (`AGPL-3.0-only`) contains zero real secrets, tokens, or private LAN addresses. All examples use **RFC 5737** documentation IPs (`192.0.2.x`) and placeholder tokens (`YOUR_API_KEY_HERE`). Private operational manifests and SOPS/`age`-encrypted secrets live in a separate sibling repository (`ara-swe-ops` / local `control-plane-ops/`), while prompt-scrubbed host bindings are stored locally outside Git at `~/.control-plane/bindings/<repo>.yaml` (`0600`).

---

## Table of Contents

- [IDE & CLI Workflow Demo](#ide--cli-workflow-demo)
- [Key Features](#key-features)
- [Requirements & Local Backing Stack](#requirements--local-backing-stack)
- [Architecture Overview](#architecture-overview)
- [Quickstart](#quickstart)
- [Configuration Reference](#configuration-reference)
- [Testing & Verification](#testing--verification)
- [Project Structure](#project-structure)
- [Documentation Index](#documentation-index)
- [Security & Privacy Design](#security--privacy-design)
- [Current Status & Known Limitations](#current-status--known-limitations)
- [Citation](#citation)
- [Contributing](#contributing)
- [License](#license)

---

## IDE & CLI Workflow Demo

![ARA-SWE IDE and CLI Workflow Demo](docs/images/demo.gif)

*Schema-validated walkthrough of running the `ara-swe` CLI (`control-plane` alias) inside an integrated IDE terminal (such as Antigravity IDE or VS Code), using exact `WorkflowState` enum values and real JSON stdout schemas: `EpicPlan` / `EpicExecutionReport` (`--plan-only`), `TopologySyncSummary` (`topology sync --scip-index`) + `CodeGraphToolProvider` `graph_explore` (`ToolResult.structured`), and `SliceExecutionRecord` (`--plan-file --auto-merge`, `overall_verdict: "PASS"`, `review_decision: "APPROVE"`).*

---

## Key Features

- **Single-Writer Operational & Knowledge Spine (`ADR-002`, `ADR-011`, `ADR-014`):** `Supervisor` is the sole optimistic-locked writer of PostgreSQL `TaskState` + `PortableCheckpoint` + `transactional_outbox`. `KnowledgeIngestionWorker` drains the outbox idempotently (`ProcessedOutboxEvent`) into Neo4j Ontology V1 (`1.0.0`), while MinIO stores immutable diffs and large outputs verified with `SHA-256` `EvidenceRef` digests.
- **Graph Intelligence (`IMP-GRA-02` & `IMP-GRA-03`):**
  - `CodeGraphToolProvider` (`tools/providers/code_graph.py`) exposes two compact, read-only compound tools—`graph_explore` and `graph_impact`—reusing `Capability.CODE_READ`, UTF-8 `<= 3500`-byte budgets, live-disk snippets read strictly inside `ExecutionWorkspace`, and explicit typed `FunctionTool` bindings in `ADKNativeRuntime`.
  - Closed parameterized Cypher templates (`DIRECTIONAL_DEPENDENTS`, `DIRECTIONAL_DEPENDENCIES`, `AFFECTED_TESTS` in `retrieval/cypher_templates.py`) enforce `$org`, `$repository`, and `$limit` isolation with zero arbitrary Cypher from agents.
  - `EphemeralOverlaySimulator` (`ADR-016`) projects `ScenarioDelta` changes in memory over `DEPENDS_ON`, `CALLS`, and `TESTED_BY` edges (`SIMULATED_IMPACT`) without mutating Neo4j.
  - Optional zero-mandatory-dependency `ScipTopologyExtractor` (`memory/extractors/scip_extractor.py`) loads `.scip.json`/`.json` (or binary `.scip` via `scip` CLI / optional `scip_pb2`), scopes `local *` symbols per file, tolerates missing `SymbolInformation`, and merges compiler-verified `CALLS`/`DEPENDS_ON`/`TESTED_BY` edges non-destructively onto baseline AST/Tree-sitter topology.
- **Universal Polyglot Toolchains & Extractors (`ADR-019`, `V1.1`–`V1.3`):** Pluggable `TopologyExtractorRegistry` (`Python`, `TypeScript/Tizen`, and `TreeSitterTopologyExtractor` for `Rust`, `C`, `C++`, `Bash`, and `Perl`), manifest dependency sync (`pyproject.toml`, `package.json`, `Cargo.toml`, `CMakeLists.txt`, `vcpkg.json`, `cpanfile`), and `shell=False` `ToolchainAdapter`s with optional non-root Docker container isolation (`CONTROL_PLANE_DOCKER_TOOLCHAIN=true` via `docker_runner.py`).
- **Autonomous Planning, Secret Scrubbing & Unified CLI (`ADR-021`):** 0-LLM RFC 1918 / secret scrubber (`security/binding_extractor.py`), read-only DAG-validated `EpicPlanner` & `EpicOrchestrator`, built-in schema contracts (`builtin_contracts.py`), ADK `before_model_callback` sliding-window `FunctionResponse` compaction, windowed `code_read`/`code_search`/`code_edit`/allowlisted `read_artifact`, and `control-plane run | deploy | skill import | topology sync`.
- **Portable Runtimes, Living Skills & Hard-Ceiling Governance (`ADR-004`–`ADR-009`, `ADR-015`, `ADR-017`, `ADR-020`):** `ADKNativeRuntime` reference runtime plus programmatic adapters (`antigravity`, `copilot`, `claude_code`, `codex`) supporting Warm, Cold, and Cross-Runtime resume; `McpToolProvider` (`config/mcp_servers.yaml`); `DeclarativeDeployProvider` (`deploy/targets.yaml`, `shell=False`, `UNKNOWN -> verify_target_version`); repo-local `.control-plane/quality_gates.yaml`; `SkillRegistry` + `MarkdownSkillImporter` (`SKILL.md`); and immutable `YAML > Neo4j` Hard-Ceiling policies.

---

## Requirements & Local Backing Stack

| Component | Verified Spec | Notes |
| :--- | :--- | :--- |
| Python | `>= 3.12` | Managed via `.venv` with `pyproject.toml` (`setuptools`) |
| Docker & Compose | Required for backing stack | Optional for `CONTROL_PLANE_DOCKER_TOOLCHAIN=true` isolated builds/tests |
| PostgreSQL | `postgres:16-alpine` (`127.0.0.1:5432`) | `cp_postgres` — `TaskState`, events, checkpoints, telemetry, outbox |
| Neo4j | `neo4j:5.26-community` (`7474` / `7687`) | `cp_neo4j` — Ontology V1 graph + `knowledge_text` & `lesson_embedding` indexes |
| MinIO | `chainguard/minio:latest` (`9000` / `9001`) | `cp_minio` — immutable diffs, reports, `SKILL.md` bundles, `>4 KB` tool outputs |
| Live LLM / SCIP (Optional) | `GEMINI_API_KEY` / `scip` CLI | Offline deterministic mode and `.scip.json` require zero external APIs or CLIs |

---

## Architecture Overview

```mermaid
flowchart LR
    Req["TaskRequest / Epic Prompt"] --> Scrub["0-LLM Binding Scrubber"]
    Scrub --> Plan["EpicPlanner (Read-Only DAG)"]
    Plan --> Sup["Supervisor (Single Writer)"]
    Sup -->|"Atomic Tx + Outbox"| PG["PostgreSQL 16"]
    Sup -->|"Retrieve & What-If (CALLS)"| Ret["RetrievalAPI + Overlay Simulator"]
    Ret -->|"Parameterized Templates"| Neo["Neo4j 5.26 Knowledge Graph"]
    PG -->|"Idempotent Async Pull"| Ing["KnowledgeIngestionWorker"]
    Ing --> Neo
    Topo["TopologySyncWorker (7-Lang AST + Optional SCIP)"] --> Neo
    Sup --> Router["RuntimeRouter (EffectiveCapabilities)"]
    Router --> ADK["ADKNativeRuntime / External Adapters"]
    ADK --> Tools["ToolRegistry (YAML > Neo4j)"]
    Tools -->|"graph_explore / graph_impact"| Ret
    Tools --> WS["LocalBranchWorkspace (agent/task-id)"]
    WS --> TC["7-Language Toolchains (Python · TS/Tizen · Rust · C · C++ · Bash · Perl)"]
    Tools -->|"SHA-256 Offload >4 KB"| MinIO["MinIO Object Storage"]
```

1. **Ingress & Scrubbing:** Prompts pass through `binding_extractor.py` before reaching MinIO, Neo4j, Git, or any LLM, replacing literals with `${VAR}` placeholders.
2. **State & Memory Separation:** Intra-task truth (`Developer -> QA -> Reviewer -> Deploy -> Verify`) reads synchronously from PostgreSQL + MinIO; cross-task knowledge drains asynchronously into Neo4j (`ADR-014`).
3. **Graph-Guided Execution:** Agents call `graph_explore` / `graph_impact` under `Capability.CODE_READ` for directional callers, affected tests, active `Rule`/`Lesson`/`Procedure` hits, and live-disk snippets before making targeted edits inside `LocalBranchWorkspace`.
4. **Evidence-Gated Learning:** Completed tasks produce `SHA-256`-backed `EvidenceRef`s; `MemoryPolicy` blocks unvalidated claims (`deny_unvalidated_lessons: true`) and enforces the `ADR-017` Install-Time Binding Gate.

Deep-dive diagrams and decisions live in [docs/architecture.md](docs/architecture.md) and [docs/architectural_decisions.md](docs/architectural_decisions.md).

---

## Quickstart

### 1. Install & Start Local Infrastructure

```bash
git clone https://github.com/MuhendisBey/ara-swe.git
cd ara-swe
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
docker compose up -d --wait
```

Local UIs (bound to `127.0.0.1` only):
- **Neo4j Browser:** `http://127.0.0.1:7474` (`bolt://127.0.0.1:7687`, default local dev `neo4j` / `neo4j_local_dev`)
- **MinIO Console:** `http://127.0.0.1:9001` (default local dev `minioadmin` / `minioadmin_local_dev`)

### 2. Run Offline Verification (Deterministic Mode, Zero API Keys)

```bash
.venv/bin/pytest tests/unit/ -v
.venv/bin/ruff check src tests scripts
.venv/bin/python -c "from control_plane.agent import root_agent; print(root_agent.name)"
```

### 3. Unified CLI (`control-plane`)

```bash
# Inspect all subcommands
.venv/bin/python -m control_plane.cli --help

# Scrub bindings & generate a validated DAG plan only
.venv/bin/python -m control_plane.cli run \
  --repo-dir /path/to/target-repo \
  --prompt-file master_prompt.md \
  --plan-only \
  --plan-out epic_plan.json

# Resume QA/Reviewer verification directly on existing committed branch work
.venv/bin/python -m control_plane.cli run \
  --repo-dir /path/to/target-repo \
  --state-file ~/.control-plane/epics/target-repo/<epic_id>_state.json \
  --resume-verification

# Run declarative deploy & verification using local 0600 bindings
.venv/bin/python -m control_plane.cli deploy \
  --repo-dir /path/to/target-repo \
  --env local_preview \
  --artifact-version 0.1.0

# Import a SKILL.md bundle into MinIO + Neo4j Procedure
.venv/bin/python -m control_plane.cli skill import /path/to/my-skill/SKILL.md \
  --org default-org --repo "*"

# Sync repository topology with optional compiler-verified SCIP overlay
.venv/bin/python -m control_plane.cli topology sync \
  --repo-dir /path/to/target-repo \
  --org default-org \
  --scip-index /path/to/index.scip.json
```

### 4. Live Gemini Execution (Optional)

```bash
export GEMINI_API_KEY="YOUR_API_KEY_HERE"
export CONTROL_PLANE_LLM_MODE="gemini"
export CONTROL_PLANE_DOCKER_TOOLCHAIN="true"

.venv/bin/python scripts/run_i8_vertical_slice.py \
  --llm-mode gemini \
  --source-repo /path/to/local/git/repo \
  --clone-dir .agent_workspace/live_target_repo
```

---

## Configuration Reference

All defaults are verified against [src/control_plane/config.py](src/control_plane/config.py), [docker_runner.py](src/control_plane/tools/toolchains/docker_runner.py), and [.env.example](.env.example).

| Variable | Type / Values | Default | Description |
| :--- | :--- | :--- | :--- |
| `POSTGRES_DSN` | PostgreSQL URI | `postgresql://control_plane:control_plane_local_dev@127.0.0.1:5432/control_plane` | Operational state & outbox database |
| `NEO4J_URI` | Bolt URI | `bolt://127.0.0.1:7687` | Neo4j Knowledge Graph endpoint |
| `NEO4J_USER` / `NEO4J_PASSWORD` | `str` | `neo4j` / `neo4j_local_dev` | Neo4j local development credentials |
| `MINIO_ENDPOINT` / `MINIO_BUCKET` | `host:port` / `str` | `127.0.0.1:9000` / `control-plane-artifacts` | MinIO S3 API endpoint and bucket |
| `MINIO_SECURE` | `"true" \| "false"` | `"false"` | Enable TLS for S3/MinIO connections |
| `CONTROL_PLANE_LLM_MODE` | `"deterministic" \| "gemini"` | `"deterministic"` | Offline scripted loop vs live Gemini API |
| `CONTROL_PLANE_LLM_MODEL` | `str \| None` | `None` (uses profile YAML) | Optional global override for `config/profiles/*.yaml` |
| `GEMINI_API_KEY` | `str` | *(unset)* | API key for live Gemini LLM & embeddings (`YOUR_API_KEY_HERE`) |
| `EMBEDDING_MODE` | `"deterministic" \| "gemini"` | `"deterministic"` | Local n-gram hashing vs `gemini-embedding-2` |
| `EMBEDDING_MODEL` | `str` | `"gemini-embedding-2"` | Embedding model when `EMBEDDING_MODE=gemini` |
| `EMBEDDING_DIMENSIONS` | `int` | `64` (det) / `768` (gemini) | Vector index dimensionality (`lesson_embedding`) |
| `CONTROL_PLANE_DOCKER_TOOLCHAIN` | `"true" \| "false"` | `"false"` | Run polyglot build/test/lint inside non-root Docker containers |
| `CONTROL_PLANE_NODE_IMAGE` | Docker image | `node:20-bookworm-slim` | TypeScript/Tizen toolchain container image |
| `CONTROL_PLANE_RUST_IMAGE` | Docker image | `rust:1-slim-bookworm` | Rust toolchain container image (`CARGO_HOME=/tmp/cargo`) |
| `CONTROL_PLANE_C_IMAGE` / `CONTROL_PLANE_CPP_IMAGE` | Docker image | `gcc:14-bookworm` | C and C++ toolchain container images |
| `CONTROL_PLANE_BASH_IMAGE` | Docker image | `debian:bookworm-slim` | Bash toolchain container image |
| `CONTROL_PLANE_PERL_IMAGE` | Docker image | `perl:5.40-slim` | Perl toolchain container image |

Hard-ceiling platform guardrails (`YAML > Neo4j`) live in [config/runtime_policies.yaml](config/runtime_policies.yaml) and [config/tool_policies.yaml](config/tool_policies.yaml).

---

## Testing & Verification

| Suite | Command | Live Data Impact | Scope |
| :--- | :--- | :--- | :--- |
| **Unit Tests** | `.venv/bin/pytest tests/unit/ -v` | Safe (preserves DBs) | `90` unit tests covering contracts, policies, overlay, compaction, polyglot toolchains/AST, `CodeGraphToolProvider`, and `ScipTopologyExtractor` |
| **Tenant-Isolated E2E** | `.venv/bin/pytest tests/integration/test_v1_3_polyglot_expansion.py tests/integration/test_graph_intelligence_e2e.py -v` | Safe (isolated test `org`s) | Live Docker/Neo4j verification for polyglot extraction, Dockerized C++/Rust lifecycles, SCIP merge, `DIRECTIONAL_DEPENDENTS`, `AFFECTED_TESTS`, and `CodeGraphToolProvider` |
| **Full Spec Suite** | `.venv/bin/pytest -v` | Truncates local DBs (`conftest.py`) | End-to-end `S1–S15`, `A1–A11`, `M1–M12`, `V1–V6` verification matrix |
| **Static Lint** | `.venv/bin/ruff check src tests scripts` | Safe | Ruff `E`, `F`, `I`, `UP`, `B`, `SIM` rules (`line-length = 100`, Python 3.12) |
| **I8 Vertical Slice** | `.venv/bin/python scripts/run_i8_vertical_slice.py` | Uses isolated clone dir | Real Git repository lifecycle check |

> [!WARNING]
> Running the full `tests/integration/` suite invokes `clean_postgres` / `clean_neo4j` fixtures in `tests/integration/conftest.py`, which truncate existing local tables and graph nodes. Use `tests/unit/` plus the two tenant-isolated E2E suites above when preserving live local run data.

---

## Project Structure

```text
control-plane/
├── config/                    # Profile YAMLs, Hard-Ceiling policies, MCP servers, skills, quality gates
├── docs/                      # Architecture, ADRs, roadmap, deployment, governance, specs, images/
├── scripts/                   # Real-repo vertical slice runner (run_i8_vertical_slice.py)
├── src/control_plane/
│   ├── agent.py               # Google ADK root_agent entrypoint
│   ├── cli.py                 # `control-plane run | deploy | skill import | topology sync`
│   ├── config.py              # Pydantic settings & YAML loaders
│   ├── domain/                # TaskState, EpicPlan, URNs, Ontology V1, bindings, errors
│   ├── security/              # 0-LLM RFC 1918 / secret prompt binding extractor
│   ├── persistence/           # PostgreSQL state store, migrations, transactional outbox
│   ├── memory/                # Neo4j provider, TopologySyncWorker, SkillRegistry, extractors/
│   │   └── extractors/        # Python, TypeScript/Tizen, Tree-sitter polyglot, optional SCIP
│   ├── retrieval/             # Closed Cypher templates, entity resolution, overlay simulator, reranker
│   ├── context/               # ContextComposer, compaction, PortableCheckpoint
│   ├── runtimes/              # RuntimeRouter, ADKNativeRuntime, review_gates, adapters/
│   ├── tools/                 # ToolRegistry, policy, LocalBranchWorkspace, quality_gates
│   │   ├── providers/         # filesystem, code_graph, git, shell, artifact_reader, mcp_bridge, deploy, verify
│   │   └── toolchains/        # docker_runner, python, typescript, rust, c_cpp, bash, perl
│   ├── orchestration/         # State machine, DelegationGuard, BudgetEnforcer, EpicOrchestrator
│   ├── agents/                # Supervisor, Planner, Developer, QA, Reviewer, Deployment, Verifier
│   ├── artifacts/             # MinIO store, manifests, SHA-256 checksums
│   └── observability/         # Structured events, audit helpers, passive usage telemetry
├── tests/
│   ├── unit/                  # Fast offline unit tests (no DB truncation)
│   └── integration/           # Full S/A/M/V matrix + tenant-isolated polyglot & graph E2E suites
├── docker-compose.yml         # Local PostgreSQL 16 + Neo4j 5.26 + MinIO stack
├── Dockerfile                 # Non-root python:3.12-slim container image
└── pyproject.toml             # Package metadata, dependencies & Ruff/Pytest config
```

---

## Documentation Index

| Document | Summary |
| :--- | :--- |
| [Normative Master Spec (v1.2 Reconciled)](docs/specs/MASTER_SPEC_v1.2.md) | Canonical contracts, `S1–S15`/`A1–A11`/`M1–M12`/`V1–V6` scenarios, and blueprint |
| [Architecture Overview](docs/architecture.md) | C4 context/container/state diagrams, 10-layer map, profiles, and tool providers |
| [Architectural Decisions (ADR-001–ADR-021)](docs/architectural_decisions.md) | Decision records plus `IMP-GRA-02` & `IMP-GRA-03` graph intelligence extensions |
| [Architectural Roadmap](docs/architectural_roadmap.md) | Completed `V1.3`/graph milestones and active `Objective 1.1`–`4` backlog |
| [Customization & Extension Guide](docs/customization_and_extensions.md) | Profiles, env overrides, Hard-Ceiling policies, `ToolProvider`, MCP, toolchains, SCIP |
| [Knowledge Governance & Federation Guide](docs/knowledge_governance_and_federation.md) | Neo4j/PG/MinIO inspection Cypher/SQL queries, promotion gates, snapshot portability |
| [Daily Usage, Deployment & Operations Guide](docs/deployment.md) | Local Docker Compose, CLI workflows, live Gemini mode, and `control-plane-ops` GitOps |

---

## Security & Privacy Design

- **Zero Arbitrary Shell or Cypher:** Build, test, deploy, and SCIP CLI hooks run strictly with `shell=False` `argv` arrays validated against `LocalBranchWorkspace.resolve_path(...)`; graph reads use only closed parameterized `QueryTemplateId` templates enforcing `$org` and `$repository` isolation.
- **Branch & Path Isolation:** `LocalBranchWorkspace` isolates edits on `agent/task-<task_id>`, blocks mutations on protected branches (`main`, `master`), refuses umbrella workspaces containing nested `.git` repos, and rejects path traversal (`../`, absolute paths, `.git/`).
- **Scrubbed Bindings & Secret Hygiene:** `security/binding_extractor.py` extracts RFC 1918 IPv4 addresses and credentials into local `0600` files outside Git before prompts enter storage or LLMs; `Hard Ceiling YAML > Neo4j` prevents retrieved rules from loosening platform denials.

---

## Current Status & Known Limitations

`v0.1.0` provides a working single-node reference implementation with honest boundaries:

- **Reference Runtime vs. External Adapters:** `ADKNativeRuntime` is the fully exercised reference runtime. External runtime modules (`antigravity`, `copilot`, `claude_code`, `codex`) are programmatic adapter contracts/stubs built on `ProgrammaticAdapterBase` and have not yet been validated end-to-end against live external agent CLIs/services.
- **Deferred Drift Checks (`IMP-GRA-01`):** `memory/validity.py` compares `commit` SHAs and `valid_until` timestamps, but does not yet flag uncommitted `dirty_files` on the same `HEAD`. `EphemeralOverlaySimulator` skips unindexed new files silently (code snippets returned by `graph_explore` are still read live from disk inside `ExecutionWorkspace`).
- **Local Single-Writer Workspace:** Only `LocalBranchWorkspace` is implemented in `v0.1.0`. `GitWorktreeWorkspace`, Container/MicroVM workspace sandboxes, and distributed NATS/A2A workers are deferred.
- **V2 Schema Hooks Only:** Several cross-org / long-horizon mechanisms exist only as schema or ADR hooks in `v0.1.0`: runtime scoring (`ADR-008`), central Federated Hub (`ADR-012`), Kinetic Ontology preconditions, Sticky CBAC markings, Apollo recalls, and Eval-Gated Promotion.
- **SCIP Same-File Symbol Disambiguation:** Same-file `Interface` collisions (e.g., `Foo.reset` and `Bar.reset`) are disambiguated deterministically in `ScipTopologyExtractor` while keeping unique top-level symbol URNs identical for non-destructive baseline AST merging.

---

## Citation

If you use or build upon ARA-SWE, please cite it using [CITATION.cff](CITATION.cff) or [.zenodo.json](.zenodo.json):

```text
Gursoy, Onur (2026). ARA-SWE: Agent Runtime-Agnostic Software Engineering Control Plane (v0.1.0).
https://github.com/MuhendisBey/ara-swe
```

---

## Contributing

Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) for local setup, architectural invariants, and verification commands. All external contributions require signing the Individual Contributor License Agreement in [CLA.md](CLA.md).

---

## License

Licensed under the **GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)**. See [LICENSE](LICENSE) and [NOTICE](NOTICE) for full copyright and attribution details.
