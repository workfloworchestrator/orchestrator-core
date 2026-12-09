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

from orchestrator.core.beta.parallel import executor
from orchestrator.core.beta.parallel.branching import create_fork_step
from orchestrator.core.settings import ExecutorType, app_settings
from orchestrator.core.workflow import (
    BranchSpec,
    Process,
    _assert_parallel_step_is_visible,
    process_stat_var,
)
from pydantic_forms.types import State


class ParallelStepsUnsupportedError(Exception):
    """A parallel step ran on an executor that does not support parallel steps."""


def exec_parallel_branches(
    branching: BranchSpec,
    initial_state: State,
    seeds: list[State] | None = None,
) -> Process:
    """Create the fork step of ``branching`` and dispatch its branches to Celery workers.

    The checks run in this order, so a rejected step never creates a fork row:

    1. The executor must be the worker executor (``EXECUTOR=celery``).
    2. A process must be running in this context.
    3. The step must be visible in the workflow's step tree (see :func:`_assert_parallel_step_is_visible`).

    Only then is the fork step created and are the branches dispatched.

    Args:
        branching: The branching step to execute.
        initial_state: The state each branch starts from.
        seeds: Optional per-branch state overrides (used by ``map_parallel``).

    Returns:
        The result of dispatching the branches: the parent workflow suspends as ``Waiting``.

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

    process_id = pstat.process_id
    current_user = pstat.current_user
    # A template kind runs its one list per seed; the other kinds have one list per branch.
    n_branches = len(seeds) if seeds else len(branching.branches)

    # Refuse to run a parallel step that the workflow's step tree walk cannot see. See
    # _assert_parallel_step_is_visible for why that matters.
    _assert_parallel_step_is_visible(pstat.workflow.steps, branching)

    fork_step_id = create_fork_step(process_id, branching.name, initial_state, n_branches, current_user, branching.kind)

    from orchestrator.core.services.workflows import get_workflow_by_name

    wf_table = get_workflow_by_name(pstat.workflow.name)
    is_task = wf_table.is_task if wf_table else False
    return executor.dispatch_branches(
        initial_state, process_id, current_user, fork_step_id, is_task, n_branches, seeds=seeds
    )
