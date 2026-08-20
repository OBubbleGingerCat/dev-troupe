from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .domain import (
    Attention,
    BuilderResult,
    CandidateDelivery,
    GateResult,
    GraphNode,
    JsonObject,
    Project,
    ProjectAction,
    ProjectRequest,
    PullRequestRecord,
    ReviewerResult,
    SpecContext,
    StepExecution,
)


@dataclass(frozen=True, slots=True)
class ProjectManagerInvocation:
    project: Project
    request: ProjectRequest
    nodes: tuple[GraphNode, ...]
    workspace: Path | None = None
    specs: tuple[JsonObject, ...] = ()
    attentions: tuple[Attention, ...] = ()


class ProjectManagerPort(Protocol):
    async def act(self, invocation: ProjectManagerInvocation) -> ProjectAction: ...


@dataclass(frozen=True, slots=True)
class BuilderInvocation:
    project: Project
    step: GraphNode
    execution: StepExecution
    workspace: Path
    spec_contexts: tuple[SpecContext, ...] = ()


class BuilderPort(Protocol):
    async def build(self, invocation: BuilderInvocation) -> BuilderResult: ...


@dataclass(frozen=True, slots=True)
class ReviewerInvocation:
    project: Project
    step: GraphNode
    execution: StepExecution
    candidate: CandidateDelivery
    gate: GateResult
    workspace: Path
    spec_contexts: tuple[SpecContext, ...] = ()


class ReviewerPort(Protocol):
    async def review(self, invocation: ReviewerInvocation) -> ReviewerResult: ...


@dataclass(frozen=True, slots=True)
class StepGroupActors:
    builder: BuilderPort
    reviewer: ReviewerPort


class StepGroupFactory(Protocol):
    def create(
        self,
        project: Project,
        step: GraphNode,
        workspace: Path,
    ) -> StepGroupActors: ...


class GatePort(Protocol):
    async def run(self, workspace: Path) -> GateResult: ...


@dataclass(frozen=True, slots=True)
class PublishPullRequest:
    idempotency_key: str
    repository: str
    git_dir: str
    base_branch: str
    head_branch: str
    head_oid: str
    title: str
    body: str


class PullRequestPublisher(Protocol):
    async def publish(self, request: PublishPullRequest) -> PullRequestRecord: ...
