# control-plane — Engineering & Continuity Guide (`v0.1.0`)

**Status:** Increments `I0`–`I8` plus `V1.1` (`ADR-019`, `ADR-020`, `ADR-021`, Reviewer traceability, and declarative quality gates) implemented and verified against live PostgreSQL, Neo4j, and MinIO (`S1–S15`, `A1–A11`, `M1–M12`, `V1–V6`, V1.1 suites, `I8` Python slice, live Gemini 4 `live-tizen-browser-003`, and 5-slice `tizen-split-browser`).

## Non-Negotiable Guardrails
- **Secret Hygiene:** Zero real secrets, realistic token prefixes, RFC 1918 LAN IPs, or personal workstation paths in tracked files.
- **No Dual-Write (`ADR-011`):** Commit `TaskState` + `transactional_outbox` atomically in PostgreSQL; `KnowledgeIngestionWorker` writes idempotently to Neo4j with retry (`max_attempts=3`) before dead-lettering.
- **Single Writer (`ADR-002`):** Only `Supervisor` (`writer_id="supervisor"`) commits `TaskState` transitions.
- **No Arbitrary Cypher (`ADR-011`):** All graph reads run through parameterized templates in `src/control_plane/retrieval/cypher_templates.py` enforcing `org`, `scope_type`, `status`, and `binding_valid`.
- **Policy Precedence (`ADR-015`):** `Hard Platform Policy (YAML) > Owner-Approved Binding Policy (Neo4j) > Local Rule (Neo4j)`. Neo4j rules cannot relax YAML-denied capabilities.
- **Branch & Path Safety (`ADR-018` + `ADR-019`):** `LocalBranchWorkspace` supports greenfield bootstrap (`bootstrap_if_empty`), branches explicitly from `base_branch` (`agent/task-<task_id>`), blocks writes to protected branches and umbrella workspaces, enforces `workspace_root` path jail, and runs build/test/deploy via `shell=False` `run_argv`.
- **Polyglot Toolchains & Topology (`ADR-019`):** Language-specific execution lives in `ToolchainAdapter` (`PythonToolchainAdapter`, `TypeScriptToolchainAdapter`, optional `CONTROL_PLANE_DOCKER_TOOLCHAIN=true` on `node:20-bookworm-slim`) and `TopologyExtractor` (`PythonTopologyExtractor`, `TypeScriptTopologyExtractor`).
- **Universal MCP, Declarative Deploy & Living Skills (`ADR-020`):** External tools connect via `McpToolProvider` (`config/mcp_servers.yaml`); niche/device CLI deployments use `DeclarativeDeployProvider` (`<workspace>/deploy/targets.yaml`, validated `${VAR}` bindings, `shell=False`, `UNKNOWN` verification); versioned `Procedure` + `APPLIES_TO` `Lesson` nodes ingest via `SkillRegistry` (`config/skills/*.yaml`).
- **Declarative Quality Gates & Reviewer Traceability:** Repo-local `.control-plane/quality_gates.yaml` runs deterministically inside `ShellBuildTestToolProvider.run_static_analysis` (`tools/quality_gates.py`), and `review_gates.py` enforces per-criterion Reviewer evidence in live LLM mode.
- **Autonomous Epic Planning, Prompt Binding Scrubbing & CLI (`ADR-021`):** `security/binding_extractor.py` scrubs RFC 1918 LAN IPs and secrets into `~/.control-plane/bindings/<repo>.yaml` (`0o600`) before LLM/MinIO/Neo4j; `EpicPlanner` routes `AgentProfileName.PLANNER` through `RuntimeRouter`; `EpicOrchestrator` + `cli.py` provide `control-plane run` and `control-plane deploy`.
- **Per-Profile LLM & Embedding Config:** `config/profiles/*.yaml` specifies `llm_model` (`gemini-4-carbon` for `supervisor`/`reviewer`, `gemini-4-hydrogen` for `developer`/`debugger`, `gemini-3.8-flash` for `qa`/`deployment`/`production_verifier`, `gemini-3.5-flash-lite` for explorer/specialist profiles) and `reasoning_tier` (`high` | `standard`); `EMBEDDING_MODE=gemini` enables `GeminiEmbeddingProvider` (`gemini-embedding-2`, Matryoshka `output_dimensionality=768`).

## Verification Commands
```bash
docker compose up -d --wait
.venv/bin/pytest tests/unit/ -v
.venv/bin/pytest -v
.venv/bin/ruff check src tests scripts
.venv/bin/python scripts/run_i8_vertical_slice.py
.venv/bin/python -c "from control_plane.agent import root_agent; print(root_agent.name)"
.venv/bin/python -m control_plane.cli --help
```

## Next Horizon Backlog
- Universal `TreeSitterTopologyExtractor` and `ToolchainAdapter` implementations for `Rust`, `C`, `C++`, `Bash`, and `Perl` (`ADR-019`).
- Additional live MCP server connectors in `config/mcp_servers.yaml` beyond the built-in deterministic smoke transport (`ADR-020`).
