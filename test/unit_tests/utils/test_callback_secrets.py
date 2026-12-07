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
import copy
import json
from uuid import uuid4

import pytest

from orchestrator.core.utils.callback_secrets import REDACTED, collect_callback_tokens, redact_callback_secrets
from orchestrator.core.workflow import CALLBACK_TOKEN_KEY

TOKEN = "s3cr3t-T0ken_value-1234567890abcdefghijklmnop"  # noqa: S105
PROCESS_ID = uuid4()
ROUTE = f"/api/processes/{PROCESS_ID}/callback/{TOKEN}"
REDACTED_ROUTE = f"/api/processes/{PROCESS_ID}/callback/{REDACTED}"


@pytest.mark.parametrize(
    "state, tokens, expected",
    [
        pytest.param(
            {"callback_route": ROUTE, CALLBACK_TOKEN_KEY: TOKEN, "phase": "DRY_RUN"},
            frozenset(),
            {"callback_route": REDACTED_ROUTE, "phase": "DRY_RUN"},
            id="current_state_token_and_route",
        ),
        pytest.param(
            {"custom_route_key": ROUTE, CALLBACK_TOKEN_KEY: TOKEN},
            frozenset(),
            {"custom_route_key": REDACTED_ROUTE},
            id="custom_callback_route_key",
        ),
        pytest.param(
            {"callback_route": ROUTE},
            frozenset(),
            {"callback_route": REDACTED_ROUTE},
            id="route_left_behind_after_cleanup_without_token_key",
        ),
        pytest.param(
            {"outer": {"inner": {CALLBACK_TOKEN_KEY: TOKEN, "keep": 1}, "routes": [ROUTE, {"r": ROUTE}]}},
            frozenset(),
            {"outer": {"inner": {"keep": 1}, "routes": [REDACTED_ROUTE, {"r": REDACTED_ROUTE}]}},
            id="nested_dicts_and_lists",
        ),
        pytest.param(
            {"copied": TOKEN, "message": f"use {TOKEN} now", "keep": "other"},
            frozenset({TOKEN}),
            {"copied": REDACTED, "message": f"use {REDACTED} now", "keep": "other"},
            id="token_copied_to_other_keys",
        ),
        pytest.param(
            {"copied": TOKEN},
            frozenset(),
            {"copied": TOKEN},
            id="copied_token_untouched_when_token_unknown",
        ),
        pytest.param(
            {"url": "https://example.org/callback/abc", "note": "/api/processes/not-a-uuid/callback/abc"},
            frozenset(),
            {"url": "https://example.org/callback/abc", "note": "/api/processes/not-a-uuid/callback/abc"},
            id="unrelated_callback_urls_untouched",
        ),
        pytest.param(
            {"a": 1, "b": None, "c": True, "d": [1, 2.5, None], "e": {}},
            frozenset({TOKEN}),
            {"a": 1, "b": None, "c": True, "d": [1, 2.5, None], "e": {}},
            id="absent_token_non_string_values_unchanged",
        ),
        pytest.param({}, frozenset(), {}, id="empty_state"),
        pytest.param({"x": "abc"}, frozenset({""}), {"x": "abc"}, id="empty_token_is_ignored"),
    ],
)
def test_redact_callback_secrets(state: dict, tokens: frozenset[str], expected: dict) -> None:
    assert redact_callback_secrets(state, tokens) == expected


@pytest.mark.parametrize(
    "state, tokens",
    [
        pytest.param({"callback_route": ROUTE, CALLBACK_TOKEN_KEY: TOKEN}, frozenset(), id="flat"),
        pytest.param(
            {"a": [{"b": {CALLBACK_TOKEN_KEY: TOKEN, "r": ROUTE}}], "c": TOKEN}, frozenset({TOKEN}), id="nested"
        ),
    ],
)
def test_redact_callback_secrets_does_not_mutate_input(state: dict, tokens: frozenset[str]) -> None:
    original = copy.deepcopy(state)

    redacted = redact_callback_secrets(state, tokens)

    assert state == original
    assert TOKEN not in json.dumps(redacted)


@pytest.mark.parametrize(
    "states, expected",
    [
        pytest.param([{CALLBACK_TOKEN_KEY: TOKEN}], frozenset({TOKEN}), id="single"),
        pytest.param(
            [{CALLBACK_TOKEN_KEY: "a"}, {CALLBACK_TOKEN_KEY: "b"}, {CALLBACK_TOKEN_KEY: "a"}],
            frozenset({"a", "b"}),
            id="several_distinct_deduplicated",
        ),
        pytest.param([{"other": 1}, {}], frozenset(), id="no_token"),
        pytest.param([None, "text", 5, [CALLBACK_TOKEN_KEY]], frozenset(), id="non_dict_states_ignored"),
        pytest.param(
            [{CALLBACK_TOKEN_KEY: ""}, {CALLBACK_TOKEN_KEY: None}, {CALLBACK_TOKEN_KEY: 5}],
            frozenset(),
            id="non_str_or_empty",
        ),
        pytest.param([], frozenset(), id="no_states"),
    ],
)
def test_collect_callback_tokens(states: list, expected: frozenset[str]) -> None:
    assert collect_callback_tokens(states) == expected
