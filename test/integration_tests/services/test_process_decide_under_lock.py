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

"""Tests for how the Waiting result of a step that fans out into branches is saved, under the lock of its fork row."""

from uuid import uuid4

import pytest

from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.services.processes import SYSTEM_USER, ForkSave, _db_log_step, fork_save_var
from orchestrator.core.targets import Target
from orchestrator.core.testing import store_workflow
from orchestrator.core.workflow import (
    Abort,
    BranchKind,
    BranchSpec,
    Failed,
    ProcessStat,
    ProcessStatus,
    StepList,
    StepStatus,
    Success,
    Waiting,
    make_step_function,
    make_workflow,
)
from test.helpers import no_fork_save  # noqa: F401

FORK_STATE = {"fork": "state"}


@pytest.fixture
def process_stat() -> ProcessStat:
    """Return the stat of a process that exists in the database and has no step yet."""
    wf = make_workflow(lambda: None, "wf description", None, Target.SYSTEM, StepList())
    wf.name = "decide under lock wf"
    process_id = uuid4()
    db.session.add(
        ProcessTable(
            process_id=process_id,
            workflow_id=store_workflow(wf).workflow_id,
            last_status=ProcessStatus.RUNNING,
            created_by=SYSTEM_USER,
        )
    )
    db.session.commit()
    return ProcessStat(process_id, None, None, None, current_user="user")  # type: ignore[arg-type]


@pytest.fixture
def fork_step(process_stat: ProcessStat) -> ProcessStepTable:
    """Return a fork row of the process that waits for its branches, which is not the latest row of the main log."""
    fork = ProcessStepTable(
        process_id=process_stat.process_id,
        name="fork",
        status=StepStatus.WAITING,
        state=FORK_STATE,
        created_by="user",
        branch_count=2,
        branch_kind=BranchKind.PARALLEL,
    )
    db.session.add(fork)
    db.session.flush()
    db.session.add(
        ProcessStepTable(
            process_id=process_stat.process_id, name="later", status=StepStatus.SUCCESS, state={}, created_by="user"
        )
    )
    db.session.commit()
    return fork


PLAIN_STEP = make_step_function(lambda: None, "step", None, Assignee.SYSTEM)
BRANCHING_STEP = make_step_function(
    lambda: None, "fork", None, Assignee.SYSTEM, branching=BranchSpec("fork", BranchKind.PARALLEL, ())
)


def rows(process_stat: ProcessStat) -> list[ProcessStepTable]:
    """Return the step rows of the process, oldest first."""
    return (
        db.session.query(ProcessStepTable)
        .filter_by(process_id=process_stat.process_id)
        .order_by(ProcessStepTable.completed_at)
        .all()
    )


@pytest.mark.parametrize(
    ("decision", "status", "fork_status", "fork_state"),
    [
        pytest.param(
            lambda row: ForkSave(row), ProcessStatus.AWAITING_BRANCHES, StepStatus.WAITING, {"x": 1}, id="stands"
        ),
        pytest.param(
            lambda row: ForkSave(row, Success({"decided": True})),
            ProcessStatus.RUNNING,
            StepStatus.WAITING,
            FORK_STATE,
            id="replaced-by-success",
        ),
        pytest.param(
            lambda row: ForkSave(row, Failed({"error": "decided"})),
            ProcessStatus.FAILED,
            StepStatus.WAITING,
            FORK_STATE,
            id="replaced-by-failure",
        ),
        pytest.param(
            lambda row: ForkSave(row, Abort({"error": "decided"})),
            ProcessStatus.RUNNING,
            StepStatus.WAITING,
            FORK_STATE,
            id="replaced-and-not-recorded",
        ),
    ],
)
def test_a_branching_step_is_saved_as_the_decision_says(
    process_stat, fork_step, decision, status, fork_status, fork_state
):
    """The Waiting result is saved on the fork row, which is not the latest row, or it is replaced and no row is added.

    The decision is consumed by the save, so the next save of the step does not see it.
    """
    fork_save_var.set(lambda: decision(fork_step))

    # when
    result = _db_log_step(process_stat, BRANCHING_STEP, Waiting({"x": 1, "__replace_last_state": True}))

    # then
    assert fork_save_var.get() is None
    process = db.session.get_one(ProcessTable, process_stat.process_id)
    assert process.last_status == status
    assert (fork_step.status, fork_step.state) == (fork_status, fork_state)
    assert [row.name for row in rows(process_stat)] == ["fork", "later"]
    assert result.iswaiting() == (status == ProcessStatus.AWAITING_BRANCHES)


@pytest.mark.parametrize(
    ("key_value", "expected_key_value"),
    [
        pytest.param("no function", "no function", id="string"),
        pytest.param({"call": "me"}, {"call": "me"}, id="dict"),
        pytest.param(0, 0, id="falsey-number"),
    ],
)
def test_state_is_never_read_for_the_decision(process_stat, key_value, expected_key_value):
    """A result of an ordinary step is stored as it is, also with the key an earlier design used for the decision.

    The key and its value come back in the returned state and in the stored row. The input and the expectation are
    separate literals, so neither can change the other.
    """
    fork_save_var.set(lambda: pytest.fail("The decision of another step must not run"))

    # when
    result = _db_log_step(process_stat, PLAIN_STEP, Success({"__decide_under_lock": key_value, "other": "kept"}))

    # then
    expected = {"__decide_under_lock": expected_key_value, "other": "kept"}
    assert result.issuccess()
    assert result.unwrap() == expected
    assert [row.state for row in rows(process_stat)] == [expected]
    assert fork_save_var.get() is not None


@pytest.mark.parametrize(
    ("fork_status", "own_result", "decided_result", "saved_state"),
    [
        pytest.param(
            StepStatus.SUCCESS,
            Success({"x": 1, "__replace_last_state": True}),
            Success(FORK_STATE),
            {"x": 1},
            id="own-success-of-a-fork-created-resolved",
        ),
        pytest.param(
            StepStatus.SUCCESS,
            Waiting({"x": 1, "__replace_last_state": True}),
            Success(FORK_STATE),
            FORK_STATE,
            id="waiting-that-a-join-overtook",
        ),
    ],
)
def test_the_own_success_of_a_branching_step_is_saved_on_its_fork_row(
    process_stat, fork_step, fork_status, own_result, decided_result, saved_state
):
    """A step's own Success is saved on its fork row by id, and a Waiting that a join overtook leaves the row alone.

    Either way no row is added to the main log, and the process goes on running.
    """
    fork_step.status = fork_status
    fork_save_var.set(lambda: ForkSave(fork_step, decided_result))

    # when
    result = _db_log_step(process_stat, BRANCHING_STEP, own_result)

    # then
    assert result.issuccess()
    assert (fork_step.status, fork_step.state) == (StepStatus.SUCCESS, saved_state)
    assert [row.name for row in rows(process_stat)] == ["fork", "later"]
    assert db.session.get_one(ProcessTable, process_stat.process_id).last_status == ProcessStatus.RUNNING


def test_a_failed_branching_step_discards_its_decision(process_stat, fork_step):
    """A branching step that failed is saved as it is, and its decision is dropped without being taken."""
    fork_save_var.set(lambda: pytest.fail("A failed result has nothing to decide"))

    # when
    result = _db_log_step(process_stat, BRANCHING_STEP, Failed({"error": "boom"}))

    # then
    assert result.isfailed()
    assert fork_save_var.get() is None
    assert db.session.get_one(ProcessTable, process_stat.process_id).last_status == ProcessStatus.FAILED
