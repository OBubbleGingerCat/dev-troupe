import sqlite3
from pathlib import Path

import pytest

from dev_troupe.domain import (
    AcceptanceCriterion,
    ArtifactSpec,
    AttentionStatus,
    ExecutionStatus,
    FeatureRef,
    NewCheckpoint,
    NewStep,
    NodeKind,
    NodeStatus,
    PullRequestRecord,
    RequestKind,
    RequestStatus,
    UpdateGraph,
)
from dev_troupe.state import (
    ProjectState,
    StateConflict,
    StateInvariantError,
)


def graph_update() -> UpdateGraph:
    feature = FeatureRef(
        spec_id="sample",
        feature_id="first",
        spec_blob_oid="b" * 40,
    )
    return UpdateGraph(
        steps=(
            NewStep(
                local_ref="left",
                work="Implement the left half",
                artifacts=(ArtifactSpec("left-artifact", "src/left.txt", "left"),),
                feature_refs=(feature,),
                acceptance_criteria=(AcceptanceCriterion("left-ac", "left exists"),),
            ),
            NewStep(
                local_ref="right",
                work="Implement the right half",
                artifacts=(
                    ArtifactSpec("right-artifact", "src/right.txt", "right"),
                ),
                feature_refs=(feature,),
                acceptance_criteria=(AcceptanceCriterion("right-ac", "right exists"),),
            ),
        ),
        checkpoints=(
            NewCheckpoint(
                local_ref="stage-one",
                title="Stage one",
                goal="Deliver both halves",
                dependencies=("left", "right"),
            ),
        ),
    )


def create_project(state: ProjectState) -> str:
    state.create_project(
        project_id="project-1",
        repository="/repository",
        git_dir="/managed.git",
        frontier_oid="0" * 40,
        spec_id="sample",
        spec_blob_oid="b" * 40,
        source_commit_oid="0" * 40,
        feature_ids=("first",),
    )
    return "project-1"


def test_parallel_steps_converge_on_one_checkpoint_and_survive_restart(
    tmp_path: Path,
) -> None:
    database = tmp_path / "state.sqlite3"
    state = ProjectState(database)
    project_id = create_project(state)
    spec_request = state.claim_next_request(project_id)
    assert spec_request is not None
    mapping = state.apply_graph_update(
        project_id=project_id,
        request_id=spec_request.request_id,
        update=graph_update(),
    )

    ready = state.ready_nodes(project_id)
    assert {node.node_id for node in ready} == {mapping["left"], mapping["right"]}
    assert {node.kind for node in ready} == {NodeKind.STEP}

    for index, node in enumerate(ready, start=1):
        execution = state.start_step(node.node_id)
        candidate_oid = str(index) * 40
        state.set_execution_state(
            execution.execution_id,
            expected=ExecutionStatus.BUILDING,
            target=ExecutionStatus.PRE_REVIEW,
            candidate_oid=candidate_oid,
        )
        state.set_execution_state(
            execution.execution_id,
            expected=ExecutionStatus.PRE_REVIEW,
            target=ExecutionStatus.REVIEWING,
        )
        state.accept_step(
            execution_id=execution.execution_id,
            generation=execution.generation,
            candidate_oid=candidate_oid,
            review={"accepted": True},
        )

    assert state.queue_ready_checkpoints(project_id) == ()
    first_integration = state.claim_next_request(project_id)
    assert first_integration is not None
    assert first_integration.kind is RequestKind.INTEGRATE
    state.integrate_step(
        request_id=first_integration.request_id,
        expected_frontier_oid="0" * 40,
        integration_oid="a" * 40,
    )
    assert state.queue_ready_checkpoints(project_id) == ()

    second_integration = state.claim_next_request(project_id)
    assert second_integration is not None
    assert second_integration.kind is RequestKind.INTEGRATE
    state.integrate_step(
        request_id=second_integration.request_id,
        expected_frontier_oid="a" * 40,
        integration_oid="c" * 40,
    )

    (checkpoint_request,) = state.queue_ready_checkpoints(project_id)
    checkpoint = state.get_node(mapping["stage-one"])
    assert checkpoint.status is NodeStatus.QUEUED
    assert checkpoint.snapshot_oid == "c" * 40
    claimed = state.claim_next_request(project_id)
    assert claimed == checkpoint_request.__class__(
        request_id=checkpoint_request.request_id,
        project_id=checkpoint_request.project_id,
        sequence=checkpoint_request.sequence,
        kind=checkpoint_request.kind,
        status=RequestStatus.PROCESSING,
        payload=checkpoint_request.payload,
        attempt=1,
    )
    intent = state.accept_checkpoint_action(
        request_id=claimed.request_id,
        branch="dev-troupe/project-1/checkpoint/stage-one",
        title="Stage one",
        body="Both halves are ready.",
    )
    assert intent.snapshot_oid == "c" * 40
    state.mark_checkpoint_submitted(
        mapping["stage-one"],
        PullRequestRecord(
            pr_id="pr-1",
            url="https://example.test/pr/1",
            base_branch="main",
            head_branch=intent.branch,
            head_oid=intent.snapshot_oid,
        ),
    )
    state.close()

    with ProjectState(database) as recovered:
        assert recovered.get_project(project_id).frontier_oid == "c" * 40
        assert recovered.get_node(mapping["stage-one"]).status is NodeStatus.SUBMITTED
        assert recovered.get_publication_intent(mapping["stage-one"]).pr_id == "pr-1"
        assert [request.status for request in recovered.requests(project_id)] == [
            RequestStatus.COMPLETED,
            RequestStatus.COMPLETED,
            RequestStatus.COMPLETED,
            RequestStatus.COMPLETED,
        ]


def test_graph_update_rejects_steps_without_checkpoint_coverage(tmp_path: Path) -> None:
    state = ProjectState(tmp_path / "state.sqlite3")
    project_id = create_project(state)
    request = state.claim_next_request(project_id)
    assert request is not None
    update = graph_update()

    with pytest.raises(StateInvariantError, match="every new Step"):
        state.apply_graph_update(
            project_id=project_id,
            request_id=request.request_id,
            update=UpdateGraph(steps=update.steps),
        )

    assert state.nodes(project_id) == ()
    assert state.requests(project_id)[0].status is RequestStatus.PROCESSING


def test_spec_versions_require_compare_and_swap_and_are_idempotent(
    tmp_path: Path,
) -> None:
    state = ProjectState(tmp_path / "state.sqlite3")
    project_id = create_project(state)

    assert (
        state.register_spec(
            project_id=project_id,
            spec_id="sample",
            blob_oid="b" * 40,
            source_commit_oid="0" * 40,
            feature_ids=("first",),
        )
        is None
    )
    with pytest.raises(StateConflict, match="requires expected_current_blob_oid"):
        state.register_spec(
            project_id=project_id,
            spec_id="sample",
            blob_oid="c" * 40,
            source_commit_oid="1" * 40,
            feature_ids=("first",),
        )

    revision = state.register_spec(
        project_id=project_id,
        spec_id="sample",
        blob_oid="c" * 40,
        source_commit_oid="1" * 40,
        feature_ids=("first",),
        expected_current_blob_oid="b" * 40,
    )

    assert revision is not None
    assert revision.payload["is_revision"] is True
    assert revision.payload["previous_spec_blob_oid"] == "b" * 40
    assert [item["blob_oid"] for item in state.spec_history(project_id)] == [
        "b" * 40,
        "c" * 40,
    ]


def test_restart_requeues_actor_work_and_increments_step_generation(
    tmp_path: Path,
) -> None:
    database = tmp_path / "state.sqlite3"
    state = ProjectState(database)
    project_id = create_project(state)
    request = state.claim_next_request(project_id)
    assert request is not None
    mapping = state.apply_graph_update(
        project_id=project_id,
        request_id=request.request_id,
        update=graph_update(),
    )
    first = state.start_step(mapping["left"])
    state.close()

    with ProjectState(database) as recovered:
        recovered.recover_after_restart(project_id)
        interrupted = recovered.get_execution(first.execution_id)
        assert interrupted.status is ExecutionStatus.TERMINATED
        assert interrupted.review["recovered_after_restart"] is True
        assert recovered.get_node(mapping["left"]).status is NodeStatus.PENDING

        restarted = recovered.start_step(mapping["left"])
        assert restarted.execution_id == first.execution_id
        assert restarted.generation == 2
        with pytest.raises(StateConflict, match="generation changed"):
            recovered.record_step_attention(
                execution_id=first.execution_id,
                generation=1,
                question="stale",
                reason="late Actor output",
                attempts=(),
            )


def test_attention_clarification_restarts_step_with_durable_context(
    tmp_path: Path,
) -> None:
    state = ProjectState(tmp_path / "state.sqlite3")
    project_id = create_project(state)
    request = state.claim_next_request(project_id)
    assert request is not None
    mapping = state.apply_graph_update(
        project_id=project_id,
        request_id=request.request_id,
        update=graph_update(),
    )
    execution = state.start_step(mapping["left"])
    attention = state.record_step_attention(
        execution_id=execution.execution_id,
        generation=execution.generation,
        question="Which format should be used?",
        reason="The Step does not say.",
        attempts=("Read the current Spec",),
    )
    ask = state.claim_next_request(project_id)
    assert ask is not None and ask.kind is RequestKind.ASK

    state.answer_attention(
        request_id=ask.request_id,
        expected_attempt=ask.attempt,
        attention_id=attention.attention_id,
        resolution="Use the existing plain-text format.",
    )

    assert state.get_attention(attention.attention_id).status is AttentionStatus.RESOLVED
    assert state.get_node(mapping["left"]).status is NodeStatus.PENDING
    restarted = state.start_step(mapping["left"])
    assert restarted.generation == 2
    assert restarted.review["clarifications"] == [
        {
            "question": "Which format should be used?",
            "resolution": "Use the existing plain-text format.",
        }
    ]


def test_spec_revision_can_replace_waiting_work_without_losing_history(
    tmp_path: Path,
) -> None:
    state = ProjectState(tmp_path / "state.sqlite3")
    project_id = create_project(state)
    initial_request = state.claim_next_request(project_id)
    assert initial_request is not None
    initial = state.apply_graph_update(
        project_id=project_id,
        request_id=initial_request.request_id,
        update=graph_update(),
    )
    execution = state.start_step(initial["left"])
    attention = state.record_step_attention(
        execution_id=execution.execution_id,
        generation=execution.generation,
        question="The old design is incomplete.",
        reason="A product decision is required.",
        attempts=(),
    )
    ask = state.claim_next_request(project_id)
    assert ask is not None
    state.escalate_attention(
        request_id=ask.request_id,
        expected_attempt=ask.attempt,
        attention_id=attention.attention_id,
        question="Please revise the incomplete design.",
    )
    state.register_spec(
        project_id=project_id,
        spec_id="sample",
        blob_oid="c" * 40,
        source_commit_oid="1" * 40,
        feature_ids=("first",),
        expected_current_blob_oid="b" * 40,
    )
    revision_request = state.claim_next_request(project_id)
    assert revision_request is not None and revision_request.kind is RequestKind.SPEC
    revised = UpdateGraph(
        steps=(
            NewStep(
                local_ref="replacement",
                work="Implement the revised Feature",
                artifacts=(
                    ArtifactSpec("replacement", "src/replacement.txt", "replacement"),
                ),
                feature_refs=(
                    FeatureRef("sample", "first", "c" * 40),
                ),
                acceptance_criteria=(
                    AcceptanceCriterion("replacement-ac", "replacement exists"),
                ),
            ),
        ),
        checkpoints=(
            NewCheckpoint(
                local_ref="replacement-pr",
                title="Revised stage",
                goal="Deliver the revision",
                dependencies=("replacement",),
            ),
        ),
        terminate_node_ids=(initial["left"], initial["stage-one"]),
        resolved_attention_ids=(attention.attention_id,),
    )

    mapping = state.apply_graph_update(
        project_id=project_id,
        request_id=revision_request.request_id,
        update=revised,
    )

    assert state.get_node(initial["left"]).status is NodeStatus.TERMINATED
    assert state.get_node(initial["stage-one"]).status is NodeStatus.TERMINATED
    assert state.get_attention(attention.attention_id).status is AttentionStatus.RESOLVED
    assert state.get_node(mapping["replacement"]).status is NodeStatus.PENDING


def test_migration_backfills_runtime_columns_and_spec_history(tmp_path: Path) -> None:
    database = tmp_path / "legacy.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE projects(
            project_id TEXT PRIMARY KEY,
            repository TEXT NOT NULL UNIQUE,
            git_dir TEXT NOT NULL,
            frontier_oid TEXT NOT NULL,
            graph_fence INTEGER NOT NULL
        );
        CREATE TABLE specs(
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            spec_id TEXT NOT NULL,
            blob_oid TEXT NOT NULL,
            source_commit_oid TEXT NOT NULL,
            feature_ids_json TEXT NOT NULL,
            PRIMARY KEY(project_id, spec_id)
        );
        CREATE TABLE pm_requests(
            request_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            sequence INTEGER NOT NULL,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 0,
            UNIQUE(project_id, sequence)
        );
        CREATE TABLE audit_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            kind TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        INSERT INTO projects VALUES (
            'legacy', '/legacy', '/legacy.git',
            '0000000000000000000000000000000000000000', 0
        );
        INSERT INTO specs VALUES (
            'legacy', 'sample',
            'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
            '0000000000000000000000000000000000000000',
            '["first"]'
        );
        INSERT INTO pm_requests VALUES (
            'request-1', 'legacy', 1, 'spec', 'pending', '{}', 0
        );
        INSERT INTO audit_events(project_id, kind, payload_json)
        VALUES ('legacy', 'legacy_event', '{}');
        """
    )
    connection.close()

    with ProjectState(database) as state:
        assert state.get_project("legacy").status.value == "active"
        assert state.requests("legacy")[0].error is None
        assert state.spec_history("legacy")[0]["blob_oid"] == "b" * 40
        event = state.audit_events("legacy")[0]
        assert event["event_id"] == 1
        assert event["created_at"]
