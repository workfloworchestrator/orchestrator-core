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

"""Execution of parallel branches on Celery workers.

Creates the fork step of a branching step and dispatches the branches to Celery workers. Parallel steps only run on the
worker executor (``EXECUTOR=celery``).
"""

from __future__ import annotations

from functools import partial

from orchestrator.core.beta.parallel import executor
from orchestrator.core.beta.parallel.branching import create_fork_step, pending_branch_indices
from orchestrator.core.services.processes import fork_save_var
from orchestrator.core.settings import ExecutorType, app_settings
from orchestrator.core.workflow import (
    STEP_STARTED_AT_KEY,
    BranchSpec,
    Process,
    ProcessStat,
    Success,
    Waiting,
    _assert_parallel_step_is_visible,
    process_stat_var,
)
from pydantic_forms.types import State


class ParallelStepsUnsupportedError(Exception):
    """A parallel step ran on an executor that does not support parallel steps."""


def check_parallel_step_can_run(branching: BranchSpec) -> ProcessStat:
    """Check that ``branching`` can run here, and return the stat of the running process.

    The checks run in this order, so a rejected step never creates a fork row:

    1. The executor must be the worker executor (``EXECUTOR=celery``).
    2. A process must be running in this context.
    3. The step must be visible in the workflow's step tree (see :func:`_assert_parallel_step_is_visible`).

    Args:
        branching: The branching step to check.

    Returns:
        The stat of the process that runs the step.

    Raises:
        ParallelStepsUnsupportedError: If the executor is not the worker executor.
        RuntimeError: If no process is running in this context.
        ValueError: If the step is not visible in the workflow's step tree.
    """
    if app_settings.EXECUTOR != ExecutorType.WORKER:
        raise ParallelStepsUnsupportedError(
            f"Parallel steps need the worker executor ({ExecutorType.WORKER}), but the executor is "
            f"'{app_settings.EXECUTOR}'."
        )

    pstat = process_stat_var.get(None)
    if pstat is None:
        raise RuntimeError("A parallel step needs a process, but none is running in this context.")

    # Refuse to run a parallel step that the workflow's step tree walk cannot see. See
    # _assert_parallel_step_is_visible for why that matters.
    _assert_parallel_step_is_visible(pstat.workflow.steps, branching)
    return pstat


def exec_parallel_branches(
    branching: BranchSpec,
    initial_state: State,
    item_seeds: list[State] | None = None,
) -> Process:
    """Create the fork step of ``branching`` and dispatch its branches to Celery workers.

    :func:`check_parallel_step_can_run` runs first, so a rejected step never creates a fork row. Only then is the fork
    step created and are the branches dispatched. Both are committed before the branch tasks
    are sent: a branch task reads its input from the database, not from its message. A failure while sending raises
    out of the step, so the step fails and the fork row stays unresolved.

    The branches can all finish before the parent has saved the result of this step, and the process can be aborted
    meanwhile. The step therefore sets ``fork_save_var`` to
    :func:`~orchestrator.core.beta.parallel.executor.decide_fork_save`, which the parent's save calls under the lock of
    the fork row, as its last action before it returns. The process awaits its branches only once the parent has saved.

    A retry inherits the branches of an earlier fork that succeeded. When it inherits every branch, no branch runs:
    the fork row is created as resolved and the step returns ``Success``, which is saved under the same decision.

    Args:
        branching: The branching step to execute.
        initial_state: The state the parallel step got. Each branch starts from it.
        item_seeds: Optional per-branch item seeds (used by ``map_parallel``).

    Returns:
        ``Waiting`` when the branches were sent: the parent workflow suspends while they run. The parent's save may
        replace it, see ``fork_save_var``. ``Success`` when every branch was inherited, so the workflow continues.

    Raises:
        ParallelStepsUnsupportedError: If the executor is not the worker executor.
        RuntimeError: If no process is running in this context.
        ValueError: If the step is not visible in the workflow's step tree.
    """
    pstat = check_parallel_step_can_run(branching)
    process_id = pstat.process_id
    current_user = pstat.current_user
    # A template kind runs its one list per seed; the other kinds have one list per branch.
    n_branches = len(item_seeds) if item_seeds else len(branching.branches)

    # The step logger strips the start time of the step from the state it stores. The fork row and the branch
    # inputs are stored without going through it, so they leave the key out here.
    stored_state = {key: value for key, value in initial_state.items() if key != STEP_STARTED_AT_KEY}
    fork_step_id = create_fork_step(
        process_id=process_id,
        name=branching.name,
        branch_kind=branching.kind,
        initial_state=stored_state,
        item_seeds=item_seeds,
        n_branches=n_branches,
        current_user=current_user,
    )

    branch_indices = pending_branch_indices(fork_step_id, n_branches)
    # __replace_last_state tells safe_logstep to update the fork row in-place rather than write a separate main-log
    # row alongside it.
    result_state = initial_state | {"__replace_last_state": True}
    fork_save_var.set(partial(executor.decide_fork_save, process_id, fork_step_id))
    if not branch_indices:
        # Every branch was inherited: the fork row is created as resolved, and the workflow continues in this run.
        return Success(result_state)

    from orchestrator.core.services.workflows import get_workflow_by_name

    wf_table = get_workflow_by_name(pstat.workflow.name)
    is_task = wf_table.is_task if wf_table else False
    executor.dispatch_branches(process_id, fork_step_id, current_user, is_task, branch_indices)
    return Waiting(result_state)
