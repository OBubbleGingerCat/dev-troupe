from __future__ import annotations

import asyncio
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from .controller import ProjectController
from .domain import NodeKind, ProjectStatus
from .git import ManagedGit
from .ports import (
    GatePort,
    ProjectManagerPort,
    PullRequestPublisher,
    StepGroupFactory,
)
from .specs import DesignSpec, parse_design_spec
from .state import ProjectState


@dataclass(frozen=True, slots=True)
class SubmissionResult:
    project_id: str
    spec_blob_oid: str
    frontier_oid: str


@dataclass(frozen=True, slots=True)
class LoadedSpec:
    source_commit_oid: str
    blob_oid: str
    spec: DesignSpec


class DevTroupeService:
    def __init__(
        self,
        *,
        data_root: Path,
        project_manager: ProjectManagerPort,
        step_groups: StepGroupFactory,
        gate: GatePort,
        publisher: PullRequestPublisher,
        default_branch: str = "main",
    ) -> None:
        self.data_root = data_root
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.state = ProjectState(data_root / "state.sqlite3")
        self.project_manager = project_manager
        self.step_groups = step_groups
        self.gate = gate
        self.publisher = publisher
        self.default_branch = default_branch
        self._project_tasks: dict[str, asyncio.Task[None]] = {}
        self._project_failures: dict[str, str] = {}
        self._submission_lock = asyncio.Lock()
        self._dispatch_event: asyncio.Event | None = None
        self._dispatch_task: asyncio.Task[None] | None = None
        self._scheduled_projects: set[str] = set()
        self._closed = False

    def close(self) -> None:
        if any(not task.done() for task in self._project_tasks.values()):
            raise RuntimeError("cannot close dev-troupe while Project runners are active")
        if self._dispatch_task is not None and not self._dispatch_task.done():
            raise RuntimeError("cannot close dev-troupe while Scene dispatcher is active")
        if not self._closed:
            self.state.close()
            self._closed = True

    def validate_spec(self, content: str, *, spec_id: str) -> dict[str, object]:
        spec = parse_design_spec(content.encode(), expected_spec_id=spec_id)
        return {
            "valid": True,
            "spec_id": spec.spec_id,
            "feature_ids": [feature.feature_id for feature in spec.features],
        }

    async def shutdown(self) -> None:
        if self._dispatch_task is not None:
            self._dispatch_task.cancel()
            await asyncio.gather(self._dispatch_task, return_exceptions=True)
            self._dispatch_task = None
            self._dispatch_event = None
            self._scheduled_projects.clear()
        tasks = tuple(self._project_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._project_tasks.clear()
        self.close()

    def start_scene_dispatcher(self) -> None:
        if self._dispatch_task is not None and not self._dispatch_task.done():
            raise RuntimeError("Scene dispatcher is already running")
        self._dispatch_event = asyncio.Event()
        self._dispatch_task = asyncio.create_task(
            self._dispatch_projects(),
            name="dev-troupe-scene-dispatcher",
        )
        self.schedule_active_projects()

    async def _dispatch_projects(self) -> None:
        assert self._dispatch_event is not None
        while True:
            await self._dispatch_event.wait()
            self._dispatch_event.clear()
            project_ids = tuple(self._scheduled_projects)
            self._scheduled_projects.clear()
            for project_id in project_ids:
                self._start_project_task(project_id)

    async def submit_spec(
        self,
        *,
        repository: str,
        commit_oid: str,
        spec_id: str,
        expected_current_blob_oid: str | None = None,
        background: bool = False,
    ) -> SubmissionResult:
        async with self._submission_lock:
            return await self._submit_spec_locked(
                repository=repository,
                commit_oid=commit_oid,
                spec_id=spec_id,
                expected_current_blob_oid=expected_current_blob_oid,
                background=background,
            )

    async def _submit_spec_locked(
        self,
        *,
        repository: str,
        commit_oid: str,
        spec_id: str,
        expected_current_blob_oid: str | None,
        background: bool,
    ) -> SubmissionResult:
        if re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", commit_oid) is None:
            raise ValueError("commit_oid must be a full Git object ID")
        existing = self.state.find_project_by_repository(repository)
        if existing is not None:
            loaded = await asyncio.to_thread(
                self._load_existing_spec,
                existing.project_id,
                existing.git_dir,
                repository,
                commit_oid,
                spec_id,
            )
            self.state.register_spec(
                project_id=existing.project_id,
                spec_id=spec_id,
                blob_oid=loaded.blob_oid,
                source_commit_oid=loaded.source_commit_oid,
                feature_ids=tuple(
                    feature.feature_id for feature in loaded.spec.features
                ),
                expected_current_blob_oid=expected_current_blob_oid,
            )
            if background:
                self.schedule_project(existing.project_id)
            else:
                await self.run_project(existing.project_id)
            project = self.state.get_project(existing.project_id)
            return SubmissionResult(
                project_id=existing.project_id,
                spec_blob_oid=loaded.blob_oid,
                frontier_oid=project.frontier_oid,
            )
        if expected_current_blob_oid is not None:
            raise ValueError("a first Spec must not expect an existing blob")

        project_id = uuid4().hex
        repository_root = self.data_root / "repositories"
        repository_root.mkdir(parents=True, exist_ok=True)
        git_dir = self.data_root / "repositories" / f"{project_id}.git"
        loaded = await asyncio.to_thread(
            self._bootstrap_spec,
            project_id,
            repository,
            commit_oid,
            spec_id,
            git_dir,
        )
        (self.data_root / "workspaces" / project_id).mkdir(parents=True, exist_ok=True)
        self.state.create_project(
            project_id=project_id,
            repository=repository,
            git_dir=str(git_dir),
            frontier_oid=loaded.source_commit_oid,
            spec_id=spec_id,
            spec_blob_oid=loaded.blob_oid,
            source_commit_oid=loaded.source_commit_oid,
            feature_ids=tuple(
                feature.feature_id for feature in loaded.spec.features
            ),
        )
        if background:
            self.schedule_project(project_id)
        else:
            await self.run_project(project_id)
        project = self.state.get_project(project_id)
        return SubmissionResult(
            project_id=project_id,
            spec_blob_oid=loaded.blob_oid,
            frontier_oid=project.frontier_oid,
        )

    def _load_existing_spec(
        self,
        project_id: str,
        git_dir: str,
        repository: str,
        commit_oid: str,
        spec_id: str,
    ) -> LoadedSpec:
        managed = ManagedGit(
            git_dir=Path(git_dir),
            workspace_root=self.data_root / "workspaces" / project_id,
        )
        source_commit_oid = managed.fetch_commit(repository, commit_oid)
        path = f"docs/design/{spec_id}.md"
        blob_oid, data = managed.read_blob(source_commit_oid, path)
        return LoadedSpec(
            source_commit_oid=source_commit_oid,
            blob_oid=blob_oid,
            spec=parse_design_spec(data, expected_spec_id=spec_id),
        )

    def _bootstrap_spec(
        self,
        project_id: str,
        repository: str,
        commit_oid: str,
        spec_id: str,
        git_dir: Path,
    ) -> LoadedSpec:
        repository_root = git_dir.parent
        with tempfile.TemporaryDirectory(
            prefix=f".{project_id}-", dir=repository_root
        ) as staging_directory:
            staging_path = Path(staging_directory)
            staged_git_dir = staging_path / "repository.git"
            managed = ManagedGit.bootstrap(
                source=repository,
                source_commit_oid=commit_oid,
                git_dir=staged_git_dir,
                workspace_root=staging_path / "workspaces",
            )
            source_commit_oid = managed.resolve_commit(commit_oid)
            path = f"docs/design/{spec_id}.md"
            blob_oid, data = managed.read_blob(source_commit_oid, path)
            spec = parse_design_spec(data, expected_spec_id=spec_id)
            staged_git_dir.replace(git_dir)
        return LoadedSpec(
            source_commit_oid=source_commit_oid,
            blob_oid=blob_oid,
            spec=spec,
        )

    async def run_project(self, project_id: str) -> None:
        controller = ProjectController(
            state=self.state,
            project_manager=self.project_manager,
            step_groups=self.step_groups,
            gate=self.gate,
            publisher=self.publisher,
            workspace_root=self.data_root / "workspaces",
            default_branch=self.default_branch,
        )
        await controller.run_until_idle(project_id)

    def schedule_active_projects(self) -> tuple[str, ...]:
        scheduled = []
        for project in self.state.list_projects():
            if project.status is ProjectStatus.ACTIVE and self.schedule_project(
                project.project_id
            ):
                scheduled.append(project.project_id)
        return tuple(scheduled)

    def schedule_project(self, project_id: str) -> bool:
        existing = self._project_tasks.get(project_id)
        if existing is not None and not existing.done():
            return False
        project = self.state.get_project(project_id)
        if project.status is not ProjectStatus.ACTIVE:
            return False
        if self._dispatch_task is not None and not self._dispatch_task.done():
            if project_id in self._scheduled_projects:
                return False
            assert self._dispatch_event is not None
            self._scheduled_projects.add(project_id)
            self._dispatch_event.set()
            return True
        self._start_project_task(project_id)
        return True

    def _start_project_task(self, project_id: str) -> bool:
        existing = self._project_tasks.get(project_id)
        if existing is not None and not existing.done():
            return False
        project = self.state.get_project(project_id)
        if project.status is not ProjectStatus.ACTIVE:
            return False
        self._project_failures.pop(project_id, None)
        task = asyncio.create_task(
            self.run_project(project_id),
            name=f"dev-troupe-project-{project_id}",
        )
        self._project_tasks[project_id] = task
        task.add_done_callback(
            lambda completed, current_project=project_id: self._runner_finished(
                current_project, completed
            )
        )
        return True

    def _runner_finished(
        self,
        project_id: str,
        task: asyncio.Task[None],
    ) -> None:
        if self._project_tasks.get(project_id) is task:
            self._project_tasks.pop(project_id, None)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self._project_failures[project_id] = f"{type(error).__name__}: {error}"

    async def pause_project(self, project_id: str) -> None:
        self.state.set_project_status(project_id, ProjectStatus.PAUSED)

    async def resume_project(self, project_id: str) -> bool:
        project = self.state.get_project(project_id)
        if project.status is ProjectStatus.PAUSED:
            self.state.set_project_status(project_id, ProjectStatus.ACTIVE)
        elif project.status is ProjectStatus.CANCELLED:
            raise ValueError("a cancelled Project cannot be resumed")
        return self.schedule_project(project_id)

    async def cancel_project(self, project_id: str) -> None:
        self.state.set_project_status(project_id, ProjectStatus.CANCELLED)

    def retry_project(self, project_id: str) -> bool:
        project = self.state.get_project(project_id)
        if project.status is ProjectStatus.CANCELLED:
            raise ValueError("a cancelled Project cannot be retried")
        self.state.retry_failed_project(project_id)
        return (
            self.schedule_project(project_id)
            if project.status is ProjectStatus.ACTIVE
            else False
        )

    def control_step(self, node_id: str, action: str) -> bool:
        if action == "retry":
            self.state.retry_step(node_id)
        else:
            self.state.set_step_control(node_id, action)
        project_id = self.state.get_node(node_id).project_id
        project = self.state.get_project(project_id)
        return (
            self.schedule_project(project_id)
            if project.status is ProjectStatus.ACTIVE
            else False
        )

    def retry_checkpoint(self, checkpoint_id: str) -> bool:
        self.state.retry_publication(checkpoint_id)
        project_id = self.state.get_node(checkpoint_id).project_id
        return self.schedule_project(project_id)

    def list_projects(self) -> list[dict[str, object]]:
        return [
            {
                "project_id": project.project_id,
                "repository": project.repository,
                "status": project.status,
                "frontier_oid": project.frontier_oid,
                "graph_fence": project.graph_fence,
            }
            for project in self.state.list_projects()
        ]

    def project_graph(self, project_id: str) -> dict[str, object]:
        project = self.state.get_project(project_id)
        return {
            "project_id": project_id,
            "graph_fence": project.graph_fence,
            "nodes": [asdict(node) for node in self.state.nodes(project_id)],
        }

    def step_status(self, node_id: str) -> dict[str, object]:
        node = self.state.get_node(node_id)
        if node.kind is not NodeKind.STEP:
            raise ValueError("node is not a Step")
        try:
            execution = asdict(self.state.execution_for_node(node_id))
        except KeyError:
            execution = None
        return {"node": asdict(node), "execution": execution}

    def attention_inbox(
        self, project_id: str | None = None
    ) -> list[dict[str, object]]:
        projects = (
            [self.state.get_project(project_id)]
            if project_id is not None
            else list(self.state.list_projects())
        )
        return [
            asdict(attention)
            for project in projects
            for attention in self.state.attentions(project.project_id, open_only=True)
        ]

    def audit_events(self, project_id: str) -> list[dict[str, object]]:
        self.state.get_project(project_id)
        return list(self.state.audit_events(project_id))

    def project_status(self, project_id: str) -> dict[str, object]:
        project = self.state.get_project(project_id)
        nodes = self.state.nodes(project_id)
        task = self._project_tasks.get(project_id)
        runner_status = "running" if task is not None and not task.done() else "idle"
        if project_id in self._project_failures:
            runner_status = "failed"
        return {
            "project_id": project.project_id,
            "repository": project.repository,
            "status": project.status,
            "frontier_oid": project.frontier_oid,
            "graph_fence": project.graph_fence,
            "runner": {
                "status": runner_status,
                "error": self._project_failures.get(project_id),
            },
            "requests": [
                {
                    "request_id": request.request_id,
                    "sequence": request.sequence,
                    "kind": request.kind,
                    "status": request.status,
                    "attempt": request.attempt,
                    "error": request.error,
                }
                for request in self.state.requests(project_id)
            ],
            "nodes": [
                {
                    "node_id": node.node_id,
                    "kind": node.kind,
                    "status": node.status,
                    "snapshot_oid": node.snapshot_oid,
                }
                for node in nodes
            ],
            "specs": list(self.state.specs(project_id)),
            "attentions": [
                asdict(attention) for attention in self.state.attentions(project_id)
            ],
            "publications": [
                asdict(intent) for intent in self.state.publications(project_id)
            ],
            "pull_requests": [
                {
                    "checkpoint_id": node.node_id,
                    "pr_id": self.state.get_publication_intent(node.node_id).pr_id,
                    "pr_url": self.state.get_publication_intent(node.node_id).pr_url,
                }
                for node in nodes
                if node.kind.value == "pr_checkpoint"
                and node.status.value == "submitted"
            ],
        }
