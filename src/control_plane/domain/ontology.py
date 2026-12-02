"""Neo4j-First Ontology V1 labels and strictly typed relationships (Addendum B.1 & Section 4)."""

from enum import StrEnum

from control_plane.domain.errors import ControlPlaneError

ONTOLOGY_VERSION_V1 = "1.0.0"


class NodeLabel(StrEnum):
    # Engineering
    ORGANIZATION = "Organization"
    PROJECT = "Project"
    REPOSITORY = "Repository"
    COMPONENT = "Component"
    MODULE = "Module"
    PACKAGE = "Package"
    SERVICE = "Service"
    INTERFACE = "Interface"
    DEPENDENCY = "Dependency"
    TEST = "Test"
    PIPELINE = "Pipeline"
    ENVIRONMENT = "Environment"
    # Work
    TASK = "Task"
    CHANGE = "Change"
    PULL_REQUEST = "PullRequest"
    COMMIT = "Commit"
    EXECUTION = "Execution"
    ACTION = "Action"
    # Experience
    OBSERVATION = "Observation"
    FAILURE = "Failure"
    INCIDENT = "Incident"
    LESSON = "Lesson"
    EVIDENCE = "Evidence"
    # Control
    PROCEDURE = "Procedure"
    RULE = "Rule"
    POLICY = "Policy"
    GUARDRAIL = "Guardrail"
    AGENT_PROFILE = "AgentProfile"
    TOOL = "Tool"
    # Lifecycle
    VALIDATION = "Validation"
    PROMOTION = "Promotion"
    DEPRECATION = "Deprecation"


class RelationshipType(StrEnum):
    CONTAINS = "CONTAINS"
    DEPENDS_ON = "DEPENDS_ON"
    CALLS = "CALLS"
    EXPOSES = "EXPOSES"
    TESTED_BY = "TESTED_BY"
    MODIFIES = "MODIFIES"
    CAUSED = "CAUSED"
    RESOLVED_BY = "RESOLVED_BY"
    DERIVED_FROM = "DERIVED_FROM"
    SUPPORTED_BY = "SUPPORTED_BY"
    CONTRADICTED_BY = "CONTRADICTED_BY"
    APPLIES_TO = "APPLIES_TO"
    REQUIRES = "REQUIRES"
    PROMOTED_TO = "PROMOTED_TO"
    SUPERSEDES = "SUPERSEDES"
    ENFORCED_BY = "ENFORCED_BY"


FORBIDDEN_RELATIONSHIP_TYPES = frozenset({"RELATED_TO"})


def validate_relationship_type(rel: str | RelationshipType) -> RelationshipType:
    """Enforce strictly typed ontology relationships; reject generic RELATED_TO."""
    raw = str(rel).upper()
    if raw in FORBIDDEN_RELATIONSHIP_TYPES:
        raise ControlPlaneError(
            f"Relationship type {raw!r} is forbidden by Ontology V1",
            code="FORBIDDEN_RELATIONSHIP_TYPE",
        )
    try:
        return RelationshipType(raw)
    except ValueError as exc:
        raise ControlPlaneError(
            f"Unknown ontology relationship type: {raw!r}",
            code="UNKNOWN_RELATIONSHIP_TYPE",
        ) from exc
