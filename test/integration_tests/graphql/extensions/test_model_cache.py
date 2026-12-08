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

"""ModelCacheExtension scope rules: queries cached operation-wide, mutations never.

Mutations can trigger search indexing (startProcess indexes synchronously inside its
resolver). Index planning opens its own per-attempt cache scope and assumes no cache
is active on entry, so the extension must not wrap mutations in one.
"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from unittest import mock
from unittest.mock import MagicMock
from uuid import uuid4

from pydantic import computed_field

from orchestrator.core.db import db
from orchestrator.core.db.models import ProductTable, SubscriptionTable
from orchestrator.core.domain import SUBSCRIPTION_MODEL_REGISTRY, SubscriptionModel
from orchestrator.core.domain.context_cache import cache_subscription_models, get_from_cache, store_in_cache
from orchestrator.core.graphql.extensions import model_cache as model_cache_module
from test.integration_tests.config import GRAPHQL_ENDPOINT, GRAPHQL_HEADERS
from test.integration_tests.graphql.mutations.helpers import mutation_authorization
from test.integration_tests.graphql.mutations.test_start_process import get_start_process_mutation


@contextmanager
def _counting_cache_scope(monkeypatch) -> Iterator[list[int]]:
    """Replace the extension's cache scope with a counter that delegates to the real one."""
    opens: list[int] = []

    def counting():
        opens.append(1)
        return cache_subscription_models()

    monkeypatch.setattr(model_cache_module, "cache_subscription_models", counting)
    yield opens


def test_query_operation_opens_model_cache_scope(fastapi_app_graphql, test_client_graphql, monkeypatch):
    # given
    with _counting_cache_scope(monkeypatch) as opens:
        query = "query MyQuery { workflows(first: 1) { page { name } } }"

        # when
        response = test_client_graphql.post(GRAPHQL_ENDPOINT, json={"query": query})

    # then
    assert response.status_code == HTTPStatus.OK
    assert len(opens) == 1  # one operation-wide scope per query, as since #922


def test_query_operation_rebuilds_a_shared_computed_dependency_once(
    fastapi_app_graphql, test_client_graphql, monkeypatch
):
    """The operation-wide cache must deduplicate a computed-field dependency across results (#922).

    Counting scope opens cannot detect a scope that closes before the resolvers run.
    This test exercises the real resolver stack instead: three subscriptions of one
    product, two of them queried as roots whose computed fields load the same
    dependency subscription. The dependency must be rebuilt exactly once per query.
    """
    # given
    first, second, dependency = sorted(uuid4() for _ in range(3))
    product_id = uuid4()
    product_name = f"Model cache dedup {product_id}"

    class ComputedSubscription(SubscriptionModel, is_base=True):
        @computed_field  # type: ignore[untyped-decorator]
        @property
        def computed_from_dependency(self) -> str:
            return SubscriptionModel.from_subscription(dependency).description

    monkeypatch.setitem(SUBSCRIPTION_MODEL_REGISTRY, product_name, ComputedSubscription)
    db.session.add(
        ProductTable(
            product_id=product_id,
            name=product_name,
            description="Model cache dedup",
            product_type="Test",
            tag="TEST",
            status="active",
        )
    )
    db.session.flush()
    db.session.add_all(
        SubscriptionTable(
            subscription_id=subscription_id,
            product_id=product_id,
            description=description,
            customer_id=str(uuid4()),
            insync=True,
            status="active",
        )
        for subscription_id, description in [(first, "first"), (second, "second"), (dependency, "dependency")]
    )
    db.session.commit()

    query = json.dumps(
        {
            "query": """
                query SubscriptionsByProduct($productId: String!) {
                  subscriptions(first: 10, filterBy: [{field: "productId", value: $productId}]) {
                    page {
                      subscriptionId
                      description
                      productBlockInstances { id }
                    }
                    pageInfo { totalItems }
                  }
                }
            """,
            "variables": {"productId": str(product_id)},
        }
    ).encode()

    with mock.patch.object(
        SubscriptionModel,
        "_get_subscription",
        spec=SubscriptionModel._get_subscription,
        side_effect=SubscriptionModel._get_subscription,
    ) as spy:
        # when
        response = test_client_graphql.post(
            GRAPHQL_ENDPOINT, content=query, headers={"Content-Type": "application/json"}
        )
        rebuilt = [call.args[0] for call in spy.mock_calls]

    # then
    assert response.status_code == HTTPStatus.OK
    result = response.json()
    assert "errors" not in result
    page = result["data"]["subscriptions"]["page"]
    assert {row["subscriptionId"] for row in page} == {str(first), str(second), str(dependency)}
    # every subscription is loaded once and the shared dependency exactly once, not once per result
    assert sorted(rebuilt) == sorted([first, second, dependency])


def test_mutation_operation_does_not_open_model_cache_scope(
    fastapi_app_graphql, test_client_graphql, httpx_mock, monkeypatch
):
    # given
    with _counting_cache_scope(monkeypatch) as opens:
        query = get_start_process_mutation(name="unknown_wf", payload={"payload": {}})

        # when
        with mutation_authorization():
            response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=query, headers=GRAPHQL_HEADERS)

    # then
    assert response.status_code == HTTPStatus.OK
    assert opens == []  # mutations never run inside the cache scope


def test_start_process_mutation_indexes_without_an_inherited_cache(
    fastapi_app_graphql, test_client_graphql, httpx_mock, generic_product_type_1, monkeypatch
):
    # given
    cache_free: list[bool] = []

    def spy(entity_type, entity_id, *args, **kwargs):
        marker = MagicMock()
        marker.subscription_id = uuid4()
        store_in_cache(marker)  # only lands when a cache scope is active
        cache_free.append(get_from_cache(marker.subscription_id) is None)

    monkeypatch.setattr("orchestrator.core.search.indexing.hooks.run_indexing_for_entity", spy)
    query = get_start_process_mutation(name="task_validate_products", payload={"payload": [{}]})

    # when
    with mutation_authorization():
        response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=query, headers=GRAPHQL_HEADERS)

    # then
    assert response.status_code == HTTPStatus.OK
    assert response.json().get("data", {}).get("startProcess", {}).get("id")
    assert cache_free and all(cache_free)  # indexing ran, with no active cache scope
