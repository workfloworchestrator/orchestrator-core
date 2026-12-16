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

"""Tests for the deprecated lowercase workflow targets in SubscriptionWorkflowListsSchema."""

import pytest

from orchestrator.core.schemas.workflow import (
    DEPRECATED_TARGET_FIELDS,
    SubscriptionWorkflowListsSchema,
)
from orchestrator.core.targets import Target

TARGETS = list(Target)


@pytest.mark.parametrize("target", TARGETS, ids=lambda target: target.value)
def test_uppercase_target_is_canonical_and_lowercase_is_deprecated(target):
    """The uppercase target is the canonical key; its lowercase alias is marked deprecated in OpenAPI."""
    properties = SubscriptionWorkflowListsSchema.model_json_schema()["properties"]

    assert "deprecated" not in properties[target.value]
    assert properties[target.value.lower()]["deprecated"] is True


def test_schema_has_a_lowercase_alias_for_every_target():
    """Every target has a canonical uppercase field and exactly one deprecated lowercase sibling.

    TODO: Remove this test in 6.0 release as we remove lowercase targets.
    """
    fields = set(SubscriptionWorkflowListsSchema.model_fields)

    assert {target.value for target in TARGETS} <= fields
    assert DEPRECATED_TARGET_FIELDS <= fields
    assert {name.removesuffix("_") for name in DEPRECATED_TARGET_FIELDS} == {target.lower() for target in TARGETS}
