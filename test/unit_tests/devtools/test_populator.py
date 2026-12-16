# Copyright 2019-2026 SURF, GÉANT, ESnet.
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

from http import HTTPStatus
from unittest import mock
from uuid import uuid4

import pytest
import structlog

from orchestrator.core.devtools.populator import Populator

PRODUCT = {"name": "Port", "product_id": str(uuid4()), "workflows": [{"name": "create_port", "target": "CREATE"}]}
PRODUCTS = [PRODUCT]


class _Populator(Populator):
    """A populator for the test product; `Populator` requires a bound logger before it initialises."""

    def __init__(self) -> None:
        self.log = structlog.get_logger(__name__).bind()
        super().__init__("Port")


def _response(body):
    return mock.Mock(status_code=HTTPStatus.OK, json=mock.Mock(return_value=body))


def _populator(*process_responses) -> tuple[_Populator, mock.Mock]:
    """A populator that has started a process; the first request resolves its product, the next ones poll it."""
    session = mock.Mock()
    session.get.side_effect = [_response(PRODUCTS), *(_response(body) for body in process_responses)]
    with mock.patch("orchestrator.core.devtools.populator.requests.Session", return_value=session):
        populator = _Populator()
    populator.process_id = uuid4()  # type: ignore[assignment]
    populator.started = True
    return populator, session.request


@pytest.mark.parametrize("status", ["created", "running", "resumed", "awaiting_branches"])
def test_run_keeps_polling_a_process_that_needs_no_input(status):
    """A status that needs no input ends neither the polling nor costs the retry: no resume is sent for it."""
    subscription_id = uuid4()
    populator, request = _populator(
        {"last_status": status},
        {"last_status": status},
        {"last_status": "completed", "current_state": {"subscription_id": str(subscription_id)}},
    )

    with mock.patch("orchestrator.core.devtools.populator.sleep"):
        assert populator.run() == str(subscription_id)

    request.assert_not_called()
    assert populator.retries == 0
    # One request resolved the product, the other three polled the process
    assert populator.session.get.call_count == 4
