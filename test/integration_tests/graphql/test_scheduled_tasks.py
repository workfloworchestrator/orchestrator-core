# Copyright 2019-2026 ESnet, GÉANT, SURF.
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
from http import HTTPStatus
from uuid import uuid4

import pytest

from orchestrator.core.schedules.scheduler import get_scheduler
from orchestrator.core.schedules.service import index_schedule
from orchestrator.core.services.workflows import get_workflow_by_name
from test.integration_tests.config import GRAPHQL_ENDPOINT, GRAPHQL_HEADERS

WORKFLOW_NAME = "task_resume_workflows"


def get_scheduled_tasks_query(
    first: int = 10,
    after: int = 0,
    filter_by: list[dict[str, str]] | None = None,
    sort_by: list[dict[str, str]] | None = None,
    query_string: str | None = None,
) -> bytes:
    query = """
query ScheduledTasksQuery($first: Int!, $after: Int!, $filterBy: [GraphqlFilter!], $sortBy: [GraphqlSort!]) {
  scheduledTasks(first: $first, after: $after, filterBy: $filterBy, sortBy: $sortBy) {
    page {
      id
      workflowId
      name
      nextRunTime
      trigger
      subscriptionId
      subscriptionDescription
      formInputs
    }
    pageInfo {
      endCursor
      hasNextPage
      hasPreviousPage
      startCursor
      totalItems
    }
  }
}
    """
    return json.dumps(
        {
            "operationName": "ScheduledTasksQuery",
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


def test_scheduled_tasks_query(
    test_client_graphql, scheduler_with_jobs, clear_all_scheduler_jobs, create_schedules_via_api
):
    clear_all_scheduler_jobs()

    # Created without API call, should not return in GraphQL
    scheduler_with_jobs(schedule_id=f"{uuid4()}")
    scheduler_with_jobs(schedule_id=f"{uuid4()}")
    scheduler_with_jobs(schedule_id=f"{uuid4()}")
    scheduler_with_jobs(schedule_id=f"{uuid4()}")

    # Created with API call, should return in GraphQL
    create_schedules_via_api(schedule_id=f"{uuid4()}")
    create_schedules_via_api(schedule_id=f"{uuid4()}")
    create_schedules_via_api(schedule_id=f"{uuid4()}")
    create_schedules_via_api(schedule_id=f"{uuid4()}")

    data = get_scheduled_tasks_query(first=2)
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    assert HTTPStatus.OK == response.status_code, response.text
    result = response.json()
    scheduled_tasks_data = result["data"]["scheduledTasks"]
    scheduled_tasks = scheduled_tasks_data["page"]
    pageinfo = scheduled_tasks_data["pageInfo"]

    assert "errors" not in result
    assert len(scheduled_tasks) == 2

    assert pageinfo == {
        "hasPreviousPage": False,
        "hasNextPage": True,
        "startCursor": 0,
        "endCursor": 1,
        "totalItems": 4,
    }


def test_scheduled_tasks_has_previous_page(
    test_client_graphql, scheduler_with_jobs, clear_all_scheduler_jobs, create_schedules_via_api
):
    clear_all_scheduler_jobs()

    # Created without API call, should not return in GraphQL
    scheduler_with_jobs(schedule_id=f"{uuid4()}")
    scheduler_with_jobs(schedule_id=f"{uuid4()}")
    scheduler_with_jobs(schedule_id=f"{uuid4()}")
    scheduler_with_jobs(schedule_id=f"{uuid4()}")

    # Created with API call, should return in GraphQL
    create_schedules_via_api(schedule_id=f"{uuid4()}")
    create_schedules_via_api(schedule_id=f"{uuid4()}")
    create_schedules_via_api(schedule_id=f"{uuid4()}")
    create_schedules_via_api(schedule_id=f"{uuid4()}")

    data = get_scheduled_tasks_query(after=1, sort_by=[{"field": "name", "order": "ASC"}])
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    assert HTTPStatus.OK == response.status_code, response.text
    result = response.json()
    scheduled_tasks_data = result["data"]["scheduledTasks"]
    scheduled_tasks = scheduled_tasks_data["page"]
    pageinfo = scheduled_tasks_data["pageInfo"]

    assert "errors" not in result
    assert pageinfo == {
        "hasNextPage": False,
        "hasPreviousPage": True,
        "startCursor": 1,
        "endCursor": 3,
        "totalItems": 4,
    }

    assert len(scheduled_tasks) == 3


def test_scheduled_tasks_filter(
    test_client_graphql, scheduler_with_jobs, clear_all_scheduler_jobs, create_schedules_via_api
):
    clear_all_scheduler_jobs()

    # Created without API call, should not return in GraphQL
    scheduler_with_jobs(
        job_name="subscriptions-validator", workflow_name="subscriptions-validator", schedule_id=f"{uuid4()}"
    )
    scheduler_with_jobs(
        job_name="validate-products",
        workflow_name="subscriptions-validator",
        schedule_id=f"{uuid4()}",
    )

    # Created with API call, should return in GraphQL
    create_schedules_via_api(
        job_name="Should be resuming workflows", workflow_name="task_resume_workflows", schedule_id=f"{uuid4()}"
    )
    create_schedules_via_api(
        job_name="Resume workflows",
        workflow_name="task_resume_workflows",
        schedule_id=f"{uuid4()}",
    )

    data = get_scheduled_tasks_query(
        filter_by=[{"field": "name", "value": "workflows"}], sort_by=[{"field": "name", "order": "ASC"}]
    )
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    assert HTTPStatus.OK == response.status_code, response.text
    result = response.json()
    scheduled_tasks_data = result["data"]["scheduledTasks"]
    scheduled_tasks = scheduled_tasks_data["page"]
    pageinfo = scheduled_tasks_data["pageInfo"]

    assert "errors" not in result
    assert pageinfo == {
        "endCursor": 1,
        "hasNextPage": False,
        "hasPreviousPage": False,
        "startCursor": 0,
        "totalItems": 2,
    }
    expected_workflows = [
        "Resume workflows",
        "Should be resuming workflows",
    ]
    assert [job["name"] for job in scheduled_tasks] == expected_workflows


def test_scheduled_tasks_invalid_filter(test_client_graphql):
    data = get_scheduled_tasks_query(filter_by=[{"field": "idd", "value": "validate"}])
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    assert HTTPStatus.OK == response.status_code, response.text
    result = response.json()
    scheduled_tasks_data = result["data"]["scheduledTasks"]
    scheduled_tasks = scheduled_tasks_data["page"]
    pageinfo = scheduled_tasks_data["pageInfo"]

    expected_error_msg = (
        "Invalid filter arguments (invalid_filters=['idd'] valid_filter_keys"
        "=['id', 'name', 'nextRunTime', 'next_run_time', 'trigger', 'workflowId', 'workflow_id'])"
    )

    assert pageinfo == {
        "hasNextPage": False,
        "hasPreviousPage": False,
        "startCursor": None,
        "endCursor": -1,
        "totalItems": 0,
    }
    assert len(result["errors"]) == 1
    assert result["errors"][0]["message"] == expected_error_msg
    assert not scheduled_tasks


def test_scheduled_tasks_sort_by(
    test_client_graphql, scheduler_with_jobs, clear_all_scheduler_jobs, create_schedules_via_api
):
    clear_all_scheduler_jobs()

    # Created without API call, should not return in GraphQL
    scheduler_with_jobs(
        job_name="Validate Products and inactive subscriptions",
        workflow_name="validate-products",
        schedule_id=f"{uuid4()}",
    )
    scheduler_with_jobs(
        job_name="Subscriptions Validator",
        workflow_name="subscriptions-validator",
        schedule_id=f"{uuid4()}",
    )
    scheduler_with_jobs(job_name="Resume workflows", workflow_name="task-resume-workflows", schedule_id=f"{uuid4()}")
    scheduler_with_jobs(job_name="Clean up tasks", workflow_name="task-clean-up-tasks", schedule_id=f"{uuid4()}")

    # Created with API call, should return in GraphQL
    create_schedules_via_api(
        job_name="Validate Products and inactive subscriptions",
        workflow_name="task_resume_workflows",
        schedule_id=f"{uuid4()}",
    )
    create_schedules_via_api(
        job_name="Subscriptions Validator",
        workflow_name="task_resume_workflows",
        schedule_id=f"{uuid4()}",
    )
    create_schedules_via_api(job_name="Clean up tasks", workflow_name="task_resume_workflows", schedule_id=f"{uuid4()}")
    create_schedules_via_api(
        job_name="Resume workflows",
        workflow_name="task_resume_workflows",
        schedule_id=f"{uuid4()}",
    )

    data = get_scheduled_tasks_query(sort_by=[{"field": "name", "order": "DESC"}])
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    assert HTTPStatus.OK == response.status_code, response.text
    result = response.json()
    scheduled_tasks_data = result["data"]["scheduledTasks"]
    scheduled_tasks = scheduled_tasks_data["page"]
    pageinfo = scheduled_tasks_data["pageInfo"]

    assert "errors" not in result
    assert pageinfo == {
        "hasNextPage": False,
        "hasPreviousPage": False,
        "startCursor": 0,
        "endCursor": 3,
        "totalItems": 4,
    }
    expected_workflows = [
        "Validate Products and inactive subscriptions",
        "Subscriptions Validator",
        "Resume workflows",
        "Clean up tasks",
    ]
    assert [job["name"] for job in scheduled_tasks] == expected_workflows


def test_scheduled_tasks_include_subscription_and_form_inputs(
    test_client_graphql, scheduler_with_jobs, clear_all_scheduler_jobs, create_schedules_via_api
):
    clear_all_scheduler_jobs()

    create_schedules_via_api(schedule_id=f"{uuid4()}")
    no_inputs_id = f"{uuid4()}"
    create_schedules_via_api(schedule_id=no_inputs_id)

    with get_scheduler() as scheduler:
        scheduler.get_job(no_inputs_id).modify(kwargs={"workflow_name": "task_resume_workflows"})

    data = get_scheduled_tasks_query()
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    assert HTTPStatus.OK == response.status_code, response.text
    result = response.json()
    assert "errors" not in result
    by_id = {job["id"]: job for job in result["data"]["scheduledTasks"]["page"]}

    assert by_id[no_inputs_id]["subscriptionId"] is None
    assert by_id[no_inputs_id]["subscriptionDescription"] is None
    assert by_id[no_inputs_id]["formInputs"] == []


def test_scheduled_tasks_include_subscription_data(
    test_client_graphql,
    scheduler_with_jobs,
    clear_all_scheduler_jobs,
    create_schedules_via_api,
    product_type_1_subscription_factory,
):
    clear_all_scheduler_jobs()
    subscription_id = product_type_1_subscription_factory(description="Scheduled maintenance subscription")

    schedule_id = f"{uuid4()}"
    create_schedules_via_api(schedule_id=schedule_id)
    with get_scheduler() as scheduler:
        scheduler.get_job(schedule_id).modify(
            kwargs={
                "workflow_name": "task_resume_workflows",
                "user_inputs": [{"subscription_id": subscription_id, "note": "from test"}],
            }
        )

    data = get_scheduled_tasks_query()
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    assert HTTPStatus.OK == response.status_code, response.text
    result = response.json()
    assert "errors" not in result
    (job,) = result["data"]["scheduledTasks"]["page"]
    assert job["subscriptionId"] == subscription_id
    assert job["subscriptionDescription"] == "Scheduled maintenance subscription"
    assert job["formInputs"] == [{"subscription_id": subscription_id, "note": "from test"}]


def test_scheduled_tasks_invalid_sort(
    test_client_graphql, scheduler_with_jobs, clear_all_scheduler_jobs, create_schedules_via_api
):
    clear_all_scheduler_jobs()

    # Created without API call, should not return in GraphQL
    scheduler_with_jobs(schedule_id=f"{uuid4()}")
    scheduler_with_jobs(schedule_id=f"{uuid4()}")
    scheduler_with_jobs(schedule_id=f"{uuid4()}")
    scheduler_with_jobs(schedule_id=f"{uuid4()}")

    # Created with API call, should return in GraphQL
    create_schedules_via_api(schedule_id=f"{uuid4()}")
    create_schedules_via_api(schedule_id=f"{uuid4()}")
    create_schedules_via_api(schedule_id=f"{uuid4()}")
    create_schedules_via_api(schedule_id=f"{uuid4()}")

    data = get_scheduled_tasks_query(sort_by=[{"field": "namee", "order": "DESC"}])
    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers={"Content-Type": "application/json"})

    assert HTTPStatus.OK == response.status_code, response.text
    result = response.json()
    scheduled_tasks_data = result["data"]["scheduledTasks"]
    scheduled_tasks = scheduled_tasks_data["page"]
    pageinfo = scheduled_tasks_data["pageInfo"]

    expected_error_msg = (
        "Invalid sort arguments (invalid_sorting=['namee'] valid_sort_keys"
        "=['id', 'name', 'nextRunTime', 'next_run_time', 'trigger', 'workflowId', 'workflow_id'])"
    )

    assert pageinfo == {
        "hasNextPage": False,
        "hasPreviousPage": False,
        "startCursor": 0,
        "endCursor": 3,
        "totalItems": 4,
    }
    assert len(result["errors"]) == 1
    assert result["errors"][0]["message"] == expected_error_msg
    assert len(scheduled_tasks) == 4


@pytest.fixture(autouse=True)
def load_fixtures(
    committing_db_session,
    generic_product_type_1,
    generic_product_type_2,
    test_product_type_sub_list_union,
    test_product_type_sub_one,
    test_product_type_sub_two,
    product_type_1_subscriptions_factory,
    sub_one_subscription_1,
    sub_two_subscription_1,
    product_sub_list_union_subscription_1,
):
    """Module-local replacement for graphql/conftest.py's autouse load_fixtures.

    Identical dependencies, but committing_db_session is requested first so the
    engine-bound session swap happens before any fixture row is created. The
    scheduled-task search test below needs its rows committed: the indexing task
    runs in its own session and cannot see data stranded in the test's rollback
    transaction. Rows created before the swap would be invisible to the
    swapped-in session (KeyError in from_product_id) and to the indexing task.
    """
    print("Loading fixtures")


@pytest.mark.search
def test_scheduled_tasks_search_returns_the_matching_schedules(
    test_client_graphql,
    clear_all_scheduler_jobs,
    create_schedules_via_api,
    product_type_1_subscription_factory,
):
    clear_all_scheduler_jobs()
    subscription_id = product_type_1_subscription_factory(description="Scheduled maintenance subscription")
    schedule_id = str(uuid4())
    create_schedules_via_api(job_name="Resume nightly", workflow_name=WORKFLOW_NAME, schedule_id=schedule_id)
    with get_scheduler() as scheduler:
        scheduler.get_job(schedule_id).modify(
            kwargs={"workflow_name": WORKFLOW_NAME, "user_inputs": [{"subscription_id": subscription_id}]}
        )
    other_schedule_id = str(uuid4())
    create_schedules_via_api(job_name="Clean up", workflow_name="task_clean_up_tasks", schedule_id=other_schedule_id)
    index_schedule(schedule_id)
    index_schedule(other_schedule_id)
    query = """
    query ScheduleSearch($search: ResourceSearchInput) {
        scheduledTasks(search: $search) {
            page { id workflowId name trigger subscriptionId subscriptionDescription }
            searchEdges { node { id } matchingFields { path text } }
            searchMetadata { searchType }
            pageInfo { hasNextPage hasPreviousPage totalItems }
        }
    }
    """
    search_filter = {
        "path": "schedule.workflow_name",
        "condition": {"op": "EQ", "value": WORKFLOW_NAME},
        "valueKind": "STRING",
    }
    data = json.dumps({"query": query, "variables": {"search": {"filters": {"op": "AND", "filters": [search_filter]}}}})

    response = test_client_graphql.post(GRAPHQL_ENDPOINT, content=data, headers=GRAPHQL_HEADERS)

    assert response.status_code == HTTPStatus.OK
    result = response.json()
    assert "errors" not in result
    connection = result["data"]["scheduledTasks"]
    assert connection["page"] == [
        {
            "id": schedule_id,
            "workflowId": str(get_workflow_by_name(WORKFLOW_NAME).workflow_id),
            "name": "Resume nightly",
            "trigger": "interval[1:00:00]",
            "subscriptionId": subscription_id,
            "subscriptionDescription": "Scheduled maintenance subscription",
        }
    ]
    assert connection["searchEdges"] == [
        {"node": {"id": schedule_id}, "matchingFields": [{"path": "schedule.workflow_name", "text": WORKFLOW_NAME}]}
    ]
    assert connection["searchMetadata"]["searchType"] == "structured"
    assert connection["pageInfo"] == {"hasNextPage": False, "hasPreviousPage": False, "totalItems": 1}
