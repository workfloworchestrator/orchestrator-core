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
from collections.abc import Callable
from http import HTTPStatus
from typing import Any
from uuid import UUID

import structlog
from celery.result import AsyncResult
from kombu.exceptions import ConnectionError, OperationalError
from sqlalchemy import select

from orchestrator.core import app_settings
from orchestrator.core.api.error_handling import raise_status
from orchestrator.core.db import ProcessTable, WorkflowTable, db
from orchestrator.core.db.database import transactional
from orchestrator.core.services.executors.types import ExecutorFunction
from orchestrator.core.services.processes import (
    SYSTEM_USER,
    can_be_resumed,
    create_process,
    delete_process,
    set_process_status,
)
from orchestrator.core.services.workflows import get_workflow_by_name
from orchestrator.core.targets import Target
from orchestrator.core.workflow import ProcessStat, ProcessStatus
from pydantic_forms.types import State

logger = structlog.get_logger(__name__)


def _resolve_queue(workflow: WorkflowTable) -> str | None:
    """Return the dedicated queue for this workflow's target, or None for default task_routes routing.

    Pure lookup on an already-loaded workflow row; must never touch the database, as the
    executor closes/commits its session right before publishing. The explicit Target()
    conversion makes a corrupt persisted target fail loudly instead of silently routing
    to the default queue.
    """
    return app_settings.CELERY_TARGET_QUEUES.get(Target(workflow.target))


def _block_when_testing(task_result: AsyncResult) -> None:
    # Enables "Sync celery tasks. This will let the app wait until celery completes"
    if app_settings.TESTING:
        process_id = task_result.get()
        if not process_id:
            raise RuntimeError("Celery worker has failed to resume process")


def _celery_start_process(pstat: ProcessStat, user: str = SYSTEM_USER, **kwargs: Any) -> UUID:
    """Trigger a celery worker to start the given process.

    This wrapper ensures that:
     - The current sqlalchemy SessionTransaction is closed
    """
    from orchestrator.core.services.tasks import NEW_TASK, NEW_WORKFLOW, get_celery_task

    if not (wf_table := get_workflow_by_name(pstat.workflow.name)):
        raise_status(HTTPStatus.NOT_FOUND, "Workflow in Database does not exist")

    task_name = NEW_TASK if wf_table.is_task else NEW_WORKFLOW
    trigger_task = get_celery_task(task_name)
    # Resolve before the session boundary below; no workflow attribute may be read after it.
    queue = _resolve_queue(wf_table)

    # Close the SessionTransaction on the API side.
    db.session.close()

    try:
        # Trigger the celery task. This will create a SessionTransaction on the worker to read the process.
        options = {"queue": queue} if queue else {}
        result = trigger_task.apply_async((pstat.process_id, user), **options)
        logger.debug("Enqueued process", process_id=pstat.process_id, task=task_name, queue=queue or "default")
        _block_when_testing(result)
        return pstat.process_id
    except (ConnectionError, OperationalError) as e:
        # If connection to Redis fails and process can't be started, we need to remove the created process
        logger.warning("Connection error when submitting task to Celery. Delete newly created process from database.")
        delete_process(pstat.process_id)
        raise e


def _celery_resume_process(
    process: ProcessTable,
    *,
    user: str | None = None,
    **kwargs: Any,
) -> bool:
    """Trigger a celery worker to resume the given process.

    This wrapper ensures that:
     - The process has status RESUMED in the database
     - The current sqlalchemy SessionTransaction is committed (and thus closed)
     - The process status is reverted to the old status if triggering celery failed
    """
    from orchestrator.core.services.tasks import RESUME_TASK, RESUME_WORKFLOW, get_celery_task

    last_process_status = process.last_status

    task_name = RESUME_TASK if process.workflow.is_task else RESUME_WORKFLOW
    trigger_task = get_celery_task(task_name)
    # Resolve before the transaction boundary below; no workflow attribute may be read after it.
    queue = _resolve_queue(process.workflow)

    # Final write action to the process: ensure the SessionTransaction is committed on the API side.
    with transactional(db, logger):
        _celery_set_process_status_resumed(process.process_id)

    try:
        # Trigger the celery task. This will create a SessionTransaction on the worker to read the process.
        options = {"queue": queue} if queue else {}
        result = trigger_task.apply_async((process.process_id, user), **options)
        logger.debug("Enqueued process", process_id=process.process_id, task=task_name, queue=queue or "default")
        _block_when_testing(result)

        return process.process_id
    except (ConnectionError, OperationalError) as e:
        logger.warning(
            "Connection error when submitting task to celery. Resetting process status back",
            current_status=process.last_status,
            last_status=last_process_status,
        )
        with transactional(db, logger):
            set_process_status(process.process_id, last_process_status)
        raise e


def _celery_set_process_status_resumed(process_id: UUID) -> None:
    """Set the process status to RESUMED to show its waiting to be picked up by a worker.

    Uses with_for_update to lock the process row, preventing other changes.
    The row is read again under that lock: a status that the session loaded before the lock does not decide.
    Raises an exception when it can't change to RESUMED to prevent it from being added to the queue.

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

    if can_be_resumed(locked_process.last_status):
        locked_process.last_status = ProcessStatus.RESUMED
    else:
        raise ValueError(f"Process has incorrect status to resume: {locked_process.last_status}")


def _celery_validate(validation_workflow: str, json: list[State] | None) -> None:
    pstat = create_process(validation_workflow, user_inputs=json)
    CELERY_EXECUTION_CONTEXT[ExecutorFunction.START](pstat)


CELERY_EXECUTION_CONTEXT: dict[ExecutorFunction, Callable] = {
    ExecutorFunction.START: _celery_start_process,
    ExecutorFunction.RESUME: _celery_resume_process,
    ExecutorFunction.VALIDATE: _celery_validate,
}
