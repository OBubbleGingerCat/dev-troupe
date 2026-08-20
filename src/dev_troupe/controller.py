from __future__ import annotations

import asyncio
from pathlib import Path, PurePosixPath

from .domain import (
    BuilderAsk,
    CandidateDelivery,
    Clarify,
    ExecutionStatus,
    FeatureContext,
    FindingStatus,
    GraphNode,
    IntegrationCandidate,
    NoChange,
    NodeKind,
    Project,
    ProjectRequest,
    ProjectStatus,
    PublishCheckpoint,
    RequestAttention,
    RequestKind,
    ReviewDecision,
    ReviewerAsk,
    SpecContext,
    UpdateGraph,
    to_json_object,
)
from .git import ManagedGit
from .ports import (
    BuilderInvocation,
    GatePort,
    ProjectManagerInvocation,
    ProjectManagerPort,
    PublishPullRequest,
    PullRequestPublisher,
    ReviewerInvocation,
    StepGroupFactory,
)
from .specs import parse_design_spec
from .state import ProjectState, StateConflict


class ControllerError(RuntimeError):
    pass


class StepController:
    def __init__(
        self,
        *,
        state: ProjectState,
        git: ManagedGit,
        step_groups: StepGroupFactory,
        gate: GatePort,
        max_iterations: int = 8,
    ) -> None:
        self.state = state
        self.git = git
        self.step_groups = step_groups
        self.gate = gate
        self.max_iterations = max_iterations

    async def run(self, project: Project, step: GraphNode) -> None:
        execution = self.state.start_step(step.node_id)
        build_base = execution.starting_frontier_oid
        spec_contexts = self._spec_contexts(step)
        with self.git.workspace(
            build_base, label=f"step-{step.node_id[:8]}"
        ) as workspace:
            actors = self.step_groups.create(project, step, workspace)
            for _ in range(self.max_iterations):
                execution = self.state.get_execution(execution.execution_id)
                result = await actors.builder.build(
                    invocation=BuilderInvocation(
                        project=project,
                        step=step,
                        execution=execution,
                        workspace=workspace,
                        spec_contexts=spec_contexts,
                    )
                )
                if isinstance(result, BuilderAsk):
                    self.state.record_step_attention(
                        execution_id=execution.execution_id,
                        generation=execution.generation,
                        question=result.question,
                        reason=result.reason,
                        attempts=result.attempts,
                    )
                    return
                self.state.record_project_event(
                    project.project_id,
                    "builder_candidate_received",
                    {
                        "node_id": step.node_id,
                        "execution_id": execution.execution_id,
                        "generation": execution.generation,
                        "candidate_oid": result.commit_oid,
                    },
                )
                self._validate_candidate(step, result, build_base, workspace)

                execution = self.state.set_execution_state(
                    execution.execution_id,
                    expected=ExecutionStatus.BUILDING,
                    target=ExecutionStatus.PRE_REVIEW,
                    generation=execution.generation,
                    candidate_oid=result.commit_oid,
                )
                gate = await self.gate.run(workspace)
                self.state.record_project_event(
                    project.project_id,
                    "step_gate_completed",
                    {
                        "node_id": step.node_id,
                        "execution_id": execution.execution_id,
                        "generation": execution.generation,
                        "candidate_oid": result.commit_oid,
                        "passed": gate.passed,
                        "diagnostics": list(gate.diagnostics),
                    },
                )
                if not gate.passed:
                    self.state.set_execution_state(
                        execution.execution_id,
                        expected=ExecutionStatus.PRE_REVIEW,
                        target=ExecutionStatus.BUILDING,
                        generation=execution.generation,
                        review={"gate_diagnostics": list(gate.diagnostics)},
                    )
                    build_base = result.commit_oid
                    continue

                execution = self.state.set_execution_state(
                    execution.execution_id,
                    expected=ExecutionStatus.PRE_REVIEW,
                    target=ExecutionStatus.REVIEWING,
                    generation=execution.generation,
                )
                review = await actors.reviewer.review(
                    ReviewerInvocation(
                        project=project,
                        step=step,
                        execution=execution,
                        candidate=result,
                        gate=gate,
                        workspace=workspace,
                        spec_contexts=spec_contexts,
                    )
                )
                if self.git.workspace_head(workspace) != result.commit_oid:
                    raise ControllerError("Reviewer changed the candidate commit")
                if not self.git.workspace_is_clean(workspace):
                    raise ControllerError("Reviewer modified the Step worktree")
                if isinstance(review, ReviewerAsk):
                    self.state.record_step_attention(
                        execution_id=execution.execution_id,
                        generation=execution.generation,
                        question=review.question,
                        reason=review.reason,
                        attempts=review.attempts,
                    )
                    return
                self.state.record_project_event(
                    project.project_id,
                    "review_completed",
                    {
                        "node_id": step.node_id,
                        "execution_id": execution.execution_id,
                        "generation": execution.generation,
                        "candidate_oid": result.commit_oid,
                        "review": to_json_object(review),
                    },
                )
                self._validate_review(step, review)
                review_json = to_json_object(review)
                if self._accepted(review):
                    self.state.accept_step(
                        execution_id=execution.execution_id,
                        generation=execution.generation,
                        candidate_oid=result.commit_oid,
                        review=review_json,
                    )
                    return
                self.state.set_execution_state(
                    execution.execution_id,
                    expected=ExecutionStatus.REVIEWING,
                    target=ExecutionStatus.BUILDING,
                    generation=execution.generation,
                    review=review_json,
                )
                build_base = result.commit_oid
        raise ControllerError(f"Step {step.node_id} exceeded its review loop limit")

    def _spec_contexts(self, step: GraphNode) -> tuple[SpecContext, ...]:
        grouped: dict[tuple[str, str], list[str]] = {}
        for raw in step.definition["feature_refs"]:
            spec_id = str(raw["spec_id"])
            blob_oid = str(raw["spec_blob_oid"])
            grouped.setdefault((spec_id, blob_oid), []).append(str(raw["feature_id"]))
        contexts = []
        for (spec_id, blob_oid), feature_ids in grouped.items():
            spec = parse_design_spec(
                self.git.read_blob_object(blob_oid), expected_spec_id=spec_id
            )
            features = {feature.feature_id: feature for feature in spec.features}
            missing = set(feature_ids) - set(features)
            if missing:
                raise ControllerError(
                    f"Step references missing Features in {spec_id}: {sorted(missing)}"
                )
            contexts.append(
                SpecContext(
                    spec_id=spec_id,
                    spec_blob_oid=blob_oid,
                    title=spec.title,
                    global_markdown=spec.global_markdown,
                    features=tuple(
                        FeatureContext(
                            feature_id=features[feature_id].feature_id,
                            title=features[feature_id].title,
                            markdown=features[feature_id].markdown,
                        )
                        for feature_id in feature_ids
                    ),
                )
            )
        return tuple(contexts)

    def _validate_candidate(
        self,
        step: GraphNode,
        candidate: CandidateDelivery,
        build_base: str,
        workspace: Path,
    ) -> None:
        if not self.git.object_exists(candidate.commit_oid):
            raise ControllerError("Builder candidate commit does not exist")
        if self.git.workspace_head(workspace) != candidate.commit_oid:
            raise ControllerError("Builder returned a commit other than workspace HEAD")
        if not self.git.workspace_is_clean(workspace):
            raise ControllerError("Builder left uncommitted repository changes")
        if not self.git.is_ancestor(build_base, candidate.commit_oid):
            raise ControllerError("Builder candidate is not based on its frozen frontier")

        artifacts = {item["artifact_id"]: item for item in step.definition["artifacts"]}
        artifact_paths = tuple(
            self._repository_path(str(item["path"])) for item in artifacts.values()
        )
        changed_paths = self.git.changed_paths(build_base, candidate.commit_oid)
        if not changed_paths:
            raise ControllerError("Builder candidate did not create a repository change")
        unexpected_paths = tuple(
            path
            for path in changed_paths
            if not any(
                path == artifact_path or path.startswith(f"{artifact_path}/")
                for artifact_path in artifact_paths
            )
        )
        if unexpected_paths:
            raise ControllerError(
                "Builder candidate changed paths outside the Step artifacts: "
                + ", ".join(unexpected_paths)
            )
        criteria = {
            item["ac_id"]: item for item in step.definition["acceptance_criteria"]
        }
        if set(candidate.artifact_evidence) != set(artifacts):
            raise ControllerError("Builder did not cover every expected artifact")
        if set(candidate.acceptance_evidence) != set(criteria):
            raise ControllerError("Builder did not cover every Acceptance Criterion")
        for artifact_id, artifact in artifacts.items():
            path = self._repository_path(str(artifact["path"]))
            if not self.git.tree_has_path(candidate.commit_oid, path):
                raise ControllerError(f"candidate is missing artifact {artifact_id}")
        for evidence in [
            *candidate.artifact_evidence.values(),
            *candidate.acceptance_evidence.values(),
        ]:
            for raw_path in evidence.paths:
                path = self._repository_path(raw_path)
                if not self.git.tree_has_path(candidate.commit_oid, path):
                    raise ControllerError(f"evidence path does not exist: {path}")

    @staticmethod
    def _validate_review(step: GraphNode, review: ReviewDecision) -> None:
        expected = {
            item["ac_id"] for item in step.definition["acceptance_criteria"]
        }
        actual = [verdict.ac_id for verdict in review.verdicts]
        if len(actual) != len(set(actual)) or set(actual) != expected:
            raise ControllerError("Reviewer verdicts must cover every AC exactly once")
        findings = {finding.finding_id: finding for finding in review.findings}
        for verdict in review.verdicts:
            for finding_id in verdict.finding_ids:
                if finding_id not in findings:
                    raise ControllerError("Reviewer verdict references an unknown finding")
            if not verdict.accepted and not verdict.finding_ids:
                raise ControllerError("a rejected AC must reference a finding")

    @staticmethod
    def _accepted(review: ReviewDecision) -> bool:
        return all(verdict.accepted for verdict in review.verdicts) and all(
            finding.status in {FindingStatus.CLOSED, FindingStatus.WITHDRAWN}
            for finding in review.findings
        )

    @staticmethod
    def _repository_path(raw: str) -> str:
        path = PurePosixPath(raw)
        if path.is_absolute() or not path.parts or ".." in path.parts:
            raise ControllerError(f"invalid repository-relative path: {raw}")
        return path.as_posix()


class ProjectController:
    def __init__(
        self,
        *,
        state: ProjectState,
        project_manager: ProjectManagerPort,
        step_groups: StepGroupFactory,
        gate: GatePort,
        publisher: PullRequestPublisher,
        workspace_root: Path,
        default_branch: str = "main",
        max_pm_attempts: int = 3,
    ) -> None:
        self.state = state
        self.project_manager = project_manager
        self.step_groups = step_groups
        self.gate = gate
        self.publisher = publisher
        self.workspace_root = workspace_root
        self.default_branch = default_branch
        self.max_pm_attempts = max_pm_attempts

    async def run_until_idle(self, project_id: str, *, max_cycles: int = 100) -> None:
        self.state.recover_after_restart(project_id)
        for _ in range(max_cycles):
            project = self.state.get_project(project_id)
            if project.status is not ProjectStatus.ACTIVE:
                return
            git = self._git(project)
            progress = await self._recover_integrations(project, git)

            request = self.state.claim_next_request(project_id)
            if request is not None:
                await self._process_request(project, git, request)
                progress = True
            if self.state.get_project(project_id).status is not ProjectStatus.ACTIVE:
                return

            ready_steps = tuple(
                node
                for node in self.state.ready_nodes(project_id)
                if node.kind is NodeKind.STEP
            )
            if ready_steps:
                await asyncio.gather(
                    *(self._run_step(project_id, git, step) for step in ready_steps)
                )
                progress = True
            if self.state.get_project(project_id).status is not ProjectStatus.ACTIVE:
                return

            if self.state.queue_ready_checkpoints(project_id):
                progress = True
            if await self._publish_checkpoints(project_id, git):
                progress = True
            if not progress:
                return
        raise ControllerError("Project did not become idle within max_cycles")

    async def _run_step(
        self, project_id: str, git: ManagedGit, step: GraphNode
    ) -> None:
        project = self.state.get_project(project_id)
        controller = StepController(
            state=self.state,
            git=git,
            step_groups=self.step_groups,
            gate=self.gate,
        )
        try:
            await controller.run(project, step)
        except Exception as error:  # noqa: BLE001 - Actor/gate implementations are ports.
            execution = self.state.execution_for_node(step.node_id)
            if execution.status in {
                ExecutionStatus.BUILDING,
                ExecutionStatus.PRE_REVIEW,
                ExecutionStatus.REVIEWING,
                ExecutionStatus.WAITING_FOR_DECISION,
            }:
                self.state.fail_step(
                    execution_id=execution.execution_id,
                    generation=execution.generation,
                    error=f"{type(error).__name__}: {error}",
                )

    async def _process_request(
        self,
        project: Project,
        git: ManagedGit,
        request: ProjectRequest,
    ) -> None:
        try:
            if request.kind is RequestKind.INTEGRATE:
                await self._integrate(project, git, request)
                return
            invocation = ProjectManagerInvocation(
                project=project,
                request=request,
                nodes=self.state.nodes(project.project_id),
                specs=self._pm_specs(project.project_id, git),
                attentions=self.state.attentions(project.project_id, open_only=True),
            )
            action = await self.project_manager.act(invocation)
            self.state.record_project_event(
                project.project_id,
                "pm_action_received",
                {
                    "request_id": request.request_id,
                    "request_kind": request.kind,
                    "attempt": request.attempt,
                    "action": type(action).__name__,
                },
            )
            if request.kind in {RequestKind.SPEC, RequestKind.ASK} and isinstance(
                action, UpdateGraph
            ):
                self.state.apply_graph_update(
                    project_id=project.project_id,
                    request_id=request.request_id,
                    update=action,
                    expected_graph_fence=project.graph_fence,
                    expected_attempt=request.attempt,
                )
            elif request.kind is RequestKind.ASK:
                attention_id = str(request.payload["attention_id"])
                if isinstance(action, Clarify):
                    self.state.answer_attention(
                        request_id=request.request_id,
                        expected_attempt=request.attempt,
                        attention_id=attention_id,
                        resolution=action.content,
                    )
                elif isinstance(action, RequestAttention):
                    self.state.escalate_attention(
                        request_id=request.request_id,
                        expected_attempt=request.attempt,
                        attention_id=attention_id,
                        question=action.question,
                    )
                elif isinstance(action, NoChange):
                    self.state.complete_request(
                        request.request_id, expected_attempt=request.attempt
                    )
                else:
                    raise ControllerError(
                        f"unsupported ask action: {type(action).__name__}"
                    )
            elif request.kind is RequestKind.CHECKPOINT and isinstance(
                action, PublishCheckpoint
            ):
                checkpoint_id = str(request.payload["checkpoint_id"])
                branch = (
                    f"dev-troupe/{project.project_id}/checkpoint/{checkpoint_id}"
                )
                self.state.accept_checkpoint_action(
                    request_id=request.request_id,
                    branch=branch,
                    title=action.title,
                    body=action.body,
                )
            elif isinstance(action, NoChange):
                self.state.complete_request(
                    request.request_id, expected_attempt=request.attempt
                )
            else:
                raise ControllerError(
                    f"unsupported {request.kind} action: {type(action).__name__}"
                )
        except Exception as error:  # noqa: BLE001 - PM implementations are ports.
            try:
                self.state.record_request_failure(
                    request.request_id,
                    expected_attempt=request.attempt,
                    error=f"{type(error).__name__}: {error}",
                    max_attempts=self.max_pm_attempts,
                )
            except StateConflict:
                pass

    async def _integrate(
        self,
        project: Project,
        git: ManagedGit,
        request: ProjectRequest,
    ) -> None:
        frontier_oid = project.frontier_oid
        with git.workspace(frontier_oid, label="integration") as workspace:
            action = await self.project_manager.act(
                ProjectManagerInvocation(
                    project=project,
                    request=request,
                    nodes=self.state.nodes(project.project_id),
                    workspace=workspace,
                    specs=self._pm_specs(project.project_id, git),
                    attentions=self.state.attentions(
                        project.project_id, open_only=True
                    ),
                )
            )
            if not isinstance(action, IntegrationCandidate):
                raise ControllerError("integration request did not produce a candidate")
            if git.workspace_head(workspace) != action.commit_oid:
                raise ControllerError("integration candidate is not workspace HEAD")
            if not git.workspace_is_clean(workspace):
                raise ControllerError("Project Manager left integration changes uncommitted")
            if not git.is_ancestor(frontier_oid, action.commit_oid):
                raise ControllerError("integration candidate is not based on current frontier")
            gate = await self.gate.run(workspace)
            if not gate.passed:
                raise ControllerError("integration gate failed: " + "; ".join(gate.diagnostics))

        self.state.prepare_integration(
            request_id=request.request_id,
            expected_frontier_oid=frontier_oid,
            integration_oid=action.commit_oid,
        )
        git.update_ref(
            "refs/dev-troupe/frontier", action.commit_oid, frontier_oid
        )
        self.state.integrate_step(
            request_id=request.request_id,
            expected_frontier_oid=frontier_oid,
            integration_oid=action.commit_oid,
        )

    async def _recover_integrations(self, project: Project, git: ManagedGit) -> bool:
        recovered = False
        for intent in self.state.pending_integrations(project.project_id):
            actual = git.frontier()
            if actual == intent.expected_frontier_oid:
                git.update_ref(
                    "refs/dev-troupe/frontier",
                    intent.integration_oid,
                    intent.expected_frontier_oid,
                )
            elif actual != intent.integration_oid:
                raise ControllerError("canonical Git ref diverged from integration intent")
            self.state.integrate_step(
                request_id=intent.request_id,
                expected_frontier_oid=intent.expected_frontier_oid,
                integration_oid=intent.integration_oid,
            )
            recovered = True
        return recovered

    def _pm_specs(
        self, project_id: str, git: ManagedGit
    ) -> tuple[dict[str, object], ...]:
        documents = []
        for record in self.state.specs(project_id):
            spec_id = str(record["spec_id"])
            blob_oid = str(record["blob_oid"])
            spec = parse_design_spec(
                git.read_blob_object(blob_oid), expected_spec_id=spec_id
            )
            documents.append({**record, "title": spec.title, "markdown": spec.markdown})
        return tuple(documents)

    async def _publish_checkpoints(self, project_id: str, git: ManagedGit) -> bool:
        published = False
        project = self.state.get_project(project_id)
        for intent in self.state.pending_publications(project_id):
            try:
                git.create_checkpoint_ref(intent.checkpoint_id, intent.snapshot_oid)
                pull_request = await self.publisher.publish(
                    PublishPullRequest(
                        idempotency_key=f"{project_id}:{intent.checkpoint_id}",
                        repository=project.repository,
                        git_dir=project.git_dir,
                        base_branch=self.default_branch,
                        head_branch=intent.branch,
                        head_oid=intent.snapshot_oid,
                        title=intent.title,
                        body=intent.body,
                    )
                )
                if (
                    pull_request.head_branch != intent.branch
                    or pull_request.head_oid != intent.snapshot_oid
                ):
                    raise ControllerError(
                        "Pull Request publisher returned the wrong head"
                    )
                self.state.mark_checkpoint_submitted(
                    intent.checkpoint_id, pull_request
                )
                published = True
            except Exception as error:  # noqa: BLE001 - publishers are provider ports.
                try:
                    self.state.fail_publication(
                        intent.checkpoint_id,
                        f"{type(error).__name__}: {error}",
                    )
                except StateConflict:
                    pass
        return published

    def _git(self, project: Project) -> ManagedGit:
        return ManagedGit(
            git_dir=Path(project.git_dir),
            workspace_root=self.workspace_root / project.project_id,
        )
