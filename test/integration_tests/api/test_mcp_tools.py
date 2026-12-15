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

import csv
import io
from http import HTTPStatus
from unittest import mock
from uuid import uuid4

import pytest
from sqlalchemy_utils import Ltree

from orchestrator.core.db import db
from orchestrator.core.db.models import AiSearchIndex
from orchestrator.core.search.core.types import EntityType, FieldType
from orchestrator.core.utils.errors import DBInternalError


def test_list_subscriptions(product_type_1_subscription_factory, product_type_1_subscriptions_factory, test_client):
    older_id, newer_id = product_type_1_subscriptions_factory(2)
    initial_id = product_type_1_subscription_factory(description="not yet provisioned", start_date=None)

    response = test_client.post("/api/agent/list_subscriptions", json={})

    assert response.status_code == HTTPStatus.OK
    body = response.json()
    assert body["has_more"] is False
    # Newest first; a NULL start_date means not yet provisioned, i.e. newest.
    assert [s["subscription_id"] for s in body["subscriptions"]] == [initial_id, newer_id, older_id]


def test_list_subscriptions_truncates_at_limit(product_type_1_subscriptions_factory, test_client):
    product_type_1_subscriptions_factory(2)

    response = test_client.post("/api/agent/list_subscriptions", json={"limit": 1})

    assert response.status_code == HTTPStatus.OK
    body = response.json()
    assert len(body["subscriptions"]) == 1
    assert body["has_more"] is True


@mock.patch("orchestrator.core.api.api_v1.endpoints.mcp_tools.get_subscription_async")
def test_get_subscription_available_workflows_db_error(mock_get_subscription_async, test_client):
    mock_get_subscription_async.side_effect = DBInternalError("Database error while looking up subscription abc-123")

    response = test_client.post(
        "/api/agent/get_subscription_available_workflows", json={"subscription_id": str(uuid4())}
    )

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert "abc-123" not in response.text


def test_get_subscription_available_workflows_returns_uppercase_targets_only(
    product_type_1_subscription_factory, test_client
):
    """The agent tool omits the deprecated lowercase target aliases (removed in 6.0.0)."""
    subscription_id = product_type_1_subscription_factory()

    response = test_client.post(
        "/api/agent/get_subscription_available_workflows", json={"subscription_id": subscription_id}
    )

    assert response.status_code == HTTPStatus.OK
    body = response.json()
    assert {"CREATE", "MODIFY", "TERMINATE", "SYSTEM", "VALIDATE", "RECONCILE"} <= body.keys()
    assert not {"create", "modify", "terminate", "system", "validate", "reconcile"} & body.keys()


def test_resolve_entity_gives_a_unique_subscription_with_its_header(product_type_1_subscription_factory, test_client):
    subscription_id = product_type_1_subscription_factory(description="a resolved subscription")

    response = test_client.post(
        "/api/agent/resolve_entity", json={"id_or_prefix": subscription_id, "entity_type": "SUBSCRIPTION"}
    )

    assert response.status_code == HTTPStatus.OK
    body = response.json()
    assert (body["status"], body["entity_id"]) == ("unique", subscription_id)
    header = body["subscription"]
    assert (header["subscription_id"], header["description"]) == (subscription_id, "a resolved subscription")
    assert {"status", "insync", "product", "customer_id", "start_date", "end_date", "note"} <= header.keys()


# --- search and aggregate scoped to entity_ids ----------------------------------------------------------------------
# Filter-only searches (structured retriever) over hand-written index rows, so no embeddings are needed.

HIT_FILTER = {
    "op": "AND",
    "children": [{"path": "subscription.marker", "condition": {"op": "eq", "value": "hit"}, "value_kind": "string"}],
}


def _index_row(entity_id, value):
    return AiSearchIndex(
        entity_type=EntityType.SUBSCRIPTION,
        entity_id=entity_id,
        entity_title=f"title {entity_id}",
        path=Ltree("subscription.marker"),
        value=value,
        value_type=FieldType.STRING,
        content_hash=uuid4().hex,
    )


@pytest.fixture
def indexed_subscriptions(product_type_1_subscriptions_factory):
    """Three subscriptions indexed as hits plus one as a miss, which HIT_FILTER excludes; each group sorted by id."""
    *hits, miss = sorted(product_type_1_subscriptions_factory(4))
    db.session.add_all([_index_row(sub_id, "hit") for sub_id in hits] + [_index_row(miss, "miss")])
    db.session.commit()
    return hits, miss


def _search(test_client, **params):
    response = test_client.post("/api/agent/search", json={"entity_type": "SUBSCRIPTION", **params})
    assert response.status_code == HTTPStatus.OK, response.text
    return response.json()


def test_search_entity_ids_alone_return_those_entities(test_client, indexed_subscriptions):
    hits, miss = indexed_subscriptions
    wanted = [miss, hits[0]]  # not in id order, the results are

    body = _search(test_client, entity_ids=wanted)

    assert [r["entity_id"] for r in body["results"]] == sorted(wanted)
    assert body["has_more"] is False
    assert body["fallback_used"] is False


def test_search_entity_ids_with_filters_keep_the_matching_ones(test_client, indexed_subscriptions):
    hits, miss = indexed_subscriptions

    body = _search(test_client, entity_ids=[hits[0], hits[1], miss], filters=HIT_FILTER)

    assert sorted(r["entity_id"] for r in body["results"]) == sorted(hits[:2])


def test_search_entity_ids_default_limit_returns_every_id(test_client, indexed_subscriptions):
    hits, miss = indexed_subscriptions

    body = _search(test_client, entity_ids=[*hits, miss])

    assert body["returned"] == 4
    assert body["has_more"] is False


def test_search_entity_ids_export_keeps_the_scope(test_client, indexed_subscriptions):
    hits, _miss = indexed_subscriptions
    body = _search(test_client, entity_ids=hits[:2], filters=HIT_FILTER)

    export = test_client.post("/api/agent/export_query", json={"query_id": body["query_id"]})
    assert export.status_code == HTTPStatus.OK
    csv_response = test_client.get(export.json()["download_path"])

    assert csv_response.status_code == HTTPStatus.OK
    rows = list(csv.DictReader(io.StringIO(csv_response.text), delimiter=";"))
    assert sorted(row["subscription_id"] for row in rows) == sorted(hits[:2])


def test_aggregate_count_is_limited_to_entity_ids(test_client, indexed_subscriptions):
    hits, miss = indexed_subscriptions

    response = test_client.post(
        "/api/agent/aggregate",
        json={
            "entity_type": "SUBSCRIPTION",
            "operation": "count",
            "entity_ids": [hits[0], miss],
            "filters": HIT_FILTER,
        },
    )

    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json()["results"][0]["aggregations"] == {"total_count": 1}
