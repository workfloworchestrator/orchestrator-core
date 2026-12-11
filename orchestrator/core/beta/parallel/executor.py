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
- Atomic join counter (UPDATE...RETURNING)
- Last-finisher detection and parent workflow resumption
"""

from __future__ import annotations

from copy import deepcopy
from uuid import UUID

import structlog
from sqlalchemy import select, update

from orchestrator.core.beta.parallel.branching import (
    collect_branch_results,
    make_branch_dblogstep,
    pending_branch_indices,
    reconstruct_branch,
    worst_status,
)
from orchestrator.core.db import ProcessStepTable, ProcessTable, WorkflowTable, db
from orchestrator.core.db.database import transactional
from orchestrator.core.services.processes import record_step_outcome
from orchestrator.core.workflow import (
    Process,
    ProcessStat,
    Step,
    StepList,
    StepStatus,
    Success,
    Waiting,
    Workflow,
    _exec_steps,
    _find_step_by_group_name,
    invalidate_status_counts,
    process_stat_var,
)
from pydantic_forms.types import State

logger = structlog.get_logger(__name__)


def _atomic_increment_completed(fork_step_id: UUID) -> tuple[int, int | None]:
    """Atomically increment branches_completed and return (new_count, branch_count).

    Uses UPDATE...RETURNING for atomic last-finisher detection, avoiding an extra SELECT. Does not commit: the row
    lock taken by the UPDATE is held until :func:`run_branch` commits, so the last finisher can update the fork
    row in the same transaction.
    """
    stmt = (
        update(ProcessStepTable)
        .where(ProcessStepTable.step_id == fork_step_id)
        .values(branches_completed=ProcessStepTable.branches_completed + 1)
        .returning(ProcessStepTable.branches_completed, ProcessStepTable.branch_count)
    )
    result = db.session.execute(stmt)
    completed, total = result.one()
    return completed, total


def _resolve_branch_from_db(fork_step_id: UUID, process_id: UUID, branch_index: int) -> tuple[Step, StepList, Workflow]:
    """Derive the parallel step, its branch step list, and the workflow from the fork step in DB.

    The fork step's ``name`` stores the parallel group name, and the process's
    workflow relationship provides the workflow key. This avoids passing workflow
    metadata through the Celery task arguments.

    An unknown fork step is rejected here with ``ValueError``, before the branch runs.

    Returns:
        (parallel_step, branch_step_list, workflow)
    """
    from orchestrator.core.workflows import get_workflow

    parallel_group_name = db.session.scalar(
        select(ProcessStepTable.name).where(ProcessStepTable.step_id == fork_step_id)
    )
    if parallel_group_name is None:
        raise ValueError(f"Fork step {fork_step_id} not found")

    workflow_key = db.session.scalar(
        select(WorkflowTable.name).join(ProcessTable.workflow).where(ProcessTable.process_id == process_id)
    )
    if workflow_key is None:
        raise ValueError(f"Process {process_id} not found")

    wf = get_workflow(workflow_key)
    if wf is None:
        raise ValueError(f"Workflow '{workflow_key}' not found")

    parallel_step = _find_step_by_group_name(wf.steps, parallel_group_name)
    if parallel_step is None:
        raise ValueError(f"Parallel group '{parallel_group_name}' not found in workflow '{workflow_key}'")

    return parallel_step, reconstruct_branch(parallel_step, branch_index), wf


def run_branch(
    *,
    process_id: UUID,
    branch_index: int,
    fork_step_id: UUID,
    initial_state: State,
    current_user: str,
    seed_state: State | None = None,
) -> None:
    """Execute a single parallel branch in a distributed worker.

    Derives the parallel step and its branch step list from the fork step in DB,
    then executes the branch with DB logging. After execution, atomically
    increments the completed counter. If this is the last branch, collects all
    results and resolves the fork step.

    The increment and, for the last branch, the fork update run in one
    transaction that is committed exactly once. After that commit, the parent
    workflow is resumed when every branch succeeded. When the group did not
    succeed, its outcome is recorded on the process instead, so the parent is not
    resumed and cannot dispatch the branch again.
    """
    parallel_step, branch, wf = _resolve_branch_from_db(fork_step_id, process_id, branch_index)
    parallel_group_name = parallel_step.name

    # process_stat_var is how the engine knows this process when a branch runs a nested parallel step:
    # exec_parallel_branches reads process_id, current_user and workflow.name from it to create a fork row and
    # dispatch its branches to Celery workers. state and log are placeholders, because the
    # branch runs its own step list (and its own step log) rather than the workflow's.
    pstat = ProcessStat(
        process_id=process_id,
        workflow=wf,
        state=Success(initial_state),
        log=wf.steps,
        current_user=current_user,
    )
    process_stat_var.set(pstat)

    branch_state = deepcopy(initial_state)
    dblogstep = make_branch_dblogstep(process_id, fork_step_id, branch_index, current_user, seed_state=seed_state)
    try:
        _exec_steps(branch, Success(branch_state), dblogstep)
    except Exception as e:
        logger.error(
            "Worker branch execution failed",
            branch_index=branch_index,
            parallel_group=parallel_group_name,
            error=str(e),
        )

    with transactional(db, logger):
        completed, total = _atomic_increment_completed(fork_step_id)
        is_last_branch = total is not None and completed >= total

        logger.info(
            "Branch completed",
            branch_index=branch_index,
            completed=completed,
            total=total,
            parallel_group=parallel_group_name,
        )

        worst = _resolve_fork_step(fork_step_id=fork_step_id, initial_state=initial_state) if is_last_branch else None
        if worst is not None:
            record_step_outcome(process_id, parallel_step, worst)

    if not is_last_branch:
        return

    # The commit above is the hand-off point. Only a successful group is resumed; any other outcome is recorded on
    # the process, so a resume cannot dispatch the failed branch again.
    if worst is None:
        _resume(process_id, current_user)
    elif worst.isfailed():
        invalidate_status_counts()


def _resolve_fork_step(
    *,
    fork_step_id: UUID,
    initial_state: State,
) -> Process | None:
    """Called by the last-finishing branch to resolve the parallel block in the DB.

    The fork row IS the main-log entry for the parallel step (see ``_main_log_steps``),
    so resolving the parallel block means updating only that row. For failures, propagate
    the worst branch's error state so it's visible on the main log; for successes, keep
    the pre-parallel state.

    Returns the worst branch result, or ``None`` when every branch succeeded.

    Does not commit: the caller commits the fork update together with the branch
    increment, and records the group's outcome or resumes the parent workflow afterwards.
    """
    fork_step = db.session.get_one(ProcessStepTable, fork_step_id)

    worst = worst_status(list(collect_branch_results(fork_step_id).values()))

    resolved_status = worst.status if worst else StepStatus.SUCCESS
    resolved_state = worst.unwrap() if worst else initial_state

    fork_step.status = resolved_status
    fork_step.state = resolved_state

    return worst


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
    initial_state: State,
    process_id: UUID,
    current_user: str,
    fork_step_id: UUID,
    is_task: bool,
    n_branches: int,
    seeds: list[State] | None = None,
) -> Process:
    """Submit the branches of a fork that have not succeeded yet as worker tasks and return Waiting.

    The parent workflow suspends (Waiting). Each branch executes in its own worker
    task. The last finisher detects completion via an atomic counter. It resumes
    the parent workflow when every branch succeeded; otherwise it records the
    outcome of the group on the process, see :func:`run_branch`. Picks the task or
    workflow queue based on ``is_task``.
    """
    from orchestrator.core.services.tasks import (
        EXECUTE_PARALLEL_BRANCH_TASK,
        EXECUTE_PARALLEL_BRANCH_WORKFLOW,
        get_celery_task,
    )

    task_name = EXECUTE_PARALLEL_BRANCH_TASK if is_task else EXECUTE_PARALLEL_BRANCH_WORKFLOW
    trigger_task = get_celery_task(task_name)

    for idx in pending_branch_indices(fork_step_id, n_branches):
        branch_initial = (initial_state | seeds[idx]) if seeds else initial_state
        seed = seeds[idx] if seeds else None
        trigger_task.delay(process_id, idx, fork_step_id, branch_initial, current_user, seed)

    # __replace_last_state tells safe_logstep to update the fork row in-place
    # rather than write a separate Waiting main-log row alongside it.
    return Waiting(
        initial_state
        | {
            "__parallel_waiting": True,
            "__fork_step_id": str(fork_step_id),
            "__replace_last_state": True,
        }
    )
