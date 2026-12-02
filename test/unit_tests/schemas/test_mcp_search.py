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

"""Tests for the search-engine MCP tool requests: nested arguments may arrive as JSON text, entity_ids scope them."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from orchestrator.core.schemas.mcp_search import AggregateToolRequest, SearchToolRequest
from orchestrator.core.search.core.types import EntityType
from orchestrator.core.search.filters import FilterTree
from orchestrator.core.search.query.queries import BaseQuery

FILTER_TREE = {
    "op": "AND",
    "children": [{"path": "subscription.status", "condition": {"op": "eq", "value": "active"}, "value_kind": "string"}],
}
COUNT = {"type": "count", "alias": "n"}


@pytest.mark.parametrize(
    "model,field,value",
    [
        pytest.param(SearchToolRequest, "filters", FILTER_TREE, id="search-filters"),
        pytest.param(AggregateToolRequest, "filters", FILTER_TREE, id="aggregate-filters"),
        pytest.param(AggregateToolRequest, "group_by", ["subscription.status"], id="aggregate-group-by"),
        pytest.param(AggregateToolRequest, "aggregations", [COUNT], id="aggregate-aggregations"),
    ],
)
def test_json_text_is_the_same_as_the_object(model: Any, field: str, value: Any) -> None:
    base = {"entity_type": "SUBSCRIPTION", "query_text": "x"}

    as_object = model.model_validate({**base, field: value})
    as_text = model.model_validate({**base, field: json.dumps(value)})

    assert as_text == as_object
    assert getattr(as_text, field) is not None


def test_json_text_filters_become_a_filter_tree() -> None:
    request = SearchToolRequest.model_validate({"entity_type": "SUBSCRIPTION", "filters": json.dumps(FILTER_TREE)})

    assert isinstance(request.filters, FilterTree)
    assert request.filters.op == "AND"


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("{not json", id="malformed-json"),
        pytest.param("active", id="plain-text"),
        pytest.param("42", id="json-scalar"),
        pytest.param('"text"', id="json-string"),
        pytest.param(json.dumps({"op": "AND"}), id="json-object-of-the-wrong-shape"),
        pytest.param("[" * 100_000 + "]" * 100_000, id="nested-deeper-than-json-can-parse"),
    ],
)
def test_text_that_is_not_a_filter_tree_is_still_rejected(value: str) -> None:
    with pytest.raises(ValidationError) as error:
        SearchToolRequest.model_validate({"entity_type": "SUBSCRIPTION", "filters": value})

    assert error.value.errors()[0]["loc"][0] == "filters"


@pytest.mark.parametrize("model", [SearchToolRequest, AggregateToolRequest])
def test_the_generated_schema_still_describes_an_object(model: Any) -> None:
    schema = json.dumps(model.model_json_schema()["properties"]["filters"])

    assert "FilterTree" in schema
    assert '"string"' not in schema


ENTITY_IDS = [UUID("7f0e0b5c-2a3e-4b6a-9a59-1c3c6e9e4a01"), UUID("0d9b1d2e-8f4c-4c1a-b2a7-5e6f7a8b9c02")]


def test_search_without_criteria_is_rejected() -> None:
    with pytest.raises(ValidationError, match="requires query_text, filters and/or entity_ids") as error:
        SearchToolRequest.model_validate({"entity_type": "SUBSCRIPTION"})

    assert "list_subscriptions" in str(error.value)


@pytest.mark.parametrize("model", [SearchToolRequest, AggregateToolRequest])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param([str(entity_id) for entity_id in ENTITY_IDS], id="list"),
        pytest.param(json.dumps([str(entity_id) for entity_id in ENTITY_IDS]), id="json-text"),
    ],
)
def test_entity_ids_alone_are_search_criteria(model: Any, value: Any) -> None:
    request = model.model_validate({"entity_type": "PROCESS", "entity_ids": value})

    assert request.entity_ids == ENTITY_IDS


@pytest.mark.parametrize("model", [SearchToolRequest, AggregateToolRequest])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(["not-a-uuid"], id="not-a-uuid"),
        pytest.param(["1234"], id="integer-id"),
        pytest.param([], id="empty"),
        pytest.param([str(uuid4()) for _ in range(101)], id="more-than-100"),
        pytest.param("not-a-uuid", id="plain-text"),
    ],
)
def test_invalid_entity_ids_are_rejected(model: Any, value: Any) -> None:
    with pytest.raises(ValidationError) as error:
        model.model_validate({"entity_type": "PROCESS", "query_text": "x", "entity_ids": value})

    assert error.value.errors()[0]["loc"][0] == "entity_ids"


def test_one_hundred_entity_ids_are_accepted() -> None:
    entity_ids = [uuid4() for _ in range(100)]

    request = SearchToolRequest.model_validate({"entity_type": "PROCESS", "entity_ids": entity_ids})

    assert request.entity_ids == entity_ids


@pytest.mark.parametrize(
    "fields,expected_limit",
    [
        pytest.param({}, BaseQuery.DEFAULT_LIMIT, id="no-ids-default"),
        pytest.param({"entity_ids": [str(uuid4()) for _ in range(40)]}, 40, id="ids-set-the-default"),
        pytest.param({"entity_ids": [str(uuid4())]}, 1, id="one-id"),
        pytest.param({"entity_ids": [str(uuid4()) for _ in range(40)], "limit": 5}, 5, id="explicit-limit-wins"),
        pytest.param(
            {"entity_ids": [str(uuid4()) for _ in range(5)], "limit": BaseQuery.DEFAULT_LIMIT},
            BaseQuery.DEFAULT_LIMIT,
            id="explicit-default-limit-wins",
        ),
    ],
)
def test_limit_defaults_to_the_number_of_entity_ids(fields: dict[str, Any], expected_limit: int) -> None:
    request = SearchToolRequest.model_validate({"entity_type": "WORKFLOW", "query_text": "x", **fields})

    assert request.limit == expected_limit


@pytest.mark.parametrize("model", [SearchToolRequest, AggregateToolRequest])
def test_entity_type_description_lists_every_entity_type(model: Any) -> None:
    description = model.model_json_schema()["properties"]["entity_type"]["description"]

    assert all(entity_type.value in description for entity_type in EntityType)
