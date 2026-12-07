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

"""Every entry point that starts a process must evaluate the workflow's ``authorize_callback`` (GHSA-62cr-cmh4-hpvr)."""

import json
from collections.abc import Callable, Iterator
from http import HTTPStatus
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import func, select

from orchestrator.core.db import ProcessTable, WorkflowTable, db
from orchestrator.core.targets import Target
from orchestrator.core.utils.auth import AuthContext
from orchestrator.core.workflow import done, init, workflow
from test.integration_tests.config import GRAPHQL_ENDPOINT, GRAPHQL_HEADERS
from test.integration_tests.graphql.mutations.helpers import mutation_authorization
from test.integration_tests.workflows import WorkflowInstanceForTests

ALLOWED_WORKFLOW = "authorize_start_allowed"
DENIED_WORKFLOW = "authorize_start_denied"
UNKNOWN_WORKFLOW = "authorize_start_unknown"

START_PROCESS_MUTATION = """
mutation StartProcessMutation ($name: String!, $payload: Payload!) {
    startProcess(name: $name, payload: $payload) {
        ... on ProcessCreated {
            id
        }
        ... on MutationError {
            message
            details
        }
    }
}
"""


async def _allow(_: AuthContext) -> bool:
    return True


async def _deny(_: AuthContext) -> bool:
    return False


@pytest.fixture
def authorize_start_workflows() -> Iterator[None]:
    """Register one workflow that allows and one that denies every start."""

    @workflow(target=Target.SYSTEM, authorize_callback=_allow)
    def allowed_workflow():
        return init >> done

    @workflow(target=Target.SYSTEM, authorize_callback=_deny)
    def denied_workflow():
        return init >> done

    with (
        WorkflowInstanceForTests(allowed_workflow, ALLOWED_WORKFLOW),
        WorkflowInstanceForTests(denied_workflow, DENIED_WORKFLOW),
    ):
        yield


def _start_via_rest(test_client: Any, name: str) -> tuple[bool, UUID | None, HTTPStatus, str | None]:
    """Start a workflow through ``POST /api/processes/{workflow_key}``.

    Returns:
        Tuple of (process created, process id, REST status code, error text).
    """
    response = test_client.post(f"/api/processes/{name}", json=[{}])
    body = response.json()
    created = response.status_code == HTTPStatus.CREATED
    return created, UUID(body["id"]) if created else None, HTTPStatus(response.status_code), body.get("detail")


def _start_via_graphql(test_client_graphql: Any, name: str) -> tuple[bool, UUID | None, HTTPStatus, str | None]:
    """Start a workflow through the GraphQL ``startProcess`` mutation.

    Returns:
        Tuple of (process created, process id, REST-equivalent status code, error text).
    """
    content = json.dumps(
        {
            "operationName": "StartProcessMutation",
            "query": START_PROCESS_MUTATION,
            "variables": {"name": name, "payload": {"payload": [{}]}},
        }
    ).encode("utf-8")
    with mutation_authorization():
        response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=content, headers=GRAPHQL_HEADERS)
    assert response.status_code == HTTPStatus.OK, response.text
    result = response.json()["data"]["startProcess"]
    created = "id" in result
    # GraphQL answers 200 for mutation errors; map to the status code REST uses for the same outcome.
    status = {
        None: HTTPStatus.CREATED,
        "Not authorized to start process": HTTPStatus.FORBIDDEN,
        "Could not create process": HTTPStatus.NOT_FOUND,
    }[result.get("message")]
    return created, UUID(result["id"]) if created else None, status, result.get("details")


@pytest.fixture(params=["rest", "graphql"])
def start_workflow(request: pytest.FixtureRequest) -> Callable[[str], tuple[bool, UUID | None, HTTPStatus, str | None]]:
    """Start a workflow via the entry point under test; both entry points must behave the same."""
    match request.param:
        case "rest":
            test_client = request.getfixturevalue("test_client")
            return lambda name: _start_via_rest(test_client, name)
        case _:
            test_client_graphql = request.getfixturevalue("test_client_graphql")
            return lambda name: _start_via_graphql(test_client_graphql, name)


def _process_count(workflow_name: str) -> int | None:
    return db.session.scalar(
        select(func.count())
        .select_from(ProcessTable)
        .join(WorkflowTable, ProcessTable.workflow_id == WorkflowTable.workflow_id)
        .where(WorkflowTable.name == workflow_name)
    )


@pytest.mark.parametrize(
    "workflow_name, expected_created, expected_status, expected_error",
    [
        pytest.param(ALLOWED_WORKFLOW, True, HTTPStatus.CREATED, None, id="allowed"),
        pytest.param(
            DENIED_WORKFLOW,
            False,
            HTTPStatus.FORBIDDEN,
            f"User is not authorized to start '{DENIED_WORKFLOW}' workflow",
            id="denied",
        ),
        pytest.param(UNKNOWN_WORKFLOW, False, HTTPStatus.NOT_FOUND, "Workflow does not exist", id="unknown-workflow"),
    ],
)
def test_start_workflow_authorization(
    authorize_start_workflows,
    start_workflow,
    workflow_name,
    expected_created,
    expected_status,
    expected_error,
):
    created, process_id, status, error = start_workflow(workflow_name)

    assert created is expected_created
    assert (process_id is not None) is expected_created
    assert status == expected_status
    assert error == expected_error


@pytest.mark.parametrize(
    "workflow_name, expected_process_count",
    [
        pytest.param(ALLOWED_WORKFLOW, 1, id="allowed-creates-process"),
        pytest.param(DENIED_WORKFLOW, 0, id="denied-creates-no-process"),
    ],
)
def test_start_workflow_authorization_process_persistence(
    authorize_start_workflows, start_workflow, workflow_name, expected_process_count
):
    start_workflow(workflow_name)

    assert _process_count(workflow_name) == expected_process_count
