from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from pathlib import Path

from .scripted import (
    AlwaysPassGate,
    FakePullRequestPublisher,
    ScriptedProjectManager,
    ScriptedStepGroupFactory,
)
from .service import DevTroupeService


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="dev-troupe")
    result.add_argument("--data-root", type=Path, default=Path(".dev-troupe"))
    subcommands = result.add_subparsers(dest="command", required=True)
    submit = subcommands.add_parser("submit-spec")
    submit.add_argument("repository")
    submit.add_argument("commit_oid")
    submit.add_argument("spec_id")
    status = subcommands.add_parser("status")
    status.add_argument("project_id")
    return result


async def run(arguments: argparse.Namespace) -> int:
    service = DevTroupeService(
        data_root=arguments.data_root,
        project_manager=ScriptedProjectManager(),
        step_groups=ScriptedStepGroupFactory(),
        gate=AlwaysPassGate(),
        publisher=FakePullRequestPublisher(),
    )
    try:
        if arguments.command == "submit-spec":
            result = await service.submit_spec(
                repository=arguments.repository,
                commit_oid=arguments.commit_oid,
                spec_id=arguments.spec_id,
            )
            print(json.dumps(asdict(result), sort_keys=True))
        else:
            print(json.dumps(service.project_status(arguments.project_id), sort_keys=True))
    finally:
        service.close()
    return 0


def main() -> int:
    return asyncio.run(run(parser().parse_args()))
