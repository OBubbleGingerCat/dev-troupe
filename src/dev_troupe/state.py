from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path, PurePosixPath
from typing import Any, Self
from uuid import uuid4

from .domain import (
    Attention,
    AttentionStatus,
    ExecutionStatus,
    GraphNode,
    IntegrationIntent,
    NodeKind,
    NodeStatus,
    Project,
    ProjectRequest,
    ProjectStatus,
    PublicationIntent,
    PullRequestRecord,
    RequestKind,
    RequestStatus,
    StepExecution,
    UpdateGraph,
)


class StateConflict(RuntimeError):
    pass


class StateInvariantError(RuntimeError):
    pass


class ProjectState:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._connection = sqlite3.connect(path, isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._migrate()

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield self._connection
        except BaseException:
            self._connection.rollback()
            raise
        else:
            self._connection.commit()

    def create_project(
        self,
        *,
        project_id: str,
        repository: str,
        git_dir: str,
        frontier_oid: str,
        spec_id: str,
        spec_blob_oid: str,
        source_commit_oid: str,
        feature_ids: Sequence[str],
    ) -> ProjectRequest:
        payload = {
            "spec_id": spec_id,
            "spec_blob_oid": spec_blob_oid,
            "previous_spec_blob_oid": None,
            "source_commit_oid": source_commit_oid,
            "feature_ids": list(feature_ids),
        }
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT project_id FROM projects WHERE repository = ?", (repository,)
            ).fetchone()
            if existing is not None:
                raise StateConflict(f"repository already belongs to {existing['project_id']}")
            connection.execute(
                """
                INSERT INTO projects(
                    project_id, repository, git_dir, frontier_oid, graph_fence, status
                ) VALUES (?, ?, ?, ?, 0, ?)
                """,
                (project_id, repository, git_dir, frontier_oid, ProjectStatus.ACTIVE),
            )
            connection.execute(
                """
                INSERT INTO specs(
                    project_id, spec_id, blob_oid, source_commit_oid, feature_ids_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    spec_id,
                    spec_blob_oid,
                    source_commit_oid,
                    self._dump(list(feature_ids)),
                ),
            )
            connection.execute(
                """
                INSERT INTO spec_history(
                    project_id, spec_id, blob_oid, source_commit_oid, feature_ids_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    spec_id,
                    spec_blob_oid,
                    source_commit_oid,
                    self._dump(list(feature_ids)),
                ),
            )
            request = self._enqueue(
                connection,
                project_id=project_id,
                kind=RequestKind.SPEC,
                payload=payload,
            )
            self._audit(
                connection,
                project_id,
                "project_created",
                {
                    "repository": repository,
                    "frontier_oid": frontier_oid,
                    "spec_id": spec_id,
                    "spec_blob_oid": spec_blob_oid,
                },
            )
            return request

    def register_spec(
        self,
        *,
        project_id: str,
        spec_id: str,
        blob_oid: str,
        source_commit_oid: str,
        feature_ids: Sequence[str],
        expected_current_blob_oid: str | None = None,
    ) -> ProjectRequest | None:
        """Store the current Spec version and enqueue one idempotent PM request."""
        with self.transaction() as connection:
            project = connection.execute(
                "SELECT project_id FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if project is None:
                raise KeyError(project_id)
            current = connection.execute(
                "SELECT * FROM specs WHERE project_id = ? AND spec_id = ?",
                (project_id, spec_id),
            ).fetchone()
            current_blob = None if current is None else str(current["blob_oid"])
            if current_blob == blob_oid:
                return None
            if current_blob is not None and expected_current_blob_oid is None:
                raise StateConflict(
                    "a changed Spec requires expected_current_blob_oid"
                )
            if (
                expected_current_blob_oid is not None
                and current_blob != expected_current_blob_oid
            ):
                raise StateConflict("current Spec blob does not match the expected blob")
            previous_blob = current_blob
            values = (
                project_id,
                spec_id,
                blob_oid,
                source_commit_oid,
                self._dump(list(feature_ids)),
            )
            if current is None:
                connection.execute(
                    """
                    INSERT INTO specs(
                        project_id, spec_id, blob_oid, source_commit_oid, feature_ids_json
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    values,
                )
            else:
                connection.execute(
                    """
                    UPDATE specs
                    SET blob_oid = ?, source_commit_oid = ?, feature_ids_json = ?
                    WHERE project_id = ? AND spec_id = ?
                    """,
                    (blob_oid, source_commit_oid, self._dump(list(feature_ids)), project_id, spec_id),
                )
            connection.execute(
                """
                INSERT INTO spec_history(
                    project_id, spec_id, blob_oid, source_commit_oid, feature_ids_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                values,
            )
            request = self._enqueue(
                connection,
                project_id=project_id,
                kind=RequestKind.SPEC,
                payload={
                    "spec_id": spec_id,
                    "spec_blob_oid": blob_oid,
                    "previous_spec_blob_oid": previous_blob,
                    "source_commit_oid": source_commit_oid,
                    "feature_ids": list(feature_ids),
                    "is_revision": previous_blob is not None,
                },
            )
            self._audit(
                connection,
                project_id,
                "spec_submitted",
                {"spec_id": spec_id, "blob_oid": blob_oid, "previous_blob_oid": previous_blob},
            )
            return request

    def specs(self, project_id: str) -> tuple[dict[str, Any], ...]:
        rows = self._connection.execute(
            "SELECT * FROM specs WHERE project_id = ? ORDER BY spec_id", (project_id,)
        ).fetchall()
        return tuple(
            {
                "spec_id": str(row["spec_id"]),
                "blob_oid": str(row["blob_oid"]),
                "source_commit_oid": str(row["source_commit_oid"]),
                "feature_ids": self._load(row["feature_ids_json"]),
            }
            for row in rows
        )

    def spec_history(self, project_id: str) -> tuple[dict[str, Any], ...]:
        rows = self._connection.execute(
            "SELECT * FROM spec_history WHERE project_id = ? ORDER BY id", (project_id,)
        ).fetchall()
        return tuple(
            {
                "spec_id": str(row["spec_id"]),
                "blob_oid": str(row["blob_oid"]),
                "source_commit_oid": str(row["source_commit_oid"]),
                "feature_ids": self._load(row["feature_ids_json"]),
            }
            for row in rows
        )

    def get_project(self, project_id: str) -> Project:
        row = self._connection.execute(
            "SELECT * FROM projects WHERE project_id = ?", (project_id,)
        ).fetchone()
        if row is None:
            raise KeyError(project_id)
        return self._project(row)

    def find_project_by_repository(self, repository: str) -> Project | None:
        row = self._connection.execute(
            "SELECT * FROM projects WHERE repository = ?", (repository,)
        ).fetchone()
        return None if row is None else self._project(row)

    def list_projects(self) -> tuple[Project, ...]:
        rows = self._connection.execute(
            "SELECT * FROM projects ORDER BY project_id"
        ).fetchall()
        return tuple(self._project(row) for row in rows)

    def enqueue_request(
        self,
        *,
        project_id: str,
        kind: RequestKind,
        payload: dict[str, Any],
    ) -> ProjectRequest:
        with self.transaction() as connection:
            return self._enqueue(
                connection,
                project_id=project_id,
                kind=kind,
                payload=payload,
            )

    def claim_next_request(self, project_id: str) -> ProjectRequest | None:
        with self.transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM pm_requests
                WHERE project_id = ? AND status = ?
                  AND NOT EXISTS(
                    SELECT 1 FROM pm_requests earlier
                    WHERE earlier.project_id = pm_requests.project_id
                      AND earlier.sequence < pm_requests.sequence
                      AND earlier.status IN (?, ?, ?)
                  )
                ORDER BY sequence
                LIMIT 1
                """,
                (
                    project_id,
                    RequestStatus.PENDING,
                    RequestStatus.PENDING,
                    RequestStatus.PROCESSING,
                    RequestStatus.FAILED,
                ),
            ).fetchone()
            if row is None:
                return None
            attempt = int(row["attempt"]) + 1
            updated = connection.execute(
                """
                UPDATE pm_requests
                SET status = ?, attempt = ?
                WHERE request_id = ? AND status = ?
                """,
                (
                    RequestStatus.PROCESSING,
                    attempt,
                    row["request_id"],
                    RequestStatus.PENDING,
                ),
            )
            if updated.rowcount != 1:
                raise StateConflict("PM request was claimed concurrently")
            mutable = dict(row)
            mutable["status"] = RequestStatus.PROCESSING
            mutable["attempt"] = attempt
            request = self._request(mutable)
            self._audit(
                connection,
                project_id,
                "request_claimed",
                {
                    "request_id": request.request_id,
                    "kind": request.kind,
                    "attempt": attempt,
                },
            )
            return request

    def complete_request(
        self, request_id: str, *, expected_attempt: int | None = None
    ) -> None:
        with self.transaction() as connection:
            request = self._require_processing_request(
                connection, request_id, expected_attempt=expected_attempt
            )
            self._set_request_status(
                connection,
                request_id=request_id,
                expected=RequestStatus.PROCESSING,
                target=RequestStatus.COMPLETED,
            )
            self._audit(
                connection,
                request.project_id,
                "request_completed",
                {"request_id": request_id, "attempt": request.attempt},
            )

    def fail_request(
        self,
        request_id: str,
        error: str,
        *,
        expected_attempt: int | None = None,
    ) -> None:
        with self.transaction() as connection:
            request = self._require_processing_request(
                connection, request_id, expected_attempt=expected_attempt
            )
            connection.execute(
                "UPDATE pm_requests SET error = ? WHERE request_id = ?",
                (error, request_id),
            )
            self._set_request_status(
                connection,
                request_id=request_id,
                expected=RequestStatus.PROCESSING,
                target=RequestStatus.FAILED,
            )
            self._audit(
                connection,
                request.project_id,
                "request_failed",
                {"request_id": request_id, "error": error},
            )

    def record_request_failure(
        self,
        request_id: str,
        *,
        expected_attempt: int,
        error: str,
        max_attempts: int,
    ) -> RequestStatus:
        target = (
            RequestStatus.FAILED
            if expected_attempt >= max_attempts
            else RequestStatus.PENDING
        )
        with self.transaction() as connection:
            request = self._require_processing_request(
                connection,
                request_id,
                expected_attempt=expected_attempt,
            )
            updated = connection.execute(
                """
                UPDATE pm_requests SET status = ?, error = ?
                WHERE request_id = ? AND status = ? AND attempt = ?
                """,
                (
                    target,
                    error,
                    request_id,
                    RequestStatus.PROCESSING,
                    expected_attempt,
                ),
            )
            if updated.rowcount != 1:
                raise StateConflict("PM request attempt changed")
            self._audit(
                connection,
                request.project_id,
                "request_attempt_failed",
                {
                    "request_id": request_id,
                    "attempt": expected_attempt,
                    "error": error,
                    "next_status": target,
                },
            )
        return target

    def retry_request(self, request_id: str) -> None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM pm_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                raise KeyError(request_id)
            status = RequestStatus(row["status"])
            if status is not RequestStatus.FAILED:
                raise StateConflict("request is not retryable")
            connection.execute(
                "UPDATE pm_requests SET status = ?, error = NULL WHERE request_id = ?",
                (RequestStatus.PENDING, request_id),
            )
            self._audit(
                connection,
                str(row["project_id"]),
                "request_retried",
                {"request_id": request_id},
            )

    def recover_after_restart(self, project_id: str) -> None:
        """Requeue work whose in-memory Actor/worktree disappeared with the process."""
        with self.transaction() as connection:
            connection.execute(
                """
                UPDATE pm_requests
                SET status = ?
                WHERE project_id = ? AND status = ?
                  AND NOT (
                    kind = ? AND EXISTS(
                        SELECT 1 FROM integration_intents i
                        WHERE i.request_id = pm_requests.request_id
                          AND i.status = 'pending'
                    )
                  )
                """,
                (
                    RequestStatus.PENDING,
                    project_id,
                    RequestStatus.PROCESSING,
                    RequestKind.INTEGRATE,
                ),
            )
            interrupted = connection.execute(
                """
                SELECT execution_id, node_id FROM step_executions
                WHERE project_id = ?
                  AND status IN (?, ?, ?)
                """,
                (
                    project_id,
                    ExecutionStatus.BUILDING,
                    ExecutionStatus.PRE_REVIEW,
                    ExecutionStatus.REVIEWING,
                ),
            ).fetchall()
            for row in interrupted:
                prior = connection.execute(
                    "SELECT review_json FROM step_executions WHERE execution_id = ?",
                    (row["execution_id"],),
                ).fetchone()
                review = {} if prior is None else self._load(prior["review_json"])
                review["recovered_after_restart"] = True
                connection.execute(
                    """
                    UPDATE step_executions
                    SET status = ?, review_json = ?
                    WHERE execution_id = ?
                    """,
                    (
                        ExecutionStatus.TERMINATED,
                        self._dump(review),
                        row["execution_id"],
                    ),
                )
                connection.execute(
                    """
                    UPDATE graph_nodes SET status = ?
                    WHERE node_id = ? AND status = ?
                    """,
                    (NodeStatus.PENDING, row["node_id"], NodeStatus.RUNNING),
                )
            if interrupted:
                self._audit(
                    connection,
                    project_id,
                    "work_recovered_after_restart",
                    {"executions": [str(row["execution_id"]) for row in interrupted]},
                )

    def set_project_status(self, project_id: str, status: ProjectStatus) -> None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT status FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if row is None:
                raise KeyError(project_id)
            current = ProjectStatus(row["status"])
            allowed = {
                ProjectStatus.ACTIVE: {ProjectStatus.PAUSED, ProjectStatus.CANCELLED},
                ProjectStatus.PAUSED: {ProjectStatus.ACTIVE, ProjectStatus.CANCELLED},
                ProjectStatus.CANCELLED: set(),
            }
            if status is current:
                return
            if status not in allowed[current]:
                raise StateConflict(f"Project cannot change from {current} to {status}")
            connection.execute(
                "UPDATE projects SET status = ? WHERE project_id = ?",
                (status, project_id),
            )
            if status is ProjectStatus.CANCELLED:
                connection.execute(
                    """
                    UPDATE graph_nodes SET status = ?
                    WHERE project_id = ? AND status NOT IN (?, ?, ?, ?)
                    """,
                    (
                        NodeStatus.CANCELLED,
                        project_id,
                        NodeStatus.INTEGRATED,
                        NodeStatus.SUBMITTED,
                        NodeStatus.TERMINATED,
                        NodeStatus.PUBLISHING,
                    ),
                )
                connection.execute(
                    """
                    UPDATE step_executions SET status = ?
                    WHERE project_id = ? AND status NOT IN (?, ?)
                    """,
                    (
                        ExecutionStatus.TERMINATED,
                        project_id,
                        ExecutionStatus.INTEGRATED,
                        ExecutionStatus.TERMINATED,
                    ),
                )
                connection.execute(
                    """
                    UPDATE pm_requests SET status = ?
                    WHERE project_id = ? AND status IN (?, ?, ?)
                    """,
                    (
                        RequestStatus.SUPERSEDED,
                        project_id,
                        RequestStatus.PENDING,
                        RequestStatus.PROCESSING,
                        RequestStatus.FAILED,
                    ),
                )
                connection.execute(
                    """
                    UPDATE integration_intents SET status = 'cancelled'
                    WHERE project_id = ? AND status = 'pending'
                    """,
                    (project_id,),
                )
            self._audit(connection, project_id, "project_status_changed", {"status": status})

    def retry_failed_project(self, project_id: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE pm_requests SET status = ? WHERE project_id = ? AND status = ?",
                (RequestStatus.PENDING, project_id, RequestStatus.FAILED),
            )
            connection.execute(
                "UPDATE graph_nodes SET status = ? WHERE project_id = ? AND status = ?",
                (NodeStatus.PENDING, project_id, NodeStatus.FAILED),
            )
            connection.execute(
                "UPDATE pm_requests SET error = NULL WHERE project_id = ? AND status = ?",
                (project_id, RequestStatus.PENDING),
            )
            connection.execute(
                """
                UPDATE publication_intents SET status = 'pending', error = NULL
                WHERE project_id = ? AND status = 'failed'
                """,
                (project_id,),
            )
            self._audit(connection, project_id, "project_retried", {})

    def set_step_control(self, node_id: str, action: str) -> None:
        with self.transaction() as connection:
            node = connection.execute(
                "SELECT * FROM graph_nodes WHERE node_id = ?", (node_id,)
            ).fetchone()
            if node is None:
                raise KeyError(node_id)
            if NodeKind(node["kind"]) is not NodeKind.STEP:
                raise StateInvariantError("Step control requires a Step node")
            current = NodeStatus(node["status"])
            if action == "pause":
                if current not in {
                    NodeStatus.PENDING,
                    NodeStatus.RUNNING,
                    NodeStatus.FAILED,
                }:
                    raise StateConflict("Step cannot be paused in its current state")
                target = NodeStatus.PAUSED
            elif action == "resume":
                if current is not NodeStatus.PAUSED:
                    raise StateConflict("Step is not paused")
                target = NodeStatus.PENDING
            elif action == "cancel":
                if current in {
                    NodeStatus.INTEGRATED,
                    NodeStatus.SUBMITTED,
                    NodeStatus.TERMINATED,
                    NodeStatus.CANCELLED,
                }:
                    raise StateConflict("Step cannot be cancelled in its current state")
                target = NodeStatus.CANCELLED
            else:
                raise ValueError(f"unknown Step control action: {action}")
            connection.execute(
                "UPDATE graph_nodes SET status = ? WHERE node_id = ?",
                (target, node_id),
            )
            if action in {"pause", "cancel"}:
                connection.execute(
                    """
                    UPDATE step_executions SET status = ?
                    WHERE node_id = ? AND status NOT IN (?, ?)
                    """,
                    (
                        ExecutionStatus.TERMINATED,
                        node_id,
                        ExecutionStatus.INTEGRATED,
                        ExecutionStatus.TERMINATED,
                    ),
                )
                if action == "cancel":
                    self._supersede_requests_for_node(
                        connection, str(node["project_id"]), node_id
                    )
            self._audit(
                connection,
                str(node["project_id"]),
                {
                    "pause": "step_paused",
                    "resume": "step_resumed",
                    "cancel": "step_cancelled",
                }[action],
                {"node_id": node_id},
            )

    def requests(self, project_id: str) -> tuple[ProjectRequest, ...]:
        rows = self._connection.execute(
            "SELECT * FROM pm_requests WHERE project_id = ? ORDER BY sequence",
            (project_id,),
        ).fetchall()
        return tuple(self._request(row) for row in rows)

    def apply_graph_update(
        self,
        *,
        project_id: str,
        request_id: str,
        update: UpdateGraph,
        expected_graph_fence: int | None = None,
        expected_attempt: int | None = None,
    ) -> dict[str, str]:
        all_new = [*update.steps, *update.checkpoints]
        local_refs = [node.local_ref for node in all_new]
        if len(local_refs) != len(set(local_refs)):
            raise StateInvariantError("graph update local refs must be unique")
        if (
            not local_refs
            and not update.terminate_node_ids
            and not update.resolved_attention_ids
        ):
            raise StateInvariantError("graph update must change nodes or resolve Attention")
        if len(update.terminate_node_ids) != len(set(update.terminate_node_ids)):
            raise StateInvariantError("nodes to terminate must be unique")
        if len(update.resolved_attention_ids) != len(
            set(update.resolved_attention_ids)
        ):
            raise StateInvariantError("resolved Attention IDs must be unique")
        assigned = {local_ref: uuid4().hex for local_ref in local_refs}

        with self.transaction() as connection:
            request = self._require_processing_request(
                connection,
                request_id,
                project_id,
                expected_attempt=expected_attempt,
            )
            if request.kind not in {RequestKind.SPEC, RequestKind.ASK}:
                raise StateInvariantError("graph update requires a Spec or ask request")
            existing_rows = connection.execute(
                "SELECT node_id, status FROM graph_nodes WHERE project_id = ?",
                (project_id,),
            ).fetchall()
            existing = {
                str(row["node_id"]): NodeStatus(row["status"])
                for row in existing_rows
            }
            if set(local_refs) & set(existing):
                raise StateInvariantError("new local refs collide with existing node IDs")
            project = connection.execute(
                "SELECT graph_fence FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if project is None:
                raise KeyError(project_id)
            if (
                expected_graph_fence is not None
                and int(project["graph_fence"]) != expected_graph_fence
            ):
                raise StateConflict("Project graph fence changed")
            dependencies: dict[str, tuple[str, ...]] = {}
            for node in all_new:
                if len(node.dependencies) != len(set(node.dependencies)):
                    raise StateInvariantError("node dependencies must be unique")
                resolved: list[str] = []
                for dependency in node.dependencies:
                    if dependency in assigned:
                        resolved.append(assigned[dependency])
                    elif dependency in existing:
                        if dependency in update.terminate_node_ids:
                            raise StateInvariantError(
                                f"new node depends on terminated node: {dependency}"
                            )
                        if existing[dependency] in {
                            NodeStatus.CANCELLED,
                            NodeStatus.FAILED,
                            NodeStatus.TERMINATED,
                        }:
                            raise StateInvariantError(
                                f"new node depends on unavailable node: {dependency}"
                            )
                        resolved.append(dependency)
                    else:
                        raise StateInvariantError(
                            f"unknown graph dependency: {dependency}"
                        )
                dependencies[assigned[node.local_ref]] = tuple(resolved)
            self._validate_new_nodes(connection, project_id, update)
            self._assert_acyclic(connection, project_id, dependencies)
            self._assert_checkpoint_coverage(update, assigned, dependencies)

            terminating = set(update.terminate_node_ids)
            for node in self._nodes_with(connection, project_id):
                if node.node_id in terminating or node.status in {
                    NodeStatus.INTEGRATED,
                    NodeStatus.SUBMITTED,
                    NodeStatus.TERMINATED,
                    NodeStatus.CANCELLED,
                }:
                    continue
                if terminating & set(node.dependencies):
                    raise StateInvariantError(
                        "terminating a node requires terminating its unfinished dependents"
                    )

            for node_id in update.terminate_node_ids:
                existing_node = connection.execute(
                    "SELECT status FROM graph_nodes WHERE node_id = ? AND project_id = ?",
                    (node_id, project_id),
                ).fetchone()
                if existing_node is None:
                    raise StateInvariantError(f"unknown node to terminate: {node_id}")
                if NodeStatus(existing_node["status"]) in {
                    NodeStatus.INTEGRATED,
                    NodeStatus.PUBLISHING,
                    NodeStatus.SUBMITTED,
                }:
                    raise StateInvariantError("durable completed work cannot be terminated")
                unresolved = connection.execute(
                    """
                    SELECT a.attention_id
                    FROM attentions a
                    JOIN step_executions e ON e.execution_id = a.execution_id
                    WHERE e.node_id = ? AND a.status = ?
                    """,
                    (node_id, AttentionStatus.OPEN),
                ).fetchall()
                missing_resolutions = {
                    str(row["attention_id"]) for row in unresolved
                } - set(update.resolved_attention_ids)
                if missing_resolutions:
                    raise StateInvariantError(
                        "terminating a waiting Step must resolve its Attention"
                    )
                connection.execute(
                    "UPDATE graph_nodes SET status = ? WHERE node_id = ?",
                    (NodeStatus.TERMINATED, node_id),
                )
                connection.execute(
                    "UPDATE step_executions SET status = ? WHERE node_id = ? AND status NOT IN (?, ?)",
                    (
                        ExecutionStatus.TERMINATED,
                        node_id,
                        ExecutionStatus.INTEGRATED,
                        ExecutionStatus.TERMINATED,
                    ),
                )
                self._supersede_requests_for_node(
                    connection,
                    project_id,
                    node_id,
                    exclude_request_id=request_id,
                )
            for attention_id in update.resolved_attention_ids:
                attention = connection.execute(
                    "SELECT * FROM attentions WHERE attention_id = ? AND project_id = ?",
                    (attention_id, project_id),
                ).fetchone()
                if attention is None:
                    raise StateInvariantError(f"unknown Attention: {attention_id}")
                if AttentionStatus(attention["status"]) is AttentionStatus.OPEN:
                    connection.execute(
                        """
                        UPDATE attentions SET status = ?, resolution = ?
                        WHERE attention_id = ?
                        """,
                        (
                            AttentionStatus.RESOLVED,
                            "resolved by Spec revision",
                            attention_id,
                        ),
                    )
                if attention["execution_id"] is not None:
                    execution_id = str(attention["execution_id"])
                    execution = connection.execute(
                        "SELECT node_id FROM step_executions WHERE execution_id = ?",
                        (execution_id,),
                    ).fetchone()
                    if execution is None:
                        raise StateInvariantError(
                            f"Attention execution is missing: {execution_id}"
                        )
                    connection.execute(
                        "UPDATE step_executions SET status = ? WHERE execution_id = ?",
                        (ExecutionStatus.TERMINATED, execution_id),
                    )
                    node_id = str(execution["node_id"])
                    if node_id not in update.terminate_node_ids:
                        connection.execute(
                            """
                            UPDATE graph_nodes SET status = ?
                            WHERE node_id = ? AND status = ?
                            """,
                            (
                                NodeStatus.PENDING,
                                node_id,
                                NodeStatus.WAITING_FOR_DECISION,
                            ),
                        )

            for step in update.steps:
                node_id = assigned[step.local_ref]
                definition = asdict(step)
                definition.pop("local_ref")
                definition.pop("dependencies")
                self._insert_node(
                    connection,
                    node_id=node_id,
                    project_id=project_id,
                    kind=NodeKind.STEP,
                    definition=definition,
                    dependencies=dependencies[node_id],
                )
            for checkpoint in update.checkpoints:
                node_id = assigned[checkpoint.local_ref]
                definition = asdict(checkpoint)
                definition.pop("local_ref")
                definition.pop("dependencies")
                self._insert_node(
                    connection,
                    node_id=node_id,
                    project_id=project_id,
                    kind=NodeKind.PR_CHECKPOINT,
                    definition=definition,
                    dependencies=dependencies[node_id],
                )
            connection.execute(
                """
                UPDATE projects SET graph_fence = graph_fence + 1
                WHERE project_id = ? AND graph_fence = ?
                """,
                (project_id, int(project["graph_fence"])),
            )
            self._set_request_status(
                connection,
                request_id=request_id,
                expected=RequestStatus.PROCESSING,
                target=RequestStatus.COMPLETED,
            )
            self._audit(
                connection,
                project_id,
                "graph_updated",
                {
                    "request_id": request_id,
                    "nodes": assigned,
                    "terminated": list(update.terminate_node_ids),
                    "resolved_attentions": list(update.resolved_attention_ids),
                },
            )
        return assigned

    def nodes(self, project_id: str) -> tuple[GraphNode, ...]:
        rows = self._connection.execute(
            "SELECT * FROM graph_nodes WHERE project_id = ? ORDER BY rowid",
            (project_id,),
        ).fetchall()
        return tuple(self._node(row) for row in rows)

    def get_node(self, node_id: str) -> GraphNode:
        row = self._connection.execute(
            "SELECT * FROM graph_nodes WHERE node_id = ?", (node_id,)
        ).fetchone()
        if row is None:
            raise KeyError(node_id)
        return self._node(row)

    def ready_nodes(self, project_id: str) -> tuple[GraphNode, ...]:
        nodes = self.nodes(project_id)
        status = {node.node_id: node.status for node in nodes}
        ready: list[GraphNode] = []
        for node in nodes:
            if node.status is not NodeStatus.PENDING:
                continue
            if all(self._dependency_complete(status[dependency]) for dependency in node.dependencies):
                ready.append(node)
        return tuple(ready)

    def start_step(self, node_id: str) -> StepExecution:
        execution_id = uuid4().hex
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM graph_nodes WHERE node_id = ?", (node_id,)
            ).fetchone()
            if row is None or NodeKind(row["kind"]) is not NodeKind.STEP:
                raise StateInvariantError("ready Step does not exist")
            if NodeStatus(row["status"]) is not NodeStatus.PENDING:
                raise StateConflict("Step is not pending")
            project = connection.execute(
                "SELECT * FROM projects WHERE project_id = ?", (row["project_id"],)
            ).fetchone()
            assert project is not None
            if ProjectStatus(project["status"]) is not ProjectStatus.ACTIVE:
                raise StateConflict("Project is not active")
            existing_execution = connection.execute(
                "SELECT * FROM step_executions WHERE node_id = ?", (node_id,)
            ).fetchone()
            clarification_rows = connection.execute(
                """
                SELECT a.question, a.resolution
                FROM attentions a
                JOIN step_executions e ON e.execution_id = a.execution_id
                WHERE e.node_id = ? AND a.status = ?
                ORDER BY a.rowid
                """,
                (node_id, AttentionStatus.RESOLVED),
            ).fetchall()
            review = {
                "clarifications": [
                    {
                        "question": str(item["question"]),
                        "resolution": str(item["resolution"]),
                    }
                    for item in clarification_rows
                ]
            }
            connection.execute(
                "UPDATE graph_nodes SET status = ? WHERE node_id = ?",
                (NodeStatus.RUNNING, node_id),
            )
            if existing_execution is None:
                connection.execute(
                    """
                    INSERT INTO step_executions(
                        execution_id, project_id, node_id, generation, status,
                        starting_frontier_oid, candidate_oid, review_json
                    ) VALUES (?, ?, ?, 1, ?, ?, NULL, ?)
                    """,
                    (
                        execution_id,
                        row["project_id"],
                        node_id,
                        ExecutionStatus.BUILDING,
                        project["frontier_oid"],
                        self._dump(review),
                    ),
                )
            else:
                prior_status = ExecutionStatus(existing_execution["status"])
                if prior_status not in {
                    ExecutionStatus.TERMINATED,
                    ExecutionStatus.WAITING_FOR_DECISION,
                    ExecutionStatus.FAILED,
                }:
                    raise StateConflict("Step already has an active execution")
                execution_id = str(existing_execution["execution_id"])
                connection.execute(
                    """
                    UPDATE step_executions
                    SET generation = generation + 1,
                        status = ?, starting_frontier_oid = ?,
                        candidate_oid = NULL, review_json = ?
                    WHERE execution_id = ?
                    """,
                    (
                        ExecutionStatus.BUILDING,
                        project["frontier_oid"],
                        self._dump(review),
                        execution_id,
                    ),
                )
            self._audit(
                connection,
                str(row["project_id"]),
                "step_started",
                {"node_id": node_id, "execution_id": execution_id},
            )
        return self.get_execution(execution_id)

    def record_step_attention(
        self,
        *,
        execution_id: str,
        generation: int,
        question: str,
        reason: str,
        attempts: Sequence[str],
    ) -> Attention:
        with self.transaction() as connection:
            execution = connection.execute(
                "SELECT * FROM step_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if execution is None:
                raise KeyError(execution_id)
            status = ExecutionStatus(execution["status"])
            if int(execution["generation"]) != generation:
                raise StateConflict("Step execution generation changed")
            if status not in {
                ExecutionStatus.BUILDING,
                ExecutionStatus.PRE_REVIEW,
                ExecutionStatus.REVIEWING,
            }:
                raise StateConflict("Step execution cannot raise Attention in its current state")
            connection.execute(
                "UPDATE step_executions SET status = ? WHERE execution_id = ?",
                (ExecutionStatus.WAITING_FOR_DECISION, execution_id),
            )
            connection.execute(
                "UPDATE graph_nodes SET status = ? WHERE node_id = ?",
                (NodeStatus.WAITING_FOR_DECISION, execution["node_id"]),
            )
            attention_id = uuid4().hex
            request = self._enqueue(
                connection,
                project_id=execution["project_id"],
                kind=RequestKind.ASK,
                payload={
                    "attention_id": attention_id,
                    "execution_id": execution_id,
                    "node_id": execution["node_id"],
                    "question": question,
                    "reason": reason,
                    "attempts": list(attempts),
                },
            )
            connection.execute(
                """
                INSERT INTO attentions(
                    attention_id, project_id, request_id, execution_id, node_id,
                    question, reason, attempts_json, status, resolution
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    attention_id,
                    execution["project_id"],
                    request.request_id,
                    execution_id,
                    execution["node_id"],
                    question,
                    reason,
                    self._dump(list(attempts)),
                    AttentionStatus.OPEN,
                ),
            )
            self._audit(
                connection,
                execution["project_id"],
                "attention_opened",
                {"attention_id": attention_id, "execution_id": execution_id},
            )
        return self.get_attention(attention_id)

    def get_attention(self, attention_id: str) -> Attention:
        row = self._connection.execute(
            "SELECT * FROM attentions WHERE attention_id = ?", (attention_id,)
        ).fetchone()
        if row is None:
            raise KeyError(attention_id)
        return self._attention(row)

    def attentions(
        self, project_id: str, *, open_only: bool = False
    ) -> tuple[Attention, ...]:
        query = "SELECT * FROM attentions WHERE project_id = ?"
        values: list[Any] = [project_id]
        if open_only:
            query += " AND status = ?"
            values.append(AttentionStatus.OPEN)
        query += " ORDER BY rowid"
        rows = self._connection.execute(query, tuple(values)).fetchall()
        return tuple(self._attention(row) for row in rows)

    def resolve_attention(
        self,
        attention_id: str,
        resolution: str,
    ) -> None:
        with self.transaction() as connection:
            self._resolve_attention_with(
                connection,
                attention_id=attention_id,
                resolution=resolution,
            )

    def answer_attention(
        self,
        *,
        request_id: str,
        expected_attempt: int,
        attention_id: str,
        resolution: str,
    ) -> None:
        with self.transaction() as connection:
            request = self._require_processing_request(
                connection,
                request_id,
                expected_attempt=expected_attempt,
            )
            if request.kind is not RequestKind.ASK:
                raise StateInvariantError("request is not an ask")
            if request.payload.get("attention_id") != attention_id:
                raise StateInvariantError("ask request references another Attention")
            self._resolve_attention_with(
                connection,
                attention_id=attention_id,
                resolution=resolution,
            )
            self._set_request_status(
                connection,
                request_id=request_id,
                expected=RequestStatus.PROCESSING,
                target=RequestStatus.COMPLETED,
            )

    def escalate_attention(
        self,
        *,
        request_id: str,
        expected_attempt: int,
        attention_id: str,
        question: str,
    ) -> None:
        with self.transaction() as connection:
            request = self._require_processing_request(
                connection,
                request_id,
                expected_attempt=expected_attempt,
            )
            if request.kind is not RequestKind.ASK:
                raise StateInvariantError("request is not an ask")
            if request.payload.get("attention_id") != attention_id:
                raise StateInvariantError("ask request references another Attention")
            updated = connection.execute(
                """
                UPDATE attentions SET question = ?
                WHERE attention_id = ? AND status = ?
                """,
                (question, attention_id, AttentionStatus.OPEN),
            )
            if updated.rowcount != 1:
                raise StateConflict("Attention is not open")
            self._set_request_status(
                connection,
                request_id=request_id,
                expected=RequestStatus.PROCESSING,
                target=RequestStatus.COMPLETED,
            )
            self._audit(
                connection,
                request.project_id,
                "attention_escalated",
                {"attention_id": attention_id, "question": question},
            )

    def get_execution(self, execution_id: str) -> StepExecution:
        row = self._connection.execute(
            "SELECT * FROM step_executions WHERE execution_id = ?", (execution_id,)
        ).fetchone()
        if row is None:
            raise KeyError(execution_id)
        return self._execution(row)

    def execution_for_node(self, node_id: str) -> StepExecution:
        row = self._connection.execute(
            "SELECT * FROM step_executions WHERE node_id = ?", (node_id,)
        ).fetchone()
        if row is None:
            raise KeyError(node_id)
        return self._execution(row)

    def set_execution_state(
        self,
        execution_id: str,
        *,
        expected: ExecutionStatus,
        target: ExecutionStatus,
        generation: int | None = None,
        candidate_oid: str | None = None,
        review: dict[str, Any] | None = None,
    ) -> StepExecution:
        values: list[Any] = [target]
        assignments = ["status = ?"]
        if candidate_oid is not None:
            assignments.append("candidate_oid = ?")
            values.append(candidate_oid)
        if review is not None:
            assignments.append("review_json = ?")
            values.append(self._dump(review))
        where = "WHERE execution_id = ? AND status = ?"
        values.extend([execution_id, expected])
        if generation is not None:
            where += " AND generation = ?"
            values.append(generation)
        with self.transaction() as connection:
            execution = connection.execute(
                "SELECT * FROM step_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if execution is None:
                raise KeyError(execution_id)
            updated = connection.execute(
                f"UPDATE step_executions SET {', '.join(assignments)} "
                + where,
                tuple(values),
            )
            if updated.rowcount != 1:
                raise StateConflict("Step execution state changed")
            self._audit(
                connection,
                str(execution["project_id"]),
                "step_execution_transitioned",
                {
                    "execution_id": execution_id,
                    "node_id": str(execution["node_id"]),
                    "generation": int(execution["generation"]),
                    "from": expected,
                    "to": target,
                    "candidate_oid": candidate_oid,
                },
            )
        return self.get_execution(execution_id)

    def accept_step(
        self,
        *,
        execution_id: str,
        generation: int,
        candidate_oid: str,
        review: dict[str, Any],
    ) -> ProjectRequest:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM step_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if (
                row is None
                or ExecutionStatus(row["status"]) is not ExecutionStatus.REVIEWING
                or int(row["generation"]) != generation
            ):
                raise StateConflict("Step execution is not reviewing")
            connection.execute(
                """
                UPDATE step_executions
                SET status = ?, candidate_oid = ?, review_json = ?
                WHERE execution_id = ? AND generation = ?
                """,
                (
                    ExecutionStatus.ACCEPTED,
                    candidate_oid,
                    self._dump(review),
                    execution_id,
                    generation,
                ),
            )
            updated = connection.execute(
                """
                UPDATE graph_nodes SET status = ?
                WHERE node_id = ? AND status = ?
                """,
                (NodeStatus.ACCEPTED, row["node_id"], NodeStatus.RUNNING),
            )
            if updated.rowcount != 1:
                raise StateConflict("Step node state changed")
            request = self._enqueue(
                connection,
                project_id=row["project_id"],
                kind=RequestKind.INTEGRATE,
                payload={
                    "execution_id": execution_id,
                    "generation": generation,
                    "node_id": row["node_id"],
                    "candidate_oid": candidate_oid,
                    "candidate_base_oid": row["starting_frontier_oid"],
                },
            )
            self._audit(
                connection,
                str(row["project_id"]),
                "step_accepted",
                {
                    "node_id": str(row["node_id"]),
                    "execution_id": execution_id,
                    "generation": generation,
                    "candidate_oid": candidate_oid,
                    "request_id": request.request_id,
                },
            )
            return request

    def fail_step(
        self,
        *,
        execution_id: str,
        generation: int,
        error: str,
    ) -> None:
        with self.transaction() as connection:
            execution = connection.execute(
                "SELECT * FROM step_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if execution is None:
                raise KeyError(execution_id)
            if int(execution["generation"]) != generation:
                raise StateConflict("Step execution generation changed")
            status = ExecutionStatus(execution["status"])
            if status in {
                ExecutionStatus.ACCEPTED,
                ExecutionStatus.INTEGRATED,
                ExecutionStatus.TERMINATED,
            }:
                raise StateConflict("Step execution cannot fail in its current state")
            review = self._load(execution["review_json"])
            review["failure"] = error
            connection.execute(
                """
                UPDATE step_executions SET status = ?, review_json = ?
                WHERE execution_id = ? AND generation = ?
                """,
                (
                    ExecutionStatus.FAILED,
                    self._dump(review),
                    execution_id,
                    generation,
                ),
            )
            connection.execute(
                """
                UPDATE graph_nodes SET status = ?
                WHERE node_id = ? AND status = ?
                """,
                (NodeStatus.FAILED, execution["node_id"], NodeStatus.RUNNING),
            )
            self._audit(
                connection,
                str(execution["project_id"]),
                "step_failed",
                {
                    "node_id": str(execution["node_id"]),
                    "execution_id": execution_id,
                    "generation": generation,
                    "error": error,
                },
            )

    def retry_step(self, node_id: str) -> None:
        with self.transaction() as connection:
            node = connection.execute(
                "SELECT * FROM graph_nodes WHERE node_id = ?", (node_id,)
            ).fetchone()
            if node is None:
                raise KeyError(node_id)
            if NodeStatus(node["status"]) is not NodeStatus.FAILED:
                raise StateConflict("Step is not failed")
            if NodeKind(node["kind"]) is not NodeKind.STEP:
                raise StateInvariantError("only a Step can be retried")
            connection.execute(
                "UPDATE graph_nodes SET status = ? WHERE node_id = ?",
                (NodeStatus.PENDING, node_id),
            )
            self._audit(
                connection,
                str(node["project_id"]),
                "step_retried",
                {"node_id": node_id},
            )

    def integrate_step(
        self,
        *,
        request_id: str,
        expected_frontier_oid: str,
        integration_oid: str,
    ) -> str:
        with self.transaction() as connection:
            request = self._require_processing_request(connection, request_id)
            if request.kind is not RequestKind.INTEGRATE:
                raise StateInvariantError("request is not an integration")
            updated = connection.execute(
                """
                UPDATE projects SET frontier_oid = ?
                WHERE project_id = ? AND frontier_oid = ?
                """,
                (integration_oid, request.project_id, expected_frontier_oid),
            )
            if updated.rowcount != 1:
                raise StateConflict("project frontier changed")
            execution_id = str(request.payload["execution_id"])
            node_id = str(request.payload["node_id"])
            connection.execute(
                "UPDATE step_executions SET status = ? WHERE execution_id = ?",
                (ExecutionStatus.INTEGRATED, execution_id),
            )
            connection.execute(
                "UPDATE graph_nodes SET status = ? WHERE node_id = ?",
                (NodeStatus.INTEGRATED, node_id),
            )
            self._set_request_status(
                connection,
                request_id=request_id,
                expected=RequestStatus.PROCESSING,
                target=RequestStatus.COMPLETED,
            )
            self._audit(
                connection,
                request.project_id,
                "frontier_updated",
                {"old_oid": expected_frontier_oid, "new_oid": integration_oid},
            )
            connection.execute(
                """
                UPDATE integration_intents SET status = 'completed'
                WHERE request_id = ?
                """,
                (request_id,),
            )
        return integration_oid

    def prepare_integration(
        self,
        *,
        request_id: str,
        expected_frontier_oid: str,
        integration_oid: str,
    ) -> IntegrationIntent:
        with self.transaction() as connection:
            request = self._require_processing_request(connection, request_id)
            if request.kind is not RequestKind.INTEGRATE:
                raise StateInvariantError("request is not an integration")
            connection.execute(
                """
                INSERT INTO integration_intents(
                    request_id, project_id, expected_frontier_oid,
                    integration_oid, status
                ) VALUES (?, ?, ?, ?, 'pending')
                ON CONFLICT(request_id) DO NOTHING
                """,
                (
                    request_id,
                    request.project_id,
                    expected_frontier_oid,
                    integration_oid,
                ),
            )
            row = connection.execute(
                "SELECT * FROM integration_intents WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            assert row is not None
            intent = self._integration(row)
            if (
                intent.expected_frontier_oid != expected_frontier_oid
                or intent.integration_oid != integration_oid
            ):
                raise StateConflict("integration request already has a different intent")
            self._audit(
                connection,
                request.project_id,
                "integration_prepared",
                {
                    "request_id": request_id,
                    "expected_frontier_oid": expected_frontier_oid,
                    "integration_oid": integration_oid,
                },
            )
            return intent

    def pending_integrations(self, project_id: str) -> tuple[IntegrationIntent, ...]:
        rows = self._connection.execute(
            """
            SELECT * FROM integration_intents
            WHERE project_id = ? AND status = 'pending'
            ORDER BY rowid
            """,
            (project_id,),
        ).fetchall()
        return tuple(self._integration(row) for row in rows)

    def queue_ready_checkpoints(self, project_id: str) -> tuple[ProjectRequest, ...]:
        queued: list[ProjectRequest] = []
        with self.transaction() as connection:
            project = connection.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if project is None:
                raise KeyError(project_id)
            nodes = self._nodes_with(connection, project_id)
            status = {node.node_id: node.status for node in nodes}
            for node in nodes:
                if node.kind is not NodeKind.PR_CHECKPOINT or node.status is not NodeStatus.PENDING:
                    continue
                if not all(
                    self._dependency_complete(status[dependency])
                    for dependency in node.dependencies
                ):
                    continue
                snapshot_oid = str(project["frontier_oid"])
                connection.execute(
                    """
                    UPDATE graph_nodes SET status = ?, snapshot_oid = ?
                    WHERE node_id = ? AND status = ?
                    """,
                    (
                        NodeStatus.QUEUED,
                        snapshot_oid,
                        node.node_id,
                        NodeStatus.PENDING,
                    ),
                )
                queued.append(
                    self._enqueue(
                        connection,
                        project_id=project_id,
                        kind=RequestKind.CHECKPOINT,
                        payload={
                            "checkpoint_id": node.node_id,
                            "snapshot_oid": snapshot_oid,
                        },
                    )
                )
                self._audit(
                    connection,
                    project_id,
                    "checkpoint_queued",
                    {
                        "checkpoint_id": node.node_id,
                        "snapshot_oid": snapshot_oid,
                    },
                )
        return tuple(queued)

    def accept_checkpoint_action(
        self,
        *,
        request_id: str,
        branch: str,
        title: str,
        body: str,
    ) -> PublicationIntent:
        with self.transaction() as connection:
            request = self._require_processing_request(connection, request_id)
            if request.kind is not RequestKind.CHECKPOINT:
                raise StateInvariantError("request is not a checkpoint")
            checkpoint_id = str(request.payload["checkpoint_id"])
            snapshot_oid = str(request.payload["snapshot_oid"])
            node = connection.execute(
                "SELECT * FROM graph_nodes WHERE node_id = ?", (checkpoint_id,)
            ).fetchone()
            if node is None or NodeStatus(node["status"]) is not NodeStatus.QUEUED:
                raise StateConflict("checkpoint is not queued")
            connection.execute(
                """
                INSERT INTO publication_intents(
                    checkpoint_id, project_id, snapshot_oid, branch, title, body, status
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending')
                ON CONFLICT(checkpoint_id) DO NOTHING
                """,
                (
                    checkpoint_id,
                    request.project_id,
                    snapshot_oid,
                    branch,
                    title,
                    body,
                ),
            )
            connection.execute(
                "UPDATE graph_nodes SET status = ? WHERE node_id = ?",
                (NodeStatus.PUBLISHING, checkpoint_id),
            )
            self._set_request_status(
                connection,
                request_id=request_id,
                expected=RequestStatus.PROCESSING,
                target=RequestStatus.COMPLETED,
            )
            self._audit(
                connection,
                request.project_id,
                "checkpoint_publication_prepared",
                {
                    "checkpoint_id": checkpoint_id,
                    "snapshot_oid": snapshot_oid,
                    "branch": branch,
                    "request_id": request_id,
                },
            )
        return self.get_publication_intent(checkpoint_id)

    def pending_publications(self, project_id: str) -> tuple[PublicationIntent, ...]:
        rows = self._connection.execute(
            """
            SELECT * FROM publication_intents
            WHERE project_id = ? AND status = 'pending'
            ORDER BY rowid
            """,
            (project_id,),
        ).fetchall()
        return tuple(self._publication(row) for row in rows)

    def publications(self, project_id: str) -> tuple[PublicationIntent, ...]:
        rows = self._connection.execute(
            """
            SELECT * FROM publication_intents
            WHERE project_id = ? ORDER BY rowid
            """,
            (project_id,),
        ).fetchall()
        return tuple(self._publication(row) for row in rows)

    def fail_publication(self, checkpoint_id: str, error: str) -> None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM publication_intents WHERE checkpoint_id = ?",
                (checkpoint_id,),
            ).fetchone()
            if row is None:
                raise KeyError(checkpoint_id)
            if row["status"] not in {"pending", "failed"}:
                raise StateConflict("checkpoint publication is not retryable")
            connection.execute(
                """
                UPDATE publication_intents
                SET status = 'failed', attempt = attempt + 1, error = ?
                WHERE checkpoint_id = ?
                """,
                (error, checkpoint_id),
            )
            self._audit(
                connection,
                str(row["project_id"]),
                "checkpoint_publication_failed",
                {"checkpoint_id": checkpoint_id, "error": error},
            )

    def retry_publication(self, checkpoint_id: str) -> None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM publication_intents WHERE checkpoint_id = ?",
                (checkpoint_id,),
            ).fetchone()
            if row is None:
                raise KeyError(checkpoint_id)
            if row["status"] != "failed":
                raise StateConflict("checkpoint publication is not failed")
            connection.execute(
                """
                UPDATE publication_intents SET status = 'pending', error = NULL
                WHERE checkpoint_id = ?
                """,
                (checkpoint_id,),
            )
            self._audit(
                connection,
                str(row["project_id"]),
                "checkpoint_publication_retried",
                {"checkpoint_id": checkpoint_id},
            )

    def get_publication_intent(self, checkpoint_id: str) -> PublicationIntent:
        row = self._connection.execute(
            "SELECT * FROM publication_intents WHERE checkpoint_id = ?",
            (checkpoint_id,),
        ).fetchone()
        if row is None:
            raise KeyError(checkpoint_id)
        return self._publication(row)

    def mark_checkpoint_submitted(
        self,
        checkpoint_id: str,
        pull_request: PullRequestRecord,
    ) -> None:
        with self.transaction() as connection:
            intent = connection.execute(
                "SELECT * FROM publication_intents WHERE checkpoint_id = ?",
                (checkpoint_id,),
            ).fetchone()
            if intent is None:
                raise KeyError(checkpoint_id)
            if intent["status"] == "submitted":
                if intent["pr_id"] != pull_request.pr_id:
                    raise StateConflict("checkpoint already has a different Pull Request")
                return
            if intent["status"] != "pending":
                raise StateConflict("checkpoint publication is not pending")
            updated = connection.execute(
                """
                UPDATE publication_intents
                SET status = 'submitted', pr_id = ?, pr_url = ?
                WHERE checkpoint_id = ? AND status = 'pending'
                """,
                (pull_request.pr_id, pull_request.url, checkpoint_id),
            )
            if updated.rowcount != 1:
                raise StateConflict("checkpoint publication state changed")
            connection.execute(
                "UPDATE graph_nodes SET status = ? WHERE node_id = ?",
                (NodeStatus.SUBMITTED, checkpoint_id),
            )
            self._audit(
                connection,
                str(intent["project_id"]),
                "checkpoint_submitted",
                {
                    "checkpoint_id": checkpoint_id,
                    "pr_id": pull_request.pr_id,
                    "pr_url": pull_request.url,
                },
            )

    def audit_events(self, project_id: str) -> tuple[dict[str, Any], ...]:
        rows = self._connection.execute(
            """
            SELECT id, created_at, kind, payload_json FROM audit_events
            WHERE project_id = ? ORDER BY id
            """,
            (project_id,),
        ).fetchall()
        return tuple(
            {
                "event_id": int(row["id"]),
                "created_at": str(row["created_at"]),
                "kind": row["kind"],
                "payload": self._load(row["payload_json"]),
            }
            for row in rows
        )

    def record_project_event(
        self,
        project_id: str,
        kind: str,
        payload: dict[str, Any],
    ) -> None:
        with self.transaction() as connection:
            exists = connection.execute(
                "SELECT 1 FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if exists is None:
                raise KeyError(project_id)
            self._audit(connection, project_id, kind, payload)

    def _migrate(self) -> None:
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects(
                project_id TEXT PRIMARY KEY,
                repository TEXT NOT NULL UNIQUE,
                git_dir TEXT NOT NULL,
                frontier_oid TEXT NOT NULL,
                graph_fence INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'active'
            );
            CREATE TABLE IF NOT EXISTS specs(
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                spec_id TEXT NOT NULL,
                blob_oid TEXT NOT NULL,
                source_commit_oid TEXT NOT NULL,
                feature_ids_json TEXT NOT NULL,
                PRIMARY KEY(project_id, spec_id)
            );
            CREATE TABLE IF NOT EXISTS spec_history(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                spec_id TEXT NOT NULL,
                blob_oid TEXT NOT NULL,
                source_commit_oid TEXT NOT NULL,
                feature_ids_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pm_requests(
                request_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                sequence INTEGER NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                attempt INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                UNIQUE(project_id, sequence)
            );
            CREATE TABLE IF NOT EXISTS graph_nodes(
                node_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                definition_json TEXT NOT NULL,
                snapshot_oid TEXT
            );
            CREATE TABLE IF NOT EXISTS graph_edges(
                node_id TEXT NOT NULL REFERENCES graph_nodes(node_id),
                dependency_id TEXT NOT NULL REFERENCES graph_nodes(node_id),
                PRIMARY KEY(node_id, dependency_id)
            );
            CREATE TABLE IF NOT EXISTS step_executions(
                execution_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                node_id TEXT NOT NULL UNIQUE REFERENCES graph_nodes(node_id),
                generation INTEGER NOT NULL,
                status TEXT NOT NULL,
                starting_frontier_oid TEXT NOT NULL,
                candidate_oid TEXT,
                review_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS publication_intents(
                checkpoint_id TEXT PRIMARY KEY REFERENCES graph_nodes(node_id),
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                snapshot_oid TEXT NOT NULL,
                branch TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                status TEXT NOT NULL,
                attempt INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                pr_id TEXT,
                pr_url TEXT
            );
            CREATE TABLE IF NOT EXISTS integration_intents(
                request_id TEXT PRIMARY KEY REFERENCES pm_requests(request_id),
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                expected_frontier_oid TEXT NOT NULL,
                integration_oid TEXT NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit_events(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                kind TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS attentions(
                attention_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                request_id TEXT NOT NULL REFERENCES pm_requests(request_id),
                execution_id TEXT REFERENCES step_executions(execution_id),
                node_id TEXT REFERENCES graph_nodes(node_id),
                question TEXT NOT NULL,
                reason TEXT NOT NULL,
                attempts_json TEXT NOT NULL,
                status TEXT NOT NULL,
                resolution TEXT
            );
            """
        )
        columns = {
            str(row["name"])
            for row in self._connection.execute("PRAGMA table_info(projects)").fetchall()
        }
        if "status" not in columns:
            self._connection.execute(
                "ALTER TABLE projects ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"
            )
        request_columns = {
            str(row["name"])
            for row in self._connection.execute(
                "PRAGMA table_info(pm_requests)"
            ).fetchall()
        }
        if "error" not in request_columns:
            self._connection.execute("ALTER TABLE pm_requests ADD COLUMN error TEXT")
        publication_columns = {
            str(row["name"])
            for row in self._connection.execute(
                "PRAGMA table_info(publication_intents)"
            ).fetchall()
        }
        if "attempt" not in publication_columns:
            self._connection.execute(
                """
                ALTER TABLE publication_intents
                ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0
                """
            )
        if "error" not in publication_columns:
            self._connection.execute(
                "ALTER TABLE publication_intents ADD COLUMN error TEXT"
            )
        attention_columns = {
            str(row["name"])
            for row in self._connection.execute(
                "PRAGMA table_info(attentions)"
            ).fetchall()
        }
        if "node_id" not in attention_columns:
            self._connection.execute(
                "ALTER TABLE attentions ADD COLUMN node_id TEXT"
            )
        self._connection.execute(
            """
            UPDATE attentions
            SET node_id = (
                SELECT e.node_id FROM step_executions e
                WHERE e.execution_id = attentions.execution_id
            )
            WHERE node_id IS NULL AND execution_id IS NOT NULL
            """
        )
        audit_columns = {
            str(row["name"])
            for row in self._connection.execute(
                "PRAGMA table_info(audit_events)"
            ).fetchall()
        }
        if "created_at" not in audit_columns:
            self._connection.execute(
                "ALTER TABLE audit_events ADD COLUMN created_at TEXT"
            )
        self._connection.execute(
            """
            UPDATE audit_events SET created_at = CURRENT_TIMESTAMP
            WHERE created_at IS NULL
            """
        )
        self._connection.execute(
            """
            INSERT INTO spec_history(
                project_id, spec_id, blob_oid, source_commit_oid, feature_ids_json
            )
            SELECT s.project_id, s.spec_id, s.blob_oid,
                   s.source_commit_oid, s.feature_ids_json
            FROM specs s
            WHERE NOT EXISTS(
                SELECT 1 FROM spec_history h
                WHERE h.project_id = s.project_id
                  AND h.spec_id = s.spec_id
                  AND h.blob_oid = s.blob_oid
            )
            """
        )
        self._connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS spec_history_version
            ON spec_history(project_id, spec_id, blob_oid)
            """
        )

    def _enqueue(
        self,
        connection: sqlite3.Connection,
        *,
        project_id: str,
        kind: RequestKind,
        payload: dict[str, Any],
    ) -> ProjectRequest:
        request_id = uuid4().hex
        sequence = int(
            connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM pm_requests WHERE project_id = ?",
                (project_id,),
            ).fetchone()[0]
        )
        connection.execute(
            """
            INSERT INTO pm_requests(
                request_id, project_id, sequence, kind, status, payload_json, attempt
            ) VALUES (?, ?, ?, ?, ?, ?, 0)
            """,
            (
                request_id,
                project_id,
                sequence,
                kind,
                RequestStatus.PENDING,
                self._dump(payload),
            ),
        )
        return ProjectRequest(
            request_id=request_id,
            project_id=project_id,
            sequence=sequence,
            kind=kind,
            status=RequestStatus.PENDING,
            payload=payload,
            attempt=0,
        )

    def _insert_node(
        self,
        connection: sqlite3.Connection,
        *,
        node_id: str,
        project_id: str,
        kind: NodeKind,
        definition: dict[str, Any],
        dependencies: Sequence[str],
    ) -> None:
        connection.execute(
            """
            INSERT INTO graph_nodes(
                node_id, project_id, kind, status, definition_json, snapshot_oid
            ) VALUES (?, ?, ?, ?, ?, NULL)
            """,
            (node_id, project_id, kind, NodeStatus.PENDING, self._dump(definition)),
        )
        connection.executemany(
            "INSERT INTO graph_edges(node_id, dependency_id) VALUES (?, ?)",
            [(node_id, dependency) for dependency in dependencies],
        )

    def _assert_acyclic(
        self,
        connection: sqlite3.Connection,
        project_id: str,
        additions: dict[str, tuple[str, ...]],
    ) -> None:
        graph: dict[str, tuple[str, ...]] = {
            node.node_id: node.dependencies for node in self._nodes_with(connection, project_id)
        }
        graph.update(additions)
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(node_id: str) -> None:
            if node_id in visiting:
                raise StateInvariantError("graph update would create a cycle")
            if node_id in visited:
                return
            visiting.add(node_id)
            for dependency in graph.get(node_id, ()):
                visit(dependency)
            visiting.remove(node_id)
            visited.add(node_id)

        for node_id in graph:
            visit(node_id)

    @staticmethod
    def _assert_checkpoint_coverage(
        update: UpdateGraph,
        assigned: dict[str, str],
        dependencies: dict[str, tuple[str, ...]],
    ) -> None:
        step_ids = {assigned[step.local_ref] for step in update.steps}
        checkpoint_ids = {
            assigned[checkpoint.local_ref] for checkpoint in update.checkpoints
        }

        def closure(node_id: str) -> set[str]:
            result: set[str] = set()
            pending = list(dependencies.get(node_id, ()))
            while pending:
                current = pending.pop()
                if current in result:
                    continue
                result.add(current)
                pending.extend(dependencies.get(current, ()))
            return result

        covered: set[str] = set()
        for checkpoint_id in checkpoint_ids:
            covered.update(closure(checkpoint_id))
        missing = step_ids - covered
        if missing:
            raise StateInvariantError("every new Step must feed a new PR checkpoint")

    def _validate_new_nodes(
        self,
        connection: sqlite3.Connection,
        project_id: str,
        update: UpdateGraph,
    ) -> None:
        rows = connection.execute(
            "SELECT * FROM specs WHERE project_id = ?", (project_id,)
        ).fetchall()
        registry = {
            str(row["spec_id"]): (
                str(row["blob_oid"]),
                set(self._load(row["feature_ids_json"])),
            )
            for row in rows
        }
        for step in update.steps:
            if not step.work or not step.artifacts or not step.feature_refs:
                raise StateInvariantError("Step work, artifacts, and Feature refs are required")
            if not step.acceptance_criteria:
                raise StateInvariantError("Step Acceptance Criteria are required")
            artifact_ids = [item.artifact_id for item in step.artifacts]
            ac_ids = [item.ac_id for item in step.acceptance_criteria]
            refs = [
                (item.spec_id, item.feature_id, item.spec_blob_oid)
                for item in step.feature_refs
            ]
            if len(artifact_ids) != len(set(artifact_ids)):
                raise StateInvariantError("Step artifact IDs must be unique")
            if len(ac_ids) != len(set(ac_ids)):
                raise StateInvariantError("Step AC IDs must be unique")
            if len(refs) != len(set(refs)):
                raise StateInvariantError("Step Feature refs must be unique")
            for artifact in step.artifacts:
                path = PurePosixPath(artifact.path)
                if path.is_absolute() or not path.parts or ".." in path.parts:
                    raise StateInvariantError(
                        f"invalid repository-relative artifact path: {artifact.path}"
                    )
            for reference in step.feature_refs:
                registered = registry.get(reference.spec_id)
                if registered is None:
                    raise StateInvariantError(
                        f"unknown Spec in Feature ref: {reference.spec_id}"
                    )
                blob_oid, feature_ids = registered
                if reference.spec_blob_oid != blob_oid:
                    raise StateInvariantError(
                        f"Feature ref uses a stale Spec blob: {reference.spec_id}"
                    )
                if reference.feature_id not in feature_ids:
                    raise StateInvariantError(
                        f"unknown Feature ref: {reference.spec_id}#{reference.feature_id}"
                    )
        for checkpoint in update.checkpoints:
            if not checkpoint.title or not checkpoint.goal or not checkpoint.dependencies:
                raise StateInvariantError(
                    "PR checkpoint title, goal, and dependencies are required"
                )

    def _nodes_with(
        self, connection: sqlite3.Connection, project_id: str
    ) -> tuple[GraphNode, ...]:
        rows = connection.execute(
            "SELECT * FROM graph_nodes WHERE project_id = ? ORDER BY rowid",
            (project_id,),
        ).fetchall()
        return tuple(self._node_with(connection, row) for row in rows)

    def _node(self, row: sqlite3.Row) -> GraphNode:
        return self._node_with(self._connection, row)

    def _node_with(
        self, connection: sqlite3.Connection, row: sqlite3.Row
    ) -> GraphNode:
        dependencies = connection.execute(
            "SELECT dependency_id FROM graph_edges WHERE node_id = ? ORDER BY rowid",
            (row["node_id"],),
        ).fetchall()
        return GraphNode(
            node_id=str(row["node_id"]),
            project_id=str(row["project_id"]),
            kind=NodeKind(row["kind"]),
            status=NodeStatus(row["status"]),
            definition=self._load(row["definition_json"]),
            dependencies=tuple(str(value["dependency_id"]) for value in dependencies),
            snapshot_oid=row["snapshot_oid"],
        )

    @staticmethod
    def _dependency_complete(status: NodeStatus) -> bool:
        return status in {NodeStatus.INTEGRATED, NodeStatus.SUBMITTED}

    def _require_processing_request(
        self,
        connection: sqlite3.Connection,
        request_id: str,
        project_id: str | None = None,
        *,
        expected_attempt: int | None = None,
    ) -> ProjectRequest:
        row = connection.execute(
            "SELECT * FROM pm_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise KeyError(request_id)
        request = self._request(row)
        if request.status is not RequestStatus.PROCESSING:
            raise StateConflict("PM request is not processing")
        if project_id is not None and request.project_id != project_id:
            raise StateInvariantError("PM request belongs to a different Project")
        if expected_attempt is not None and request.attempt != expected_attempt:
            raise StateConflict("PM request attempt changed")
        return request

    @staticmethod
    def _set_request_status(
        connection: sqlite3.Connection,
        *,
        request_id: str,
        expected: RequestStatus,
        target: RequestStatus,
    ) -> None:
        updated = connection.execute(
            "UPDATE pm_requests SET status = ? WHERE request_id = ? AND status = ?",
            (target, request_id, expected),
        )
        if updated.rowcount != 1:
            raise StateConflict("PM request status changed")

    @staticmethod
    def _project(row: sqlite3.Row) -> Project:
        return Project(
            project_id=str(row["project_id"]),
            repository=str(row["repository"]),
            git_dir=str(row["git_dir"]),
            frontier_oid=str(row["frontier_oid"]),
            graph_fence=int(row["graph_fence"]),
            status=ProjectStatus(row["status"]),
        )

    def _request(self, row: sqlite3.Row | dict[str, Any]) -> ProjectRequest:
        return ProjectRequest(
            request_id=str(row["request_id"]),
            project_id=str(row["project_id"]),
            sequence=int(row["sequence"]),
            kind=RequestKind(row["kind"]),
            status=RequestStatus(row["status"]),
            payload=self._load(row["payload_json"]),
            attempt=int(row["attempt"]),
            error=row["error"],
        )

    def _execution(self, row: sqlite3.Row) -> StepExecution:
        return StepExecution(
            execution_id=str(row["execution_id"]),
            project_id=str(row["project_id"]),
            node_id=str(row["node_id"]),
            generation=int(row["generation"]),
            status=ExecutionStatus(row["status"]),
            starting_frontier_oid=str(row["starting_frontier_oid"]),
            candidate_oid=row["candidate_oid"],
            review=self._load(row["review_json"]),
        )

    @staticmethod
    def _publication(row: sqlite3.Row) -> PublicationIntent:
        return PublicationIntent(
            checkpoint_id=str(row["checkpoint_id"]),
            project_id=str(row["project_id"]),
            snapshot_oid=str(row["snapshot_oid"]),
            branch=str(row["branch"]),
            title=str(row["title"]),
            body=str(row["body"]),
            status=str(row["status"]),
            attempt=int(row["attempt"]),
            error=row["error"],
            pr_id=row["pr_id"],
            pr_url=row["pr_url"],
        )

    @staticmethod
    def _integration(row: sqlite3.Row) -> IntegrationIntent:
        return IntegrationIntent(
            request_id=str(row["request_id"]),
            project_id=str(row["project_id"]),
            expected_frontier_oid=str(row["expected_frontier_oid"]),
            integration_oid=str(row["integration_oid"]),
            status=str(row["status"]),
        )

    def _attention(self, row: sqlite3.Row) -> Attention:
        return Attention(
            attention_id=str(row["attention_id"]),
            project_id=str(row["project_id"]),
            request_id=str(row["request_id"]),
            execution_id=None
            if row["execution_id"] is None
            else str(row["execution_id"]),
            node_id=str(row["node_id"]),
            question=str(row["question"]),
            reason=str(row["reason"]),
            attempts=tuple(str(value) for value in self._load(row["attempts_json"])),
            status=AttentionStatus(row["status"]),
            resolution=row["resolution"],
        )

    def _resolve_attention_with(
        self,
        connection: sqlite3.Connection,
        *,
        attention_id: str,
        resolution: str,
    ) -> None:
        row = connection.execute(
            "SELECT * FROM attentions WHERE attention_id = ?", (attention_id,)
        ).fetchone()
        if row is None:
            raise KeyError(attention_id)
        if AttentionStatus(row["status"]) is AttentionStatus.RESOLVED:
            if row["resolution"] != resolution:
                raise StateConflict("Attention already has a different resolution")
            return
        connection.execute(
            "UPDATE attentions SET status = ?, resolution = ? WHERE attention_id = ?",
            (AttentionStatus.RESOLVED, resolution, attention_id),
        )
        if row["execution_id"] is not None:
            execution_id = str(row["execution_id"])
            execution = connection.execute(
                "SELECT node_id FROM step_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if execution is not None:
                connection.execute(
                    "UPDATE step_executions SET status = ? WHERE execution_id = ?",
                    (ExecutionStatus.TERMINATED, execution_id),
                )
                connection.execute(
                    """
                    UPDATE graph_nodes SET status = ?
                    WHERE node_id = ? AND status = ?
                    """,
                    (
                        NodeStatus.PENDING,
                        execution["node_id"],
                        NodeStatus.WAITING_FOR_DECISION,
                    ),
                )
        self._audit(
            connection,
            str(row["project_id"]),
            "attention_resolved",
            {"attention_id": attention_id, "resolution": resolution},
        )

    def _supersede_requests_for_node(
        self,
        connection: sqlite3.Connection,
        project_id: str,
        node_id: str,
        *,
        exclude_request_id: str | None = None,
    ) -> None:
        rows = connection.execute(
            """
            SELECT * FROM pm_requests
            WHERE project_id = ? AND status IN (?, ?, ?)
            """,
            (
                project_id,
                RequestStatus.PENDING,
                RequestStatus.PROCESSING,
                RequestStatus.FAILED,
            ),
        ).fetchall()
        for row in rows:
            request = self._request(row)
            if request.request_id == exclude_request_id:
                continue
            related = request.payload.get("node_id") == node_id
            related = related or request.payload.get("checkpoint_id") == node_id
            if not related:
                continue
            connection.execute(
                "UPDATE pm_requests SET status = ? WHERE request_id = ?",
                (RequestStatus.SUPERSEDED, request.request_id),
            )
            connection.execute(
                """
                UPDATE integration_intents SET status = 'superseded'
                WHERE request_id = ? AND status = 'pending'
                """,
                (request.request_id,),
            )

    @staticmethod
    def _dump(value: Any) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _load(value: str) -> Any:
        return json.loads(value)

    def _audit(
        self,
        connection: sqlite3.Connection,
        project_id: str,
        kind: str,
        payload: dict[str, Any],
    ) -> None:
        connection.execute(
            """
            INSERT INTO audit_events(project_id, kind, payload_json, created_at)
            VALUES (?, ?, ?, STRFTIME('%Y-%m-%dT%H:%M:%fZ', 'now'))
            """,
            (project_id, kind, self._dump(payload)),
        )
