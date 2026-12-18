# Copyright 2019-2026 SURF, GÉANT, ESnet.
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

"""Pausing and unpausing the workflow engine while the branches of a parallel step run.

A branch stops at its next step when the engine is paused and writes a Paused row. An unpause writes a Resumed row for
each paused branch and sends the branch again. The parent runs first, the branch tasks run inline in the order each test
chooses, and the unpause goes through ``marshall_processes``, as the API request of an operator does.
"""

import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from threading import Barrier, Event
from typing import NamedTuple
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest
import structlog
from sqlalchemy import event, select, text
from structlog.testing import capture_logs

from orchestrator.core.beta.parallel import executor, parallel, pause
from orchestrator.core.beta.parallel.branching import (
    BRANCH_MARKER_KEY,
    BranchProgress,
    _select_branch_relations,
    branch_position,
    branch_progress,
    log_branch_paused,
    make_branch_dblogstep,
    write_branch_resumed_rows,
)
from orchestrator.core.beta.parallel.executor import decide_fork_save
from orchestrator.core.beta.parallel.pause import resume_paused_branches
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.db.database import transactional
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.services.processes import SYSTEM_USER, create_process, marshall_processes, safe_logstep
from orchestrator.core.services.settings import get_engine_settings_table, get_engine_settings_table_for_update
from orchestrator.core.settings import ExecutorType, app_settings
from orchestrator.core.testing import WorkflowInstanceForTests, assert_complete
from orchestrator.core.workflow import (
    ENGINE_PAUSED_KEY,
    ProcessStatus,
    Step,
    StepImportance,
    StepList,
    StepStatus,
    Success,
    Suspend,
    begin,
    conditional,
    done,
    init,
    make_step_function,
    runwf,
    step,
    step_group,
    workflow,
)
from test.integration_tests.beta.parallel._worker_helpers import (
    _RecordingTask,
    _ResumeRecorder,
    _run_branch_inline,
    before_the_branch_lock_is_released,
    end_process,
    get_branch_rows,
    get_fork_step,
    resume_on_worker,
    run_dispatched_branches,
    run_on_worker,
)

pytestmark = pytest.mark.usefixtures("connection_pool_sessions")

WORKFLOW_KEY = "pause_wf"


@pytest.fixture(autouse=True)
def engine_unlocked(connection_pool_sessions) -> Iterator[None]:
    """Unlock the engine after the test: a lock that a test commits through the connection pool outlives the test."""
    yield
    set_engine_lock(False)


class Worker(NamedTuple):
    """The stand-ins for Celery: the recorders of the branch tasks that are sent, and of the join's resumes."""

    task: _RecordingTask
    resumes: _ResumeRecorder


class Started(NamedTuple):
    """A process whose parent has sent its branches, and the branch tasks that it sent, in branch order."""

    process_id: UUID
    fork_step_id: UUID
    tasks: list[tuple]


@pytest.fixture
def worker() -> Iterator[Worker]:
    task, resumes = _RecordingTask(), _ResumeRecorder()
    with (
        patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
        patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
        patch("orchestrator.core.services.processes.get_execution_context", return_value=resumes),
    ):
        yield Worker(task, resumes)


@pytest.fixture
def executed() -> list[str]:
    """The names of the steps that ran, in the order they ran."""
    return []


def set_engine_lock(locked: bool) -> None:
    """Set the lock of the engine in a transaction of its own, as the request of an operator does."""
    with db.database_scope():
        get_engine_settings_table().global_lock = locked
        db.session.commit()


def recording_step(executed: list[str], name: str, pauses_engine: bool = False) -> Step:
    """Return a step that records its name when it runs, and pauses the engine like an operator when asked to."""

    @step(name)
    def run() -> dict:
        executed.append(name)
        if pauses_engine:
            get_engine_settings_table().global_lock = True
        return {name: True}

    return run


@contextmanager
def parallel_workflow(executed: list[str], *branches: StepList) -> Iterator[str]:
    """Register a workflow with a parallel step over ``branches``, followed by a step that records that it ran."""
    after_the_group = recording_step(executed, "After the group")

    @workflow()
    def pause_wf() -> StepList:
        return init >> parallel("Pause group", *branches) >> after_the_group >> done

    with WorkflowInstanceForTests(pause_wf, WORKFLOW_KEY):
        yield WORKFLOW_KEY


def start(worker: Worker) -> Started:
    """Run the parent until it has sent its branches, without running any of them."""
    pstat = create_process(WORKFLOW_KEY, [{}])
    assert runwf(pstat, partial(safe_logstep)).iswaiting()
    tasks, worker.task.dispatched = worker.task.dispatched, []
    db.session.expire_all()
    return Started(pstat.process_id, get_fork_step(pstat.process_id).step_id, tasks)


def run_tasks(*tasks: tuple) -> None:
    for task in tasks:
        _run_branch_inline(*task)
    db.session.expire_all()


@contextmanager
def paused_branches(worker: Worker, executed: list[str]) -> Iterator[Started]:
    """Run a parallel workflow whose two branches have one step each, and pause both of them before that step."""
    with parallel_workflow(executed, begin >> recording_step(executed, "A1"), begin >> recording_step(executed, "B1")):
        started = start(worker)
        set_engine_lock(True)
        run_tasks(*started.tasks)
        yield started


def unpause() -> None:
    """Unpause the engine in a database scope of its own, as the request of an operator does."""
    with db.database_scope():
        marshall_processes(get_engine_settings_table_for_update(), new_global_lock=False)
        db.session.commit()
    db.session.expire_all()


def unpause_engine(worker: Worker) -> list[tuple]:
    """Unpause the engine, and return the branch tasks that this sent."""
    unpause()
    sent, worker.task.dispatched = worker.task.dispatched, []
    return sent


def branch_log(fork_step_id: UUID, branch_index: int) -> list[tuple[str, str]]:
    """Return the name, without its branch prefix, and the status of each row of a branch, in the order of the rows."""
    prefix = f"[Branch {branch_index}] "
    return [(row.name.removeprefix(prefix), row.status) for row in get_branch_rows(fork_step_id, branch_index)]


def state_of(row: ProcessStepTable) -> dict:
    """Return the state of a row without the marker that the Paused and the Resumed row carry."""
    return {key: value for key, value in row.state.items() if key != BRANCH_MARKER_KEY}


def expected_state(fork_step_id: UUID, row_before_pause: str) -> dict:
    """Return the state a Paused row holds: that of the step row before it, or the input of the branch after Start."""
    if row_before_pause == "Start":
        return db.session.scalars(
            select(ProcessStepRelationTable.seed_state).where(
                ProcessStepRelationTable.parent_step_id == fork_step_id,
                ProcessStepRelationTable.branch_index == 0,
                ProcessStepRelationTable.seed_state.isnot(None),
            )
        ).one()
    return state_of(get_branch_rows(fork_step_id, 0)[-2])


def process_status(process_id: UUID) -> str:
    db.session.expire_all()
    return db.session.get_one(ProcessTable, process_id).last_status


STARTED = ("Start", StepStatus.SUCCESS)
PAUSED = ("Paused", StepStatus.SUSPEND)
RESUMED = ("Resumed", StepStatus.SUCCESS)
DONE = ("Done", StepStatus.COMPLETE)


def ran(name: str) -> tuple[str, str]:
    return name, StepStatus.SUCCESS


#: Where the engine is paused while branch 0 of ``a1 >> a2 >> a3`` runs: during its first step, or before it starts.
_PAUSE_MOMENTS = [
    pytest.param(True, [STARTED, ran("A1"), PAUSED], ["A1"], id="during-the-first-step"),
    pytest.param(False, [STARTED, PAUSED], [], id="before-the-first-step"),
]


@pytest.mark.parametrize(("pauses_in_a1", "expected_log", "expected_executed"), _PAUSE_MOMENTS)
def test_pause_during_a_branch_stops_it_at_its_next_step(
    worker, executed, pauses_in_a1, expected_log, expected_executed
):
    """A branch that sees the lock at a step boundary writes a Paused row and exits: the fork and the process wait."""
    # given
    a1, a2, a3 = (recording_step(executed, name, pauses_in_a1 and name == "A1") for name in ("A1", "A2", "A3"))
    with parallel_workflow(executed, begin >> a1 >> a2 >> a3, begin >> recording_step(executed, "B1")):
        started = start(worker)
        set_engine_lock(not pauses_in_a1)

        # when
        run_tasks(started.tasks[0])

        # then
        assert executed == expected_executed
        assert branch_log(started.fork_step_id, 0) == expected_log
        *_earlier_rows, paused_row = get_branch_rows(started.fork_step_id, 0)
        assert state_of(paused_row) == expected_state(started.fork_step_id, expected_log[-2][0])
        assert paused_row.state[BRANCH_MARKER_KEY] == "paused"
        assert paused_row.importance == StepImportance.DEFAULT
        fork_step = db.session.get_one(ProcessStepTable, started.fork_step_id)
        assert (fork_step.status, fork_step.branches_completed) == (StepStatus.WAITING, 0)
        assert process_status(started.process_id) == ProcessStatus.AWAITING_BRANCHES
        assert worker.resumes.process_ids == []


@pytest.mark.parametrize(
    "lock_before_the_branch",
    [pytest.param(False, id="paused-after-the-first-step"), pytest.param(True, id="paused-before-the-first-step")],
)
def test_unpause_continues_a_paused_branch_where_it_stopped(worker, executed, lock_before_the_branch):
    """The branch that an unpause sends again runs the steps it had not run once, and the join continues.

    A paused branch is not finished: until the unpause the fork row stays waiting, with the other branch counted.
    """
    # given: branch 1 finished, and branch 0 is paused
    a1 = recording_step(executed, "A1", pauses_engine=not lock_before_the_branch)
    with parallel_workflow(
        executed,
        begin >> a1 >> recording_step(executed, "A2") >> recording_step(executed, "A3"),
        begin >> recording_step(executed, "B1"),
    ):
        started = start(worker)
        run_tasks(started.tasks[1])
        set_engine_lock(lock_before_the_branch)
        run_tasks(started.tasks[0])
        assert branch_log(started.fork_step_id, 0)[-1] == PAUSED

        # then: the paused branch is not finished, and the fork and the process keep waiting for it
        assert [branch_log(started.fork_step_id, index)[-1] for index in range(2)] == [PAUSED, DONE]
        fork_step = db.session.get_one(ProcessStepTable, started.fork_step_id)
        assert (fork_step.status, fork_step.branches_completed) == (StepStatus.WAITING, 1)
        assert process_status(started.process_id) == ProcessStatus.AWAITING_BRANCHES
        assert worker.resumes.process_ids == []

        # when
        sent = unpause_engine(worker)
        run_tasks(*sent)

        # then
        assert [task[:3] for task in sent] == [started.tasks[0][:3]]
        assert branch_log(started.fork_step_id, 0) == [
            STARTED,
            *([ran("A1")] if not lock_before_the_branch else []),
            PAUSED,
            RESUMED,
            *([ran("A1")] if lock_before_the_branch else []),
            ran("A2"),
            ran("A3"),
            DONE,
        ]
        assert Counter(executed) == Counter(["A1", "A2", "A3", "B1"])
        # the resumed branch carried the state of its earlier steps through the Paused and the Resumed row
        final_state = get_branch_rows(started.fork_step_id, 0)[-1].state
        assert BRANCH_MARKER_KEY not in final_state
        assert {"A1", "A2", "A3"} <= final_state.keys()
        fork_step = db.session.get_one(ProcessStepTable, started.fork_step_id)
        assert (fork_step.status, fork_step.branches_completed) == (StepStatus.SUCCESS, 2)
        assert worker.resumes.process_ids == [started.process_id]
        assert_complete(resume_on_worker(started.process_id).result)
        assert Counter(executed) == Counter(["A1", "A2", "A3", "B1", "After the group"])
        assert process_status(started.process_id) == ProcessStatus.COMPLETED


@pytest.mark.parametrize("join_raises", [False, True], ids=["join-succeeds", "join-raises"])
def test_a_branch_that_an_unpause_sent_while_its_worker_still_held_the_lock_is_sent_again(
    worker, executed, join_raises
):
    """The task of the unpause finds the lock taken and does nothing, so the worker that paused sends the branch.

    The send does not depend on the join: a join that raises does not skip it, and the error still surfaces.
    """
    dropped: list[tuple] = []

    def unpause_and_deliver() -> None:
        dropped.extend(unpause_engine(worker))
        run_tasks(*dropped)

    with parallel_workflow(executed, begin >> recording_step(executed, "A1"), begin >> recording_step(executed, "B1")):
        # given: the engine is paused
        started = start(worker)
        set_engine_lock(True)

        # when: the unpause sends branch 0 after its Paused row was committed, before its worker released the lock
        with before_the_branch_lock_is_released(unpause_and_deliver):
            if join_raises:
                with (
                    patch.object(executor, "_join", side_effect=RuntimeError("join failed")),
                    pytest.raises(RuntimeError, match="join failed"),
                ):
                    run_tasks(started.tasks[0])
            else:
                run_tasks(started.tasks[0])

        # then: the task of the unpause ran nothing, and the worker that paused the branch sent it again
        assert dropped == [(started.process_id, started.fork_step_id, 0, SYSTEM_USER)]
        assert executed == []
        assert branch_log(started.fork_step_id, 0) == [STARTED, PAUSED, RESUMED]
        sent_again, worker.task.dispatched = worker.task.dispatched, []
        assert sent_again == [started.tasks[0]]

        # when: that task runs
        run_tasks(*sent_again)

        # then: the branch ran its step, and is not sent again
        assert executed == ["A1"]
        assert branch_log(started.fork_step_id, 0) == [STARTED, PAUSED, RESUMED, ran("A1"), DONE]
        assert worker.task.dispatched == []


def test_double_unpause_resends_each_paused_branch_once(worker, executed):
    """A second unpause finds Resumed as the latest row of each branch and sends nothing, however it comes about."""
    # given: both branches paused at their first step
    with paused_branches(worker, executed) as started:
        assert [branch_log(started.fork_step_id, index)[-1] for index in (0, 1)] == [PAUSED, PAUSED]

        # when: the engine is unpaused, a concurrent unpause runs, and the engine is paused and unpaused again
        sent = unpause_engine(worker)
        concurrent_unpause = resume_paused_branches()
        set_engine_lock(True)
        sent_again = unpause_engine(worker)

        # then: every branch was sent once
        assert [task[:3] for task in sent] == [task[:3] for task in started.tasks]
        assert concurrent_unpause == 0
        assert sent_again == []
        assert [branch_log(started.fork_step_id, index)[-1] for index in (0, 1)] == [RESUMED, RESUMED]

        # and the branches that were sent run to the end, once
        run_tasks(*sent)
        assert Counter(executed) == Counter(["A1", "B1"])
        assert worker.resumes.process_ids == [started.process_id]


@pytest.mark.parametrize(
    ("unpaused_meanwhile", "expected_tail"),
    [
        pytest.param(True, [ran("Slow"), ran("A2"), DONE], id="unpaused-before-the-next-step"),
        pytest.param(False, [ran("Slow"), PAUSED], id="still-paused-at-the-next-step"),
    ],
)
def test_unpause_leaves_a_branch_that_is_mid_step_alone(worker, executed, unpaused_meanwhile, expected_tail) -> None:
    """A branch in a long step has no Paused row, so an unpause does not send it: it notices the lock at its next step.

    It continues when the lock was released by then, and stops there when it was not.
    """
    # given: branch 0 is in a step that waits for the test
    in_the_step, release = Event(), Event()

    @step("Slow")
    def slow() -> dict:
        executed.append("Slow")
        in_the_step.set()
        release.wait(timeout=30)
        return {}

    with (
        parallel_workflow(
            executed, begin >> slow >> recording_step(executed, "A2"), begin >> recording_step(executed, "B1")
        ),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        started = start(worker)
        running = pool.submit(_run_branch_inline, *started.tasks[0])
        assert in_the_step.wait(timeout=30)

        # when: the engine is paused, and perhaps unpaused, while the step runs
        set_engine_lock(True)
        sent = unpause_engine(worker) if unpaused_meanwhile else []
        release.set()
        running.result(timeout=30)

        # then
        db.session.expire_all()
        assert sent == []
        assert branch_log(started.fork_step_id, 0) == [STARTED, *expected_tail]
        assert executed.count("Slow") == 1


def test_pause_inside_a_step_group_of_a_branch_continues_the_group_after_its_sub_step(worker, executed):
    """The row of the group stays the checkpoint and the Paused row follows it. The group goes on in its own row."""
    # given: branch 1 finished, and branch 0 is paused in its group after the first sub-step
    group = step_group(
        "G",
        begin >> recording_step(executed, "G1", pauses_engine=True) >> recording_step(executed, "G2"),
    )
    with parallel_workflow(executed, begin >> group, begin >> recording_step(executed, "B1")):
        started = start(worker)
        run_tasks(started.tasks[1], started.tasks[0])

        # then: the group row records its last sub-step, and the Paused row holds the same state
        assert executed == ["B1", "G1"]
        assert branch_log(started.fork_step_id, 0) == [STARTED, ran("G"), PAUSED]
        group_row, paused_row = get_branch_rows(started.fork_step_id, 0)[1:]
        assert (group_row.state["__step_group"], group_row.state["__sub_step"]) == ("G", "G1")
        assert state_of(paused_row) == group_row.state
        group_row_id, group_started_at = group_row.step_id, group_row.started_at

        # when
        run_tasks(*unpause_engine(worker))

        # then: the group ran its second sub-step once, in its own row, which is complete now
        assert executed == ["B1", "G1", "G2"]
        assert branch_log(started.fork_step_id, 0) == [STARTED, ran("G"), PAUSED, RESUMED, DONE]
        group_row, *_markers, done_row = get_branch_rows(started.fork_step_id, 0)[1:]
        assert {"G1", "G2"} <= group_row.state.keys()
        assert not {"__step_group", "__sub_step"} & group_row.state.keys()
        assert done_row.state == group_row.state
        assert worker.resumes.process_ids == [started.process_id]
        # then: the resumed group keeps the start time of its row
        assert (group_row.step_id, group_row.started_at) == (group_row_id, group_started_at)


def test_pause_inside_a_conditional_step_group_of_a_branch_continues_the_group_although_its_predicate_flipped(
    worker, executed
):
    """The predicate decides the entry of the group once: after the pause the group still runs its second sub-step."""
    group = conditional(lambda state: not state.get("G1"))(
        step_group(
            "G",
            begin >> recording_step(executed, "G1", pauses_engine=True) >> recording_step(executed, "G2"),
        )
    )
    with parallel_workflow(executed, begin >> group, begin >> recording_step(executed, "B1")):
        started = start(worker)
        run_tasks(started.tasks[1], started.tasks[0])
        assert executed == ["B1", "G1"]

        run_tasks(*unpause_engine(worker))

        assert executed == ["B1", "G1", "G2"]
        assert branch_log(started.fork_step_id, 0) == [STARTED, ran("G"), PAUSED, RESUMED, DONE]
        assert worker.resumes.process_ids == [started.process_id]


def test_a_pause_during_the_last_step_of_a_branch_does_not_keep_it_from_ending(worker, executed):
    """Writing the Done row runs no step, so a lock that is set during the last step leaves the branch to end.

    The parent that the join resumes finds the lock at its first step.
    """
    # given
    with parallel_workflow(
        executed,
        begin >> recording_step(executed, "A1") >> recording_step(executed, "A2", pauses_engine=True),
        begin >> recording_step(executed, "B1"),
    ):
        started = start(worker)

        # when: branch 1 ran before the lock was set, branch 0 sets it in its last step
        run_tasks(*reversed(started.tasks))

        # then
        assert branch_log(started.fork_step_id, 0) == [STARTED, ran("A1"), ran("A2"), DONE]
        assert worker.resumes.process_ids == [started.process_id]
        assert resume_paused_branches() == 0


def test_dispatching_the_resumed_branches_can_fail_without_failing_the_unpause(worker, executed):
    """The Resumed rows are committed before the branches are sent: a failed send leaves the branches resumed.

    The failure is logged and nothing sends them again, because only Paused branches are sent.
    """
    # given
    with paused_branches(worker, executed) as started:
        broker_down = MagicMock()
        broker_down.delay.side_effect = ConnectionError("broker down")

        # when
        with (
            patch("orchestrator.core.services.tasks.get_celery_task", return_value=broker_down),
            capture_logs() as logs,
        ):
            engine_settings = marshall_processes(get_engine_settings_table_for_update(), new_global_lock=False)

        # then
        assert engine_settings is not None
        assert not engine_settings.global_lock
        assert [log["event"] for log in logs if log["log_level"] == "error"] == [
            "Failed to send the resumed branches, they stay resumed"
        ]
        db.session.expire_all()
        assert [branch_log(started.fork_step_id, index) for index in range(2)] == [
            [STARTED, PAUSED, RESUMED],
            [STARTED, PAUSED, RESUMED],
        ]
        assert resume_paused_branches() == 0
        assert worker.task.dispatched == []

        # and an operator can still send them
        run_tasks(*started.tasks)
        assert worker.resumes.process_ids == [started.process_id]


def write_row_as_another_worker(process_id: UUID, fork_step_id: UUID, branch_index: int, step_: Step) -> None:
    """Commit a row after the latest row of a branch, as another worker that runs the same branch does."""
    with db.database_scope(), transactional(db, structlog.get_logger()):
        order_id = branch_position(fork_step_id, branch_index, StepList()).order_id
        make_branch_dblogstep(process_id, fork_step_id, branch_index, SYSTEM_USER, order_id)(step_, Success({}))


def test_unpause_leaves_a_branch_that_another_worker_wrote_a_row_of_first(worker, executed):
    """A branch whose position was taken after the unpause read it is not paused any more: it is not sent."""
    # given: both branches are paused, and another worker continues branch 0 after the unpause read the Paused rows
    with paused_branches(worker, executed) as started:
        stale_relations = _select_branch_relations(started.fork_step_id)
        write_row_as_another_worker(
            started.process_id, started.fork_step_id, 0, recording_step(executed, "Another worker")
        )

        # when
        with patch("orchestrator.core.beta.parallel.branching._select_branch_relations", return_value=stale_relations):
            sent = unpause_engine(worker)

        # then: only branch 1 was resumed and sent
        assert [task[:3] for task in sent] == [started.tasks[1][:3]]
        assert branch_log(started.fork_step_id, 0) == [STARTED, PAUSED, ran("Another worker")]
        assert branch_log(started.fork_step_id, 1) == [STARTED, PAUSED, RESUMED]


@pytest.mark.parametrize(
    ("locked", "new_lock", "resumes_branches"),
    [
        pytest.param(True, False, True, id="unpause"),
        pytest.param(False, True, False, id="pause"),
        pytest.param(False, False, False, id="stays-unlocked"),
        pytest.param(True, True, False, id="stays-locked"),
    ],
)
def test_marshall_processes_resumes_the_paused_branches_on_an_unpause_only(locked, new_lock, resumes_branches):
    """Only the transition from locked to unlocked sends the branches that paused."""
    # given
    set_engine_lock(locked)
    engine_settings = get_engine_settings_table_for_update()

    # when
    with patch("orchestrator.core.beta.parallel.pause.resume_paused_branches") as resume_branches:
        marshall_processes(engine_settings, new_lock)
    db.session.commit()

    # then
    assert resume_branches.call_count == int(resumes_branches)


def test_a_branch_that_sees_the_lock_released_before_it_writes_its_paused_row_goes_on(worker, executed):
    """An unpause that comes between the lock being read and the Paused row being written does not strand the branch.

    The Paused row is written under the lock of the fork row, after the lock of the engine is read again: the unpause
    cleared it before it took the fork lock, so the row is not written and the step is offered to the engine again.
    """
    # given: branch 0 has read the lock, and waits right before it takes the lock of the fork row
    reached, proceed = Event(), Event()
    real_log_pause = executor._log_pause

    def hold_before_the_pause_is_logged(*args):
        reached.set()
        assert proceed.wait(timeout=30)
        return real_log_pause(*args)

    with (
        parallel_workflow(
            executed,
            begin >> recording_step(executed, "A1") >> recording_step(executed, "A2"),
            begin >> recording_step(executed, "B1"),
        ),
        ThreadPoolExecutor(max_workers=1) as pool,
        patch("orchestrator.core.beta.parallel.executor._log_pause", hold_before_the_pause_is_logged),
    ):
        started = start(worker)
        set_engine_lock(True)
        running = pool.submit(_run_branch_inline, *started.tasks[0])
        assert reached.wait(timeout=30)

        # when: the engine is unpaused, and finds no Paused row to send
        sent = unpause_engine(worker)
        proceed.set()
        running.result(timeout=30)

        # then: the branch went on by itself and ended
        assert sent == []
        db.session.expire_all()
        assert branch_log(started.fork_step_id, 0) == [STARTED, ran("A1"), ran("A2"), DONE]
        run_tasks(started.tasks[1])
        assert Counter(executed) == Counter(["A1", "A2", "B1"])
        assert worker.resumes.process_ids == [started.process_id]


def a_session_waits_for_a_lock() -> bool:
    """Return whether a session of another connection to this database waits for a lock."""
    with db.database_scope():
        waiting = db.session.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE wait_event_type = 'Lock' AND datname = current_database() AND pid <> pg_backend_pid()"
            )
        )
        db.session.rollback()
    return bool(waiting)


def test_an_unpause_that_waits_for_the_fork_lock_of_a_pausing_branch_sends_that_branch(
    worker, executed, isolation_level
):
    """The unpause that commits while a branch holds the fork lock finds the Paused row that the branch writes.

    At `REPEATABLE READ` the branch read the lock of the engine in a snapshot from before the unpause, so it pauses. The
    unpause takes its snapshot when it asks for the fork lock, which is after the branch has the lock but before the
    branch commits. The branch updates the fork row, so the unpause is refused the lock and tries again, with a
    snapshot that holds the Paused row.
    """
    # given: branch 0 has read that the engine is paused, and waits right before it writes its Paused row
    reached, proceed = Event(), Event()

    def hold_before_the_paused_row(*args):
        reached.set()
        assert proceed.wait(timeout=30)
        return log_branch_paused(*args)

    with (
        parallel_workflow(executed, begin >> recording_step(executed, "A1"), begin >> recording_step(executed, "B1")),
        ThreadPoolExecutor(max_workers=2) as pool,
        patch("orchestrator.core.beta.parallel.executor.log_branch_paused", hold_before_the_paused_row),
    ):
        started = start(worker)
        set_engine_lock(True)
        pausing = pool.submit(_run_branch_inline, *started.tasks[0])
        assert reached.wait(timeout=30)

        # when: the engine is unpaused, and the unpause waits for the fork lock that the branch holds
        unpausing = pool.submit(unpause_engine, worker)
        deadline = time.monotonic() + 30
        while not a_session_waits_for_a_lock() and time.monotonic() < deadline:
            time.sleep(0.05)
        proceed.set()
        pausing.result(timeout=30)
        sent = unpausing.result(timeout=30)
        # the snapshot of this session is older than the commits of the threads, and a failed assert must not leave it
        db.session.rollback()

        # then: the Paused row is resumed and sent, whatever the isolation level
        assert [task[:3] for task in sent] == [started.tasks[0][:3]]
        assert branch_log(started.fork_step_id, 0) == [STARTED, PAUSED, RESUMED]
        db.session.rollback()


def test_a_branch_that_read_the_lock_before_an_unpause_took_the_fork_lock_does_not_pause(
    worker, executed, isolation_level
):
    """The unpause that commits between the snapshot of a pausing branch and its fork lock is not overlooked.

    At `REPEATABLE READ` the branch reads the lock of the engine in a snapshot from before the unpause. The unpause
    updates the fork row, so the branch is refused the lock, tries again, reads that the engine is unlocked, and goes
    on instead of writing a Paused row that nobody resumes.
    """
    # given: branch 0 has taken its snapshot, and waits right before it asks for the fork lock
    reached, proceed = Event(), Event()
    real_lock_row = executor.lock_row

    def lock_row_after_the_snapshot(model, primary_key):
        if model is ProcessStepTable and not reached.is_set():
            db.session.execute(text("SELECT 1"))
            reached.set()
            assert proceed.wait(timeout=30)
        return real_lock_row(model, primary_key)

    with (
        parallel_workflow(executed, begin >> recording_step(executed, "A1"), begin >> recording_step(executed, "B1")),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        started = start(worker)
        set_engine_lock(True)
        with patch("orchestrator.core.beta.parallel.executor.lock_row", lock_row_after_the_snapshot):
            running = pool.submit(_run_branch_inline, *started.tasks[0])
            assert reached.wait(timeout=30)
            # when: the engine is unpaused, and finds no Paused row to send
            sent = unpause_engine(worker)
            proceed.set()
            running.result(timeout=30)
        db.session.rollback()

        # then: the branch went on by itself and ended
        assert sent == []
        assert branch_log(started.fork_step_id, 0) == [STARTED, ran("A1"), DONE]
        db.session.rollback()


def test_branches_that_paused_before_the_parent_saved_are_sent_on_an_unpause(executed):
    """A fast worker can pause its branch while the parent is still `running`: the unpause finds the fork.

    The parent is skipped by the unpause, as it is dispatching, and the branches finish before it saves. The parent then
    finds the group resolved and continues in its own run.
    """

    def pause_then_unpause_before_the_parent_saves(_pstat, task: _RecordingTask, dispatched: list[tuple]) -> None:
        set_engine_lock(True)
        run_dispatched_branches(task, dispatched)
        assert [branch_log_of_task(args)[-1] for args in dispatched] == [PAUSED, PAUSED]
        unpause()
        run_dispatched_branches(task, dispatched)

    def branch_log_of_task(args: tuple) -> list[tuple[str, str]]:
        return branch_log(args[1], args[2])

    with parallel_workflow(executed, begin >> recording_step(executed, "A1"), begin >> recording_step(executed, "B1")):
        # when
        run = run_on_worker(WORKFLOW_KEY, before_parent_save=pause_then_unpause_before_the_parent_saves)

        # then: each branch was sent twice, the second time by the unpause, and the workflow completed
        assert_complete(run.result)
        assert sorted(args[2] for args in run.dispatched) == [0, 0, 1, 1]
        assert Counter(executed) == Counter(["A1", "B1", "After the group"])


def move_past_the_fork(process_id: UUID) -> None:
    """Give the process a later row in its main log, as after a retry, and let it run."""
    with db.database_scope():
        db.session.add(ProcessStepTable(process_id=process_id, name="Later step", status=StepStatus.SUCCESS, state={}))
        db.session.get_one(ProcessTable, process_id).last_status = ProcessStatus.RUNNING
        db.session.commit()


def unpause_engine_and_resume_only_the_branches(worker: Worker) -> list[tuple]:
    """Unpause the engine without resuming the running processes, and return the branch tasks that this sent."""
    set_engine_lock(False)
    resume_paused_branches()
    sent, worker.task.dispatched = worker.task.dispatched, []
    return sent


@pytest.mark.parametrize(
    ("change_process", "status_after", "unpause_the_engine"),
    [
        *(
            pytest.param(partial(end_process, ended_as=ended_as), ended_as, unpause_engine, id=ended_id)
            for ended_as, ended_id in [
                (ProcessStatus.ABORTED, "aborted"),
                (ProcessStatus.FAILED, "failed"),
                (ProcessStatus.API_UNAVAILABLE, "api_unavailable"),
                (ProcessStatus.INCONSISTENT_DATA, "inconsistent_data"),
                (ProcessStatus.COMPLETED, "completed"),
            ]
        ),
        pytest.param(
            move_past_the_fork,
            ProcessStatus.RUNNING,
            # The unpause of the engine also resumes the running processes, so only the branches are resumed here.
            unpause_engine_and_resume_only_the_branches,
            id="moved-past-the-fork",
        ),
    ],
)
def test_unpause_sends_no_branch_of_a_process_that_has_ended(
    worker, executed, change_process, status_after, unpause_the_engine
):
    """The fork of a process that has ended stays as it is, and so does one that the process went on past.

    The fork stayed `waiting` in both cases, but the process does not await it any more, so the scan of the unpause
    does not find it.
    """
    # given: both branches are paused, and the process ended or went on meanwhile
    with (
        paused_branches(worker, executed) as started,
        patch.object(pause, "_resume_paused_branches_of", wraps=pause._resume_paused_branches_of) as resumes_forks,
    ):
        change_process(started.process_id)

        # when
        sent = unpause_the_engine(worker)

        # then: the scan did not even take the fork
        assert sent == []
        resumes_forks.assert_not_called()
        assert resume_paused_branches() == 0
        assert [branch_log(started.fork_step_id, index)[-1] for index in (0, 1)] == [PAUSED, PAUSED]
        assert process_status(started.process_id) == status_after


def test_an_abort_between_the_scan_and_the_fork_lock_of_an_unpause_sends_no_branch(worker, executed, isolation_level):
    """An abort that commits after the unpause found the fork, and before it took the fork lock, is not undone."""
    # given: both branches are paused
    with paused_branches(worker, executed) as started, ThreadPoolExecutor(max_workers=1) as pool:
        resume_branches_of = pause._resume_paused_branches_of

        def abort_after_the_scan(fork_step_id: UUID) -> int:
            pool.submit(end_process, started.process_id, ProcessStatus.ABORTED).result(timeout=30)
            return resume_branches_of(fork_step_id)

        # when
        with patch("orchestrator.core.beta.parallel.pause._resume_paused_branches_of", abort_after_the_scan):
            sent = unpause_engine(worker)
        # the snapshot of this session is older than the commits of the threads, and a failed assert must not leave it
        db.session.rollback()

        # then
        assert sent == []
        assert [branch_log(started.fork_step_id, index)[-1] for index in (0, 1)] == [PAUSED, PAUSED]
        assert process_status(started.process_id) == ProcessStatus.ABORTED
        db.session.rollback()


def test_unpause_with_a_failing_send_reports_what_was_sent_and_what_was_not_tried(worker, executed):
    """The count is that of the sends that succeeded, and the log names the branch that failed and the ones left."""
    # given: three paused branches, and a broker that takes the first task only
    with parallel_workflow(
        executed,
        begin >> recording_step(executed, "A1"),
        begin >> recording_step(executed, "B1"),
        begin >> recording_step(executed, "C1"),
    ):
        started = start(worker)
        set_engine_lock(True)
        run_tasks(*started.tasks)
        broker = MagicMock()
        broker.delay.side_effect = [None, ConnectionError("broker down"), None]

        # when
        with (
            patch("orchestrator.core.services.tasks.get_celery_task", return_value=broker),
            capture_logs() as logs,
        ):
            unpause()

        # then: the unpause tried the first and the second branch, and left the third
        assert broker.delay.call_count == 2
        (error,) = [log for log in logs if log["log_level"] == "error"]
        assert (error["failed_branch"], error["not_tried"]) == (1, [2])
        assert resume_paused_branches() == 0
        assert [branch_log(started.fork_step_id, index)[-1] for index in range(3)] == [RESUMED] * 3


def test_concurrent_unpauses_resume_each_paused_branch_once(worker, executed):
    """Two unpauses that reach the fork lock together write one Resumed row and send one task for each paused branch."""
    # given: both branches are paused
    with paused_branches(worker, executed) as started:
        set_engine_lock(False)
        at_the_lock = Barrier(2, timeout=30)
        real_lock_row = pause.lock_row

        def lock_row_together(model, primary_key):
            if model is ProcessStepTable:
                at_the_lock.wait()
            return real_lock_row(model, primary_key)

        def unpause_in_a_scope() -> int:
            with db.database_scope():
                return resume_paused_branches()

        # when
        with (
            patch("orchestrator.core.beta.parallel.pause.lock_row", lock_row_together),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            sent = [future.result(timeout=60) for future in [pool.submit(unpause_in_a_scope) for _ in range(2)]]

        # then
        assert sorted(sent) == [0, 2]
        assert sorted(task[2] for task in worker.task.dispatched) == [0, 1]
        db.session.expire_all()
        assert [branch_log(started.fork_step_id, index) for index in (0, 1)] == [[STARTED, PAUSED, RESUMED]] * 2


def test_a_step_group_that_fails_after_the_resume_fails_the_branch(worker, executed) -> None:
    """The group goes on in its own row, so a failing sub-step fails the branch, whatever marker row comes last."""

    @step("G2 fails")
    def fails() -> dict:
        raise RuntimeError("sub-step failed")

    # given: the branch is paused in its group after the first sub-step
    group = step_group("G", begin >> recording_step(executed, "G1", pauses_engine=True) >> fails)
    with parallel_workflow(executed, begin >> group, begin >> recording_step(executed, "B1")):
        started = start(worker)
        run_tasks(started.tasks[1], started.tasks[0])

        # when
        run_tasks(*unpause_engine(worker))

        # then
        assert [(name, status) for name, status in branch_log(started.fork_step_id, 0)] == [
            STARTED,
            ("G", StepStatus.FAILED),
            PAUSED,
            RESUMED,
        ]
        progress = branch_progress(started.fork_step_id)
        assert progress[0][0] is BranchProgress.FAILED
        fork_step = db.session.get_one(ProcessStepTable, started.fork_step_id)
        assert (fork_step.status, fork_step.branches_completed) == (StepStatus.FAILED, 2)
        assert worker.resumes.process_ids == []
        # and: the branch has ended, so it is not sent again although the Resumed row is its latest row
        assert worker.task.dispatched == []


def test_a_branch_redelivered_after_a_sub_step_that_ran_after_the_resume_continues_from_that_sub_step(
    worker, executed
) -> None:
    """The group row holds the state of the last sub-step: a redelivery does not go back to the Resumed state."""
    crashes = [True]

    @step("G3 crashes once")
    def crashes_once() -> dict:
        executed.append("G3")
        if crashes:
            crashes.pop()
            raise SystemExit("the worker died")
        return {"G3": True}

    # given: the branch is resumed, runs G2 and dies in G3
    group = step_group(
        "G",
        begin >> recording_step(executed, "G1", pauses_engine=True) >> recording_step(executed, "G2") >> crashes_once,
    )
    with parallel_workflow(executed, begin >> group, begin >> recording_step(executed, "B1")):
        started = start(worker)
        run_tasks(started.tasks[1], started.tasks[0])
        (resent,) = unpause_engine(worker)
        with pytest.raises(SystemExit):
            _run_branch_inline(*resent)
        db.session.expire_all()
        assert branch_log(started.fork_step_id, 0) == [STARTED, ran("G"), PAUSED, RESUMED]

        # when the task is delivered again
        run_tasks(resent)

        # then: G2 is not run again
        assert executed == ["B1", "G1", "G2", "G3", "G3"]
        assert branch_log(started.fork_step_id, 0) == [STARTED, ran("G"), PAUSED, RESUMED, DONE]
        assert worker.resumes.process_ids == [started.process_id]


def test_a_worker_whose_row_lost_the_position_to_a_marker_row_goes_on_instead_of_failing(worker, executed):
    """A duplicate worker paused the branch and an unpause resumed it, while this worker was in a step: no failure."""
    once = [True]

    def pause_and_resume_as_another_worker() -> dict:
        if once:
            once.pop()
            with db.database_scope(), transactional(db, structlog.get_logger()):
                position = branch_position(fork_step_id[0], 0, StepList())
                dblogstep = make_branch_dblogstep(process_id[0], fork_step_id[0], 0, SYSTEM_USER, position.order_id)
                log_branch_paused(dblogstep, Success({ENGINE_PAUSED_KEY: True}))
                write_branch_resumed_rows(process_id[0], fork_step_id[0], SYSTEM_USER)
        executed.append("A1")
        return {"A1": True}

    process_id, fork_step_id = [], []
    slow = step("A1")(pause_and_resume_as_another_worker)

    # given
    with parallel_workflow(executed, begin >> slow, begin >> recording_step(executed, "B1")):
        started = start(worker)
        process_id.append(started.process_id)
        fork_step_id.append(started.fork_step_id)

        # when
        run_tasks(*started.tasks)

        # then: the step ran again after the conflict, and the branch ended
        assert [name for name, _status in branch_log(started.fork_step_id, 0)] == [
            "Start",
            "Paused",
            "Resumed",
            "A1",
            "Done",
        ]
        assert all(status != StepStatus.FAILED for _name, status in branch_log(started.fork_step_id, 0))
        assert worker.resumes.process_ids == [started.process_id]


def test_a_step_named_paused_that_suspends_is_a_failed_step_not_a_pause(worker, executed):
    """Only the Paused row that the engine pause writes has the marker, so a user step with that name is a step."""
    paused_by_the_user = make_step_function(lambda state: Suspend(state), "Paused")

    with parallel_workflow(executed, begin >> paused_by_the_user, begin >> recording_step(executed, "B1")):
        started = start(worker)

        # when
        run_tasks(*started.tasks)

        # then: the branch failed on its step, and the group failed: nothing is paused
        assert branch_log(started.fork_step_id, 0) == [STARTED, ("Paused", StepStatus.SUSPEND)]
        assert branch_progress(started.fork_step_id)[0][0] is BranchProgress.FAILED
        assert db.session.get_one(ProcessStepTable, started.fork_step_id).status == StepStatus.FAILED
        assert resume_paused_branches() == 0


def test_no_step_of_a_resumed_branch_sees_the_marker_of_the_markers_rows(worker, executed) -> None:
    """The state a step gets is that of the step before the Paused row, without the key that tells a marker row."""
    seen: list[set[str]] = []

    @step("Sees its state")
    def sees_its_state(state: dict) -> dict:
        seen.append(set(state))
        return {}

    with parallel_workflow(
        executed,
        begin >> recording_step(executed, "A1", pauses_engine=True) >> sees_its_state,
        begin >> recording_step(executed, "B1"),
    ):
        started = start(worker)
        run_tasks(*started.tasks)

        # when
        run_tasks(*unpause_engine(worker))

        # then
        assert len(seen) == 1
        assert BRANCH_MARKER_KEY not in seen[0]


def write_a_branch_row_held_between_its_flushes(
    process_id: UUID, fork_step_id: UUID, reached: Event, proceed: Event
) -> None:
    """Write a row after the Start row of branch 0 as a branch does, held between its two flushes.

    The row waits for ``proceed`` after the flush of the step row, before the flush of its relation row. The first
    flush takes a share lock on the process row, through the foreign key of the step row; the second takes one on the
    fork row, through the foreign key of the relation row. The row is committed when ``proceed`` is set.
    """

    def hold_after_the_first_flush(*_args) -> None:
        if not reached.is_set():
            reached.set()
            assert proceed.wait(timeout=30)

    with db.database_scope():
        event.listen(db.session, "after_flush", hold_after_the_first_flush)
        dblogstep = make_branch_dblogstep(process_id, fork_step_id, 0, SYSTEM_USER, 0)
        with transactional(db, structlog.get_logger(__name__)):
            dblogstep(step_of_a_branch_write, Success({}))


step_of_a_branch_write = make_step_function(lambda state: Success(state), "A branch write")


def decide_the_fork_save_of(process_id: UUID, fork_step_id: UUID) -> None:
    """Take the decision of the parent's save in a database scope of its own, and end its transaction."""
    with db.database_scope():
        decide_fork_save(process_id, fork_step_id)
        db.session.commit()


def unpause_the_branches_in_a_scope() -> None:
    with db.database_scope():
        resume_paused_branches()


@pytest.mark.parametrize(
    "locks_the_fork_and_the_process",
    [
        pytest.param(decide_the_fork_save_of, id="the-save-of-the-parent"),
        pytest.param(lambda *_: unpause_the_branches_in_a_scope(), id="an-unpause"),
    ],
)
def test_a_transaction_that_locks_the_fork_and_the_process_does_not_deadlock_with_a_branch_write(
    worker, executed, isolation_level, locks_the_fork_and_the_process
):
    """The lock on the fork and process rows does not conflict with the share locks of the rows a branch writes.

    A branch that writes a row takes a share lock on the process row, then one on the fork row: the foreign keys of the
    step row and of the relation row. A transaction that locks the fork row and then the process row, as the save of the
    parent and an unpause do, would wait for the first and be waited for on the second, unless its lock is one that
    leaves the share locks of foreign keys alone.
    """
    # given: a branch has written the step row of its next row, and waits before it writes the relation row
    reached, proceed = Event(), Event()
    with (
        parallel_workflow(executed, begin >> recording_step(executed, "A1"), begin >> recording_step(executed, "B1")),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        started = start(worker)
        writing = pool.submit(
            write_a_branch_row_held_between_its_flushes, started.process_id, started.fork_step_id, reached, proceed
        )
        assert reached.wait(timeout=30)

        # when: the other transaction locks the fork row and the process row, and is then waited for by the branch
        locking = pool.submit(locks_the_fork_and_the_process, started.process_id, started.fork_step_id)
        deadline = time.monotonic() + 30
        while not (locking.done() or a_session_waits_for_a_lock()) and time.monotonic() < deadline:
            time.sleep(0.05)
        proceed.set()

        # then: both finish, instead of one of them being rolled back for a deadlock
        locking.result(timeout=30)
        writing.result(timeout=30)
        db.session.rollback()
