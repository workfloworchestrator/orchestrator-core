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
import secrets
from unittest import mock

import pytest

from orchestrator.core.services.processes import callback_token_matches, ensure_correct_callback_token
from orchestrator.core.workflow import CALLBACK_TOKEN_KEY, AwaitingCallback

TOKEN = "correct-token_123"  # noqa: S105


@pytest.mark.parametrize(
    "token_from_state, token, expected",
    [
        pytest.param(TOKEN, TOKEN, True, id="right_token"),
        pytest.param(TOKEN, "wrong-token_123", False, id="wrong_token"),
        pytest.param(TOKEN, TOKEN[:-1], False, id="prefix_of_token"),
        pytest.param(TOKEN, TOKEN + "x", False, id="token_with_suffix"),
        pytest.param(TOKEN, "", False, id="empty_supplied"),
        pytest.param("", "", True, id="both_empty_strings_equal"),
        pytest.param(TOKEN, None, False, id="supplied_none"),
        pytest.param(None, TOKEN, False, id="stored_none"),
        pytest.param(None, None, False, id="both_none"),
        pytest.param(TOKEN, 12345, False, id="supplied_non_str"),
        pytest.param(12345, 12345, False, id="stored_non_str"),
        pytest.param(TOKEN, "tokén-ünïcode", False, id="supplied_non_ascii"),
        pytest.param("tokén-ünïcode", "tokén-ünïcode", True, id="non_ascii_equal"),
        pytest.param("tokén-ünïcode", TOKEN, False, id="stored_non_ascii"),
    ],
)
def test_callback_token_matches(token_from_state: object, token: object, expected: bool) -> None:
    assert callback_token_matches(token_from_state, token) is expected


def test_callback_token_matches_uses_constant_time_compare() -> None:
    with mock.patch(
        "orchestrator.core.services.processes.secrets.compare_digest", wraps=secrets.compare_digest
    ) as compare_digest:
        assert callback_token_matches(TOKEN, TOKEN) is True

    compare_digest.assert_called_once_with(TOKEN.encode(), TOKEN.encode())


@pytest.mark.parametrize(
    "state, token, valid",
    [
        pytest.param({CALLBACK_TOKEN_KEY: TOKEN}, TOKEN, True, id="right_token"),
        pytest.param({CALLBACK_TOKEN_KEY: TOKEN}, "wrong", False, id="wrong_token"),
        pytest.param({CALLBACK_TOKEN_KEY: TOKEN}, "tokén", False, id="non_ascii_token_does_not_raise_type_error"),
        pytest.param({}, TOKEN, False, id="no_token_in_state"),
        pytest.param({CALLBACK_TOKEN_KEY: None}, TOKEN, False, id="none_token_in_state"),
        pytest.param({}, "None", False, id="no_token_in_state_and_literal_none_string"),
    ],
)
def test_ensure_correct_callback_token(state: dict, token: str, valid: bool) -> None:
    pstat = mock.Mock(state=AwaitingCallback(state))

    if valid:
        ensure_correct_callback_token(pstat, token=token)
    else:
        with pytest.raises(AssertionError, match="Invalid token"):
            ensure_correct_callback_token(pstat, token=token)
