# control-plane — Engineering & Continuity Guide (`v0.1.0`)

**Status:** Increments `I0`–`I8`, `V1.1` & `V1.2` (`ADR-019`–`ADR-021`, Reviewer traceability, declarative quality gates, ADK sliding-window compaction, windowed FS/artifact tools, built-in contracts, `SKILL.md` importer, `--resume-verification`, deploy telemetry consistency), `V1.3` (**Universal Polyglot Expansion**: `TreeSitterTopologyExtractor` + Dockerized `Rust`/`C`/`C++`/`Bash`/`Perl` toolchains), and Graph Intelligence (**`IMP-GRA-02`** `CodeGraphToolProvider` + **`IMP-GRA-03`** optional `ScipTopologyExtractor`) implemented and verified against live PostgreSQL, Neo4j, and MinIO.

## Non-Negotiable Guardrails
- **Secret Hygiene:** Zero real secrets, realistic token prefixes, RFC 1918 LAN IPs, or personal workstation paths in tracked files.
- **No Dual-Write (`ADR-011`):** Commit `TaskState` + `transactional_outbox` atomically in PostgreSQL; `KnowledgeIngestionWorker` writes idempotently to Neo4j with retry (`max_attempts=3`) before dead-lettering.
- **Single Writer (`ADR-002`):** Only `Supervisor` (`writer_id="supervisor"`) commits `TaskState` transitions.
- **No Arbitrary Cypher (`ADR-011`):** All graph reads run through parameterized templates in `src/control_plane/retrieval/cypher_templates.py` enforcing `org`, `scope_type`, `status`, and `binding_valid`.
- **Policy Precedence (`ADR-015`):** `Hard Platform Policy (YAML) > Owner-Approved Binding Policy (Neo4j) > Local Rule (Neo4j)`. Neo4j rules cannot relax YAML-denied capabilities.
- **Branch & Path Safety (`ADR-018` + `ADR-019`):** `LocalBranchWorkspace` supports greenfield bootstrap (`bootstrap_if_empty`), branches explicitly from `base_branch` (`agent/task-<task_id>`), blocks writes to protected branches and umbrella workspaces, enforces `workspace_root` path jail, and runs build/test/deploy via `shell=False` `run_argv`.
- **Polyglot Toolchains & Topology (`ADR-019`, `V1.1`–`V1.3`):** Language-specific execution lives in `ToolchainAdapter` (`Python`, `TypeScript/Tizen`, `Rust`, `C`, `C++`, `Bash`, `Perl`, with optional `CONTROL_PLANE_DOCKER_TOOLCHAIN=true` non-root container isolation via `docker_runner.py`) and `TopologyExtractor` (`PythonTopologyExtractor`, `TypeScriptTopologyExtractor`, `TreeSitterTopologyExtractor`, plus opt-in compiler-verified `ScipTopologyExtractor` via `scip_index_path` / `--scip-index`).
- **Graph Intelligence (`IMP-GRA-02` & `IMP-GRA-03`):** `CodeGraphToolProvider` (`tools/providers/code_graph.py`) exposes `graph_explore` and `graph_impact` reusing `Capability.CODE_READ`, closed parameterized Cypher templates (`DIRECTIONAL_DEPENDENTS`, `DIRECTIONAL_DEPENDENCIES`, `AFFECTED_TESTS`), `CALLS` overlay traversal, UTF-8 `<= 3500`-byte cap, live-disk snippets, and typed `ADKNativeRuntime` FunctionTools. `ScipTopologyExtractor` (`memory/extractors/scip_extractor.py`) adds zero mandatory dependencies and merges non-destructively onto baseline topology.
- **Universal MCP, Declarative Deploy & Living Skills (`ADR-020`):** External tools connect via `McpToolProvider` (`config/mcp_servers.yaml`); niche/device CLI deployments use `DeclarativeDeployProvider` (`<workspace>/deploy/targets.yaml`, validated `${VAR}` bindings, `shell=False`, `UNKNOWN` verification); versioned `Procedure` + `APPLIES_TO` `Lesson` nodes ingest via `SkillRegistry` (`config/skills/*.yaml`).
- **Declarative Quality Gates & Reviewer Traceability:** Repo-local `.control-plane/quality_gates.yaml` runs deterministically inside `ShellBuildTestToolProvider.run_static_analysis` (`tools/quality_gates.py`), and `review_gates.py` enforces per-criterion Reviewer evidence in live LLM mode.
- **Autonomous Epic Planning, Prompt Binding Scrubbing & CLI (`ADR-021`):** `security/binding_extractor.py` scrubs RFC 1918 LAN IPs and secrets into `~/.control-plane/bindings/<repo>.yaml` (`0o600`) before LLM/MinIO/Neo4j; `EpicPlanner` routes `AgentProfileName.PLANNER` through `RuntimeRouter`; `EpicOrchestrator` + `cli.py` provide `control-plane run` (`--resume-verification`), `control-plane deploy`, `control-plane skill import`, and `control-plane topology sync`.
- **V1.2 Tool Ergonomics, In-Turn Compaction & Telemetry:** Self-bounded `code_read(start_line, end_line)`, `code_search`, `code_edit`, and ContextPack-allowlisted `read_artifact` avoid `ToolRegistry` 256-char offload blindness while preserving `A8` offloading for unbounded tools; `ADKNativeRuntime` compacts older `FunctionResponse` turns via `before_model_callback` and warns at 85% `max_tool_calls`; `ContextComposer` injects `retry_delta` + `builtin_contracts.py`; `Supervisor.deploy_and_verify` updates `state.budgets` and emits `model_used` on deploy/verify/rollback events.
- **Per-Profile LLM & Embedding Config:** `config/profiles/*.yaml` specifies `llm_model` (`gemini-4-carbon` for `supervisor`/`reviewer`, `gemini-4-hydrogen` for `developer`/`debugger`, `gemini-3.8-flash` for `qa`/`deployment`/`production_verifier`, `gemini-3.5-flash-lite` for explorer/specialist profiles) and `reasoning_tier` (`high` | `standard`); `EMBEDDING_MODE=gemini` enables `GeminiEmbeddingProvider` (`gemini-embedding-2`, Matryoshka `output_dimensionality=768`).

## Verification Commands
```bash
docker compose up -d --wait
# Safe (preserves live cp_postgres / cp_neo4j data)
.venv/bin/pytest tests/unit/ -v
.venv/bin/pytest tests/integration/test_v1_3_polyglot_expansion.py tests/integration/test_graph_intelligence_e2e.py -v
.venv/bin/ruff check src tests scripts
.venv/bin/python -c "from control_plane.agent import root_agent; print(root_agent.name)"
.venv/bin/python -m control_plane.cli --help

# WARNING: full tests/integration/ truncates cp_postgres / cp_neo4j via conftest.py
.venv/bin/pytest -v
.venv/bin/python scripts/run_i8_vertical_slice.py
```

## Next Horizon Backlog (see `docs/architectural_roadmap.md`)
- Objective 1.1: `Java` & `JavaScript` expansion (`tree-sitter-java`, JS/CJS modules, `JavaToolchainAdapter`).
- Objective 2: Live external Stdio / Streamable HTTP MCP server orchestration (`ADR-020`).
- Objective 3: Live external runtime & cross-runtime failover validation (`codex`, `claude_code`, `copilot`, `antigravity`).
- Objective 4: Public release readiness, remote hygiene audit & pilot graduation.
