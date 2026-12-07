"""Core workflow, capability, runtime, and message enumerations (D01–D36)."""

from enum import StrEnum


class WorkflowState(StrEnum):
    RECEIVED = "RECEIVED"
    PLANNED = "PLANNED"
    IMPLEMENTING = "IMPLEMENTING"
    IMPLEMENTED = "IMPLEMENTED"
    QA_VALIDATING = "QA_VALIDATING"
    QA_FAILED = "QA_FAILED"
    REVIEWING = "REVIEWING"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    APPROVED = "APPROVED"
    DEPLOYING = "DEPLOYING"
    DEPLOYED = "DEPLOYED"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    ROLLBACK_REQUIRED = "ROLLBACK_REQUIRED"
    FAILED = "FAILED"
    RECALLED = "RECALLED"  # V2 passive hook (Section 5.5)


class AgentProfileName(StrEnum):
    SUPERVISOR = "supervisor"
    PLANNER = "planner"
    DEVELOPER = "developer"
    QA = "qa"
    REVIEWER = "reviewer"
    DEPLOYMENT = "deployment"
    PRODUCTION_VERIFIER = "production_verifier"
    REPOSITORY_EXPLORER = "repository_explorer"
    DEBUGGER = "debugger"
    TEST_EXPLORER = "test_explorer"
    API_SPECIALIST = "api_specialist"


class Capability(StrEnum):
    CODE_READ = "code_read"
    CODE_WRITE = "code_write"
    SHELL = "shell"
    GIT = "git"
    GIT_DIFF = "git_diff"
    BUILD = "build"
    UNIT_TEST = "unit_test"
    STATIC_ANALYSIS = "static_analysis"
    DEPLOYMENT = "deployment"
    HTTP = "http"
    BROWSER = "browser"
    OBSERVABILITY = "observability"


class ResumeMode(StrEnum):
    WARM = "warm"
    COLD = "cold"
    CROSS_RUNTIME = "cross_runtime"


class RuntimeInvocationStatus(StrEnum):
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    INTERRUPTED = "INTERRUPTED"
    COMPLETED = "COMPLETED"


class DeploymentResultStatus(StrEnum):
    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    ROLLED_BACK = "ROLLED_BACK"


class MessageType(StrEnum):
    WORK_ORDER = "WORK_ORDER"
    FIX_REQUEST = "FIX_REQUEST"
    FIX_RESPONSE = "FIX_RESPONSE"
    QA_RESULT = "QA_RESULT"
    REVIEW_FINDING = "REVIEW_FINDING"
    SPECIALIST_QUESTION = "SPECIALIST_QUESTION"
    SPECIALIST_ANSWER = "SPECIALIST_ANSWER"


class Verdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    PENDING = "PENDING"
    APPROVE = "APPROVE"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    REJECT = "REJECT"
