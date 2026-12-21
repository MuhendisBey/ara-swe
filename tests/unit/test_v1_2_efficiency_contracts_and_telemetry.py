"""Unit tests for Control Plane V1.2 Efficiency, Tool Ergonomics, Contracts & Context Pack."""

from __future__ import annotations

import yaml
from google.adk.models import LlmRequest
from google.genai import types

from control_plane.context.context_builder import ContextComposer
from control_plane.domain import (
    AgentProfileName,
    FindingItem,
    RepositoryRef,
    TaskIdentity,
    TaskImplementation,
    TaskQA,
    TaskRequest,
    TaskState,
    Verdict,
)
from control_plane.domain.messages import InvocationBudget
from control_plane.memory.builtin_contracts import (
    BUILTIN_DEPLOY_TARGETS_EXAMPLE_YAML,
    BUILTIN_QUALITY_GATES_EXAMPLE_YAML,
    match_builtin_contract_hits,
)
from control_plane.runtimes.adk_native import (
    ADKNativeRuntime,
    _build_role_instruction,
    compact_adk_llm_request,
)
from control_plane.runtimes.contracts import ContextPack
from control_plane.tools.contracts import ToolExecutionContext
from control_plane.tools.policy import ToolPolicyEngine
from control_plane.tools.providers.artifact_reader import ArtifactReadToolProvider
from control_plane.tools.providers.declarative_deploy import DeployTargetsFile
from control_plane.tools.providers.filesystem import FilesystemToolProvider
from control_plane.tools.quality_gates import QualityGatesFile
from control_plane.tools.registry import ToolRegistry
from control_plane.tools.workspace import LocalBranchWorkspace


def test_compact_adk_llm_request_preserves_recent_4_and_ids() -> None:
    contents: list[types.Content] = []
    for idx in range(6):
        fr_id = f"call-{idx}"
        big_text = (f"line-{idx} " * 400).strip()
        contents.append(
            types.Content(
                role="model",
                parts=[types.Part(function_call=types.FunctionCall(id=fr_id, name="code_read", args={"path": f"f{idx}.ts"}))],
            )
        )
        contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=fr_id,
                            name="code_read",
                            response={
                                "status": "ok",
                                "summary": f"Read f{idx}.ts",
                                "structured": {"path": f"f{idx}.ts", "content": big_text},
                                "artifact_refs": [{"artifact_id": f"art-{idx}", "uri": f"s3://bucket/tasks/t1/{idx}.txt"}],
                            },
                        )
                    )
                ],
            )
        )

    req = LlmRequest(contents=contents)
    compacted = compact_adk_llm_request(req, keep_recent_tool_responses=4, char_threshold=1500)
    assert compacted == 2

    fr_parts = [
        p.function_response
        for c in req.contents
        for p in (c.parts or [])
        if p.function_response is not None
    ]
    assert len(fr_parts) == 6
    # Older 2 compacted while strictly preserving id/name and artifact_refs
    for idx in range(2):
        fr = fr_parts[idx]
        assert fr.id == f"call-{idx}"
        assert fr.name == "code_read"
        assert fr.response["_compacted_in_turn"] is True
        assert "head_excerpt" in fr.response
        assert "tail_excerpt" in fr.response
        assert fr.response["artifact_refs"][0]["artifact_id"] == f"art-{idx}"
    # Most recent 4 preserved verbatim
    for idx in range(2, 6):
        assert "_compacted_in_turn" not in fr_parts[idx].response


def test_filesystem_windowed_read_search_edit_and_unbounded_offload_preserved(tmp_path) -> None:
    repo = tmp_path / "ergonomics-repo"
    ws = LocalBranchWorkspace(repo, task_id="v12-erg", bootstrap_if_empty=True)
    big_lines = [f"export const LINE_{i} = {i};" for i in range(1, 501)]
    ws.write_text("src/big.ts", "\n".join(big_lines) + "\n")

    class _FakeMinio:
        bucket = "test-bucket"

        def put_artifact(self, *, task_id: str, name: str, content: str | bytes, **_kw):
            from control_plane.domain.artifacts import ArtifactRef

            return ArtifactRef(
                artifact_id=f"art-{name}",
                uri=f"s3://test-bucket/tasks/{task_id}/{name}",
                sha256="0" * 64,
                size_bytes=len(content),
                summary=name,
            )

    reg = ToolRegistry(ToolPolicyEngine(), artifact_store=_FakeMinio(), large_output_threshold_bytes=4096)
    reg.register_provider(FilesystemToolProvider(ws, _FakeMinio()))
    ctx = ToolExecutionContext(
        task_id="v12-erg",
        correlation_id="corr-v12-erg",
        actor_profile=AgentProfileName.DEVELOPER,
        idempotency_key="v12-erg:1",
    )

    # 1. code_read with >4KB content is NOT blinded to 256 chars because self_bounded_output=True
    r1 = reg.execute("code_read", {"path": "src/big.ts", "start_line": 120, "end_line": 135}, ctx)
    assert r1.status == "ok"
    assert "offloaded" not in r1.structured
    assert r1.structured["start_line"] == 120
    assert r1.structured["end_line"] == 135
    assert r1.structured["total_lines"] == 500
    assert r1.structured["truncated"] is True
    assert r1.structured["next_start_line"] == 136
    assert "export const LINE_120 = 120;" in r1.structured["content"]
    assert "export const LINE_135 = 135;" in r1.structured["content"]

    # 2. code_search locates symbol in 1 call
    s1 = reg.execute("code_search", {"pattern": r"LINE_250\s*=", "file_glob": "*.ts"}, ctx)
    assert s1.status == "ok"
    assert len(s1.structured["matches"]) == 1
    assert s1.structured["matches"][0]["file_path"] == "src/big.ts"
    assert s1.structured["matches"][0]["line"] == 250

    # 3. code_edit replaces uniquely and fails closed on missing or ambiguous targets
    e_ok = reg.execute(
        "code_edit",
        {
            "path": "src/big.ts",
            "target": "export const LINE_250 = 250;",
            "replacement": "export const LINE_250 = 999;",
        },
        ctx,
    )
    assert e_ok.status == "ok"
    assert e_ok.structured["replacements"] == 1
    assert "export const LINE_250 = 999;" in ws.read_text("src/big.ts")

    e_missing = reg.execute(
        "code_edit",
        {"path": "src/big.ts", "target": "DOES_NOT_EXIST", "replacement": "X"},
        ctx,
    )
    assert e_missing.status == "error"

    e_ambig = reg.execute(
        "code_edit",
        {"path": "src/big.ts", "target": "export const LINE_", "replacement": "X"},
        ctx,
    )
    assert e_ambig.status == "error"
    assert "replace_all" in e_ambig.summary


def test_artifact_reader_allowlist_denies_unauthorized_and_slices_authorized() -> None:
    class _MemMinio:
        bucket = "test-bucket"

        class _Client:
            def __init__(self, objs: dict[str, bytes]) -> None:
                self._objs = objs

            def get_object(self, _bucket: str, obj_name: str):
                class _Resp:
                    def __init__(self, data: bytes) -> None:
                        self._data = data

                    def read(self) -> bytes:
                        return self._data

                    def close(self) -> None:
                        pass

                    def release_conn(self) -> None:
                        pass

                return _Resp(self._objs[obj_name])

        def __init__(self) -> None:
            self._client = self._Client(
                {
                    "tasks/skill-1/skill_SKILL.md": b"line1\nline2\nline3\nline4\n",
                    "tasks/secret-other-task/secret.txt": b"top-secret",
                }
            )

    provider = ArtifactReadToolProvider(_MemMinio())  # type: ignore[arg-type]
    provider.allow_uris(["s3://test-bucket/tasks/skill-1/skill_SKILL.md"])
    ctx = ToolExecutionContext(
        task_id="task-reader-1",
        correlation_id="corr-1",
        actor_profile=AgentProfileName.DEVELOPER,
    )

    denied = provider.execute(
        "read_artifact",
        {"uri": "s3://test-bucket/tasks/secret-other-task/secret.txt"},
        ctx,
    )
    assert denied.status == "denied"

    ok = provider.execute(
        "read_artifact",
        {"uri": "s3://test-bucket/tasks/skill-1/skill_SKILL.md", "start_line": 2, "end_line": 3},
        ctx,
    )
    assert ok.status == "ok"
    assert ok.structured["content"] == "line2\nline3"
    assert ok.structured["next_start_line"] == 4


def test_builtin_contracts_validate_against_pydantic_models_and_context_builder_delta(tmp_path) -> None:
    # Schema lock: built-in example YAMLs MUST validate cleanly against real Pydantic models
    DeployTargetsFile.model_validate(yaml.safe_load(BUILTIN_DEPLOY_TARGETS_EXAMPLE_YAML))
    QualityGatesFile.model_validate(yaml.safe_load(BUILTIN_QUALITY_GATES_EXAMPLE_YAML))

    hits = match_builtin_contract_hits(["Create deploy/targets.yaml and .control-plane/quality_gates.yaml"])
    assert len(hits) == 2
    assert all(not h.is_stale and h.authority_level == "ORG_CANONICAL" for h in hits)

    state = TaskState(
        identity=TaskIdentity(task_id="t-delta", correlation_id="c-delta", version=2),
        request=TaskRequest(
            objective="Implement deploy/targets.yaml",
            acceptance_criteria=["Targets validate cleanly", "Unit tests pass"],
            repository_ref=RepositoryRef(repo_name="demo", repo_path=str(tmp_path)),
        ),
        implementation=TaskImplementation(changed_files=["deploy/targets.yaml"]),
        qa=TaskQA(
            verdict=Verdict.FAIL,
            findings=[FindingItem(finding_id="f1", severity="error", summary="Missing version field", file_path="deploy/targets.yaml")],
        ),
    )
    pack = ContextComposer().compose(
        task_state=state,
        target_profile=AgentProfileName.DEVELOPER,
    )
    assert "retry_delta" in pack.extra
    assert pack.extra["retry_delta"]["is_retry"] is True
    assert pack.token_budget <= 36000
    assert any("deploy_targets_yaml" in str(h.provenance_refs) for h in pack.retrieved_knowledge)


async def test_adk_budget_warning_triggered_at_85_percent(tmp_path) -> None:
    ws = LocalBranchWorkspace(tmp_path / "warn-repo", task_id="v12-warn", bootstrap_if_empty=True)
    reg = ToolRegistry(ToolPolicyEngine())
    reg.register_provider(FilesystemToolProvider(ws))
    rt = ADKNativeRuntime(reg, llm_mode="deterministic")
    seen_warnings: list[str] = []

    def _capture(name: str, payload: dict):
        return {"status": "ok"}

    # Directly verify ADKNativeRuntime _exec_tool injects _budget_warning near limit
    rt._plan_deterministic_actions = lambda _p, _c: (  # type: ignore[method-assign]
        [("list_files", {"subdir": "."}) for _ in range(10)],
        {"summary": "Done"},
    )
    orig_execute = reg.execute

    def _wrapped_exec(*args, **kwargs):
        return orig_execute(*args, **kwargs)

    assert _wrapped_exec is not None
    assert _capture is not None

    ctx = ContextPack(
        task_id="v12-warn",
        correlation_id="corr-warn",
        target_profile=AgentProfileName.DEVELOPER,
        workflow_state=TaskState(
            identity=TaskIdentity(task_id="v12-warn", correlation_id="corr-warn"),
            request=TaskRequest(
                objective="Test budget warning",
                repository_ref=RepositoryRef(repo_name="warn-repo", repo_path=str(tmp_path / "warn-repo")),
            ),
        ).execution.current_state,
        objective="Test budget warning",
        repository_path=str(tmp_path / "warn-repo"),
        branch_name=ws.info().branch_name,
    )

    from google.adk.tools import FunctionTool

    captured_returns: list[dict] = []
    orig_build = rt._build_adk_tools

    def _spy_build(profile, exec_fn):
        def _spy_exec(name, payload):
            res = exec_fn(name, payload)
            captured_returns.append(res)
            if "_budget_warning" in res:
                seen_warnings.append(res["_budget_warning"])
            return res

        def list_files(subdir: str = "."):
            return _spy_exec("list_files", {"subdir": subdir})

        return [
            FunctionTool(list_files)
            if t.name == "list_files"
            else t
            for t in orig_build(profile, exec_fn)
        ]

    rt._build_adk_tools = _spy_build  # type: ignore[method-assign]
    await rt.invoke(
        AgentProfileName.DEVELOPER,
        ctx,
        InvocationBudget(max_tokens=20000, max_seconds=30, max_tool_calls=10),
    )
    assert len(captured_returns) == 10
    assert len(seen_warnings) >= 2
    assert "remaining" in seen_warnings[-1]


def test_code_read_wide_block_guidance_in_tool_and_role_instructions(tmp_path) -> None:
    ws = LocalBranchWorkspace(tmp_path / "guide-repo", task_id="v12-guide", bootstrap_if_empty=True)
    fs_provider = FilesystemToolProvider(ws)
    fs_code_read = next(t for t in fs_provider.tool_definitions(AgentProfileName.DEVELOPER) if t.name == "code_read")
    assert "150-300" in fs_code_read.description

    reg = ToolRegistry(ToolPolicyEngine())
    reg.register_provider(fs_provider)
    rt = ADKNativeRuntime(reg, llm_mode="deterministic")
    adk_tools = rt._build_adk_tools(AgentProfileName.DEVELOPER, lambda _n, _p: {"status": "ok"})
    adk_code_read = next(t for t in adk_tools if t.name == "code_read")
    adk_desc = getattr(adk_code_read, "description", "") or getattr(getattr(adk_code_read, "func", None), "__doc__", "")
    assert "150-300" in adk_desc

    base_ctx = ContextPack(
        task_id="v12-guide",
        correlation_id="corr-guide",
        target_profile=AgentProfileName.DEVELOPER,
        workflow_state=TaskState(
            identity=TaskIdentity(task_id="v12-guide", correlation_id="corr-guide"),
            request=TaskRequest(
                objective="Check guidance",
                repository_ref=RepositoryRef(repo_name="guide-repo", repo_path=str(tmp_path / "guide-repo")),
            ),
        ).execution.current_state,
        objective="Check guidance",
        repository_path=str(tmp_path / "guide-repo"),
        branch_name=ws.info().branch_name,
    )
    for prof in (AgentProfileName.DEVELOPER, AgentProfileName.REVIEWER, AgentProfileName.PLANNER):
        instr = _build_role_instruction(prof, base_ctx.model_copy(update={"target_profile": prof}), "tests")
        assert "150-300" in instr, f"Missing 150-300 guidance in {prof.value}"
