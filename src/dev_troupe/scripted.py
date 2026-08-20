from __future__ import annotations

import subprocess
from pathlib import Path

from .domain import (
    AcceptanceCriterion,
    AcVerdict,
    ArtifactSpec,
    CandidateDelivery,
    Clarify,
    Evidence,
    FeatureRef,
    GateResult,
    GraphNode,
    IntegrationCandidate,
    NewCheckpoint,
    NewStep,
    NoChange,
    Project,
    ProjectAction,
    PublishCheckpoint,
    PullRequestRecord,
    RequestKind,
    ReviewDecision,
    UpdateGraph,
)
from .ports import (
    BuilderInvocation,
    BuilderPort,
    GatePort,
    ProjectManagerInvocation,
    ProjectManagerPort,
    PublishPullRequest,
    PullRequestPublisher,
    ReviewerInvocation,
    ReviewerPort,
    StepGroupActors,
    StepGroupFactory,
)


def _git(workspace: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=workspace,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()


class ScriptedProjectManager(ProjectManagerPort):
    async def act(self, invocation: ProjectManagerInvocation) -> ProjectAction:
        request = invocation.request
        if request.kind is RequestKind.SPEC:
            spec_id = str(request.payload["spec_id"])
            blob_oid = str(request.payload["spec_blob_oid"])
            feature_ids = tuple(str(item) for item in request.payload["feature_ids"])
            steps: list[NewStep] = []
            for feature_id in feature_ids:
                suffix = f"-{blob_oid[:8]}" if request.payload.get("is_revision") else ""
                local_ref = f"step-{feature_id}{suffix}"
                artifact_id = f"artifact-{feature_id}"
                ac_id = f"ac-{feature_id}"
                artifact_path = f"artifacts/{spec_id}/{feature_id}.txt"
                steps.append(
                    NewStep(
                        local_ref=local_ref,
                        work=f"Implement {spec_id}#{feature_id}",
                        artifacts=(
                            ArtifactSpec(
                                artifact_id=artifact_id,
                                path=artifact_path,
                                description=f"Implementation marker for {feature_id}",
                            ),
                        ),
                        feature_refs=(
                            FeatureRef(
                                spec_id=spec_id,
                                feature_id=feature_id,
                                spec_blob_oid=blob_oid,
                            ),
                        ),
                        acceptance_criteria=(
                            AcceptanceCriterion(
                                ac_id=ac_id,
                                assertion=f"{artifact_path} records the implementation",
                            ),
                        ),
                    )
                )
            if not steps:
                return NoChange("Spec has no Features requiring implementation")
            checkpoint_ref = f"checkpoint-{spec_id}-{blob_oid[:8]}"
            replaceable = {
                "pending",
                "running",
                "paused",
                "waiting_for_decision",
                "failed",
                "accepted",
                "queued",
            }
            related = {
                node.node_id
                for node in invocation.nodes
                if node.kind.value == "step"
                and node.status.value in replaceable
                and any(
                    reference["spec_id"] == spec_id
                    for reference in node.definition["feature_refs"]
                )
            }
            changed = True
            while changed:
                prior = len(related)
                related.update(
                    node.node_id
                    for node in invocation.nodes
                    if node.status.value in replaceable
                    and set(node.dependencies) & related
                )
                changed = len(related) != prior
            terminated = tuple(
                node.node_id for node in invocation.nodes if node.node_id in related
            )
            return UpdateGraph(
                steps=tuple(steps),
                checkpoints=(
                    NewCheckpoint(
                        local_ref=checkpoint_ref,
                        title=f"Implement {spec_id}",
                        goal=f"Deliver the accepted Features in {spec_id}",
                        dependencies=tuple(step.local_ref for step in steps),
                    ),
                ),
                terminate_node_ids=terminated,
                resolved_attention_ids=tuple(
                    attention.attention_id
                    for attention in invocation.attentions
                    if attention.node_id in related
                ),
            )
        if request.kind is RequestKind.ASK:
            return Clarify(
                content=(
                    "Continue within the existing Step scope; use the current Spec and "
                    "record the chosen interpretation in the next candidate."
                )
            )
        if request.kind is RequestKind.INTEGRATE:
            if invocation.workspace is None:
                raise RuntimeError("integration workspace is required")
            candidate_oid = str(request.payload["candidate_oid"])
            _git(invocation.workspace, "cherry-pick", candidate_oid)
            return IntegrationCandidate(
                commit_oid=_git(invocation.workspace, "rev-parse", "HEAD")
            )
        if request.kind is RequestKind.CHECKPOINT:
            checkpoint_id = str(request.payload["checkpoint_id"])
            checkpoint = next(
                node for node in invocation.nodes if node.node_id == checkpoint_id
            )
            return PublishCheckpoint(
                title=str(checkpoint.definition["title"]),
                body=(
                    f"{checkpoint.definition['goal']}\n\n"
                    f"dev-troupe checkpoint: `{checkpoint_id}`\n"
                    f"snapshot: `{request.payload['snapshot_oid']}`\n"
                ),
            )
        return NoChange(f"scripted PM does not act on {request.kind}")


class ScriptedBuilder(BuilderPort):
    async def build(self, invocation: BuilderInvocation) -> CandidateDelivery:
        artifact_evidence: dict[str, Evidence] = {}
        for artifact in invocation.step.definition["artifacts"]:
            path = invocation.workspace / str(artifact["path"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                f"{invocation.step.definition['work']}\n"
                f"execution={invocation.execution.execution_id}\n",
                encoding="utf-8",
            )
            artifact_evidence[str(artifact["artifact_id"])] = Evidence(
                claim=str(artifact["description"]),
                paths=(str(artifact["path"]),),
            )
        _git(invocation.workspace, "add", ".")
        if _git(invocation.workspace, "diff", "--cached", "--name-only"):
            _git(
                invocation.workspace,
                "commit",
                "-m",
                f"implement: {invocation.step.node_id}",
            )
        candidate_oid = _git(invocation.workspace, "rev-parse", "HEAD")
        evidence_path = str(invocation.step.definition["artifacts"][0]["path"])
        acceptance_evidence = {
            str(criterion["ac_id"]): Evidence(
                claim=str(criterion["assertion"]),
                paths=(evidence_path,),
            )
            for criterion in invocation.step.definition["acceptance_criteria"]
        }
        return CandidateDelivery(
            commit_oid=candidate_oid,
            artifact_evidence=artifact_evidence,
            acceptance_evidence=acceptance_evidence,
        )


class ScriptedReviewer(ReviewerPort):
    async def review(self, invocation: ReviewerInvocation) -> ReviewDecision:
        verdicts = tuple(
            AcVerdict(
                ac_id=str(criterion["ac_id"]),
                accepted=True,
                evidence=invocation.candidate.acceptance_evidence[
                    str(criterion["ac_id"])
                ],
            )
            for criterion in invocation.step.definition["acceptance_criteria"]
        )
        return ReviewDecision(verdicts=verdicts, findings=())


class ScriptedStepGroupFactory(StepGroupFactory):
    def create(
        self,
        project: Project,
        step: GraphNode,
        workspace: Path,
    ) -> StepGroupActors:
        del project, step, workspace
        return StepGroupActors(builder=ScriptedBuilder(), reviewer=ScriptedReviewer())


class AlwaysPassGate(GatePort):
    async def run(self, workspace: Path) -> GateResult:
        del workspace
        return GateResult(passed=True)


class FakePullRequestPublisher(PullRequestPublisher):
    def __init__(self) -> None:
        self.records: dict[str, PullRequestRecord] = {}

    async def publish(self, request: PublishPullRequest) -> PullRequestRecord:
        existing = self.records.get(request.idempotency_key)
        if existing is not None:
            return existing
        number = len(self.records) + 1
        record = PullRequestRecord(
            pr_id=f"pr-{number}",
            url=f"https://example.invalid/pulls/{number}",
            base_branch=request.base_branch,
            head_branch=request.head_branch,
            head_oid=request.head_oid,
        )
        self.records[request.idempotency_key] = record
        return record
