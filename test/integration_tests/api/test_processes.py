# Copyright 2019-2026 SURF, ESnet, GÉANT.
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
import re
import uuid
from http import HTTPStatus
from queue import Queue
from threading import Condition, Event
from unittest import mock
from uuid import uuid4

import pytest
from inline_snapshot import snapshot
from sqlalchemy import event, select, update

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.api.api_v1.endpoints.processes import get_auth_callbacks
from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db import (
    ProcessStepTable,
    ProcessSubscriptionTable,
    ProcessTable,
    SubscriptionTable,
    db,
)
from orchestrator.core.db.models import AiSearchIndex
from orchestrator.core.search.core.types import EntityType
from orchestrator.core.search.indexing import run_indexing_for_entity
from orchestrator.core.security import authenticate
from orchestrator.core.services.processes import (
    RESUME_WORKFLOW_REMOVED_ERROR_MSG,
    _get_process,
    can_be_resumed,
    shutdown_thread_pool,
)
from orchestrator.core.services.settings import get_engine_settings_table
from orchestrator.core.services.tasks import RESUME_WORKFLOW
from orchestrator.core.settings import app_settings
from orchestrator.core.targets import Target
from orchestrator.core.testing import WorkflowInstanceForTests
from orchestrator.core.utils.auth import AuthContext
from orchestrator.core.workflow import (
    CALLBACK_TOKEN_KEY,
    BranchKind,
    ProcessStatus,
    StepList,
    StepStatus,
    done,
    init,
    inputstep,
    make_workflow,
    retrystep,
    step,
    step_group,
    workflow,
)
from orchestrator.core.workflows.tasks.cleanup_tasks_log import task_clean_up_tasks
from pydantic_forms.core import FormPage
from test.helpers import URL_STR_TYPE
from test.integration_tests.conftest import wait_for_running_jobs_count

test_condition = Condition()
# Signalled by long_running_step right before it starts waiting on test_condition, so tests can
# block until the background worker is actually waiting instead of guessing with time.sleep().
# A notify_all() sent before the worker reaches wait() is silently lost, which strands that
# worker in wait() forever and permanently eats one of the thread pool's workers.
step_waiting: Queue = Queue()
callback_key = "lgjyjNvu-C6vMbaUmjPZPxoJ1t8yS_41ottoe64qP5A"


@pytest.fixture
def long_running_workflow():
    # Drop any stale signal left behind by a previous (e.g. failed) use of this fixture.
    while not step_waiting.empty():
        step_waiting.get_nowait()

    @step("Long Running Step")
    def long_running_step():
        with test_condition:
            step_waiting.put(None)
            test_condition.wait()
        return {"done": True}

    @workflow()
    def long_running_workflow_py():
        return init >> long_running_step >> long_running_step >> done

    with WorkflowInstanceForTests(long_running_workflow_py, "long_running_workflow_py"):
        yield "long_running_workflow_py"


@pytest.fixture
def started_process(test_workflow, generic_subscription_1):
    process_id = uuid4()
    process = ProcessTable(
        process_id=process_id, workflow_id=test_workflow.workflow_id, last_status=ProcessStatus.SUSPENDED
    )
    init_step = ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={})
    insert_step = ProcessStepTable(
        process_id=process_id,
        name="Insert UUID in state",
        status=StepStatus.SUCCESS,
        state={"subscription_id": generic_subscription_1},
    )
    check_step = ProcessStepTable(
        process_id=process_id,
        name="Test that it is a string now",
        status=StepStatus.SUCCESS,
        state={"subscription_id": generic_subscription_1},
    )
    step = ProcessStepTable(
        process_id=process_id, name="Modify", status="suspend", state={"subscription_id": generic_subscription_1}
    )

    process_subscription = ProcessSubscriptionTable(process_id=process_id, subscription_id=generic_subscription_1)

    db.session.add(process)
    db.session.add(init_step)
    db.session.add(insert_step)
    db.session.add(check_step)
    db.session.add(step)
    db.session.add(process_subscription)
    db.session.commit()

    return process_id


def test_show(test_client, started_process):
    response = test_client.get(f"/api/processes/{started_process}")
    assert HTTPStatus.OK == response.status_code
    process = response.json()
    assert "workflow_for_testing_processes_py", process["workflow_name"]


def test_show_invalid_uuid(test_client):
    response = test_client.get("/api/processes/wrong")
    assert response.status_code == 422


@pytest.mark.parametrize(
    "branch_kind,expected_branch_kind",
    [
        pytest.param(BranchKind.PARALLEL, "parallel", id="parallel"),
        pytest.param(BranchKind.MAP_PARALLEL, "map_parallel", id="map-parallel"),
    ],
)
def test_show_serializes_branch_kind_as_stored_string(
    test_client, started_process, branch_kind, expected_branch_kind
) -> None:
    """The REST API emits the BranchKind value ("parallel"), not its name ("PARALLEL")."""
    # given
    db.session.add(
        ProcessStepTable(
            process_id=started_process,
            name="Fork",
            status=StepStatus.SUCCESS,
            state={},
            branch_count=2,
            branch_kind=branch_kind,
            branches_completed=2,
        )
    )
    db.session.commit()

    # when
    response = test_client.get(f"/api/processes/{started_process}")

    # then
    assert HTTPStatus.OK == response.status_code
    steps = response.json()["steps"]
    fork_step = next(step for step in steps if step["name"] == "Fork")
    assert fork_step["branch_kind"] == expected_branch_kind
    assert fork_step["branch_count"] == 2
    ordinary_steps = [step for step in steps if step["name"] != "Fork"]
    assert ordinary_steps
    assert all(step["branch_kind"] is None for step in ordinary_steps)


def test_show_not_found(test_client, started_process):
    response = test_client.get("/api/processes/120d31e4-9166-47cb-ad37-b78072c7ab8b")
    assert HTTPStatus.NOT_FOUND == response.status_code


def test_delete_process_workflow(responses, test_client, started_process):
    processes = test_client.get("/api/processes").json()
    before_delete_count = len(processes)

    response = test_client.delete(f"/api/processes/{started_process}")
    assert HTTPStatus.BAD_REQUEST == response.status_code
    assert before_delete_count == len(test_client.get("/api/processes").json())


def test_delete_process_task(responses, test_client, started_process):
    process = db.session.get(ProcessTable, started_process)
    process.is_task = True
    db.session.commit()

    processes = test_client.get("/api/processes").json()
    before_delete_count = len(processes)

    response = test_client.delete(f"/api/processes/{started_process}")
    assert HTTPStatus.NO_CONTENT == response.status_code
    assert before_delete_count - 1 == len(test_client.get("/api/processes").json())


def test_delete_process_404(test_client, started_process):
    response = test_client.delete(f"/api/processes/{uuid4()}")
    assert HTTPStatus.NOT_FOUND == response.status_code


def _index_row_count(process_id):
    return len(db.session.scalars(select(AiSearchIndex).where(AiSearchIndex.entity_id == process_id)).all())


def _indexed_entity_ids(process_ids):
    return set(db.session.scalars(select(AiSearchIndex.entity_id).where(AiSearchIndex.entity_id.in_(process_ids))))


@pytest.mark.usefixtures("committing_db_session")
def test_delete_process_task_removes_it_from_search_index(test_client, started_process):
    process = db.session.get(ProcessTable, started_process)
    process.is_task = True
    db.session.commit()
    run_indexing_for_entity(EntityType.PROCESS, str(started_process))
    assert _index_row_count(started_process) > 0

    response = test_client.delete(f"/api/processes/{started_process}")

    assert HTTPStatus.NO_CONTENT == response.status_code
    assert _index_row_count(started_process) == 0


@pytest.mark.timeout(30)
def test_long_running_pause(test_client, long_running_workflow, monkeypatch):
    monkeypatch.setattr(app_settings, "TESTING", False)
    # Start the workflow
    response = test_client.post(f"/api/processes/{long_running_workflow}", json=[{}])
    assert HTTPStatus.CREATED == response.status_code, (
        f"Invalid response status code (response data: {response.json()})"
    )

    process_id = response.json()["id"]

    response = test_client.get(f"api/processes/{process_id}")
    assert HTTPStatus.OK == response.status_code

    # Let it run until the first lock step is started
    step_waiting.get(timeout=10)

    # The worker is blocked inside the step, so exactly one job is active: refresh the monitor and
    # assert the PAUSING transition deterministically (#2039).
    wait_for_running_jobs_count(expected=1)
    response = test_client.put("/api/settings/status", json={"global_lock": True})
    assert response.json()["global_lock"] is True
    assert response.json()["running_processes"] == 1  # Worker still executing the locked step
    assert response.json()["global_status"] == "PAUSING"

    # Let it run until completing the first lock step
    with test_condition:
        test_condition.notify_all()
    # The worker returns from the job after the lock step and _ActiveJobTracker decrements the count;
    # poll the monitor instead of sleeping past the (now idle) refresh interval (#2039).
    wait_for_running_jobs_count(expected=0)

    # Check status after pausing.
    # Worker-based counting: worker has stopped executing, so count is 0
    response = test_client.get("/api/settings/status")
    assert response.json()["global_lock"] is True
    assert response.json()["running_processes"] == 0  # No workers executing
    assert response.json()["global_status"] == "PAUSED"  # Engine is paused (no workers running)

    response = test_client.get(f"api/processes/{process_id}")
    assert len(response.json()["steps"]) == 4
    assert response.json()["current_state"]["done"] is True
    # assume ordered steplist
    assert response.json()["steps"][3]["status"] == "pending"

    # Unlock the engine to resume execution
    response = test_client.put("/api/settings/status", json={"global_lock": False})
    assert response.json()["global_lock"] is False
    # The cache was refreshed to 0 above and is not refreshed again before this response, so the
    # engine has not picked up the pending process yet (#2039).
    assert response.json()["running_processes"] == 0
    assert response.json()["global_status"] == "RUNNING"

    # Let it continue executing until the second lock step is started
    step_waiting.get(timeout=10)

    # Let it finish after second lock step
    with test_condition:
        test_condition.notify_all()
    wait_for_running_jobs_count(expected=0)

    response = test_client.get(f"api/processes/{process_id}")
    assert HTTPStatus.OK == response.status_code
    # assume ordered steplist
    assert response.json()["steps"][3]["status"] == "complete"


def test_service_unavailable_engine_locked(test_client, test_workflow):
    engine_settings = get_engine_settings_table()
    engine_settings.global_lock = True
    db.session.flush()

    response = test_client.post(f"/api/processes/{test_workflow}", json=[{}])

    assert HTTPStatus.SERVICE_UNAVAILABLE == response.status_code


def test_complete_workflow(test_client, test_workflow):
    response = test_client.post(f"/api/processes/{test_workflow.name}", json=[{}])

    assert HTTPStatus.CREATED == response.status_code, (
        f"Invalid response status code (response data: {response.json()})"
    )

    process_id = response.json()["id"]

    response = test_client.get(f"api/processes/{process_id}")
    assert HTTPStatus.OK == response.status_code

    process = response.json()
    assert Assignee.CHANGES == process["assignee"]
    assert "suspended" == process["last_status"]

    steps = process["steps"]
    assert StepStatus.SUCCESS == steps[0]["status"]

    response = test_client.get(f"/api/processes/{process_id}")
    assert response.json()["form"] == {
        "title": "unknown",
        "type": "object",
        "properties": {"generic_select": {"$ref": "#/$defs/TestChoice"}},
        "additionalProperties": False,
        "required": ["generic_select"],
        "$defs": {"TestChoice": {"enum": ["A", "B", "C"], "title": "TestChoice", "type": "string"}},
    }

    # Check type validation
    user_input = {"generic_select": 123}
    response = test_client.put(f"/api/processes/{process_id}/resume", json=[user_input])
    assert HTTPStatus.BAD_REQUEST == response.status_code
    assert response.json()["validation_errors"] == [
        {
            "ctx": {"expected": "'A', 'B' or 'C'"},
            "input": 123,
            "loc": ["generic_select"],
            "msg": "Input should be 'A', 'B' or 'C'",
            "type": "enum",
        }
        | URL_STR_TYPE
    ]

    # Check choice validation
    user_input = {"generic_select": "123"}
    response = test_client.put(f"/api/processes/{process_id}/resume", json=[user_input])
    assert HTTPStatus.BAD_REQUEST == response.status_code
    assert response.json()["validation_errors"] == [
        {
            "ctx": {"expected": "'A', 'B' or 'C'"},
            "input": "123",
            "loc": ["generic_select"],
            "msg": "Input should be 'A', 'B' or 'C'",
            "type": "enum",
        }
        | URL_STR_TYPE
    ]

    response = test_client.get(f"api/processes/{process_id}")

    process = response.json()
    assert "suspended" == process["last_status"]

    # Now for real
    user_input = {"generic_select": "A"}

    response = test_client.put(f"/api/processes/{process_id}/resume", json=[user_input])
    assert HTTPStatus.NO_CONTENT == response.status_code

    process = test_client.get(f"api/processes/{process_id}").json()
    assert "completed" == process["last_status"]


def test_abort_process(test_client, started_process):
    response = test_client.put(f"/api/processes/{started_process}/abort")
    assert HTTPStatus.NO_CONTENT == response.status_code

    aborted_process = test_client.get(f"/api/processes/{started_process}").json()
    assert "aborted" == aborted_process["last_status"]


@pytest.mark.parametrize("process_status", [ProcessStatus.COMPLETED, ProcessStatus.ABORTED])
def test_abort_finished_process(test_client, started_process, process_status):
    process = db.session.get(ProcessTable, started_process)
    process.last_status = process_status
    db.session.commit()

    response = test_client.put(f"/api/processes/{started_process}/abort")

    assert HTTPStatus.CONFLICT == response.status_code
    assert test_client.get(f"/api/processes/{started_process}").json()["last_status"] == process_status


def test_awaiting_branches_process_can_be_aborted(test_client, started_process):
    # An UPDATE statement, not the ORM: a ProcessTable left in the session gets its subscriptions loaded by the
    # abort, and the test_workflow teardown cannot delete those.
    db.session.execute(
        update(ProcessTable)
        .where(ProcessTable.process_id == started_process)
        .values(last_status=ProcessStatus.AWAITING_BRANCHES)
    )
    db.session.commit()

    response = test_client.put(f"/api/processes/{started_process}/abort")

    assert HTTPStatus.NO_CONTENT == response.status_code
    assert "aborted" == test_client.get(f"/api/processes/{started_process}").json()["last_status"]


def test_new_process_invalid_body(test_client, long_running_workflow):
    response = test_client.post(f"/api/processes/{long_running_workflow}", json=[{"wrong": "body"}])
    assert HTTPStatus.BAD_REQUEST == response.status_code


def test_new_process_invalid_Content_Type(test_client):
    response = test_client.post("/api/processes/terminate_sn8_light_path")
    assert HTTPStatus.UNPROCESSABLE_ENTITY == response.status_code


def test_new_process_post_inconsistent_data(test_client):
    response = test_client.post("/api/processes/terminate_sn8_light_path", json={})
    assert HTTPStatus.UNPROCESSABLE_ENTITY == response.status_code


def test_404_resume(test_client):
    response = test_client.put(f"/api/processes/{uuid.uuid4()}/resume", json={})
    assert HTTPStatus.NOT_FOUND == response.status_code


def test_resume_validations(test_client, started_process):
    process_info_before = test_client.get(f"/api/processes/{started_process}").json()

    response = test_client.put(f"/api/processes/{started_process}/resume", json=[{"generic_select": 123}])
    assert HTTPStatus.BAD_REQUEST == response.status_code
    assert [
        {
            "ctx": {"expected": "'A', 'B' or 'C'"},
            "input": 123,
            "loc": ["generic_select"],
            "msg": "Input should be 'A', 'B' or 'C'",
            "type": "enum",
        }
        | URL_STR_TYPE
    ] == response.json()["validation_errors"]
    process_info_after = test_client.get(f"/api/processes/{started_process}").json()
    excuted_steps_before = [step for step in process_info_before["steps"] if step.get("executed")]
    excuted_steps_after = [step for step in process_info_after["steps"] if step.get("executed")]
    assert len(excuted_steps_after) == len(excuted_steps_before)
    assert process_info_after["last_status"] == "suspended"


def test_resume_with_empty_form(test_client, started_process):
    # Set a default value for the only input so we can submit an empty form
    step = db.session.scalars(
        select(ProcessStepTable).filter(
            ProcessStepTable.name == "Modify", ProcessStepTable.process_id == started_process
        )
    ).one()
    step.state["generic_select"] = "A"
    db.session.add(step)
    db.session.flush()

    process_info_before = test_client.get(f"/api/processes/{started_process}").json()
    response = test_client.put(f"/api/processes/{started_process}/resume", json=[{"generic_select": "A"}])

    assert HTTPStatus.NO_CONTENT == response.status_code
    process_info_after = test_client.get(f"/api/processes/{started_process}").json()
    excuted_steps_before = [step for step in process_info_before["steps"] if step.get("executed")]
    excuted_steps_after = [step for step in process_info_after["steps"] if step.get("executed")]
    assert len(excuted_steps_after) > len(excuted_steps_before)
    assert process_info_after["last_status"] == "completed"


def test_resume_happy_flow(test_client, started_process):
    process_info_before = test_client.get(f"/api/processes/{started_process}").json()
    response = test_client.put(f"/api/processes/{started_process}/resume", json=[{"generic_select": "A"}])

    assert HTTPStatus.NO_CONTENT == response.status_code
    process_info_after = test_client.get(f"/api/processes/{started_process}").json()
    excuted_steps_before = [step for step in process_info_before["steps"] if step.get("executed")]
    excuted_steps_after = [step for step in process_info_after["steps"] if step.get("executed")]
    assert len(excuted_steps_after) > len(excuted_steps_before)
    assert process_info_after["last_status"] == "completed"


def test_resume_with_incorrect_workflow_status(test_client, started_process):
    process = db.session.get(ProcessTable, started_process)
    # setup DB so it looks like this workflow is already resumed
    process.last_status = ProcessStatus.RUNNING
    process.failed_reason = ""
    db.session.commit()

    process_info_before = test_client.get(f"/api/processes/{started_process}").json()
    response = test_client.put(f"/api/processes/{started_process}/resume", json=[{"generic_select": "A"}])
    assert 409 == response.status_code
    process_info_after = test_client.get(f"/api/processes/{started_process}").json()
    excuted_steps_before = [step for step in process_info_before["steps"] if step.get("executed")]
    excuted_steps_after = [step for step in process_info_after["steps"] if step.get("executed")]
    assert len(excuted_steps_after) == len(excuted_steps_before)
    assert process_info_after["last_status"] == "running"


def test_resume_endpoint_refuses_awaiting_branches(test_client, started_process):
    process = db.session.get(ProcessTable, started_process)
    process.last_status = ProcessStatus.AWAITING_BRANCHES
    db.session.commit()

    response = test_client.put(f"/api/processes/{started_process}/resume", json=[{}])

    assert HTTPStatus.CONFLICT == response.status_code
    assert "awaiting_branches" in response.json()["detail"]
    assert db.session.get(ProcessTable, started_process).last_status == ProcessStatus.AWAITING_BRANCHES


@pytest.mark.parametrize(
    "process_status",
    [status for status in ProcessStatus if not can_be_resumed(status)],
)
def test_try_resume_workflow_with_incorrect_status(test_client, started_process, process_status):
    process = db.session.get(ProcessTable, started_process)
    assert process
    # setup DB so it looks like this workflow has already been resumed
    process.last_status = process_status
    process.failed_reason = ""
    db.session.add(process)
    db.session.commit()

    response = test_client.put(f"/api/processes/{started_process}/resume", json=[{}])
    assert 409 == response.status_code


def test_processes_filterable(test_client, mocked_processes, generic_subscription_2, generic_subscription_1):
    response = test_client.get("/api/processes/")
    assert HTTPStatus.OK == response.status_code
    processes = response.json()

    assert len(processes) == 9
    assert "workflow_for_testing_processes_py", processes[0]["workflow"]

    response = test_client.get("/api/processes?filter=lastStatus,completed")
    assert len(response.json()) == 3
    response = test_client.get("/api/processes?filter=lastStatus,suspended")
    assert len(response.json()) == 2
    response = test_client.get("/api/processes?filter=lastStatus,resumed")
    assert len(response.json()) == 2

    product_name = db.session.get(SubscriptionTable, generic_subscription_1).product.name
    response = test_client.get(f"/api/processes?filter=product,{product_name}")
    assert len(response.json()) == 4
    response = test_client.get("/api/processes?sort=assignee,asc")
    assert response.json()[0]["assignee"] == "NOC"
    response = test_client.get("/api/processes?sort=startedAt&filter=isTask,true")
    assert len(response.json()) == 4


def test_processes_filterable_response_model(
    test_client, mocked_processes, generic_subscription_2, generic_subscription_1
):
    response = test_client.get("/api/processes/?sort=startedAt,asc")
    assert HTTPStatus.OK == response.status_code
    processes = response.json()
    assert len(processes) == 9
    process = processes[0]

    assert len(process["subscriptions"]) == 1

    # Check if the other fields are filled with correct data
    del process["process_id"]  # skip process_id as it's dynamic
    del process["product_id"]  # skip product_id as it's dynamic
    del process["workflow_id"]  # skip workflow_id as it's dynamic
    del process["subscriptions"]
    assert process == {
        "customer_id": "2f47f65a-0911-e511-80d0-005056956c1a",
        "workflow_name": "workflow_for_testing_processes_py",
        "is_task": False,
        "assignee": "SYSTEM",
        "last_status": "completed",
        "last_step": "Modify",
        "failed_reason": None,
        "traceback": None,
        "created_by": None,
        "started_at": 1578994200.0,
        "last_modified_at": 1578994800.0,
        "current_state": None,
        "steps": None,
        "form": None,
        "workflow_target": "SYSTEM",
        "note": None,
    }


def test_processes_filterable_response_model_contains_product_info(
    test_client, mocked_processes, generic_subscription_2, generic_subscription_1
):
    response = test_client.get("/api/processes/?sort=startedAt,asc")
    assert HTTPStatus.OK == response.status_code
    processes = response.json()
    assert len(processes) == 9
    process = processes[0]

    assert len(process["subscriptions"]) == 1
    assert process["subscriptions"][0]["product"]["tag"] == "GEN1"
    assert process["subscriptions"][0]["product"]["name"] == "Product 1"


def test_resume_all_processes(test_client, mocked_processes_resumeall):
    """Test resuming all processes."""
    response = test_client.put("/api/processes/resume-all")
    assert HTTPStatus.OK == response.status_code
    assert response.json()["count"] == 3


def test_resume_all_processes_multiple_calls(test_client, mocked_processes_resumeall, monkeypatch):
    """Test only 1 of multiple resume-all calls is successful.

    This uses the "MemoryDistlockManager" reference implementation.
    """
    event = Event()

    def resume_noop(*args, **kwargs):
        event.wait(2)  # To keep the lock open for a while

    # Disable Testing setting since we want to run async
    monkeypatch.setattr(app_settings, "TESTING", False)

    with mock.patch("orchestrator.core.services.processes.resume_process", new=resume_noop):
        responses = [test_client.put("/api/processes/resume-all") for _ in range(5)]
        responses.sort(key=lambda r: r.status_code)
        event.set()

    assert responses[0].status_code == HTTPStatus.OK
    assert responses[0].json()["count"] == 3
    assert all(response.status_code == HTTPStatus.CONFLICT for response in responses[1:])

    # Wait for async tasks to finish to prevent DB session conflicts
    shutdown_thread_pool()


def test_resume_all_processes_nothing_to_do(test_client):
    """Test resuming all process when there are no process to be resumed."""
    response = test_client.put("/api/processes/resume-all")
    assert HTTPStatus.OK == response.status_code
    assert response.json()["count"] == 0


def test_resume_all_processes_value_error(test_client, mocked_processes_resumeall, caplog):
    """Test resuming all processes where one raises ValueError."""
    with mock.patch("orchestrator.core.services.processes.resume_process") as mocked_resume:
        mocked_resume.side_effect = [
            None,
            ValueError(RESUME_WORKFLOW_REMOVED_ERROR_MSG),
            None,
        ]
        response = test_client.put("/api/processes/resume-all")
    assert HTTPStatus.OK == response.status_code
    assert response.json()["count"] == 3  # returns 3 because it's async
    assert "Failed to resume process" in caplog.text  # log should confirm 1 process was not resumed
    assert "Completed resuming processes" in caplog.text


@pytest.mark.parametrize(
    "oidc_user, reporter, expected_user",
    [
        (OIDCUserModel({"name": "alice"}), None, "alice"),
        (OIDCUserModel({"user_name": "alice"}), None, ""),  # without overriding OIDCUserModel, user_name has no effect
        (OIDCUserModel({"name": "alice"}), "bob", "bob"),  # reporter param has precedence over oidc user
    ],
)
def test_create_process_reporter(test_client, fastapi_app, oidc_user, reporter, expected_user):
    # given
    async def allow(_: object) -> bool:
        return True

    fake_workflow = make_workflow(
        f=lambda _: None,
        description="fake",
        initial_input_form=None,
        target=Target.CREATE,
        steps=StepList([]),
        authorize_callback=allow,
        retry_auth_callback=allow,
    )
    url_params = {"reporter": reporter} if reporter is not None else {}
    fastapi_depends = {authenticate: lambda: oidc_user}
    with (
        mock.patch("orchestrator.core.services.processes.get_workflow") as mock_get_workflow,
        mock.patch("orchestrator.core.api.api_v1.endpoints.processes.start_process") as mock_start_process,
        mock.patch.dict(fastapi_app.dependency_overrides, fastapi_depends),
    ):
        mock_get_workflow.return_value = fake_workflow
        mock_start_process.return_value = uuid.uuid4()
        # when
        response = test_client.post("/api/processes/fake_workflow", json=[], params=url_params)

    # then
    assert response.status_code == 201, response.text
    mock_start_process.assert_called()
    assert mock_start_process.mock_calls[0].kwargs["user"] == expected_user


def test_new_process_without_version(test_client, generic_subscription_1):

    response = test_client.post(
        "/api/processes/modify_note",
        json=[{"subscription_id": generic_subscription_1}, {"note": "test note"}],
    )
    assert HTTPStatus.CREATED == response.status_code
    new_version = db.session.get(SubscriptionTable, generic_subscription_1).version
    assert new_version == 3


def test_new_process_version_check(test_client, generic_subscription_1):
    version = 2

    response = test_client.post(
        "/api/processes/modify_note",
        json=[{"subscription_id": generic_subscription_1, "version": version}, {"note": "test note"}],
    )
    assert HTTPStatus.CREATED == response.status_code
    new_version = db.session.get(SubscriptionTable, generic_subscription_1).version
    assert new_version == version + 1


def test_new_process_lower_version_invalid(test_client, generic_subscription_1):
    response = test_client.post(
        "/api/processes/modify_note",
        json=[{"subscription_id": generic_subscription_1, "version": 0}, {"note": "test note"}],
    )
    assert HTTPStatus.BAD_REQUEST == response.status_code
    payload = response.json()
    assert (
        payload["validation_errors"][0]["msg"] == "Stale data: given version (0) does not match the current version (2)"
    )


def test_new_process_higher_version_invalid(test_client, generic_subscription_1):
    response = test_client.post(
        "/api/processes/modify_note",
        json=[{"subscription_id": generic_subscription_1, "version": 10}, {"note": "test note"}],
    )
    assert HTTPStatus.BAD_REQUEST == response.status_code
    payload = response.json()
    assert (
        payload["validation_errors"][0]["msg"]
        == "Stale data: given version (10) does not match the current version (2)"
    )


def test_unauthorized_to_run_process(test_client):
    async def disallow(_: AuthContext) -> bool:
        return False

    @workflow(target=Target.CREATE, authorize_callback=disallow)
    def unauthorized_workflow():
        return init >> done

    with WorkflowInstanceForTests(unauthorized_workflow, "unauthorized_workflow"):
        response = test_client.post("/api/processes/unauthorized_workflow", json=[{}])
        assert HTTPStatus.FORBIDDEN == response.status_code


@pytest.fixture
def authorize_resume_workflow():
    async def disallow(_: AuthContext) -> bool:
        return False

    async def allow(_: AuthContext) -> bool:
        return True

    class ConfirmForm(FormPage):
        confirm: bool

    @inputstep("authorized_resume", assignee=Assignee.SYSTEM, resume_auth_callback=allow, retry_auth_callback=disallow)
    def authorized_resume(state):
        user_input = yield ConfirmForm
        return user_input.model_dump()

    @inputstep("unauthorized_resume", assignee=Assignee.SYSTEM, resume_auth_callback=disallow)
    def unauthorized_resume(state):
        user_input = yield ConfirmForm
        return user_input.model_dump()

    @workflow(target=Target.CREATE, authorize_callback=allow, retry_auth_callback=disallow)
    def test_auth_workflow():
        return init >> authorized_resume >> unauthorized_resume >> done

    with WorkflowInstanceForTests(test_auth_workflow, "test_auth_workflow") as wf:
        yield wf


@pytest.fixture
def process_on_resumable_inputstep(authorize_resume_workflow):
    process_id = uuid4()
    process = ProcessTable(
        process_id=process_id,
        workflow_id=authorize_resume_workflow.workflow_id,
        last_status=ProcessStatus.SUSPENDED,
        last_step="Start",
    )
    init_step = ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={})

    db.session.add(process)
    db.session.add(init_step)
    db.session.commit()

    return process_id


@pytest.fixture
def process_on_retriable_inputstep(authorize_resume_workflow):
    process_id = uuid4()
    process = ProcessTable(
        process_id=process_id,
        workflow_id=authorize_resume_workflow.workflow_id,
        last_status=ProcessStatus.FAILED,
        last_step="authorized_resume",
    )
    init_step = ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={})
    failed_step = ProcessStepTable(process_id=process_id, name="authorized_resume", status=StepStatus.FAILED, state={})

    db.session.add(process)
    db.session.add(init_step)
    db.session.add(failed_step)
    db.session.commit()

    return process_id


@pytest.fixture
def process_on_unauthorized_resume(process_on_resumable_inputstep):
    authorize_resume_step = ProcessStepTable(
        process_id=process_on_resumable_inputstep,
        name="authorized_resume",
        status=StepStatus.SUCCESS,
        state={"confirm": True},
    )

    db.session.add(authorize_resume_step)
    db.session.commit()

    return process_on_resumable_inputstep


def test_authorized_resume_input_step(test_client, process_on_resumable_inputstep):
    response = test_client.put(f"/api/processes/{process_on_resumable_inputstep}/resume", json=[{"confirm": True}])
    assert HTTPStatus.NO_CONTENT == response.status_code


def test_unauthorized_resume_input_step_retry(test_client, process_on_retriable_inputstep):
    # The current inputstep should be allowing resumes but not retries, and should be FAILED.
    response = test_client.put(f"/api/processes/{process_on_retriable_inputstep}/resume", json=[{"confirm": True}])
    assert HTTPStatus.FORBIDDEN == response.status_code


def test_unauthorized_resume_input_step(test_client, process_on_unauthorized_resume):
    response = test_client.put(f"/api/processes/{process_on_unauthorized_resume}/resume", json=[{"confirm": True}])
    assert HTTPStatus.FORBIDDEN == response.status_code


async def _A(_: AuthContext) -> bool:
    return True


async def _B(_: AuthContext) -> bool:
    return True


async def _C(_: AuthContext) -> bool:
    return True


async def _D(_: AuthContext) -> bool:
    return True


@pytest.mark.parametrize(
    "policies, decisions",
    [
        ((None, None, None, None), (None, None)),
        ((_A, None, None, None), (_A, _A)),
        ((None, _B, None, None), (None, _B)),
        ((_A, _B, None, None), (_A, _B)),
        ((None, None, _C, None), (_C, _C)),
        ((_A, None, _C, None), (_C, _C)),
        ((None, _B, _C, None), (_C, _C)),
        ((_A, _B, _C, None), (_C, _C)),
        ((None, None, None, _D), (None, _D)),
        ((_A, None, None, _D), (_A, _D)),
        ((None, _B, None, _D), (None, _D)),
        ((_A, _B, None, _D), (_A, _D)),
        ((None, None, _C, _D), (_C, _D)),  # 4
        ((_A, None, _C, _D), (_C, _D)),
        ((None, _B, _C, _D), (_C, _D)),
        ((_A, _B, _C, _D), (_C, _D)),
    ],
)
def test_get_auth_callbacks(policies, decisions):
    @step("bar")
    def bar():
        return {}

    @step("baz")
    def baz():
        return {}

    workflow = make_workflow(
        f=lambda: {},
        description="description",
        initial_input_form=None,
        target=Target.SYSTEM,
        steps=StepList([]),
        authorize_callback=None,
        retry_auth_callback=None,
    )

    auth, retry, step_resume_auth, step_retry_auth = policies
    want_auth, want_retry = decisions
    workflow.authorize_callback = auth
    workflow.retry_auth_callback = retry

    @inputstep("foo", Target.SYSTEM, step_resume_auth, step_retry_auth)
    def foo():
        return {}

    steps = StepList([bar, foo, baz])

    got_auth, got_retry = get_auth_callbacks(steps, workflow)
    assert got_auth == want_auth
    assert got_retry == want_retry


@pytest.fixture
def process_on_await_callback(authorize_resume_workflow):
    process_id = uuid4()
    process = ProcessTable(
        process_id=process_id,
        workflow_id=authorize_resume_workflow.workflow_id,
        last_status=ProcessStatus.AWAITING_CALLBACK,
        last_step="Action step",
    )
    init_step = ProcessStepTable(
        process_id=process_id, name="Action step", status=StepStatus.SUCCESS, state={CALLBACK_TOKEN_KEY: callback_key}
    )

    db.session.add(process)
    db.session.add(init_step)
    db.session.commit()

    return process_id


@mock.patch("orchestrator.core.services.tasks.get_celery_task")
@mock.patch("orchestrator.core.db")
@mock.patch.object(app_settings, "EXECUTOR", "celery")
def test_continue_awaiting_process_endpoint(mock_db, mock_get_celery_task, test_client, process_on_await_callback):
    trigger_task = mock.MagicMock()
    trigger_task.delay.get.return_value = uuid4()
    mock_get_celery_task.return_value = trigger_task

    fake_result = mock.MagicMock()
    fake_result.last_status = "AWAIT_CALLBACK"
    mock_db.session.execute.return_value.scalar_one_or_none.return_value = fake_result

    response = test_client.post(
        f"/api/processes/{process_on_await_callback}/callback/{callback_key}", json={"callback_response": True}
    )
    assert response.status_code == HTTPStatus.OK
    mock_get_celery_task.assert_called_once_with(RESUME_WORKFLOW)


def test_continue_awaiting_process_endpoint_wrong_process_status(test_client, process_on_resumable_inputstep):
    response = test_client.post(
        f"/api/processes/{process_on_resumable_inputstep}/callback/{callback_key}", json={"callback_response": True}
    )
    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json() == {
        "detail": "This process is not in an awaiting state.",
        "status": 409,
        "title": "Conflict",
    }


@pytest.fixture
def authorize_step_group_retry_workflow():
    async def disallow(_: AuthContext) -> bool:
        return False

    async def allow(_: AuthContext) -> bool:
        return True

    steps = StepList([])
    authorized_retry = step_group("authorized_retry", steps, retry_auth_callback=allow)
    unauthorized_retry = step_group("unauthorized_retry", steps, retry_auth_callback=disallow)

    # Default retry is disallow so we can test that authorized_retry overrides this.
    @workflow(target=Target.CREATE, retry_auth_callback=disallow)
    def test_step_group_workflow():
        return init >> authorized_retry >> unauthorized_retry >> done

    with WorkflowInstanceForTests(test_step_group_workflow, "test_step_group_workflow") as wf:
        yield wf


@pytest.fixture
def process_on_retriable_step_group(authorize_step_group_retry_workflow):
    """A process stuck on a failed step group that CAN be retried."""
    process_id = uuid4()
    process = ProcessTable(
        process_id=process_id,
        workflow_id=authorize_step_group_retry_workflow.workflow_id,
        last_status=ProcessStatus.FAILED,
        last_step="authorized_retry",
    )
    init_step = ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={})
    failed_step = ProcessStepTable(process_id=process_id, name="authorized_retry", status=StepStatus.FAILED, state={})

    db.session.add(process)
    db.session.add(init_step)
    db.session.add(failed_step)
    db.session.commit()

    return process_id


@pytest.fixture
def process_on_unretriable_step_group(authorize_step_group_retry_workflow):
    """A process stuck on a failed step group that CANNOT be retried."""
    process_id = uuid4()
    process = ProcessTable(
        process_id=process_id,
        workflow_id=authorize_step_group_retry_workflow.workflow_id,
        last_status=ProcessStatus.FAILED,
        last_step="unauthorized_retry",
    )
    init_step = ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={})
    success_step = ProcessStepTable(process_id=process_id, name="authorized_retry", status=StepStatus.SUCCESS, state={})
    failed_step = ProcessStepTable(process_id=process_id, name="unauthorized_retry", status=StepStatus.FAILED, state={})

    db.session.add(process)
    db.session.add(init_step)
    db.session.add(success_step)
    db.session.add(failed_step)
    db.session.commit()

    return process_id


def test_authorized_step_group_retry(test_client, process_on_retriable_step_group):
    response = test_client.put(f"/api/processes/{process_on_retriable_step_group}/resume", json=[{"confirm": True}])
    assert HTTPStatus.NO_CONTENT == response.status_code


def test_unauthorized_step_group_retry(test_client, process_on_unretriable_step_group):
    response = test_client.put(f"/api/processes/{process_on_unretriable_step_group}/resume", json=[{"confirm": True}])
    assert HTTPStatus.FORBIDDEN == response.status_code


@pytest.fixture
def authorize_step_retry_workflow():
    async def disallow(_: AuthContext) -> bool:
        return False

    async def allow(_: AuthContext) -> bool:
        return True

    @step("authorized_retry", retry_auth_callback=allow)
    def authorized_retry(state):
        return

    @step("unauthorized_retry", retry_auth_callback=disallow)
    def unauthorized_retry(state):
        return

    # Default retry is disallow so we can test that authorized_retry overrides this.
    @workflow(target=Target.CREATE, retry_auth_callback=disallow)
    def test_step_group_workflow():
        return init >> authorized_retry >> unauthorized_retry >> done

    with WorkflowInstanceForTests(test_step_group_workflow, "test_step_group_workflow") as wf:
        yield wf


@pytest.fixture
def process_on_retriable_step(authorize_step_retry_workflow):
    """A process stuck on a failed step group that CAN be retried."""
    process_id = uuid4()
    process = ProcessTable(
        process_id=process_id,
        workflow_id=authorize_step_retry_workflow.workflow_id,
        last_status=ProcessStatus.FAILED,
        last_step="authorized_retry",
    )
    init_step = ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={})
    failed_step = ProcessStepTable(process_id=process_id, name="authorized_retry", status=StepStatus.FAILED, state={})

    db.session.add(process)
    db.session.add(init_step)
    db.session.add(failed_step)
    db.session.commit()

    return process_id


@pytest.fixture
def process_on_unretriable_step(authorize_step_retry_workflow):
    """A process stuck on a failed step group that CANNOT be retried."""
    process_id = uuid4()
    process = ProcessTable(
        process_id=process_id,
        workflow_id=authorize_step_retry_workflow.workflow_id,
        last_status=ProcessStatus.FAILED,
        last_step="unauthorized_retry",
    )
    init_step = ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={})
    success_step = ProcessStepTable(process_id=process_id, name="authorized_retry", status=StepStatus.SUCCESS, state={})
    failed_step = ProcessStepTable(process_id=process_id, name="unauthorized_retry", status=StepStatus.FAILED, state={})

    db.session.add(process)
    db.session.add(init_step)
    db.session.add(success_step)
    db.session.add(failed_step)
    db.session.commit()

    return process_id


def test_authorized_step_retry(test_client, process_on_retriable_step):
    response = test_client.put(f"/api/processes/{process_on_retriable_step}/resume", json={})
    assert HTTPStatus.NO_CONTENT == response.status_code


def test_unauthorized_step_retry(test_client, process_on_unretriable_step):
    response = test_client.put(f"/api/processes/{process_on_unretriable_step}/resume", json={})
    assert HTTPStatus.FORBIDDEN == response.status_code


@pytest.fixture
def authorize_retrystep_retry_workflow():
    async def disallow(_: AuthContext) -> bool:
        return False

    async def allow(_: AuthContext) -> bool:
        return True

    @retrystep("authorized_retry", retry_auth_callback=allow)
    def authorized_retry(state):
        return

    @retrystep("unauthorized_retry", retry_auth_callback=disallow)
    def unauthorized_retry(state):
        return

    # Default retry is disallow so we can test that authorized_retry overrides this.
    @workflow(target=Target.CREATE, retry_auth_callback=disallow)
    def test_step_group_workflow():
        return init >> authorized_retry >> unauthorized_retry >> done

    with WorkflowInstanceForTests(test_step_group_workflow, "test_step_group_workflow") as wf:
        yield wf


@pytest.fixture
def process_on_retriable_retrystep(authorize_retrystep_retry_workflow):
    """A process stuck on a failed retrystep that CAN be retried."""
    process_id = uuid4()
    process = ProcessTable(
        process_id=process_id,
        workflow_id=authorize_retrystep_retry_workflow.workflow_id,
        last_status=ProcessStatus.FAILED,
        last_step="authorized_retry",
    )
    init_step = ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={})
    failed_step = ProcessStepTable(process_id=process_id, name="authorized_retry", status=StepStatus.FAILED, state={})

    db.session.add(process)
    db.session.add(init_step)
    db.session.add(failed_step)
    db.session.commit()

    return process_id


@pytest.fixture
def process_on_unretriable_retrystep(authorize_retrystep_retry_workflow):
    """A process stuck on a failed retrystep that CANNOT be retried."""
    process_id = uuid4()
    process = ProcessTable(
        process_id=process_id,
        workflow_id=authorize_retrystep_retry_workflow.workflow_id,
        last_status=ProcessStatus.FAILED,
        last_step="unauthorized_retry",
    )
    init_step = ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={})
    success_step = ProcessStepTable(process_id=process_id, name="authorized_retry", status=StepStatus.SUCCESS, state={})
    failed_step = ProcessStepTable(process_id=process_id, name="unauthorized_retry", status=StepStatus.FAILED, state={})

    db.session.add(process)
    db.session.add(init_step)
    db.session.add(success_step)
    db.session.add(failed_step)
    db.session.commit()

    return process_id


def test_authorized_retrystep_retry(test_client, process_on_retriable_retrystep):
    response = test_client.put(f"/api/processes/{process_on_retriable_retrystep}/resume", json={})
    assert HTTPStatus.NO_CONTENT == response.status_code


def test_unauthorized_retrystep_retry(test_client, process_on_unretriable_retrystep):
    response = test_client.put(f"/api/processes/{process_on_unretriable_retrystep}/resume", json={})
    assert HTTPStatus.FORBIDDEN == response.status_code


@pytest.fixture
def fastapi_app_for_auth_callbacks(fastapi_app):
    """Reset auth callbacks after each fixture use.

    Fixture fastapi_app has scope "session", so its cleanup won't run between tests.
    This wraps the session fixture with a per-test fixture to ensure these callbacks are reset.
    """
    yield fastapi_app
    # Clear internal RBAC settings
    fastapi_app.register_internal_authorize_callback(None)
    fastapi_app.register_internal_retry_auth_callback(None)


def test_internal_authorize_callback(test_client, fastapi_app_for_auth_callbacks):
    """Test RBAC callbacks can restrict access to internal workflows."""

    async def disallow(_: AuthContext) -> bool:
        return False

    with mock.patch("orchestrator.core.api.api_v1.endpoints.processes.start_process") as mock_start_process:
        # Just return a bogus UUID instead of actually starting a process.
        mock_start_process.return_value = uuid4()

        # Test that we succeed in the default case (no authorizer)
        response = test_client.post("/api/processes/task_clean_up_tasks", json=[{}])
        assert HTTPStatus.CREATED == response.status_code

        # Test that disallow now blocks us
        fastapi_app_for_auth_callbacks.register_internal_authorize_callback(disallow)
        response = test_client.post("/api/processes/task_clean_up_tasks", json=[{}])
        assert HTTPStatus.FORBIDDEN == response.status_code


@pytest.fixture
def internal_process_on_retry_step():
    """A task_clean_up_tasks process stuck on a failed step."""
    # Don't know the UUID of task_clean_up_tasks at test time, so we temporarily register a copy of it.
    with WorkflowInstanceForTests(task_clean_up_tasks, "task_clean_up_tasks_again") as wf:
        process_id = uuid4()
        process = ProcessTable(
            process_id=process_id,
            workflow_id=wf.workflow_id,
            last_status=ProcessStatus.FAILED,
            last_step="remove_tasks",
        )
        init_step = ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={})
        failed_step = ProcessStepTable(process_id=process_id, name="remove_tasks", status=StepStatus.FAILED, state={})

        db.session.add(process)
        db.session.add(init_step)
        db.session.add(failed_step)
        db.session.commit()

        # Yield, not return, since we need the workflow to persist for the duration of the test.
        yield process_id


def test_internal_retry_auth_callback(test_client, fastapi_app_for_auth_callbacks, internal_process_on_retry_step):
    """Test that RBAC callbacks can manage access to retrying internal workflows."""

    async def disallow(_: AuthContext) -> bool:
        return False

    async def allow(_: AuthContext) -> bool:
        return True

    with mock.patch("orchestrator.core.api.api_v1.endpoints.processes.start_process") as mock_start_process:
        # Just return a bogus UUID instead of actually starting a process.
        mock_start_process.return_value = uuid4()

        # Start with disallow. This should block us.
        fastapi_app_for_auth_callbacks.register_internal_retry_auth_callback(disallow)
        response = test_client.put(f"/api/processes/{internal_process_on_retry_step}/resume", json={})
        assert HTTPStatus.FORBIDDEN == response.status_code

        # Update to allow. This should succeed.
        fastapi_app_for_auth_callbacks.register_internal_retry_auth_callback(allow)
        response = test_client.put(f"/api/processes/{internal_process_on_retry_step}/resume", json={})
        assert HTTPStatus.NO_CONTENT == response.status_code


# ---------------------------------------------------------------------------
# resolve_user_name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reporter, user_attrs, expected",
    [
        # reporter takes precedence over everything
        ("reporter_name", {"name": "alice"}, "reporter_name"),
        # no reporter → use resolved_user.name when present
        (None, {"name": "alice"}, "alice"),
        # no reporter, no name on user → fall back to user_name (empty string for base OIDCUserModel)
        (None, {"user_name": "bob"}, ""),
        # no reporter, no resolved_user → SYSTEM_USER
        (None, None, "SYSTEM"),
    ],
)
def test_resolve_user_name(reporter, user_attrs, expected):
    from orchestrator.core.api.api_v1.endpoints.processes import resolve_user_name

    resolved_user = OIDCUserModel(user_attrs) if user_attrs is not None else None
    result = resolve_user_name(reporter=reporter, resolved_user=resolved_user)
    assert result == expected


# ---------------------------------------------------------------------------
# status_counts endpoint
# ---------------------------------------------------------------------------


def test_status_counts_empty_db(test_client):
    """GET /processes/status-counts returns empty dicts when no processes exist."""
    response = test_client.get("/api/processes/status-counts")
    assert response.status_code == HTTPStatus.OK
    body = response.json()
    assert body == {"process_counts": {}, "task_counts": {}}


def test_status_counts_with_processes(test_client, mocked_processes):
    """GET /processes/status-counts aggregates counts for processes and tasks separately."""
    response = test_client.get("/api/processes/status-counts")
    assert response.status_code == HTTPStatus.OK
    assert response.json() == snapshot(
        {
            "process_counts": {"failed": 1, "completed": 2, "suspended": 1, "resumed": 1},
            "task_counts": {"completed": 1, "suspended": 1, "resumed": 1, "running": 1},
        }
    )


# ---------------------------------------------------------------------------
# check_global_lock – direct function call raises HTTPException on lock
# ---------------------------------------------------------------------------


def test_check_global_lock_raises_when_locked():
    """check_global_lock() must raise a 503 HTTPException when engine is locked."""
    from orchestrator.core.api.api_v1.endpoints.processes import check_global_lock

    engine_settings_mock = mock.MagicMock()
    engine_settings_mock.global_lock = True

    with (
        mock.patch(
            "orchestrator.core.api.api_v1.endpoints.processes.get_engine_settings_table",
            return_value=engine_settings_mock,
        ),
        pytest.raises(Exception) as exc_info,
    ):
        check_global_lock()

    assert exc_info.value.status_code == HTTPStatus.SERVICE_UNAVAILABLE


def test_check_global_lock_does_not_raise_when_unlocked():
    """check_global_lock() must not raise when the engine is not locked."""
    from orchestrator.core.api.api_v1.endpoints.processes import check_global_lock

    engine_settings_mock = mock.MagicMock()
    engine_settings_mock.global_lock = False

    with mock.patch(
        "orchestrator.core.api.api_v1.endpoints.processes.get_engine_settings_table",
        return_value=engine_settings_mock,
    ):
        # Should complete without raising.
        check_global_lock()


def test_check_global_lock_via_endpoint_returns_503(test_client, test_workflow):
    """Posting to a process endpoint when the engine is locked returns 503."""
    engine_settings = get_engine_settings_table()
    engine_settings.global_lock = True
    db.session.flush()

    response = test_client.post(f"/api/processes/{test_workflow.name}", json=[{}])
    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE


# ---------------------------------------------------------------------------
# _calculate_processes_crc32_checksum
# ---------------------------------------------------------------------------


def test_calculate_processes_crc32_checksum_empty_list():
    """An empty list must produce a checksum of 0 (initial value, no iterations)."""
    from orchestrator.core.api.api_v1.endpoints.processes import _calculate_processes_crc32_checksum

    assert _calculate_processes_crc32_checksum([]) == 0


def test_calculate_processes_crc32_checksum_deterministic(started_process):
    """The same list of processes always produces the same checksum."""
    from orchestrator.core.api.api_v1.endpoints.processes import _calculate_processes_crc32_checksum

    process = db.session.get(ProcessTable, started_process)
    assert process is not None

    first = _calculate_processes_crc32_checksum([process])
    second = _calculate_processes_crc32_checksum([process])
    assert first == second
    assert isinstance(first, int)


def test_calculate_processes_crc32_checksum_differs_for_different_inputs(started_process, test_workflow):
    """Different process lists produce different checksums."""
    from uuid import uuid4 as _uuid4

    from orchestrator.core.api.api_v1.endpoints.processes import _calculate_processes_crc32_checksum

    process_a = db.session.get(ProcessTable, started_process)
    assert process_a is not None

    # Create a second independent process so the two lists differ.
    process_id_b = _uuid4()
    process_b = ProcessTable(
        process_id=process_id_b,
        workflow_id=test_workflow.workflow_id,
        last_status=ProcessStatus.COMPLETED if hasattr(ProcessStatus, "COMPLETED") else ProcessStatus.SUSPENDED,
    )
    db.session.add(process_b)
    db.session.flush()

    checksum_a = _calculate_processes_crc32_checksum([process_a])
    checksum_b = _calculate_processes_crc32_checksum([process_b])
    assert checksum_a != checksum_b


# ---------------------------------------------------------------------------
# processes_filterable – ETag / If-None-Match cache behaviour
# ---------------------------------------------------------------------------


def test_processes_filterable_etag_header_present(test_client, started_process):
    """GET /processes/ must return an ETag response header."""
    response = test_client.get("/api/processes/")
    assert response.status_code == HTTPStatus.OK
    assert "etag" in response.headers


def test_processes_filterable_if_none_match_returns_304(test_client, started_process):
    """When If-None-Match matches the current ETag the server returns 304."""
    first = test_client.get("/api/processes/")
    assert first.status_code == HTTPStatus.OK

    etag_header = first.headers["etag"]
    # The ETag header value is W/"<hex>" – extract just the hex part for If-None-Match.
    entity_tag = etag_header.lstrip('W/"').rstrip('"')

    second = test_client.get("/api/processes/", headers={"If-None-Match": entity_tag})
    assert second.status_code == HTTPStatus.NOT_MODIFIED


def test_processes_filterable_stale_if_none_match_returns_200(test_client, started_process):
    """When If-None-Match does not match, the server returns 200 with a fresh body."""
    response = test_client.get("/api/processes/", headers={"If-None-Match": "0xdeadbeef"})
    assert response.status_code == HTTPStatus.OK


# ---------------------------------------------------------------------------
# processes_filterable – invalid filter args
# ---------------------------------------------------------------------------


def test_processes_filterable_odd_filter_args_returns_400(test_client):
    """An odd number of filter arguments must return 400 Bad Request."""
    response = test_client.get("/api/processes/?filter=lastStatus")
    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_processes_filterable_empty_filter_param_ignored(test_client):
    """An empty filter= query param is treated as absent (falsy string → no filtering) and returns 200."""
    # The source does: filter.split(",") if filter else None — empty string is falsy, so _filter stays None.
    response = test_client.get("/api/processes/?filter=")
    assert response.status_code == HTTPStatus.OK


# ---------------------------------------------------------------------------
# get_steps_to_evaluate_for_rbac
# ---------------------------------------------------------------------------


def test_get_steps_to_evaluate_for_rbac_empty_log():
    """When pstat.log is empty, all workflow steps are returned."""
    from orchestrator.core.api.api_v1.endpoints.processes import get_steps_to_evaluate_for_rbac

    @step("step_a")
    def step_a():
        return {}

    @step("step_b")
    def step_b():
        return {}

    wf = make_workflow(
        f=lambda: {},
        description="test",
        initial_input_form=None,
        target=Target.SYSTEM,
        steps=StepList([step_a, step_b]),
        authorize_callback=None,
        retry_auth_callback=None,
    )

    from orchestrator.core.workflow import ProcessStat

    pstat = ProcessStat(
        process_id=uuid4(),
        workflow=wf,
        state={},
        log=StepList([]),  # empty log → no remaining steps
        current_user="SYSTEM",
    )

    result = get_steps_to_evaluate_for_rbac(pstat)
    # With empty log the function returns pstat.workflow.steps unchanged.
    assert list(result) == list(wf.steps)


def test_get_steps_to_evaluate_for_rbac_with_remaining_steps():
    """When pstat.log has remaining steps, result is past steps + first remaining step."""
    from orchestrator.core.api.api_v1.endpoints.processes import get_steps_to_evaluate_for_rbac

    @step("step_x")
    def step_x():
        return {}

    @step("step_y")
    def step_y():
        return {}

    @step("step_z")
    def step_z():
        return {}

    wf = make_workflow(
        f=lambda: {},
        description="test",
        initial_input_form=None,
        target=Target.SYSTEM,
        steps=StepList([step_x, step_y, step_z]),
        authorize_callback=None,
        retry_auth_callback=None,
    )

    from orchestrator.core.workflow import ProcessStat

    # Simulate that step_z is still remaining (step_x and step_y are done).
    remaining = StepList([step_z])
    pstat = ProcessStat(
        process_id=uuid4(),
        workflow=wf,
        state={},
        log=remaining,
        current_user="SYSTEM",
    )

    result = get_steps_to_evaluate_for_rbac(pstat)
    result_names = [s.name for s in result]
    # past steps (all but last 1) = [step_x, step_y], then first of remaining = step_z
    assert result_names == ["step_x", "step_y", "step_z"]


@pytest.mark.usefixtures("committing_db_session")
def test_patch_process_add_note(test_client, started_process):
    response = test_client.patch(f"/api/processes/{started_process}", json={"note": "A Test Note"})
    assert HTTPStatus.OK == response.status_code
    process = response.json()
    assert process["note"] == "A Test Note"


@pytest.mark.usefixtures("committing_db_session")
def test_patch_process_remove_note(test_client, started_process):
    with db.scoped_session():
        process_table = _get_process(started_process)
        process_table.note = "REMOVE THIS NOTE"
        db.session.add(process_table)
        db.session.commit()

    response = test_client.patch(f"/api/processes/{started_process}", json={"note": None})
    process = response.json()
    assert process["note"] is None

    with db.scoped_session():
        process_table = _get_process(started_process)
        assert process_table.note is None


@pytest.mark.usefixtures("committing_db_session")
def test_patch_process_update_note(test_client, started_process):
    with db.scoped_session():
        process_table = _get_process(started_process)
        process_table.note = "ORIGINAL NOTE"
        db.session.add(process_table)
        db.session.commit()

    response = test_client.patch(f"/api/processes/{started_process}", json={"note": "CHANGED"})
    process = response.json()
    assert process["note"] == "CHANGED"

    with db.scoped_session():
        process_table = _get_process(started_process)
        assert process_table.note == "CHANGED"


def _process_column(process_id, column):
    return db.session.scalar(select(column).where(ProcessTable.process_id == process_id))


@pytest.mark.usefixtures("committing_db_session")
@pytest.mark.parametrize("note", ["bulk note", None])
def test_bulk_note(test_client, mocked_processes_resumeall, note):
    process_ids = mocked_processes_resumeall[:2]
    response = test_client.post(
        "/api/processes/bulk", json={"action": "note", "process_ids": [str(pid) for pid in process_ids], "note": note}
    )

    assert HTTPStatus.OK == response.status_code
    assert response.json()["count"] == 2
    assert [_process_column(pid, ProcessTable.note) for pid in process_ids] == [note, note]


def test_bulk_delete(test_client, mocked_processes_resumeall):
    process_ids = [mocked_processes_resumeall[0], mocked_processes_resumeall[2]]
    response = test_client.post(
        "/api/processes/bulk", json={"action": "delete", "process_ids": [str(pid) for pid in process_ids]}
    )

    assert HTTPStatus.OK == response.status_code
    assert response.json()["count"] == 2
    assert [_process_column(pid, ProcessTable.process_id) for pid in process_ids] == [None, None]


@pytest.mark.parametrize("action", ["note", "delete"])
def test_bulk_action_does_not_read_step_history(test_client, mocked_processes_resumeall, action):
    process_ids = [str(pid) for pid in mocked_processes_resumeall[:3]]
    payload = {"action": action, "process_ids": process_ids}
    if action == "note":
        payload["note"] = "Bulk note"

    step_selects = []

    def record_step_selects(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and re.search(
            r'\b(?:FROM|JOIN)\s+(?:(?:[\w$]+|"(?:[^"]|"")+")\s*\.\s*)?'
            r'(?:"process_steps"|process_steps(?![\w$]))(?!\s*\.)',
            statement,
            re.IGNORECASE,
        ):
            step_selects.append(statement)

    engine = db.engine
    event.listen(engine, "before_cursor_execute", record_step_selects)
    try:
        # Measure the bulk handler separately from search indexing.
        with mock.patch("orchestrator.core.api.api_v1.endpoints.processes.run_indexing_for_entity"):
            response = test_client.post("/api/processes/bulk", json=payload)
    finally:
        event.remove(engine, "before_cursor_execute", record_step_selects)

    assert response.status_code == HTTPStatus.OK
    assert response.json()["count"] == len(process_ids)
    assert not step_selects, f"Unexpected step history queries: {step_selects}"


@pytest.mark.usefixtures("committing_db_session")
def test_bulk_delete_removes_only_the_deleted_processes_from_search_index(test_client, mocked_processes_resumeall):
    deleted_ids = {mocked_processes_resumeall[0], mocked_processes_resumeall[2]}
    kept_id = mocked_processes_resumeall[1]
    all_ids = deleted_ids | {kept_id}
    db.session.commit()
    [run_indexing_for_entity(EntityType.PROCESS, str(pid)) for pid in all_ids]
    assert _indexed_entity_ids(all_ids) == all_ids

    response = test_client.post(
        "/api/processes/bulk", json={"action": "delete", "process_ids": [str(pid) for pid in deleted_ids]}
    )

    assert HTTPStatus.OK == response.status_code
    assert _indexed_entity_ids(all_ids) == {kept_id}


def test_bulk_abort(test_client, mocked_processes_resumeall):
    process_ids = mocked_processes_resumeall[:2]
    response = test_client.post(
        "/api/processes/bulk", json={"action": "abort", "process_ids": [str(pid) for pid in process_ids]}
    )

    assert HTTPStatus.OK == response.status_code
    assert response.json()["count"] == 2
    assert [_process_column(pid, ProcessTable.last_status) for pid in process_ids] == [ProcessStatus.ABORTED] * 2


def test_bulk_resume(test_client, process_on_retriable_step):
    response = test_client.post(
        "/api/processes/bulk", json={"action": "resume", "process_ids": [str(process_on_retriable_step)]}
    )

    assert HTTPStatus.OK == response.status_code
    assert response.json()["count"] == 1
    assert _process_column(process_on_retriable_step, ProcessTable.last_status) == ProcessStatus.COMPLETED


def test_bulk_resume_unauthorized(test_client, process_on_retriable_step, process_on_unretriable_step):
    response = test_client.post(
        "/api/processes/bulk",
        json={"action": "resume", "process_ids": [str(process_on_retriable_step), str(process_on_unretriable_step)]},
    )

    assert HTTPStatus.CONFLICT == response.status_code
    assert f"{process_on_unretriable_step}: User is not authorized to retry step" in response.json()["detail"]
    assert _process_column(process_on_retriable_step, ProcessTable.last_status) == ProcessStatus.FAILED


def test_bulk_resume_already_in_progress(test_client, mocked_processes_resumeall):
    process_id = mocked_processes_resumeall[0]
    with mock.patch(
        "orchestrator.core.api.api_v1.endpoints.processes._async_resume_processes",
        new=mock.AsyncMock(return_value=False),
    ):
        response = test_client.post("/api/processes/bulk", json={"action": "resume", "process_ids": [str(process_id)]})

    assert HTTPStatus.CONFLICT == response.status_code
    assert _process_column(process_id, ProcessTable.last_status) == ProcessStatus.API_UNAVAILABLE


@pytest.mark.parametrize(
    "action, invalid_index",
    [
        pytest.param("resume", 1, id="resume-suspended"),
        pytest.param("resume", 2, id="resume-completed"),
        pytest.param("abort", 2, id="abort-completed"),
        pytest.param("delete", 7, id="delete-workflow"),
    ],
)
def test_bulk_rejects_whole_request(test_client, mocked_processes_resumeall, action, invalid_index):
    valid_id, invalid_id = mocked_processes_resumeall[0], mocked_processes_resumeall[invalid_index]
    statuses_before = [_process_column(pid, ProcessTable.last_status) for pid in (valid_id, invalid_id)]

    response = test_client.post(
        "/api/processes/bulk", json={"action": action, "process_ids": [str(valid_id), str(invalid_id)]}
    )

    assert HTTPStatus.CONFLICT == response.status_code
    assert str(invalid_id) in response.json()["detail"]
    assert str(valid_id) not in response.json()["detail"]
    assert [_process_column(pid, ProcessTable.last_status) for pid in (valid_id, invalid_id)] == statuses_before


def test_bulk_unknown_process(test_client, started_process):
    unknown_id = uuid4()
    response = test_client.post(
        "/api/processes/bulk", json={"action": "abort", "process_ids": [str(started_process), str(unknown_id)]}
    )

    assert HTTPStatus.NOT_FOUND == response.status_code
    assert str(unknown_id) in response.json()["detail"]
    assert _process_column(started_process, ProcessTable.last_status) == ProcessStatus.SUSPENDED


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"action": "note", "process_ids": [str(uuid4())]}, id="note-missing"),
        pytest.param({"action": "abort", "process_ids": []}, id="no-processes"),
        pytest.param({"action": "abort", "process_ids": [str(uuid4()) for _ in range(1001)]}, id="too-many-processes"),
        pytest.param({"action": "restart", "process_ids": [str(uuid4())]}, id="unknown-action"),
    ],
)
def test_bulk_invalid_body(test_client, body):
    response = test_client.post("/api/processes/bulk", json=body)
    assert HTTPStatus.UNPROCESSABLE_ENTITY == response.status_code


def test_bulk_resume_engine_locked(test_client, mocked_processes_resumeall):
    get_engine_settings_table().global_lock = True
    db.session.flush()

    response = test_client.post(
        "/api/processes/bulk", json={"action": "resume", "process_ids": [str(mocked_processes_resumeall[0])]}
    )

    assert HTTPStatus.SERVICE_UNAVAILABLE == response.status_code
