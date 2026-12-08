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

from typing import Annotated, Any, ClassVar, Literal, Self, Union
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Discriminator, Field, TypeAdapter, model_validator

from orchestrator.core.search.core.types import EntityType, QueryOperation
from orchestrator.core.search.filters import FilterTree
from orchestrator.core.search.query.mixins import (
    AggregationMixin,
    GroupingMixin,
    SearchMixin,
    StructuredOrderByMixin,
)
from orchestrator.core.settings import app_settings


class BaseQuery(BaseModel):
    """Base model for all query types.

    Contains shared constants, properties, and utilities.
    """

    MIN_LIMIT: ClassVar[int] = 1
    DEFAULT_LIMIT: ClassVar[int] = 10
    MAX_LIMIT: ClassVar[int] = 100
    MAX_EXPORT_LIMIT: ClassVar[int] = app_settings.SEARCH_MAX_EXPORT_LIMIT

    _query_operation: ClassVar[QueryOperation]

    entity_type: EntityType
    filters: FilterTree | None = Field(default=None, description="Structured filters to apply")
    entity_ids: list[UUID] | None = Field(
        default=None,
        description="Only these entities can match. Part of the query, so it is saved with it and a re-run or export "
        "keeps the scope.",
        # Left out when unset, so an unscoped query saves the same parameters as before this field existed.
        exclude_if=lambda entity_ids: entity_ids is None,
    )

    model_config = ConfigDict(extra="forbid")

    @property
    def query_operation(self) -> QueryOperation:
        return self._query_operation

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        """Build query from a dictionary.

        Args:
            data: Dictionary with query parameters

        Returns:
            Query instance of the appropriate type
        """
        return cls.model_validate(data)


class _BaseSelectQuery(BaseQuery, SearchMixin, StructuredOrderByMixin):
    """Fields and rules shared by the select and export queries."""

    @model_validator(mode="after")
    def validate_order_by_requires_structured_search(self) -> Self:
        # Text search ranks by relevance, so the order would be silently dropped.
        if self.order_by and self.query_text:
            raise ValueError("order_by can only be set when query is empty")
        return self


class SelectQuery(_BaseSelectQuery):
    """Query for SELECT operations.

    Composes BaseQuery with SearchMixin for text search, with strict result limits.
    """

    query_type: Literal["select"] = "select"
    _query_operation: ClassVar[QueryOperation] = QueryOperation.SELECT

    limit: int = Field(
        default=BaseQuery.DEFAULT_LIMIT,
        ge=BaseQuery.MIN_LIMIT,
        le=BaseQuery.MAX_LIMIT,
        description="Maximum number of search results to return",
    )


class ExportQuery(_BaseSelectQuery):
    """Query for EXPORT operations .

    Similar to SelectQuery but with higher limits for bulk exports.
    """

    query_type: Literal["export"] = "export"
    _query_operation: ClassVar[QueryOperation] = QueryOperation.SELECT

    limit: int = Field(
        default=BaseQuery.MAX_EXPORT_LIMIT,
        ge=BaseQuery.MIN_LIMIT,
        le=BaseQuery.MAX_EXPORT_LIMIT,
        description="Maximum number of results to export",
    )


class CountQuery(BaseQuery, GroupingMixin):
    """Query for COUNT operations with optional grouping."""

    query_type: Literal["count"] = "count"
    _query_operation: ClassVar[QueryOperation] = QueryOperation.COUNT


class AggregateQuery(BaseQuery, GroupingMixin, AggregationMixin):
    """Query for AGGREGATE operations.

    Composes BaseQuery with GroupingMixin and AggregationMixin
    to provide both grouping and aggregation capabilities.
    """

    query_type: Literal["aggregate"] = "aggregate"
    _query_operation: ClassVar[QueryOperation] = QueryOperation.AGGREGATE

    @model_validator(mode="after")
    def validate_cumulative_aggregation_types(self) -> Self:
        """Validate that cumulative is only used with COUNT and SUM aggregations."""
        if self.cumulative:
            from orchestrator.core.search.aggregations import AggregationType

            for agg in self.aggregations:
                if agg.type in (AggregationType.AVG, AggregationType.MIN, AggregationType.MAX):
                    raise ValueError(
                        f"Cumulative aggregations are not supported for {agg.type.value.upper()} aggregations. "
                        f"Cumulative only works with COUNT and SUM."
                    )
        return self

    def get_pivot_fields(self) -> list[str]:
        """Get all fields needed for EAV pivot including aggregation fields."""
        # Get grouping fields from GroupingMixin
        fields = super().get_pivot_fields()

        # Add aggregation fields
        fields.extend(self.get_aggregation_pivot_fields())

        return list(dict.fromkeys(fields))


Query = Annotated[
    Union[SelectQuery, ExportQuery, CountQuery, AggregateQuery],
    Discriminator("query_type"),
]

QueryAdapter: TypeAdapter[Query] = TypeAdapter(Query)
