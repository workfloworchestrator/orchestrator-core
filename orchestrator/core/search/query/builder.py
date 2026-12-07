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

from collections import defaultdict
from itertools import islice
from typing import Any, Sequence
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Select, String, case, cast, func, select
from sqlalchemy.engine import Row
from sqlalchemy.sql.elements import Label
from sqlalchemy.sql.selectable import CTE
from sqlalchemy_utils.types.ltree import Ltree

from orchestrator.core.db.models import AiSearchIndex, AiSearchPaths
from orchestrator.core.search.aggregations import AggregationType, BaseAggregation, CountAggregation
from orchestrator.core.search.core.types import (
    EntityType,
    FieldType,
    FilterOp,
    ResponseColumnData,
    ResponseColumnValue,
    UIType,
)
from orchestrator.core.search.filters import LtreeFilter
from orchestrator.core.search.filters.ltree_filters import LIST_INDEX_WILDCARD, wildcard_list_indexes
from orchestrator.core.search.query.mixins import OrderDirection
from orchestrator.core.search.query.queries import AggregateQuery, CountQuery, Query


class LeafInfo(BaseModel):
    """Information about a leaf (terminal field) in the entity schema."""

    name: str
    ui_types: list[UIType]
    paths: list[str]

    model_config = ConfigDict(
        extra="forbid",
        use_enum_values=True,
    )


class ComponentInfo(BaseModel):
    """Information about a component (nested object) in the entity schema."""

    name: str
    ui_types: list[UIType]

    model_config = ConfigDict(
        extra="forbid",
        use_enum_values=True,
    )


# Callers limit the paths response by leaf, so the SQL query runs without a per-request LIMIT; this caps the
# rows it can return when `q` is short or absent and matches most of ai_search_paths.
MAX_PATH_ROWS = 1000


def create_path_autocomplete_lquery(prefix: str) -> str:
    """Create the lquery pattern for a multi-level path autocomplete search."""
    return f"{prefix}*.*"


def build_candidate_query(query: Query, entity_ids: Sequence[UUID] | None = None) -> Select:
    """Build the base query for retrieving candidate entities.

    Constructs a `SELECT` statement that retrieves distinct `entity_id` values
    from the index table for the given entity type, applying any structured
    filters from the provided query plan.

    Args:
        query: Any query type (SelectQuery, CountQuery, AggregateQuery) containing entity type and optional filters.
            Its own `entity_ids`, when set, also restrict the candidates; they are saved with the query.
        entity_ids: When given, only these entities are candidates. Set by the server (e.g. the related
            subscriptions of a relation field), so it is not part of the query itself. When both scopes are given,
            only entities in both are candidates.

    Returns:
        Select: The SQLAlchemy `Select` object representing the query.
    """

    stmt = (
        select(AiSearchIndex.entity_id, AiSearchIndex.entity_title)
        .where(AiSearchIndex.entity_type == query.entity_type.value)
        .distinct()
    )

    if entity_ids is not None:
        stmt = stmt.where(AiSearchIndex.entity_id.in_(entity_ids))

    if query.entity_ids is not None:
        stmt = stmt.where(AiSearchIndex.entity_id.in_(query.entity_ids))

    if query.filters is not None:
        entity_id_col = AiSearchIndex.entity_id
        stmt = stmt.where(
            query.filters.to_expression(
                entity_id_col,
                entity_type_value=query.entity_type.value,
            )
        )

    return stmt


def build_paths_query(entity_type: EntityType, prefix: str | None = None, q: str | None = None) -> Select:
    """Build the query for retrieving paths and their value types for leaves/components processing.

    Reads the ai_search_paths distinct-paths table (one row per (entity_type, path, value_type)),
    so no GROUP BY is required.

    `q` filters to paths containing it (case-insensitive) before ranking. Callers apply a small LIMIT to
    paths, not leaves, so without the filter the non-matching paths of common leaves (one per product,
    block and list index) fill the result and a long, specific field name never makes the cut.
    Ranking uses `word_similarity`, which scores the best-matching part of the path, so long paths are
    not penalised for their unmatched segments the way plain `similarity` penalises them; plain
    `similarity` only breaks ties, preferring the path that matches most tightly.
    """
    stmt = select(AiSearchPaths.path, AiSearchPaths.value_type).where(AiSearchPaths.entity_type == entity_type.value)

    if prefix:
        lquery_pattern = create_path_autocomplete_lquery(prefix)
        ltree_filter = LtreeFilter(op=FilterOp.MATCHES_LQUERY, value=lquery_pattern)
        stmt = stmt.where(ltree_filter.to_expression(AiSearchPaths.path, path=""))

    if q:
        path_text = cast(AiSearchPaths.path, String)
        # autoescape: field names contain `_`, which is a single-character wildcard in LIKE.
        stmt = stmt.where(path_text.icontains(q, autoescape=True))
        stmt = stmt.order_by(
            func.word_similarity(q, path_text).desc(),
            func.similarity(path_text, q).desc(),
            AiSearchPaths.path,
        )
    else:
        stmt = stmt.order_by(AiSearchPaths.path)

    return stmt


def _clean_path_segments(path: str) -> list[str]:
    """Split a path into its segments, dropping the list-index segments (numeric or the wildcard)."""
    return [seg for seg in path.split(".") if not (seg.isdigit() or seg == LIST_INDEX_WILDCARD)]


def process_path_rows(rows: Sequence[Row], leaf_limit: int | None = None) -> tuple[list[LeafInfo], list[ComponentInfo]]:
    """Process query results to extract leaves and components information.

    Parameters
    ----------
    rows : Sequence[Row]
        Database rows containing path and value_type information, in ranking order
    leaf_limit : int | None
        Keep only the first `leaf_limit` leaves, in the order they first appear in `rows`, each with all of its
        paths. A leaf usually has several paths (one per product, block and list index), so limiting rows instead
        would let a few leaves fill the result. Components are taken from the kept leaves only. None keeps all.

    Paths that differ only in a list index are returned once, with the index replaced by the list-index wildcard
    (`subscription.port.*.node.name`); a filter on that path matches every list element.

    Returns:
    -------
    tuple[list[LeafInfo], list[ComponentInfo]]
        Processed leaves and components
    """
    leaves_dict: dict[str, set[UIType]] = defaultdict(set)
    leaves_paths_dict: dict[str, set[str]] = defaultdict(set)

    # Explicit loop: one pass fills two dicts keyed by leaf, whose insertion order is the ranking order.
    for row in rows:
        path, value_type = row

        path_str = str(path)
        clean_segments = _clean_path_segments(path_str)

        if clean_segments:
            # Last segment is a leaf
            leaf_name = clean_segments[-1]
            ui_type = UIType.from_field_type(FieldType(value_type))
            leaves_dict[leaf_name].add(ui_type)
            leaves_paths_dict[leaf_name].add(wildcard_list_indexes(path_str))

    leaves = [
        LeafInfo(name=leaf, ui_types=list(types), paths=sorted(leaves_paths_dict[leaf]))
        for leaf, types in islice(leaves_dict.items(), leaf_limit)
    ]
    # All segments except the first/last are components
    components_set = {
        component for leaf in leaves for path in leaf.paths for component in _clean_path_segments(path)[1:-1]
    }
    components = [ComponentInfo(name=component, ui_types=[UIType.COMPONENT]) for component in sorted(components_set)]

    return leaves, components


def _build_pivot_column(field_path: str, value_expression: Any, alias: str) -> Label:
    """Select a field's matching row value into a grouped result column.

    1. For every row in the group, CASE returns value_expression only if the row matches field_path.
    2. For all non-matching rows, it returns NULL.
    3. MAX(...) collapses those per-row results into one value.
    """
    return func.max(case((AiSearchIndex.path == Ltree(field_path), value_expression), else_=None)).label(alias)


def _build_pivot_columns(field_paths: list[str]) -> list:
    """Build MAX(CASE ...) pivot column expressions for the given field paths."""
    return [
        _build_pivot_column(field_path, AiSearchIndex.value, BaseAggregation.field_to_alias(field_path))
        for field_path in field_paths
    ]


def _build_pivot_cte(base_query: Select, pivot_fields: list[str]) -> CTE:
    """Build CTE that pivots EAV rows into columns using CASE WHEN."""
    pivot_columns = [AiSearchIndex.entity_id.label("entity_id")] + _build_pivot_columns(pivot_fields)

    return (
        select(*pivot_columns)
        .where(
            AiSearchIndex.entity_id.in_(select(base_query.subquery().c.entity_id)),
            AiSearchIndex.path.in_([Ltree(p) for p in pivot_fields]),
        )
        .group_by(AiSearchIndex.entity_id)
        .cte("pivoted_entities")
    )


def _build_grouping_columns(
    query: CountQuery | AggregateQuery,
    pivot_cte: CTE,
) -> tuple[list[Any], list[Any], list[str]]:
    """Build GROUP BY columns and their SELECT columns.

    Args:
        query: CountQuery or AggregateQuery with group_by and temporal_group_by fields
        pivot_cte: The pivoted CTE containing entity fields as columns

    Returns:
        tuple: (select_columns, group_by_columns, group_column_names)
            - select_columns: List of labeled columns for SELECT
            - group_by_columns: List of columns for GROUP BY clause
            - group_column_names: List of column names (labels) that are grouping columns
    """

    select_columns = []
    group_by_columns = []
    group_column_names = []

    if query.group_by:
        for group_field in query.group_by:
            field_alias = BaseAggregation.field_to_alias(group_field)
            col = getattr(pivot_cte.c, field_alias)
            select_columns.append(col.label(field_alias))
            group_by_columns.append(col)
            group_column_names.append(field_alias)

    if query.temporal_group_by:
        for temp_group in query.temporal_group_by:
            select_col, group_col, col_name = temp_group.to_expression(pivot_cte.c)
            select_columns.append(select_col)
            group_by_columns.append(group_col)
            group_column_names.append(col_name)

    return select_columns, group_by_columns, group_column_names


def _build_aggregation_columns(query: CountQuery | AggregateQuery, pivot_cte: CTE) -> list[Label]:
    """Build aggregation columns (COUNT, SUM, AVG, MIN, MAX).

    Args:
        query: CountQuery or AggregateQuery
        pivot_cte: The pivoted CTE containing entity fields as columns

    Returns:
        List of labeled aggregation expressions
    """

    if isinstance(query, AggregateQuery):
        # AGGREGATE query with custom aggregations
        agg_columns = []
        for agg in query.aggregations:
            if isinstance(agg, CountAggregation):
                agg_columns.append(agg.to_expression(pivot_cte.c.entity_id))
            else:
                agg_columns.append(agg.to_expression(pivot_cte.c))
        return agg_columns

    # CountQuery without aggregations
    count_agg = CountAggregation(type=AggregationType.COUNT, alias="count")
    return [count_agg.to_expression(pivot_cte.c.entity_id)]


def _apply_cumulative_aggregations(
    stmt: Select,
    query: CountQuery | AggregateQuery,
    group_column_names: list[str],
    aggregation_columns: list[Label],
) -> Select:
    """Add cumulative aggregation columns."""

    # At this point, cumulative validation has already happened at query build time
    # in GroupingMixin.validate_grouping_constraints, so we know:
    # temporal_group_by exists and has exactly 1 element when cumulative=True
    if not query.cumulative or not aggregation_columns or not query.temporal_group_by:
        return stmt

    temporal_alias = query.temporal_group_by[0].alias

    base_subquery = stmt.subquery()
    partition_cols = [base_subquery.c[name] for name in group_column_names if name != temporal_alias]
    order_col = base_subquery.c[temporal_alias]

    base_columns = [base_subquery.c[col] for col in base_subquery.c.keys()]

    cumulative_columns = []
    for agg_col in aggregation_columns:
        cumulative_alias = f"{agg_col.key}_cumulative"
        over_kwargs: dict[str, Any] = {"order_by": order_col}
        if partition_cols:
            over_kwargs["partition_by"] = partition_cols
        cumulative_expr = func.sum(base_subquery.c[agg_col.key]).over(**over_kwargs).label(cumulative_alias)
        cumulative_columns.append(cumulative_expr)

    return select(*(base_columns + cumulative_columns)).select_from(base_subquery)


def _apply_ordering(
    stmt: Select,
    query: CountQuery | AggregateQuery,
    group_column_names: list[str],
) -> Select:
    """Apply ordering instructions to the SELECT statement."""
    columns_by_key = {col.key: col for col in stmt.selected_columns}

    if query.order_by:
        order_expressions = []
        for instruction in query.order_by:
            # 1) exact match
            col = columns_by_key.get(instruction.field)
            if col is None:
                # 2) temporal alias,
                for tg in query.temporal_group_by or []:
                    if instruction.field == tg.field or instruction.field == tg.alias:
                        col = columns_by_key.get(tg.alias)
                        if col is not None:
                            break
                if col is None:
                    # 3) normalized field path
                    col = columns_by_key.get(BaseAggregation.field_to_alias(instruction.field))
            if col is None:
                raise ValueError(f"Cannot order by '{instruction.field}'; column not found.")
            order_expressions.append(col.desc() if instruction.direction == OrderDirection.DESC else col.asc())
        return stmt.order_by(*order_expressions)

    if query.temporal_group_by:
        # Default ordering by all grouping columns (ascending)
        order_expressions = [columns_by_key[col_name].asc() for col_name in group_column_names]
        return stmt.order_by(*order_expressions)

    return stmt


def build_response_columns_query(
    entity_ids: list[str],
    entity_type: EntityType,
    response_columns: list[str],
) -> Select:
    """Build a pivot query that returns requested field paths as columns for the given entities.

    Uses the same MAX(CASE ...) pivot pattern as _build_pivot_cte().

    Args:
        entity_ids: List of entity IDs to fetch columns for.
        entity_type: The entity type being searched.
        response_columns: Field paths to pivot into columns.

    Returns:
        Select statement with entity_id and a value/type column pair per requested path.
    """
    # Positional aliases prevent field names from colliding with type metadata or each other.
    pivot_columns = [AiSearchIndex.entity_id.label("entity_id")]
    for index, path in enumerate(response_columns):
        pivot_columns.extend(
            [
                _build_pivot_column(path, AiSearchIndex.value, f"response_value_{index}"),
                _build_pivot_column(path, cast(AiSearchIndex.value_type, String), f"response_type_{index}"),
            ]
        )

    return (
        select(*pivot_columns)
        .where(
            AiSearchIndex.entity_id.in_(entity_ids),
            AiSearchIndex.entity_type == entity_type.value,
            AiSearchIndex.path.in_([Ltree(p) for p in response_columns]),
        )
        .group_by(AiSearchIndex.entity_id)
    )


def _restore_value_type(value: str | None, value_type: str | None) -> ResponseColumnValue:
    """Convert the TEXT stored in the index back to the Python type recorded in value_type.

    Rows indexed before value_type was reconciled (see FieldType.reconcile) can still
    contradict it. Falls back to the stored text rather than raising, which would fail
    the whole response instead of the one inconsistent column.
    """
    if value is None:
        return None

    try:
        field_type = FieldType(value_type) if value_type else FieldType.STRING
    except ValueError:
        return value

    if not field_type.matches(value):
        return value

    match field_type:
        case FieldType.BOOLEAN:
            return value.strip().lower() == "true"
        case FieldType.INTEGER:
            return int(value)
        case FieldType.FLOAT:
            return float(value)
        case _:
            return value


def process_response_columns(
    rows: Sequence[Row],
    response_columns: list[str],
) -> ResponseColumnData:
    """Convert pivot query rows into a mapping of entity_id -> {path: value}.

    Values are restored to the Python type recorded in the index's value_type column
    (bool, int, float); every other type is returned as the stored string.

    Args:
        rows: Result rows from build_response_columns_query.
        response_columns: The original field paths requested.

    Returns:
        Dict mapping entity_id to a dict of path -> typed value (or None).
    """

    def convert(row: Row, index: int) -> ResponseColumnValue:
        value = getattr(row, f"response_value_{index}", None)
        return _restore_value_type(None if value is None else str(value), getattr(row, f"response_type_{index}", None))

    return {
        str(row.entity_id): {path: convert(row, index) for index, path in enumerate(response_columns)} for row in rows
    }


def build_simple_count_query(base_query: Select) -> Select:
    """Build a simple count query without grouping.

    Args:
        base_query: Base candidate query with filters applied

    Returns:
        Select statement that counts distinct entity IDs
    """
    candidates = base_query.subquery()
    return select(func.count(func.distinct(candidates.c.entity_id)).label("total_count")).select_from(candidates)


def build_aggregation_query(query: CountQuery | AggregateQuery, base_query: Select) -> tuple[Select, list[str]]:
    """Build aggregation query with GROUP BY and aggregation functions.

    Handles EAV storage by pivoting rows to columns, then applying SQL aggregations.
    This function only handles grouped aggregations. Simple counts are handled directly
    in the engine.

    Args:
        query: CountQuery or AggregateQuery with group_by and optional aggregations
        base_query: Base candidate query with filters applied

    Returns:
        tuple: (query_stmt, group_column_names)
            - query_stmt: SQLAlchemy Select statement for grouped aggregation
            - group_column_names: List of column names that are grouping columns
    """
    pivot_cte = _build_pivot_cte(base_query, query.get_pivot_fields())
    select_cols, group_cols, group_col_names = _build_grouping_columns(query, pivot_cte)
    agg_cols = _build_aggregation_columns(query, pivot_cte)

    stmt = select(*(select_cols + agg_cols)).select_from(pivot_cte)
    if group_cols:
        stmt = stmt.group_by(*group_cols)

    stmt = _apply_cumulative_aggregations(stmt, query, group_col_names, agg_cols)
    stmt = _apply_ordering(stmt, query, group_col_names)

    return stmt, group_col_names
