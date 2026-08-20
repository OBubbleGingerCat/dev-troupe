from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any, TypeAlias

JsonObject: TypeAlias = dict[str, Any]


class RequestKind(StrEnum):
    SPEC = "spec"
    ASK = "ask"
    INTEGRATE = "integrate"
    CHECKPOINT = "checkpoint"


class RequestStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    SUPERSEDED = "superseded"


class NodeKind(StrEnum):
    STEP = "step"
    PR_CHECKPOINT = "pr_checkpoint"


class NodeStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING_FOR_DECISION = "waiting_for_decision"
    FAILED = "failed"
    ACCEPTED = "accepted"
    INTEGRATED = "integrated"
    QUEUED = "queued"
    PUBLISHING = "publishing"
    SUBMITTED = "submitted"
    CANCELLED = "cancelled"
    TERMINATED = "terminated"


class ExecutionStatus(StrEnum):
    BUILDING = "building"
    PRE_REVIEW = "pre_review"
    REVIEWING = "reviewing"
    WAITING_FOR_DECISION = "waiting_for_decision"
    FAILED = "failed"
    ACCEPTED = "accepted"
    INTEGRATED = "integrated"
    TERMINATED = "terminated"


class FindingStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    PUSHBACK = "pushback"
    CLOSED = "closed"
    WITHDRAWN = "withdrawn"


class ProjectStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    CANCELLED = "cancelled"


class AttentionStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


@dataclass(frozen=True, slots=True)
class FeatureRef:
    spec_id: str
    feature_id: str
    spec_blob_oid: str


@dataclass(frozen=True, slots=True)
class ArtifactSpec:
    artifact_id: str
    path: str
    description: str


@dataclass(frozen=True, slots=True)
class AcceptanceCriterion:
    ac_id: str
    assertion: str


@dataclass(frozen=True, slots=True)
class NewStep:
    local_ref: str
    work: str
    artifacts: tuple[ArtifactSpec, ...]
    feature_refs: tuple[FeatureRef, ...]
    acceptance_criteria: tuple[AcceptanceCriterion, ...]
    dependencies: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class NewCheckpoint:
    local_ref: str
    title: str
    goal: str
    dependencies: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UpdateGraph:
    steps: tuple[NewStep, ...] = ()
    checkpoints: tuple[NewCheckpoint, ...] = ()
    terminate_node_ids: tuple[str, ...] = ()
    resolved_attention_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class IntegrationCandidate:
    commit_oid: str


@dataclass(frozen=True, slots=True)
class PublishCheckpoint:
    title: str
    body: str


@dataclass(frozen=True, slots=True)
class Clarify:
    content: str


@dataclass(frozen=True, slots=True)
class RequestAttention:
    question: str


@dataclass(frozen=True, slots=True)
class NoChange:
    reason: str


ProjectAction: TypeAlias = (
    UpdateGraph
    | IntegrationCandidate
    | PublishCheckpoint
    | Clarify
    | RequestAttention
    | NoChange
)


@dataclass(frozen=True, slots=True)
class Project:
    project_id: str
    repository: str
    git_dir: str
    frontier_oid: str
    graph_fence: int
    status: ProjectStatus = ProjectStatus.ACTIVE


@dataclass(frozen=True, slots=True)
class ProjectRequest:
    request_id: str
    project_id: str
    sequence: int
    kind: RequestKind
    status: RequestStatus
    payload: JsonObject
    attempt: int
    error: str | None = None


@dataclass(frozen=True, slots=True)
class GraphNode:
    node_id: str
    project_id: str
    kind: NodeKind
    status: NodeStatus
    definition: JsonObject
    dependencies: tuple[str, ...]
    snapshot_oid: str | None = None


@dataclass(frozen=True, slots=True)
class StepExecution:
    execution_id: str
    project_id: str
    node_id: str
    generation: int
    status: ExecutionStatus
    starting_frontier_oid: str
    candidate_oid: str | None
    review: JsonObject


@dataclass(frozen=True, slots=True)
class Evidence:
    claim: str
    paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Finding:
    finding_id: str
    ac_ids: tuple[str, ...]
    problem: str
    status: FindingStatus
    builder_response: str | None = None


@dataclass(frozen=True, slots=True)
class CandidateDelivery:
    commit_oid: str
    artifact_evidence: dict[str, Evidence]
    acceptance_evidence: dict[str, Evidence]
    findings: tuple[Finding, ...] = ()


@dataclass(frozen=True, slots=True)
class BuilderAsk:
    question: str
    reason: str
    attempts: tuple[str, ...]


BuilderResult: TypeAlias = CandidateDelivery | BuilderAsk


@dataclass(frozen=True, slots=True)
class AcVerdict:
    ac_id: str
    accepted: bool
    evidence: Evidence
    finding_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewDecision:
    verdicts: tuple[AcVerdict, ...]
    findings: tuple[Finding, ...]


@dataclass(frozen=True, slots=True)
class ReviewerAsk:
    question: str
    reason: str
    attempts: tuple[str, ...]


ReviewerResult: TypeAlias = ReviewDecision | ReviewerAsk


@dataclass(frozen=True, slots=True)
class GateResult:
    passed: bool
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PublicationIntent:
    checkpoint_id: str
    project_id: str
    snapshot_oid: str
    branch: str
    title: str
    body: str
    status: str
    attempt: int = 0
    error: str | None = None
    pr_id: str | None = None
    pr_url: str | None = None


@dataclass(frozen=True, slots=True)
class IntegrationIntent:
    request_id: str
    project_id: str
    expected_frontier_oid: str
    integration_oid: str
    status: str


@dataclass(frozen=True, slots=True)
class PullRequestRecord:
    pr_id: str
    url: str
    base_branch: str
    head_branch: str
    head_oid: str


@dataclass(frozen=True, slots=True)
class Attention:
    attention_id: str
    project_id: str
    request_id: str
    execution_id: str | None
    node_id: str
    question: str
    reason: str
    attempts: tuple[str, ...]
    status: AttentionStatus
    resolution: str | None = None


@dataclass(frozen=True, slots=True)
class FeatureContext:
    feature_id: str
    title: str
    markdown: str


@dataclass(frozen=True, slots=True)
class SpecContext:
    spec_id: str
    spec_blob_oid: str
    title: str
    global_markdown: str
    features: tuple[FeatureContext, ...]


def to_json_object(value: Any) -> JsonObject:
    result = asdict(value)
    if not isinstance(result, dict):
        raise TypeError("domain value must serialize to an object")
    return result
