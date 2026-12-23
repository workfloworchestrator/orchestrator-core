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

import asyncio
from http import HTTPStatus
from threading import Event
from unittest import mock
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from pydantic_i18n import PydanticI18n
from sqlalchemy import select

from orchestrator.core.api.error_handling import ProblemDetailException
from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db import ProcessStepTable, ProcessSubscriptionTable, ProcessTable, db
from orchestrator.core.db.database import transactional
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.domain.base import SubscriptionModel
from orchestrator.core.services.executors.threadpool import thread_start_process
from orchestrator.core.services.processes import (
    RESUME_WORKFLOW_REMOVED_ERROR_MSG,
    SYSTEM_USER,
    _async_resume_processes,
    _db_create_process,
    _db_log_process_ex,
    _db_log_step,
    _get_process,
    _get_running_processes,
    _run_process_async,
    create_process,
    load_process,
    marshall_processes,
    resume_process,
    resume_snapshot,
    safe_logstep,
    start_process,
)
from orchestrator.core.services.settings import generate_engine_settings_schema, get_engine_settings_table
from orchestrator.core.settings import app_settings
from orchestrator.core.targets import Target
from orchestrator.core.testing import WorkflowInstanceForTests, run_workflow, store_workflow
from orchestrator.core.utils.errors import ApiException, error_state_to_dict
from orchestrator.core.workflow import (
    Abort,
    BranchKind,
    Complete,
    Failed,
    ProcessStat,
    ProcessStatus,
    Skipped,
    StepImportance,
    StepList,
    StepStatus,
    Success,
    Suspend,
    Waiting,
    begin,
    done,
    init,
    inputstep,
    make_step_function,
    make_workflow,
    step,
    step_group,
    workflow,
)
from orchestrator.core.workflows.removed_workflow import removed_workflow
from pydantic_forms.core import FormPage
from pydantic_forms.core.translations import translations
from pydantic_forms.exceptions import FormValidationError
from test.integration_tests.conftest import wait_for_running_jobs_count
from test.integration_tests.fixtures.workflows import initial_input_form, step1, step2


def _workflow_test_fn():
    pass


def _get_process_steps(process_id, *, order_by=None):
    stmt = select(ProcessStepTable).filter_by(process_id=process_id)
    if order_by is not None:
        stmt = stmt.order_by(order_by)
    return db.session.scalars(stmt).all()


@pytest.fixture
def simple_workflow():
    wf = make_workflow(_workflow_test_fn, "wf description", None, Target.SYSTEM, StepList())
    wf.name = "wf name"
    return store_workflow(wf)


def test_db_create_process(simple_workflow):
    process_id = uuid4()
    pstat = ProcessStat(process_id, simple_workflow, None, None, current_user="user")

    _db_create_process(pstat)

    process = db.session.get(ProcessTable, process_id)
    assert process
    assert process.workflow.name == "wf name"
    assert process.is_task


def test_process_log_db_step_success(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    state_data = {"foo": "bar"}
    state = Success(state_data)

    result = _db_log_step(pstat, step, state)
    assert not result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "success"
    assert psteps[0].process_id == process_id
    assert psteps[0].state == state_data
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.RUNNING
    assert p.last_step == "step"
    assert p.failed_reason is None
    assert p.assignee == Assignee.KLANTSUPPORT

    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    result = _db_log_step(pstat, step, state)
    assert not result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 2
    assert psteps[1].status == "success"
    assert psteps[1].process_id == process_id
    assert psteps[1].state == state_data
    assert psteps[1].created_by == "user"
    assert p.last_status == ProcessStatus.RUNNING
    assert p.last_step == "step"
    assert p.failed_reason is None
    assert p.assignee == Assignee.KLANTSUPPORT


def test_db_log_step_strips_subscription_models_inside_transactional(
    simple_workflow, generic_product_type_1, generic_subscription_1
):
    """_db_log_step must return plain-dict state; live SubscriptionModel instances must be serialized out."""
    _, GenericProductOne = generic_product_type_1
    subscription = GenericProductOne.from_subscription(generic_subscription_1)
    assert isinstance(subscription, SubscriptionModel)  # sanity check on the fixture chain

    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    state = Success({"subscription": subscription})

    with transactional(db, MagicMock()):
        result = _db_log_step(pstat, step, state)

    returned = result.unwrap()
    assert "subscription" in returned
    assert not isinstance(returned["subscription"], SubscriptionModel), (
        "_db_log_step returned state still containing a live SubscriptionModel; "
        "the next step's inject_args._get_sub_id() will raise AssertionError."
    )


@mock.patch("orchestrator.core.services.executors.threadpool._run_process_async")
def test_thread_start_process_does_not_leak_open_transaction(mock_run_async, simple_workflow):
    """thread_start_process must not leave the empty-scope session with an open transaction after returning.

    retrieve_input_state issues a SELECT that, with psycopg3 autobegin, opens a
    transaction; without an explicit commit/rollback the connection becomes
    idle-in-transaction (visible in pg_stat_activity). It must therefore run
    inside a transactional() context that closes the transaction before
    thread_start_process returns to the caller (typically a Celery worker).
    """
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    # Build a minimal in-memory workflow function. The workflow is never executed
    # because we mock _run_process_async; we only need a non-removed_workflow value
    # for the early branch in thread_start_process and for ProcessStat construction.
    wf = make_workflow(_workflow_test_fn, "wf description", None, Target.SYSTEM, StepList())
    wf.name = "wf name"
    pstat = ProcessStat(
        process_id=process_id,
        workflow=wf,
        state=Success({}),
        log=StepList(),
        current_user="user",
    )

    assert not db.session.in_transaction(), "precondition: clean session"

    thread_start_process(pstat, user="user")

    assert not db.session.in_transaction(), (
        "thread_start_process left an open transaction on db.session - "
        "retrieve_input_state ran outside transactional() context."
    )


def test_process_log_db_step_skipped(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    state_data = {"foo": "bar"}
    state = Skipped(state_data)

    result = _db_log_step(pstat, step, state)
    assert not result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "skipped"
    assert psteps[0].process_id == process_id
    assert psteps[0].state == state_data
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.RUNNING
    assert p.last_step == "step"
    assert p.failed_reason is None
    assert p.assignee == Assignee.KLANTSUPPORT

    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    result = _db_log_step(pstat, step, state)
    assert not result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 2
    assert psteps[1].status == "skipped"
    assert psteps[1].process_id == process_id
    assert psteps[1].state == state_data
    assert psteps[1].created_by == "user"
    assert p.last_status == ProcessStatus.RUNNING
    assert p.last_step == "step"
    assert p.failed_reason is None
    assert p.assignee == Assignee.KLANTSUPPORT


def test_process_log_db_step_suspend(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    state_data = {"foo": "bar"}
    state = Suspend(state_data)

    result = _db_log_step(pstat, step, state)
    assert not result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "suspend"
    assert psteps[0].process_id == process_id
    assert psteps[0].state == state_data
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.SUSPENDED
    assert p.last_step == "step"
    assert p.failed_reason is None
    assert p.assignee == Assignee.KLANTSUPPORT

    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    result = _db_log_step(pstat, step, state)
    assert not result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 2
    assert psteps[1].status == "suspend"
    assert psteps[1].process_id == process_id
    assert psteps[1].state == state_data
    assert psteps[1].created_by == "user"
    assert p.last_status == ProcessStatus.SUSPENDED
    assert p.last_step == "step"
    assert p.failed_reason is None
    assert p.assignee == Assignee.KLANTSUPPORT


def test_process_log_db_step_waiting(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    state_data = "expected failure"
    state = Waiting(error_state_to_dict(Exception(state_data)))

    result = _db_log_step(pstat, step, state)
    assert result.iswaiting()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "waiting"
    assert psteps[0].process_id == process_id
    assert psteps[0].state["error"] == state_data
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.WAITING
    assert p.last_step == "step"
    assert p.failed_reason == state_data
    assert p.assignee == Assignee.KLANTSUPPORT

    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    result = _db_log_step(pstat, step, state)
    assert result.iswaiting()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "waiting"
    assert psteps[0].process_id == process_id
    pstep_state = psteps[0].state
    assert len(pstep_state["completed_at"]) == 1
    del pstep_state["completed_at"]
    assert pstep_state == {"class": "Exception", "error": state_data, "retries": 1}
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.WAITING
    assert p.last_step == "step"
    assert p.failed_reason == state_data
    assert p.assignee == Assignee.KLANTSUPPORT


def test_process_log_db_step_failed(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.SYSTEM)

    state_data = Exception("Hard failure")
    state = Failed(state_data)

    result = _db_log_step(pstat, step, state.on_failed(error_state_to_dict))
    assert result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "failed"
    assert psteps[0].process_id == process_id
    saved_state = error_state_to_dict(state_data)
    saved_state.pop("traceback")
    assert psteps[0].state == saved_state
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.FAILED
    assert p.last_step == "step"
    assert p.failed_reason == "Hard failure"
    assert p.assignee == Assignee.SYSTEM

    step = make_step_function(lambda: None, "step", None, Assignee.SYSTEM)
    result = _db_log_step(pstat, step, state.on_failed(error_state_to_dict))
    assert result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "failed"
    assert psteps[0].process_id == process_id
    pstep_state = psteps[0].state
    assert len(pstep_state["completed_at"]) == 1
    del pstep_state["completed_at"]
    del pstep_state["class"]
    assert pstep_state == {"error": "Hard failure", "retries": 1}
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.FAILED
    assert p.last_step == "step"
    assert p.failed_reason == "Hard failure"
    assert p.assignee == Assignee.SYSTEM


def test_process_log_db_step_assertion_failed(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
        is_task=True,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)

    state_data = AssertionError("Assertion failure")
    state = Failed(state_data)

    result = _db_log_step(pstat, step, state.on_failed(error_state_to_dict))
    assert result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "failed"
    assert psteps[0].process_id == process_id
    saved_state = error_state_to_dict(state_data)
    saved_state.pop("traceback")
    assert psteps[0].state == saved_state
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.FAILED
    assert p.last_step == "step"
    assert p.failed_reason == "Assertion failure"
    assert p.assignee == Assignee.KLANTSUPPORT

    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    result = _db_log_step(pstat, step, state.on_failed(error_state_to_dict))
    assert result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "failed"
    assert psteps[0].process_id == process_id
    pstep_state = psteps[0].state
    assert len(pstep_state["completed_at"]) == 1
    del pstep_state["completed_at"]
    del pstep_state["class"]
    assert pstep_state == {"error": "Assertion failure", "retries": 1}
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.FAILED
    assert p.last_step == "step"
    assert p.failed_reason == "Assertion failure"
    assert p.assignee == Assignee.KLANTSUPPORT


def test_process_log_db_step_api_failed(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
        is_task=True,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)

    state_data = ApiException(HTTPStatus.BAD_GATEWAY, "API failure")
    state = Failed(state_data)

    result = _db_log_step(pstat, step, state.on_failed(error_state_to_dict))
    assert result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "failed"
    assert psteps[0].process_id == process_id
    saved_state = error_state_to_dict(state_data)
    saved_state.pop("traceback")
    assert psteps[0].state == saved_state
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.API_UNAVAILABLE
    assert p.last_step == "step"
    assert p.failed_reason == "API failure"
    assert p.assignee == Assignee.KLANTSUPPORT

    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    result = _db_log_step(pstat, step, state.on_failed(error_state_to_dict))
    assert result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "failed"
    assert psteps[0].process_id == process_id
    pstep_state = psteps[0].state
    assert len(pstep_state["completed_at"]) == 1
    del pstep_state["completed_at"]
    del pstep_state["class"]
    assert pstep_state == {
        "error": "API failure",
        "retries": 1,
        "headers": "",
        "status_code": HTTPStatus.BAD_GATEWAY,
        "body": None,
    }
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.API_UNAVAILABLE
    assert p.last_step == "step"
    assert p.failed_reason == "API failure"
    assert p.assignee == Assignee.KLANTSUPPORT


def test_process_log_db_step_abort(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.NOC)
    state_data = {"foo": "bar"}
    state = Abort(state_data)

    result = _db_log_step(pstat, step, state)
    assert not result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "abort"
    assert psteps[0].process_id == process_id
    assert psteps[0].state == state_data
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.ABORTED
    assert p.last_step == "step"
    assert p.failed_reason is None
    assert p.assignee == Assignee.NOC

    step = make_step_function(lambda: None, "step", None, Assignee.NOC)
    result = _db_log_step(pstat, step, state)
    assert not result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 2
    assert psteps[1].status == "abort"
    assert psteps[1].process_id == process_id
    assert psteps[1].state == state_data
    assert psteps[1].created_by == "user"
    assert p.last_status == ProcessStatus.ABORTED
    assert p.last_step == "step"
    assert p.failed_reason is None
    assert p.assignee == Assignee.NOC


def test_process_log_db_step_complete(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.NOC)
    state_data = {"foo": "bar"}
    state = Complete(state_data)

    result = _db_log_step(pstat, step, state)
    assert not result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 1
    assert psteps[0].status == "complete"
    assert psteps[0].process_id == process_id
    assert psteps[0].state == state_data
    assert psteps[0].created_by == "user"
    assert p.last_status == ProcessStatus.COMPLETED
    assert p.last_step == "step"
    assert p.failed_reason is None
    assert p.assignee == Assignee.NOC

    step = make_step_function(lambda: None, "step", None, Assignee.NOC)
    result = _db_log_step(pstat, step, state)
    assert not result.isfailed()

    psteps = _get_process_steps(p.process_id)

    assert len(psteps) == 2
    assert psteps[1].status == "complete"
    assert psteps[1].process_id == process_id
    assert psteps[1].state == state_data
    assert psteps[1].created_by == "user"
    assert p.last_status == ProcessStatus.COMPLETED
    assert p.last_step == "step"
    assert p.failed_reason is None
    assert p.assignee == Assignee.NOC


@pytest.fixture
def process_with_subscription(simple_workflow, generic_subscription_1):
    """A CREATED process linked to a single existing subscription."""
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.add(ProcessSubscriptionTable(process_id=process_id, subscription_id=generic_subscription_1))
    db.session.commit()
    return process_id, generic_subscription_1


def test_run_process_async_broadcasts_after_status_commit(simple_workflow):
    """The final workflow broadcast must see the committed terminal process status.

    The websocket broadcast path opens a fresh DB scope to decide whether subscription caches
    should be invalidated. If the callback runs before commit, that scope still sees RUNNING and
    skips the terminal invalidation, leaving the UI with a stale running status.
    """
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.RUNNING,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    observed_statuses = []

    def broadcast_func(broadcast_process_id):
        with db.database_scope():
            process = db.session.get_one(ProcessTable, broadcast_process_id)
            observed_statuses.append(process.last_status)

    def run_func():
        process = db.session.get_one(ProcessTable, process_id)
        process.last_status = ProcessStatus.COMPLETED
        return Complete({"foo": "bar"})

    _run_process_async(process_id, run_func, broadcast_func=broadcast_func)

    assert observed_statuses == [ProcessStatus.COMPLETED]


def test_run_process_async_swallows_final_broadcast_exception(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.RUNNING,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    def run_func():
        process = db.session.get_one(ProcessTable, process_id)
        process.last_status = ProcessStatus.COMPLETED
        return Complete({"foo": "bar"})

    _run_process_async(process_id, run_func, broadcast_func=MagicMock(side_effect=RuntimeError("websocket failed")))


@pytest.mark.parametrize(
    "terminal_status",
    [
        pytest.param(ProcessStatus.FAILED, id="failed"),
        pytest.param(ProcessStatus.ABORTED, id="aborted"),
        pytest.param(ProcessStatus.COMPLETED, id="completed"),
        pytest.param(ProcessStatus.INCONSISTENT_DATA, id="inconsistent-data"),
        pytest.param(ProcessStatus.API_UNAVAILABLE, id="api-unavailable"),
    ],
)
@pytest.mark.asyncio
async def test_broadcast_process_update_async_invalidates_subscription_cache_on_terminal_status(
    terminal_status, process_with_subscription
):
    """broadcast_process_update_to_websocket_async invalidates subscription caches for terminal statuses.

    Every in-step cache invalidation (`unsync`/`resync`) runs while the process is still
    RUNNING, so the cache never reflects the terminal status. The broadcast function re-issues
    the invalidation when a process reaches a terminal status to avoid a stale UI.
    """
    from orchestrator.core.websocket import broadcast_process_update_to_websocket_async

    process_id, subscription_id = process_with_subscription
    process = db.session.get_one(ProcessTable, process_id)
    process.last_status = terminal_status
    db.session.commit()

    with (
        mock.patch("orchestrator.core.websocket.websocket_manager") as mock_wsm,
        mock.patch("orchestrator.core.websocket.invalidate_subscription_cache_by_id") as mock_invalidate,
    ):
        mock_wsm.enabled = True
        mock_wsm.broadcast_data = mock.AsyncMock()
        mock_invalidate.return_value = None

        await broadcast_process_update_to_websocket_async(process_id)

    mock_invalidate.assert_called_once()
    (called_subscription_id,) = mock_invalidate.call_args.args
    assert str(called_subscription_id) == str(subscription_id)


@pytest.mark.parametrize(
    "non_terminal_status",
    [
        pytest.param(ProcessStatus.RUNNING, id="running"),
        pytest.param(ProcessStatus.SUSPENDED, id="suspended"),
        pytest.param(ProcessStatus.WAITING, id="waiting"),
    ],
)
@pytest.mark.asyncio
async def test_broadcast_process_update_async_does_not_invalidate_subscription_cache_on_non_terminal_status(
    non_terminal_status, process_with_subscription
):
    """Do not invalidate subscription caches for non-terminal statuses.

    A running, suspended, or waiting process has not reached its final status yet, so there
    is nothing terminal to reflect — invalidating here would only add cache churn mid-workflow.
    """
    from orchestrator.core.websocket import broadcast_process_update_to_websocket_async

    process_id, _ = process_with_subscription
    process = db.session.get_one(ProcessTable, process_id)
    process.last_status = non_terminal_status
    db.session.commit()

    with (
        mock.patch("orchestrator.core.websocket.websocket_manager") as mock_wsm,
        mock.patch("orchestrator.core.websocket.invalidate_subscription_cache_by_id") as mock_invalidate,
    ):
        mock_wsm.enabled = True
        mock_wsm.broadcast_data = mock.AsyncMock()

        await broadcast_process_update_to_websocket_async(process_id)

    mock_invalidate.assert_not_called()


def test_process_log_db_step_no_process_id(simple_workflow):
    process_id = uuid4()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.NOC)
    state_data = {"foo": "bar"}
    state = Complete(state_data)

    with pytest.raises(ValueError) as exc_info:
        _db_log_step(pstat, step, state)
    assert f"Failed to write step to process: process with PID {process_id} not found" in str(exc_info.value)


def test_process_log_db_step_deduplication(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")

    step1 = make_step_function(lambda: None, "step1", None, Assignee.SYSTEM)
    step2 = make_step_function(lambda: None, "step2", None, Assignee.SYSTEM)
    error_state_data = {"error": "Soft failure"}
    _db_log_step(pstat, step1, Failed(error_state_data))
    _db_log_step(pstat, step2, Failed(error_state_data))
    _db_log_step(pstat, step1, Failed(error_state_data))
    _db_log_step(pstat, step1, Success({}))
    _db_log_step(pstat, step1, Failed(error_state_data))

    psteps = _get_process_steps(p.process_id, order_by=ProcessStepTable.completed_at.asc())

    assert psteps[0].name == "step1"
    assert psteps[0].status == "failed"
    assert psteps[0].state == error_state_data
    assert psteps[0].created_by == "user"

    assert psteps[1].name == "step2"
    assert psteps[1].status == "failed"
    assert psteps[1].state == error_state_data
    assert psteps[1].created_by == "user"

    assert psteps[2].name == "step1"
    assert psteps[2].status == "failed"
    assert psteps[2].state == error_state_data
    assert psteps[2].created_by == "user"

    assert psteps[3].name == "step1"
    assert psteps[3].status == "success"
    assert psteps[3].state == {}
    assert psteps[3].created_by == "user"

    assert psteps[4].name == "step1"
    assert psteps[4].status == "failed"
    assert psteps[4].state == error_state_data
    assert psteps[4].created_by == "user"

    assert len(psteps) == 5

    assert p.last_status == ProcessStatus.FAILED
    assert p.last_step == "step1"
    assert p.failed_reason == "Soft failure"
    assert p.assignee == Assignee.SYSTEM


def test_failure_of_a_step_group_that_replaces_its_row_in_progress_is_a_first_failure_not_a_retry(simple_workflow):
    """The row of the group was a success before the failure replaced it: the failure is compared with that row."""
    process_id = uuid4()
    db.session.add(
        ProcessTable(
            process_id=process_id,
            workflow_id=simple_workflow.workflow_id,
            last_status=ProcessStatus.CREATED,
            created_by=SYSTEM_USER,
        )
    )
    db.session.commit()
    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    group = step_group("Group", begin >> step("g1")(dict))
    error_state = {"error": "Commit failed"}
    _db_log_step(pstat, group, Success({"__step_name_override": "Group", "__step_group": "Group", "__sub_step": "x"}))

    # when the group fails on the row of its Enter sub-step
    _db_log_step(pstat, group, Failed(error_state))

    # then
    psteps = _get_process_steps(process_id)
    assert [(row.name, row.status, row.state) for row in psteps] == [("Group", "failed", error_state)]

    # when the same failure is saved again
    _db_log_step(pstat, group, Failed(error_state))

    # then that is a retry of the failed row
    psteps = _get_process_steps(process_id)
    assert len(psteps) == 1
    assert psteps[0].state["retries"] == 1
    assert len(psteps[0].state["completed_at"]) == 1


def test_repeated_failure_that_replaces_the_last_state_keeps_its_retry_history_and_takes_the_new_importance(
    simple_workflow,
):
    process_id = uuid4()
    db.session.add(
        ProcessTable(
            process_id=process_id,
            workflow_id=simple_workflow.workflow_id,
            last_status=ProcessStatus.CREATED,
            created_by=SYSTEM_USER,
        )
    )
    db.session.commit()
    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    failing_step = make_step_function(lambda: None, "step", None, Assignee.SYSTEM)
    error_state = {"error": "Soft failure"}
    _db_log_step(pstat, failing_step, Failed(error_state))

    # when
    _db_log_step(
        pstat,
        failing_step,
        Failed(error_state | {"__replace_last_state": True, "__step_importance_override": StepImportance.HIGH}),
    )

    # then
    psteps = _get_process_steps(process_id)
    assert len(psteps) == 1
    assert psteps[0].importance == StepImportance.HIGH
    assert psteps[0].state["retries"] == 1
    assert len(psteps[0].state["completed_at"]) == 1


def test_safe_logstep(simple_workflow):
    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.KLANTSUPPORT)
    state_data = {"not_serializable": object()}
    state = Complete(state_data)

    with mock.patch("orchestrator.core.services.processes._db_log_step", spec=_db_log_step) as mock__db_log_step:
        mock__db_log_step.side_effect = [
            Exception("Failed to commit because of json serializable failure"),
            mock.sentinel.result,
        ]
        result = safe_logstep(pstat, step, state)

        assert result == mock.sentinel.result
        mock__db_log_step.assert_has_calls(
            [
                mock.call(
                    pstat,
                    step,
                    state,
                    None,  # broadcast_func, which is None for in-memory broadcasting
                ),
                mock.call(
                    pstat,
                    step,
                    Failed(
                        {
                            "class": "Exception",
                            "error": "Failed to commit because of json serializable failure",
                            "traceback": mock.ANY,
                        }
                    ),
                    None,  # broadcast_func, which is None for in-memory broadcasting
                ),
            ]
        )


def test_safe_logstep_critical_failure():
    process_id = uuid4()

    # Skip storing the actual process to let `_db_log_step` fail

    pstat = ProcessStat(process_id, None, None, None, current_user="user")
    step = make_step_function(lambda: None, "step", None, Assignee.NOC)
    state_data = {"not_serializable": object()}
    state = Complete(state_data)

    with mock.patch(  # Mock just to be able to spy on calls
        "orchestrator.core.services.processes._db_log_step", spec=_db_log_step, side_effect=_db_log_step
    ) as mock__db_log_step:
        with pytest.raises(ValueError) as e:
            result = safe_logstep(pstat, step, state)

            assert result == mock.sentinel.result

            mock__db_log_step.assert_has_calls(
                [
                    mock.call(pstat, step, state),
                    mock.call(
                        pstat,
                        step,
                        Failed(
                            {
                                "class": "Exception",
                                "error": f"Failed to write step to process: process with PID {process_id} not found",
                                "traceback": mock.ANY,
                            }
                        ),
                    ),
                ]
            )

        assert f"Failed to write step to process: process with PID {process_id} not found" in str(e.value)


@mock.patch("orchestrator.core.services.processes._get_process")
@mock.patch("orchestrator.core.services.processes.resume_process")
def test_async_resume_processes(mock_resume_process, mock_get_process, caplog):
    """Test that _async_resume_process() rejects running processes and handles failures."""
    processes = [
        mock.Mock(spec=ProcessTable()),
        mock.Mock(spec=ProcessTable()),
        mock.Mock(spec=ProcessTable()),
        mock.Mock(spec=ProcessTable()),
    ]
    processes[0].process_id, processes[0].last_status = 123, ProcessStatus.RUNNING
    processes[1].process_id, processes[1].last_status = 124, ProcessStatus.FAILED
    processes[2].process_id, processes[2].last_status = 125, ProcessStatus.API_UNAVAILABLE
    processes[3].process_id, processes[3].last_status = 126, ProcessStatus.RESUMED

    for process in processes:
        process.steps = []

    # get_process() should be called 4 times
    mock_get_process.side_effect = processes

    # resume_process() should be called 2 times for the non-running / non-resumed processes; let 1 call fail
    mock_resume_process.side_effect = [None, ValueError(RESUME_WORKFLOW_REMOVED_ERROR_MSG)]

    # Don't set app_settings.TESTING=False because we want to await the result
    authorized = {process.process_id: resume_snapshot(process) for process in processes}
    asyncio.run(_async_resume_processes(processes, "testusername", authorized))

    assert len(mock_get_process.mock_calls) == 4
    assert len(mock_resume_process.mock_calls) == 2
    assert "Cannot resume a running process" in caplog.text  # process_id 123 should not be resumed
    assert "Cannot resume a resumed process" in caplog.text  # process_id 126 should not be resumed
    assert "Failed to resume process" in caplog.text  # process_id 125 should fail
    assert "Completed resuming processes" in caplog.text


def test_db_log_process_ex(simple_workflow):
    process_id = uuid4()

    # No exceptions!
    _db_log_process_ex(process_id, ValueError())

    # Now with existing process
    p = ProcessTable(
        process_id=process_id,
        workflow_id=simple_workflow.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
    )
    db.session.add(p)
    db.session.commit()

    _db_log_process_ex(process_id, ValueError())

    assert p.last_status == "failed"


def test_run_process_async_success(monkeypatch):
    process_id = uuid4()
    event = Event()

    def run_func():
        # Block until the test sets the event (bounded so a failed test cannot hang the interpreter);
        # a fixed wait(1) can finish before the count is observed on a busy runner (#2039).
        return Success(event.wait(30))

    # Disable Testing setting since we want to run async
    monkeypatch.setattr(app_settings, "TESTING", False)
    _run_process_async(process_id, run_func)

    wait_for_running_jobs_count(expected=1)
    assert generate_engine_settings_schema(get_engine_settings_table()).running_processes == 1

    event.set()

    wait_for_running_jobs_count(expected=0)
    assert generate_engine_settings_schema(get_engine_settings_table()).running_processes == 0


@mock.patch("orchestrator.core.services.processes._db_log_process_ex")
def test_run_process_async_exception(mock_db_log_process_ex, monkeypatch):
    process_id = uuid4()
    event = Event()

    def run_func():
        event.wait(30)
        raise ValueError("Failed")

    # Disable Testing setting since we want to run async
    monkeypatch.setattr(app_settings, "TESTING", False)
    _run_process_async(process_id, run_func)

    wait_for_running_jobs_count(expected=1)
    assert generate_engine_settings_schema(get_engine_settings_table()).running_processes == 1

    event.set()

    wait_for_running_jobs_count(expected=0)
    assert generate_engine_settings_schema(get_engine_settings_table()).running_processes == 0

    mock_db_log_process_ex.assert_called_once_with(process_id, mock.ANY)
    assert repr(mock_db_log_process_ex.call_args[0][1]) == "ValueError('Failed')"


@mock.patch("orchestrator.core.services.executors.threadpool.db")
@mock.patch("orchestrator.core.services.processes._get_process")
@mock.patch("orchestrator.core.services.executors.threadpool.retrieve_input_state")
@mock.patch("orchestrator.core.services.processes.store_input_state")
@mock.patch(
    "orchestrator.core.services.executors.threadpool._run_process_async", return_value=(mock.sentinel.process_id)
)
@mock.patch("orchestrator.core.services.processes._db_create_process")
@mock.patch("orchestrator.core.services.processes.post_form")
@mock.patch("orchestrator.core.services.processes.get_workflow")
def test_start_process(
    mock_get_workflow,
    mock_post_form,
    mock_db_create_process,
    mock_run_process_async,
    mock_store_input_state,
    mock_retrieve_input_state,
    mock_get_process,
    mock_db,
):
    @step("test step")
    def test_step():
        pass

    wf = make_workflow(lambda: None, "description", None, Target.SYSTEM, [test_step])
    wf.name = "name"
    mock_get_workflow.return_value = wf

    mock_post_form.return_value = {"a": 1}
    mock_get_process.return_value = MagicMock(spec=ProcessTable)
    mock_db.return_value = MagicMock(session=MagicMock())

    result = start_process(mock.sentinel.wf_name, [{"a": 2}], mock.sentinel.user)

    initial_state = {
        "a": 1,
        "process_id": mock.ANY,
        "reporter": mock.sentinel.user,
        "workflow_name": mock.sentinel.wf_name,
        "workflow_target": Target.SYSTEM,
    }
    mock_store_input_state.assert_called_once_with(mock.ANY, initial_state, "initial_state")
    mock_retrieve_input_state.assert_called_once_with(mock.ANY, "initial_state", False)
    pstat = mock_db_create_process.call_args[0][0]
    assert result == mock.sentinel.process_id
    assert pstat.current_user == mock.sentinel.user
    assert pstat.state.status == StepStatus.SUCCESS
    assert pstat.workflow == wf
    assert pstat.state.unwrap() == {
        "process_id": mock.ANY,
        "reporter": mock.sentinel.user,
        "workflow_name": mock.sentinel.wf_name,
        "workflow_target": Target.SYSTEM,
        "a": 1,
    }
    assert pstat.log == [test_step]
    mock_post_form.assert_called_once_with(
        mock.ANY,
        {
            "process_id": mock.ANY,
            "reporter": mock.sentinel.user,
            "workflow_name": mock.sentinel.wf_name,
            "workflow_target": Target.SYSTEM,
        },
        [{"a": 2}],
    )
    assert mock_get_workflow.call_count == 1


@mock.patch("orchestrator.core.services.processes.post_form")
@mock.patch("orchestrator.core.services.processes.get_workflow")
def test_start_process_form_error(mock_get_workflow, mock_post_form):
    @step("test step")
    def test_step():
        pass

    wf = make_workflow(lambda: None, "description", None, Target.SYSTEM, [test_step])
    wf.name = "name"
    mock_get_workflow.return_value = wf

    class MockEmptyValidationError:
        def errors(self):
            return []

    tr = PydanticI18n(translations)
    mock_post_form.side_effect = FormValidationError("", MockEmptyValidationError(), tr=tr)

    with pytest.raises(FormValidationError):
        start_process(mock.sentinel.wf_name, None, mock.sentinel.user)
    mock_post_form.assert_called_once_with(
        mock.ANY,
        {
            "process_id": mock.ANY,
            "reporter": mock.sentinel.user,
            "workflow_name": mock.sentinel.wf_name,
            "workflow_target": Target.SYSTEM,
        },
        [{}],
    )


@mock.patch("orchestrator.core.services.processes.get_workflow")
def test_start_process_workflow_removed(mock_get_workflow):
    mock_get_workflow.return_value = None

    with pytest.raises(ProblemDetailException, match=r"Workflow does not exist"):
        start_process(mock.sentinel.wf_name, None, mock.sentinel.user)


@mock.patch("orchestrator.core.services.processes.post_form")
@mock.patch("orchestrator.core.services.processes.load_process")
@mock.patch("orchestrator.core.services.processes.store_input_state")
@mock.patch("orchestrator.core.services.processes.get_execution_context")
def test_resume_process(mock_get_execution_context, mock_store_input_state, mock_load_process, mock_post_form):
    wf = workflow()(lambda: init >> step1 >> step2)
    process_id = uuid4()
    state = Waiting({"steps": [1]})
    pstat = ProcessStat(process_id, wf, state, wf.steps[1:], current_user="user")
    process = ProcessTable(
        process_id=process_id,
        workflow_id=uuid4(),
        last_status=ProcessStatus.SUSPENDED,
        created_by=SYSTEM_USER,
    )
    user_input = {"a": 5}

    mock_load_process.return_value = pstat
    mock_post_form.return_value = user_input

    resume_fn = MagicMock()
    mock_get_execution_context.return_value = {"resume": resume_fn}

    process_id = resume_process(process, user_inputs=[user_input], user=mock.sentinel.user)

    mock_post_form.assert_called_once_with(
        mock.ANY,
        state.unwrap(),
        user_inputs=[{"a": 5}],
    )
    mock_store_input_state.assert_called_once_with(mock.ANY, user_input, "user_input")
    resume_fn.assert_called_once_with(process, user=mock.sentinel.user, broadcast_func=None)


@mock.patch("orchestrator.core.services.processes.post_form")
@mock.patch("orchestrator.core.services.processes.load_process")
def test_resume_process_form_error(mock_load_process, mock_post_form):
    wf = workflow()(lambda: init >> step1 >> step2)
    process_id = uuid4()
    state = Waiting({"steps": [1]})
    pstat = ProcessStat(process_id, wf, state, wf.steps[1:], current_user="user")
    process = ProcessTable(
        process_id=process_id,
        workflow_id=uuid4(),
        last_status=ProcessStatus.SUSPENDED,
        created_by=SYSTEM_USER,
    )

    mock_load_process.return_value = pstat

    class MockEmptyValidationError:
        def errors(self):
            return []

    tr = PydanticI18n(translations)
    mock_post_form.side_effect = FormValidationError("", MockEmptyValidationError(), tr=tr)

    with pytest.raises(FormValidationError):
        resume_process(process, user_inputs=None, user=mock.sentinel.user)

    mock_post_form.assert_called_once_with(
        mock.ANY,
        state.unwrap(),
        user_inputs=[{}],
    )


@mock.patch("orchestrator.core.services.processes.load_process")
def test_resume_process_workflow_removed(mock_load_process):
    pstat = MagicMock(spec=ProcessStat)
    pstat.workflow = removed_workflow

    process = MagicMock(spec=ProcessTable)
    process.last_status = ProcessStatus.SUSPENDED
    mock_load_process.return_value = pstat

    with pytest.raises(ValueError, match=RESUME_WORKFLOW_REMOVED_ERROR_MSG):
        resume_process(process, user_inputs=None, user=mock.sentinel.user)


def get_step_names(process):
    return [fn.name for fn in process.log]


@pytest.mark.parametrize(
    "num_steps_finished,step_names",
    [
        (0, (["Start", "Step 1", "Done"], ["Start", "Step 1", "Step 2", "Done"], ["Start", "Done"])),
        (1, (["Step 1", "Done"], ["Step 1", "Step 2", "Done"], ["Done"])),
        (2, (["Done"], ["Step 2", "Done"], [])),  # WF with step removed is missing last step
        (3, ([], [], [])),  # WF is complete
    ],
)
def test_load_process_with_altered_steps(num_steps_finished, step_names):
    workflow_decorator = workflow(initial_input_form=initial_input_form)

    # Run original workflow with 3 steps
    workflow_1 = workflow_decorator(lambda: init >> step1 >> done)
    with WorkflowInstanceForTests(workflow_1, "test_wf"):
        _, p_stat, steps = run_workflow("test_wf", [{"test_field": "test"}])
        process_table = db.session.get_one(ProcessTable, p_stat.process_id)

        for step_fn, wf_process in steps[:num_steps_finished]:
            process_table.steps.append(
                ProcessStepTable(
                    process_id=p_stat.process_id, name=step_fn.name, status=wf_process.status, state=wf_process.unwrap()
                )
            )

        process = load_process(process_table)
        assert get_step_names(process) == step_names[0]

    # Load process for workflow with step added at the end
    workflow_2 = workflow_decorator(lambda: init >> step1 >> step2 >> done)
    with WorkflowInstanceForTests(workflow_2, "test_wf"):
        process = load_process(process_table)
        assert get_step_names(process) == step_names[1]

    # Load process for workflow with step removed at the end
    workflow_3 = workflow_decorator(lambda: init >> done)
    with WorkflowInstanceForTests(workflow_3, "test_wf"):
        process = load_process(process_table)
        assert get_step_names(process) == step_names[2]


def run_sync(process_id, fn):
    fn()
    return process_id


@mock.patch("orchestrator.core.services.processes._run_process_async")
def test_start_process_full_happy_flow(mock_run_process_async, sample_workflow):
    mock_run_process_async.side_effect = run_sync
    with mock.patch.object(db.session, "rollback"):
        with WorkflowInstanceForTests(sample_workflow, "sample_workflow"):
            process_id = start_process("sample_workflow", user_inputs=[{"test_field": "test input"}])
            process = _get_process(process_id)
            print(process.steps)
            assert process.last_status == ProcessStatus.COMPLETED


@mock.patch("orchestrator.core.services.processes._run_process_async")
def test_resume_process_full_happy_flow(mock_run_process_async, sample_workflow_with_suspend):
    mock_run_process_async.side_effect = run_sync
    with mock.patch.object(db.session, "rollback"):
        with WorkflowInstanceForTests(sample_workflow_with_suspend, "sample_workflow"):
            process_id = start_process("sample_workflow", user_inputs=[{"test_field": "test input"}])
            process = _get_process(process_id)
            assert process.last_status == ProcessStatus.SUSPENDED
            resume_process(process, user_inputs=[{"test_field_2": "test input 2"}])
            process = _get_process(process_id)
            assert process.last_status == ProcessStatus.COMPLETED


@step("Read the initial state")
def _read_initial_state(process_id, test_field):
    return {"read_process_id": process_id, "read_test_field": test_field}


@mock.patch("orchestrator.core.services.executors.threadpool._run_process_async")
def test_retrying_a_process_whose_first_step_failed_resumes_with_the_initial_state(mock_run_process_async):
    # A failed step stores only its error, so no step holds the state the process started with.
    mock_run_process_async.side_effect = lambda process_id, fn, **_: run_sync(process_id, fn)
    read_initial_state_workflow = workflow(initial_input_form=initial_input_form)(
        lambda: init >> _read_initial_state >> done
    )
    with mock.patch.object(db.session, "rollback"):
        with WorkflowInstanceForTests(read_initial_state_workflow, "read_initial_state_workflow"):
            process_id = create_process("read_initial_state_workflow", [{"test_field": "test input"}]).process_id
            db.session.add(
                ProcessStepTable(
                    process_id=process_id,
                    name="Start",
                    status=StepStatus.FAILED,
                    state=error_state_to_dict(Exception("Database unreachable")),
                )
            )
            process = _get_process(process_id)
            process.last_status = ProcessStatus.FAILED

            resume_process(process)

            process = _get_process(process_id)
            assert process.last_status == ProcessStatus.COMPLETED
            assert process.steps[-1].state["read_process_id"] == str(process_id)
            assert process.steps[-1].state["read_test_field"] == "test input"


@inputstep("Confirm", assignee=Assignee.SYSTEM)
def _confirm(test_field):
    class ConfirmForm(FormPage):
        confirmed: bool

    user_input = yield ConfirmForm
    return user_input.model_dump()


@mock.patch("orchestrator.core.services.executors.threadpool._run_process_async")
def test_retrying_a_first_input_step_that_failed_posts_its_form_on_the_initial_state(mock_run_process_async):
    # The form of the input step reads `test_field`, which only the initial state holds.
    mock_run_process_async.side_effect = lambda process_id, fn, **_: run_sync(process_id, fn)
    confirm_workflow = workflow(initial_input_form=initial_input_form)(lambda: begin >> _confirm >> done)
    with mock.patch.object(db.session, "rollback"):
        with WorkflowInstanceForTests(confirm_workflow, "confirm_workflow"):
            process_id = create_process("confirm_workflow", [{"test_field": "test input"}]).process_id
            db.session.add(
                ProcessStepTable(
                    process_id=process_id,
                    name="Confirm",
                    status=StepStatus.FAILED,
                    state=error_state_to_dict(Exception("Database unreachable")),
                )
            )
            process = _get_process(process_id)
            process.last_status = ProcessStatus.FAILED

            resume_process(process, user_inputs=[{"confirmed": True}])

            process = _get_process(process_id)
            assert process.steps[-1].state["process_id"] == str(process_id)
            assert process.steps[-1].state["test_field"] == "test input"


FORM_INPUT = {"test_field": "test input"}
STEP_STATE = {"saved_by": "step"}
STEP_ERROR = {"error": "Database unreachable"}


@pytest.mark.parametrize(
    ("step_history", "expected_state"),
    [
        pytest.param([], FORM_INPUT, id="no-step-ran-uses-initial-state"),
        pytest.param([(StepStatus.FAILED, STEP_ERROR)], FORM_INPUT, id="first-step-failed-uses-initial-state"),
        pytest.param([(StepStatus.SUSPEND, STEP_STATE)], STEP_STATE, id="first-step-suspended-uses-step-state"),
        pytest.param(
            [(StepStatus.SUCCESS, STEP_STATE), (StepStatus.FAILED, STEP_ERROR)],
            STEP_STATE,
            id="second-step-failed-uses-first-step-state",
        ),
    ],
)
def test_load_process_uses_the_initial_state_only_when_no_step_saved_a_state(step_history, expected_state):
    read_initial_state_workflow = workflow(initial_input_form=initial_input_form)(
        lambda: init >> _read_initial_state >> done
    )
    with WorkflowInstanceForTests(read_initial_state_workflow, "read_initial_state_workflow"):
        process_id = create_process("read_initial_state_workflow", [FORM_INPUT]).process_id
        for step_name, (status, saved_state) in zip(["Start", "Read the initial state"], step_history):
            db.session.add(ProcessStepTable(process_id=process_id, name=step_name, status=status, state=saved_state))
            db.session.flush()

        loaded_state = load_process(_get_process(process_id)).state.unwrap()

        # The initial state also holds generated keys, such as the process id: compare only the keys of this test.
        compared_keys = FORM_INPUT.keys() | STEP_STATE.keys()
        assert {key: value for key, value in loaded_state.items() if key in compared_keys} == expected_state


def test_load_process_whose_first_parallel_step_failed_ignores_its_branch_rows():
    # Successful branch rows do not hold the state of the process, so they must not stand in for the initial state.
    read_initial_state_workflow = workflow(initial_input_form=initial_input_form)(
        lambda: init >> _read_initial_state >> done
    )
    with WorkflowInstanceForTests(read_initial_state_workflow, "read_initial_state_workflow"):
        process_id = create_process("read_initial_state_workflow", [{"test_field": "test input"}]).process_id
        fork = ProcessStepTable(
            process_id=process_id,
            name="Parallel",
            status=StepStatus.FAILED,
            state=error_state_to_dict(Exception("Branch failed")),
            branch_kind=BranchKind.PARALLEL,
            branch_count=1,
        )
        branch_start = ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={})
        db.session.add_all([fork, branch_start])
        db.session.flush()
        db.session.add(
            ProcessStepRelationTable(
                parent_step_id=fork.step_id, child_step_id=branch_start.step_id, order_id=0, branch_index=0
            )
        )

        state = load_process(_get_process(process_id)).state.unwrap()

        assert state["process_id"] == str(process_id)
        assert state["test_field"] == "test input"


def _running_process_whose_latest_step_is(workflow_id, name: str, status: StepStatus, **columns) -> ProcessTable:
    """Return a `running` process whose latest step of the main log is ``name``, with ``status`` and ``columns``."""
    process = ProcessTable(
        process_id=uuid4(), workflow_id=workflow_id, last_status=ProcessStatus.RUNNING, created_by=SYSTEM_USER
    )
    db.session.add(process)
    db.session.flush()
    db.session.add_all(
        [
            ProcessStepTable(process_id=process.process_id, name="earlier", status=StepStatus.SUCCESS, state={}),
            ProcessStepTable(process_id=process.process_id, name=name, status=status, state={}, **columns),
        ]
    )
    db.session.commit()
    return process


@pytest.mark.parametrize(
    ("latest_step_status", "columns", "resumed"),
    [
        pytest.param(StepStatus.SUCCESS, {}, True, id="plain-step"),
        pytest.param(StepStatus.WAITING, {}, True, id="plain-waiting-step"),
        pytest.param(
            StepStatus.WAITING, {"branch_kind": BranchKind.PARALLEL, "branch_count": 2}, False, id="waiting-fork"
        ),
        pytest.param(
            StepStatus.SUCCESS, {"branch_kind": BranchKind.PARALLEL, "branch_count": 2}, True, id="resolved-fork"
        ),
        pytest.param(
            StepStatus.FAILED, {"branch_kind": BranchKind.PARALLEL, "branch_count": 2}, True, id="failed-fork"
        ),
    ],
)
def test_unpausing_the_engine_leaves_a_parent_that_is_dispatching_its_branches_alone(
    simple_workflow, latest_step_status, columns, resumed
):
    """A running process whose latest step is a fork row that waits is not resumed: its parent is still dispatching.

    Its parent has not saved the parallel step yet, so the process is `running`. Resuming it would run the parallel
    group a second time next to that parent.
    """
    process = _running_process_whose_latest_step_is(simple_workflow.workflow_id, "step", latest_step_status, **columns)
    engine_settings = get_engine_settings_table()
    engine_settings.global_lock = True
    db.session.commit()

    # when
    with mock.patch("orchestrator.core.services.processes.resume_process") as resume:
        marshall_processes(engine_settings, new_global_lock=False)

    # then
    assert [call.args[0].process_id for call in resume.call_args_list] == ([process.process_id] if resumed else [])


def test_branch_children_of_another_process_do_not_hide_the_latest_step_of_a_process(simple_workflow):
    """The branch rows that are excluded from the main log are those of the process itself.

    The waiting fork row of the first process is, as a row, a child of a fork of the second one. That says nothing of
    the main log of the first process, so its parent is still dispatching and the unpause leaves it alone.
    """
    dispatching = _running_process_whose_latest_step_is(
        simple_workflow.workflow_id, "fork", StepStatus.WAITING, branch_kind=BranchKind.PARALLEL, branch_count=2
    )
    other = _running_process_whose_latest_step_is(
        simple_workflow.workflow_id, "fork", StepStatus.SUCCESS, branch_kind=BranchKind.PARALLEL, branch_count=1
    )

    def fork_row_of(process):
        return db.session.scalars(
            select(ProcessStepTable).where(
                ProcessStepTable.process_id == process.process_id, ProcessStepTable.name == "fork"
            )
        ).one()

    db.session.add(
        ProcessStepRelationTable(
            parent_step_id=fork_row_of(other).step_id,
            child_step_id=fork_row_of(dispatching).step_id,
            order_id=0,
            branch_index=0,
        )
    )
    db.session.commit()

    # when
    running = _get_running_processes()

    # then
    assert [process.process_id for process in running] == [other.process_id]
