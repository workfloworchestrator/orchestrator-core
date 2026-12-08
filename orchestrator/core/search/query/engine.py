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

from collections.abc import Sequence
from uuid import UUID

import structlog
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.core.search.core.types import ResponseColumnData, SearchMetadata
from orchestrator.core.search.query.builder import (
    build_aggregation_query,
    build_candidate_query,
    build_response_columns_query,
    build_simple_count_query,
    process_response_columns,
)
from orchestrator.core.search.query.export import fetch_export_data
from orchestrator.core.search.query.queries import AggregateQuery, CountQuery, ExportQuery, SelectQuery
from orchestrator.core.search.query.results import (
    QueryResultsResponse,
    SearchResponse,
    format_aggregation_response,
    format_search_response,
)
from orchestrator.core.search.retrieval.pagination import PageCursor
from orchestrator.core.search.retrieval.retrievers import Retriever
from orchestrator.core.search.retrieval.retrievers.structured import StructuredRetriever
from orchestrator.core.search.retrieval.session import apply_session_settings

logger = structlog.get_logger(__name__)


async def _create_cursor_info(
    final_stmt: Select,
    db_session: AsyncSession,
    cursor: PageCursor | None,
    query: SelectQuery | ExportQuery,
    query_embedding: list[float] | None,
    candidate_query: Select,
    row_count: int,
    offset: int,
) -> tuple[int | None, int | None, int | None]:
    total_count_stmt = Retriever.route(query, None, query_embedding).apply(candidate_query) if cursor else final_stmt
    total_items_or_none = await db_session.scalar(select(func.count()).select_from(total_count_stmt.subquery()))
    total_items = total_items_or_none or 0
    if not row_count:
        return total_items, None, None
    count_with_cursor_or_none = (
        await db_session.scalar(select(func.count()).select_from(final_stmt.subquery())) if cursor else total_items
    )
    count_with_cursor = count_with_cursor_or_none or 0
    start_cursor = total_items - count_with_cursor + offset
    row_end_cursor_count = row_count - (2 if row_count > query.limit else 1)
    end_cursor = start_cursor + row_end_cursor_count
    return total_items, start_cursor, end_cursor


async def _execute_search(
    query: SelectQuery | ExportQuery,
    db_session: AsyncSession,
    limit: int,
    cursor: PageCursor | None = None,
    query_embedding: list[float] | None = None,
    entity_ids: Sequence[UUID] | None = None,
    offset: int = 0,
) -> SearchResponse:
    """Internal implementation to execute search with specified query.

    Args:
        query: The SELECT or EXPORT query with vector, fuzzy, or filter criteria.
        db_session: The active SQLAlchemy session for executing the query.
        limit: Maximum number of results to return.
        cursor: Optional pagination cursor.
        query_embedding: Optional pre-computed query embedding to use instead of generating a new one.
        entity_ids: Optional scope; only these entities can be returned.
        offset: Number of ranked results to skip.

    Returns:
        SearchResponse with results and embedding (for internal use).
    """
    # The query's own `entity_ids` (the MCP tools) are a criterion on their own: they return those entities. The
    # server-side `entity_ids` argument (GraphQL `entityIds` and relation fields) only narrows a search, as it always did.
    if not query.query_text and not query.filters and query.entity_ids is None:
        logger.warning("No search criteria provided (query_text, filters or entity_ids).")
        return SearchResponse(results=[], metadata=SearchMetadata.empty())

    candidate_query = build_candidate_query(query, entity_ids)

    if Retriever.needs_embedding(query) and not query_embedding and query.vector_query:
        from orchestrator.core.search.core.embedding import QueryEmbedder

        query_embedding = await QueryEmbedder.generate_for_text_async(query.vector_query)

    retriever = Retriever.route(query, cursor, query_embedding)
    logger.debug("Using retriever", retriever_type=retriever.__class__.__name__)

    await apply_session_settings(db_session, retriever.session_settings)

    final_stmt = retriever.apply(candidate_query)
    final_stmt_with_limit = retriever.with_filter_matches(final_stmt.offset(offset).limit(limit), query.filters)
    logger.debug(final_stmt_with_limit)

    execute_result = await db_session.execute(final_stmt_with_limit)
    result = execute_result.mappings().all()
    result_rows = list(result)
    row_count = len(result_rows)

    total_items: int | None = None
    start_cursor: int | None = None
    end_cursor: int | None = None
    if isinstance(retriever, StructuredRetriever):
        total_items, start_cursor, end_cursor = await _create_cursor_info(
            final_stmt, db_session, cursor, query, query_embedding, candidate_query, row_count, offset
        )

    column_data: ResponseColumnData | None = None
    if query.response_columns and result_rows:
        result_ids = [str(row.entity_id) for row in result_rows]
        col_stmt = build_response_columns_query(result_ids, query.entity_type, query.response_columns)
        col_execute_result = await db_session.execute(col_stmt)
        col_rows = col_execute_result.all()
        column_data = process_response_columns(col_rows, query.response_columns)

    return format_search_response(
        result_rows, query, retriever.metadata, query_embedding, total_items, start_cursor, end_cursor, column_data
    )


async def execute_search(
    query: SelectQuery | ExportQuery,
    db_session: AsyncSession,
    cursor: PageCursor | None = None,
    query_embedding: list[float] | None = None,
    entity_ids: Sequence[UUID] | None = None,
    offset: int = 0,
) -> SearchResponse:
    """Execute a SELECT search query.

    This executes a SELECT action search using vector/fuzzy/filter search with ranking.

    Args:
        query: SelectQuery or ExportQuery with search criteria
        db_session: Database session
        cursor: Optional pagination cursor
        query_embedding: Optional pre-computed embedding
        entity_ids: Optional scope; only these entities can be returned. It is not stored with the query, so a
            caller paging with a cursor must pass the same scope again.
        offset: Number of ranked results to skip; structured search only (see `Retriever.supports_offset`).

    Returns:
        SearchResponse with ranked results
    """

    # Fetch one extra to determine if there is a next page
    fetch_limit = query.limit + 1 if query.limit > 0 else query.limit
    response = await _execute_search(query, db_session, fetch_limit, cursor, query_embedding, entity_ids, offset)
    has_more = len(response.results) > query.limit and query.limit > 0

    # Trim to requested limit
    response.results = response.results[: query.limit]
    response.has_more = has_more

    return response


async def execute_export(
    query: ExportQuery,
    db_session: AsyncSession,
    query_embedding: list[float] | None = None,
) -> list[dict]:
    """Execute a search and export flattened entity data.

    Args:
        query: ExportQuery with search criteria
        db_session: Database session
        query_embedding: Optional pre-computed embedding

    Returns:
        List of flattened entity records suitable for export.
    """
    search_response = await _execute_search(
        query=query,
        db_session=db_session,
        limit=query.limit,
        query_embedding=query_embedding,
    )

    entity_ids = [res.entity_id for res in search_response.results]
    return fetch_export_data(query.entity_type, entity_ids)


async def execute_aggregation(
    query: CountQuery | AggregateQuery,
    db_session: AsyncSession,
) -> QueryResultsResponse:
    """Execute aggregation query and return formatted results.

    Args:
        query: CountQuery or AggregateQuery
        db_session: Database session

    Returns:
        QueryResultsResponse with results and metadata
    """
    candidate_query = build_candidate_query(query)

    if isinstance(query, CountQuery) and not query.group_by and not query.temporal_group_by:
        # Simple count without grouping
        agg_query = build_simple_count_query(candidate_query)
        group_column_names: list[str] = []
    else:
        # Grouped aggregation - needs pivoting
        agg_query, group_column_names = build_aggregation_query(query, candidate_query)

    logger.debug("Executing aggregation query", sql=str(agg_query))

    agg_execute_result = await db_session.execute(agg_query)
    result_rows = agg_execute_result.mappings().all()

    return format_aggregation_response(result_rows, group_column_names, query)
