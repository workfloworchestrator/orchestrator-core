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

"""Parallel branch execution support for distributed workers.

Handles:
- Executing a single branch in a worker task
- The join: counting the finished branches under the fork row lock
- Resolving the fork row and resuming the parent workflow once every branch has finished
- The parent's side of the same decision: how it saves its result when a join or an abort came first
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from enum import StrEnum
from functools import partial
from typing import NamedTuple, TypeVar
from uuid import UUID

import structlog
from psycopg.errors import SerializationFailure
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from structlog.stdlib import BoundLogger

from orchestrator.core.beta.parallel.branching import (
    BranchPauseError,
    BranchPosition,
    BranchPositionChangedError,
    BranchProgress,
    branch_position,
    branch_progress,
    escalate_step_group_failure,
    is_branch_resumed,
    log_branch_done,
    log_branch_paused,
    log_branch_step_failure,
    make_branch_dblogstep,
    reconstruct_branch,
)
from orchestrator.core.beta.parallel.lock import BranchLock, branch_lock
from orchestrator.core.db import EngineSettingsTable, ProcessStepTable, ProcessTable, WorkflowTable, db
from orchestrator.core.db.database import transactional
from orchestrator.core.services.processes import (
    ForkSave,
    is_latest_main_log_step,
    record_step_outcome,
    set_process_status,
)
from orchestrator.core.workflow import (
    STOPPED_PROCESS_STATUSES,
    Abort,
    Complete,
    Failed,
    Process,
    ProcessStat,
    ProcessStatus,
    Step,
    StepList,
    StepLogFuncInternal,
    StepStatus,
    Success,
    Workflow,
    _can_run_next_step,
    _exec_step,
    _find_step_by_group_name,
    _with_engine_paused,
    _without_engine_paused,
    cond_bind,
    done,
    invalidate_status_counts,
    is_paused,
    process_stat_var,
    step_log_fn_var,
)
from pydantic_forms.types import State

logger = structlog.get_logger(__name__)

#: How often a transaction is tried when the database refuses it with a serialization failure.
_SERIALIZATION_ATTEMPTS = 5

#: The result of the parallel step when the process was stopped before the parent saved it, per status in
#: ``STOPPED_PROCESS_STATUSES``: aborted by a user, or completed.
_STOPPED_PROCESS_RESULTS: dict[str, Callable[[State], Process]] = {
    ProcessStatus.ABORTED: Abort,
    ProcessStatus.COMPLETED: Complete,
}

T = TypeVar("T")


class _BranchRun(StrEnum):
    """How the run of a branch under its lock ended, which tells its task what to do after it released the lock."""

    #: The branch has ended or paused, or had no step to run: the task joins.
    STOPPED = "stopped"
    #: The process was stopped, or the row that ends the branch could not be written: the task does nothing more.
    UNFINISHED = "unfinished"
    #: The worker lost the lock of the branch: it ran nothing more, and the task sends the branch again.
    LOCK_LOST = "lock_lost"


class _BranchCursor(NamedTuple):
    """Where the step loop of a branch is."""

    #: The result to use for the next step.
    result: Process
    #: The position of the next step in the step list of the branch. For the Done row, it is ``len(branch)``.
    step_index: int
    #: The logger of the next step. It writes the row of that step after the latest row of the branch.
    dblogstep: StepLogFuncInternal


def _resolve_parallel_step_from_db(fork_step_id: UUID, process_id: UUID) -> tuple[Step, Workflow]:
    """Derive the parallel step and the workflow from the fork step in DB.

    The fork step's ``name`` stores the parallel group name, and the process's
    workflow relationship provides the workflow key. This avoids passing workflow
    metadata through the Celery task arguments.

    An unknown fork step is rejected here with ``ValueError``.

    Returns:
        (parallel_step, workflow)
    """
    from orchestrator.core.workflows import get_workflow

    with transactional(db, logger):
        parallel_group_name = db.session.scalar(
            select(ProcessStepTable.name).where(ProcessStepTable.step_id == fork_step_id)
        )
        workflow_key = db.session.scalar(
            select(WorkflowTable.name).join(ProcessTable.workflow).where(ProcessTable.process_id == process_id)
        )
    if parallel_group_name is None:
        raise ValueError(f"Fork step {fork_step_id} not found")
    if workflow_key is None:
        raise ValueError(f"Process {process_id} not found")

    wf = get_workflow(workflow_key)
    if wf is None:
        raise ValueError(f"Workflow '{workflow_key}' not found")

    parallel_step = _find_step_by_group_name(wf.steps, parallel_group_name)
    if parallel_step is None:
        raise ValueError(f"Parallel group '{parallel_group_name}' not found in workflow '{workflow_key}'")

    return parallel_step, wf


def _resolve_branch_from_db(fork_step_id: UUID, process_id: UUID, branch_index: int) -> tuple[Step, StepList, Workflow]:
    """Derive the parallel step, its branch step list, and the workflow from the fork step in DB.

    An unknown fork step is rejected here with ``ValueError``, before the branch runs.

    Returns:
        (parallel_step, branch_step_list, workflow)
    """
    parallel_step, wf = _resolve_parallel_step_from_db(fork_step_id, process_id)
    return parallel_step, reconstruct_branch(parallel_step, branch_index), wf


def run_branch(*, process_id: UUID, fork_step_id: UUID, branch_index: int, current_user: str) -> None:
    """Execute a single parallel branch in a distributed worker.

    Derives the parallel step and its branch step list from the fork step in DB, then runs the branch with DB
    logging. After its last step the branch writes a Done row, from the result of that step, so with exactly the
    state the step left; a failed step ends the branch on its failed row. Then the branch calls :func:`_join`.

    A branch of a process that was stopped (aborted or completed) runs nothing more: it checks the status of the
    process, read again, when it starts and before each step, writes no row and does not join. A step that is running
    always finishes.

    A branch checks that the workflow engine is not paused before each step. When it is, the branch writes a Paused row
    with its current state instead, and joins: a paused branch is not finished, so the fork stays in flight. A step
    that is running always finishes. The Paused row is written under the lock of the fork row, after the lock of the
    engine is read again, see :func:`_log_pause`. An unpause sends the branch again after it wrote a Resumed row, see
    :func:`orchestrator.core.beta.parallel.pause.resume_paused_branches`, and the branch continues after the last step
    before the Paused row, with the state of that step.

    A branch task can be delivered more than once. A branch that is done, failed or paused has nothing left to run: its
    task only joins, which counts the branch once and does nothing when the fork row is resolved already, and it also
    completes the join of a worker that died after it wrote the last row of its branch. A branch that a worker left
    unfinished continues after the last step of its latest attempt, with the state of that step.

    When writing the log transaction of a step fails, at a flush or at the commit, the transaction is rolled back and
    the failure is written as the row of that step, once, in a new transaction; the branch is then failed and joins. The
    Done row is handled the same way. An exception that is not a failure to write a row (for example a step that
    returns a result a branch does not support) fails the branch at the step that raised, unless that step has its row
    after all (a commit whose acknowledgement was lost, or a row that another worker running the same branch wrote),
    see :func:`_recover_branch`. When the failed row cannot be written either, the task logs it and does not join: the
    branch stays at its last durable position, which is pending when no step row was written, and a redelivery
    continues from there.

    One worker at a time runs a branch: the task takes the lock of the branch before it reads the position of the
    branch, and holds it until the branch has ended or paused, see :func:`branch_lock`. A task that finds the lock
    taken does nothing, as the worker that holds it runs the branch and joins. The lock of a worker that died is free
    again, so a redelivery continues the branch.

    A worker that loses the connection of its lock stops before its next step, and before the next sub-step of a step
    group, without a row and without a join: another worker can have taken the branch. Its task sends the branch
    again, so that the branch continues under a new lock. Only a step that is running at that moment can run a second
    time in another worker, and its write is then refused because the other took the position, see
    :func:`make_branch_dblogstep`.

    An unpause can send the branch while the worker that paused it still holds the lock, and that task then does
    nothing. So a task that stopped sends the branch again when it finds a Resumed row as the latest row of the branch
    after it released the lock, see :func:`_send_again`. That check does not depend on the join: the task sends the
    branch also when the join raises. A task that runs at the same time as the join is safe, because the join counts
    each branch once under the lock of the fork row.

    Raises:
        ValueError: If the fork step is unknown, or has no Start row for the branch.
    """
    with branch_lock(fork_step_id, branch_index) as lock:
        if lock is None:
            # The session of the worker can still be in the transaction of an earlier task. End it here.
            db.session.rollback()
            logger.info("Another worker runs the branch, this task does nothing", branch_index=branch_index)
            return
        run = _run_locked_branch(process_id, fork_step_id, branch_index, current_user, lock)
    resumed = False
    if run is _BranchRun.STOPPED:
        # The Resumed row is read after the lock was released, so in a new transaction: a task that an unpause sent
        # before that found the lock taken, and its Resumed row is committed before it is sent. The check comes before
        # the join, so a join that raises does not skip the send.
        db.session.rollback()
        resumed = is_branch_resumed(fork_step_id, branch_index)
    try:
        if run is _BranchRun.STOPPED:
            _join(process_id, fork_step_id, current_user)
    finally:
        if run is _BranchRun.LOCK_LOST or resumed:
            _send_again(process_id, fork_step_id, branch_index, current_user)


def _run_locked_branch(
    process_id: UUID, fork_step_id: UUID, branch_index: int, current_user: str, lock: BranchLock
) -> _BranchRun:
    """Run a branch from its position, read under ``lock``, and return how that run ended.

    The session of a worker outlives its tasks, and can still be in the transaction of an earlier one. That transaction
    is ended first: at `REPEATABLE READ` it would read the position of the branch from before the lock was taken, and
    the steps that another worker ran since then would run again.

    Raises:
        ValueError: If the fork step is unknown, or has no Start row for the branch.
    """
    db.session.rollback()
    # One transaction for the reads that start the run.
    with transactional(db, logger):
        parallel_step, branch, wf = _resolve_branch_from_db(fork_step_id, process_id, branch_index)
        position = branch_position(fork_step_id, branch_index, branch)
        stopped = _process_was_stopped(process_id)
    if stopped:
        logger.info(
            "The process was stopped, the branch does not run",
            branch_index=branch_index,
            parallel_group=parallel_step.name,
        )
        return _BranchRun.UNFINISHED
    if position.progress.is_stopped:
        logger.info("Branch has no step to run", branch_index=branch_index, parallel_group=parallel_step.name)
        return _BranchRun.STOPPED

    # A step finds its process and its user in process_stat_var, in a branch as in the workflow itself. state and log
    # are placeholders, because the branch runs its own step list (and its own step log) rather than the workflow's.
    pstat = ProcessStat(
        process_id=process_id,
        workflow=wf,
        state=Success(position.state),
        log=wf.steps,
        current_user=current_user,
    )
    process_stat_var.set(pstat)

    return _run_branch_steps(process_id, fork_step_id, branch_index, branch, position, current_user, lock)


def _run_branch_steps(
    process_id: UUID,
    fork_step_id: UUID,
    branch_index: int,
    branch: StepList,
    position: BranchPosition,
    current_user: str,
    lock: BranchLock,
) -> _BranchRun:
    """Run the steps of ``branch`` from ``position`` and end the branch with its Done row, or stop it with a Paused row.

    The steps run one at a time, so the step this invocation attempts is always known. After its last step the
    branch writes its Done row, from the result of that step; a step that does not let the branch go on (see
    :func:`_can_run_next_step`) is the end of the branch, and so is a step that the paused engine did not run, which
    leaves a Paused row (see :func:`_exec_branch_step`). A step catches its own failure, so what escapes is not a
    failure of a step. It is the log transaction of the attempted row (the flush of its rows or the commit, also of the
    Done row), or the conversion of a step's result before that result is logged. :func:`_recover_branch` then decides
    from the rows, and the branch goes on from the position it returns, with a step logger created there.

    A branch of a process that was stopped is stopped before its next step, without a row, and so is a branch whose
    worker lost ``lock``, see :func:`_stopped_before_step`. A step group stops before its next sub-step when the lock
    is lost, see :func:`_stop_group_without_lock`. A run that ends without the lock is a lost lock, whatever it wrote:
    the task that is sent again joins a branch that has ended.

    Returns:
        How the run ended: the branch has ended or paused and can join, it is unfinished (the row that ends it could
        not be written, which is logged, or the process was stopped), or the lock was lost.
    """
    new_dblogstep = partial(make_branch_dblogstep, process_id, fork_step_id, branch_index, current_user)
    consolelogger = cond_bind(logger, position.state, "reporter", "created_by")
    # A copy of the state, here and where the branch goes on from a recovered position: it is the dict of a row that the
    # session holds, which a step that changes its input in place must not change.
    cursor = _BranchCursor(Success(deepcopy(position.state)), position.steps_done, new_dblogstep(position.order_id))
    with _step_groups_log_through(_stop_group_without_lock(cursor.dblogstep, lock)):
        while _can_run_next_step(cursor.result):
            if (stopped := _stopped_before_step(process_id, branch_index, lock)) is not None:
                return stopped
            next_ = _run_branch_step(fork_step_id, branch_index, branch, cursor, new_dblogstep, consolelogger, lock)
            if isinstance(next_, _BranchRun):
                return next_
            cursor = next_
    return _run_that_stopped(lock)


def _run_branch_step(
    fork_step_id: UUID,
    branch_index: int,
    branch: StepList,
    cursor: _BranchCursor,
    new_dblogstep: Callable[[int], StepLogFuncInternal],
    consolelogger: BoundLogger,
    lock: BranchLock,
) -> _BranchCursor | _BranchRun:
    """Run the step at ``cursor``, or write the Done row after the last step, and return where the branch goes on.

    What escapes the step is not a failure of the step, see :func:`_run_branch_steps`: :func:`_recover_branch` then
    decides from the rows. The branch goes on from the position it returns, with a step logger created there.

    Returns:
        The cursor of the next step, or how the run ended when the branch does not go on after a recovery.
    """
    writes_done_row = cursor.step_index >= len(branch)
    step_ = done[0] if writes_done_row else branch[cursor.step_index]
    try:
        result = (
            log_branch_done(cursor.dblogstep, cursor.result)
            if writes_done_row
            else _exec_branch_step(fork_step_id, cursor.result, step_, cursor.dblogstep, consolelogger, lock)
        )
    except Exception as e:
        _log_branch_write_error(branch_index, step_, e)
        recovered = _recover_branch(fork_step_id, branch_index, branch, new_dblogstep, step_, cursor.step_index, e)
        if recovered is None:
            logger.error("The branch stays unfinished", branch_index=branch_index, step_name=step_.name)
            return _BranchRun.UNFINISHED
        if recovered.progress.is_stopped:
            return _BranchRun.STOPPED
        dblogstep = new_dblogstep(recovered.order_id)
        step_log_fn_var.set(_stop_group_without_lock(dblogstep, lock))
        return _BranchCursor(Success(deepcopy(recovered.state)), recovered.steps_done, dblogstep)
    return cursor._replace(result=result, step_index=cursor.step_index + 1)


def _run_that_stopped(lock: BranchLock) -> _BranchRun:
    """Return how a run ended whose branch has ended or paused: it joins, unless its worker lost ``lock`` meanwhile."""
    return _BranchRun.STOPPED if lock.is_held() else _BranchRun.LOCK_LOST


def _stopped_before_step(process_id: UUID, branch_index: int, lock: BranchLock) -> _BranchRun | None:
    """Return how a branch stops before its next step, or ``None`` when that step runs.

    A worker that lost ``lock`` does not know whether another worker took the branch, so it runs nothing more. A branch
    of a process that was stopped runs nothing more either.
    """
    if not lock.is_held():
        logger.warning("The lock of the branch was lost, the branch stops in this worker", branch_index=branch_index)
        return _BranchRun.LOCK_LOST
    if _process_was_stopped(process_id):
        logger.info("The process was stopped, the branch stops", branch_index=branch_index)
        return _BranchRun.UNFINISHED
    return None


def _stop_group_without_lock(dblogstep: StepLogFuncInternal, lock: BranchLock) -> StepLogFuncInternal:
    """Wrap ``dblogstep``, the logger of the sub-steps of a step group, so that the group stops when ``lock`` is lost.

    The loop of a group stops at a result that carries the marker of the paused engine, as it does for a pause. The
    marker is added to the result that the logger returns, after the row of the sub-step that ran was written, so the
    row does not hold it and the group goes on after that sub-step when the branch runs again.
    """

    def log(step_: Step, p: Process) -> Process:
        logged = dblogstep(step_, p)
        return logged if lock.is_held() else _with_engine_paused(logged)

    return log


def _send_again(process_id: UUID, fork_step_id: UUID, branch_index: int, current_user: str) -> None:
    """Send the task of a branch again, for the branch to continue under a lock that is taken again.

    A task that finds the lock of its branch taken does nothing, and the task that stopped is not delivered again, so
    without this the branch has no task left: when its worker lost the lock, and when an unpause sent the branch while
    the worker that paused it still held the lock. A task that is sent for a branch that runs already, or has ended,
    runs no step.

    This starts a new transaction, because the session can be in a failed transaction after the connection trouble that
    ended the lock. A send that still fails leaves the branch without a task, as in
    :func:`orchestrator.core.beta.parallel.pause.resume_paused_branches`.
    """
    db.session.rollback()
    with transactional(db, logger):
        is_task = db.session.scalar(select(ProcessTable.is_task).where(ProcessTable.process_id == process_id))
    logger.info("The branch is sent again", branch_index=branch_index)
    dispatch_branches(process_id, fork_step_id, current_user, bool(is_task), [branch_index])


def _process_was_stopped(process_id: UUID) -> bool:
    """Return whether the process was aborted or has completed, from its status read again: its branches stop."""
    with transactional(db, logger):
        status = db.session.scalar(select(ProcessTable.last_status).where(ProcessTable.process_id == process_id))
    return status in STOPPED_PROCESS_STATUSES


def _exec_branch_step(
    fork_step_id: UUID,
    process: Process,
    step_: Step,
    dblogstep: StepLogFuncInternal,
    consolelogger: BoundLogger,
    lock: BranchLock,
) -> Process:
    """Execute ``step_`` for a branch, and write the Paused row of the branch when the paused engine did not run it.

    The result of a step that was not run carries the marker that :func:`is_paused` tests for, which stops the step
    loop of the branch. When the engine was unpaused meanwhile, see :func:`_log_pause`, the step is offered again.
    A worker that lost ``lock`` writes no Paused row and offers the step to nothing: the marker then stops the branch
    in this worker, also when it is the marker of a step group that stopped for the lock, see
    :func:`_stop_group_without_lock`.
    """
    result = _exec_step(process, step_, escalate_step_group_failure(dblogstep), consolelogger)
    if is_paused(result) and lock.is_held() and not _log_pause(fork_step_id, dblogstep, result):
        return _exec_branch_step(fork_step_id, _without_engine_paused(result), step_, dblogstep, consolelogger, lock)
    return result


def _log_pause(fork_step_id: UUID, dblogstep: StepLogFuncInternal, paused: Process) -> bool:
    """Write the Paused row of a branch, unless the engine is not paused any more, and return whether it was written.

    The engine's lock was read by the step that did not run, in a transaction that ended before this one. An unpause
    that came in between finds no Paused row to resume, so the row is written under the lock of the fork row, which
    that unpause takes as well, and only when the lock of the engine is still set when it is read again: the unpause
    cleared it before it took the fork lock. The fork row is also touched, see :func:`touch_fork_row`.

    Raises:
        BranchPositionChangedError: If the position of the row was taken by another worker.
        BranchPauseError: If the row could not be written for another reason: the branch stays at its last durable
            position, as no step failed.
    """
    try:
        with transactional(db, logger):
            # Only the lock is tried again after a serialization failure: the logger has taken its position when it
            # wrote the row, so the write cannot be replayed.
            retry_on_serialization_failure(partial(lock_row, ProcessStepTable, fork_step_id))
            if not db.session.scalar(select(EngineSettingsTable.global_lock)):
                logger.info("The workflow engine is not paused any more, the branch goes on")
                return False
            touch_fork_row(fork_step_id)
            log_branch_paused(dblogstep, paused)
            return True
    except BranchPositionChangedError:
        raise
    except Exception as e:
        raise BranchPauseError(str(e)) from e


def touch_fork_row(fork_step_id: UUID) -> None:
    """Update the fork row without a change, so that a transaction at `REPEATABLE READ` that locks it later is refused.

    A transaction that took its snapshot before this one commits is refused the row lock with a serialization failure,
    which makes it read again. A pause and an unpause both do this, so that neither acts on a read that the other made
    stale: the lock of the engine that a pause reads again can come from a snapshot from before the unpause, and an
    unpause that waited for the fork lock then reads the Paused row when it tries again.
    """
    db.session.execute(
        update(ProcessStepTable)
        .where(ProcessStepTable.step_id == fork_step_id)
        .values(branches_completed=ProcessStepTable.branches_completed)
    )


@contextmanager
def _step_groups_log_through(dblogstep: StepLogFuncInternal) -> Iterator[None]:
    """Let the step groups of a branch log through ``dblogstep``, the step logger of the branch, for the block.

    A step group reads its logger from ``step_log_fn_var``. The branch task sets no other logger, so without this a
    group finds none on a fresh worker, and the logger of another process on a worker that ran one before. The branch
    sets the variable again when it creates a new logger. The value from before the block is restored afterwards.
    """
    token = step_log_fn_var.set(dblogstep)
    try:
        yield
    finally:
        step_log_fn_var.reset(token)


def _log_branch_write_error(branch_index: int, step_: Step, error: Exception) -> None:
    """Log what escaped the attempted row of a branch: a row of another worker at its position is no failure."""
    if isinstance(error, BranchPositionChangedError):
        logger.info("Another worker wrote a row of the branch first", branch_index=branch_index, step_name=step_.name)
    else:
        logger.error(
            "Worker branch execution failed", branch_index=branch_index, step_name=step_.name, error=str(error)
        )


def _recover_branch(
    fork_step_id: UUID,
    branch_index: int,
    branch: StepList,
    new_dblogstep: Callable[[int], StepLogFuncInternal],
    step_: Step,
    index: int,
    error: Exception,
) -> BranchPosition | None:
    """Recover a branch whose row for ``step_``, the step at ``index`` (``len(branch)`` for the Done row), raised.

    The rows only tell what recovery is needed. When the branch has a row for the attempted step, or has ended or
    paused, that row is durable: the commit succeeded and its acknowledgement was lost, or another worker that runs the
    same branch wrote it. The attempted step did not fail then, and the branch goes on after its latest row. A step
    group that is in progress at the attempted position is the same: when the write that raised is a position
    conflict, another worker wrote that row, and the group goes on from it instead of being failed over the row of the
    other worker. So is a position conflict with a Paused or a Resumed row, which an unpause wrote.
    A Paused row that could not be written is no failed step, as the step did not run: the branch stays at its last
    durable position. Otherwise the attempted step is written as failed, at the position read here. When another worker
    took that position meanwhile, the write is refused and the rows decide again, see :func:`make_branch_dblogstep`.

    Returns:
        The position of the branch to go on from, which has ended when the failed row was written, or ``None`` when
        the failed row could not be written: the branch then stays at its last durable position.
    """
    db.session.rollback()
    position = branch_position(fork_step_id, branch_index, branch)
    if _attempted_step_did_not_fail(position, index, error):
        logger.info("The branch has a row for the step already, it goes on after it", branch_index=branch_index)
        return position
    if isinstance(error, BranchPauseError):
        return None
    try:
        log_branch_step_failure(
            new_dblogstep(position.order_id), step_, error, replaces_latest_row=position.step_group_in_progress
        )
    except BranchPositionChangedError as e:
        _log_branch_write_error(branch_index, step_, e)
        return _recover_branch(fork_step_id, branch_index, branch, new_dblogstep, step_, index, error)
    except Exception:
        logger.exception("Failed to save the failure of a branch step", step_name=step_.name, branch_index=branch_index)
        return None
    return branch_position(fork_step_id, branch_index, branch)


def _attempted_step_did_not_fail(position: BranchPosition, index: int, error: Exception) -> bool:
    """Return whether the rows of a branch show that the attempted step at ``index`` did not fail.

    The branch has a row for it, or has ended or paused. Otherwise it is a position conflict with a row that no step of
    the branch wrote, or with the row of a step group in progress: those are conflicts, not failures of the step.
    """
    is_conflict = isinstance(error, BranchPositionChangedError)
    return (
        position.progress.is_stopped
        or position.steps_done > index
        or (is_conflict and (position.step_group_in_progress or position.latest_row_is_marker))
    )


def _failed_branch(progress: dict[int, tuple[BranchProgress, UUID]]) -> tuple[int, ProcessStepTable] | None:
    """Return the index and the latest row of the failed branch with the lowest index, or ``None`` when none failed.

    The row is loaded here, and only for that branch: the classification of the branches loads no state.
    """
    return next(
        (
            (branch_index, db.session.get_one(ProcessStepTable, step_id))
            for branch_index, (branch_status, step_id) in progress.items()
            if branch_status is BranchProgress.FAILED
        ),
        None,
    )


def _resolve_fork_step(fork_step: ProcessStepTable, progress: dict[int, tuple[BranchProgress, UUID]]) -> Process | None:
    """Resolve the parallel block in the DB, once every branch has finished.

    The fork row IS the main-log entry for the parallel step (see ``_main_log_steps``),
    so resolving the parallel block means updating only that row. When a branch failed, the group fails: the fork row
    takes the state of the failed branch with the lowest index as it is, so its error is visible on the main log.
    Otherwise the fork row keeps the state it was created with: the state the parallel step got, without the item seed
    of any branch. ``progress`` is what the join counted, so counting and resolving use the same classification of the
    branches.

    Returns the failure of the group to record on the process (see :func:`_failure_of_branch`), or ``None`` when every
    branch succeeded.

    Does not commit: the caller commits the fork update together with the count of finished branches, and records the
    group's outcome or resumes the parent workflow afterwards.
    """
    failed_branch = _failed_branch(progress)
    if failed_branch is None:
        fork_step.status = StepStatus.SUCCESS
        return None

    branch_index, failed_row = failed_branch
    fork_step.status = StepStatus.FAILED
    fork_step.state = failed_row.state
    return _failure_of_branch(branch_index, failed_row)


def _failure_of_branch(branch_index: int, failed_row: ProcessStepTable) -> Failed:
    """Return the failure of the group that is recorded on the process, built from the row a branch failed on.

    The process keeps the error as a string and cuts it. The state of a branch row is the state of any step, though: a
    step that returned `Abort` or `Waiting` can carry a non-string ``error`` or ``traceback``. Both are converted, and
    only a row without an error is named after its branch. The row itself keeps its state as it is.
    """
    state = dict(failed_row.state)
    error = state.get("error")
    state["error"] = f"Branch {branch_index} failed" if error is None else str(error)
    if "traceback" in state and not isinstance(state["traceback"], str):
        state["traceback"] = str(state["traceback"])
    return Failed(state)


def retry_on_serialization_failure(attempt: Callable[[], T]) -> T:
    """Return what ``attempt`` returns, calling it again when the database refuses it with a serialization failure.

    A database at `REPEATABLE READ` refuses a row lock on a row that another transaction changed after the snapshot of
    this one. The refused transaction is rolled back, so the next attempt starts in a new transaction with a new
    snapshot, and the failure of the last attempt is raised. ``attempt`` must therefore write nothing before it takes
    the lock, and decide on what it reads again under that lock (see :func:`lock_row`): the rollback discards the
    transaction, with whatever the session read in it before.
    """
    for attempt_number in range(1, _SERIALIZATION_ATTEMPTS):
        try:
            return attempt()
        except OperationalError as e:
            if not isinstance(e.orig, SerializationFailure):
                raise
            db.session.rollback()
            logger.info("The database refused the transaction, trying again", attempt=attempt_number)
    return attempt()


def lock_row(model: type[T], primary_key: UUID) -> T:
    """Return the row of ``model`` with ``primary_key``, read again under a row lock.

    The decision that follows does not depend on what this session read before the lock. The lock is ``FOR NO KEY
    UPDATE``, not ``FOR UPDATE``: it still excludes every other transaction that takes it, which is what serializes the
    join, the parent's save and the pause and unpause, but it leaves alone the ``FOR KEY SHARE`` lock that the foreign
    keys of a branch's rows take on the process row and on the fork row, in that order. A ``FOR UPDATE`` on the fork row
    and then on the process row would deadlock with a branch that sits between those two inserts.

    Every transaction that locks both rows takes the fork row first and the process row after it.
    """
    return db.session.get_one(model, primary_key, with_for_update={"key_share": True}, populate_existing=True)


def _join(process_id: UUID, fork_step_id: UUID, current_user: str) -> None:
    """Count the finished branches of a fork and, when every branch has finished, resolve the fork and continue.

    Every branch that is done or failed counts as finished, which makes the count the same for a branch task that is
    delivered twice. It is written to ``branches_completed``. The fork row is resolved only when every branch has
    finished and the fork row is still ``waiting``: a join that finds it resolved does nothing more.

    The join continues the workflow only when the parent has saved that it awaits its branches, which the process row
    tells, and the fork is the latest row of the main log of the process: after a retry the process awaits a newer
    fork, which this join leaves alone. Until the parent has saved, it has not saved the result of the parallel step,
    and a continuation would be refused or overwritten by that save. The join then leaves the continuation to the
    parent, which finds the fork row resolved, see :func:`decide_fork_save`.

    The count, the resolution and the outcome on the process are committed in one transaction. After that commit the
    parent workflow is resumed when every branch succeeded. When the group did not succeed, its outcome is recorded on
    the process instead, so the parent is not resumed and cannot dispatch the branch again. The transaction is tried
    again when the database refuses it with a serialization failure, so a resume is only asked for after a commit.
    """
    parallel_step, _ = _resolve_parallel_step_from_db(fork_step_id, process_id)

    after_commit = retry_on_serialization_failure(
        partial(_join_transaction, process_id, fork_step_id, current_user, parallel_step)
    )
    if after_commit is not None:
        after_commit()


def _join_transaction(
    process_id: UUID, fork_step_id: UUID, current_user: str, parallel_step: Step
) -> Callable[[], None] | None:
    """Run the transaction of :func:`_join`.

    The fork row is locked first and the process row after it, see :func:`lock_row`.

    Returns:
        What the join does after the commit: resume the parent, or tell the clients that the group failed. ``None``
        when the join continues nothing.
    """
    with transactional(db, logger):
        fork_step = lock_row(ProcessStepTable, fork_step_id)
        progress = branch_progress(fork_step_id)
        fork_step.branches_completed = sum(branch_status.is_finished for branch_status, _ in progress.values())
        logger.info(
            "Branch finished",
            completed=fork_step.branches_completed,
            total=fork_step.branch_count,
            parallel_group=parallel_step.name,
        )
        if fork_step.branches_completed != fork_step.branch_count or fork_step.status != StepStatus.WAITING:
            return None

        if not is_latest_main_log_step(fork_step):
            # A parent that failed after it sent its branches was retried into a newer fork. This one is left as it is:
            # resolving it would give the step two resolved rows, which recovery counts as two workflow steps.
            logger.info(
                "The process has gone past this group, its fork row is left as it is",
                parallel_group=parallel_step.name,
            )
            return None

        failure = _resolve_fork_step(fork_step, progress)
        process = lock_row(ProcessTable, process_id)
        if process.last_status != ProcessStatus.AWAITING_BRANCHES:
            logger.info(
                "The process does not await this group, it is left as it is",
                parallel_group=parallel_step.name,
                process_status=process.last_status,
            )
            return None

        if failure is not None:
            record_step_outcome(process_id, parallel_step, failure)
            return invalidate_status_counts
        # The process awaits its branches, which no resume accepts. It is resumed, which the RESUME executor
        # accepts, in the same transaction as the fork row it resumes for.
        set_process_status(process, ProcessStatus.RESUMED)
    return partial(_resume, process_id, current_user)


def decide_fork_save(process_id: UUID, fork_step_id: UUID) -> ForkSave:
    """Decide how the parent saves the result of its parallel step, under the lock of the fork row.

    The result is ``Waiting``, or ``Success`` when the fork row was created resolved because every branch was inherited
    from an earlier fork. The parent calls this when it saves that result, before it writes anything, see
    ``fork_save_var``. It locks the fork row, then reads the process row fresh under its lock, see :func:`lock_row`.
    The decision is:

    - The process was stopped meanwhile (it was aborted, or it completed): nothing is written and the workflow does not
      continue. The result of the step is the terminal state, with the state of the fork row, and no process update
      records it: that status stands, and so does every row.
    - The fork row is still ``waiting``: the result is saved on the fork row, and the process awaits its branches.
    - The fork row is resolved: the step succeeded with the state of the fork row, so the workflow continues in this
      run, or it failed with the failure of the group, built as the join builds it. When a join resolved it after the
      parent's ``Waiting`` result was produced, that result is replaced and the fork row is left as the join wrote it.
      When it was created resolved because every branch was inherited, the parent's own ``Success`` is saved on it,
      see ``_take_fork_save``.

    Both locks are taken first in the transaction of the parent's save, so the decision is tried again after a
    serialization failure at `REPEATABLE READ`, see :func:`retry_on_serialization_failure`. A serialization failure
    that comes later in that transaction (the update of the process, the commit) is not replayed: it fails the parent,
    as it fails any step that is saved at `REPEATABLE READ`.
    """
    return retry_on_serialization_failure(partial(_decide_fork_save, process_id, fork_step_id))


def _decide_fork_save(process_id: UUID, fork_step_id: UUID) -> ForkSave:
    """Take the decision of :func:`decide_fork_save` in a single attempt."""
    fork_step = lock_row(ProcessStepTable, fork_step_id)
    process = lock_row(ProcessTable, process_id)
    if process.last_status in STOPPED_PROCESS_STATUSES:
        logger.info("The process was stopped before the parent saved the group", process_status=process.last_status)
        return ForkSave(fork_step, _STOPPED_PROCESS_RESULTS[process.last_status](fork_step.state))
    if fork_step.status == StepStatus.WAITING:
        return ForkSave(fork_step)

    logger.info("A join resolved the group before the parent saved it", group_status=fork_step.status)
    if fork_step.status == StepStatus.SUCCESS:
        return ForkSave(fork_step, Success(fork_step.state))
    failed_branch = _failed_branch(branch_progress(fork_step_id))
    failure = _failure_of_branch(*failed_branch) if failed_branch is not None else Failed(fork_step.state)
    return ForkSave(fork_step, failure)


def _resume(process_id: UUID, user: str) -> None:
    """Resume the parent workflow after a successful group, committed by the caller before this.

    The parent is only resumed when the group succeeded. Any other outcome is recorded on the process by the caller,
    because resuming a failing group would dispatch its failed branch again, forever.

    The caller commits the fork update separately and does not rely on the transaction
    the RESUME executor opens. That transaction rolls back when resuming fails (for
    example with "incorrect status to resume"), which would also roll back the fork
    update. The fork row would then stay ``waiting``: ``_recoverwf`` treats the parallel
    step as not done and ``create_fork_step`` only inherits branches from *failed*
    forks, so a manual resume would run every branch again.
    """
    from orchestrator.core.services.executors.types import ExecutorFunction
    from orchestrator.core.services.processes import _get_process, get_execution_context

    process = _get_process(process_id)
    resume_func = get_execution_context()[ExecutorFunction.RESUME]
    resume_func(process, user=user)


def dispatch_branches(
    process_id: UUID,
    fork_step_id: UUID,
    current_user: str,
    is_task: bool,
    branch_indices: list[int],
) -> None:
    """Submit the branches at ``branch_indices`` of a fork as worker tasks.

    A branch task carries only ids: it reads the parallel step and the input of its branch from the fork step. The
    last branch to finish joins the group: once the parent has saved, it resumes the parent workflow when every branch
    succeeded and otherwise records the outcome of the group on the process, see :func:`_join`. Picks the task
    or workflow queue based on ``is_task``.
    """
    from orchestrator.core.services.tasks import (
        EXECUTE_PARALLEL_BRANCH_TASK,
        EXECUTE_PARALLEL_BRANCH_WORKFLOW,
        get_celery_task,
    )

    task_name = EXECUTE_PARALLEL_BRANCH_TASK if is_task else EXECUTE_PARALLEL_BRANCH_WORKFLOW
    trigger_task = get_celery_task(task_name)

    for branch_index in branch_indices:
        trigger_task.delay(process_id, fork_step_id, branch_index, current_user)
