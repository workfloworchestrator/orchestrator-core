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

"""Run a workflow on the worker executor inside the test process.

The parent workflow runs first and records that it awaits its branches. Then every branch task that it dispatched
runs inline, in its own database session, and a resume that the join asks for is run as well. This is the order of
production, without Celery.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from functools import partial
from typing import Any, NamedTuple
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import joinedload, selectinload

from orchestrator.core.beta.parallel.executor import run_branch
from orchestrator.core.beta.parallel.lock import BranchLock, branch_lock_key
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.db.database import WrappedSession
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.services import processes
from orchestrator.core.services.executors.types import ExecutorFunction
from orchestrator.core.services.processes import (
    SYSTEM_USER,
    abort_process,
    can_be_resumed,
    create_process,
    fork_save_var,
    load_process,
    safe_logstep,
)
from orchestrator.core.services.workflows import get_workflow_by_name
from orchestrator.core.settings import ExecutorType, app_settings
from orchestrator.core.workflow import Process, ProcessStat, ProcessStatus, Step, StepStatus, Success, runwf
from orchestrator.core.workflows import get_workflow
from pydantic_forms.types import State

#: The most rounds of "run the branch tasks, then resume the parent" before a run counts as stuck.
MAX_ROUNDS = 10


class _RecordingTask:
    """Stand-in for the Celery task: delay() only records the arguments of each branch task."""

    def __init__(self) -> None:
        self.dispatched: list[tuple] = []

    def delay(self, *args: Any) -> None:
        self.dispatched.append(args)


# The session that holds the advisory lock of a branch, by the 64-bit key that the two halves of the lock id make up.
_TERMINATE_LOCK_HOLDER = text(
    """
    SELECT count(pg_terminate_backend(pid))
    FROM pg_locks
    WHERE locktype = 'advisory'
      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND ((classid::bigint << 32) | objid::bigint) = hashtextextended(:key, 0)
    """
)


def end_the_connection_of_the_branch_lock(fork_step_id: UUID, branch_index: int) -> int:
    """Let the database end the connection that holds the lock of a branch, and return how many connections ended."""
    with db.database_scope():
        ended = db.session.scalar(_TERMINATE_LOCK_HOLDER, {"key": branch_lock_key(fork_step_id, branch_index)})
        db.session.commit()
    return ended


@contextmanager
def before_the_branch_lock_is_released(action: Callable[[], None]) -> Iterator[None]:
    """Call ``action`` once, when the first worker is about to release the lock of its branch, which it still holds."""
    release = BranchLock.release
    pending = [action]

    def act_then_release(lock: BranchLock) -> None:
        while pending:
            pending.pop()()
        release(lock)

    with patch.object(BranchLock, "release", act_then_release):
        yield


class _ResumeRecorder:
    """Stand-in for the execution context: records each resume the join asks for, instead of running it."""

    def __init__(self) -> None:
        self.process_ids: list = []

    def resume(self, process: ProcessTable, user: str | None = None) -> None:
        # The real resume executor refuses a process that cannot be resumed. Refuse the same way, so that a test
        # notices a resume that production would refuse.
        if not can_be_resumed(process.last_status):
            raise AssertionError(
                f"The join asked to resume process {process.process_id}, which has status {process.last_status}"
            )
        self.process_ids.append(process.process_id)

    def __getitem__(self, executor_function: ExecutorFunction) -> Any:
        if executor_function is not ExecutorFunction.RESUME:
            raise AssertionError(f"The join must only use the RESUME executor, not {executor_function}")
        return self.resume


class WorkerRun(NamedTuple):
    """Outcome of a workflow run on the worker executor."""

    result: Process
    pstat: ProcessStat
    step_log: list[tuple[Step, Process]]
    #: One entry for every resume the join asked for.
    resume_calls: list
    #: The arguments of every branch task the run sent, in the order it sent them.
    dispatched: list[tuple]


def without_marker_rows(fork_step: ProcessStepTable) -> list[ProcessStepTable]:
    """Return the branch step rows of a fork without its Start rows and its Done rows.

    A Start row is a row whose relation row holds the seed of the branch, and a Done row is a `complete` row. A step
    that returns `Complete` also writes a `complete` row, and no Done row; use this for branches that do not.
    """
    return [
        relation.child_step
        for relation in fork_step.child_step_relations
        if relation.seed_state is None and relation.child_step.status != StepStatus.COMPLETE
    ]


def get_fork_step(process_id: UUID) -> ProcessStepTable:
    """Return the single fork row of a process, with its relation rows and their step rows."""
    return db.session.scalars(
        select(ProcessStepTable)
        .options(selectinload(ProcessStepTable.child_step_relations).selectinload(ProcessStepRelationTable.child_step))
        .where(ProcessStepTable.process_id == process_id, ProcessStepTable.branch_count.isnot(None))
    ).one()


def abort_in_scope(process_id: UUID) -> None:
    """Abort a process in a database scope of its own, as the request of a user does."""
    with db.database_scope():
        abort_process(db.session.get_one(ProcessTable, process_id), SYSTEM_USER)


@contextmanager
def failing_commit(
    fails: Callable[[WrappedSession], bool],
    label: str,
    *,
    failures: int = 1,
    lose_acknowledgement: bool = False,
    message: str = "connection lost while committing",
) -> Iterator[list[str]]:
    """Make the commits of the session fail with a lost connection, as long as ``fails`` says so, ``failures`` times.

    ``fails`` is called with the session before each commit, so it can read the rows the commit is about to write.
    Only a commit that is not disabled can fail, as it is only that commit that writes. By default the commit does not
    happen: the failure is raised before it. With ``lose_acknowledgement`` the commit succeeds first and the failure is
    raised after it, as when the connection drops before the worker gets the acknowledgement.

    Args:
        fails: Whether the commit that is about to happen is one to fail.
        label: What is recorded for each failure that was raised.
        failures: The number of commits to fail.
        lose_acknowledgement: Whether the failed commit is committed anyway.
        message: The message of the connection error.

    Yields:
        The labels of the failures that were raised.
    """
    real_commit = WrappedSession.commit
    raised: list[str] = []

    def commit(session: WrappedSession) -> None:
        should_fail = fails(session)
        if not session.is_commit_disabled() and should_fail and len(raised) < failures:
            raised.append(label)
            if lose_acknowledgement:
                real_commit(session)
            raise OperationalError("COMMIT", {}, ConnectionError(message))
        real_commit(session)

    with patch.object(WrappedSession, "commit", commit):
        yield raised


def get_forks_of_group(process_id: UUID, name: str) -> list[ProcessStepTable]:
    """Return the fork rows of the group ``name`` of a process, oldest first."""
    return list(
        db.session.scalars(
            select(ProcessStepTable)
            .where(
                ProcessStepTable.process_id == process_id,
                ProcessStepTable.name == name,
                ProcessStepTable.branch_kind.isnot(None),
            )
            .order_by(ProcessStepTable.started_at)
        )
    )


def get_relations(fork_step_id: UUID) -> list[ProcessStepRelationTable]:
    """Return the relation rows of a fork with their step rows, ordered by branch, then by position in the branch."""
    return list(
        db.session.scalars(
            select(ProcessStepRelationTable)
            .where(ProcessStepRelationTable.parent_step_id == fork_step_id)
            .options(joinedload(ProcessStepRelationTable.child_step))
            .order_by(ProcessStepRelationTable.branch_index, ProcessStepRelationTable.order_id)
        ).unique()
    )


def get_branch_rows(fork_step_id: UUID, branch_index: int) -> list[ProcessStepTable]:
    """Return the step rows of one branch of a fork, in the order the branch wrote them."""
    return [relation.child_step for relation in get_relations(fork_step_id) if relation.branch_index == branch_index]


def end_process(process_id: UUID, ended_as: ProcessStatus) -> None:
    """Set the status of a process in a transaction of its own, as the end of the process does."""
    with db.database_scope():
        db.session.get_one(ProcessTable, process_id).last_status = ended_as
        db.session.commit()


def _recording_logstep(step_log: list[tuple[Step, Process]]) -> Callable[[ProcessStat, Step, Process], Process]:
    """Return a step log function that stores each step in the database and also records it in ``step_log``."""

    def logstep(pstat: ProcessStat, step: Step, process: Process) -> Process:
        replaces_last_step = bool(process.unwrap().get("__replace_last_state"))
        stored = safe_logstep(pstat, step, process)

        state = dict(process.unwrap())
        for key in ("__step_name_override", "__step_importance_override", "__replace_last_state"):
            state.pop(key, None)
        for key in [*state.get("__remove_keys", []), "__remove_keys"]:
            state.pop(key, None)
        entry = (step, process.__class__(state))
        # A parallel step writes its own row before it asks to replace the last one, so that row is a new entry. The
        # step log of the database has the same rows.
        if replaces_last_step and step_log and step.branching is None:
            step_log[-1] = entry
        else:
            step_log.append(entry)
        return stored

    return logstep


def _run_branch_inline(process_id, fork_step_id, branch_index, current_user) -> None:
    """Run one recorded branch task the way its Celery task does."""
    with db.database_scope():
        run_branch(
            process_id=process_id,
            fork_step_id=fork_step_id,
            branch_index=branch_index,
            current_user=current_user,
        )


@contextmanager
def before_the_parents_save(action: Callable[[], None]) -> Iterator[None]:
    """Call ``action`` once, right before the parent saves the result of a parallel step that created a fork.

    That result is Waiting, or Success when every branch was inherited. The parent saves it after it dispatched the
    branches, so ``action`` stands for what a branch worker or an operator can do in between. A parallel step that
    created no fork, because it was skipped or has no items, leaves ``action`` for a later one.
    """
    db_log_step = processes._db_log_step
    pending = [action]

    def act_then_save(stat, step, process_state, broadcast_func=None):
        if step.branching is not None and fork_save_var.get() is not None and pending:
            pending.pop()()
        return db_log_step(stat, step, process_state, broadcast_func=broadcast_func)

    with patch.object(processes, "_db_log_step", act_then_save):
        yield


def run_dispatched_branches(task: _RecordingTask, dispatched: list[tuple]) -> None:
    """Run the branch tasks that ``task`` recorded, and so join, and add them to ``dispatched``."""
    sent, task.dispatched = task.dispatched, []
    dispatched.extend(sent)
    for args in sent:
        _run_branch_inline(*args)


def join_before_parent_save(_pstat: ProcessStat, task: _RecordingTask, dispatched: list[tuple]) -> None:
    """Let every branch run, and so join, before the parent saves its parallel step: the order of a fast worker."""
    run_dispatched_branches(task, dispatched)


def _recorded_outcome(process_id: UUID) -> Process | None:
    """Return the outcome that the join recorded for a group that did not succeed, or None.

    When a group does not succeed, the join sets the status of the group on its fork row and names the group as the
    last step of the process. The status of the fork row is used, because the status of the process is not always a
    step status: a suspended group, for example, leaves the process `suspended`.

    A fork row that is still `waiting` because the join never ran is reported as `Waiting`.
    """
    db.session.expire_all()
    process = db.session.get_one(ProcessTable, process_id)
    fork_step = db.session.scalars(
        select(ProcessStepTable)
        .where(
            ProcessStepTable.process_id == process_id,
            ProcessStepTable.name == process.last_step,
            ProcessStepTable.branch_kind.isnot(None),
        )
        .order_by(ProcessStepTable.completed_at.desc())
        .limit(1)
    ).first()
    if fork_step is None or fork_step.status == StepStatus.SUCCESS:
        return None
    return Process.from_status(StepStatus(fork_step.status), fork_step.state)


def _run_until_settled(
    load: Callable[[], ProcessStat],
    workflow_key: str,
    before_parent_save: Callable[[ProcessStat, _RecordingTask, list[tuple]], None] | None = None,
) -> WorkerRun:
    """Run the process that ``load`` returns, and everything it dispatches, until nothing is left to run.

    ``before_parent_save`` is called once, with the process, the recorder of the branch tasks and the list of the tasks
    that ran, right before the parent saves the first parallel step, see :func:`before_the_parents_save`.
    """
    step_log: list[tuple[Step, Process]] = []
    resume_calls: list = []
    dispatched: list[tuple] = []
    task = _RecordingTask()
    resumes = _ResumeRecorder()
    logstep = _recording_logstep(step_log)

    with (
        patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
        patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
        patch("orchestrator.core.services.processes.get_execution_context", return_value=resumes),
    ):
        pstat = load()
        with (
            before_the_parents_save(partial(before_parent_save, pstat, task, dispatched))
            if before_parent_save
            else nullcontext()
        ):
            result = runwf(pstat, logstep)
        resume_calls.extend(resumes.process_ids)

        for _ in range(MAX_ROUNDS):
            if not task.dispatched:
                break
            run_dispatched_branches(task, dispatched)

            new_resumes = resumes.process_ids[len(resume_calls) :]
            resume_calls.extend(new_resumes)
            if new_resumes:
                db.session.expire_all()
                result = runwf(load(), logstep)
            elif (outcome := _recorded_outcome(pstat.process_id)) is not None:
                # The group did not succeed, so nothing resumes the parent: report the outcome recorded on the
                # process, also in the step log.
                result = outcome
                if step_log and step_log[-1][0].branching is not None:
                    step_log[-1] = (step_log[-1][0], outcome)
        else:
            raise AssertionError(f"Workflow {workflow_key} did not finish within {MAX_ROUNDS} rounds")

    return WorkerRun(result, pstat, step_log, resume_calls, dispatched)


def _load_for_resume(process_id: UUID) -> ProcessStat:
    """Recover the process from the database, as the resume executor does before it runs the workflow."""
    db.session.expire_all()
    return load_process(db.session.get_one(ProcessTable, process_id))


def _as_pages(input_data: State | list[State] | None) -> list[State]:
    """Return the user input as a list of form pages; a single dict is one page."""
    if input_data is None:
        return [{}]
    return input_data if isinstance(input_data, list) else [input_data]


def _first_run_then_recover(first_run: Callable[[], ProcessStat]) -> Callable[[], ProcessStat]:
    """Return a loader for ``_run_until_settled``: the first call is the first run, a later call is a resume.

    A resume recovers the same process from the database, as the resume executor does, instead of creating another
    one.
    """
    created: list[ProcessStat] = []

    def load() -> ProcessStat:
        if not created:
            created.append(first_run())
            return created[0]
        return _load_for_resume(created[0].process_id)

    return load


def run_on_worker(
    workflow_key: str,
    input_data: State | list[State] | None = None,
    before_parent_save: Callable[[ProcessStat, _RecordingTask, list[tuple]], None] | None = None,
) -> WorkerRun:
    """Run ``workflow_key`` on the worker executor, inside the test process.

    Args:
        workflow_key: Name of the workflow, as registered in ``ALL_WORKFLOWS``.
        input_data: Input for the first form. A single dict is one page.
        before_parent_save: Called once right before the parent saves its parallel step, see :func:`_run_until_settled`.
            Pass :func:`join_before_parent_save` to let every branch run, and join, first.

    Returns:
        The final result of the workflow, the process stat, the step log of the main workflow, and one entry for
        every resume the join asked for, and the arguments of every branch task it sent. The helper ran the branch
        tasks and the resumes itself.
    """
    return _run_until_settled(
        _first_run_then_recover(partial(create_process, workflow_key, _as_pages(input_data))),
        workflow_key,
        before_parent_save,
    )


def run_process_on_worker(pstat: ProcessStat) -> WorkerRun:
    """Run a process that the test created itself, on the worker executor.

    Use this when a test needs full control over the initial state of the process, for example a state that no form
    produces. The first run uses ``pstat`` as it is.

    Returns:
        The same fields as :func:`run_on_worker`.
    """
    return _run_until_settled(_first_run_then_recover(lambda: pstat), pstat.workflow.name)


def create_process_with_state(workflow_key: str, initial_state: State) -> ProcessStat:
    """Create a process for ``workflow_key`` that starts from ``initial_state``, without a form.

    Use it with :func:`run_process_on_worker` when a test needs a starting state that no form produces.

    Args:
        workflow_key: Name of the workflow, as registered in ``ALL_WORKFLOWS``.
        initial_state: The state the workflow starts from.

    Returns:
        The process stat of the new process, ready to run.
    """
    wf_table = get_workflow_by_name(workflow_key)
    if wf_table is None:
        raise AssertionError(f"No workflow found with name: {workflow_key}")

    process_id = uuid4()
    db.session.add(
        ProcessTable(
            process_id=process_id,
            workflow_id=wf_table.workflow_id,
            last_status=ProcessStatus.CREATED,
            created_by=SYSTEM_USER,
            is_task=wf_table.is_task,
        )
    )
    db.session.commit()

    wf = get_workflow(workflow_key)
    if wf is None:
        raise AssertionError(f"No workflow found with name: {workflow_key}")
    return ProcessStat(
        process_id=process_id,
        workflow=wf,
        state=Success(initial_state),
        log=wf.steps,
        current_user=SYSTEM_USER,
    )


def resume_on_worker(
    process_id: UUID, before_parent_save: Callable[[ProcessStat, _RecordingTask, list[tuple]], None] | None = None
) -> WorkerRun:
    """Resume the process ``process_id`` on the worker executor, as a retry or a scheduled resume does.

    The step log of the result holds only the steps of this resume. ``before_parent_save`` is as for
    :func:`run_on_worker`.
    """
    return _run_until_settled(partial(_load_for_resume, process_id), str(process_id), before_parent_save)
