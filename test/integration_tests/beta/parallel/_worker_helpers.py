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

The parent workflow runs first and records that it waits for its branches. Then every branch task that it dispatched
runs inline, in its own database session, and a resume that the join asks for is run as well. This is the order of
production, without Celery.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any, NamedTuple
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import select

from orchestrator.core.beta.parallel.executor import run_branch
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.services.executors.types import ExecutorFunction
from orchestrator.core.services.processes import (
    SYSTEM_USER,
    can_be_resumed,
    create_process,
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
    resume_calls: list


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


def _run_branch_inline(process_id, branch_index, fork_step_id, initial_state, current_user, seed_state) -> None:
    """Run one recorded branch task the way its Celery task does."""
    with db.database_scope():
        run_branch(
            process_id=process_id,
            branch_index=branch_index,
            fork_step_id=fork_step_id,
            initial_state=initial_state,
            current_user=current_user,
            seed_state=seed_state,
        )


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


def _run_until_settled(load: Callable[[], ProcessStat], workflow_key: str) -> WorkerRun:
    """Run the process that ``load`` returns, and everything it dispatches, until nothing is left to run."""
    step_log: list[tuple[Step, Process]] = []
    resume_calls: list = []
    task = _RecordingTask()
    resumes = _ResumeRecorder()
    logstep = _recording_logstep(step_log)

    with (
        patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
        patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
        patch("orchestrator.core.services.processes.get_execution_context", return_value=resumes),
    ):
        pstat = load()
        result = runwf(pstat, logstep)

        for _ in range(MAX_ROUNDS):
            if not task.dispatched:
                break
            dispatched, task.dispatched = task.dispatched, []
            for args in dispatched:
                _run_branch_inline(*args)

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

    return WorkerRun(result, pstat, step_log, resume_calls)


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


def run_on_worker(workflow_key: str, input_data: State | list[State] | None = None) -> WorkerRun:
    """Run ``workflow_key`` on the worker executor, inside the test process.

    Args:
        workflow_key: Name of the workflow, as registered in ``ALL_WORKFLOWS``.
        input_data: Input for the first form. A single dict is one page.

    Returns:
        The final result of the workflow, the process stat, the step log of the main workflow, and one entry for
        every resume the join asked for. The helper ran those resumes itself.
    """
    return _run_until_settled(
        _first_run_then_recover(partial(create_process, workflow_key, _as_pages(input_data))), workflow_key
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


def resume_on_worker(process_id: UUID) -> WorkerRun:
    """Resume the process ``process_id`` on the worker executor, as a retry or a scheduled resume does.

    The step log of the result holds only the steps of this resume.
    """
    return _run_until_settled(partial(_load_for_resume, process_id), str(process_id))
