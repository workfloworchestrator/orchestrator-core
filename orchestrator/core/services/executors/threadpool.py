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
from collections.abc import Callable
from functools import partial
from uuid import UUID

import structlog
from sqlalchemy import select

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.db import ProcessTable, db
from orchestrator.core.db.database import transactional
from orchestrator.core.services.executors.types import ExecutorFunction
from orchestrator.core.services.input_state import InputType, retrieve_input_state
from orchestrator.core.services.processes import (
    RESUME_WORKFLOW_REMOVED_ERROR_MSG,
    START_WORKFLOW_REMOVED_ERROR_MSG,
    SYSTEM_USER,
    _run_process_async,
    create_process,
    has_cleared_step,
    load_process,
    merge_state,
    safe_logstep,
)
from orchestrator.core.types import BroadcastFunc
from orchestrator.core.workflow import (
    ProcessStat,
    ProcessStatus,
    runwf,
)
from orchestrator.core.workflows.removed_workflow import removed_workflow
from pydantic_forms.types import State

logger = structlog.get_logger(__name__)


def _set_process_status_running(process_id: UUID) -> None:
    """Set the process status to RUNNING to prevent it from being picked up by multiple workers.

    Uses with_for_update to lock the process row, preventing other changes.
    The row is read again under that lock: a status that the session loaded before the lock does not decide.
    Raises an exception when it's already on status RUNNING to prevent worker from running an already running process.
    Raises an exception when the process is awaiting its parallel branches: nothing resumes it then, it continues
    when they have finished.

    Args:
        process_id: Process ID to fetch process from DB
    """
    stmt = (
        select(ProcessTable)
        .where(ProcessTable.process_id == process_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    result = db.session.execute(stmt)
    locked_process = result.scalar_one_or_none()

    if not locked_process:
        raise ValueError(f"Process not found: {process_id}")

    # The column holds a string, so a status read from the row equals the enum member but is not the member itself.
    if locked_process.last_status == ProcessStatus.AWAITING_BRANCHES:
        raise Exception("Process is awaiting its parallel branches and cannot be started or resumed")

    if locked_process.last_status is not ProcessStatus.RUNNING:
        locked_process.last_status = ProcessStatus.RUNNING
    else:
        raise Exception("Process is already running")


def thread_start_process(
    pstat: ProcessStat,
    user: str = SYSTEM_USER,
    user_model: OIDCUserModel | None = None,
    broadcast_func: BroadcastFunc | None = None,
) -> UUID:
    """Trigger the current thread or threadpool to start the given process.

    This wrapper ensures that:
     - The process has status RUNNING in the database
     - The current sqlalchemy SessionTransaction is committed (and thus closed)
    """
    if pstat.workflow == removed_workflow:
        raise ValueError(START_WORKFLOW_REMOVED_ERROR_MSG)

    # enforce an update to the process status to properly show the process
    _set_process_status_running(pstat.process_id)

    # Final select query on the process: ensure the SessionTransaction is committed.
    # When using threadpool executor, this closes the SessionTransaction on the API, so that the threadpool worker can
    # read the process.
    # When using celery executor, this closes the SessionTransaction on the worker, so that the same worker can read
    # the process. This is not needed, but also doesn't hurt.
    with transactional(db, logger):
        input_data = retrieve_input_state(pstat.process_id, "initial_state", False)

    # Trigger the task in the current thread or threadpool (depends on executor mode).
    pstat.state = pstat.state.map(lambda state: merge_state(state, input_data.input_state))

    # When using celery, the current_user prop is set to SYSTEM, because there is no actual user involved.
    # The `user` property is supplied via the task and is the name of the user that triggered this task.
    # When using the WORKER type, override `current_user` with this value so we have it available in the
    # `created_by` property of a step.
    pstat.current_user = user

    _safe_logstep_with_func = partial(safe_logstep, broadcast_func=broadcast_func)
    return _run_process_async(
        pstat.process_id, lambda: runwf(pstat, _safe_logstep_with_func), broadcast_func=broadcast_func
    )


def thread_resume_process(
    process: ProcessTable,
    *,
    user: str = SYSTEM_USER,
    user_model: OIDCUserModel | None = None,
    broadcast_func: BroadcastFunc | None = None,
) -> UUID:
    """Trigger the current thread or threadpool to resume the given process.

    This wrapper ensures that:
     - The process has status RUNNING in the database
     - The current sqlalchemy SessionTransaction is committed (and thus closed)
    """
    # ATTENTION!! When modifying this function make sure you make similar changes to `resume_workflow` in the test code
    pstat = load_process(process)
    if pstat.workflow == removed_workflow:
        raise ValueError(RESUME_WORKFLOW_REMOVED_ERROR_MSG)

    def input_state(input_type: InputType) -> State:
        return retrieve_input_state(process.process_id, input_type, False).input_state

    # Until a step clears, the steps hold no state (a failed step stores only its error), so resume from the initial
    # state. This happens when the process never ran, or when its first step failed.
    initial_state = {} if has_cleared_step(process.steps) else input_state("initial_state")
    # A process without steps never ran, so it has no input from resuming one.
    user_input = input_state("user_input") if process.steps else {}

    if user:
        # restore the `current_user` prop to provide an answer to the question:
        # "who retried this workflow step?"
        pstat.current_user = user
    pstat.state = pstat.state.map(lambda state: merge_state(merge_state(initial_state, state), user_input))

    # Final write action to the process: ensure the SessionTransaction is committed.
    # When using threadpool executor, this closes the SessionTransaction on the API, so that the threadpool worker can
    # read the process.
    # When using celery executor, this closes the SessionTransaction on the worker, so that the same worker can read
    # the process. This is not needed, but also doesn't hurt.
    with transactional(db, logger):
        # enforce an update to the process status to properly show the process
        _set_process_status_running(process.process_id)

    # Trigger the task in the current thread or threadpool (depends on executor mode).
    _safe_logstep_prep = partial(safe_logstep, broadcast_func=broadcast_func)
    _run_process_async(pstat.process_id, lambda: runwf(pstat, _safe_logstep_prep), broadcast_func=broadcast_func)
    return pstat.process_id


def thread_validate_workflow(validation_workflow: str, json: list[State] | None) -> UUID:
    """Create a validation workflow process and start it via the threadpool executor."""
    pstat = create_process(validation_workflow, user_inputs=json)
    return THREADPOOL_EXECUTION_CONTEXT[ExecutorFunction.START](pstat)


THREADPOOL_EXECUTION_CONTEXT: dict[ExecutorFunction, Callable] = {
    ExecutorFunction.START: thread_start_process,
    ExecutorFunction.RESUME: thread_resume_process,
    ExecutorFunction.VALIDATE: thread_validate_workflow,
}
