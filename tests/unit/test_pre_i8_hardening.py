"""Unit tests for Pre-I8 hardening: live LLM JSON/fail-closed parsing & workspace isolation."""

from __future__ import annotations

import subprocess
from pathlib import Path

from control_plane.domain.enums import AgentProfileName, ResumeMode, Verdict, WorkflowState
from control_plane.domain.messages import QACheckResult
from control_plane.runtimes.adk_native import ADKNativeRuntime, _strip_json_fences
from control_plane.runtimes.contracts import ContextPack
from control_plane.tools.contracts import ToolResult
from control_plane.tools.workspace import LocalBranchWorkspace


def _ctx(profile: AgentProfileName) -> ContextPack:
    return ContextPack(
        task_id="pre-i8-u1",
        correlation_id="corr-pre-i8",
        target_profile=profile,
        workflow_state=WorkflowState.REVIEWING if profile == AgentProfileName.REVIEWER else WorkflowState.QA_VALIDATING,
        objective="Pre-I8 test",
        repository_path="/tmp/repo",
        branch_name="agent/task-pre-i8-u1",
        changed_files=["src/mod.py"],
    )


def _reviewer_tools() -> list[ToolResult]:
    return [
        ToolResult(tool="git_status", status="ok", summary="on task branch", structured={"branch_name": "agent/task-pre-i8-u1"}),
        ToolResult(tool="git_diff", status="ok", summary="diff ok", structured={"has_changes": True, "diff": "+x"}),
    ]


def test_strip_json_fences_and_live_reviewer_fenced_json() -> None:
    fenced = '```json\n{"summary": "Looks good", "verdict": "APPROVE", "findings": []}\n```'
    assert _strip_json_fences(fenced).startswith("{")

    approved = ADKNativeRuntime._synthesize_agent_result(
        invocation_id="inv-1",
        session_id="sess-1",
        profile=AgentProfileName.REVIEWER,
        resume_mode=ResumeMode.COLD,
        context_pack=_ctx(AgentProfileName.REVIEWER),
        tool_results=_reviewer_tools(),
        artifact_refs=[],
        final_text=fenced,
        tokens_used=100,
        duration_ms=10,
        is_live_llm=True,
    )
    assert approved.verdict == Verdict.APPROVE
    assert approved.summary == "Looks good"

    fenced_cr = (
        "```json\n"
        '{"summary": "Needs fix", "verdict": "CHANGES_REQUESTED", '
        '"findings": [{"severity": "error", "summary": "Missing check", "file_path": "src/mod.py"}]}\n'
        "```"
    )
    rejected = ADKNativeRuntime._synthesize_agent_result(
        invocation_id="inv-2",
        session_id="sess-2",
        profile=AgentProfileName.REVIEWER,
        resume_mode=ResumeMode.COLD,
        context_pack=_ctx(AgentProfileName.REVIEWER),
        tool_results=_reviewer_tools(),
        artifact_refs=[],
        final_text=fenced_cr,
        tokens_used=100,
        duration_ms=10,
        is_live_llm=True,
    )
    assert rejected.verdict == Verdict.CHANGES_REQUESTED
    assert len(rejected.findings) == 1
    assert rejected.findings[0].file_path == "src/mod.py"


def test_live_reviewer_fail_closed_on_invalid_or_missing_verdict() -> None:
    for bad_text in [
        "All looks fine to me!",  # unparseable prose
        '{"summary": "forgot verdict"}',  # missing verdict key
        '{"summary": "unclear", "verdict": "MAYBE"}',  # invalid verdict string
    ]:
        res = ADKNativeRuntime._synthesize_agent_result(
            invocation_id="inv-fc",
            session_id="sess-fc",
            profile=AgentProfileName.REVIEWER,
            resume_mode=ResumeMode.COLD,
            context_pack=_ctx(AgentProfileName.REVIEWER),
            tool_results=_reviewer_tools(),
            artifact_refs=[],
            final_text=bad_text,
            tokens_used=90,
            duration_ms=5,
            is_live_llm=True,
        )
        assert res.verdict == Verdict.CHANGES_REQUESTED
        assert len(res.findings) >= 1


def test_live_qa_fail_closed_without_checks_or_verdict() -> None:
    no_evidence = ADKNativeRuntime._synthesize_agent_result(
        invocation_id="inv-qa1",
        session_id="sess-qa1",
        profile=AgentProfileName.QA,
        resume_mode=ResumeMode.COLD,
        context_pack=_ctx(AgentProfileName.QA),
        tool_results=[],
        artifact_refs=[],
        final_text='{"summary": "Approved without running tests", "verdict": "PASS"}',
        tokens_used=80,
        duration_ms=5,
        is_live_llm=True,
    )
    assert no_evidence.verdict == Verdict.FAIL
    assert any("evidence" in f.summary.lower() for f in no_evidence.findings)

    # Tool check failed even if QA payload claims PASS -> stays FAIL
    failed_tool = ADKNativeRuntime._synthesize_agent_result(
        invocation_id="inv-qa2",
        session_id="sess-qa2",
        profile=AgentProfileName.QA,
        resume_mode=ResumeMode.COLD,
        context_pack=_ctx(AgentProfileName.QA),
        tool_results=[
            ToolResult(tool="run_unit_tests", status="error", exit_code=1, summary="pytest exit=1", structured={"passed": False}),
        ],
        artifact_refs=[],
        final_text='{"summary": "Claimed pass", "verdict": "PASS"}',
        tokens_used=80,
        duration_ms=5,
        is_live_llm=True,
    )
    assert failed_tool.verdict == Verdict.FAIL
    assert failed_tool.qa_checks == [
        QACheckResult(check_name="pytest", verdict=Verdict.FAIL, summary="pytest exit=1", command="pytest tests -v", exit_code=1)
    ]


def test_workspace_list_files_ignores_venv_and_prepends_src_pythonpath(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / ".venv" / "lib").mkdir(parents=True)
    (repo / ".venv" / "lib" / "ignored.py").write_text("# ignored", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "src"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    ws = LocalBranchWorkspace(repo, task_id="u-venv", base_branch="main")
    listed = ws.list_files(".")
    assert "src/pkg/__init__.py" in listed
    assert all(".venv" not in p for p in listed)

    env = ws._subprocess_env()
    assert env["PYTHONPATH"].startswith(str((repo / "src").resolve()))
