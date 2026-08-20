from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
from mcp.shared.memory import create_connected_server_and_client_session

from dev_troupe.mcp_server import GUIDE_URI, TEMPLATE_URI, create_mcp_server
from dev_troupe.service import SubmissionResult


class FakeService:
    def __init__(self) -> None:
        self.submission: dict[str, Any] | None = None

    async def submit_spec(self, **arguments: Any) -> SubmissionResult:
        self.submission = arguments
        return SubmissionResult(
            project_id="project-1",
            spec_blob_oid="b" * 40,
            frontier_oid="f" * 40,
        )

    def project_status(self, project_id: str) -> dict[str, Any]:
        return {"project_id": project_id, "runner": {"status": "idle"}}

    def schedule_project(self, project_id: str) -> bool:
        return project_id == "project-1"


def test_mcp_exposes_authoring_resources_and_minimal_control_tools() -> None:
    service = FakeService()
    server = create_mcp_server(service)  # type: ignore[arg-type]

    async def exercise() -> None:
        async with create_connected_server_and_client_session(server) as client:
            tools = await client.list_tools()
            assert [tool.name for tool in tools.tools] == [
                "validate_design_spec",
                "submit_spec",
                "list_projects",
                "project_status",
                "project_graph",
                "step_status",
                "attention_inbox",
                "audit_events",
                "pause_project",
                "resume_project",
                "cancel_project",
                "retry_project",
                "control_step",
                "retry_checkpoint",
            ]
            resources = await client.list_resources()
            assert {str(resource.uri) for resource in resources.resources} == {
                TEMPLATE_URI,
                GUIDE_URI,
            }
            template = await client.read_resource(TEMPLATE_URI)
            formal = Path("docs/design/dev-troupe.md").read_text(encoding="utf-8")
            documented = formal.split("```markdown\n", 1)[1].split("\n```", 1)[0] + "\n"
            assert template.contents[0].text == documented

            submission = await client.call_tool(
                "submit_spec",
                {
                    "repository": "/repository",
                    "commit_oid": "0" * 40,
                    "spec_id": "sample",
                },
            )
            assert not submission.isError
            assert submission.structuredContent == {
                "project_id": "project-1",
                "spec_blob_oid": "b" * 40,
                "frontier_oid": "f" * 40,
            }
            assert service.submission is not None
            assert service.submission["background"] is True

            status = await client.call_tool(
                "project_status", {"project_id": "project-1"}
            )
            assert status.structuredContent == {
                "project_id": "project-1",
                "runner": {"status": "idle"},
            }

    asyncio.run(exercise())


def test_streamable_http_requires_and_accepts_the_configured_bearer_token() -> None:
    server = create_mcp_server(FakeService(), bearer_token="correct-token")  # type: ignore[arg-type]
    app = server.streamable_http_app()
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }

    async def exercise() -> None:
        async with server.session_manager.run(), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8765",
        ) as client:
            missing = await client.post("/mcp", json=initialize)
            invalid = await client.post(
                "/mcp",
                headers={"Authorization": "Bearer incorrect"},
                json=initialize,
            )
            valid = await client.post(
                "/mcp",
                headers={
                    "Authorization": "Bearer correct-token",
                    "Accept": "application/json, text/event-stream",
                },
                json=initialize,
            )

            assert missing.status_code == 401
            assert invalid.status_code == 401
            assert valid.status_code == 200
            assert valid.json()["result"]["serverInfo"]["name"] == "dev-troupe"

    asyncio.run(exercise())
