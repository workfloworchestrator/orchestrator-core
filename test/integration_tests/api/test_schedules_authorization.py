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

"""Tests that schedules are created, updated and deleted against the task they belong to.

The API puts changes on a Redis queue that the scheduler process drains; the tests drain it themselves, on a queue
key of their own so that parallel workers (each with a database of its own) never see each other's items.
"""

from collections.abc import Iterator
from http import HTTPStatus
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from orchestrator.core.db import db
from orchestrator.core.db.models import WorkflowApschedulerJob
from orchestrator.core.schedules import service as schedules_service
from orchestrator.core.schedules.scheduler import get_scheduler
from orchestrator.core.schedules.service import (
    add_scheduled_task_to_queue,
    workflow_scheduler_queue,
)
from orchestrator.core.schemas.schedules import APSchedulerJobCreate, APSchedulerJobDelete
from orchestrator.core.targets import Target
from orchestrator.core.testing import WorkflowInstanceForTests
from orchestrator.core.utils.auth import AuthContext
from orchestrator.core.workflow import done, init, workflow
from orchestrator.core.workflows import ALL_WORKFLOWS

pytestmark = pytest.mark.usefixtures("committing_db_session")

# Names of the tasks the "current user" may manage; changed per test.
ALLOWED: set[str] = set()

OWN, OTHER = "schedule_auth_own_wf", "schedule_auth_other_wf"
UNLISTED = "schedule_auth_unlisted_wf"  # registered in code, but with no row in the workflows table


async def only_allowed(context: AuthContext) -> bool:
    return context.workflow is not None and context.workflow.name in ALLOWED


@workflow(target=Target.SYSTEM, authorize_callback=only_allowed)
def schedule_auth_own_wf():
    return init >> done


@workflow(target=Target.SYSTEM, authorize_callback=only_allowed)
def schedule_auth_other_wf():
    return init >> done


@workflow(target=Target.SYSTEM, authorize_callback=only_allowed)
def schedule_auth_unlisted_wf():
    return init >> done


def queue_items() -> list[bytes]:
    """The items on the test's scheduler queue.

    The client is read from the service module on every call, as the integration services rebind it after this module
    is imported.
    """
    return schedules_service.redis_connection.lrange(schedules_service.SCHEDULER_QUEUE, 0, -1)


def drain_queue() -> None:
    """Process everything the API pushed to the scheduler queue, like the scheduler process would."""
    queue = schedules_service.SCHEDULER_QUEUE
    with get_scheduler(paused=True) as scheduler:
        while item := schedules_service.redis_connection.rpop(queue):
            workflow_scheduler_queue((queue, item), scheduler)


def job_ids() -> set[str]:
    with get_scheduler(paused=True) as scheduler:
        return {job.id for job in scheduler.get_jobs()}


def linker_rows() -> dict[str, str]:
    db.session.expire_all()
    return {row.schedule_id: str(row.workflow_id) for row in db.session.scalars(select(WorkflowApschedulerJob)).all()}


@pytest.fixture(autouse=True)
def scheduler_queue(monkeypatch) -> Iterator[str]:
    """Point the scheduler queue at a key that is unique to the test, for both the writes and the reads."""
    queue = f"{schedules_service.SCHEDULER_QUEUE}test:{uuid4()}"
    monkeypatch.setattr(schedules_service, "SCHEDULER_QUEUE", queue)
    yield queue
    schedules_service.redis_connection.delete(queue)


@pytest.fixture(autouse=True)
def isolate(clear_all_scheduler_jobs, scheduler_queue) -> Iterator[None]:
    clear_all_scheduler_jobs()

    # The module-level async redis client is bound to the first TestClient event loop; push through the
    # sync client instead (same serialization, same queue).
    async def push(payload):
        add_scheduled_task_to_queue(payload)

    with (
        patch("orchestrator.core.schedules.service.submit_schedule_index"),
        patch("orchestrator.core.api.api_v1.endpoints.schedules.add_scheduled_task_to_queue_async", push),
    ):
        yield
    clear_all_scheduler_jobs()
    ALLOWED.clear()


@pytest.fixture
def workflow_ids() -> Iterator[dict[str, str]]:
    with (
        WorkflowInstanceForTests(schedule_auth_own_wf, OWN) as own_wf,
        WorkflowInstanceForTests(schedule_auth_other_wf, OTHER) as other_wf,
    ):
        yield {OWN: str(own_wf.workflow_id), OTHER: str(other_wf.workflow_id)}


@pytest.fixture
def unlisted_workflow() -> Iterator[str]:
    """A workflow that is registered in code but has no row in the workflows table."""
    WorkflowInstanceForTests(schedule_auth_unlisted_wf, UNLISTED)  # registers itself in ALL_WORKFLOWS
    try:
        yield UNLISTED
    finally:
        ALL_WORKFLOWS.pop(UNLISTED, None)


def create_body(workflow_name: str, workflow_id: str) -> dict:
    return {
        "name": f"auth test {workflow_name}",
        "workflow_name": workflow_name,
        "workflow_id": workflow_id,
        "trigger": "interval",
        "trigger_kwargs": {"hours": 1},
    }


def create_schedule(test_client, workflow_name: str, workflow_id: str) -> str:
    before = job_ids()
    response = test_client.post("/api/schedules/", json=create_body(workflow_name, workflow_id))
    assert response.status_code == HTTPStatus.CREATED, response.text
    drain_queue()
    (new_id,) = job_ids() - before
    return new_id


@pytest.mark.parametrize(
    ("schedule_of", "payload_workflow", "allowed", "expected_status", "expect_deleted"),
    [
        pytest.param(OWN, OWN, {OWN}, HTTPStatus.OK, True, id="own-schedule-authorized"),
        pytest.param(OTHER, OTHER, {OWN, OTHER}, HTTPStatus.OK, True, id="other-schedule-authorized-for-both"),
        pytest.param(OTHER, OTHER, {OWN}, HTTPStatus.FORBIDDEN, False, id="other-schedule-denied"),
        pytest.param(OTHER, OWN, {OWN}, HTTPStatus.FORBIDDEN, False, id="other-schedule-named-with-own-workflow"),
        pytest.param(OWN, OTHER, {OWN}, HTTPStatus.UNPROCESSABLE_ENTITY, False, id="own-schedule-wrong-workflow-id"),
        pytest.param(
            OTHER, OWN, {OWN, OTHER}, HTTPStatus.UNPROCESSABLE_ENTITY, False, id="mismatch-authorized-for-both"
        ),
        pytest.param(OWN, OWN, set(), HTTPStatus.FORBIDDEN, False, id="own-schedule-denied"),
    ],
)
def test_delete_schedule_is_authorized_against_the_schedules_own_task(
    test_client, workflow_ids, schedule_of, payload_workflow, allowed, expected_status, expect_deleted
):
    ALLOWED.update({OWN, OTHER})  # an admin sets up the schedule
    schedule_id = create_schedule(test_client, schedule_of, workflow_ids[schedule_of])
    ALLOWED.clear()
    ALLOWED.update(allowed)

    response = test_client.request(
        "DELETE", "/api/schedules/", json={"workflow_id": workflow_ids[payload_workflow], "schedule_id": schedule_id}
    )
    drain_queue()

    assert response.status_code == expected_status, response.text
    assert (schedule_id not in job_ids()) is expect_deleted
    assert (schedule_id not in linker_rows()) is expect_deleted


def test_delete_schedule_leaves_the_other_schedules_alone(test_client, workflow_ids):
    ALLOWED.update({OWN, OTHER})
    own_schedule = create_schedule(test_client, OWN, workflow_ids[OWN])
    other_schedule = create_schedule(test_client, OTHER, workflow_ids[OTHER])

    response = test_client.request(
        "DELETE", "/api/schedules/", json={"workflow_id": workflow_ids[OWN], "schedule_id": own_schedule}
    )
    drain_queue()

    assert response.status_code == HTTPStatus.OK
    assert job_ids() == {other_schedule}
    assert linker_rows() == {other_schedule: workflow_ids[OTHER]}


@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        pytest.param({"schedule_id": str(uuid4())}, HTTPStatus.NOT_FOUND, id="unknown-schedule"),
        pytest.param({"schedule_id": None}, HTTPStatus.UNPROCESSABLE_ENTITY, id="no-schedule-id"),
        pytest.param({}, HTTPStatus.UNPROCESSABLE_ENTITY, id="schedule-id-omitted"),
    ],
)
def test_delete_schedule_without_an_existing_schedule(test_client, workflow_ids, payload, expected_status):
    ALLOWED.update({OWN, OTHER})
    existing = create_schedule(test_client, OWN, workflow_ids[OWN])

    response = test_client.request("DELETE", "/api/schedules/", json={"workflow_id": workflow_ids[OWN], **payload})
    drain_queue()

    assert response.status_code == expected_status, response.text
    assert job_ids() == {existing}


@pytest.mark.parametrize(
    ("schedule_of", "payload_workflow"),
    [
        pytest.param(OTHER, OWN, id="other-schedule-with-own-workflow-id"),
        pytest.param(OWN, OTHER, id="own-schedule-with-other-workflow-id"),
    ],
)
def test_queued_delete_for_another_workflow_removes_nothing(test_client, workflow_ids, schedule_of, payload_workflow):
    """The scheduler side refuses a delete whose workflow is not the schedule's, whoever queued it."""
    ALLOWED.update({OWN, OTHER})
    schedule_id = create_schedule(test_client, schedule_of, workflow_ids[schedule_of])

    add_scheduled_task_to_queue(
        APSchedulerJobDelete(workflow_id=workflow_ids[payload_workflow], schedule_id=schedule_id)
    )
    drain_queue()

    assert job_ids() == {schedule_id}
    assert linker_rows() == {schedule_id: workflow_ids[schedule_of]}


@pytest.mark.parametrize(
    ("workflow_name", "payload_workflow", "allowed", "expected_status", "expected_linked"),
    [
        pytest.param(OWN, OWN, {OWN}, HTTPStatus.CREATED, OWN, id="matching-workflow-id"),
        pytest.param(OWN, OTHER, {OWN}, HTTPStatus.UNPROCESSABLE_ENTITY, None, id="workflow-id-of-another-workflow"),
        pytest.param(
            OWN, OTHER, {OWN, OTHER}, HTTPStatus.UNPROCESSABLE_ENTITY, None, id="mismatch-authorized-for-both"
        ),
        pytest.param(OWN, None, {OWN}, HTTPStatus.UNPROCESSABLE_ENTITY, None, id="unknown-workflow-id"),
        pytest.param(OWN, OWN, set(), HTTPStatus.FORBIDDEN, None, id="denied"),
        pytest.param(OWN, OTHER, set(), HTTPStatus.FORBIDDEN, None, id="denied-with-mismatch"),
        pytest.param("no_such_workflow", OWN, {OWN}, HTTPStatus.NOT_FOUND, None, id="unknown-workflow-name"),
    ],
)
def test_create_schedule_links_the_workflow_that_runs(
    test_client, workflow_ids, workflow_name, payload_workflow, allowed, expected_status, expected_linked
):
    ALLOWED.update(allowed)
    workflow_id = str(uuid4()) if payload_workflow is None else workflow_ids[payload_workflow]

    response = test_client.post("/api/schedules/", json=create_body(workflow_name, workflow_id))
    drain_queue()

    assert response.status_code == expected_status, response.text
    match expected_linked:
        case None:
            assert job_ids() == set()
            assert linker_rows() == {}
        case name:
            (schedule_id,) = job_ids()
            assert linker_rows() == {schedule_id: workflow_ids[name]}
            with get_scheduler(paused=True) as scheduler:
                assert scheduler.get_job(schedule_id).kwargs["workflow_name"] == name


def test_creator_can_update_and_delete_their_schedule(test_client, workflow_ids):
    """Update and delete authorize the workflow the schedule runs, because that is the one it is linked to."""
    ALLOWED.add(OWN)
    schedule_id = create_schedule(test_client, OWN, workflow_ids[OWN])

    update = test_client.put("/api/schedules/", json={"schedule_id": schedule_id, "name": "renamed"})
    delete = test_client.request(
        "DELETE", "/api/schedules/", json={"workflow_id": workflow_ids[OWN], "schedule_id": schedule_id}
    )
    drain_queue()

    assert (update.status_code, delete.status_code) == (HTTPStatus.OK, HTTPStatus.OK)
    assert job_ids() == set()


def test_queued_create_for_another_workflows_id_adds_nothing(workflow_ids):
    """The scheduler side refuses a create whose workflow_id is not that of workflow_name, whoever queued it."""
    payload = APSchedulerJobCreate(**create_body(OWN, workflow_ids[OTHER]))

    add_scheduled_task_to_queue(payload)
    drain_queue()

    assert job_ids() == set()
    assert linker_rows() == {}


def test_create_schedule_for_a_workflow_without_a_workflows_table_row(test_client, unlisted_workflow):
    """A workflow that is registered in code, but not in the database, can't be scheduled: 404 and nothing queued."""
    ALLOWED.add(unlisted_workflow)

    response = test_client.post("/api/schedules/", json=create_body(unlisted_workflow, str(uuid4())))

    assert response.status_code == HTTPStatus.NOT_FOUND, response.text
    assert response.json()["detail"] == "Task does not exist"
    assert queue_items() == []
    assert job_ids() == set()


def test_scheduler_queue_is_private_to_the_test(test_client, workflow_ids, scheduler_queue):
    """The API writes to the test's own queue key, not to the shared one."""
    ALLOWED.add(OWN)

    response = test_client.post("/api/schedules/", json=create_body(OWN, workflow_ids[OWN]))

    assert response.status_code == HTTPStatus.CREATED, response.text
    assert len(queue_items()) == 1
    assert schedules_service.redis_connection.llen(scheduler_queue) == 1
    assert scheduler_queue != "scheduler:queue:"


def relink_to(schedule_id: str, workflow_id: str) -> None:
    """Make the linker table row of the schedule link another workflow than the one its job runs.

    That is what a schedule created before create checked `workflow_id` against `workflow_name` can look like.
    """
    db.session.execute(
        update(WorkflowApschedulerJob)
        .where(WorkflowApschedulerJob.schedule_id == schedule_id)
        .values(workflow_id=workflow_id)
    )
    db.session.commit()


@pytest.mark.parametrize(
    ("allowed", "expected_status"),
    [
        pytest.param({OWN}, HTTPStatus.FORBIDDEN, id="authorized-for-the-linked-workflow-only"),
        pytest.param({OTHER}, HTTPStatus.FORBIDDEN, id="authorized-for-the-executed-workflow-only"),
        pytest.param(set(), HTTPStatus.FORBIDDEN, id="authorized-for-neither"),
        pytest.param({OWN, OTHER}, HTTPStatus.OK, id="authorized-for-both"),
    ],
)
@pytest.mark.parametrize("method", ["DELETE", "PUT"])
def test_legacy_schedule_that_links_one_workflow_and_runs_another_needs_authorization_for_both(
    test_client, workflow_ids, method, allowed, expected_status
):
    """The job runs OTHER but the linker table row says OWN: a user who may only manage OWN must not touch it."""
    ALLOWED.update({OWN, OTHER})
    schedule_id = create_schedule(test_client, OTHER, workflow_ids[OTHER])
    relink_to(schedule_id, workflow_ids[OWN])
    ALLOWED.clear()
    ALLOWED.update(allowed)

    body = (
        {"workflow_id": workflow_ids[OWN], "schedule_id": schedule_id}
        if method == "DELETE"
        else {"schedule_id": schedule_id, "name": "renamed"}
    )
    response = test_client.request(method, "/api/schedules/", json=body)
    drain_queue()

    assert response.status_code == expected_status, response.text
    allowed_through = expected_status == HTTPStatus.OK
    match method:
        case "DELETE":
            assert (schedule_id not in job_ids()) is allowed_through
        case _:
            with get_scheduler(paused=True) as scheduler:
                assert (scheduler.get_job(schedule_id).name == "renamed") is allowed_through


def housekeeping() -> None:
    """A job function that is not a workflow starter, so its job carries no `workflow_name`."""


def test_schedule_without_a_workflow_name_in_its_job_is_authorized_for_the_linked_workflow(test_client, workflow_ids):
    """A job added by the scheduler decorator has no kwargs; it is tied to the workflow it is linked to."""
    schedule_id = str(uuid4())
    with get_scheduler(paused=True) as scheduler:
        scheduler.add_job(housekeeping, "interval", hours=1, id=schedule_id)
    schedules_service._add_linker_entry(workflow_id=workflow_ids[OWN], schedule_id=schedule_id)
    ALLOWED.add(OWN)

    response = test_client.request(
        "DELETE", "/api/schedules/", json={"workflow_id": workflow_ids[OWN], "schedule_id": schedule_id}
    )
    drain_queue()

    assert response.status_code == HTTPStatus.OK, response.text
    assert job_ids() == set()
