from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from .domain import PullRequestRecord
from .ports import PublishPullRequest, PullRequestPublisher


class PullRequestPublishError(RuntimeError):
    pass


class GitHubCliPullRequestPublisher(PullRequestPublisher):
    async def publish(self, request: PublishPullRequest) -> PullRequestRecord:
        return await asyncio.to_thread(self._publish, request)

    def _publish(self, request: PublishPullRequest) -> PullRequestRecord:
        remote_oid = self._remote_branch_oid(request.repository, request.head_branch)
        if remote_oid is None:
            _run(
                "git",
                "--git-dir",
                request.git_dir,
                "push",
                request.repository,
                f"{request.head_oid}:refs/heads/{request.head_branch}",
            )
        elif remote_oid != request.head_oid:
            raise PullRequestPublishError(
                f"remote checkpoint branch points to {remote_oid}, not {request.head_oid}"
            )

        repository = _github_repository(request.repository)
        existing = _run(
            "gh",
            "pr",
            "view",
            request.head_branch,
            "--repo",
            repository,
            "--json",
            "number,url,baseRefName,headRefName,headRefOid",
            check=False,
        )
        if existing.returncode != 0:
            _run(
                "gh",
                "pr",
                "create",
                "--repo",
                repository,
                "--base",
                request.base_branch,
                "--head",
                request.head_branch,
                "--title",
                request.title,
                "--body",
                request.body,
            )
            existing = _run(
                "gh",
                "pr",
                "view",
                request.head_branch,
                "--repo",
                repository,
                "--json",
                "number,url,baseRefName,headRefName,headRefOid",
            )
        try:
            payload = json.loads(existing.stdout)
        except json.JSONDecodeError as error:
            raise PullRequestPublishError("GitHub CLI returned invalid JSON") from error
        record = PullRequestRecord(
            pr_id=str(payload["number"]),
            url=str(payload["url"]),
            base_branch=str(payload["baseRefName"]),
            head_branch=str(payload["headRefName"]),
            head_oid=str(payload["headRefOid"]),
        )
        if record.base_branch != request.base_branch:
            raise PullRequestPublishError("existing Pull Request has the wrong base branch")
        return record

    @staticmethod
    def _remote_branch_oid(repository: str, branch: str) -> str | None:
        result = _run(
            "git",
            "ls-remote",
            "--heads",
            repository,
            f"refs/heads/{branch}",
        )
        if not result.stdout.strip():
            return None
        return result.stdout.split()[0]


def _github_repository(repository: str) -> str:
    value = repository
    local = Path(value).expanduser()
    if local.exists():
        value = _run("git", "-C", str(local), "remote", "get-url", "origin").stdout.strip()

    scp_match = re.fullmatch(r"git@github\.com:([^/]+/[^/]+?)(?:\.git)?", value)
    if scp_match is not None:
        return scp_match.group(1)
    parsed = urlparse(value)
    if parsed.hostname != "github.com":
        raise PullRequestPublishError("MVP Pull Request delivery requires GitHub")
    slug = parsed.path.strip("/")
    slug = slug.removesuffix(".git")
    if len(slug.split("/")) != 2:
        raise PullRequestPublishError("GitHub repository must identify owner/name")
    return slug


def _run(*command: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise PullRequestPublishError(
            f"{' '.join(command[:3])} failed: {result.stderr.strip()}"
        )
    return result
