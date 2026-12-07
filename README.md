# Agent Runtime-Agnostic Software Engineering Control Plane (`v0.1.0`)

Implementation of the **v1.2 Reconciled** Software Engineering Control Plane plus **V1.1 / V1.2** extensions (`ADR-001`–`ADR-021`, `D01`–`D36`) built on **Google ADK**, **PostgreSQL**, **Neo4j**, and **MinIO**.

## Capabilities (`I0`–`I8` + `V1.1` + `V1.2` Complete)
- **Operational & Knowledge Spine:** Single-writer PostgreSQL `TaskState` + `PortableCheckpoint` + `transactional_outbox` (`KnowledgeIngestionWorker`), multi-tenant Neo4j Ontology V1 + `TopologySyncWorker`, and SHA-256 verified MinIO artifacts.
- **Hybrid GraphRAG & What-If Overlay:** Template-only Cypher `RetrievalAPI`, `EphemeralOverlaySimulator` (`SIMULATED_IMPACT`), Install-Time Interface Binding Gate, and `ContextComposer`.
- **Bounded Orchestration, Deploy/Verify & Real-Repo Vertical Slice (`I8`):** `Supervisor` with bounded QA/Reviewer loops (`max_review_fix_iterations=3`), `DelegationGuard` (`D06`), `LocalBranchWorkspace` (`ADR-018`), `ToolPolicyEngine` (`YAML > Neo4j`), large output MinIO offloading, uncached Deployment (`UNKNOWN` target version verification), Production Verification (`ROLLBACK_REQUIRED`), and reusable real-repository slice runner (`scripts/run_i8_vertical_slice.py`).
- **Polyglot Toolchains, Universal Deploy & Living Skills (`V1.1`, `ADR-019`–`ADR-020`):** Pluggable `ToolchainAdapter` & `TopologyExtractor` registries (Python + TypeScript/Tizen with optional Dockerized `node:20-bookworm-slim` execution), greenfield Git bootstrap, `McpToolProvider` (`config/mcp_servers.yaml`), `DeclarativeDeployProvider` (`deploy/targets.yaml`), declarative `.control-plane/quality_gates.yaml`, and Neo4j-backed `SkillRegistry` (`config/skills/*.yaml`) + `MarkdownSkillImporter` (`SKILL.md`).
- **Autonomous Planning, Prompt Scrubbing, Efficiency & Unified CLI (`V1.1–V1.2`, `ADR-021`):** 0-LLM RFC 1918 / secret binding extractor (`security/binding_extractor.py`), runtime-agnostic `EpicPlanner` & `EpicOrchestrator`, ADK in-turn `before_model_callback` sliding-window compaction, windowed `code_read` / `code_search` / `code_edit` / allowlisted `read_artifact` tools, built-in config contracts (`builtin_contracts.py`), `--resume-verification`, and `control-plane run` / `control-plane deploy` / `control-plane skill import` CLI.
- **Portable Runtimes & Resume:** `ADKNativeRuntime` + programmatic adapters (`antigravity`, `copilot`, `claude_code`, `codex`) with Warm, Cold, and Cross-Runtime resume and per-profile `llm_model` / `reasoning_tier` + optional `GeminiEmbeddingProvider` (`gemini-embedding-2`).

## Quickstart

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
docker compose up -d --wait
.venv/bin/pytest tests/unit/ -v
.venv/bin/python -m control_plane.cli --help
```

## Documentation
- [Normative Master Spec (v1.2 Reconciled)](docs/specs/MASTER_SPEC_v1.2.md)
- [Architecture Overview](docs/architecture.md)
- [Architectural Decisions (ADR-001–ADR-021)](docs/architectural_decisions.md)
- [Customization & Extension Guide](docs/customization_and_extensions.md)
- [Knowledge Governance, Versioning & Federation Guide](docs/knowledge_governance_and_federation.md)
- [Daily Usage, Deployment & Operations Guide](docs/deployment.md)
