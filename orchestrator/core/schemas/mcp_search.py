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

"""Request/response schemas for the search-engine MCP tools.

These mirror the (now removed) orchestrator-agent toolset: the agent used to
reach into the search engine directly; the same capability is now exposed as
self-contained MCP tools so any agent can drive search/aggregation over MCP.
"""

import json
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BeforeValidator, Field, model_validator

from orchestrator.core.schemas.base import OrchestratorBaseModel
from orchestrator.core.schemas.mcp_tools import SubscriptionDetails
from orchestrator.core.search.aggregations import Aggregation, TemporalGrouping
from orchestrator.core.search.core.types import EntityType, RetrieverType
from orchestrator.core.search.entity_lookup import ResolvedEntity
from orchestrator.core.search.filters import FilterTree
from orchestrator.core.search.query.mixins import OrderBy
from orchestrator.core.search.query.queries import BaseQuery
from orchestrator.core.search.query.results import ResultRow

# --- Requests -------------------------------------------------------------


def _decode_json_text(value: Any) -> Any:
    """The value JSON text encodes; anything else, and text that is not JSON, is returned for pydantic to validate.

    Some LLMs send a nested tool argument (a filter tree, a list of aggregations) as a JSON-encoded string instead
    of an object or array. Accepting it here saves the round trip; text that is not JSON is left as it is, so the
    validation error still reports the real problem. The generated JSON schema is unchanged.
    """
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (ValueError, RecursionError):  # RecursionError: deeply nested text is invalid input, not a crash
        return value


JsonText = BeforeValidator(_decode_json_text)

# At most one page of results, so the default limit (the number of ids) is always a valid limit.
MAX_ENTITY_IDS = BaseQuery.MAX_LIMIT

ENTITY_TYPE_DESCRIPTION = (
    "SUBSCRIPTION, PRODUCT, PRODUCT_BLOCK, RESOURCE_TYPE, WORKFLOW (workflows and tasks), PROCESS or SCHEDULE."
)


class SearchToolRequest(OrchestratorBaseModel):
    entity_type: EntityType = Field(description=f"Type of entity to search: {ENTITY_TYPE_DESCRIPTION}")
    query_text: str | None = Field(
        default=None,
        description="Free-text query for semantic/fuzzy ranking (e.g. a name, description fragment, or id).",
    )
    filters: Annotated[FilterTree | None, JsonText] = Field(
        default=None,
        description="Structured filter tree. Use discover_filter_paths and get_valid_operators to build valid paths/operators first.",
    )
    entity_ids: Annotated[list[UUID] | None, JsonText] = Field(
        default=None,
        min_length=1,
        max_length=MAX_ENTITY_IDS,
        description=f"Only search within these entities: at most {MAX_ENTITY_IDS} UUIDs of entity_type, for example "
        "the rows shown on the user's page. Alone, it returns those entities; with query_text and/or filters, only "
        "those of them that match. Results are not returned in the given order, so map them back by entity_id. "
        "The scope is saved with the query, so export_query exports only these entities.",
    )
    limit: int = Field(
        default=BaseQuery.DEFAULT_LIMIT,
        ge=BaseQuery.MIN_LIMIT,
        le=BaseQuery.MAX_LIMIT,
        description=f"Maximum number of results to return. Defaults to {BaseQuery.DEFAULT_LIMIT}, or to the number "
        "of entity_ids when those are given.",
    )
    retriever: RetrieverType | None = Field(
        default=None,
        description="Force a ranking strategy (FUZZY/SEMANTIC/HYBRID). Requires query_text. Omit to auto-route.",
    )
    allow_fallback: bool = Field(
        default=True,
        description="Broaden when a filtered search returns nothing: retry with looser filters to surface the "
        "closest matches. Set false to report no matches instead.",
    )

    @model_validator(mode="after")
    def require_search_criteria(self) -> "SearchToolRequest":
        """Reject a criteria-less search instead of silently returning zero results.

        Without this, a bare call ranks nothing (the engine returns an empty
        response) and LLM callers report "no data" as fact. Failing loudly here
        steers them to the enumeration tools instead.
        """
        if not self.query_text and self.filters is None and self.entity_ids is None:
            raise ValueError(
                "search requires query_text, filters and/or entity_ids; it does not enumerate entities. "
                "To list entities without search criteria use the list tools instead: "
                "list_subscriptions, list_products, list_workflows or list_recent_processes."
            )
        return self

    @model_validator(mode="after")
    def default_limit_to_entity_ids(self) -> "SearchToolRequest":
        """Return every given entity by default, instead of the first DEFAULT_LIMIT with ``has_more``."""
        if self.entity_ids and "limit" not in self.model_fields_set:
            self.limit = len(self.entity_ids)
        return self


class AggregateToolRequest(OrchestratorBaseModel):
    entity_type: EntityType = Field(description=f"Type of entity to aggregate over: {ENTITY_TYPE_DESCRIPTION}")
    operation: Literal["count", "aggregate"] = Field(
        default="count",
        description="'count' to count rows (optionally grouped); 'aggregate' to compute SUM/AVG/MIN/MAX (requires aggregations).",
    )
    filters: Annotated[FilterTree | None, JsonText] = Field(
        default=None, description="Structured filter tree to apply before aggregating."
    )
    entity_ids: Annotated[list[UUID] | None, JsonText] = Field(
        default=None,
        min_length=1,
        max_length=MAX_ENTITY_IDS,
        description=f"Only aggregate over these entities: at most {MAX_ENTITY_IDS} UUIDs of entity_type, for example "
        "the rows shown on the user's page. Combined with filters, only those of them that match are counted.",
    )
    group_by: Annotated[list[str] | None, JsonText] = Field(default=None, description="Field paths to group by.")
    aggregations: Annotated[list[Aggregation] | None, JsonText] = Field(
        default=None,
        description="Aggregations to compute (required when operation='aggregate').",
    )
    temporal_group_by: Annotated[list[TemporalGrouping] | None, JsonText] = Field(
        default=None, description="Group datetime fields by time period (month, year, ...)."
    )
    cumulative: bool = Field(default=False, description="Running totals over a single temporal grouping.")
    order_by: Annotated[list[OrderBy] | None, JsonText] = Field(
        default=None, description="Order grouped results by a grouping field or aggregation alias."
    )
    visualization_type: Literal["bar", "line", "pie"] | None = Field(
        default=None,
        description="Preferred chart type for rendering the grouped result to the user: 'bar' (count "
        "per category), 'line' (a value over time), or 'pie' (share of a whole). Echoed back in the "
        "response's 'visualization' field; when omitted, a heuristic based on the data shape is used.",
    )


class DiscoverFilterPathsRequest(OrchestratorBaseModel):
    field_names: list[str] = Field(
        description="Field names to look up filterable paths for (e.g. ['status', 'customer'])."
    )
    entity_type: EntityType = Field(description="Entity type whose schema to search.")


class ResolveEntityRequest(OrchestratorBaseModel):
    id_or_prefix: str = Field(description="A full entity UUID or a partial id-prefix (at least 4 hex characters).")
    entity_type: EntityType = Field(description="Type of entity the id refers to.")


class ExportQueryRequest(OrchestratorBaseModel):
    query_id: UUID = Field(description="The query_id returned by a previous search call.")


# --- Responses ------------------------------------------------------------


class SearchToolResultItem(OrchestratorBaseModel):
    entity_id: str
    entity_type: EntityType
    title: str
    score: float


class SearchToolResponse(OrchestratorBaseModel):
    query_id: UUID = Field(description="Persisted query id; pass to export_query to download full results as CSV.")
    entity_type: EntityType
    returned: int = Field(description="Number of results returned in this response.")
    has_more: bool = Field(description="True if more matches exist beyond the returned limit.")
    search_type: str = Field(description="Which strategy produced these results (structured/semantic/fuzzy/hybrid).")
    fallback_used: bool = Field(
        default=False,
        description="True when the exact filtered search was empty and these are the closest matches "
        "(filters relaxed or dropped, ranked by similarity) rather than exact matches — tell the user they are "
        "approximate.",
    )
    results: list[SearchToolResultItem]


class AggregateToolResponse(OrchestratorBaseModel):
    query_id: UUID
    total_results: int
    visualization: str = Field(description="Suggested visualization type (table, line, bar, ...).")
    results: list[ResultRow]


class FieldPathDiscovery(OrchestratorBaseModel):
    status: Literal["OK", "NOT_FOUND"]
    guidance: str
    leaves: list[dict[str, Any]] = []
    components: list[dict[str, Any]] = []


class ResolveEntityResponse(OrchestratorBaseModel):
    status: Literal["unique", "candidates", "not_found"]
    entity_type: EntityType
    entity_id: str | None = None
    title: str | None = None
    subscription: SubscriptionDetails | None = Field(
        default=None,
        description="On a unique SUBSCRIPTION match: its flat header (status, product, customer, dates).",
    )
    candidates: list[ResolvedEntity] = []
    message: str


class ExportQueryResponse(OrchestratorBaseModel):
    query_id: UUID
    download_path: str = Field(description="Relative API path that returns the export as a CSV file.")
    message: str
