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

from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from unittest.mock import MagicMock
from uuid import uuid4

from orchestrator.core.domain.context_cache import get_from_cache, store_in_cache
from orchestrator.core.graphql.extensions import model_cache as model_cache_module
from test.integration_tests.config import GRAPHQL_ENDPOINT, GRAPHQL_HEADERS
from test.integration_tests.graphql.mutations.helpers import mutation_authorization
from test.integration_tests.graphql.mutations.test_start_process import get_start_process_mutation


@contextmanager
def _counting_cache_scope(monkeypatch) -> Iterator[list[int]]:
    """Replace the extension's cache scope with a counter that delegates to the real one."""
    opens: list[int] = []
    real = model_cache_module.cache_subscription_models

    def counting():
        opens.append(1)
        return real()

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
