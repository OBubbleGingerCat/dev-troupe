import subprocess
from pathlib import Path

from dev_troupe.git import ManagedGit, read_blob


def git(repository: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repository,
        check=True,
        text=True,
        capture_output=True,
    )
    return result.stdout.strip()


def initialize_source(repository: Path) -> str:
    repository.mkdir()
    git(repository, "init", "-q")
    git(repository, "config", "user.name", "Test")
    git(repository, "config", "user.email", "test@example.com")
    (repository / "README.md").write_text("base\n", encoding="utf-8")
    spec = repository / "docs" / "design" / "sample.md"
    spec.parent.mkdir(parents=True)
    spec.write_text(
        """---
schema: dev-troupe.design-spec/v1
spec_id: sample
---

# Sample

## Context

Context.

## Goals

- Goal.

## Non-goals

- Non-goal.

## Design

Design.

## Feature `first`: First

### Intent

Intent.

### Design

Design.

### Requirements

- Requirement.
""",
        encoding="utf-8",
    )
    git(repository, "add", ".")
    git(repository, "commit", "-qm", "initial")
    return git(repository, "rev-parse", "HEAD")


def test_managed_git_uses_real_objects_and_worktrees(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source_oid = initialize_source(source)
    blob_oid, content = read_blob(
        str(source), source_oid, "docs/design/sample.md"
    )
    assert len(blob_oid) == 40
    assert b"spec_id: sample" in content

    managed = ManagedGit.bootstrap(
        source=str(source),
        source_commit_oid=source_oid,
        git_dir=tmp_path / "managed.git",
        workspace_root=tmp_path / "workspaces",
    )
    assert managed.frontier() == source_oid

    with managed.workspace(source_oid, label="builder") as workspace:
        artifact = workspace / "src" / "first.txt"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("implemented\n", encoding="utf-8")
        git(workspace, "add", ".")
        git(workspace, "commit", "-qm", "implement first")
        candidate_oid = git(workspace, "rev-parse", "HEAD")
        assert not git(workspace, "status", "--porcelain")

    assert managed.object_exists(candidate_oid)
    assert managed.is_ancestor(source_oid, candidate_oid)
    assert managed.changed_paths(source_oid, candidate_oid) == ("src/first.txt",)
    assert managed.tree_has_path(candidate_oid, "src/first.txt")
    managed.update_ref("refs/dev-troupe/frontier", candidate_oid, source_oid)
    assert managed.frontier() == candidate_oid
