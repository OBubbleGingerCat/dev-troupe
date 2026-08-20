from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


class GitError(RuntimeError):
    pass


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and result.returncode != 0:
        command = "git " + " ".join(args)
        raise GitError(f"{command} failed: {result.stderr.strip()}")
    return result


def read_blob(repository: str, commit_oid: str, path: str) -> tuple[str, bytes]:
    repo = Path(repository).expanduser().resolve(strict=True)
    commit = _run_git(["rev-parse", f"{commit_oid}^{{commit}}"], cwd=repo).stdout.strip()
    blob_oid = _run_git(["rev-parse", f"{commit}:{path}"], cwd=repo).stdout.strip()
    object_type = _run_git(["cat-file", "-t", blob_oid], cwd=repo).stdout.strip()
    if object_type != "blob":
        raise GitError(f"{path} is not a blob in {commit}")
    raw = subprocess.run(
        ["git", "show", f"{commit}:{path}"],
        cwd=repo,
        capture_output=True,
        check=False,
    )
    if raw.returncode != 0:
        raise GitError(raw.stderr.decode("utf-8", errors="replace").strip())
    return blob_oid, raw.stdout


@dataclass(frozen=True, slots=True)
class ManagedGit:
    git_dir: Path
    workspace_root: Path

    @classmethod
    def bootstrap(
        cls,
        *,
        source: str,
        source_commit_oid: str,
        git_dir: Path,
        workspace_root: Path,
    ) -> ManagedGit:
        git_dir.parent.mkdir(parents=True, exist_ok=True)
        workspace_root.mkdir(parents=True, exist_ok=True)
        _run_git(["clone", "--bare", source, str(git_dir)])
        managed = cls(git_dir=git_dir, workspace_root=workspace_root)
        source_commit = managed.resolve_commit(source_commit_oid)
        managed.update_ref("refs/dev-troupe/frontier", source_commit)
        return managed

    def resolve_commit(self, oid: str) -> str:
        return self._git(["rev-parse", f"{oid}^{{commit}}"])

    def fetch_commit(self, source: str, commit_oid: str) -> str:
        self._git(["fetch", "--no-tags", source, commit_oid])
        return self.resolve_commit(commit_oid)

    def read_blob(self, commit_oid: str, path: str) -> tuple[str, bytes]:
        commit = self.resolve_commit(commit_oid)
        blob_oid = self._git(["rev-parse", f"{commit}:{path}"])
        object_type = self._git(["cat-file", "-t", blob_oid])
        if object_type != "blob":
            raise GitError(f"{path} is not a blob in {commit}")
        result = subprocess.run(
            ["git", "--git-dir", str(self.git_dir), "cat-file", "blob", blob_oid],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise GitError(result.stderr.decode("utf-8", errors="replace").strip())
        return blob_oid, result.stdout

    def read_blob_object(self, blob_oid: str) -> bytes:
        result = subprocess.run(
            ["git", "--git-dir", str(self.git_dir), "cat-file", "blob", blob_oid],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise GitError(result.stderr.decode("utf-8", errors="replace").strip())
        return result.stdout

    def object_exists(self, oid: str, object_type: str = "commit") -> bool:
        result = _run_git(
            ["--git-dir", str(self.git_dir), "cat-file", "-e", f"{oid}^{{{object_type}}}"],
            check=False,
        )
        return result.returncode == 0

    def frontier(self) -> str:
        return self._git(["rev-parse", "refs/dev-troupe/frontier"])

    def update_ref(self, ref: str, new_oid: str, old_oid: str | None = None) -> None:
        args = ["update-ref", ref, new_oid]
        if old_oid is not None:
            args.append(old_oid)
        self._git(args)

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        result = _run_git(
            [
                "--git-dir",
                str(self.git_dir),
                "merge-base",
                "--is-ancestor",
                ancestor,
                descendant,
            ],
            check=False,
        )
        return result.returncode == 0

    def changed_paths(self, base_oid: str, candidate_oid: str) -> tuple[str, ...]:
        result = _run_git(
            [
                "--git-dir",
                str(self.git_dir),
                "diff",
                "--name-only",
                "--no-renames",
                "-z",
                base_oid,
                candidate_oid,
            ]
        )
        return tuple(path for path in result.stdout.split("\0") if path)

    def tree_has_path(self, commit_oid: str, path: str) -> bool:
        result = _run_git(
            [
                "--git-dir",
                str(self.git_dir),
                "cat-file",
                "-e",
                f"{commit_oid}:{path}",
            ],
            check=False,
        )
        return result.returncode == 0

    @staticmethod
    def workspace_head(workspace: Path) -> str:
        return _run_git(["rev-parse", "HEAD"], cwd=workspace).stdout.strip()

    @staticmethod
    def workspace_is_clean(workspace: Path) -> bool:
        return not _run_git(
            ["status", "--porcelain", "--untracked-files=all"], cwd=workspace
        ).stdout.strip()

    def create_checkpoint_ref(self, checkpoint_id: str, snapshot_oid: str) -> str:
        ref = f"refs/dev-troupe/checkpoints/{checkpoint_id}"
        self.update_ref(ref, snapshot_oid)
        return ref

    @contextmanager
    def workspace(self, commit_oid: str, *, label: str) -> Iterator[Path]:
        path = Path(tempfile.mkdtemp(prefix=f"{label}-", dir=self.workspace_root))
        try:
            self._git(["worktree", "add", "--detach", str(path), commit_oid])
            _run_git(["config", "user.name", "dev-troupe"], cwd=path)
            _run_git(["config", "user.email", "dev-troupe@localhost"], cwd=path)
            yield path
        finally:
            _run_git(
                ["--git-dir", str(self.git_dir), "worktree", "remove", "--force", str(path)],
                check=False,
            )
            if path.exists():
                shutil.rmtree(path)

    def _git(self, args: Sequence[str]) -> str:
        return _run_git(["--git-dir", str(self.git_dir), *args]).stdout.strip()
