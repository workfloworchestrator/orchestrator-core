# Copyright 2022-2026 SURF, ESnet, GÉANT.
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
import json
from datetime import datetime, timedelta
from http import HTTPStatus
from unittest.mock import patch

import pytest
from sqlalchemy import select, update

from orchestrator.core import app_settings
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.utils.callback_secrets import REDACTED
from orchestrator.core.utils.datetime import nowtz
from orchestrator.core.workflow import CALLBACK_TOKEN_KEY, BranchKind, ProcessStatus
from test.integration_tests.config import GRAPHQL_ENDPOINT
from test.integration_tests.fixtures.workflows import add_soft_deleted_workflows  # noqa: F401


@pytest.fixture(autouse=True)
def _add_soft_deleted_workflows(add_soft_deleted_workflows):  # noqa: F811
    add_soft_deleted_workflows(10)


process_fields = [
    "processId",
    "isTask",
    "lastStep",
    "lastStatus",
    "assignee",
    "failedReason",
    "traceback",
    "workflowId",
    "workflowName",
    "createdBy",
    "startedAt",
    "lastModifiedAt",
    "product",
]


def get_processes_query(
    first: int = 10,
    after: int = 0,
    filter_by: list[dict[str, str]] | None = None,
    sort_by: list[dict[str, str]] | None = None,
    query_string: str | None = None,
) -> bytes:
    query = """
query ProcessQuery($first: Int!, $after: Int!, $sortBy: [GraphqlSort!], $filterBy: [GraphqlFilter!], $query: String) {
  processes(first: $first, after: $after, sortBy: $sortBy, filterBy: $filterBy, query: $query) {
    page {
      processId
      isTask
      lastStep
      lastStatus
      assignee
      failedReason
      traceback
      workflowId
      workflowName
      createdBy
      startedAt
      lastModifiedAt
      form
      product {
        productId
        name
        description
        productType
        status
        tag
        createdAt
        endDate
      }
    }
    pageInfo {
      startCursor
      totalItems
      hasPreviousPage
      endCursor
      hasNextPage
    }
  }
}
    """
    return json.dumps(
        {
            "operationName": "ProcessQuery",
            "query": query,
            "variables": {
                "first": first,
                "after": after,
                "sortBy": sort_by if sort_by else [],
                "filterBy": filter_by if filter_by else [],
                "query": query_string,
            },
        }
    ).encode("utf-8")


def get_processes_query_with_subscriptions(
    first: int = 10,
    after: int = 0,
    filter_by: list[str] | None = None,
    sort_by: list[dict[str, str]] | None = None,
    query_string: str | None = None,
) -> bytes:
    query = """
query ProcessQuery($first: Int!, $after: Int!, $sortBy: [GraphqlSort!], $filterBy: [GraphqlFilter!], $query: String) {
  processes(first: $first, after: $after, sortBy: $sortBy, filterBy: $filterBy, query: $query) {
    page {
      processId
      isTask
      lastStep
      lastStatus
      assignee
      failedReason
      traceback
      workflowId
      workflowName
      createdBy
      startedAt
      lastModifiedAt
      product {
        productId
        name
        description
        productType
        status
        tag
        createdAt
        endDate
      }
      subscriptions {
        page {
          description
          subscriptionId
          status
          insync
          note
          startDate
          endDate
        }
      }
    }
    pageInfo {
      startCursor
      totalItems
      hasPreviousPage
      endCursor
      hasNextPage
    }
  }
}
    """
    return json.dumps(
        {
            "operationName": "ProcessQuery",
            "query": query,
            "variables": {
                "first": first,
                "after": after,
                "sortBy": sort_by if sort_by else [],
                "filterBy": filter_by if filter_by else [],
                "query": query_string,
            },
        }
    ).encode("utf-8")


def get_processes_state_updates_and_delta(
    first: int = 10,
    after: int = 0,
    filter_by: list[dict[str, str]] | None = None,
    sort_by: list[dict[str, str]] | None = None,
    query_string: str | None = None,
    step_fields: str = "stateDelta status",
) -> bytes:
    query = f"""
query ProcessQuery($first: Int!, $after: Int!, $sortBy: [GraphqlSort!], $filterBy: [GraphqlFilter!], $query: String) {{
  processes(first: $first, after: $after, sortBy: $sortBy, filterBy: $filterBy, query: $query) {{
    page {{
      steps {{
        {step_fields}
      }}
    }}
    pageInfo {{
      startCursor
      totalItems
      hasPreviousPage
      endCursor
      hasNextPage
    }}
  }}
}}
    """
    return json.dumps(
        {
            "operationName": "ProcessQuery",
            "query": query,
            "variables": {
                "first": first,
                "after": after,
                "sortBy": sort_by if sort_by else [],
                "filterBy": filter_by if filter_by else [],
                "query": query_string,
            },
        }
    ).encode("utf-8")


def test_processes_has_next_page(
    test_client_graphql,
    mocked_processes,
    mocked_processes_resumeall,
    generic_subscription_2,
    generic_subscription_1,
):
    data = get_processes_query()
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})
    assert HTTPStatus.OK == response.status_code
    result = response.json()
    processes_data = result["data"]["processes"]
    processes = processes_data["page"]
    pageinfo = processes_data["pageInfo"]

    assert len(processes) == 10

    assert pageinfo == {
        "hasPreviousPage": False,
        "hasNextPage": True,
        "startCursor": 0,
        "endCursor": 9,
        "totalItems": 19,
    }

    for process in processes:
        for field in process_fields:
            assert field in process


def test_process_has_previous_page(
    test_client_graphql,
    mocked_processes,
    mocked_processes_resumeall,
    generic_subscription_2,
    generic_subscription_1,
):
    data = get_processes_query(after=1)
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    processes_data = result["data"]["processes"]
    processes = processes_data["page"]
    pageinfo = processes_data["pageInfo"]

    assert len(processes) == 10

    assert pageinfo == {
        "hasPreviousPage": True,
        "hasNextPage": True,
        "startCursor": 1,
        "endCursor": 10,
        "totalItems": 19,
    }


def test_processes_sorting_asc(
    test_client_graphql,
    mocked_processes,
    mocked_processes_resumeall,
    generic_subscription_2,
    generic_subscription_1,
):
    # when

    data = get_processes_query(sort_by=[{"field": "startedAt", "order": "ASC"}])
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    processes_data = result["data"]["processes"]
    processes = processes_data["page"]
    pageinfo = processes_data["pageInfo"]

    assert pageinfo == {
        "hasPreviousPage": False,
        "hasNextPage": True,
        "startCursor": 0,
        "endCursor": 9,
        "totalItems": 19,
    }

    assert processes[0]["startedAt"] == "2020-01-14T09:30:00+00:00"
    assert processes[1]["startedAt"] == "2020-01-15T09:30:00+00:00"
    assert processes[2]["startedAt"] == "2020-01-15T09:30:00+00:00"


def test_processes_sorting_desc(
    test_client_graphql,
    mocked_processes,
    mocked_processes_resumeall,
    generic_subscription_2,
    generic_subscription_1,
):
    # when

    data = get_processes_query(sort_by=[{"field": "startedAt", "order": "DESC"}])
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    processes_data = result["data"]["processes"]
    processes = processes_data["page"]
    pageinfo = processes_data["pageInfo"]

    assert pageinfo == {
        "hasPreviousPage": False,
        "hasNextPage": True,
        "startCursor": 0,
        "endCursor": 9,
        "totalItems": 19,
    }

    assert processes[0]["startedAt"] == "2020-02-19T09:30:00+00:00"
    assert processes[1]["startedAt"] == "2020-02-19T09:30:00+00:00"
    assert processes[2]["startedAt"] == "2020-02-18T09:30:00+00:00"
    assert processes[3]["startedAt"] == "2020-02-17T09:30:00+00:00"
    assert processes[4]["startedAt"] == "2020-02-16T09:30:00+00:00"


@pytest.mark.parametrize(
    "query_args",
    [
        {"filter_by": [{"field": "lastStatus", "value": "completed"}]},
        {"query_string": "lastStatus:completed"},
        {"query_string": "last_status:completed"},
    ],
)
def test_processes_has_filtering(
    test_client_graphql,
    mocked_processes,
    mocked_processes_resumeall,
    generic_subscription_2,
    generic_subscription_1,
    query_args,
):
    # when

    data = get_processes_query(**query_args)
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})
    # then

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    processes_data = result["data"]["processes"]
    processes = processes_data["page"]
    pageinfo = processes_data["pageInfo"]

    # then

    assert HTTPStatus.OK == response.status_code

    assert pageinfo == {
        "hasPreviousPage": False,
        "hasNextPage": False,
        "startCursor": 0,
        "endCursor": 3,
        "totalItems": 4,
    }

    for process in processes:
        assert process["lastStatus"] == "COMPLETED"


def test_processes_last_status_awaiting_branches(test_client_graphql, mocked_processes, mocked_processes_resumeall):
    """A process in AWAITING_BRANCHES is returned with that status and found by a filter on it."""
    process_id = mocked_processes[0]
    db.session.execute(
        update(ProcessTable)
        .where(ProcessTable.process_id == process_id)
        .values(last_status=ProcessStatus.AWAITING_BRANCHES)
    )
    db.session.commit()

    data = get_processes_query(filter_by=[{"field": "lastStatus", "value": "awaiting_branches"}])

    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    assert "errors" not in result
    processes = result["data"]["processes"]["page"]
    assert [process["processId"] for process in processes] == [str(process_id)]
    assert processes[0]["lastStatus"] == "AWAITING_BRANCHES"


def test_processes_filtering_with_invalid_filter(
    test_client_graphql,
    mocked_processes,
    mocked_processes_resumeall,
    generic_subscription_2,
    generic_subscription_1,
):
    # when

    data = get_processes_query(
        filter_by=[{"field": "lastStatus", "value": "completed"}, {"field": "test", "value": "invalid"}]
    )
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    processes_data = result["data"]["processes"]
    errors = result["errors"]
    processes = processes_data["page"]
    pageinfo = processes_data["pageInfo"]

    assert errors == [
        {
            "message": (
                "Invalid filter arguments (invalid_filters=['test'] "
                "valid_filter_keys=['assignee', 'createdBy', "
                "'customer', 'failedReason', 'isTask', 'lastModifiedAt', 'lastStatus', "
                "'lastStep', 'note', 'processId', 'product', 'productDescription', 'startedAt', "
                "'subscriptionId', 'tag', 'target', 'traceback', 'workflowId', "
                "'workflowName'])"
            ),
            "path": ["processes"],
            "extensions": {"error_type": "bad_request"},
        }
    ]
    assert pageinfo == {
        "hasPreviousPage": False,
        "hasNextPage": False,
        "startCursor": 0,
        "endCursor": 3,
        "totalItems": 4,
    }

    for process in processes:
        assert process["lastStatus"] == "COMPLETED"


@pytest.mark.parametrize(
    "query_args,num_results",
    [
        ({"query_string": "isTask:no", "first": 20}, 0),
        ({"filter_by": [{"field": "isTask", "value": "false"}], "first": 20}, 6),
        ({"query_string": 'isTask:"true"', "first": 20}, 13),
        ({"query_string": "isTask:(true|false)", "first": 20}, 19),
        ({"query_string": "nonsense"}, 0),
        ({"filter_by": [{"field": "assignee", "value": ""}]}, 0),
        ({"query_string": None, "first": 100}, 19),
        ({"query_string": "one"}, 8),
        ({"query_string": "two"}, 7),
        ({"query_string": "product:(1 | 3)"}, 8),
        ({"query_string": "tag:gen1"}, 8),
        ({"query_string": "tag:gEN2"}, 7),
        ({"query_string": "-tag:gen*"}, 4),
    ],
)
def test_processes_various_filterings(
    test_client_graphql,
    mocked_processes,
    mocked_processes_resumeall,
    generic_subscription_2,
    generic_subscription_1,
    query_args,
    num_results,
):
    # when
    with patch.object(app_settings, "FILTER_BY_MODE", "partial"):
        data = get_processes_query(**query_args)
        response = test_client_graphql.post(
            GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"}
        )

    # then

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    processes_data = result["data"]["processes"]
    processes = processes_data["page"]
    assert len(processes) == num_results


@pytest.mark.parametrize(
    "query_args",
    [
        lambda pid: {"filter_by": [{"field": "processId", "value": pid}]},
        lambda pid: {"query_string": f"processId:{pid}"},
        lambda pid: {"query_string": f"process_id:{pid}"},
    ],
)
def test_single_process(
    test_client_graphql,
    mocked_processes,
    mocked_processes_resumeall,
    generic_subscription_2,
    generic_subscription_1,
    query_args,
):
    process_pid = str(mocked_processes[0])
    # when

    data = get_processes_query(**query_args(process_pid))
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    processes_data = result["data"]["processes"]
    processes = processes_data["page"]
    pageinfo = processes_data["pageInfo"]

    assert len(processes) == 1
    assert pageinfo == {
        "hasPreviousPage": False,
        "hasNextPage": False,
        "startCursor": 0,
        "endCursor": 0,
        "totalItems": 1,
    }
    assert processes[0]["processId"] == process_pid


def test_single_process_with_form(
    test_client_graphql,
    mocked_processes,
    generic_subscription_2,
    generic_subscription_1,
):
    process_pid = str(mocked_processes[1])
    # when

    data = get_processes_query(filter_by=[{"field": "process_id", "value": process_pid}])
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    processes_data = result["data"]["processes"]
    processes = processes_data["page"]
    pageinfo = processes_data["pageInfo"]
    assert len(processes) == 1
    assert pageinfo == {
        "hasPreviousPage": False,
        "hasNextPage": False,
        "startCursor": 0,
        "endCursor": 0,
        "totalItems": 1,
    }
    assert processes[0]["processId"] == process_pid
    assert processes[0]["form"] == {
        "title": "unknown",
        "type": "object",
        "properties": {"generic_select": {"$ref": "#/$defs/TestChoice"}},
        "additionalProperties": False,
        "required": ["generic_select"],
        "$defs": {"TestChoice": {"enum": ["A", "B", "C"], "title": "TestChoice", "type": "string"}},
    }


@pytest.mark.parametrize(
    "query_args",
    [
        lambda pid: {"filter_by": [{"field": "processId", "value": pid}]},
        lambda pid: {"query_string": f"processId:{pid}"},
        lambda pid: {"query_string": f"process_id:{pid}"},
    ],
)
def test_single_process_with_subscriptions(
    test_client_graphql,
    mocked_processes,
    mocked_processes_resumeall,
    generic_subscription_2,
    generic_subscription_1,
    query_args,
):
    process_pid = str(mocked_processes[0])
    # when

    data = get_processes_query_with_subscriptions(**query_args(process_pid))
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then
    assert HTTPStatus.OK == response.status_code
    result = response.json()
    processes_data = result["data"]["processes"]
    processes = processes_data["page"]
    pageinfo = processes_data["pageInfo"]

    assert len(processes) == 1
    assert pageinfo == {
        "hasPreviousPage": False,
        "hasNextPage": False,
        "startCursor": 0,
        "endCursor": 0,
        "totalItems": 1,
    }
    assert processes[0]["processId"] == process_pid
    assert processes[0]["subscriptions"]["page"][0]["subscriptionId"] == generic_subscription_1


def test_processes_sorting_product_tag_asc(
    test_client_graphql,
    mocked_processes,
    mocked_processes_resumeall,
    generic_subscription_2,
    generic_subscription_1,
):
    # when

    data = get_processes_query(sort_by=[{"field": "productTag", "order": "ASC"}])
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    processes_data = result["data"]["processes"]
    processes = processes_data["page"]
    pageinfo = processes_data["pageInfo"]

    assert pageinfo == {
        "hasPreviousPage": False,
        "hasNextPage": True,
        "startCursor": 0,
        "endCursor": 9,
        "totalItems": 15,
    }

    assert [process["product"]["tag"] for process in processes] == [
        "GEN1",
        "GEN1",
        "GEN1",
        "GEN1",
        "GEN1",
        "GEN1",
        "GEN1",
        "GEN1",
        "GEN2",
        "GEN2",
    ]


@pytest.mark.parametrize(
    "query_args",
    [
        lambda pid: {"filter_by": [{"field": "processId", "value": pid}]},
        lambda pid: {"query_string": f"processId:{pid}"},
        lambda pid: {"query_string": f"process_id:{pid}"},
    ],
)
def test_processes_state_updates_and_delta(
    test_client_graphql,
    mocked_processes,
    mocked_processes_resumeall,
    generic_subscription_2,
    generic_subscription_1,
    query_args,
):
    # when

    process_pid = str(mocked_processes[0])
    data = get_processes_state_updates_and_delta(**query_args(process_pid))
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    assert "errors" not in result
    processes_data = result["data"]["processes"]
    processes = processes_data["page"]

    assert [process["steps"] for process in processes] == [
        [
            {"stateDelta": {}, "status": "success"},
            {
                "stateDelta": {"subscription_id": generic_subscription_1},
                "status": "success",
            },
            {"stateDelta": {}, "status": "success"},
            {"stateDelta": {}, "status": "suspend"},
            {"stateDelta": None, "status": "pending"},
            {"stateDelta": None, "status": "pending"},
        ]
    ]


def test_processes_step_importance(test_client_graphql, mocked_processes, mocked_processes_resumeall):
    # when

    process_pid = str(mocked_processes[0])
    data = get_processes_state_updates_and_delta(
        filter_by=[{"field": "processId", "value": process_pid}], step_fields="status importance"
    )
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then

    assert HTTPStatus.OK == response.status_code
    result = response.json()
    assert "errors" not in result
    steps = result["data"]["processes"]["page"][0]["steps"]

    # Steps without an explicit importance, executed and pending, default to "default"
    assert steps
    assert {step["importance"] for step in steps} == {"default"}


def _add_fork_with_branch(process_id, fork_state: dict, branch_state: dict) -> None:
    fork = ProcessStepTable(
        process_id=process_id,
        name="Fork",
        status="success",
        state=fork_state,
        branch_count=1,
        branch_kind=BranchKind.PARALLEL,
        branches_completed=1,
    )
    branch = ProcessStepTable(process_id=process_id, name="Branch", status="success", state=branch_state)
    db.session.add_all([fork, branch])
    db.session.flush()
    db.session.add(
        ProcessStepRelationTable(parent_step_id=fork.step_id, child_step_id=branch.step_id, order_id=0, branch_index=0)
    )
    db.session.commit()


@pytest.mark.parametrize(
    "step_fields,expected_child_steps",
    [
        pytest.param("name status", None, id="child-steps-not-selected"),
        pytest.param(
            "name status childSteps { name status }", [{"name": "Branch", "status": "success"}], id="selected"
        ),
    ],
)
def test_processes_steps_of_parallel_fork(
    test_client_graphql, mocked_processes, mocked_processes_resumeall, step_fields, expected_child_steps
):
    """Fork steps only get their branch steps when the query selects `childSteps`, and the query works either way."""
    # given
    process_id = mocked_processes[0]
    _add_fork_with_branch(process_id, fork_state={}, branch_state={})

    data = get_processes_state_updates_and_delta(
        filter_by=[{"field": "processId", "value": str(process_id)}], step_fields=step_fields
    )

    # when
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then
    assert HTTPStatus.OK == response.status_code
    result = response.json()
    assert "errors" not in result
    steps = result["data"]["processes"]["page"][0]["steps"]
    fork_step = next(step for step in steps if step["name"] == "Fork")
    assert fork_step.get("childSteps") == expected_child_steps


@pytest.mark.parametrize(
    "step_fields",
    [
        pytest.param("name completed", id="child-steps-not-selected"),
        pytest.param("name completed childSteps { name }", id="child-steps-selected"),
    ],
)
def test_processes_fork_step_completes_with_its_latest_branch_step(
    test_client_graphql, mocked_processes, mocked_processes_resumeall, step_fields
):
    """The completion time of a fork step covers its branch steps, whether or not the query selects `childSteps`."""
    # given
    process_id = mocked_processes[0]
    _add_fork_with_branch(process_id, fork_state={}, branch_state={})
    branch = db.session.scalars(select(ProcessStepTable).where(ProcessStepTable.name == "Branch")).one()
    branch.completed_at = nowtz() + timedelta(days=1)
    db.session.commit()
    data = get_processes_state_updates_and_delta(
        filter_by=[{"field": "processId", "value": str(process_id)}], step_fields=step_fields
    )

    # when
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then
    assert HTTPStatus.OK == response.status_code
    result = response.json()
    assert "errors" not in result
    steps = result["data"]["processes"]["page"][0]["steps"]
    fork_step = next(step for step in steps if step["name"] == "Fork")
    assert datetime.fromisoformat(fork_step["completed"]) == branch.completed_at


def test_processes_callback_secrets_are_redacted_from_child_steps(
    test_client_graphql, mocked_processes, mocked_processes_resumeall
):
    """A callback token of a branch step that was copied to another key is redacted from the state and the delta."""
    # given
    process_id = mocked_processes[0]
    token = "s3cr3t-T0ken_value-1234567890abcdefghijklmnop"  # noqa: S105
    vendor_url = f"https://vendor.example/hook?token={token}"
    _add_fork_with_branch(process_id, fork_state={}, branch_state={CALLBACK_TOKEN_KEY: token, "vendor_url": vendor_url})

    data = get_processes_state_updates_and_delta(
        filter_by=[{"field": "processId", "value": str(process_id)}],
        step_fields="name childSteps { name state stateDelta }",
    )

    # when
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then
    assert HTTPStatus.OK == response.status_code
    result = response.json()
    assert "errors" not in result
    steps = result["data"]["processes"]["page"][0]["steps"]
    fork_step = next(step for step in steps if step["name"] == "Fork")
    redacted_state = {"vendor_url": f"https://vendor.example/hook?token={REDACTED}"}
    assert fork_step["childSteps"] == [{"name": "Branch", "state": redacted_state, "stateDelta": redacted_state}]
    assert token not in response.text


@pytest.mark.parametrize(
    "branch_kind,expected_branch_kind",
    [
        pytest.param(BranchKind.PARALLEL, "parallel", id="parallel"),
        pytest.param(BranchKind.MAP_PARALLEL, "map_parallel", id="map-parallel"),
    ],
)
def test_processes_branch_kind_is_a_graphql_enum(
    test_client_graphql, mocked_processes, mocked_processes_resumeall, branch_kind, expected_branch_kind
):
    """`branchKind` is a GraphQL enum whose values keep the stored strings, so the wire format does not change."""
    # given
    process_id = mocked_processes[0]
    db.session.add(
        ProcessStepTable(
            process_id=process_id,
            name="Fork",
            status="success",
            state={},
            branch_count=2,
            branch_kind=branch_kind,
            branches_completed=2,
        )
    )
    db.session.commit()

    data = get_processes_state_updates_and_delta(
        filter_by=[{"field": "processId", "value": str(process_id)}], step_fields="name branchKind"
    )

    # when
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    # then
    assert HTTPStatus.OK == response.status_code
    result = response.json()
    assert "errors" not in result
    steps = result["data"]["processes"]["page"][0]["steps"]
    fork_step = next(step for step in steps if step["name"] == "Fork")
    assert fork_step["branchKind"] == expected_branch_kind
    # Ordinary steps serialize as null
    ordinary_steps = [step for step in steps if step["name"] != "Fork"]
    assert ordinary_steps
    assert all(step["branchKind"] is None for step in ordinary_steps)


def test_graphql_schema_defines_branch_kind_enum(test_client_graphql):
    """Introspection shows `branchKind` as an enum type with the stored strings as values."""
    # given
    query = """
query {
  branchKind: __type(name: "BranchKind") {
    kind
    enumValues { name }
  }
  stepType: __type(name: "ProcessStepType") {
    fields { name type { kind name ofType { name } } }
  }
}
"""
    # when
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, json={"query": query})

    # then
    assert HTTPStatus.OK == response.status_code
    result = response.json()
    assert "errors" not in result
    branch_kind = result["data"]["branchKind"]
    assert branch_kind["kind"] == "ENUM"
    assert {value["name"] for value in branch_kind["enumValues"]} == {"parallel", "map_parallel"}

    branch_kind_field = next(field for field in result["data"]["stepType"]["fields"] if field["name"] == "branchKind")
    assert branch_kind_field["type"] == {"kind": "ENUM", "name": "BranchKind", "ofType": None}
