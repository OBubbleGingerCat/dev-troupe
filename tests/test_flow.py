from __future__ import annotations

import asyncio
import subprocess
from contextvars import ContextVar
from pathlib import Path

import pytest

from dev_troupe.domain import (
    BuilderAsk,
    BuilderResult,
    CandidateDelivery,
    Evidence,
    GraphNode,
    NodeKind,
    NodeStatus,
    Project,
    ProjectAction,
    PullRequestRecord,
    RequestStatus,
)
from dev_troupe.git import ManagedGit
from dev_troupe.ports import (
    BuilderInvocation,
    BuilderPort,
    ProjectManagerInvocation,
    ProjectManagerPort,
    PublishPullRequest,
    StepGroupActors,
)
from dev_troupe.scripted import (
    AlwaysPassGate,
    FakePullRequestPublisher,
    ScriptedBuilder,
    ScriptedProjectManager,
    ScriptedReviewer,
    ScriptedStepGroupFactory,
)
from dev_troupe.service import DevTroupeService
from dev_troupe.state import StateConflict


def git(repository: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repository,
        check=True,
        text=True,
        capture_output=True,
    )
    return result.stdout.strip()


def initialize_source(repository: Path, feature_ids: tuple[str, ...]) -> str:
    repository.mkdir()
    git(repository, "init", "-q", "-b", "main")
    git(repository, "config", "user.name", "Test")
    git(repository, "config", "user.email", "test@example.com")
    (repository / "README.md").write_text("base\n", encoding="utf-8")
    features = "\n".join(
        f"""## Feature `{feature_id}`: {feature_id.title()}

### Intent

Deliver {feature_id}.

### Design

Implement {feature_id} independently.

### Requirements

- The {feature_id} artifact exists.
"""
        for feature_id in feature_ids
    )
    spec = repository / "docs" / "design" / "sample.md"
    spec.parent.mkdir(parents=True)
    spec.write_text(
        f"""---
schema: dev-troupe.design-spec/v1
spec_id: sample
---

# Sample

## Context

Exercise the complete development flow.

## Goals

- Deliver every Feature.

## Non-goals

- Contact a real Git provider.

## Design

Each Feature can be implemented independently.

{features}""",
        encoding="utf-8",
    )
    git(repository, "add", ".")
    git(repository, "commit", "-qm", "initial")
    return git(repository, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "feature_ids",
    [("first",), ("first", "second")],
    ids=["one-step-group", "parallel-step-groups"],
)
def test_project_runs_from_spec_to_pr_checkpoint_and_survives_restart(
    tmp_path: Path,
    feature_ids: tuple[str, ...],
) -> None:
    source = tmp_path / "source"
    source_oid = initialize_source(source, feature_ids)
    data_root = tmp_path / "runtime"
    publisher = FakePullRequestPublisher()
    service = DevTroupeService(
        data_root=data_root,
        project_manager=ScriptedProjectManager(),
        step_groups=ScriptedStepGroupFactory(),
        gate=AlwaysPassGate(),
        publisher=publisher,
    )

    result = asyncio.run(
        service.submit_spec(
            repository=str(source),
            commit_oid=source_oid,
            spec_id="sample",
        )
    )

    project = service.state.get_project(result.project_id)
    nodes = service.state.nodes(result.project_id)
    steps = tuple(node for node in nodes if node.kind is NodeKind.STEP)
    (checkpoint,) = tuple(
        node for node in nodes if node.kind is NodeKind.PR_CHECKPOINT
    )
    assert len(steps) == len(feature_ids)
    assert all(step.status is NodeStatus.INTEGRATED for step in steps)
    assert checkpoint.status is NodeStatus.SUBMITTED
    assert checkpoint.snapshot_oid == project.frontier_oid == result.frontier_oid
    assert all(
        service.state.execution_for_node(step.node_id).starting_frontier_oid
        == source_oid
        for step in steps
    )
    assert all(
        request.status is RequestStatus.COMPLETED
        for request in service.state.requests(result.project_id)
    )

    managed = ManagedGit(
        git_dir=Path(project.git_dir),
        workspace_root=data_root / "workspaces" / result.project_id,
    )
    for feature_id in feature_ids:
        assert managed.tree_has_path(
            project.frontier_oid, f"artifacts/sample/{feature_id}.txt"
        )
    assert (
        managed.resolve_commit(f"refs/dev-troupe/checkpoints/{checkpoint.node_id}")
        == checkpoint.snapshot_oid
    )
    assert len(publisher.records) == 1

    asyncio.run(service.run_project(result.project_id))
    assert len(publisher.records) == 1
    status_before_restart = service.project_status(result.project_id)
    service.close()

    recovered = DevTroupeService(
        data_root=data_root,
        project_manager=ScriptedProjectManager(),
        step_groups=ScriptedStepGroupFactory(),
        gate=AlwaysPassGate(),
        publisher=publisher,
    )
    try:
        assert recovered.project_status(result.project_id) == status_before_restart
        asyncio.run(recovered.run_project(result.project_id))
        assert len(publisher.records) == 1
    finally:
        recovered.close()


def test_submission_accepts_a_git_url_locator(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source_oid = initialize_source(source, ("first",))
    service = DevTroupeService(
        data_root=tmp_path / "runtime",
        project_manager=ScriptedProjectManager(),
        step_groups=ScriptedStepGroupFactory(),
        gate=AlwaysPassGate(),
        publisher=FakePullRequestPublisher(),
    )
    try:
        result = asyncio.run(
            service.submit_spec(
                repository=source.as_uri(),
                commit_oid=source_oid,
                spec_id="sample",
            )
        )
        assert service.state.get_project(result.project_id).repository == source.as_uri()
    finally:
        service.close()


class ClarifyingBuilder(ScriptedBuilder):
    async def build(self, invocation: BuilderInvocation) -> BuilderResult:
        if not invocation.execution.review.get("clarifications"):
            return BuilderAsk(
                question="Which repository format should I follow?",
                reason="The Step needs one bounded interpretation.",
                attempts=("Inspected the current Feature",),
            )
        return await super().build(invocation)


class ClarifyingStepGroupFactory:
    def create(
        self,
        project: Project,
        step: GraphNode,
        workspace: Path,
    ) -> StepGroupActors:
        del project, step, workspace
        return StepGroupActors(
            builder=ClarifyingBuilder(),
            reviewer=ScriptedReviewer(),
        )


def test_builder_ask_is_clarified_and_resumed_in_a_new_generation(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source_oid = initialize_source(source, ("first",))
    publisher = FakePullRequestPublisher()
    service = DevTroupeService(
        data_root=tmp_path / "runtime",
        project_manager=ScriptedProjectManager(),
        step_groups=ClarifyingStepGroupFactory(),
        gate=AlwaysPassGate(),
        publisher=publisher,
    )
    try:
        result = asyncio.run(
            service.submit_spec(
                repository=str(source),
                commit_oid=source_oid,
                spec_id="sample",
            )
        )
        (attention,) = service.state.attentions(result.project_id)
        (step,) = tuple(
            node
            for node in service.state.nodes(result.project_id)
            if node.kind is NodeKind.STEP
        )
        execution = service.state.execution_for_node(step.node_id)

        assert attention.status.value == "resolved"
        assert execution.generation == 2
        assert execution.status.value == "integrated"
        assert execution.review["verdicts"][0]["accepted"] is True
        assert len(publisher.records) == 1
    finally:
        service.close()


class FailingBuilder(BuilderPort):
    async def build(self, invocation: BuilderInvocation) -> BuilderResult:
        del invocation
        raise RuntimeError("deliberate independent Step failure")


class OutOfScopeBuilder(ScriptedBuilder):
    async def build(self, invocation: BuilderInvocation) -> BuilderResult:
        result = await super().build(invocation)
        extra = invocation.workspace / "unplanned.txt"
        extra.write_text("outside the Step artifact set\n", encoding="utf-8")
        git(invocation.workspace, "add", "unplanned.txt")
        git(invocation.workspace, "commit", "-qm", "add unplanned artifact")
        return CandidateDelivery(
            commit_oid=git(invocation.workspace, "rev-parse", "HEAD"),
            artifact_evidence=result.artifact_evidence,
            acceptance_evidence=result.acceptance_evidence,
            findings=result.findings,
        )


class NoChangeBuilder(BuilderPort):
    async def build(self, invocation: BuilderInvocation) -> BuilderResult:
        artifact = invocation.step.definition["artifacts"][0]
        criterion = invocation.step.definition["acceptance_criteria"][0]
        evidence = Evidence(claim="no change", paths=("README.md",))
        return CandidateDelivery(
            commit_oid=git(invocation.workspace, "rev-parse", "HEAD"),
            artifact_evidence={str(artifact["artifact_id"]): evidence},
            acceptance_evidence={str(criterion["ac_id"]): evidence},
        )


class FixedBuilderStepGroupFactory:
    def __init__(self, builder: BuilderPort) -> None:
        self.builder = builder

    def create(
        self,
        project: Project,
        step: GraphNode,
        workspace: Path,
    ) -> StepGroupActors:
        del project, step, workspace
        return StepGroupActors(builder=self.builder, reviewer=ScriptedReviewer())


@pytest.mark.parametrize(
    ("builder", "error"),
    [
        (
            OutOfScopeBuilder(),
            "changed paths outside the Step artifacts: unplanned.txt",
        ),
        (NoChangeBuilder(), "did not create a repository change"),
    ],
)
def test_step_rejects_candidates_outside_its_declared_artifacts(
    tmp_path: Path,
    builder: BuilderPort,
    error: str,
) -> None:
    source = tmp_path / "source"
    source_oid = initialize_source(source, ("first",))
    service = DevTroupeService(
        data_root=tmp_path / "runtime",
        project_manager=ScriptedProjectManager(),
        step_groups=FixedBuilderStepGroupFactory(builder),
        gate=AlwaysPassGate(),
        publisher=FakePullRequestPublisher(),
    )
    try:
        result = asyncio.run(
            service.submit_spec(
                repository=str(source),
                commit_oid=source_oid,
                spec_id="sample",
            )
        )
        (step,) = tuple(
            node
            for node in service.state.nodes(result.project_id)
            if node.kind is NodeKind.STEP
        )
        execution = service.state.execution_for_node(step.node_id)
        assert step.status is NodeStatus.FAILED
        assert error in str(execution.review["failure"])
    finally:
        service.close()


class ToggleFailureStepGroupFactory:
    def __init__(self) -> None:
        self.fail_first = True

    def create(
        self,
        project: Project,
        step: GraphNode,
        workspace: Path,
    ) -> StepGroupActors:
        del project, workspace
        feature_id = str(step.definition["feature_refs"][0]["feature_id"])
        builder: BuilderPort = (
            FailingBuilder()
            if self.fail_first and feature_id == "first"
            else ScriptedBuilder()
        )
        return StepGroupActors(builder=builder, reviewer=ScriptedReviewer())


def test_failed_parallel_step_does_not_block_independent_work_and_can_retry(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source_oid = initialize_source(source, ("first", "second"))
    factory = ToggleFailureStepGroupFactory()
    publisher = FakePullRequestPublisher()
    service = DevTroupeService(
        data_root=tmp_path / "runtime",
        project_manager=ScriptedProjectManager(),
        step_groups=factory,
        gate=AlwaysPassGate(),
        publisher=publisher,
    )
    try:
        result = asyncio.run(
            service.submit_spec(
                repository=str(source),
                commit_oid=source_oid,
                spec_id="sample",
            )
        )
        steps = {
            str(node.definition["feature_refs"][0]["feature_id"]): node
            for node in service.state.nodes(result.project_id)
            if node.kind is NodeKind.STEP
        }
        assert steps["first"].status is NodeStatus.FAILED
        assert service.state.get_node(steps["second"].node_id).status is NodeStatus.INTEGRATED
        assert len(publisher.records) == 0

        factory.fail_first = False
        service.state.retry_step(steps["first"].node_id)
        asyncio.run(service.run_project(result.project_id))

        assert service.state.get_node(steps["first"].node_id).status is NodeStatus.INTEGRATED
        assert service.state.execution_for_node(steps["first"].node_id).generation == 2
        assert len(publisher.records) == 1
    finally:
        service.close()


def test_spec_revision_requires_cas_and_runs_as_new_graph_work(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    first_commit = initialize_source(source, ("first",))
    publisher = FakePullRequestPublisher()
    service = DevTroupeService(
        data_root=tmp_path / "runtime",
        project_manager=ScriptedProjectManager(),
        step_groups=ScriptedStepGroupFactory(),
        gate=AlwaysPassGate(),
        publisher=publisher,
    )
    try:
        first = asyncio.run(
            service.submit_spec(
                repository=str(source),
                commit_oid=first_commit,
                spec_id="sample",
            )
        )
        spec_path = source / "docs" / "design" / "sample.md"
        spec_path.write_text(
            spec_path.read_text(encoding="utf-8").replace(
                "The first artifact exists.",
                "The first artifact exists and records the revised behavior.",
            ),
            encoding="utf-8",
        )
        git(source, "add", str(spec_path.relative_to(source)))
        git(source, "commit", "-qm", "revise sample Spec")
        second_commit = git(source, "rev-parse", "HEAD")

        with pytest.raises(StateConflict, match="expected_current_blob_oid"):
            asyncio.run(
                service.submit_spec(
                    repository=str(source),
                    commit_oid=second_commit,
                    spec_id="sample",
                )
            )
        second = asyncio.run(
            service.submit_spec(
                repository=str(source),
                commit_oid=second_commit,
                spec_id="sample",
                expected_current_blob_oid=first.spec_blob_oid,
            )
        )
        before_idempotent = len(service.state.nodes(first.project_id))
        repeated = asyncio.run(
            service.submit_spec(
                repository=str(source),
                commit_oid=second_commit,
                spec_id="sample",
            )
        )

        assert second.project_id == first.project_id == repeated.project_id
        assert second.spec_blob_oid != first.spec_blob_oid
        assert len(service.state.spec_history(first.project_id)) == 2
        assert len(service.state.nodes(first.project_id)) == before_idempotent
        assert sum(
            node.kind is NodeKind.PR_CHECKPOINT
            and node.status is NodeStatus.SUBMITTED
            for node in service.state.nodes(first.project_id)
        ) == 2
        assert len(publisher.records) == 2
    finally:
        service.close()


class FailOncePublisher(FakePullRequestPublisher):
    def __init__(self) -> None:
        super().__init__()
        self.should_fail = True

    async def publish(self, request: PublishPullRequest) -> PullRequestRecord:
        if self.should_fail:
            raise RuntimeError("provider temporarily unavailable")
        return await super().publish(request)


def test_failed_checkpoint_publication_is_durable_and_retryable(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source_oid = initialize_source(source, ("first",))
    publisher = FailOncePublisher()
    service = DevTroupeService(
        data_root=tmp_path / "runtime",
        project_manager=ScriptedProjectManager(),
        step_groups=ScriptedStepGroupFactory(),
        gate=AlwaysPassGate(),
        publisher=publisher,
    )

    async def exercise() -> None:
        result = await service.submit_spec(
            repository=str(source),
            commit_oid=source_oid,
            spec_id="sample",
        )
        (publication,) = service.state.publications(result.project_id)
        assert publication.status == "failed"
        assert "temporarily unavailable" in str(publication.error)
        publisher.should_fail = False
        service.state.retry_publication(publication.checkpoint_id)
        await service.run_project(result.project_id)
        assert service.state.get_publication_intent(publication.checkpoint_id).status == (
            "submitted"
        )

    try:
        asyncio.run(exercise())
    finally:
        service.close()


class ToggleProjectManager(ProjectManagerPort):
    def __init__(self) -> None:
        self.fail = True
        self.delegate = ScriptedProjectManager()

    async def act(self, invocation: ProjectManagerInvocation) -> ProjectAction:
        if self.fail:
            raise RuntimeError("PM unavailable")
        return await self.delegate.act(invocation)


def test_pm_failure_stops_after_bounded_attempts_and_explicit_retry_resumes(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source_oid = initialize_source(source, ("first",))
    manager = ToggleProjectManager()
    publisher = FakePullRequestPublisher()
    service = DevTroupeService(
        data_root=tmp_path / "runtime",
        project_manager=manager,
        step_groups=ScriptedStepGroupFactory(),
        gate=AlwaysPassGate(),
        publisher=publisher,
    )

    async def exercise() -> None:
        result = await service.submit_spec(
            repository=str(source),
            commit_oid=source_oid,
            spec_id="sample",
        )
        (request,) = service.state.requests(result.project_id)
        assert request.status is RequestStatus.FAILED
        assert request.attempt == 3
        manager.fail = False
        service.state.retry_request(request.request_id)
        await service.run_project(result.project_id)
        assert all(
            item.status is RequestStatus.COMPLETED
            for item in service.state.requests(result.project_id)
        )
        assert len(publisher.records) == 1

    try:
        asyncio.run(exercise())
    finally:
        service.close()


scene_marker: ContextVar[str] = ContextVar("scene_marker", default="outside")


class SceneContextProjectManager(ScriptedProjectManager):
    async def act(self, invocation: ProjectManagerInvocation) -> ProjectAction:
        assert scene_marker.get() == "scene"
        return await super().act(invocation)


def test_scene_dispatcher_preserves_scene_context_for_background_projects(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source_oid = initialize_source(source, ("first",))
    service = DevTroupeService(
        data_root=tmp_path / "runtime",
        project_manager=SceneContextProjectManager(),
        step_groups=ScriptedStepGroupFactory(),
        gate=AlwaysPassGate(),
        publisher=FakePullRequestPublisher(),
    )

    async def exercise() -> None:
        token = scene_marker.set("scene")
        service.start_scene_dispatcher()
        scene_marker.reset(token)
        result = await service.submit_spec(
            repository=str(source),
            commit_oid=source_oid,
            spec_id="sample",
            background=True,
        )
        for _ in range(200):
            checkpoints = [
                node
                for node in service.state.nodes(result.project_id)
                if node.kind is NodeKind.PR_CHECKPOINT
            ]
            if checkpoints and all(
                node.status is NodeStatus.SUBMITTED for node in checkpoints
            ):
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("background Project did not become idle")
        await service.shutdown()

    asyncio.run(exercise())
