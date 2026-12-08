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

"""Tests for POST /api/search/{entity}[/export] and the saved-query export.

Cursor resumption, export limit, query passthrough, response shape and errors; the saved query as a CSV file.
"""

import re
from http import HTTPStatus
from types import SimpleNamespace
from typing import AsyncIterator
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.testclient import TestClient

from orchestrator.core.api.api_v1.endpoints.search import EXPORT_ENTITY_TYPES, SearchExportEntity, router
from orchestrator.core.db import get_async_session
from orchestrator.core.exception_handlers import query_validation_handler
from orchestrator.core.search.core.types import EntityType, SearchMetadata
from orchestrator.core.search.query.exceptions import InvalidOrderByElementError, QueryValidationError
from orchestrator.core.search.query.page import SearchPage
from orchestrator.core.search.query.queries import BaseQuery, ExportQuery, SelectQuery
from orchestrator.core.search.query.results import SearchResponse, SearchResult
from test.unit_tests.search.fixtures.helpers import SIMPLE_SUBSCRIPTION_FILTER

pytestmark = pytest.mark.search

ENGINE_PATH = "orchestrator.core.api.api_v1.endpoints.search.engine.execute_search"
PAGE_PATH = "orchestrator.core.api.api_v1.endpoints.search.execute_search_page"
VALIDATE_PATH = "orchestrator.core.api.api_v1.endpoints.search.validate_structured_order_by_element"
LOAD_QUERY_PATH = "orchestrator.core.api.api_v1.endpoints.search.QueryState.load_from_id"
EXPORT_PATH = "orchestrator.core.api.api_v1.endpoints.search.engine.execute_export"

FILTERS = SIMPLE_SUBSCRIPTION_FILTER.model_dump(mode="json")


def _result(entity_id: str) -> SearchResult:
    return SearchResult(entity_id=entity_id, entity_type=EntityType.SUBSCRIPTION, entity_title="t", score=1.0)


def _response(count: int, has_more: bool = False, total_items: int | None = None) -> SearchResponse:
    return SearchResponse(
        results=[_result(str(i)) for i in range(count)],
        metadata=SearchMetadata.empty(),
        has_more=has_more,
        total_items=total_items,
        start_cursor=0 if total_items else None,
        end_cursor=count - 1 if total_items else None,
    )


@pytest.fixture
def test_client():
    """Client for the search router only, so the tests don't depend on auth or a database."""

    async def _session() -> AsyncIterator[AsyncSession]:
        yield AsyncMock(spec=AsyncSession)

    app = FastAPI()
    app.add_exception_handler(QueryValidationError, query_validation_handler)
    app.include_router(router, prefix="/api/search")
    app.dependency_overrides[get_async_session] = _session
    return TestClient(app)


@pytest.fixture
def mock_execute_search():
    with (
        patch(VALIDATE_PATH, new=AsyncMock()),
        patch(ENGINE_PATH, new_callable=AsyncMock) as mock_execute,
    ):
        mock_execute.return_value = _response(0)
        yield mock_execute


@pytest.mark.parametrize(
    "entity", ["subscriptions", "workflows", "products", "processes", "product_blocks", "resource_types"]
)
def test_cursor_ignores_request_query_fields(test_client, entity):
    """A cursor resumes the saved query, so request fields that would not form a valid query must not reject it."""
    empty_page = SearchPage(response=SearchResponse(results=[], metadata=SearchMetadata.empty()), next_page_cursor=None)
    with (
        patch(VALIDATE_PATH, new=AsyncMock()),
        patch(PAGE_PATH, new=AsyncMock(return_value=empty_page)) as mock_page,
    ):
        response = test_client.post(f"/api/search/{entity}?cursor=abc", json={"retriever": "fuzzy"})

    assert response.status_code == HTTPStatus.OK
    assert mock_page.call_args.kwargs["query"] is None


def test_every_export_entity_is_mapped():
    assert set(EXPORT_ENTITY_TYPES) == set(SearchExportEntity)
    assert set(EXPORT_ENTITY_TYPES.values()) == set(EntityType)


@pytest.mark.parametrize("entity,entity_type", list(EXPORT_ENTITY_TYPES.items()))
def test_export_routes_entity_type(test_client, mock_execute_search, entity, entity_type):
    response = test_client.post(f"/api/search/{entity.value}/export", json={"filters": FILTERS})

    assert response.status_code == HTTPStatus.OK
    query = mock_execute_search.call_args[0][0]
    assert isinstance(query, ExportQuery)
    assert query.entity_type == entity_type


@pytest.mark.parametrize(
    "body_limit,expected_status,expected_limit",
    [
        pytest.param(None, HTTPStatus.OK, BaseQuery.MAX_EXPORT_LIMIT, id="defaults-to-max"),
        pytest.param(BaseQuery.MAX_LIMIT + 1, HTTPStatus.OK, BaseQuery.MAX_LIMIT + 1, id="above-search-max"),
        pytest.param(BaseQuery.MAX_EXPORT_LIMIT + 1, HTTPStatus.UNPROCESSABLE_ENTITY, None, id="above-export-max"),
    ],
)
def test_export_limit(test_client, mock_execute_search, body_limit, expected_status, expected_limit):
    body = {"filters": FILTERS} | ({"limit": body_limit} if body_limit is not None else {})
    response = test_client.post("/api/search/subscriptions/export", json=body)

    assert response.status_code == expected_status
    if expected_limit is None:
        mock_execute_search.assert_not_called()
    else:
        assert mock_execute_search.call_args[0][0].limit == expected_limit


def test_export_passes_order_by_and_response_columns(test_client, mock_execute_search):
    body = {
        "filters": FILTERS,
        "order_by": {"element": "subscription.description", "direction": "desc"},
        "response_columns": ["subscription.status", "subscription.product.name"],
    }
    test_client.post("/api/search/subscriptions/export", json=body)

    query = mock_execute_search.call_args[0][0]
    assert query.order_by.element == "subscription.description"
    assert query.response_columns == ["subscription.status", "subscription.product.name"]


def test_export_truncated_response(test_client, mock_execute_search):
    mock_execute_search.return_value = _response(3, has_more=True, total_items=10)

    body = test_client.post("/api/search/subscriptions/export", json={"filters": FILTERS}).json()

    assert [row["entity_id"] for row in body["data"]] == ["0", "1", "2"]
    assert body["page_info"] == {"has_next_page": True, "next_page_cursor": None}
    assert body["cursor"]["total_items"] == 10


@pytest.mark.parametrize(
    "body,validate_error",
    [
        pytest.param(
            {"filters": FILTERS, "order_by": {"element": "x"}}, InvalidOrderByElementError("x"), id="invalid-order-by"
        ),
        pytest.param({"filters": {"bool": {}}}, None, id="invalid-filters"),
        pytest.param({"retriever": "semantic"}, None, id="retriever-without-query"),
        pytest.param({"filters": {"range": {"field": {"unknown_op": 42}}}}, None, id="invalid-range-bounds"),
    ],
)
def test_export_invalid_request(test_client, mock_execute_search, body, validate_error):
    with patch(VALIDATE_PATH, new=AsyncMock(side_effect=validate_error)):
        response = test_client.post("/api/search/subscriptions/export", json=body)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    mock_execute_search.assert_not_called()


@pytest.mark.parametrize("error_type", [ValueError, RuntimeError])
def test_export_engine_error_is_not_handled(
    test_client: TestClient, mock_execute_search: AsyncMock, error_type: type[Exception]
) -> None:
    mock_execute_search.side_effect = error_type("boom")

    with pytest.raises(error_type, match="boom"):
        test_client.post("/api/search/subscriptions/export", json={"filters": FILTERS})


def test_saved_query_export_is_a_csv_file(test_client: TestClient) -> None:
    saved = SimpleNamespace(
        query=SimpleNamespace(entity_type=EntityType.SUBSCRIPTION, filters=None, entity_ids=None, query_text="port"),
        query_embedding=None,
    )
    records = [
        {"subscription_id": "s-1", "description": "Port 1", "insync": True, "note": None},
        {"subscription_id": "s-2", "description": 'Port "2"\nsecond line', "insync": False, "tag": "LP"},
    ]
    with (
        patch(LOAD_QUERY_PATH, new=AsyncMock(return_value=saved)),
        patch(EXPORT_PATH, new=AsyncMock(return_value=records)),
    ):
        response = test_client.get("/api/search/queries/2b1c9a52-6d0f-4c3e-9a57-0d2f8f3f7c11/export")

    assert response.status_code == HTTPStatus.OK
    assert response.headers["content-type"].startswith("text/csv")
    assert re.fullmatch(
        r'attachment; filename="subscription_\d{4}-\d{2}-\d{2}\.csv"', response.headers["content-disposition"]
    )
    # Semicolons, every value quoted, columns in first-seen order; a record stays one line.
    assert response.text.splitlines() == [
        '"subscription_id";"description";"insync";"note";"tag"',
        '"s-1";"Port 1";"true";"";""',
        '"s-2";"Port ""2"" second line";"false";"";"LP"',
    ]


def test_saved_query_export_keeps_the_entity_ids_scope(test_client: TestClient) -> None:
    entity_ids = [UUID("7f0e0b5c-2a3e-4b6a-9a59-1c3c6e9e4a01")]
    saved = SimpleNamespace(
        query=SelectQuery(entity_type=EntityType.PROCESS, entity_ids=entity_ids), query_embedding=None
    )
    with (
        patch(LOAD_QUERY_PATH, new=AsyncMock(return_value=saved)),
        patch(EXPORT_PATH, new=AsyncMock(return_value=[])) as mock_export,
    ):
        response = test_client.get("/api/search/queries/2b1c9a52-6d0f-4c3e-9a57-0d2f8f3f7c11/export")

    assert response.status_code == HTTPStatus.OK
    export_query = mock_export.call_args.args[0]
    assert isinstance(export_query, ExportQuery)
    assert export_query.entity_ids == entity_ids
