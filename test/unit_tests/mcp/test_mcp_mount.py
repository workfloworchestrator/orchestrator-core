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

"""Tests for how ``OrchestratorCore`` mounts the MCP server.

Applications built on core register their own routers *after* constructing ``OrchestratorCore``. The MCP server
must therefore be built when the app starts serving, not while it is constructed, or those routes would never
become tools. These tests run a real ``OrchestratorCore`` through its lifespan and list the tools over MCP.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import structlog
from fastapi import APIRouter, FastAPI
from starlette.routing import Mount

from orchestrator.core.app import OrchestratorCore
from orchestrator.core.mcp.server import AGENT_EXPOSED_TAG, MCP_MOUNT_PATH, mount_mcp
from orchestrator.core.settings import AppSettings
from test.unit_tests.mcp.test_mcp import EXPECTED_TOOL_NAMES

pytest.importorskip("fastmcp")

from fastmcp import Client  # noqa: E402
from fastmcp.client.transports import StreamableHttpTransport  # noqa: E402


@contextmanager
def _noop_database_scope(**kwargs: Any) -> Iterator[None]:
    yield


@pytest.fixture
def make_core() -> Iterator[Callable[[bool], OrchestratorCore]]:
    """Build ``OrchestratorCore`` apps without a database, with MCP switched on or off.

    Constructing the app configures structlog (with cached loggers); that is undone afterwards so it does not
    leak into tests that capture logs.
    """
    from orchestrator.core.db import db

    logging_config = structlog.get_config()
    with patch("orchestrator.core.app.init_database"), patch.object(db, "database_scope", _noop_database_scope):
        yield lambda mcp_enabled: OrchestratorCore(base_settings=AppSettings(MCP_ENABLED=mcp_enabled))
    structlog.configure(**logging_config)


def _router(**operations: list[str]) -> APIRouter:
    """A router with one GET route per ``operation_id`` and the tags given for it."""
    router = APIRouter()
    for operation_id, tags in operations.items():
        router.add_api_route(f"/{operation_id}", lambda: {}, methods=["GET"], tags=[*tags], operation_id=operation_id)
    return router


def _mounts(app: FastAPI) -> list[Mount]:
    return [route for route in app.router.routes if isinstance(route, Mount) and route.path == MCP_MOUNT_PATH]


@asynccontextmanager
async def _serving(app: OrchestratorCore) -> AsyncIterator[Client]:
    """Run the app's lifespan and yield an MCP client talking to it in process."""

    def in_process_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("auth", None)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), **kwargs)

    async with app.router.lifespan_context(app):
        # mcp types the factory's client as its own httpx fork; an httpx client with the ASGI transport is a drop-in.
        transport = StreamableHttpTransport(
            f"http://test{MCP_MOUNT_PATH}/",
            httpx_client_factory=in_process_client,  # type: ignore[arg-type]
        )
        async with Client(transport) as client:
            yield client


async def _tool_names(app: OrchestratorCore) -> set[str]:
    async with _serving(app) as client:
        return {tool.name for tool in await client.list_tools()}


@pytest.mark.parametrize(
    "late_routes, expected_extra",
    [
        pytest.param({"late_tool": [AGENT_EXPOSED_TAG]}, {"late_tool"}, id="exposed-route"),
        pytest.param({"late_tool": []}, set(), id="untagged-route-excluded"),
        pytest.param({"late_tool": ["other-tag"]}, set(), id="other-tag-excluded"),
        pytest.param(
            {"late_a": [AGENT_EXPOSED_TAG], "late_b": [AGENT_EXPOSED_TAG, "other-tag"], "late_c": []},
            {"late_a", "late_b"},
            id="mixed-routes",
        ),
        pytest.param({}, set(), id="no-late-routes"),
    ],
)
async def test_routes_included_after_construction_become_tools(
    make_core: Callable[[bool], OrchestratorCore], late_routes: dict[str, list[str]], expected_extra: set[str]
) -> None:
    """An agent-exposed route an application adds after ``OrchestratorCore()`` is listed; core's own tools stay."""
    app = make_core(True)
    app.include_router(_router(**late_routes), prefix="/api/late")

    assert await _tool_names(app) == EXPECTED_TOOL_NAMES | expected_extra


async def test_mcp_disabled_mounts_nothing(make_core: Callable[[bool], OrchestratorCore]) -> None:
    app = make_core(False)
    app.include_router(_router(late_tool=[AGENT_EXPOSED_TAG]), prefix="/api/late")

    async with app.router.lifespan_context(app):
        assert _mounts(app) == []
        assert app._mcp_app is None

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post(f"{MCP_MOUNT_PATH}/", json={})).status_code == 404


def test_mount_mcp_replaces_an_existing_mount(make_core: Callable[[bool], OrchestratorCore]) -> None:
    """``mount_mcp`` stays usable on its own, and calling it again does not leave a stale mount in front."""
    app = make_core(False)

    first = mount_mcp(app)
    app.include_router(_router(late_tool=[AGENT_EXPOSED_TAG]), prefix="/api/late")
    second = mount_mcp(app)

    assert first is not second
    assert [mount.app for mount in _mounts(app)] == [second]
