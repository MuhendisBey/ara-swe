"""Unit tests for Reviewer criteria traceability and Declarative Quality Gates."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from control_plane.domain.enums import AgentProfileName, ResumeMode, Verdict, WorkflowState
from control_plane.runtimes.adk_native import ADKNativeRuntime, _build_role_instruction
from control_plane.runtimes.contracts import ContextPack
from control_plane.tools.contracts import ToolExecutionContext, ToolResult
from control_plane.tools.providers.shell_build_test import ShellBuildTestToolProvider
from control_plane.tools.quality_gates import evaluate_workspace_quality_gates
from control_plane.tools.workspace import LocalBranchWorkspace


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "init",
        ],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


def _reviewer_ctx(criteria: list[str] | None = None) -> ContextPack:
    return ContextPack(
        task_id="qg-rev-1",
        correlation_id="corr-qg-1",
        target_profile=AgentProfileName.REVIEWER,
        workflow_state=WorkflowState.REVIEWING,
        objective="Implement feature with boundary checks",
        acceptance_criteria=criteria if criteria is not None else [],
        repository_path="/tmp/repo",
        branch_name="agent/task-qg-rev-1",
        changed_files=["src/app.py", "tests/test_app.py"],
    )


def _reviewer_tools() -> list[ToolResult]:
    return [
        ToolResult(
            tool="git_status",
            status="ok",
            summary="on task branch",
            structured={"branch_name": "agent/task-qg-rev-1"},
        ),
        ToolResult(
            tool="git_diff",
            status="ok",
            summary="diff ok",
            structured={"has_changes": True, "diff": "+def fn(): pass"},
        ),
    ]


def test_reviewer_instruction_requires_criteria_results_and_boundary_tests() -> None:
    ctx = _reviewer_ctx(["Reject empty URLs", "Support max 8 tabs"])
    instr = _build_role_instruction(AgentProfileName.REVIEWER, ctx, "tests")
    assert "criteria_results" in instr
    assert '"evidence"' in instr
    assert "boundary or negative edge-case" in instr


def test_live_reviewer_criteria_traceability_gates() -> None:
    criteria = ["Reject empty URLs", "Enforce max tab limit"]
    ctx = _reviewer_ctx(criteria)

    # 1. Valid PASS with concrete evidence for every criterion -> APPROVE
    ok_payload = (
        '{"summary": "All criteria verified", "verdict": "APPROVE", '
        '"criteria_results": ['
        '{"criterion": "Reject empty URLs", "status": "PASS", "evidence": "tests/test_app.py::test_empty_url"}, '
        '{"criterion": "Enforce max tab limit", "status": "PASS", "evidence": "tests/test_app.py::test_max_tabs"}'
        '], "findings": []}'
    )
    res_ok = ADKNativeRuntime._synthesize_agent_result(
        invocation_id="inv-ok",
        session_id="sess-ok",
        profile=AgentProfileName.REVIEWER,
        resume_mode=ResumeMode.COLD,
        context_pack=ctx,
        tool_results=_reviewer_tools(),
        artifact_refs=[],
        final_text=ok_payload,
        tokens_used=120,
        duration_ms=10,
        is_live_llm=True,
    )
    assert res_ok.verdict == Verdict.APPROVE
    assert res_ok.findings == []

    # 2. Criterion marked FAIL even with verdict=APPROVE -> CHANGES_REQUESTED
    fail_item_payload = (
        '{"summary": "Mostly fine", "verdict": "APPROVE", '
        '"criteria_results": ['
        '{"criterion": "Reject empty URLs", "status": "PASS", "evidence": "tests/test_app.py"}, '
        '{"criterion": "Enforce max tab limit", "status": "FAIL", "evidence": "Missing boundary unit test"}'
        '], "findings": []}'
    )
    res_fail = ADKNativeRuntime._synthesize_agent_result(
        invocation_id="inv-fail",
        session_id="sess-fail",
        profile=AgentProfileName.REVIEWER,
        resume_mode=ResumeMode.COLD,
        context_pack=ctx,
        tool_results=_reviewer_tools(),
        artifact_refs=[],
        final_text=fail_item_payload,
        tokens_used=120,
        duration_ms=10,
        is_live_llm=True,
    )
    assert res_fail.verdict == Verdict.CHANGES_REQUESTED
    assert any("Enforce max tab limit" in f.summary for f in res_fail.findings)

    # 3. Missing / empty criteria_results -> CHANGES_REQUESTED
    for payload in [
        '{"summary": "Approved", "verdict": "APPROVE", "findings": []}',
        '{"summary": "Approved", "verdict": "APPROVE", "criteria_results": [], "findings": []}',
    ]:
        res_missing = ADKNativeRuntime._synthesize_agent_result(
            invocation_id="inv-miss",
            session_id="sess-miss",
            profile=AgentProfileName.REVIEWER,
            resume_mode=ResumeMode.COLD,
            context_pack=ctx,
            tool_results=_reviewer_tools(),
            artifact_refs=[],
            final_text=payload,
            tokens_used=90,
            duration_ms=8,
            is_live_llm=True,
        )
        assert res_missing.verdict == Verdict.CHANGES_REQUESTED
        assert any("criteria_results" in f.summary for f in res_missing.findings)

    # 4. Incomplete coverage or missing evidence -> CHANGES_REQUESTED
    partial_payload = (
        '{"summary": "Approved", "verdict": "APPROVE", '
        '"criteria_results": [{"criterion": "Reject empty URLs", "status": "PASS", "evidence": ""}], '
        '"findings": []}'
    )
    res_partial = ADKNativeRuntime._synthesize_agent_result(
        invocation_id="inv-part",
        session_id="sess-part",
        profile=AgentProfileName.REVIEWER,
        resume_mode=ResumeMode.COLD,
        context_pack=ctx,
        tool_results=_reviewer_tools(),
        artifact_refs=[],
        final_text=partial_payload,
        tokens_used=90,
        duration_ms=8,
        is_live_llm=True,
    )
    assert res_partial.verdict == Verdict.CHANGES_REQUESTED
    assert any("without file/test evidence" in f.summary for f in res_partial.findings)
    assert any("1/2" in f.summary for f in res_partial.findings)

    # 5. Deterministic mode (is_live_llm=False) remains intact without criteria_results
    res_det = ADKNativeRuntime._synthesize_agent_result(
        invocation_id="inv-det",
        session_id="sess-det",
        profile=AgentProfileName.REVIEWER,
        resume_mode=ResumeMode.COLD,
        context_pack=ctx,
        tool_results=_reviewer_tools(),
        artifact_refs=[],
        final_text='{"summary": "Deterministic approve", "verdict": "APPROVE", "findings": []}',
        tokens_used=50,
        duration_ms=5,
        is_live_llm=False,
    )
    assert res_det.verdict == Verdict.APPROVE


def test_declarative_quality_gate_tizen_example_template_pass_and_fail(tmp_path: Path) -> None:
    repo = tmp_path / "tizen_app"
    (repo / "src").mkdir(parents=True)
    (repo / ".control-plane").mkdir(parents=True)
    template = (
        Path(__file__).resolve().parents[2]
        / "config"
        / "quality_gates"
        / "tizen_chromium85.example.yaml"
    )
    shutil.copyfile(template, repo / ".control-plane" / "quality_gates.yaml")

    # Compliant workspace with JSONC comments, trailing comma, CSS hex color, and comment-only match
    (repo / "tsconfig.json").write_text(
        '{\n  // Target Chromium 85\n  "compilerOptions": {\n    "target": "es2019",\n    "strict": true,\n  }\n}\n',
        encoding="utf-8",
    )
    (repo / "src" / "main.ts").write_text(
        '// structuredClone(x) should be ignored inside line comments\nexport const ok: number = 1;\n',
        encoding="utf-8",
    )
    (repo / "src" / "app.css").write_text(
        "#app { color: #ffffff; background: rgba(0, 0, 0, 0.9); }\n",
        encoding="utf-8",
    )
    _init_git_repo(repo)
    ws = LocalBranchWorkspace(repo, task_id="qg-tizen-1", base_branch="main")

    ok_report = evaluate_workspace_quality_gates(ws)
    assert ok_report is not None
    assert ok_report.passed is True
    assert ok_report.rules_evaluated == 5
    assert ok_report.violations == []

    # Introduce violations across tsconfig, TS, CSS, and dist/index.html
    ws.write_text(
        "tsconfig.json",
        '{"compilerOptions": {"target": "ES2022", "strict": false}}',
    )
    ws.write_text(
        "src/main.ts",
        "export function cloneIt(x: unknown) {\n  return structuredClone(x);\n}\nconst a = [1].at(-1);\n",
    )
    ws.write_text(
        "src/app.css",
        ".panel {\n  backdrop-filter: blur(8px);\n}\n",
    )
    ws.write_text(
        "dist/index.html",
        '<!doctype html><html><script type="module" src="/app.js"></script></html>\n',
    )

    bad_report = evaluate_workspace_quality_gates(ws)
    assert bad_report is not None
    assert bad_report.passed is False
    by_rule = {(v.rule_id, v.file_path, v.line) for v in bad_report.violations}
    assert ("tsconfig-target-es2019", "tsconfig.json", 1) in by_rule
    assert ("tsconfig-strict-true", "tsconfig.json", 1) in by_rule
    assert ("no-post-chromium85-js-apis", "src/main.ts", 2) in by_rule
    assert ("no-post-chromium85-js-apis", "src/main.ts", 4) in by_rule
    assert ("no-css-backdrop-filter", "src/app.css", 2) in by_rule
    assert ("no-module-script-in-dist", "dist/index.html", 1) in by_rule


def test_declarative_quality_gate_blocks_path_traversal_and_wires_into_static_analysis(
    tmp_path: Path,
) -> None:
    # Language-agnostic Python workspace proving DeclarativeQualityGate has zero Tizen lock-in
    repo = tmp_path / "py_service"
    (repo / "src" / "svc").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / ".control-plane").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "svc"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "src" / "svc" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "svc" / "handler.py").write_text(
        "def run(expr: str) -> object:\n    return eval(expr)\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_handler.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (repo / ".control-plane" / "quality_gates.yaml").write_text(
        """version: "1"
gates:
  - id: no-eval
    kind: forbidden_regex
    glob: "src/**/*.py"
    pattern: "\\\\beval\\\\("
    ignore_line_comments: true
    message: eval() is forbidden in service code.
  - id: require-traversal-guard
    kind: json_assert
    file: "../outside.json"
    field: "a"
    equals: 1
""",
        encoding="utf-8",
    )
    _init_git_repo(repo)
    ws = LocalBranchWorkspace(repo, task_id="qg-py-1", base_branch="main")

    provider = ShellBuildTestToolProvider(workspace=ws)
    ctx = ToolExecutionContext(
        task_id="qg-py-1",
        correlation_id="corr-py-1",
        actor_profile=AgentProfileName.QA,
        idempotency_key="idemp-qg-py-1",
        workspace_branch="agent/task-qg-py-1",
    )
    tr = provider.execute("run_static_analysis", {}, ctx)
    assert tr.status == "error"
    assert tr.exit_code == 1
    assert tr.structured["passed"] is False
    violations = tr.structured["quality_gates"]["violations"]
    assert any(v["rule_id"] == "no-eval" and v["file_path"] == "src/svc/handler.py" and v["line"] == 2 for v in violations)
    assert any(v["rule_id"] == "require-traversal-guard" and "traversal" in v["message"].lower() for v in violations)

    # Verify ADKNativeRuntime surfaces pinpoint file_path & line findings to QA / Developer
    qa_ctx = ContextPack(
        task_id="qg-py-1",
        correlation_id="corr-py-1",
        target_profile=AgentProfileName.QA,
        workflow_state=WorkflowState.QA_VALIDATING,
        objective="Check static analysis",
        repository_path=str(repo),
        branch_name="agent/task-qg-py-1",
    )
    qa_res = ADKNativeRuntime._synthesize_agent_result(
        invocation_id="inv-qa-qg",
        session_id="sess-qa-qg",
        profile=AgentProfileName.QA,
        resume_mode=ResumeMode.COLD,
        context_pack=qa_ctx,
        tool_results=[tr],
        artifact_refs=[],
        final_text='{"summary": "Claimed pass", "verdict": "PASS"}',
        tokens_used=80,
        duration_ms=10,
        is_live_llm=True,
    )
    assert qa_res.verdict == Verdict.FAIL
    assert any(
        f.file_path == "src/svc/handler.py" and f.line == 2 and "[no-eval]" in f.summary
        for f in qa_res.findings
    )


def test_agent_result_records_model_used_and_escalation() -> None:
    res = ADKNativeRuntime._synthesize_agent_result(
        invocation_id="inv-mod",
        session_id="sess-mod",
        profile=AgentProfileName.DEVELOPER,
        resume_mode=ResumeMode.COLD,
        context_pack=_reviewer_ctx(),
        tool_results=[],
        artifact_refs=[],
        final_text='{"summary": "Done"}',
        tokens_used=42,
        duration_ms=7,
        is_live_llm=True,
        model_used="gemini-4-carbon",
        model_escalated=True,
    )
    assert res.model_used == "gemini-4-carbon"
    assert res.model_escalated is True

    default_res = ADKNativeRuntime._synthesize_agent_result(
        invocation_id="inv-def",
        session_id="sess-def",
        profile=AgentProfileName.DEVELOPER,
        resume_mode=ResumeMode.COLD,
        context_pack=_reviewer_ctx(),
        tool_results=[],
        artifact_refs=[],
        final_text='{"summary": "Done"}',
        tokens_used=10,
        duration_ms=2,
    )
    assert default_res.model_used is None
    assert default_res.model_escalated is False
