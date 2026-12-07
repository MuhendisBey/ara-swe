"""Explicit error hierarchy for the Software Engineering Control Plane."""


class ControlPlaneError(Exception):
    """Base error for all Control Plane domain and adapter failures."""

    code: str = "CONTROL_PLANE_ERROR"

    def __init__(self, message: str, *, code: str | None = None, details: dict | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.details = details or {}


class InvalidStateTransitionError(ControlPlaneError):
    code = "INVALID_STATE_TRANSITION"


class SingleWriterViolationError(ControlPlaneError):
    code = "SINGLE_WRITER_VIOLATION"


class OptimisticConcurrencyError(ControlPlaneError):
    code = "OPTIMISTIC_CONCURRENCY_CONFLICT"


class BudgetExceededError(ControlPlaneError):
    code = "BUDGET_EXCEEDED"


class DelegationViolationError(ControlPlaneError):
    code = "DELEGATION_VIOLATION"


class CapabilityUnavailableError(ControlPlaneError):
    code = "CAPABILITY_UNAVAILABLE"


class PolicyViolationError(ControlPlaneError):
    code = "POLICY_VIOLATION"


class WorkspaceSecurityError(ControlPlaneError):
    code = "WORKSPACE_SECURITY_VIOLATION"


class BindingValidationError(ControlPlaneError):
    code = "BINDING_VALIDATION_FAILED"


class MemoryGovernanceError(ControlPlaneError):
    code = "MEMORY_GOVERNANCE_ERROR"


class AmbiguousDeploymentError(ControlPlaneError):
    code = "AMBIGUOUS_DEPLOYMENT"


class ArtifactIntegrityError(ControlPlaneError):
    code = "ARTIFACT_INTEGRITY_ERROR"


class EpicPlanValidationError(ControlPlaneError):
    code = "EPIC_PLAN_INVALID"
