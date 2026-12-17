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

"""Every entry point that resumes or retries a process must evaluate the workflow's authorization callbacks.

The single resume endpoint, bulk resume and resume-all share one decision per process status: SUSPENDED and RESUMED are
guarded by the resume callback, FAILED, WAITING, API_UNAVAILABLE and INCONSISTENT_DATA by the retry callback, and
AWAITING_CALLBACK can only be completed through its callback route. Nothing resumes a process that awaits its
parallel branches (AWAITING_BRANCHES).
"""

from collections.abc import Iterator
from http import HTTPStatus
from itertools import product
from unittest import mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import update
from starlette.concurrency import run_in_threadpool

from orchestrator.core.api.api_v1.endpoints import processes as processes_endpoints
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.targets import Target
from orchestrator.core.testing import WorkflowInstanceForTests
from orchestrator.core.utils.auth import AuthContext
from orchestrator.core.workflow import (
    CALLBACK_TOKEN_KEY,
    ProcessStatus,
    StepStatus,
    begin,
    callback_step,
    done,
    init,
    step,
    workflow,
)

GUARDED_WORKFLOW = "resume_authorization_guarded"
OPEN_WORKFLOW = "resume_authorization_open"
CALLBACK_WORKFLOW = "resume_authorization_callback"

RESUME = "resume_workflow"
RETRY = "retry_workflow"

FAILED_STATE = {"error": "boom", "class": "ValueError"}

# (process status, status of the last step, state of the last step, callbacks that all have to allow the status)
GUARDED_STATUSES = [
    pytest.param(ProcessStatus.SUSPENDED, StepStatus.SUSPEND, {}, (RESUME,), id="suspended"),
    pytest.param(ProcessStatus.RESUMED, StepStatus.FAILED, FAILED_STATE, (RESUME, RETRY), id="resumed"),
    pytest.param(ProcessStatus.FAILED, StepStatus.FAILED, FAILED_STATE, (RETRY,), id="failed"),
    pytest.param(ProcessStatus.WAITING, StepStatus.WAITING, FAILED_STATE, (RETRY,), id="waiting"),
    pytest.param(ProcessStatus.API_UNAVAILABLE, StepStatus.FAILED, FAILED_STATE, (RETRY,), id="api_unavailable"),
    pytest.param(ProcessStatus.INCONSISTENT_DATA, StepStatus.FAILED, FAILED_STATE, (RETRY,), id="inconsistent_data"),
]
BULK_STATUSES = [param for param in GUARDED_STATUSES if param.values[3] == (RETRY,)]

# (resume callback allows, retry callback allows)
POLICIES = [
    pytest.param(*policy, id=f"resume_{'allow' if policy[0] else 'deny'}-retry_{'allow' if policy[1] else 'deny'}")
    for policy in product([True, False], repeat=2)
]

# Statuses that no callback can make resumable
UNRESUMABLE_STATUSES = [
    pytest.param(status, id=status.lower())
    for status in (
        ProcessStatus.CREATED,
        ProcessStatus.RUNNING,
        ProcessStatus.COMPLETED,
        ProcessStatus.ABORTED,
        ProcessStatus.AWAITING_BRANCHES,
    )
]


@pytest.fixture
def executed() -> Iterator[list[str]]:
    """Names of the steps that ran; the guarded step appends its name when it is (re)executed."""
    ran: list[str] = []
    with mock.patch(f"{__name__}.RAN", ran):
        yield ran


RAN: list[str] = []


@step("guarded")
def guarded():
    RAN.append("guarded")
    return {"guarded_ran": True}


async def _allow(_: AuthContext) -> bool:
    return True


@pytest.fixture
def policy() -> dict[str, bool]:
    """The answer of the guarded workflow's callbacks per action; set it per test."""
    return {RESUME: True, RETRY: True}


@pytest.fixture
def guarded_workflow(policy, executed):
    async def authorize(context: AuthContext) -> bool:
        return policy.get(context.action, True)

    @workflow(target=Target.SYSTEM, authorize_callback=authorize, retry_auth_callback=authorize)
    def guarded_wf():
        return init >> guarded >> done

    with WorkflowInstanceForTests(guarded_wf, GUARDED_WORKFLOW) as wf:
        yield wf


@pytest.fixture
def open_workflow(executed):
    @workflow(target=Target.SYSTEM, authorize_callback=_allow, retry_auth_callback=_allow)
    def open_wf():
        return init >> guarded >> done

    with WorkflowInstanceForTests(open_wf, OPEN_WORKFLOW) as wf:
        yield wf


def _make_process(
    wf, status: ProcessStatus, step_status: StepStatus = StepStatus.FAILED, step_state: dict | None = None
) -> UUID:
    process_id = uuid4()
    db.session.add(
        ProcessTable(
            process_id=process_id, workflow_id=wf.workflow_id, last_status=status, last_step="guarded", is_task=True
        )
    )
    db.session.add(ProcessStepTable(process_id=process_id, name="Start", status=StepStatus.SUCCESS, state={}))
    db.session.add(ProcessStepTable(process_id=process_id, name="guarded", status=step_status, state=step_state or {}))
    db.session.commit()
    return process_id


def _last_status(process_id: UUID) -> ProcessStatus:
    db.session.expire_all()
    process = db.session.get(ProcessTable, process_id)
    assert process
    return process.last_status


@pytest.mark.parametrize("resume_allowed, retry_allowed", POLICIES)
@pytest.mark.parametrize("status, step_status, step_state, guards", GUARDED_STATUSES)
def test_resume_endpoint_evaluates_the_callback_of_every_status(
    test_client,
    guarded_workflow,
    policy,
    executed,
    status,
    step_status,
    step_state,
    guards,
    resume_allowed,
    retry_allowed,
):
    policy.update({RESUME: resume_allowed, RETRY: retry_allowed})
    process_id = _make_process(guarded_workflow, status, step_status, step_state)

    response = test_client.put(f"/api/processes/{process_id}/resume", json=[{}])

    if all(policy[action] for action in guards):
        assert response.status_code == HTTPStatus.NO_CONTENT, response.text
        assert executed == ([] if status == ProcessStatus.SUSPENDED else ["guarded"])  # suspend continues after it
        assert _last_status(process_id) == ProcessStatus.COMPLETED
    else:
        assert response.status_code == HTTPStatus.FORBIDDEN, response.text
        assert executed == []
        assert _last_status(process_id) == status


@pytest.mark.parametrize("resume_allowed, retry_allowed", POLICIES)
def test_resume_endpoint_refuses_awaiting_callback_whatever_the_callbacks_say(
    test_client, guarded_workflow, policy, executed, resume_allowed, retry_allowed
):
    policy.update({RESUME: resume_allowed, RETRY: retry_allowed})
    process_id = _make_process(
        guarded_workflow, ProcessStatus.AWAITING_CALLBACK, StepStatus.AWAITING_CALLBACK, {CALLBACK_TOKEN_KEY: "token"}
    )

    response = test_client.put(f"/api/processes/{process_id}/resume", json=[{}])

    assert response.status_code == HTTPStatus.CONFLICT, response.text
    assert "callback" in response.json()["detail"]
    assert executed == []
    assert _last_status(process_id) == ProcessStatus.AWAITING_CALLBACK


@pytest.mark.parametrize("status", UNRESUMABLE_STATUSES)
def test_resume_endpoint_refuses_unresumable_status_before_any_callback(test_client, guarded_workflow, policy, status):
    policy.update({RESUME: False, RETRY: False})
    process_id = _make_process(guarded_workflow, status)

    response = test_client.put(f"/api/processes/{process_id}/resume", json=[{}])

    assert response.status_code == HTTPStatus.CONFLICT, response.text
    assert _last_status(process_id) == status


@step("Action")
def _callback_action():
    return {"ext_request": "sent"}


@step("Validate")
def _callback_validate(state):
    RAN.append("validate")
    return {}


@step("After callback")
def _after_callback():
    RAN.append("after_callback")
    return {}


@pytest.fixture
def callback_workflow(executed):
    callbacks = callback_step("Ext", action_step=_callback_action, validate_step=_callback_validate)

    @workflow(target=Target.SYSTEM, authorize_callback=_allow, retry_auth_callback=_allow)
    def callback_wf():
        return begin >> callbacks >> _after_callback >> done

    with WorkflowInstanceForTests(callback_wf, CALLBACK_WORKFLOW) as wf:
        yield wf


def test_resume_endpoint_cannot_skip_a_real_callback_step(test_client, callback_workflow, executed):
    response = test_client.post(f"/api/processes/{CALLBACK_WORKFLOW}", json=[{}])
    assert response.status_code == HTTPStatus.CREATED, response.text
    process_id = UUID(response.json()["id"])
    assert _last_status(process_id) == ProcessStatus.AWAITING_CALLBACK

    response = test_client.put(f"/api/processes/{process_id}/resume", json=[{"callback_result": {"data": "injected"}}])

    assert response.status_code == HTTPStatus.CONFLICT, response.text
    assert executed == []
    assert _last_status(process_id) == ProcessStatus.AWAITING_CALLBACK


@pytest.mark.parametrize("retry_allowed", [True, False], ids=["retry_allow", "retry_deny"])
@pytest.mark.parametrize("status, step_status, step_state, guards", BULK_STATUSES)
def test_bulk_resume_evaluates_the_retry_callback(
    test_client, guarded_workflow, policy, executed, status, step_status, step_state, guards, retry_allowed
):
    policy.update({RESUME: not retry_allowed, RETRY: retry_allowed})
    process_id = _make_process(guarded_workflow, status, step_status, step_state)

    response = test_client.post("/api/processes/bulk", json={"action": "resume", "process_ids": [str(process_id)]})

    if retry_allowed:
        assert response.status_code == HTTPStatus.OK, response.text
        assert response.json()["count"] == 1
        assert executed == ["guarded"]
    else:
        assert response.status_code == HTTPStatus.CONFLICT, response.text
        assert f"{process_id}: User is not authorized to retry step" in response.json()["detail"]
        assert executed == []
        assert _last_status(process_id) == status


@pytest.mark.parametrize(
    "status, step_status, step_state",
    [
        pytest.param(ProcessStatus.SUSPENDED, StepStatus.SUSPEND, {}, id="suspended"),
        pytest.param(ProcessStatus.RESUMED, StepStatus.FAILED, FAILED_STATE, id="resumed"),
        pytest.param(
            ProcessStatus.AWAITING_CALLBACK, StepStatus.AWAITING_CALLBACK, {CALLBACK_TOKEN_KEY: "token"}, id="awaiting"
        ),
        pytest.param(ProcessStatus.AWAITING_BRANCHES, StepStatus.SUCCESS, {}, id="awaiting_branches"),
    ],
)
def test_bulk_resume_refuses_statuses_it_cannot_resume(
    test_client, guarded_workflow, executed, status, step_status, step_state
):
    process_id = _make_process(guarded_workflow, status, step_status, step_state)

    response = test_client.post("/api/processes/bulk", json={"action": "resume", "process_ids": [str(process_id)]})

    assert response.status_code == HTTPStatus.CONFLICT, response.text
    assert "not possible in bulk" in response.json()["detail"]
    assert executed == []


@pytest.mark.parametrize("retry_allowed", [True, False], ids=["retry_allow", "retry_deny"])
@pytest.mark.parametrize("status, step_status, step_state, guards", BULK_STATUSES)
def test_resume_all_evaluates_the_retry_callback(
    test_client, guarded_workflow, policy, executed, status, step_status, step_state, guards, retry_allowed
):
    policy.update({RESUME: not retry_allowed, RETRY: retry_allowed})
    process_id = _make_process(guarded_workflow, status, step_status, step_state)

    response = test_client.put("/api/processes/resume-all")

    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json() == {"count": int(retry_allowed), "skipped": int(not retry_allowed)}
    assert executed == (["guarded"] if retry_allowed else [])
    assert _last_status(process_id) == (ProcessStatus.COMPLETED if retry_allowed else status)


def test_resume_all_skips_only_the_processes_the_user_may_not_retry(
    test_client, guarded_workflow, open_workflow, policy, executed
):
    policy.update({RESUME: False, RETRY: False})
    denied = _make_process(guarded_workflow, ProcessStatus.FAILED, step_state=FAILED_STATE)
    allowed = _make_process(open_workflow, ProcessStatus.API_UNAVAILABLE, step_state=FAILED_STATE)

    response = test_client.put("/api/processes/resume-all")

    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json() == {"count": 1, "skipped": 1}
    assert executed == ["guarded"]
    assert _last_status(allowed) == ProcessStatus.COMPLETED
    assert _last_status(denied) == ProcessStatus.FAILED


def test_resume_all_skips_a_process_whose_authorization_cannot_be_evaluated(
    test_client, open_workflow, executed, caplog
):
    process_id = _make_process(open_workflow, ProcessStatus.FAILED, step_state=FAILED_STATE)

    with mock.patch("orchestrator.core.api.api_v1.endpoints.processes.load_process", side_effect=ValueError("corrupt")):
        response = test_client.put("/api/processes/resume-all")

    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json() == {"count": 0, "skipped": 1}
    assert "Cannot determine whether the process may be resumed" in caplog.text
    assert executed == []
    assert _last_status(process_id) == ProcessStatus.FAILED


@pytest.mark.parametrize(
    "status, step_status, step_state",
    [
        pytest.param(
            ProcessStatus.AWAITING_CALLBACK, StepStatus.AWAITING_CALLBACK, {CALLBACK_TOKEN_KEY: "token"}, id="callback"
        ),
        pytest.param(ProcessStatus.AWAITING_BRANCHES, StepStatus.SUCCESS, {}, id="branches"),
    ],
)
def test_resume_all_leaves_a_process_alone_that_nothing_may_resume(
    test_client, open_workflow, executed, status, step_status, step_state
):
    process_id = _make_process(open_workflow, status, step_status, step_state)

    response = test_client.put("/api/processes/resume-all")

    assert response.json() == {"count": 0, "skipped": 0}
    assert executed == []
    assert _last_status(process_id) == status


def _resume_all(test_client, process_id):
    return test_client.put("/api/processes/resume-all")


def _bulk_resume(test_client, process_id):
    return test_client.post("/api/processes/bulk", json={"action": "resume", "process_ids": [str(process_id)]})


def _set_status(new_status: ProcessStatus):
    def change(process_id: UUID) -> None:
        db.session.execute(
            update(ProcessTable).where(ProcessTable.process_id == process_id).values(last_status=new_status)
        )

    return change


def _fail_again_on_another_step(process_id: UUID) -> None:
    """Someone else retried the process, and it failed again on a later step; the status is unchanged."""
    db.session.add(ProcessStepTable(process_id=process_id, name="later", status=StepStatus.FAILED, state=FAILED_STATE))


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(_set_status(ProcessStatus.ABORTED), id="aborted"),
        pytest.param(_set_status(ProcessStatus.API_UNAVAILABLE), id="other_resumable_status"),
        pytest.param(_fail_again_on_another_step, id="same_status_other_step"),
    ],
)
@pytest.mark.parametrize("resume", [_resume_all, _bulk_resume], ids=["resume_all", "bulk"])
def test_resume_skips_a_process_that_changed_after_authorization(
    test_client, guarded_workflow, executed, caplog, monkeypatch, resume, change
):
    process_id = _make_process(guarded_workflow, ProcessStatus.FAILED, step_state=FAILED_STATE)
    authorize = processes_endpoints.resume_denial

    async def authorize_then_change(process, user_model):
        denial = await authorize(process, user_model)

        def apply_change() -> None:
            change(process_id)
            db.session.commit()

        await run_in_threadpool(apply_change)
        return denial

    monkeypatch.setattr(processes_endpoints, "resume_denial", authorize_then_change)

    response = resume(test_client, process_id)

    assert response.status_code == HTTPStatus.OK, response.text
    assert "Cannot resume a process that changed after authorization" in caplog.text
    assert executed == []
    assert _last_status(process_id) != ProcessStatus.COMPLETED


def test_resume_proceeds_when_the_process_is_unchanged_after_authorization(test_client, guarded_workflow, executed):
    process_id = _make_process(guarded_workflow, ProcessStatus.FAILED, step_state=FAILED_STATE)

    response = _resume_all(test_client, process_id)

    assert response.json() == {"count": 1, "skipped": 0}
    assert executed == ["guarded"]
