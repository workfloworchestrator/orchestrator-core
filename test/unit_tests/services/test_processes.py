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

from unittest import mock
from uuid import uuid4

import pytest

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.db import ProcessStepTable, ProcessTable
from orchestrator.core.services.processes import (
    _async_resume_processes,
    _is_failed_step_group_row,
    _recoverwf,
    authorize_start_workflow,
    can_be_resumed,
    create_process,
    resume_snapshot,
)
from orchestrator.core.targets import Target
from orchestrator.core.utils.errors import WorkflowNotAuthorizedError, WorkflowNotFoundError
from orchestrator.core.workflow import (
    Failed,
    ProcessStatus,
    Skipped,
    StepList,
    StepStatus,
    Success,
    Suspend,
    Workflow,
    begin,
    make_workflow,
    step,
    step_group,
)


def test_awaiting_branches_cannot_be_resumed():
    """A process waiting for its parallel branches continues when they finish; no resume path may pick it up."""
    assert not can_be_resumed(ProcessStatus.AWAITING_BRANCHES)


@pytest.mark.parametrize(
    "user_inputs,expected_post_form_inputs",
    [
        (None, [{}]),
        ([], []),
        ([{"a": 1}], [{"a": 1}]),
        ([{"a": 1}, {"b": 2}], [{"a": 1}, {"b": 2}]),
    ],
)
@mock.patch("orchestrator.core.services.processes.transactional")
@mock.patch("orchestrator.core.services.processes.store_input_state")
@mock.patch("orchestrator.core.services.processes._db_create_process")
@mock.patch("orchestrator.core.services.processes.post_form")
@mock.patch("orchestrator.core.services.processes.get_workflow")
def test_create_process_normalizes_user_inputs(
    mock_get_workflow,
    mock_post_form,
    mock_db_create_process,
    mock_store_input_state,
    mock_transactional,
    user_inputs,
    expected_post_form_inputs,
):
    @step("test step")
    def test_step():
        pass

    wf = make_workflow(lambda: None, "description", None, Target.SYSTEM, StepList([test_step]))
    wf.name = "wf_name"
    mock_get_workflow.return_value = wf
    mock_post_form.return_value = {}

    create_process("wf_name", user_inputs=user_inputs)

    mock_post_form.assert_called_once_with(wf.initial_input_form, mock.ANY, expected_post_form_inputs)


@pytest.mark.parametrize(
    "callback_result, user_model, expected_error",
    [
        pytest.param(True, None, None, id="allowed-anonymous"),
        pytest.param(True, OIDCUserModel({"user_name": "alice"}), None, id="allowed-user"),
        pytest.param(False, None, WorkflowNotAuthorizedError, id="denied-anonymous"),
        pytest.param(False, OIDCUserModel({"user_name": "alice"}), WorkflowNotAuthorizedError, id="denied-user"),
    ],
)
@mock.patch("orchestrator.core.services.processes.get_workflow")
async def test_authorize_start_workflow(mock_get_workflow, callback_result, user_model, expected_error):
    calls = []

    async def authorize_callback(context):
        calls.append(context)
        return callback_result

    wf = make_workflow(
        lambda: None, "description", None, Target.SYSTEM, StepList([]), authorize_callback=authorize_callback
    )
    mock_get_workflow.return_value = wf

    if expected_error is None:
        assert await authorize_start_workflow("wf_name", user_model) is wf
    else:
        with pytest.raises(expected_error, match="User is not authorized to start 'wf_name' workflow"):
            await authorize_start_workflow("wf_name", user_model)

    # The callback is evaluated exactly once, with a start_workflow context for this user and workflow.
    assert [(c.action, c.user, c.workflow) for c in calls] == [("start_workflow", user_model, wf)]


@mock.patch("orchestrator.core.services.processes.get_workflow", return_value=None)
async def test_authorize_start_workflow_unknown_workflow(_mock_get_workflow):
    with pytest.raises(WorkflowNotFoundError, match="Workflow does not exist"):
        await authorize_start_workflow("unknown", None)


def _recover_steps(group_is_a_step_group: bool = True) -> Workflow:
    """Return a workflow of Start, Group, After and Done, where Group is a step group unless it is a plain step."""
    steps = [
        step_group(name, begin >> step(f"{name} - sub-step")(dict))
        if name == "Group" and group_is_a_step_group
        else step(name)(dict)
        for name in RECOVER_STEP_NAMES
    ]
    return make_workflow(lambda: None, "description", None, Target.SYSTEM, StepList(steps))


RECOVER_STEP_NAMES = ("Start", "Group", "After", "Done")
IN_PROGRESS_STATE = {"__step_group": "Group", "__sub_step": "g1", "a": 1}


@pytest.mark.parametrize(
    ("log", "expected_remaining", "expected_state"),
    [
        pytest.param(
            [Success({}), Success({"a": 1})], ["After", "Done"], Success({"a": 1}), id="finished-step-group-is-cleared"
        ),
        pytest.param(
            [Success({}), Success(IN_PROGRESS_STATE)],
            ["Group", "After", "Done"],
            Success(IN_PROGRESS_STATE),
            id="step-group-stopped-by-a-pause-continues-in-the-group",
        ),
        pytest.param(
            [Success({}), Skipped(IN_PROGRESS_STATE)],
            ["Group", "After", "Done"],
            Skipped(IN_PROGRESS_STATE),
            id="step-group-stopped-after-a-skipped-sub-step",
        ),
        pytest.param(
            [Success({}), Suspend(IN_PROGRESS_STATE)],
            ["Group", "After", "Done"],
            Suspend(IN_PROGRESS_STATE),
            id="suspended-step-group",
        ),
        pytest.param(
            [Success({}), Failed(IN_PROGRESS_STATE)],
            ["Group", "After", "Done"],
            Success({}),
            id="failed-step-group-restarts-from-the-last-cleared-state",
        ),
        pytest.param(
            [Success({}), Success(IN_PROGRESS_STATE), Success({"a": 2})],
            ["Done"],
            Success({"a": 2}),
            id="earlier-row-with-the-group-key-is-cleared-when-later-steps-ran",
        ),
        pytest.param(
            [Success({}), Success(IN_PROGRESS_STATE), Success({"a": 2}), Success({"a": 3})],
            [],
            Success({"a": 3}),
            id="earlier-row-with-the-group-key-does-not-move-the-workflow-back",
        ),
        pytest.param(
            [Success({}), Success({"__step_group": "Other group", "a": 1})],
            ["After", "Done"],
            Success({"__step_group": "Other group", "a": 1}),
            id="latest-row-with-the-key-of-another-group-is-cleared",
        ),
        pytest.param(
            [Success({}), Success({"a": 1}), Success(IN_PROGRESS_STATE)],
            ["Done"],
            Success(IN_PROGRESS_STATE),
            id="latest-row-with-the-key-of-a-group-at-another-position-is-cleared",
        ),
    ],
)
def test_recoverwf_continues_a_step_group_that_did_not_run_its_last_sub_step(log, expected_remaining, expected_state):
    state, remaining = _recoverwf(_recover_steps(), log)

    assert [s.name for s in remaining] == expected_remaining
    assert state == expected_state


@pytest.mark.parametrize(
    ("log", "expected_remaining"),
    [
        pytest.param([Success({}), Success(IN_PROGRESS_STATE)], ["After", "Done"], id="latest-row"),
        pytest.param([Success({}), Success(IN_PROGRESS_STATE), Success({"a": 2})], ["Done"], id="earlier-row"),
    ],
)
def test_recoverwf_does_not_rewind_a_plain_step_that_has_the_name_of_the_group_in_the_marker(log, expected_remaining):
    """A marker names a group. A plain step with that name is not one, so its row is cleared like any other."""
    state, remaining = _recoverwf(_recover_steps(group_is_a_step_group=False), log)

    assert [s.name for s in remaining] == expected_remaining
    assert state == log[-1]


def test_recoverwf_does_not_rewind_to_a_group_whose_marker_a_later_step_carried_forward():
    """Old group, then a plain step that kept the marker in its state: the next step is the one after them."""
    stale_state = {"__step_group": "Old group", "__sub_step": "Old group - g1", "a": 1}
    wf = make_workflow(
        lambda: None,
        "description",
        None,
        Target.SYSTEM,
        StepList(
            [
                step("Start")(dict),
                step_group("Old group", begin >> step("Old group - g1")(dict)),
                step("Cleared")(dict),
                step_group("Later group", begin >> step("Later group - g1")(dict)),
                step("Done")(dict),
            ]
        ),
    )

    state, remaining = _recoverwf(wf, [Success({}), Success(stale_state), Success(stale_state | {"b": 2})])

    assert [s.name for s in remaining] == ["Later group", "Done"]
    assert state == Success(stale_state | {"b": 2})


@pytest.mark.parametrize(
    ("process_state", "last_row", "expected"),
    [
        pytest.param(Failed({}), Success(IN_PROGRESS_STATE), True, id="group-row-is-the-latest-row"),
        pytest.param(Failed({}), Skipped(IN_PROGRESS_STATE), True, id="group-row-of-a-skipped-sub-step"),
        pytest.param(Failed({}), Success({"a": 1}), False, id="latest-row-is-the-step-before-the-group"),
        pytest.param(
            Failed({}),
            Success({"__step_group": "Other group", "__sub_step": "g1"}),
            False,
            id="marker-of-another-group",
        ),
        pytest.param(Failed({}), Failed(IN_PROGRESS_STATE), False, id="group-row-already-failed"),
        pytest.param(Success({}), Success(IN_PROGRESS_STATE), False, id="result-is-not-a-failure"),
    ],
)
def test_failed_step_group_replaces_the_latest_row_only_when_that_is_its_own_row(process_state, last_row, expected):
    """The database decides: a group whose Enter did not commit has no row, and must not replace the step before it."""
    group = step_group("Group", begin >> step("g1")(dict))
    last_db_step = ProcessStepTable(status=StepStatus(last_row.status), state=last_row.unwrap(), name="Group")

    assert _is_failed_step_group_row(group, process_state, last_db_step) is expected


def test_failed_plain_step_never_replaces_the_latest_row_because_of_a_marker():
    last_db_step = ProcessStepTable(status=StepStatus.SUCCESS, state=IN_PROGRESS_STATE, name="Group")

    assert _is_failed_step_group_row(step("Group")(dict), Failed({}), last_db_step) is False


class _SyncExecutor:
    """Thread pool stand-in that runs submitted work immediately, like TESTING mode."""

    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)
        handle = mock.Mock()
        handle.result.return_value = None
        return handle


@mock.patch("orchestrator.core.services.processes.resume_process")
@mock.patch("orchestrator.core.services.processes._get_process")
@mock.patch("orchestrator.core.services.processes.get_thread_pool", return_value=_SyncExecutor())
@mock.patch("orchestrator.core.services.processes.distlock_manager")
async def test_async_resume_processes_extends_lock_for_each_process(
    mock_distlock, _mock_pool, mock_get_process, _mock_resume
):
    """A run taking longer than the initial TTL keeps its lock: it is renewed before each process."""
    processes = [mock.Mock(spec=ProcessTable()) for _ in range(3)]
    for process in processes:
        process.process_id = uuid4()
        process.last_status = ProcessStatus.FAILED
        process.steps = []
    mock_get_process.side_effect = processes
    mock_lock = mock.Mock()
    mock_distlock.get_lock = mock.AsyncMock(return_value=mock_lock)
    authorized = {process.process_id: resume_snapshot(process) for process in processes}

    assert await _async_resume_processes(processes, "testusername", authorized) is True

    # Initial TTL is max(30, len(processes) // 10) == 30; renewing with it before every
    # process lets the total run exceed that TTL without losing the lock.
    assert mock_distlock.extend_sync.call_args_list == [mock.call(mock_lock, 30)] * len(processes)
    mock_distlock.release_sync.assert_called_once_with(mock_lock)
