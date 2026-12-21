# Customization & Extension Guide (`v1.3 Reconciled`)

This guide explains every supported extension surface in the Control Plane: agent profiles, LLM/embedding settings, Hard-Ceiling policies, `ToolProvider` plugins (including MCP wrappers), programmatic external runtimes, Cypher retrieval templates, and memory governance rules.

---

## 1. Agent Profile & LLM Customization (`config/profiles/*.yaml`)

Each specialist profile is declared as a standalone YAML file validated by `ProfileConfig` (`src/control_plane/config.py`):

| Field | Type / Values | Effect |
| :--- | :--- | :--- |
| `profile` | `AgentProfileName` | Matches enum (`planner`, `developer`, `qa`, `reviewer`, `deployment`, `production_verifier`, `repository_explorer`, `debugger`, `test_explorer`, `api_specialist`) |
| `required_capabilities` | `list[Capability]` | Mandatory capabilities checked by `RuntimeRouter` against `EffectiveCapabilities` before dispatch |
| `ordered_candidates` | `list[str]` | Ordered runtime preference list (e.g., `["antigravity", "copilot", "claude_code", "codex", "adk_native"]`) |
| `can_spawn` | `list[AgentProfileName]` | Allowed specialist child profiles enforced by `DelegationGuard` (`D06`) |
| `context_token_budget` | `int` | Triggers Control Plane compaction when context exceeds `compaction_trigger_ratio * context_token_budget` (default `0.80`) |
| `max_tool_calls` | `int` | Maximum tool invocations per turn (`InvocationBudget`) |
| `max_wall_time_seconds` | `int` | Per-invocation wall-clock ceiling |
| `llm_model` | `str` | Per-profile Gemini model (defaults: `gemini-4-carbon` for `supervisor`/`reviewer`; `gemini-4-hydrogen` for `developer`/`debugger`; `gemini-3.8-flash` for `qa`/`deployment`/`production_verifier`; `gemini-3.5-flash-lite` for explorer/specialist profiles) |
| `reasoning_tier` | `"high" \| "standard"` | Constrained by `max_concurrent_high_reasoning` in `runtime_policies.yaml` |

### Environment Variable Overrides (`ControlPlaneSettings`)

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `CONTROL_PLANE_LLM_MODE` | `"deterministic"` | Set `"gemini"` (with `GEMINI_API_KEY`) to enable live Gemini execution in `ADKNativeRuntime` |
| `CONTROL_PLANE_LLM_MODEL` / `CONTROL_PLANE_GEMINI_MODEL` | `None` | Global override replacing every profile's YAML `llm_model` |
| `GEMINI_API_KEY` | *(unset)* | API credential for live Gemini LLM & embedding calls (never commit to Git) |
| `EMBEDDING_MODE` | `"deterministic"` | `"deterministic"` (`LocalDeterministicEmbedder`) or `"gemini"` (`GeminiEmbeddingProvider`) |
| `EMBEDDING_MODEL` | `"gemini-embedding-2"` | Embedding model name when `EMBEDDING_MODE=gemini` |
| `EMBEDDING_DIMENSIONS` | `64` (det) / `768` (gemini) | Vector index dimensionality (`Matryoshka` `output_dimensionality`) |
| `POSTGRES_DSN` | `postgresql://control_plane:control_plane_local_dev@127.0.0.1:5432/control_plane` | Operational PostgreSQL store DSN |
| `NEO4J_URI` / `NEO4J_USER` / `NEO4J_PASSWORD` | `bolt://127.0.0.1:7687` / `neo4j` / `neo4j_local_dev` | Neo4j Knowledge Graph connection |
| `MINIO_ENDPOINT` / `MINIO_BUCKET` / `MINIO_SECURE` | `127.0.0.1:9000` / `control-plane-artifacts` / `false` | Object storage endpoint |
| `CONTROL_PLANE_DOCKER_TOOLCHAIN` | `"false"` | Set `"true"` (`1`/`true`/`yes`) to run polyglot build/test/static-analysis commands inside isolated non-root Docker containers (`docker run --rm --init`) instead of host binaries |
| `CONTROL_PLANE_NODE_IMAGE` | `"node:20-bookworm-slim"` | Docker image used by `TypeScriptToolchainAdapter` when `CONTROL_PLANE_DOCKER_TOOLCHAIN=true` |
| `CONTROL_PLANE_RUST_IMAGE` | `"rust:1-slim-bookworm"` | Docker image used by `RustToolchainAdapter` when `CONTROL_PLANE_DOCKER_TOOLCHAIN=true` (`CARGO_HOME=/tmp/cargo`) |
| `CONTROL_PLANE_C_IMAGE` | `"gcc:14-bookworm"` | Docker image used by `CToolchainAdapter` when `CONTROL_PLANE_DOCKER_TOOLCHAIN=true` |
| `CONTROL_PLANE_CPP_IMAGE` | `"gcc:14-bookworm"` | Docker image used by `CppToolchainAdapter` when `CONTROL_PLANE_DOCKER_TOOLCHAIN=true` |
| `CONTROL_PLANE_BASH_IMAGE` | `"debian:bookworm-slim"` | Docker image used by `BashToolchainAdapter` when `CONTROL_PLANE_DOCKER_TOOLCHAIN=true` |
| `CONTROL_PLANE_PERL_IMAGE` | `"perl:5.40-slim"` | Docker image used by `PerlToolchainAdapter` when `CONTROL_PLANE_DOCKER_TOOLCHAIN=true` |

---

## 2. Hard-Ceiling Policies (`ADR-015`: `YAML > Neo4j`)

Platform guardrails live in GitOps-managed YAML and act as an immutable **Hard Ceiling**. Additive rules stored in Neo4j (`Policy`, `Rule`, `Guardrail`) can tighten restrictions further, **never** loosen YAML denials or raise YAML budgets.

### `config/runtime_policies.yaml`
Controls delegation, iteration bounds, memory safety, and runtime availability:
- `require_programmatic_runtime: true` & `forbid_ide_surface_automation: true`
- `always_fallback_to_adk_native: true`
- `deny_unvalidated_lessons: true`
- `max_depth: 2`, `max_children_per_parent: 3`, `max_total_agents_per_task: 12`
- `max_review_fix_iterations: 3`
- `max_parallel_invocations: 4`, `max_concurrent_high_reasoning: 2`
- `max_tool_calls_per_child: 25`, `max_child_wall_time_seconds: 480`, `child_spawn_budget_fraction: 0.35`
- `compaction_trigger_ratio: 0.80`
- `denied_runtimes: []` (add runtime IDs such as `["codex"]` to block routing globally)

### `config/tool_policies.yaml`
Controls tool sandboxing, branch protection, and capability precedence:
- `denied_capabilities` & `denied_tools` — globally forbidden capabilities/tools.
- `duplicate_tool_precedence: [injected_provider, runtime_native]` — injected Control Plane `ToolProvider`s win over external runtime built-ins (`ToolPolicyEngine`).
- `require_idempotency_key_for_mutating_tools: true` — enforces idempotency keys on `code_write`, `git_commit`, `deploy_release`, `rollback_release`.
- `protected_branches: [main, master]` — passed directly into `LocalBranchWorkspace` so mutations on protected branches fail fast.
- `forbidden_command_patterns` — regex deny-list enforced by `LocalBranchWorkspace.run_command()` (blocks destructive `rm -rf /`, `git push --force`, `git reset --hard`, `curl ... | bash`, `sudo`, `chmod 777`).

---

## 3. Extending Tools & Integrating MCP Servers (`src/control_plane/tools/`)

`EffectiveCapabilities = (RuntimeNative U InjectedToolProviders) - PolicyDenied`.

Per `ADR-009`, external integrations and MCP servers enter strictly as **Agent-to-Tool** `ToolProvider` implementations (never Agent-to-Agent state owners). Every provider implements the `ToolProvider` protocol (`src/control_plane/tools/contracts.py`):

```python
from typing import Any
from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult

class CustomSecurityScannerProvider:
    def provider_id(self) -> str:
        return "custom_security_scanner"

    def health(self) -> ProviderHealth:
        return ProviderHealth(provider_id=self.provider_id(), healthy=True)

    def capabilities(self) -> set[Capability]:
        return {Capability.STATIC_ANALYSIS}

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        if profile not in {AgentProfileName.QA, AgentProfileName.REVIEWER}:
            return []
        return [
            ToolDefinition(
                name="scan_dependencies",
                canonical_name="scan_dependencies",
                capability=Capability.STATIC_ANALYSIS,
                description="Run dependency vulnerability scan inside the task workspace.",
                mutating=False,
            )
        ]

    def execute(
        self, tool_name: str, typed_input: dict[str, Any], context: ToolExecutionContext
    ) -> ToolResult:
        return ToolResult(
            tool=tool_name,
            status="ok",
            summary="No known CVEs found.",
            structured={"passed": True, "findings": []},
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False, reason="sync scan")
```

Wire custom providers (or an MCP tool bridge wrapping an MCP client) directly into `Supervisor`:

```python
supervisor = Supervisor(
    pg_store=pg,
    neo4j_provider=neo4j_provider,
    retrieval_api=retrieval_api,
    artifact_store=minio,
    extra_tool_providers=[CustomSecurityScannerProvider()],
)
```

`ToolRegistry` automatically handles policy checks (`ToolPolicyEngine`), idempotency key validation, `UsageTelemetry` counting, and >4 KB raw payload offloading to MinIO while keeping small control keys (`passed`, `has_changes`, `commit_sha`, etc.) inline.

---

## 4. Extending Programmatic External Runtimes (`src/control_plane/runtimes/`)

`ADR-005` permits external coding runtimes **only** via programmatic SDK/CLI/ACP interfaces (`AntigravityRuntime`, `CopilotRuntime`, `ClaudeCodeRuntime`, `CodexRuntime` inheriting from `ProgrammaticAdapterBase`).

To connect a new programmatic runtime:
1. Subclass `ProgrammaticAdapterBase` (`src/control_plane/runtimes/adapters/base_programmatic.py`) or implement the `WorkerRuntime` protocol (`src/control_plane/runtimes/contracts.py`):
   - `runtime_id()`, `health()` (`is_programmatic=True` required), `capabilities()`, `execute()`, `resume()`, `cancel()`.
2. Pass it via `external_runtimes={"my_runtime": MyRuntime(...)}` when constructing `Supervisor`.
3. Add `"my_runtime"` to `ordered_candidates` in the desired `config/profiles/<role>.yaml` files.
4. Keep `adk_native` as fallback unless `always_fallback_to_adk_native` is explicitly changed.

---

## 5. Customizing Cypher Retrieval Templates, Graph Tools & Memory Governance

- **Closed Cypher Templates (`ADR-011`):** Agents never issue free-form Cypher. Built-in templates in `src/control_plane/retrieval/cypher_templates.py` include `VECTOR_LESSON_SEARCH`, `FULLTEXT_KNOWLEDGE_SEARCH`, `RESOLVE_TOPOLOGY_ENTITIES`, `BOUNDED_SUBGRAPH_FETCH`, `ACTIVE_RULES_AND_PROCEDURES`, `LINKED_EXPERIENCE_FOR_PROCEDURES`, `DIRECTIONAL_DEPENDENTS`, `DIRECTIONAL_DEPENDENCIES`, and `AFFECTED_TESTS`. New graph read patterns must be added as `QueryTemplateId` entries with explicit parameterized filters:
  - `n.org = $org` (strict tenant isolation),
  - `($repository IS NULL OR ...)` (repository isolation),
  - `n.scope_type IN $allowed_scopes`,
  - `n.status IN $allowed_statuses`,
  - `coalesce(n.binding_valid, true) = true` (Binding Gate protection).
- **`CodeGraphToolProvider` (`IMP-GRA-02`, `src/control_plane/tools/providers/code_graph.py`):** Exposes `graph_explore` and `graph_impact` under existing `Capability.CODE_READ`, returning compact UTF-8 `<= 3500`-byte payloads with live-disk snippets read strictly through `ExecutionWorkspace` (never stored in Neo4j). Controlled by standard `tool_policies.yaml` Hard Ceiling rules (`denied_tools: ["graph_explore"]` or `denied_capabilities: ["code_read"]`).
- **Memory Promotion Strictness (`src/control_plane/memory/policy.py`):** Tune `MemoryPolicy(deny_unvalidated_lessons=True, min_confidence=0.6)` if you require higher/lower confidence thresholds before QA-unconfirmed `MemoryCandidate`s are retained as `CANDIDATE` vs `CORROBORATED` / `VALIDATED`.

---

## 6. Polyglot Toolchains, Topology Extractors & Greenfield Bootstrap (`ADR-019`, `V1.1`–`V1.3`)

- **Toolchain Selection & Docker Container Isolation (`src/control_plane/tools/toolchains/`):** `ShellBuildTestToolProvider` delegates `install_dependencies`, `run_build`, `run_unit_tests`, and `run_static_analysis` to `ToolchainRegistry`. Every built-in adapter executes strictly via `workspace.run_argv` (`shell=False`), validates `workspace.resolve_path(target)` against path-jail traversal, and supports non-root container isolation (`CONTROL_PLANE_DOCKER_TOOLCHAIN=true` via `docker_runner.py`):
  - `PythonToolchainAdapter` (`toolchain="python"`, alias `"py"`): `.venv/bin/python` preference, AST syntax compile check, `pytest`, and `ruff` / AST fallback.
  - `TypeScriptToolchainAdapter` (`toolchain="typescript"`, aliases `"tizen"`, `"ts"`, `"node"`; image `CONTROL_PLANE_NODE_IMAGE`): `tsc --noEmit`, Vitest/Jest/`npm test`, ESLint/`tsc` fallback, `npm ci`/`npm install`, plus Tizen `config.xml` XML check and optional `tizen build-web`.
  - `RustToolchainAdapter` (`toolchain="rust"`, aliases `"rs"`, `"cargo"`; image `CONTROL_PLANE_RUST_IMAGE` with `CARGO_HOME=/tmp/cargo`): skips `cargo fetch` cleanly when `Cargo.toml` declares zero external dependencies, builds with `cargo build --all-targets`, tests via `cargo test` (or `cargo test --test <stem>`), and runs `cargo clippy --all-targets -- -D warnings` with `cargo check --all-targets` fallback.
  - `CToolchainAdapter` (`toolchain="c"`; image `CONTROL_PLANE_C_IMAGE`) and `CppToolchainAdapter` (`toolchain="cpp"`, aliases `"c++"`, `"cxx"`, `"cmake"`; image `CONTROL_PLANE_CPP_IMAGE`): support `CMakeLists.txt` (`cmake`/`ctest`), `Makefile` (`make`), and zero-config direct `gcc` (`-std=c11`) / `g++` (`-std=c++20`) builds & test runners staged under `.control-plane-build/`, plus `cppcheck` or `-fsyntax-only -Wall -Wextra -Werror` static analysis.
  - `BashToolchainAdapter` (`toolchain="bash"`, aliases `"sh"`, `"shell"`; image `CONTROL_PLANE_BASH_IMAGE`): `bash -n` syntax builds, `bats` or `bash <test_script.sh>` test execution, and `shellcheck` with `bash -n` fallback.
  - `PerlToolchainAdapter` (`toolchain="perl"`, alias `"pl"`; image `CONTROL_PLANE_PERL_IMAGE`): optional `cpanm --installdeps --notest .`, `perl -Ilib -c` compile checks, `prove -l` or `perl -Ilib <test.t>` unit tests, and `perlcritic` with `perl -Ilib -Mstrict -Mwarnings -c` fallback.
  - Set `RepositoryRef(toolchain="rust" | "cpp" | "c" | "bash" | "perl" | "typescript" | "tizen" | "python", ...)` to override manifest/extension auto-detection, or register custom `ToolchainAdapter` implementations in `ToolchainRegistry`.
- **Topology Extractors & Manifest Dependencies (`src/control_plane/memory/extractors/`, `topology_sync.py`):** `TopologySyncWorker` runs all matching `TopologyExtractor` plugins in `TopologyExtractorRegistry`:
  - `PythonTopologyExtractor` (`extractor_id="python"`), `TypeScriptTopologyExtractor` (`extractor_id="typescript"`), and `TreeSitterTopologyExtractor` (`extractor_id="treesitter_polyglot"`, covering `rust`, `c`, `cpp`, `bash`, and `perl` `Component`, `Module`, `Interface`, `Test`, `DEPENDS_ON`, and `TESTED_BY` subgraphs, including inline Rust `#[cfg(test)]`/`#[test]` modules and paired C/C++ headers).
  - **Optional Compiler-Verified SCIP Layer (`IMP-GRA-03`, `ScipTopologyExtractor`):** Strictly opt-in (`scip_index_path` on `TopologySyncWorker.sync_repository(...)` or `control-plane topology sync --scip-index <path>`), requiring zero mandatory runtime dependencies. Reads `.scip.json`/`.json` directly, binary `.scip` via `scip` CLI (`shell=False`), or optional `scip_pb2`; rejects path traversal/absolute paths; scopes `local *` symbols per file; tolerates missing `SymbolInformation`; merges non-destructively onto baseline AST/TS/Tree-sitter nodes; and enriches colliding edges via `_dedupe_edges` with `extractor="scip"` and `precision="compiler_verified"`.
  - Manifest dependency nodes (`Repository -DEPENDS_ON-> Dependency`) are extracted automatically from `pyproject.toml`, `package.json`, `Cargo.toml`, `CMakeLists.txt` (`find_package`), `vcpkg.json`, and `cpanfile`.
- **Greenfield Repositories:** `RepositoryRef.bootstrap_if_empty` defaults to `True`, allowing `LocalBranchWorkspace` to initialize an empty directory (or unborn Git repo) on `base_branch` with an anchor commit before isolating edits on `agent/task-<task_id>`. Directories containing nested `.git` child repositories (umbrella workspaces) are strictly rejected (`.control-plane-build`, `CMakeFiles`, and `target` build directories are excluded from workspace file listings).

---

## 7. Universal MCP Bridge, Declarative Deployments & Living Skills (`ADR-020`)

- **MCP Servers (`config/mcp_servers.yaml`, `src/control_plane/tools/providers/mcp_bridge.py`):** Declare `stdio` or `http` MCP servers declaratively. Enabled servers are wrapped by `McpToolProvider` and automatically subject to `ToolRegistry` YAML Hard Ceiling denials, `idempotency_key` checks, and `>4KB` MinIO offloading.
- **Declarative Niche CLIs (`<workspace>/deploy/targets.yaml`, `src/control_plane/tools/providers/declarative_deploy.py`):** Define per-environment `deploy`, `verify_version`, and `rollback` commands strictly as `argv` arrays (`shell=False`) using `${VAR}` placeholders resolved from a validated `LocalBindingManifest`. Unresolved placeholders raise `BindingValidationError`; timeouts or ambiguous exit codes return `DeploymentResultStatus.UNKNOWN` so `Supervisor` triggers `verify_target_version` before retrying.
- **Living Neo4j Skills (`config/skills/*.yaml`, `src/control_plane/memory/skill_registry.py`):** Register reusable engineering/deploy workflows as versioned `Procedure` nodes (`MemoryType.PROCEDURE`) gated by `LocalBindingManifest` (`PARAMETER`, `TOOL_CAPABILITY`, `NEO4J_ENTITY`), attach execution `Lesson`s via `APPLIES_TO`, and track automation promotion (`skill_procedure -> deterministic_script -> ci_enforced`).

---

## 8. Declarative Quality Gates & Reviewer Traceability

- **Repository Quality Gates (`.control-plane/quality_gates.yaml`, `src/control_plane/tools/quality_gates.py`):** Keep platform-specific or domain-specific static checks out of core Control Plane Python code by declaring rules inside the target repository:
  - Supported rule kinds: `json_assert` (supports JSONC comments in `tsconfig.json`), `forbidden_regex`, `required_regex`, and `file_exists`.
  - `ShellBuildTestToolProvider.run_static_analysis` automatically runs any detected `.control-plane/quality_gates.yaml` after the language toolchain linter/typechecker and emits exact `file_path:line` `FindingItem`s on failure.
  - Ready-to-copy example for Tizen 6.5 / Chromium 85 targets: `config/quality_gates/tizen_chromium85.example.yaml`.
- **Reviewer Criteria Traceability (`src/control_plane/runtimes/review_gates.py`):** In live LLM mode, Reviewer must output a `criteria_results` array (`[{"criterion": ..., "status": "PASS|FAIL", "evidence": "..."}]`) mapping every entry in `acceptance_criteria` to concrete file/test evidence (and rejecting missing boundary/negative edge-case unit tests). Omitted, incomplete, unevidenced, or failing criteria deterministically force `Verdict.CHANGES_REQUESTED`.

---

## 9. Built-In Schema Contracts, `SKILL.md` Progressive Disclosure & In-Turn Efficiency (`V1.2`)

- **Built-In Schema Contracts (`src/control_plane/memory/builtin_contracts.py`):** When task objectives or repository paths touch `deploy/targets.yaml` or `.control-plane/quality_gates.yaml`, `ContextComposer` and `EpicPlanner` deterministically prepend canonical contract `Rule` entries (`DeployTargetsFile` / `QualityGatesFile`) so agents never guess `extra="forbid"` keys.
- **Markdown `SKILL.md` Importer (`src/control_plane/memory/skill_importer.py`):** External/community `SKILL.md` folders (frontmatter `name`, `description`, `required_bindings` plus sibling `scripts/` and `references/`) can be imported via `python -m control_plane.cli skill import <path-to-SKILL.md> [--repo <name>]`. Only a compact summary enters Neo4j (`MemoryType.PROCEDURE` gated by `ADR-017` `LocalBindingManifest`), while full instructions and scripts live in MinIO and can be read incrementally via the `ContextPack`-allowlisted `read_artifact` tool (`tools/providers/artifact_reader.py`).
- **Tool Ergonomics & Sliding-Window Compaction:** Self-bounded tools (`code_read(start_line, end_line)`, `code_search`, `read_artifact`, plus `code_edit`) keep agent navigation concise without triggering `ToolRegistry`'s 256-char offload cliff, while `compact_adk_llm_request` (`before_model_callback`) trims stale `FunctionResponse` payloads older than the latest 4 tool calls.
