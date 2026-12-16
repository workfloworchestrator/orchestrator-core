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

"""The agent form tools apply the workflow's start authorization: its ``authorize_callback``, for the signed-in user."""

from collections.abc import Iterator
from http import HTTPStatus
from typing import Any
from unittest import mock

import pytest

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.forms import FormPage
from orchestrator.core.security import authenticate
from orchestrator.core.targets import Target
from orchestrator.core.testing import WorkflowInstanceForTests
from orchestrator.core.utils.auth import AuthContext
from orchestrator.core.workflow import done, init, workflow
from pydantic_forms.validators import read_only_field

ALLOWED = "agent_form_allowed"
DENIED = "agent_form_denied"
ONLY_ALICE = "agent_form_only_alice"
UNKNOWN = "agent_form_unknown"

PAGE_INPUTS = [{"name": "x"}]
FORM_PAGES: list[str] = []  # the pages the form generator was asked for


def _form(state: dict) -> Any:
    FORM_PAGES.append("page1")

    class Page1(FormPage):
        name: str

    page1 = yield Page1
    FORM_PAGES.append("page2")

    class Page2(FormPage):
        secret: read_only_field(f"internal data for {page1.name}")  # type: ignore[valid-type]

    page2 = yield Page2
    return page1.model_dump() | page2.model_dump()


async def _allow(_: AuthContext) -> bool:
    return True


async def _deny(_: AuthContext) -> bool:
    return False


async def _only_alice(context: AuthContext) -> bool:
    return context.user is not None and context.user.name == "alice"  # type: ignore[attr-defined]


ALICE = OIDCUserModel({"name": "alice"})
BOB = OIDCUserModel({"name": "bob"})


@pytest.fixture(autouse=True)
def form_workflows() -> Iterator[None]:
    """Register the workflows, all with the same two page form, and forget the pages asked for."""
    FORM_PAGES.clear()

    def register(**callbacks: Any) -> Any:
        @workflow(target=Target.CREATE, initial_input_form=_form, **callbacks)
        def form_workflow():
            return init >> done

        return form_workflow

    with (
        WorkflowInstanceForTests(register(authorize_callback=_allow), ALLOWED),
        WorkflowInstanceForTests(register(authorize_callback=_deny), DENIED),
        WorkflowInstanceForTests(register(authorize_callback=_only_alice), ONLY_ALICE),
    ):
        yield


FORM_TOOLS = pytest.mark.parametrize(
    "tool,body",
    [
        pytest.param("get_workflow_form", {"page_inputs": []}, id="form-first-page"),
        pytest.param("get_workflow_form", {"page_inputs": PAGE_INPUTS}, id="form-second-page"),
        pytest.param("get_workflow_form_options", {"page_inputs": PAGE_INPUTS, "field": "secret"}, id="options"),
    ],
)


def _call(test_client: Any, tool: str, workflow_key: str, body: dict) -> Any:
    return test_client.post(f"/api/agent/{tool}", json={"workflow_key": workflow_key, **body})


@FORM_TOOLS
@pytest.mark.parametrize(
    "workflow_key,status,said",
    [
        pytest.param(DENIED, HTTPStatus.FORBIDDEN, "not authorized", id="authorize-callback-denies"),
        pytest.param(UNKNOWN, HTTPStatus.NOT_FOUND, "does not exist", id="unknown-workflow"),
    ],
)
def test_form_tools_refuse_a_workflow_that_cannot_be_started(
    test_client: Any, tool: str, body: dict, workflow_key: str, status: HTTPStatus, said: str
) -> None:
    response = _call(test_client, tool, workflow_key, body)

    assert response.status_code == status, response.text
    assert said in response.json()["detail"]
    assert FORM_PAGES == []  # the form generator was never run


def test_get_workflow_form_serves_a_workflow_that_can_be_started(test_client: Any) -> None:
    first = _call(test_client, "get_workflow_form", ALLOWED, {"page_inputs": []})
    second = _call(test_client, "get_workflow_form", ALLOWED, {"page_inputs": PAGE_INPUTS})

    assert first.status_code == second.status_code == HTTPStatus.OK
    assert first.json()["status"] == second.json()["status"] == "next"
    assert "secret" in second.json()["schema"]["properties"]


def test_get_workflow_form_options_serves_a_workflow_that_can_be_started(test_client: Any) -> None:
    response = _call(test_client, "get_workflow_form_options", ALLOWED, {"page_inputs": PAGE_INPUTS, "field": "secret"})

    # The form was walked: the field has no options source, which is the form's answer, not the start check's.
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "no options source" in response.json()["detail"]
    assert FORM_PAGES != []


@pytest.mark.parametrize(
    "workflow_key,status",
    [
        pytest.param(DENIED, HTTPStatus.FORBIDDEN, id="authorize-callback-denies"),
        pytest.param(UNKNOWN, HTTPStatus.NOT_FOUND, id="unknown-workflow"),
    ],
)
def test_form_tools_answer_as_starting_the_process_does(
    test_client: Any, workflow_key: str, status: HTTPStatus
) -> None:
    started = test_client.post(f"/api/processes/{workflow_key}", json=[{"name": "x"}, {}])
    form = _call(test_client, "get_workflow_form", workflow_key, {"page_inputs": []})

    assert started.status_code == form.status_code == status


@FORM_TOOLS
@pytest.mark.parametrize(
    "user,status",
    [
        pytest.param(ALICE, None, id="allowed-user"),
        pytest.param(BOB, HTTPStatus.FORBIDDEN, id="other-user"),
        pytest.param(None, HTTPStatus.FORBIDDEN, id="no-user"),
    ],
)
def test_form_tools_pass_the_signed_in_user_to_the_authorize_callback(
    test_client: Any, fastapi_app: Any, tool: str, body: dict, user: OIDCUserModel | None, status: HTTPStatus | None
) -> None:
    with mock.patch.dict(fastapi_app.dependency_overrides, {authenticate: lambda: user}):
        response = _call(test_client, tool, ONLY_ALICE, body)

    if status is None:
        assert response.status_code != HTTPStatus.FORBIDDEN, response.text
        assert FORM_PAGES != []  # the form generator ran: the callback let alice through
    else:
        assert response.status_code == status, response.text
        assert FORM_PAGES == []
