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

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from sqlalchemy import Select
from sqlalchemy.dialects import postgresql

from orchestrator.core.search.core.types import EntityType, SearchMetadata
from orchestrator.core.search.query.builder import build_candidate_query
from orchestrator.core.search.query.engine import execute_aggregation, execute_export, execute_search
from orchestrator.core.search.query.queries import CountQuery, ExportQuery, SelectQuery
from orchestrator.core.search.query.results import SearchResponse, SearchResult

pytestmark = pytest.mark.search


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_result(entity_id: str) -> SearchResult:
    return SearchResult(
        entity_id=entity_id,
        entity_type=EntityType.SUBSCRIPTION,
        entity_title="Test",
        score=1.0,
    )


def _empty_search_response() -> SearchResponse:
    return SearchResponse(results=[], metadata=SearchMetadata.empty())


# ---------------------------------------------------------------------------
# Tests: execute_search
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "num_results,expected_has_more,expected_count",
    [
        pytest.param(11, True, 10, id="extra-result-has-more"),
        pytest.param(5, False, 5, id="fewer-results-no-more"),
        pytest.param(10, False, 10, id="exact-limit-no-more"),
        pytest.param(1, False, 1, id="single-result-limit-1"),
    ],
)
async def test_execute_search_pagination(num_results: int, expected_has_more: bool, expected_count: int):
    """Pagination trimming: has_more is True only when results exceed limit."""
    limit = 10 if num_results != 1 else 1
    results = [_make_result(str(i)) for i in range(num_results)]
    mock_response = SearchResponse(results=results, metadata=SearchMetadata.empty())
    query = SelectQuery(entity_type=EntityType.SUBSCRIPTION, limit=limit)

    with patch("orchestrator.core.search.query.engine._execute_search", new=AsyncMock(return_value=mock_response)):
        response = await execute_search(query, db_session=MagicMock())

    assert response.has_more is expected_has_more
    assert len(response.results) == expected_count


# ---------------------------------------------------------------------------
# Tests: execute_export
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_export_entity_ids_passed_to_fetch_export_data():
    """entity_ids extracted from search results are forwarded to fetch_export_data."""
    entity_ids = ["aaa", "bbb", "ccc"]
    mock_results = [_make_result(eid) for eid in entity_ids]
    mock_response = SearchResponse(results=mock_results, metadata=SearchMetadata.empty())
    expected_export = [{"id": eid} for eid in entity_ids]

    query = ExportQuery(entity_type=EntityType.SUBSCRIPTION)

    with (
        patch("orchestrator.core.search.query.engine._execute_search", new=AsyncMock(return_value=mock_response)),
        patch("orchestrator.core.search.query.engine.fetch_export_data", return_value=expected_export) as mock_fetch,
    ):
        result = await execute_export(query, db_session=MagicMock())

    mock_fetch.assert_called_once_with(EntityType.SUBSCRIPTION, entity_ids)
    assert result == expected_export


@pytest.mark.asyncio
async def test_execute_export_empty_results_returns_empty_list():
    """No search results -> empty export list."""
    mock_response = SearchResponse(results=[], metadata=SearchMetadata.empty())
    query = ExportQuery(entity_type=EntityType.SUBSCRIPTION)

    with (
        patch("orchestrator.core.search.query.engine._execute_search", new=AsyncMock(return_value=mock_response)),
        patch("orchestrator.core.search.query.engine.fetch_export_data", return_value=[]) as mock_fetch,
    ):
        result = await execute_export(query, db_session=MagicMock())

    mock_fetch.assert_called_once_with(EntityType.SUBSCRIPTION, [])
    assert result == []


# ---------------------------------------------------------------------------
# Tests: execute_aggregation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_aggregation_simple_count_uses_build_simple_count_query():
    """Simple CountQuery (no group_by, no temporal_group_by) uses build_simple_count_query path."""
    query = CountQuery(entity_type=EntityType.SUBSCRIPTION)

    mock_candidate = MagicMock()
    mock_agg_query = MagicMock()
    mock_mappings = MagicMock()
    mock_mappings.mappings.return_value.all.return_value = []

    mock_db = AsyncMock()
    mock_db.execute.return_value = mock_mappings

    with (
        patch("orchestrator.core.search.query.engine.build_candidate_query", return_value=mock_candidate),
        patch(
            "orchestrator.core.search.query.engine.build_simple_count_query", return_value=mock_agg_query
        ) as mock_simple,
        patch("orchestrator.core.search.query.engine.build_aggregation_query") as mock_grouped,
        patch("orchestrator.core.search.query.engine.format_aggregation_response") as mock_format,
    ):
        mock_format.return_value = MagicMock()
        await execute_aggregation(query, mock_db)

    mock_simple.assert_called_once_with(mock_candidate)
    mock_grouped.assert_not_called()


@pytest.mark.asyncio
async def test_execute_aggregation_grouped_count_uses_build_aggregation_query():
    """CountQuery with group_by uses build_aggregation_query path."""
    query = CountQuery(entity_type=EntityType.SUBSCRIPTION, group_by=["subscription.status"])

    mock_candidate = MagicMock()
    mock_agg_query = MagicMock()
    mock_mappings = MagicMock()
    mock_mappings.mappings.return_value.all.return_value = []

    mock_db = AsyncMock()
    mock_db.execute.return_value = mock_mappings

    with (
        patch("orchestrator.core.search.query.engine.build_candidate_query", return_value=mock_candidate),
        patch("orchestrator.core.search.query.engine.build_simple_count_query") as mock_simple,
        patch(
            "orchestrator.core.search.query.engine.build_aggregation_query",
            return_value=(mock_agg_query, ["subscription_status"]),
        ) as mock_grouped,
        patch("orchestrator.core.search.query.engine.format_aggregation_response") as mock_format,
    ):
        mock_format.return_value = MagicMock()
        await execute_aggregation(query, mock_db)

    mock_grouped.assert_called_once_with(query, mock_candidate)
    mock_simple.assert_not_called()


@pytest.mark.asyncio
async def test_execute_aggregation_format_response_called_with_correct_args():
    """format_aggregation_response receives the db result rows and group column names."""
    query = CountQuery(entity_type=EntityType.SUBSCRIPTION)

    mock_candidate = MagicMock()
    mock_agg_query = MagicMock()
    fake_rows = [{"total_count": 42}]
    mock_mappings = MagicMock()
    mock_mappings.mappings.return_value.all.return_value = fake_rows
    mock_db = AsyncMock()
    mock_db.execute.return_value = mock_mappings

    with (
        patch("orchestrator.core.search.query.engine.build_candidate_query", return_value=mock_candidate),
        patch("orchestrator.core.search.query.engine.build_simple_count_query", return_value=mock_agg_query),
        patch("orchestrator.core.search.query.engine.format_aggregation_response") as mock_format,
    ):
        mock_format.return_value = MagicMock()
        await execute_aggregation(query, mock_db)

    mock_format.assert_called_once_with(fake_rows, [], query)


# ---------------------------------------------------------------------------
# Tests: entity_ids scope
# ---------------------------------------------------------------------------

_IDS = [UUID("7f0e0b5c-2a3e-4b6a-9a59-1c3c6e9e4a01"), UUID("0d9b1d2e-8f4c-4c1a-b2a7-5e6f7a8b9c02")]
_OTHER_IDS = [UUID("3c4d5e6f-7a8b-4c9d-8e0f-1a2b3c4d5e03")]


class _SearchedError(Exception):
    """Raised by the patched candidate query builder: the search ran instead of returning early."""


def _id_scopes(stmt: Select) -> list[list[UUID]]:
    """The id lists the statement's IN clauses restrict entity_id to, in order."""
    params = stmt.compile(dialect=postgresql.dialect()).params
    return [value for value in params.values() if isinstance(value, list)]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_ids", [pytest.param(None, id="unscoped"), pytest.param(_OTHER_IDS, id="server-scope")])
async def test_execute_search_query_entity_ids_alone_are_a_criterion(scope_ids: list[UUID] | None):
    """The query's own ids (the MCP tools) run the search instead of returning the empty no-criteria response."""
    query = SelectQuery(entity_type=EntityType.PROCESS, entity_ids=_IDS)

    with (
        patch("orchestrator.core.search.query.engine.build_candidate_query", side_effect=_SearchedError) as mock_build,
        pytest.raises(_SearchedError),
    ):
        await execute_search(query, db_session=MagicMock(), entity_ids=scope_ids)

    mock_build.assert_called_once_with(query, scope_ids)


@pytest.mark.asyncio
async def test_execute_search_server_scope_alone_is_not_a_criterion():
    """GraphQL's `entityIds` and a relation field's ids only narrow a search: without text or filters it returns nothing."""
    query = SelectQuery(entity_type=EntityType.PROCESS)

    with patch("orchestrator.core.search.query.engine.build_candidate_query") as mock_build:
        response = await execute_search(query, db_session=MagicMock(), entity_ids=_IDS)

    assert response.results == []
    mock_build.assert_not_called()


@pytest.mark.asyncio
async def test_execute_search_without_criteria_returns_empty():
    query = SelectQuery(entity_type=EntityType.PROCESS)

    with patch("orchestrator.core.search.query.engine.build_candidate_query") as mock_build:
        response = await execute_search(query, db_session=MagicMock())

    assert response.results == []
    mock_build.assert_not_called()


@pytest.mark.parametrize(
    "query_ids,scope_ids,expected",
    [
        pytest.param(None, None, [], id="unscoped"),
        pytest.param(_IDS, None, [_IDS], id="query-ids"),
        pytest.param(None, _IDS, [_IDS], id="server-scope"),
        pytest.param(_IDS, _OTHER_IDS, [_OTHER_IDS, _IDS], id="both-scopes-intersect"),
    ],
)
def test_candidate_query_is_limited_to_entity_ids(
    query_ids: list[UUID] | None, scope_ids: list[UUID] | None, expected: list[list[UUID]]
):
    query = SelectQuery(entity_type=EntityType.PROCESS, entity_ids=query_ids)

    assert _id_scopes(build_candidate_query(query, scope_ids)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        pytest.param(CountQuery(entity_type=EntityType.PROCESS, entity_ids=_IDS), id="count"),
        pytest.param(
            CountQuery(entity_type=EntityType.PROCESS, entity_ids=_IDS, group_by=["process.last_status"]),
            id="grouped-count",
        ),
    ],
)
async def test_execute_aggregation_is_limited_to_entity_ids(query: CountQuery):
    """Counts and group-bys build on the candidate query, which keeps the query's entity_ids."""
    mock_mappings = MagicMock()
    mock_mappings.mappings.return_value.all.return_value = []
    mock_db = AsyncMock()
    mock_db.execute.return_value = mock_mappings

    with (
        patch("orchestrator.core.search.query.engine.build_simple_count_query") as mock_simple,
        patch(
            "orchestrator.core.search.query.engine.build_aggregation_query", return_value=(MagicMock(), [])
        ) as mock_grouped,
        patch("orchestrator.core.search.query.engine.format_aggregation_response"),
    ):
        await execute_aggregation(query, mock_db)

    builder = mock_grouped if query.group_by else mock_simple
    candidate_query = builder.call_args.args[-1]
    assert _id_scopes(candidate_query) == [_IDS]
