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

"""Integration tests for matching path filters, with and without a list-index wildcard, on PostgreSQL."""

from uuid import UUID, uuid4

import pytest

from orchestrator.core.db import db
from orchestrator.core.search.filters import FilterTree, PathFilter
from test.integration_tests.search._helpers import index_row, seed_rows


def _matching_entity_ids(path: str, value: str) -> set[UUID]:
    path_filter = PathFilter.model_validate(
        {"path": path, "condition": {"op": "eq", "value": value}, "value_kind": "string"}
    )
    stmt = FilterTree(children=[path_filter]).matching_entity_ids(entity_type_value="SUBSCRIPTION")
    return set(db.session.execute(stmt).scalars())


@pytest.mark.parametrize(
    ("filter_path", "indexed", "expected_matches"),
    [
        pytest.param(
            "subscription.port.*.node.name",
            [
                ("subscription.port.0.node.name", "match"),
                ("subscription.port.1.node.name", "match"),
                ("subscription.port.2.node.name", "other"),
            ],
            [0, 1],
            id="wildcard-matches-any-list-element",
        ),
        pytest.param(
            # lquery `*{1}` alone would match the non-numeric label `port` at the index position.
            "subscription.port.*.node.name",
            [("subscription.port.port.node.name", "match")],
            [],
            id="wildcard-does-not-match-a-non-numeric-label",
        ),
    ],
)
def test_path_filter_matches_list_elements(
    filter_path: str, indexed: list[tuple[str, str]], expected_matches: list[int]
) -> None:
    entity_ids = [uuid4() for _ in indexed]
    seed_rows(index_row(entity_id, path, value) for entity_id, (path, value) in zip(entity_ids, indexed))

    assert _matching_entity_ids(filter_path, "match") == {entity_ids[i] for i in expected_matches}
