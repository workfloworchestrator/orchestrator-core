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

from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum
from typing import Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.core.db import SearchQueryTable, get_async_session
from orchestrator.core.schemas.search import (
    CursorInfoSchema,
    PageInfoSchema,
    PathsResponse,
    SearchResultsSchema,
)
from orchestrator.core.schemas.search_requests import SearchExportRequest, SearchRequest
from orchestrator.core.search.core.exceptions import InvalidSearchPageError, QueryStateNotFoundError
from orchestrator.core.search.core.types import EntityType, UIType
from orchestrator.core.search.filters.definitions import TypeDefinition, generate_definitions
from orchestrator.core.search.query import QueryState, engine
from orchestrator.core.search.query.builder import (
    MAX_PATH_ROWS,
    build_paths_query,
    create_path_autocomplete_lquery,
    process_path_rows,
)
from orchestrator.core.search.query.exceptions import SEARCH_INPUT_ERRORS
from orchestrator.core.search.query.export import export_records_to_csv
from orchestrator.core.search.query.page import execute_search_page
from orchestrator.core.search.query.queries import AggregateQuery, CountQuery, ExportQuery, QueryAdapter, SelectQuery
from orchestrator.core.search.query.results import QueryResultsResponse, ResultRow, SearchResult, VisualizationType
from orchestrator.core.search.query.validation import (
    is_lquery_syntactically_valid,
    validate_structured_order_by_element,
)
from orchestrator.core.utils.datetime import nowtz

router = APIRouter()
logger = structlog.get_logger(__name__)


class CSVResponse(Response):
    """A CSV file. As a route's `response_class` it also documents the response as `text/csv`."""

    media_type = "text/csv"


@contextmanager
def search_errors_to_http(failure_message: str, **log_context: Any) -> Iterator[None]:
    """Raise the errors of running a search as HTTPExceptions, shared by every search endpoint.

    Invalid input is a 422, a request that names nothing to search a 400 and a missing saved query a 404, all keeping
    their message; an HTTPException and a database connection timeout pass through (the latter is answered as a 503 by
    the app's exception handler), anything else is logged with `log_context` and reported as a 500 with
    `failure_message`.
    """
    try:
        yield
    except (HTTPException, SQLAlchemyTimeoutError):
        raise
    except InvalidSearchPageError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except SEARCH_INPUT_ERRORS as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e
    except QueryStateNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except Exception as e:
        logger.error(failure_message, error=str(e), **log_context)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"{failure_message}: {e}") from e


async def _perform_search_and_fetch(
    session: AsyncSession,
    entity_type: EntityType | None = None,
    request: SearchRequest | None = None,
    cursor: str | None = None,
    query_id: str | None = None,
    include_columns: bool = True,
) -> SearchResultsSchema[SearchResult]:
    """Execute search with optional pagination.

    Args:
        session: Async database session
        entity_type: Entity type to search
        request: Search request for new search
        cursor: Pagination cursor (loads saved query state)
        query_id: Saved query ID to retrieve and execute
        include_columns: Whether to include response columns in the results (default: True)

    Returns:
        Search results with entity_id, score, and matching_field.
    """
    with search_errors_to_http("Search failed", entity_type=entity_type, query_id=query_id):
        query = request.to_query(entity_type) if request and entity_type and not cursor and not query_id else None
        page = await execute_search_page(
            session, query=query, cursor=cursor, query_id=query_id, include_columns=include_columns
        )
        search_response = page.response
        if not search_response.results:
            return SearchResultsSchema(search_metadata=search_response.metadata)

        page_info = PageInfoSchema(
            has_next_page=page.next_page_cursor is not None,
            next_page_cursor=page.next_page_cursor,
        )

        cursor_info = None
        if search_response.total_items:
            cursor_info = CursorInfoSchema(
                total_items=search_response.total_items,
                start_cursor=search_response.start_cursor,
                end_cursor=search_response.end_cursor,
            )

        return SearchResultsSchema(
            data=search_response.results,
            page_info=page_info,
            search_metadata=search_response.metadata,
            cursor=cursor_info,
        )


@router.post("/subscriptions", response_model=SearchResultsSchema[SearchResult])
async def search_subscriptions(
    request: SearchRequest,
    cursor: str | None = None,
    include_columns: bool = True,
    session: AsyncSession = Depends(get_async_session),
) -> SearchResultsSchema[SearchResult]:
    return await _perform_search_and_fetch(
        session, EntityType.SUBSCRIPTION, request, cursor, include_columns=include_columns
    )


@router.post("/workflows", response_model=SearchResultsSchema[SearchResult])
async def search_workflows(
    request: SearchRequest,
    cursor: str | None = None,
    include_columns: bool = True,
    session: AsyncSession = Depends(get_async_session),
) -> SearchResultsSchema[SearchResult]:
    return await _perform_search_and_fetch(
        session, EntityType.WORKFLOW, request, cursor, include_columns=include_columns
    )


@router.post("/products", response_model=SearchResultsSchema[SearchResult])
async def search_products(
    request: SearchRequest,
    cursor: str | None = None,
    include_columns: bool = True,
    session: AsyncSession = Depends(get_async_session),
) -> SearchResultsSchema[SearchResult]:
    return await _perform_search_and_fetch(
        session, EntityType.PRODUCT, request, cursor, include_columns=include_columns
    )


@router.post("/processes", response_model=SearchResultsSchema[SearchResult])
async def search_processes(
    request: SearchRequest,
    cursor: str | None = None,
    include_columns: bool = True,
    session: AsyncSession = Depends(get_async_session),
) -> SearchResultsSchema[SearchResult]:
    return await _perform_search_and_fetch(
        session, EntityType.PROCESS, request, cursor, include_columns=include_columns
    )


@router.post("/product_blocks", response_model=SearchResultsSchema[SearchResult])
async def search_product_blocks(
    request: SearchRequest,
    cursor: str | None = None,
    include_columns: bool = True,
    session: AsyncSession = Depends(get_async_session),
) -> SearchResultsSchema[SearchResult]:
    return await _perform_search_and_fetch(
        session, EntityType.PRODUCT_BLOCK, request, cursor, include_columns=include_columns
    )


@router.post("/resource_types", response_model=SearchResultsSchema[SearchResult])
async def search_resource_types(
    request: SearchRequest,
    cursor: str | None = None,
    include_columns: bool = True,
    session: AsyncSession = Depends(get_async_session),
) -> SearchResultsSchema[SearchResult]:
    return await _perform_search_and_fetch(
        session, EntityType.RESOURCE_TYPE, request, cursor, include_columns=include_columns
    )


@router.post("/schedules", response_model=SearchResultsSchema[SearchResult])
async def search_schedules(
    request: SearchRequest,
    cursor: str | None = None,
    include_columns: bool = True,
    session: AsyncSession = Depends(get_async_session),
) -> SearchResultsSchema[SearchResult]:
    """Search the schedules made through the API or `load_schedules`."""
    return await _perform_search_and_fetch(
        session, EntityType.SCHEDULE, request, cursor, include_columns=include_columns
    )


class SearchExportEntity(str, Enum):
    """Entity path segments that support `POST /search/{entity}/export`."""

    SUBSCRIPTIONS = "subscriptions"
    WORKFLOWS = "workflows"
    PRODUCTS = "products"
    PROCESSES = "processes"
    PRODUCT_BLOCKS = "product_blocks"
    RESOURCE_TYPES = "resource_types"
    SCHEDULES = "schedules"


EXPORT_ENTITY_TYPES: dict[SearchExportEntity, EntityType] = {
    SearchExportEntity.SUBSCRIPTIONS: EntityType.SUBSCRIPTION,
    SearchExportEntity.WORKFLOWS: EntityType.WORKFLOW,
    SearchExportEntity.PRODUCTS: EntityType.PRODUCT,
    SearchExportEntity.PROCESSES: EntityType.PROCESS,
    SearchExportEntity.PRODUCT_BLOCKS: EntityType.PRODUCT_BLOCK,
    SearchExportEntity.RESOURCE_TYPES: EntityType.RESOURCE_TYPE,
    SearchExportEntity.SCHEDULES: EntityType.SCHEDULE,
}


@router.post(
    "/{entity}/export",
    response_model=SearchResultsSchema[SearchResult],
    summary="Export search results in a single response",
)
async def export_search(
    entity: SearchExportEntity,
    request: SearchExportRequest,
    session: AsyncSession = Depends(get_async_session),
) -> SearchResultsSchema[SearchResult]:
    """Run a search with the export limit and return all results at once.

    Accepts the same body as the search endpoints, but `limit` defaults to, and may go up to,
    `SEARCH_MAX_EXPORT_LIMIT`, so clients can leave it out to export as much as allowed.
    The results are not paginated and the query is not saved: `page_info.has_next_page` signals that
    more results exist than were exported, but no cursor is returned.
    """
    entity_type = EXPORT_ENTITY_TYPES[entity]
    query = request.to_query(entity_type)
    await validate_structured_order_by_element(entity_type, query, session)

    search_response = await engine.execute_search(query, session)

    cursor_info = (
        CursorInfoSchema(
            total_items=search_response.total_items,
            start_cursor=search_response.start_cursor,
            end_cursor=search_response.end_cursor,
        )
        if search_response.total_items
        else None
    )
    return SearchResultsSchema(
        data=search_response.results,
        page_info=PageInfoSchema(has_next_page=search_response.has_more),
        search_metadata=search_response.metadata,
        cursor=cursor_info,
    )


@router.get(
    "/paths",
    response_model=PathsResponse,
    response_model_exclude_none=True,
)
async def list_paths(
    prefix: str = Query("", min_length=0),
    q: str | None = Query(None, description="Query for path suggestions"),
    entity_type: EntityType = Query(EntityType.SUBSCRIPTION),
    limit: int | None = Query(
        None,
        ge=1,
        le=10,
        description="Maximum number of fields (leaves), each with all of its paths. Omit to return every field.",
    ),
    session: AsyncSession = Depends(get_async_session),
) -> PathsResponse:

    if prefix:
        lquery_pattern = create_path_autocomplete_lquery(prefix)

        if not await is_lquery_syntactically_valid(lquery_pattern, session):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Prefix '{prefix}' creates an invalid search pattern.",
            )
    stmt = build_paths_query(entity_type=entity_type, prefix=prefix, q=q)
    stmt = stmt.limit(MAX_PATH_ROWS)
    execute_result = await session.execute(stmt)
    rows = execute_result.all()

    leaves, components = process_path_rows(rows, leaf_limit=limit)
    return PathsResponse(leaves=leaves, components=components)


@router.get(
    "/definitions",
    response_model=dict[UIType, TypeDefinition],
    response_model_exclude_none=True,
)
async def get_definitions() -> dict[UIType, TypeDefinition]:
    """Provide a static definition of operators and schemas for each UI type."""
    return generate_definitions()


@router.get(
    "/queries/{query_id}/results",
    response_model=QueryResultsResponse,
    summary="Fetch full query results by query_id",
)
async def get_query_results(query_id: UUID, session: AsyncSession = Depends(get_async_session)) -> QueryResultsResponse:
    """Fetch full results for any query type (select, count, aggregate).

    Detects query type from stored parameters and executes accordingly,
    always returning QueryResultsResponse for consistent client rendering.
    """
    with search_errors_to_http("Failed to fetch query results", query_id=query_id):
        stmt = select(SearchQueryTable).filter_by(query_id=query_id)
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()
        if not row:
            raise QueryStateNotFoundError(f"Query {query_id} not found")

        query = QueryAdapter.validate_python(row.parameters)

        if isinstance(query, SelectQuery):
            embedding = list(row.query_embedding) if row.query_embedding is not None else None
            search_response = await engine.execute_search(query, session, query_embedding=embedding)
            result_rows = [
                ResultRow(
                    group_values={
                        "entity_id": result.entity_id,
                        "title": result.entity_title,
                        "entity_type": result.entity_type.value,
                    },
                    aggregations={"score": result.score},
                )
                for result in search_response.results
            ]
            return QueryResultsResponse(
                results=result_rows,
                total_results=len(result_rows),
                metadata=search_response.metadata,
                visualization_type=VisualizationType(type="table"),
            )

        if isinstance(query, (CountQuery, AggregateQuery)):
            return await engine.execute_aggregation(query, session)

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported query type: {query.query_type}",
        )


@router.get(
    "/queries/{query_id}",
    response_model=SearchResultsSchema[SearchResult],
    summary="Retrieve saved search results by query_id",
)
async def get_by_query_id(
    query_id: str,
    cursor: str | None = None,
    session: AsyncSession = Depends(get_async_session),
) -> SearchResultsSchema[SearchResult]:
    """Retrieve and execute a saved search by query_id."""
    return await _perform_search_and_fetch(session, query_id=query_id, cursor=cursor)


@router.get(
    "/queries/{query_id}/export",
    summary="Export query results by query_id as a CSV file",
    response_class=CSVResponse,
)
async def export_by_query_id(query_id: str, session: AsyncSession = Depends(get_async_session)) -> CSVResponse:
    """Export search results using query_id, as a CSV file.

    The query is retrieved from the database, re-executed, and its results are written as flattened
    records to a CSV file (semicolon-separated, every value quoted), which is returned as a download.

    Args:
        query_id: QueryTypes UUID
        session: Async database session

    Returns:
        The CSV file, as an attachment.

    Raises:
        HTTPException: 404 if query not found, 400 if invalid data
    """
    with search_errors_to_http("Export failed", query_id=query_id):
        # Load SelectQuery from the database (what gets saved during search)
        query_state = await QueryState.load_from_id(query_id, SelectQuery, session)

        # Convert to ExportQuery with export-appropriate limit
        export_query = ExportQuery(
            entity_type=query_state.query.entity_type,
            filters=query_state.query.filters,
            entity_ids=query_state.query.entity_ids,
            query_text=query_state.query.query_text,
        )

        export_records = await engine.execute_export(export_query, session, query_state.query_embedding)

    filename = f"{export_query.entity_type.value.lower()}_{nowtz():%Y-%m-%d}.csv"
    return CSVResponse(
        content=export_records_to_csv(export_records),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
