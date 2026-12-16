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

"""Unpausing the workflow engine for parallel branches.

A branch that sees the engine paused at a step boundary stops on a Paused row, see
:func:`orchestrator.core.beta.parallel.executor.run_branch`. The unpause sends those branches again.
"""

from __future__ import annotations

from functools import partial
from typing import NamedTuple
from uuid import UUID

import structlog
from sqlalchemy import select

from orchestrator.core.beta.parallel.branching import write_branch_resumed_rows
from orchestrator.core.beta.parallel.executor import (
    dispatch_branches,
    lock_row,
    retry_on_serialization_failure,
    touch_fork_row,
)
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.db.database import transactional
from orchestrator.core.services.processes import (
    SYSTEM_USER,
    is_latest_main_log_step,
    latest_main_log_step,
    latest_step_is_waiting_fork,
)
from orchestrator.core.workflow import TERMINAL_PROCESS_STATUSES, ProcessStatus, StepStatus

logger = structlog.get_logger(__name__)

#: The statuses of a process whose latest main log row can be a fork that is in flight: `running` until the parent saved
#: that it awaits its branches, `awaiting_branches` after.
_FORK_IN_FLIGHT_STATUSES = (ProcessStatus.RUNNING, ProcessStatus.AWAITING_BRANCHES)


class ResumedBranches(NamedTuple):
    """The branches that an unpause wrote a Resumed row for, in a fork of a process, and where to send them."""

    process_id: UUID
    fork_step_id: UUID
    is_task: bool
    branch_indices: list[int]


def resume_paused_branches() -> int:
    """Send the branches that paused again, each once, and return how many were sent.

    Finds the forks that are still in flight: the waiting fork that is the latest row of the main log of a process that
    is `running` or `awaiting_branches`. A branch can pause before the parent has saved that it awaits its branches. A
    process that has ended, or has gone on past the fork as after a retry, is not looked at. For each fork, under its
    row lock, the process is read again and a Resumed row is written for every branch whose latest row is a Paused
    row, unless the process has ended or has gone on past the fork meanwhile. The rows are committed, and only then are
    those branches sent as worker tasks, so a second unpause that runs at the same time finds the Resumed rows as the
    latest rows and sends nothing. A branch that is in the middle of a step has no Paused row and is left alone: it
    notices the lock at its next step, or continues when the lock is released by then.

    Known limitation: when sending fails after the commit, the branches that were not sent stay resumed. The failure is
    logged, with the index of the branch that failed and the indices that were not tried, and a later unpause does not
    send them again, because only a Paused branch is sent. An operator has to recover them, as for a branch whose
    worker died.

    Returns:
        The number of branches that were sent.
    """
    process_ids = db.session.scalars(
        select(ProcessTable.process_id).where(
            ProcessTable.last_status.in_(_FORK_IN_FLIGHT_STATUSES), latest_step_is_waiting_fork()
        )
    ).all()
    fork_steps = filter(None, map(latest_main_log_step, process_ids))
    return sum(_resume_paused_branches_of(fork_step.step_id) for fork_step in fork_steps)


def _resume_paused_branches_of(fork_step_id: UUID) -> int:
    """Send the paused branches of one fork, and return how many were sent."""
    resumed = retry_on_serialization_failure(partial(_write_resumed_rows, fork_step_id))
    if resumed is None or not resumed.branch_indices:
        return 0
    return _send(resumed)


def _write_resumed_rows(fork_step_id: UUID) -> ResumedBranches | None:
    """Write the Resumed rows of the paused branches of a fork under its row lock, and commit them.

    Nothing is written before the lock of the fork row is taken, so that the transaction can be tried again after a
    serialization failure. The process is locked after the fork row, which is the order of the join. Returns
    ``None`` when there is nothing to send: the fork row is resolved meanwhile, its process has ended, or the fork is
    not the latest row of the main log of its process any more, so that the process does not await it.

    A transaction that waited for the lock at `REPEATABLE READ` is refused it when the branch that held it updated the
    fork row, see :func:`orchestrator.core.beta.parallel.executor._log_pause`, and is tried again by the caller. This
    transaction updates the fork row as well, so that a branch that read the lock of the engine before it, and waits
    for the fork lock, is refused it in the same way and reads the lock again.
    """
    with transactional(db, logger):
        fork_step = lock_row(ProcessStepTable, fork_step_id)
        process = lock_row(ProcessTable, fork_step.process_id)
        if (
            fork_step.status != StepStatus.WAITING
            or process.last_status in TERMINAL_PROCESS_STATUSES
            or not is_latest_main_log_step(fork_step)
        ):
            return None
        touch_fork_row(fork_step_id)
        branch_indices = write_branch_resumed_rows(process.process_id, fork_step_id, SYSTEM_USER)
        return ResumedBranches(process.process_id, fork_step_id, process.is_task, branch_indices)


def _send(resumed: ResumedBranches) -> int:
    """Send the branches of ``resumed`` one by one, and return how many were sent.

    A branch that cannot be sent stops the sending, so the log tells which branch failed and which ones were not tried.
    """
    sent = 0
    for branch_index in resumed.branch_indices:
        try:
            dispatch_branches(resumed.process_id, resumed.fork_step_id, SYSTEM_USER, resumed.is_task, [branch_index])
        except Exception:
            logger.exception(
                "Failed to send the resumed branches, they stay resumed",
                process_id=str(resumed.process_id),
                fork_step_id=str(resumed.fork_step_id),
                failed_branch=branch_index,
                not_tried=resumed.branch_indices[sent + 1 :],
            )
            break
        sent += 1
    return sent
