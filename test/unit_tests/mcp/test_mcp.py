# Copyright 2019-2026 SURF, GÉANT.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the MCP (Model Context Protocol) server integration.

These tests verify that:

1. The agent-tagged REST routes carry the ``AGENT_EXPOSED_TAG`` and have
   stable ``operation_id`` values that map 1:1 to the MCP tool names.
2. ``FastMCP.from_fastapi`` introspects the FastAPI app's routes, derives
   input schemas from their pydantic models, and produces exactly the 23
   tools we expect via ``RouteMap`` tag-based filtering.
3. Each tool carries ``ToolAnnotations`` (read-only/idempotent/destructive
   hints + a humanized title) declared per route via ``openapi_extra``
   (``x-mcp-annotations``).

"""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ConfigDict

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.api.api_v1.endpoints import (
    mcp_tools,
    processes,
    product_blocks,
    products,
    resource_types,
    subscriptions,
    workflows,
)
from orchestrator.core.exception_handlers import query_validation_handler
from orchestrator.core.forms import FormPage
from orchestrator.core.forms.validators import Choice, Label
from orchestrator.core.mcp.server import AGENT_EXPOSED_TAG
from orchestrator.core.schemas.mcp_tools import GetWorkflowFormRequest, WorkflowFormPage
from orchestrator.core.search.query.exceptions import InvalidLtreePatternError, PathNotFoundError, QueryValidationError
from orchestrator.core.security import authenticate
from orchestrator.core.targets import Target
from orchestrator.core.workflow import done, init, workflow
from pydantic_forms.core import page_schema
from pydantic_forms.exception_handlers.fastapi import form_error_handler
from pydantic_forms.exceptions import FormException

if TYPE_CHECKING:
    from fastmcp.tools.tool import Tool

    from orchestrator.core.workflow import Workflow

# All tool names must match the ``operation_id`` on each tagged route.
EXPECTED_TOOL_NAMES = {
    "create_workflow",  # POST /api/processes/{workflow_key}
    "resume_workflow_process",  # PUT /api/processes/{process_id}/resume
    "abort_workflow_process",  # PUT /api/processes/{process_id}/abort
    "list_products",  # GET /api/products/
    "list_workflows",
    "get_workflow_form",
    "get_subscription_available_workflows",
    "get_process_status",
    "list_recent_processes",
    "list_subscriptions",
    "get_subscription_details",
    "get_product",  # GET /api/products/{product_id}
    "get_product_block",  # GET /api/product_blocks/{product_block_id}
    "get_resource_type",  # GET /api/resource_types/{resource_type_id}
    "get_workflow_by_id",  # GET /api/workflows/{workflow_id}
    "get_subscription_domain_model",  # GET /api/subscriptions/domain-model/{subscription_id}
    "get_process_status_counts",  # GET /api/processes/status-counts
    "search",  # POST /api/agent/search
    "aggregate",  # POST /api/agent/aggregate
    "discover_filter_paths",  # POST /api/agent/discover_filter_paths
    "get_valid_operators",  # POST /api/agent/get_valid_operators
    "resolve_entity",  # POST /api/agent/resolve_entity
    "export_query",  # POST /api/agent/export_query
}


# OpenAPI path-item keys that describe an actual operation (vs. ``parameters`` etc.).
_HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def _exposed_operations(app: FastAPI) -> list[tuple[str, str, dict]]:
    """Yield ``(path, method, operation)`` for every operation tagged ``AGENT_EXPOSED_TAG``.

    Reads the generated OpenAPI spec rather than walking ``app.routes`` directly.
    As of FastAPI 0.138 ``include_router`` mounts routes lazily behind an internal
    ``_IncludedRouter`` wrapper, so ``app.routes`` no longer yields the flattened
    ``APIRoute`` objects. The agent tag lands unchanged in the OpenAPI spec, which
    is the stable, public contract that downstream consumers — including
    ``FastMCP.from_fastapi`` — actually read.
    """
    return [
        (path, method, operation)
        for path, methods in app.openapi()["paths"].items()
        for method, operation in methods.items()
        if method in _HTTP_METHODS and AGENT_EXPOSED_TAG in (operation.get("tags") or [])
    ]


def _agent_tagged_routes(app: FastAPI) -> dict[str, str]:
    """Return ``{operation_id: path}`` for every operation tagged ``AGENT_EXPOSED_TAG``."""
    out: dict[str, str] = {}
    for path, _method, operation in _exposed_operations(app):
        op_id = operation.get("operationId")
        assert op_id, f"agent-exposed route {path!r} is missing operationId"
        out[op_id] = path
    return out


@pytest.fixture
def app_with_agent_routes() -> FastAPI:
    """A bare FastAPI app with just the agent-relevant routers mounted.

    Overrides the ``authenticate`` / ``authorize`` deps to no-ops because the
    real implementations dereference ``request.app.auth_manager`` which only
    ``OrchestratorCore`` sets up. The MCP path through ``tools/list`` doesn't
    actually invoke any tool body, so swapping these out is safe for the
    listing test. ``get_async_session`` is also overridden with a bare
    ``AsyncMock`` since no real database is configured for this app.
    """
    from orchestrator.core.db import get_async_session
    from orchestrator.core.security import authenticate, authorize

    app = FastAPI(title="orchestrator-core-mcp-test", version="test")
    app.include_router(processes.router, prefix="/api/processes")
    app.include_router(products.router, prefix="/api/products")
    app.include_router(mcp_tools.router, prefix="/api/agent")
    app.include_router(workflows.router, prefix="/api/workflows")
    app.include_router(product_blocks.router, prefix="/api/product_blocks")
    app.include_router(resource_types.router, prefix="/api/resource_types")
    app.include_router(subscriptions.router, prefix="/api/subscriptions")
    app.dependency_overrides[authenticate] = lambda: None
    app.dependency_overrides[authorize] = lambda: None
    app.dependency_overrides[get_async_session] = lambda: AsyncMock()
    # Mirror OrchestratorCore.__init__: search-layer validation errors -> 422, a rejected form page -> 400.
    app.add_exception_handler(QueryValidationError, query_validation_handler)  # type: ignore[arg-type]
    app.add_exception_handler(FormException, form_error_handler)  # type: ignore[arg-type]
    return app


def test_all_expected_routes_carry_agent_tag(app_with_agent_routes: FastAPI) -> None:
    """Every expected MCP tool name has a route tagged ``AGENT_EXPOSED_TAG``."""
    found = _agent_tagged_routes(app_with_agent_routes)
    assert set(found) == EXPECTED_TOOL_NAMES, (
        f"missing: {EXPECTED_TOOL_NAMES - set(found)}, extra: {set(found) - EXPECTED_TOOL_NAMES}"
    )


@pytest.mark.asyncio
async def test_fastmcp_introspects_all_expected_tools(app_with_agent_routes: FastAPI) -> None:
    """``build_mcp`` produces exactly the expected tools from the tagged routes."""
    pytest.importorskip("fastmcp")
    from orchestrator.core.mcp.server import build_mcp

    mcp = build_mcp(app_with_agent_routes)

    tools = await mcp.list_tools()
    tool_names = {tool.name for tool in tools}
    assert tool_names == EXPECTED_TOOL_NAMES, (
        f"missing: {EXPECTED_TOOL_NAMES - tool_names}, extra: {tool_names - EXPECTED_TOOL_NAMES}"
    )

    for tool in tools:
        assert isinstance(tool.parameters, dict), f"tool {tool.name} has non-dict parameters"
        assert "properties" in tool.parameters, f"tool {tool.name} parameters missing 'properties'"


async def _tools_by_name(app: FastAPI) -> dict[str, Tool]:
    from orchestrator.core.mcp.server import build_mcp

    mcp = build_mcp(app)
    return {tool.name: tool for tool in await mcp.list_tools()}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name, read_only, idempotent, destructive",
    [
        pytest.param("get_process_status", True, True, False, id="readonly-post"),
        pytest.param("list_products", True, True, False, id="readonly-get"),
        pytest.param("create_workflow", False, False, False, id="write-post"),
        pytest.param("resume_workflow_process", False, True, False, id="idempotent-put"),
        pytest.param("abort_workflow_process", False, True, True, id="destructive-put"),
        pytest.param("get_product", True, True, False, id="readonly-get-by-id"),
        pytest.param("get_product_block", True, True, False, id="readonly-product-block"),
        pytest.param("get_resource_type", True, True, False, id="readonly-resource-type"),
        pytest.param("get_workflow_by_id", True, True, False, id="readonly-workflow"),
        pytest.param("get_subscription_domain_model", True, True, False, id="readonly-domain-model"),
        pytest.param("get_process_status_counts", True, True, False, id="readonly-status-counts"),
        pytest.param("search", True, True, False, id="readonly-search"),
        pytest.param("aggregate", True, True, False, id="readonly-aggregate"),
        pytest.param("discover_filter_paths", True, True, False, id="readonly-discover-filter-paths"),
        pytest.param("get_valid_operators", True, True, False, id="readonly-get-valid-operators"),
        pytest.param("resolve_entity", True, True, False, id="readonly-resolve-entity"),
        pytest.param("export_query", True, True, False, id="readonly-export-query"),
    ],
)
async def test_tool_annotations(
    app_with_agent_routes: FastAPI,
    tool_name: str,
    read_only: bool,
    idempotent: bool,
    destructive: bool,
) -> None:
    """Each tool's ToolAnnotations reflect the hints declared on its route."""
    pytest.importorskip("fastmcp")
    tool = (await _tools_by_name(app_with_agent_routes))[tool_name]
    ann = tool.annotations
    assert ann is not None
    assert ann.readOnlyHint is read_only
    assert ann.idempotentHint is idempotent
    assert ann.destructiveHint is destructive
    assert ann.openWorldHint is False


@pytest.mark.asyncio
async def test_all_tools_have_title_and_closed_world(app_with_agent_routes: FastAPI) -> None:
    """Every tool gets a non-empty humanized title and openWorldHint=False."""
    pytest.importorskip("fastmcp")
    for name, tool in (await _tools_by_name(app_with_agent_routes)).items():
        assert tool.annotations is not None, name
        assert tool.annotations.title, name
        assert tool.annotations.openWorldHint is False, name


def test_exposed_routes_have_docstrings(app_with_agent_routes: FastAPI) -> None:
    """Every agent-exposed route has a non-empty docstring (its MCP tool description).

    FastAPI surfaces the endpoint docstring as the OpenAPI operation
    ``description``, which is what ``FastMCP.from_fastapi`` turns into the tool
    description.
    """
    missing = [
        path
        for path, _method, operation in _exposed_operations(app_with_agent_routes)
        if not (operation.get("description") or "").strip()
    ]
    assert missing == [], f"agent-exposed routes missing a docstring: {missing}"


_BOGUS_FILTER = {
    "op": "AND",
    "children": [{"path": "subscription.bogus", "condition": {"op": "eq", "value": "x"}, "value_kind": "string"}],
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc, expected_detail",
    [
        pytest.param(
            PathNotFoundError("subscription.bogus"),
            "Path 'subscription.bogus' does not exist in the database. Use discover_filter_paths to find valid paths.",
            id="path-not-found-appends-hint",
        ),
        pytest.param(
            InvalidLtreePatternError("sub.*.["),
            "Ltree pattern 'sub.*.[' has invalid syntax. Use valid PostgreSQL ltree lquery syntax.",
            id="other-validation-error-plain-message",
        ),
    ],
)
async def test_query_validation_error_surfaces_as_422_through_mcp(
    app_with_agent_routes: FastAPI, exc: QueryValidationError, expected_detail: str
) -> None:
    """A QueryValidationError raised in an endpoint reaches the MCP caller as a 422 with its message.

    fastmcp invokes routes via in-process httpx over ASGITransport, so the app's exception handler
    fires and the LLM gets the helpful detail instead of an opaque 500. Guards that wiring.
    """
    pytest.importorskip("fastmcp")
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    from orchestrator.core.mcp.server import build_mcp

    with patch.object(mcp_tools, "validate_filter_tree", AsyncMock(side_effect=exc)):
        mcp = build_mcp(app_with_agent_routes)
        async with Client(mcp) as client:
            with pytest.raises(ToolError) as excinfo:
                await client.call_tool("search", {"entity_type": "SUBSCRIPTION", "filters": _BOGUS_FILTER})

    message = str(excinfo.value)
    assert "422" in message
    assert expected_detail in message


def test_search_without_criteria_rejected_as_422(app_with_agent_routes: FastAPI) -> None:
    """A search call with neither ``query_text`` nor ``filters`` fails loudly.

    Guards the ``SearchToolRequest`` validator: a criteria-less search used to
    rank nothing and return an empty result set, which LLM callers reported as
    "no data" instead of recognizing a bad call. (That a 422 reaches the MCP
    caller as a ToolError is covered by
    ``test_query_validation_error_surfaces_as_422_through_mcp``.)
    """
    client = TestClient(app_with_agent_routes)
    response = client.post("/api/agent/search", json={"entity_type": "SUBSCRIPTION"})
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


# --- the form tool: a page as one JSON Schema, a verdict as a result -------------------------------------


class _Speed(Choice):
    ten = ("10G", "10 Gbit/s")


class _PortPage(FormPage):
    model_config = ConfigDict(title="Port")

    note: Label
    speed: _Speed
    vlan: int = 0


def _port_form(state):
    yield _PortPage
    return state


def _form_workflow(form: Any, **callbacks: Any) -> Workflow:
    """A real workflow around ``form``: the start checks of the form tool evaluate its callbacks."""

    @workflow(target=Target.CREATE, initial_input_form=form, **callbacks)
    def create_port():
        return init >> done

    return create_port


_PORT_WORKFLOW = _form_workflow(_port_form)


async def _form_tool(app: FastAPI, arguments: dict, workflow: Workflow = _PORT_WORKFLOW) -> dict:
    """Call ``get_workflow_form`` for a workflow, the port workflow by default, through fastmcp; the structured result."""
    from fastmcp import Client

    from orchestrator.core.mcp.server import build_mcp

    with patch("orchestrator.core.services.processes.get_workflow", return_value=workflow):
        async with Client(build_mcp(app)) as client:
            result = await client.call_tool("get_workflow_form", {"workflow_key": "create_port", **arguments})
    assert result.structured_content is not None
    return result.structured_content


async def _deny_start(_: Any) -> bool:
    return False


@pytest.mark.asyncio
async def test_the_form_tool_tells_the_agent_why_a_workflow_cannot_be_started(app_with_agent_routes: FastAPI) -> None:
    pytest.importorskip("fastmcp")
    from fastmcp.exceptions import ToolError

    workflow = _form_workflow(_port_form, authorize_callback=_deny_start)
    with pytest.raises(ToolError) as excinfo:
        await _form_tool(app_with_agent_routes, {}, workflow)
    assert "403" in str(excinfo.value) and "not authorized" in str(excinfo.value)


@pytest.mark.asyncio
async def test_get_workflow_form_serves_the_page_as_one_schema(app_with_agent_routes: FastAPI, monkeypatch) -> None:
    pytest.importorskip("fastmcp")
    labels = {"note": "Notes", "note_info": "Reminders", "vlan_info": "The vlan id"}
    monkeypatch.setattr(mcp_tools, "form_field_labels", lambda language: labels if language == "en-GB" else {})
    first = await _form_tool(app_with_agent_routes, {})
    assert (first["status"], first["page"], first["complete"], first["title"]) == ("next", 0, False, "Port")
    schema = first["schema"]
    plain = page_schema(_PortPage, inline_refs=True)
    assert schema["properties"]["speed"] == plain["properties"]["speed"]  # no label: as pydantic-forms renders it
    assert (schema["properties"]["note"]["title"], schema["properties"]["note"]["description"]) == (
        "Notes",
        "Reminders",
    )
    assert (
        schema["properties"]["vlan"]["description"] == "The vlan id"
    )  # the form translations, as the frontend shows them
    assert {k: v for k, v in schema.items() if k != "properties"} == {
        k: v for k, v in plain.items() if k != "properties"
    }
    other = await _form_tool(app_with_agent_routes, {"language": "nl-NL"})  # a language without a table
    assert other["schema"] == plain
    assert "$defs" not in schema and "$ref" not in json.dumps(schema)  # the choice is inlined
    assert list(schema["properties"]) == ["note", "speed", "vlan"] and schema["required"] == ["speed"]
    assert schema["properties"]["note"]["readOnly"] is True  # a label: shown, nothing to submit
    speed = schema["properties"]["speed"]
    assert (speed["enum"], speed["options"]) == (["10G"], {"10G": "10 Gbit/s"})
    assert "fields" not in first and WorkflowFormPage.model_fields["schema_"].deprecated is None
    assert "include_schema" not in GetWorkflowFormRequest.model_fields
    done = await _form_tool(app_with_agent_routes, {"page_inputs": [{"speed": "10G"}]})
    assert (done["status"], done["page"], done["complete"], done["schema"]) == ("complete", 1, True, None)


@pytest.mark.asyncio
async def test_a_rejected_page_is_an_error_or_a_result_as_asked(app_with_agent_routes: FastAPI) -> None:
    pytest.importorskip("fastmcp")
    from fastmcp.exceptions import ToolError

    bad = {"page_inputs": [{"speed": "100G"}]}
    with pytest.raises(ToolError) as excinfo:  # the default, as before: a 400 carrying the form's error body
        await _form_tool(app_with_agent_routes, bad)
    assert "400" in str(excinfo.value) and "speed" in str(excinfo.value)
    rejected = await _form_tool(app_with_agent_routes, {**bad, "verdict": "result"})
    assert (rejected["status"], rejected["page"], rejected["complete"]) == ("rejected", 0, False)
    assert [(e["loc"], e["type"]) for e in rejected["errors"]] == [(["speed"], "enum")]
    first = await _form_tool(app_with_agent_routes, {})
    assert rejected["schema"] == first["schema"]  # the page to resubmit, labelled as it was served


async def _only_alice(context: Any) -> bool:
    return context.user is not None and context.user.name == "alice"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user,allowed",
    [
        pytest.param(OIDCUserModel({"name": "alice"}), True, id="allowed-user"),
        pytest.param(OIDCUserModel({"name": "bob"}), False, id="other-user"),
        pytest.param(None, False, id="no-user"),
    ],
)
async def test_the_form_tool_passes_the_signed_in_user_to_the_authorize_callback(
    app_with_agent_routes: FastAPI, user: OIDCUserModel | None, allowed: bool
) -> None:
    pytest.importorskip("fastmcp")
    from fastmcp.exceptions import ToolError

    app_with_agent_routes.dependency_overrides[authenticate] = lambda: user
    call = _form_tool(app_with_agent_routes, {}, _form_workflow(_port_form, authorize_callback=_only_alice))

    if allowed:
        assert await call
    else:
        with pytest.raises(ToolError, match="403"):
            await call


@pytest.mark.asyncio
async def test_list_workflows_takes_a_call_without_arguments(app_with_agent_routes: FastAPI) -> None:
    pytest.importorskip("fastmcp")
    from fastmcp import Client

    from orchestrator.core.mcp.server import build_mcp

    listed = AsyncMock(return_value=[])
    with patch.object(mcp_tools, "get_workflows_async", listed):
        async with Client(build_mcp(app_with_agent_routes)) as client:
            await client.call_tool("list_workflows", {})
    listed.assert_awaited_once()
    assert listed.await_args is not None and listed.await_args.kwargs["filters"] is None
