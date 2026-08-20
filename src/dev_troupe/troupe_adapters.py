from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import troupe

from .domain import (
    AcceptanceCriterion,
    AcVerdict,
    ArtifactSpec,
    BuilderAsk,
    BuilderResult,
    CandidateDelivery,
    Clarify,
    Evidence,
    FeatureRef,
    Finding,
    FindingStatus,
    GraphNode,
    IntegrationCandidate,
    NewCheckpoint,
    NewStep,
    NoChange,
    Project,
    ProjectAction,
    PublishCheckpoint,
    RequestAttention,
    RequestKind,
    ReviewDecision,
    ReviewerAsk,
    ReviewerResult,
    UpdateGraph,
    to_json_object,
)
from .ports import (
    BuilderInvocation,
    BuilderPort,
    ProjectManagerInvocation,
    ProjectManagerPort,
    ReviewerInvocation,
    ReviewerPort,
    StepGroupActors,
    StepGroupFactory,
)


class ActorAdapterError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class AgentSettings:
    agent: Literal["codex", "claude", "kimi"]
    model: str
    effort: str | None

    def profile(self, workspace: Path) -> troupe.AgentProfile:
        return troupe.AgentProfile(
            agent=self.agent,
            workspace=workspace,
            model=self.model,
            effort=self.effort,
        )


class PayloadEffect(troupe.Effect):
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload


class PayloadActor(troupe.Actor):
    def emit(self, payload: dict[str, Any]) -> tuple[troupe.Effect, ...]:
        return (
            self.make_effect(
                PayloadEffect,
                effect_args=(payload,),
                effect_kwargs={},
            ),
        )


def _str(description: str, *, choices: list[str] | None = None) -> Any:
    return troupe.act_schema.StrValue(
        description=description,
        min_length=1,
        choices=choices,
    )


def _str_list(description: str, *, min_items: int = 0) -> Any:
    return troupe.act_schema.ListValue(
        _str("one string value"),
        description=description,
        min_items=min_items,
    )


def _evidence_fields(identifier_name: str) -> dict[str, Any]:
    return {
        identifier_name: _str(f"the exact {identifier_name} from the Step"),
        "claim": _str("what the cited evidence proves"),
        "paths": _str_list(
            "repository-relative paths containing the evidence",
            min_items=1,
        ),
    }


def _finding_value() -> Any:
    return troupe.act_schema.ObjectValue(
        description="one maintained Review finding",
        fields={
            "finding_id": _str("stable finding identifier"),
            "ac_ids": _str_list("Acceptance Criteria affected by the finding"),
            "problem": _str("specific review problem or clarified concern"),
            "status": _str(
                "current finding status",
                choices=[status.value for status in FindingStatus],
            ),
            "builder_response": troupe.act_schema.NullableValue(
                _str("Builder response, resolution, or pushback rationale")
            ),
        },
    )


def _graph_schema() -> dict[str, Any]:
    optional = troupe.act_schema.Field
    artifact = troupe.act_schema.ObjectValue(
        description="one expected repository artifact",
        fields={
            "artifact_id": _str("Step-local stable artifact identifier"),
            "path": _str("repository-relative path expected after implementation"),
            "description": _str("observable artifact content or behavior"),
        },
    )
    feature_ref = troupe.act_schema.ObjectValue(
        description="one exact Design Spec Feature reference",
        fields={
            "spec_id": _str("Design Spec ID"),
            "feature_id": _str("Feature ID"),
            "spec_blob_oid": _str("exact Design Spec Git blob OID"),
        },
    )
    criterion = troupe.act_schema.ObjectValue(
        description="one independently reviewable Acceptance Criterion",
        fields={
            "ac_id": _str("Step-local stable Acceptance Criterion identifier"),
            "assertion": _str("objective condition that must be demonstrated"),
        },
    )
    step = troupe.act_schema.ObjectValue(
        description="one independently executable implementation Step",
        fields={
            "local_ref": _str("unique local reference used by this graph update"),
            "work": _str("bounded implementation work"),
            "artifacts": troupe.act_schema.ListValue(
                artifact,
                description="complete expected artifact set",
                min_items=1,
            ),
            "feature_refs": troupe.act_schema.ListValue(
                feature_ref,
                description="Design Spec Features governing this Step",
                min_items=1,
            ),
            "acceptance_criteria": troupe.act_schema.ListValue(
                criterion,
                description="complete Acceptance Criteria set",
                min_items=1,
            ),
            "dependencies": _str_list(
                "local refs or existing node IDs that must complete first"
            ),
        },
    )
    checkpoint = troupe.act_schema.ObjectValue(
        description="a stage Pull Request checkpoint",
        fields={
            "local_ref": _str("unique local reference used by this graph update"),
            "title": _str("concise stage Pull Request title"),
            "goal": _str("coherent stage outcome represented by this checkpoint"),
            "dependencies": _str_list(
                "nodes that must complete before snapshotting the frontier",
                min_items=1,
            ),
        },
    )
    return {
        "kind": _str("graph response kind", choices=["update_graph", "no_change"]),
        "steps": troupe.act_schema.ListValue(
            step,
            description="new implementation Steps",
            min_items=0,
        ),
        "checkpoints": troupe.act_schema.ListValue(
            checkpoint,
            description="new PR checkpoints covering every new Step",
            min_items=0,
        ),
        "terminate_node_ids": _str_list(
            "existing unfinished node IDs made obsolete by this Spec revision"
        ),
        "resolved_attention_ids": _str_list(
            "Attention IDs explicitly resolved by this graph update"
        ),
        "reason": optional(
            _str("why the submitted Spec requires no execution graph change"),
            required=False,
        ),
    }


def _pm_ask_schema() -> dict[str, Any]:
    optional = troupe.act_schema.Field
    result = {
        "kind": _str(
            "PM response kind",
            choices=[
                "update_graph",
                "clarify",
                "request_attention",
                "no_change",
            ],
        ),
        "content": optional(
            _str("clarification to pass back to the Step Group"),
            required=False,
        ),
        "question": optional(
            _str("refined question for the external Agent"),
            required=False,
        ),
        "reason": optional(
            _str("why the PM cannot resolve the question"),
            required=False,
        ),
    }
    graph_fields = _graph_schema()
    result.update(
        {
            name: optional(graph_fields[name], required=False)
            for name in (
                "steps",
                "checkpoints",
                "terminate_node_ids",
                "resolved_attention_ids",
            )
        }
    )
    return result


def _builder_schema() -> dict[str, Any]:
    optional = troupe.act_schema.Field
    return {
        "kind": _str("result kind", choices=["candidate", "ask"]),
        "commit_oid": optional(_str("candidate workspace HEAD commit OID"), required=False),
        "artifact_evidence": optional(
            troupe.act_schema.ListValue(
                troupe.act_schema.ObjectValue(
                    description="evidence for one expected artifact",
                    fields=_evidence_fields("artifact_id"),
                ),
                description="evidence covering every expected artifact",
            ),
            required=False,
        ),
        "acceptance_evidence": optional(
            troupe.act_schema.ListValue(
                troupe.act_schema.ObjectValue(
                    description="evidence for one Acceptance Criterion",
                    fields=_evidence_fields("ac_id"),
                ),
                description="evidence covering every Acceptance Criterion",
            ),
            required=False,
        ),
        "findings": optional(
            troupe.act_schema.ListValue(
                _finding_value(),
                description="the complete maintained Review finding table",
            ),
            required=False,
        ),
        "question": optional(_str("one question requiring PM clarification"), required=False),
        "reason": optional(_str("why implementation cannot proceed"), required=False),
        "attempts": optional(_str_list("attempts already made"), required=False),
    }


def _reviewer_schema() -> dict[str, Any]:
    optional = troupe.act_schema.Field
    verdict = troupe.act_schema.ObjectValue(
        description="verdict for exactly one Acceptance Criterion",
        fields={
            "ac_id": _str("exact Acceptance Criterion identifier"),
            "accepted": troupe.act_schema.BoolValue(
                description="whether this criterion is demonstrated"
            ),
            "evidence": troupe.act_schema.ObjectValue(
                description="review evidence for the verdict",
                fields={
                    "claim": _str("what the cited evidence proves"),
                    "paths": _str_list(
                        "repository-relative evidence paths",
                        min_items=1,
                    ),
                },
            ),
            "finding_ids": _str_list("findings explaining a rejected verdict"),
        },
    )
    return {
        "kind": _str("result kind", choices=["review", "ask"]),
        "verdicts": optional(
            troupe.act_schema.ListValue(
                verdict,
                description="one verdict for every Acceptance Criterion",
                min_items=1,
            ),
            required=False,
        ),
        "findings": optional(
            troupe.act_schema.ListValue(
                _finding_value(),
                description="the complete maintained Review finding table",
            ),
            required=False,
        ),
        "question": optional(_str("one question requiring PM clarification"), required=False),
        "reason": optional(_str("why review cannot proceed"), required=False),
        "attempts": optional(_str_list("attempts already made"), required=False),
    }


class ProjectManagerActor(PayloadActor):
    async def cued(self, cue: troupe.Cue) -> tuple[troupe.Effect, ...]:
        instruction = dict(cue.instruction)
        request = _object(instruction.get("request"), "request")
        kind = RequestKind(_text(request.get("kind"), "request.kind"))
        context = json.dumps(instruction, sort_keys=True, separators=(",", ":"))
        invariant = (
            "You are the Project Manager for one dev-troupe Project. Treat committed "
            "Design Specs as product truth. Do not change the graph merely to improve "
            "style or churn work; change it only when the current request requires an "
            "executable response. The context_path names a controller-generated read-only "
            "activation snapshot; inspect it on demand and never treat edits to it as state. "
            "Return only through the structured result tool. "
        )
        if kind is RequestKind.SPEC:
            script = invariant + (
                "Read the exact submitted Spec from the activation snapshot. For a new "
                "Spec, add bounded Steps and objective ACs. For a "
                "revision, retain valid unfinished work, terminate only obsolete unfinished "
                "nodes, and append replacement Steps/checkpoints; never mutate integrated or "
                "submitted history. Resolve an Attention only when this Spec actually answers "
                "it. Use kind=update_graph for changes, or kind=no_change with a concrete "
                "reason when the current frontier and graph already satisfy the submission. "
                "Every new Step must feed at least one new PR checkpoint. Independent "
                "Features may be separate roots. Use local refs for new dependencies and "
                "existing node IDs for existing dependencies. Context JSON: " + context
            )
            payload = await self.act(script=script, output_schema=_graph_schema())
        elif kind is RequestKind.ASK:
            script = invariant + (
                "A Builder or Reviewer has asked a product/plan question. Inspect the exact "
                "Attention and current Spec context. Return clarify with a concrete bounded "
                "answer when the Spec and existing decisions determine it. Return "
                "update_graph when a technical replanning can resolve the block without a "
                "new product decision; terminate obsolete unfinished nodes, add bounded "
                "replacements and checkpoints, and explicitly resolve the Attention when "
                "appropriate. Return "
                "request_attention when an external product decision is genuinely required; "
                "do not invent one merely to avoid thinking. Return no_change only when the "
                "existing Attention remains correctly open. Context JSON: " + context
            )
            payload = await self.act(script=script, output_schema=_pm_ask_schema())
        elif kind is RequestKind.INTEGRATE:
            script = invariant + (
                "Integrate the accepted candidate into the supplied integration workspace "
                "at its current HEAD. Use Git, resolve ordinary conflicts according to the "
                "Spec and current implementation, run appropriate tests, leave a clean "
                "worktree, and return the resulting HEAD commit OID. Context JSON: " + context
            )
            payload = await self.act(
                script=script,
                output_schema={"commit_oid": _str("clean integration workspace HEAD OID")},
            )
        elif kind is RequestKind.CHECKPOINT:
            script = invariant + (
                "Prepare the title and body for the ready stage Pull Request. Summarize the "
                "checkpoint goal, included completed work, and validation without changing "
                "Git or publishing anything yourself. Context JSON: " + context
            )
            payload = await self.act(
                script=script,
                output_schema={
                    "title": _str("stage Pull Request title"),
                    "body": _str("stage Pull Request Markdown body"),
                },
            )
        else:
            raise ActorAdapterError(f"unsupported PM request kind: {kind}")
        return self.emit(payload)


class BuilderActor(PayloadActor):
    async def cued(self, cue: troupe.Cue) -> tuple[troupe.Effect, ...]:
        context = json.dumps(
            dict(cue.instruction), sort_keys=True, separators=(",", ":")
        )
        payload = await self.act(
            script=(
                "You are the Builder in an isolated dev-troupe Step Group. Work only on "
                "the supplied Step and its governing Design Spec Features. Inspect the "
                "repository, implement the Step, run appropriate tests, stage and commit "
                "the complete candidate, and leave the worktree clean. The candidate may "
                "change only the repository paths declared in Step artifacts (or children "
                "of a declared artifact directory). Do not commit planning or scratch "
                "files, and remove temporary files before returning. Maintain the full "
                "Review finding table: resolve valid findings or mark clearly unreasonable "
                "or out-of-scope findings as pushback with a rationale. Return candidate "
                "evidence for every artifact and AC. Use kind=ask only when the Step cannot "
                "proceed without a Project Manager decision. Return only through the "
                "structured result tool. Context JSON: " + context
            ),
            output_schema=_builder_schema(),
        )
        return self.emit(payload)


class ReviewerActor(PayloadActor):
    async def cued(self, cue: troupe.Cue) -> tuple[troupe.Effect, ...]:
        context = json.dumps(
            dict(cue.instruction), sort_keys=True, separators=(",", ":")
        )
        payload = await self.act(
            script=(
                "You are the Reviewer in an isolated dev-troupe Step Group. Do not modify "
                "the repository. Inspect the candidate at workspace HEAD and run read-only "
                "checks as needed. Return exactly one verdict for every Step AC and maintain "
                "the complete finding table. A rejected verdict must cite a finding. Review "
                "only the Step, referenced Features, expected artifacts, and ACs. For a "
                "Builder pushback, clarify and reopen the finding when the concern remains "
                "valid, or withdraw it when the request was unreasonable or out of scope. "
                "Use kind=ask only when review cannot proceed without a Project Manager "
                "decision. Return only through the structured result tool. Context JSON: "
                + context
            ),
            output_schema=_reviewer_schema(),
        )
        return self.emit(payload)


class TroupeProjectManager(ProjectManagerPort):
    def __init__(
        self,
        production: troupe.Production,
        settings: AgentSettings,
        workspace_root: Path,
    ) -> None:
        self.production = production
        self.settings = settings
        self.workspace_root = workspace_root
        self._handles: dict[str, troupe.ActorHandle] = {}

    async def act(self, invocation: ProjectManagerInvocation) -> ProjectAction:
        workspace = self.workspace_root / invocation.project.project_id
        workspace.mkdir(parents=True, exist_ok=True)
        handle = self._handles.get(invocation.project.project_id)
        if handle is None:
            handle = self.production.cast_actor(
                ProjectManagerActor,
                name=f"pm-{invocation.project.project_id}",
                agent_profile=self.settings.profile(workspace),
                actor_args=(),
                actor_kwargs={},
            )
            self._handles[invocation.project.project_id] = handle
        context_path = _write_pm_context(workspace, invocation)
        payload = await _cue_payload(
            handle,
            {
                "request": to_json_object(invocation.request),
                "context_path": str(context_path),
                "integration_workspace": (
                    None if invocation.workspace is None else str(invocation.workspace)
                ),
            },
        )
        return decode_project_action(invocation.request.kind, payload)


class TroupeBuilder(BuilderPort):
    def __init__(self, handle: troupe.ActorHandle) -> None:
        self.handle = handle

    async def build(self, invocation: BuilderInvocation) -> BuilderResult:
        payload = await _cue_payload(
            self.handle,
            {
                "project": to_json_object(invocation.project),
                "step": to_json_object(invocation.step),
                "execution": to_json_object(invocation.execution),
                "spec_contexts": [
                    to_json_object(context) for context in invocation.spec_contexts
                ],
                "workspace": str(invocation.workspace),
            },
        )
        return decode_builder_result(payload)


class TroupeReviewer(ReviewerPort):
    def __init__(self, handle: troupe.ActorHandle) -> None:
        self.handle = handle

    async def review(self, invocation: ReviewerInvocation) -> ReviewerResult:
        payload = await _cue_payload(
            self.handle,
            {
                "project": to_json_object(invocation.project),
                "step": to_json_object(invocation.step),
                "execution": to_json_object(invocation.execution),
                "candidate": to_json_object(invocation.candidate),
                "gate": to_json_object(invocation.gate),
                "spec_contexts": [
                    to_json_object(context) for context in invocation.spec_contexts
                ],
                "workspace": str(invocation.workspace),
            },
        )
        return decode_reviewer_result(payload)


class TroupeStepGroupFactory(StepGroupFactory):
    def __init__(
        self,
        production: troupe.Production,
        *,
        builder: AgentSettings,
        reviewer: AgentSettings,
    ) -> None:
        self.production = production
        self.builder = builder
        self.reviewer = reviewer

    def create(
        self,
        project: Project,
        step: GraphNode,
        workspace: Path,
    ) -> StepGroupActors:
        del project
        actor_suffix = workspace.name.rsplit("-", 1)[-1]
        builder = self.production.cast_actor(
            BuilderActor,
            name=f"builder-{step.node_id}-{actor_suffix}",
            agent_profile=self.builder.profile(workspace),
            actor_args=(),
            actor_kwargs={},
        )
        reviewer = self.production.cast_actor(
            ReviewerActor,
            name=f"reviewer-{step.node_id}-{actor_suffix}",
            agent_profile=self.reviewer.profile(workspace),
            actor_args=(),
            actor_kwargs={},
        )
        return StepGroupActors(
            builder=TroupeBuilder(builder),
            reviewer=TroupeReviewer(reviewer),
        )


async def _cue_payload(
    handle: troupe.ActorHandle,
    instruction: dict[str, Any],
) -> dict[str, Any]:
    effects = await handle.cue(instruction)
    if len(effects) != 1:
        raise ActorAdapterError("Actor must return exactly one Effect")
    payload = getattr(effects[0], "payload", None)
    return _object(payload, "Effect.payload")


def _pm_instruction(invocation: ProjectManagerInvocation) -> dict[str, Any]:
    return {
        "project": to_json_object(invocation.project),
        "request": to_json_object(invocation.request),
        "nodes": [to_json_object(node) for node in invocation.nodes],
        "specs": list(invocation.specs),
        "attentions": [to_json_object(attention) for attention in invocation.attentions],
        "workspace": None if invocation.workspace is None else str(invocation.workspace),
    }


def _write_pm_context(
    workspace: Path, invocation: ProjectManagerInvocation
) -> Path:
    context_directory = workspace / ".dev-troupe"
    context_directory.mkdir(parents=True, exist_ok=True)
    target = context_directory / (
        f"pm-{invocation.request.sequence}-{invocation.request.attempt}.json"
    )
    target.write_text(
        json.dumps(_pm_instruction(invocation), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    target.chmod(0o444)
    return target


def decode_project_action(kind: RequestKind, payload: dict[str, Any]) -> ProjectAction:
    if kind is RequestKind.SPEC:
        response_kind = _text(payload.get("kind", "update_graph"), "kind")
        if response_kind == "no_change":
            return NoChange(_text(payload.get("reason"), "reason"))
        if response_kind != "update_graph":
            raise ActorAdapterError(f"unknown PM graph response kind: {response_kind}")
        return _graph_action(payload)
    if kind is RequestKind.ASK:
        response_kind = _text(payload.get("kind"), "kind")
        if response_kind == "update_graph":
            return _graph_action(payload)
        if response_kind == "clarify":
            return Clarify(_text(payload.get("content"), "content"))
        if response_kind == "request_attention":
            return RequestAttention(_text(payload.get("question"), "question"))
        if response_kind == "no_change":
            return NoChange(_text(payload.get("reason"), "reason"))
        raise ActorAdapterError(f"unknown PM ask response kind: {response_kind}")
    if kind is RequestKind.INTEGRATE:
        return IntegrationCandidate(commit_oid=_text(payload.get("commit_oid"), "commit_oid"))
    if kind is RequestKind.CHECKPOINT:
        return PublishCheckpoint(
            title=_text(payload.get("title"), "title"),
            body=_text(payload.get("body"), "body"),
        )
    raise ActorAdapterError(f"unsupported PM response for {kind}")


def _graph_action(payload: dict[str, Any]) -> UpdateGraph:
    return UpdateGraph(
        steps=tuple(_new_step(value) for value in _array(payload.get("steps"), "steps")),
        checkpoints=tuple(
            _new_checkpoint(value)
            for value in _array(payload.get("checkpoints"), "checkpoints")
        ),
        terminate_node_ids=_text_tuple(
            payload.get("terminate_node_ids", []), "terminate_node_ids"
        ),
        resolved_attention_ids=_text_tuple(
            payload.get("resolved_attention_ids", []), "resolved_attention_ids"
        ),
    )


def decode_builder_result(payload: dict[str, Any]) -> BuilderResult:
    kind = _text(payload.get("kind"), "kind")
    if kind == "ask":
        return BuilderAsk(
            question=_text(payload.get("question"), "question"),
            reason=_text(payload.get("reason"), "reason"),
            attempts=_text_tuple(payload.get("attempts"), "attempts"),
        )
    if kind != "candidate":
        raise ActorAdapterError(f"unknown Builder result kind: {kind}")
    artifact_evidence = {
        _text(item.get("artifact_id"), "artifact_id"): _evidence(item)
        for item in _object_array(payload.get("artifact_evidence"), "artifact_evidence")
    }
    acceptance_evidence = {
        _text(item.get("ac_id"), "ac_id"): _evidence(item)
        for item in _object_array(
            payload.get("acceptance_evidence"), "acceptance_evidence"
        )
    }
    return CandidateDelivery(
        commit_oid=_text(payload.get("commit_oid"), "commit_oid"),
        artifact_evidence=artifact_evidence,
        acceptance_evidence=acceptance_evidence,
        findings=tuple(
            _finding(item)
            for item in _object_array(payload.get("findings", []), "findings")
        ),
    )


def decode_reviewer_result(payload: dict[str, Any]) -> ReviewerResult:
    kind = _text(payload.get("kind"), "kind")
    if kind == "ask":
        return ReviewerAsk(
            question=_text(payload.get("question"), "question"),
            reason=_text(payload.get("reason"), "reason"),
            attempts=_text_tuple(payload.get("attempts"), "attempts"),
        )
    if kind != "review":
        raise ActorAdapterError(f"unknown Reviewer result kind: {kind}")
    verdicts = []
    for item in _object_array(payload.get("verdicts"), "verdicts"):
        accepted = item.get("accepted")
        if not isinstance(accepted, bool):
            raise ActorAdapterError("accepted must be a boolean")
        verdicts.append(
            AcVerdict(
                ac_id=_text(item.get("ac_id"), "ac_id"),
                accepted=accepted,
                evidence=_evidence(_object(item.get("evidence"), "evidence")),
                finding_ids=_text_tuple(item.get("finding_ids"), "finding_ids"),
            )
        )
    return ReviewDecision(
        verdicts=tuple(verdicts),
        findings=tuple(
            _finding(item)
            for item in _object_array(payload.get("findings", []), "findings")
        ),
    )


def _new_step(value: Any) -> NewStep:
    item = _object(value, "step")
    return NewStep(
        local_ref=_text(item.get("local_ref"), "local_ref"),
        work=_text(item.get("work"), "work"),
        artifacts=tuple(
            ArtifactSpec(
                artifact_id=_text(artifact.get("artifact_id"), "artifact_id"),
                path=_text(artifact.get("path"), "path"),
                description=_text(artifact.get("description"), "description"),
            )
            for artifact in _object_array(item.get("artifacts"), "artifacts")
        ),
        feature_refs=tuple(
            FeatureRef(
                spec_id=_text(reference.get("spec_id"), "spec_id"),
                feature_id=_text(reference.get("feature_id"), "feature_id"),
                spec_blob_oid=_text(
                    reference.get("spec_blob_oid"), "spec_blob_oid"
                ),
            )
            for reference in _object_array(item.get("feature_refs"), "feature_refs")
        ),
        acceptance_criteria=tuple(
            AcceptanceCriterion(
                ac_id=_text(criterion.get("ac_id"), "ac_id"),
                assertion=_text(criterion.get("assertion"), "assertion"),
            )
            for criterion in _object_array(
                item.get("acceptance_criteria"), "acceptance_criteria"
            )
        ),
        dependencies=_text_tuple(item.get("dependencies"), "dependencies"),
    )


def _new_checkpoint(value: Any) -> NewCheckpoint:
    item = _object(value, "checkpoint")
    return NewCheckpoint(
        local_ref=_text(item.get("local_ref"), "local_ref"),
        title=_text(item.get("title"), "title"),
        goal=_text(item.get("goal"), "goal"),
        dependencies=_text_tuple(item.get("dependencies"), "dependencies"),
    )


def _evidence(item: dict[str, Any]) -> Evidence:
    return Evidence(
        claim=_text(item.get("claim"), "claim"),
        paths=_text_tuple(item.get("paths"), "paths"),
    )


def _finding(item: dict[str, Any]) -> Finding:
    response = item.get("builder_response")
    if response is not None and not isinstance(response, str):
        raise ActorAdapterError("builder_response must be a string or null")
    try:
        status = FindingStatus(_text(item.get("status"), "status"))
    except ValueError as error:
        raise ActorAdapterError("invalid finding status") from error
    return Finding(
        finding_id=_text(item.get("finding_id"), "finding_id"),
        ac_ids=_text_tuple(item.get("ac_ids"), "ac_ids"),
        problem=_text(item.get("problem"), "problem"),
        status=status,
        builder_response=response,
    )


def _object(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ActorAdapterError(f"{name} must be an object")
    return value


def _array(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list):
        raise ActorAdapterError(f"{name} must be an array")
    return value


def _object_array(value: Any, name: str) -> list[dict[str, Any]]:
    return [_object(item, f"{name} item") for item in _array(value, name)]


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ActorAdapterError(f"{name} must be a nonempty string")
    return value


def _text_tuple(value: Any, name: str) -> tuple[str, ...]:
    values = _array(value, name)
    return tuple(_text(item, f"{name} item") for item in values)
