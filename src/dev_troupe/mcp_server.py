from __future__ import annotations

from dataclasses import asdict
from importlib.resources import files
from secrets import compare_digest
from typing import Any, Literal

from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP

from .service import DevTroupeService

TEMPLATE_URI = "dev-troupe://schemas/design-spec/v1/template"
GUIDE_URI = "dev-troupe://schemas/design-spec/v1/guide"

AUTHORING_GUIDE = """Write the product decision before submitting implementation work.

The Design Spec is the product-design source of truth. Put it at
`docs/design/<spec-id>.md`, commit it, and submit that exact commit OID. Use only
`schema` and `spec_id` in YAML frontmatter. Keep the four global sections in the
template order. Model each coherent capability as one Feature with Intent,
Design, and Requirements. Do not add runtime revision fields, predecessor IDs,
Acceptance Criteria, implementation steps, or a test-scenario section; the
Project Manager derives execution Steps and their Acceptance Criteria.
"""

MCP_SCOPE = "dev-troupe:operator"


class StaticTokenVerifier(TokenVerifier):
    def __init__(self, token: str) -> None:
        if not token:
            raise ValueError("MCP bearer token must not be empty")
        self.token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        if not compare_digest(token, self.token):
            return None
        return AccessToken(
            token=token,
            client_id="dev-troupe-operator",
            subject="dev-troupe-operator",
            scopes=[MCP_SCOPE],
        )


def design_spec_template() -> str:
    return (
        files("dev_troupe.resources")
        .joinpath("design-spec-template.md")
        .read_text(encoding="utf-8")
    )


def create_mcp_server(
    service: DevTroupeService,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    bearer_token: str | None = None,
) -> FastMCP:
    verifier = None if bearer_token is None else StaticTokenVerifier(bearer_token)
    auth = None
    if verifier is not None:
        auth = AuthSettings(
            issuer_url=f"http://{host}:{port}",
            resource_server_url=f"http://{host}:{port}/mcp",
            required_scopes=[MCP_SCOPE],
        )
    server = FastMCP(
        "dev-troupe",
        instructions=(
            "Submit finalized Git-backed Design Specs to dev-troupe. Read the "
            f"authoring guide at {GUIDE_URI} and template at {TEMPLATE_URI} first."
        ),
        host=host,
        port=port,
        stateless_http=True,
        json_response=True,
        token_verifier=verifier,
        auth=auth,
    )

    @server.resource(
        TEMPLATE_URI,
        name="design-spec-template",
        description="Canonical dev-troupe Design Spec v1 template",
        mime_type="text/markdown",
    )
    def get_design_spec_template() -> str:
        return design_spec_template()

    @server.resource(
        GUIDE_URI,
        name="design-spec-authoring-guide",
        description="How an external Agent should author a dev-troupe Design Spec",
        mime_type="text/markdown",
    )
    def get_design_spec_authoring_guide() -> str:
        return AUTHORING_GUIDE

    @server.tool(
        name="validate_design_spec",
        description="Validate draft Design Spec content without persisting it.",
        structured_output=True,
    )
    def validate_design_spec(content: str, spec_id: str) -> dict[str, Any]:
        return service.validate_spec(content, spec_id=spec_id)

    @server.tool(
        name="submit_spec",
        description="Persist a finalized Git-backed Design Spec and start its Project.",
        structured_output=True,
    )
    async def submit_spec(
        repository: str,
        commit_oid: str,
        spec_id: str,
        expected_current_blob_oid: str | None = None,
    ) -> dict[str, Any]:
        result = await service.submit_spec(
            repository=repository,
            commit_oid=commit_oid,
            spec_id=spec_id,
            expected_current_blob_oid=expected_current_blob_oid,
            background=True,
        )
        return asdict(result)

    @server.tool(
        name="list_projects",
        description="List Projects visible to this dev-troupe operator.",
        structured_output=True,
    )
    def list_projects() -> dict[str, Any]:
        return {"projects": service.list_projects()}

    @server.tool(
        name="project_status",
        description="Read the durable execution status of one dev-troupe Project.",
        structured_output=True,
    )
    def project_status(project_id: str) -> dict[str, Any]:
        return service.project_status(project_id)

    @server.tool(
        name="project_graph",
        description="Read the complete durable execution graph for one Project.",
        structured_output=True,
    )
    def project_graph(project_id: str) -> dict[str, Any]:
        return service.project_graph(project_id)

    @server.tool(
        name="step_status",
        description="Read one Step definition and its current execution.",
        structured_output=True,
    )
    def step_status(node_id: str) -> dict[str, Any]:
        return service.step_status(node_id)

    @server.tool(
        name="attention_inbox",
        description="Read unresolved product decisions, optionally for one Project.",
        structured_output=True,
    )
    def attention_inbox(project_id: str | None = None) -> dict[str, Any]:
        return {"attentions": service.attention_inbox(project_id)}

    @server.tool(
        name="audit_events",
        description="Read the ordered durable audit events for one Project.",
        structured_output=True,
    )
    def audit_events(project_id: str) -> dict[str, Any]:
        return {"events": service.audit_events(project_id)}

    @server.tool(
        name="pause_project",
        description="Pause scheduling for one Project without deleting history.",
        structured_output=True,
    )
    async def pause_project(project_id: str) -> dict[str, Any]:
        await service.pause_project(project_id)
        return {"project_id": project_id, "status": "paused"}

    @server.tool(
        name="resume_project",
        description="Resume a paused Project or start its idle background runner.",
        structured_output=True,
    )
    async def resume_project(project_id: str) -> dict[str, Any]:
        started = await service.resume_project(project_id)
        return {"project_id": project_id, "started": started}

    @server.tool(
        name="cancel_project",
        description="Permanently cancel unfinished Project work while retaining history.",
        structured_output=True,
    )
    async def cancel_project(project_id: str) -> dict[str, Any]:
        await service.cancel_project(project_id)
        return {"project_id": project_id, "status": "cancelled"}

    @server.tool(
        name="retry_project",
        description="Retry failed requests, Steps, and checkpoint publications.",
        structured_output=True,
    )
    def retry_project(project_id: str) -> dict[str, Any]:
        return {"project_id": project_id, "started": service.retry_project(project_id)}

    @server.tool(
        name="control_step",
        description="Pause, resume, cancel, or retry one Step.",
        structured_output=True,
    )
    def control_step(
        node_id: str,
        action: Literal["pause", "resume", "cancel", "retry"],
    ) -> dict[str, Any]:
        return {
            "node_id": node_id,
            "action": action,
            "started": service.control_step(node_id, action),
        }

    @server.tool(
        name="retry_checkpoint",
        description="Retry a failed PR checkpoint publication.",
        structured_output=True,
    )
    def retry_checkpoint(checkpoint_id: str) -> dict[str, Any]:
        return {
            "checkpoint_id": checkpoint_id,
            "started": service.retry_checkpoint(checkpoint_id),
        }

    return server
