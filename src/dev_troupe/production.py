from __future__ import annotations

import argparse
import os
import shlex
from pathlib import Path
from typing import Literal, cast

import troupe

from .gates import CommandGate
from .mcp_server import create_mcp_server
from .publishers import GitHubCliPullRequestPublisher
from .service import DevTroupeService
from .troupe_adapters import (
    AgentSettings,
    TroupeProjectManager,
    TroupeStepGroupFactory,
)

AgentName = Literal["codex", "claude", "kimi"]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dev-troupe-production")
    parser.add_argument("--data-root", type=Path, default=Path(".dev-troupe"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--default-branch", default="main")
    parser.add_argument("--gate-command", required=True)
    parser.add_argument(
        "--mcp-token-env",
        default="DEV_TROUPE_MCP_TOKEN",
        help="environment variable containing the MCP bearer token",
    )
    parser.add_argument(
        "--insecure-no-auth",
        action="store_true",
        help="disable MCP authentication; use only for isolated local development",
    )
    for role, default_effort in (
        ("pm", "max"),
        ("builder", "high"),
        ("reviewer", "high"),
    ):
        parser.add_argument(
            f"--{role}-agent",
            choices=("codex", "claude", "kimi"),
            default="codex",
        )
        parser.add_argument(f"--{role}-model", default="gpt-5.6-sol")
        parser.add_argument(f"--{role}-effort", default=default_effort)
    return parser


def _settings(arguments: argparse.Namespace, role: str) -> AgentSettings:
    return AgentSettings(
        agent=cast(AgentName, getattr(arguments, f"{role}_agent")),
        model=str(getattr(arguments, f"{role}_model")),
        effort=str(getattr(arguments, f"{role}_effort")),
    )


class Production(troupe.Production):
    def __init__(self, args: list[str]) -> None:
        arguments = _parser().parse_args(args)
        data_root = arguments.data_root.expanduser().resolve()
        data_root.mkdir(parents=True, exist_ok=True)
        gate_command = tuple(shlex.split(arguments.gate_command))
        bearer_token = None
        if not arguments.insecure_no_auth:
            bearer_token = os.environ.get(arguments.mcp_token_env)
            if not bearer_token:
                raise ValueError(
                    f"MCP bearer token is missing from {arguments.mcp_token_env}"
                )
        project_manager = TroupeProjectManager(
            self,
            _settings(arguments, "pm"),
            data_root / "workspaces",
        )
        step_groups = TroupeStepGroupFactory(
            self,
            builder=_settings(arguments, "builder"),
            reviewer=_settings(arguments, "reviewer"),
        )
        self.service = DevTroupeService(
            data_root=data_root,
            project_manager=project_manager,
            step_groups=step_groups,
            gate=CommandGate(gate_command),
            publisher=GitHubCliPullRequestPublisher(),
            default_branch=arguments.default_branch,
        )
        self.server = create_mcp_server(
            self.service,
            host=arguments.host,
            port=arguments.port,
            bearer_token=bearer_token,
        )
        self.endpoint = f"http://{arguments.host}:{arguments.port}/mcp"

    async def scene(self) -> None:
        self.service.schedule_active_projects()
        print(f"dev-troupe MCP: {self.endpoint}", flush=True)
        await self.server.run_streamable_http_async()

    async def stop(self) -> None:
        await self.service.shutdown()
