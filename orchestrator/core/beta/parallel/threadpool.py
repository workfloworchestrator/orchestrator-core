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

"""In-process execution of parallel branches on a thread pool."""

from __future__ import annotations

import functools
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from copy import deepcopy
from typing import cast
from uuid import UUID

import structlog
from sqlalchemy.pool import QueuePool

from orchestrator.core.beta.parallel.branching import (
    collect_branch_results,
    make_branch_dblogstep,
    pending_branch_indices,
    update_fork_step,
    worst_status,
)
from orchestrator.core.db import db
from orchestrator.core.db.database import ENGINE_ARGUMENTS
from orchestrator.core.settings import app_settings
from orchestrator.core.utils.datetime import nowtz
from orchestrator.core.utils.errors import error_state_to_dict
from orchestrator.core.workflow import (
    Failed,
    Process,
    StepList,
    StepLogFuncInternal,
    StepStatus,
    Success,
    _exec_steps,
)
from pydantic_forms.types import State

logger = structlog.get_logger(__name__)


# Fixed share of the synchronous database connection pool of `db.engine` reserved for HTTP requests, the scheduler and
# other non-fork users.
_NON_FORK_POOL_RESERVE_FRACTION = 4


@functools.lru_cache(maxsize=None)
def _warn_about_default_concurrency_budget(capacity: int, max_workers: int, requested: int, budget: int) -> None:
    logger.warning(
        "Reducing parallel branch concurrency to the connection-pool budget",
        requested_concurrency=requested,
        branch_budget=budget,
        connection_pool_capacity=capacity,
        max_workers=max_workers,
    )


def _max_parallel_workers(pending: int, max_concurrency: int | None) -> int:
    """Bound one fork's branch threads by the synchronous database connection pool of ``db.engine``."""
    pool = db.engine.pool
    pool_size = pool.size() if isinstance(pool, QueuePool) else cast(int, ENGINE_ARGUMENTS["pool_size"])
    max_overflow = getattr(pool, "_max_overflow", cast(int, ENGINE_ARGUMENTS.get("max_overflow", 0)))
    max_workers = app_settings.MAX_WORKERS

    capacity = pool_size + max_overflow
    non_fork_reserve = max(4, capacity // _NON_FORK_POOL_RESERVE_FRACTION)
    # One process-level quarter (at least four connections) is excluded from all fork budgets for HTTP/scheduler;
    # subtract one parent connection per fork.
    # Fork create/update database scopes do not overlap running branches, so they only imply extra slack.
    # The floor allows serial execution for very high MAX_WORKERS or a small synchronous database connection pool; a
    # warning makes that explicit.
    branch_budget = max(1, (capacity - non_fork_reserve) // max_workers - 1)
    requested = max_concurrency if max_concurrency is not None else max_workers
    if min(pending, requested) > branch_budget:
        if max_concurrency is None:
            _warn_about_default_concurrency_budget(capacity, max_workers, requested, branch_budget)
        else:
            logger.warning(
                "Reducing parallel branch concurrency to the connection-pool budget",
                requested_concurrency=requested,
                branch_budget=branch_budget,
                connection_pool_capacity=capacity,
                max_workers=max_workers,
            )
    return min(pending, requested, branch_budget)


def _run_branch(
    branch: StepList,
    initial_state: State,
    *,
    process_id: UUID | None = None,
    fork_step_id: UUID | None = None,
    branch_index: int = 0,
    current_user: str = "",
    seed_state: State | None = None,
) -> Process:
    """Execute a single parallel branch in its own database scope.

    Args:
        branch: The step list to execute.
        initial_state: The base state to deep-copy for this branch.
        process_id: Process ID for DB logging (None = no DB logging).
        fork_step_id: Fork step ID to link child steps to.
        branch_index: Index of this branch (0-based).
        current_user: User who started the workflow.
        seed_state: Optional per-branch state overrides (used by map_parallel).
    """
    with db.database_scope():
        branch_state = deepcopy(initial_state)
        if seed_state is not None:
            branch_state.update(seed_state)

        branch_logstep: StepLogFuncInternal = (
            make_branch_dblogstep(process_id, fork_step_id, branch_index, current_user, seed_state=seed_state)
            if process_id is not None and fork_step_id is not None
            else lambda step_, p: p  # noqa: E731
        )

        return _exec_steps(branch, Success(branch_state), branch_logstep)


def _branch_step_list(branches: list[StepList], branch_index: int) -> StepList:
    """Return the step list that branch ``branch_index`` runs.

    A step that fans out from a template (``map_parallel``) holds the one template that every branch runs; the other
    kinds hold one step list per branch.
    """
    return branches[branch_index] if len(branches) > 1 else branches[0]


def _run_pending_branches(
    branches: list[StepList],
    initial_state: State,
    pending: list[int],
    *,
    parallel_group_name: str,
    process_id: UUID | None,
    fork_step_id: UUID | None,
    current_user: str,
    max_concurrency: int | None,
    seeds: list[State] | None,
) -> dict[int, Process]:
    """Run the branches at the indices in ``pending`` on a thread pool and wait for all of them.

    Returns the result of each branch under its branch index. A branch that raises does not stop the others: it is
    logged and returned as ``Failed``.
    """
    if not pending:
        return {}

    results: dict[int, Process] = {}
    with ThreadPoolExecutor(max_workers=_max_parallel_workers(len(pending), max_concurrency)) as executor:
        futures = {
            executor.submit(
                copy_context().run,
                _run_branch,
                _branch_step_list(branches, idx),
                initial_state,
                process_id=process_id,
                fork_step_id=fork_step_id,
                branch_index=idx,
                current_user=current_user,
                seed_state=seeds[idx] if seeds else None,
            ): idx
            for idx in pending
        }
        for future in as_completed(futures):
            idx = futures[future]
            try:
                results[idx] = future.result()
            except Exception as e:
                logger.error(
                    "Threadpool branch execution failed",
                    branch_index=idx,
                    parallel_group=parallel_group_name,
                    error=str(e),
                )
                results[idx] = Failed(error_state_to_dict(e))
    return results


def run_branches(
    branches: list[StepList],
    initial_state: State,
    parallel_group_name: str,
    process_id: UUID | None,
    fork_step_id: UUID | None,
    current_user: str,
    max_concurrency: int | None = None,
    seeds: list[State] | None = None,
    n_branches: int = 0,
) -> Process:
    """Execute branches in a thread pool and collect results synchronously.

    Args:
        branches: The step lists of the branching step: one per branch, or the one template every branch runs.
        initial_state: The state each branch starts from.
        parallel_group_name: Group name of the branching step.
        process_id: Process ID for DB logging (None = no DB logging).
        fork_step_id: Fork step ID to link child steps to (None = no fork step).
        current_user: User who started the workflow.
        max_concurrency: Maximum number of branches to run at the same time.
        seeds: Optional per-branch state overrides (used by map_parallel).
        n_branches: Number of branches, which is the number of seeds when there are any.
    """
    pending = pending_branch_indices(fork_step_id, n_branches)

    parallel_start_time = nowtz().timestamp()
    in_memory = _run_pending_branches(
        branches,
        initial_state,
        pending,
        parallel_group_name=parallel_group_name,
        process_id=process_id,
        fork_step_id=fork_step_id,
        current_user=current_user,
        max_concurrency=max_concurrency,
        seeds=seeds,
    )

    # Aggregate from the DB so previously-succeeded branches contribute to the worst-status
    # calculation alongside the branches that just ran in this attempt.
    if fork_step_id is not None:
        results = list(collect_branch_results(fork_step_id).values())
    else:
        # Nothing was logged, so the results of the branches that just ran are all there is.
        results = [in_memory[idx] for idx in pending]

    worst = worst_status(results)

    if fork_step_id is not None:
        fork_status = worst.status if worst is not None else StepStatus.SUCCESS
        update_fork_step(fork_step_id, fork_status, initial_state, n_branches)

    # Tell safe_logstep to update the fork row in-place rather than write a
    # separate main-log row (which would collide with the fork by name).
    if worst is not None:
        return worst.__class__(worst.unwrap() | {"__replace_last_state": True})

    return Success(initial_state | {"__replace_last_state": True, "__last_step_started_at": parallel_start_time})
