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
import json
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any
from uuid import UUID, uuid4

import structlog
from apscheduler.schedulers.base import BaseScheduler
from apscheduler.triggers.base import BaseTrigger
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.core import app_settings
from orchestrator.core.db import db
from orchestrator.core.db.models import WorkflowApschedulerJob
from orchestrator.core.schemas.schedules import (
    APSchedulerJobCreate,
    APSchedulerJobDelete,
    APSchedulerJobs,
    APSchedulerJobUpdate,
    APSJobAdapter,
    build_trigger,
)
from orchestrator.core.search.core.types import EntityType
from orchestrator.core.search.indexing import run_indexing_for_entity
from orchestrator.core.services.processes import start_process
from orchestrator.core.services.workflows import get_workflow_by_name, get_workflow_by_workflow_id
from orchestrator.core.settings import llm_settings
from orchestrator.core.utils.errors import StartPredicateError
from orchestrator.core.utils.redis_client import create_redis_asyncio_client, create_redis_client
from orchestrator.core.websocket import broadcast_relay, broadcast_schedule_update_to_websocket
from pydantic_forms.exceptions import FormValidationError
from pydantic_forms.types import State

redis_connection = create_redis_client(app_settings.CACHE_URI.get_secret_value())
redis_connection_async = create_redis_asyncio_client(app_settings.CACHE_URI.get_secret_value())

SCHEDULER_QUEUE = "scheduler:queue:"


logger = structlog.get_logger(__name__)


def serialize_payload(payload: APSchedulerJobs) -> bytes:
    """Serialize the payload to bytes for Redis storage.

    Args:
        payload: APSchedulerJobs The scheduled task payload.
    """
    data = json.loads(payload.model_dump_json())
    data["scheduled_type"] = payload.scheduled_type
    return json.dumps(data).encode()


def deserialize_payload(bytes_dump: bytes) -> APSchedulerJobs:
    """Deserialize the payload from bytes for Redis retrieval.

    Args:
        bytes_dump: bytes The serialized payload.
    """
    json_dump = bytes_dump.decode()
    return APSJobAdapter.validate_json(json_dump)


def add_scheduled_task_to_queue(payload: APSchedulerJobs) -> None:
    """Create a scheduled task service function.

    We need to create, update or delete an apscheduler job, and put the
    workflow and schedule_id in the linker table workflows_apscheduler_jobs.
    This is done by adding a job to a redis queue which will be executed
    when the scheduler runs.

    Args:
        payload: APSchedulerJobs The scheduled task to create, update or delete
    """
    bytes_dump = serialize_payload(payload)
    redis_connection.lpush(SCHEDULER_QUEUE, bytes_dump)
    logger.info("Added scheduled task to queue")


async def add_scheduled_task_to_queue_async(payload: APSchedulerJobs) -> None:
    """Async counterpart to :func:`add_scheduled_task_to_queue` for use in async endpoints.

    Args:
        payload: APSchedulerJobs The scheduled task to create, update or delete
    """
    bytes_dump = serialize_payload(payload)
    await redis_connection_async.lpush(SCHEDULER_QUEUE, bytes_dump)
    logger.info("Added scheduled task to queue")


def _delete_scheduled_tasks(schedules: list[WorkflowApschedulerJob]) -> None:
    for ws in schedules:
        delete_payload = APSchedulerJobDelete(workflow_id=ws.workflow_id, schedule_id=ws.schedule_id)
        add_scheduled_task_to_queue(delete_payload)


def add_unique_scheduled_task_to_queue(payload: APSchedulerJobCreate, *, recreate: bool = False) -> bool:
    """Create a unique scheduled task service function.

    Checks if the workflow is already scheduled before creating an apscheduler
    job, and putting the workflow and schedule_id in the linker table
    workflows_apscheduler_jobs.
    This is done by adding a job to a redis queue which will be executed
    when the scheduler runs.

    This function is not safe for concurrent usage and when the scheduler is not
    running, as there might be a race condition between adding a job and checking
    if it already exists in the database.

    Args:
        payload: APSchedulerJobCreate The scheduled task to create.
        recreate: Whether to delete existing schedule(s) for the workflow

    Returns:
        True when the scheduled task was added to the queue
        False when the scheduled task was not added to the queue
    """
    schedules = db.session.scalars(select(WorkflowApschedulerJob).filter_by(workflow_id=payload.workflow_id)).all()
    if schedules:
        if not recreate:
            logger.info(
                "Not scheduling workflow as there are existing schedules, and recreate is not set", existing=schedules
            )
            return False
        logger.info("Deleting existing schedules for workflow", existing=schedules)
        _delete_scheduled_tasks(
            schedules,  # type: ignore[arg-type]
        )
    add_scheduled_task_to_queue(payload)
    return True


def load_schedules(schedules: Sequence[dict[str, Any]], *, recreate: bool = False) -> list[str]:
    """Register schedules declared in code, resolving each workflow by name.

    This is the entry point core's own ``scheduler load-initial-schedule`` uses, and the supported
    way for a project to register its schedules at deploy time, where the REST API is not reachable.
    See :func:`add_unique_scheduled_task_to_queue` for the idempotency caveat.

    Args:
        schedules: Dicts of :class:`APSchedulerJobCreate` fields minus ``workflow_id``, which is
            resolved from ``workflow_name``.
        recreate: Whether to delete existing schedule(s) for each workflow first.

    Returns:
        The ``workflow_name`` of each schedule that was skipped because no such workflow is
        registered. Raise on a non-empty list to fail a deploy on an unmigrated workflow.

    Raises:
        ValueError: A schedule's ``workflow_name`` is missing or not a string, or two schedules name
            the same workflow — malformed declarations rather than unknown workflows. Uncaught, this
            exits the CLI non-zero with a traceback.
        ValidationError: A schedule's remaining fields do not build an :class:`APSchedulerJobCreate`,
            for example ``trigger_kwargs`` the trigger rejects.

    Every schedule is validated before any of them is queued, so malformed input registers nothing.
    """

    def workflow_name_of(schedule: dict[str, Any]) -> str:
        """Return the schedule's workflow name, rejecting one that is missing or not a string."""
        workflow_name = schedule["workflow_name"]
        if not isinstance(workflow_name, str) or not workflow_name:
            raise ValueError(
                f"Schedule {schedule.get('name', schedule)!r} has no valid workflow_name: {workflow_name!r}"
            )
        return workflow_name

    def to_payload(schedule: dict[str, Any], workflow_name: str) -> APSchedulerJobCreate | None:
        """Build the payload for one schedule, or None when its workflow is unknown."""
        workflow = get_workflow_by_name(workflow_name)
        if not workflow:
            logger.warning("Skipping schedule for unknown workflow", workflow_name=workflow_name)
            return None
        return APSchedulerJobCreate(**(schedule | {"workflow_id": workflow.workflow_id}))

    workflow_names = [workflow_name_of(schedule) for schedule in schedules]
    if duplicates := [name for name, count in Counter(workflow_names).items() if count > 1]:
        raise ValueError(
            f"Multiple schedules declared for workflow(s): {duplicates}. "
            "load_schedules registers at most one schedule per workflow; use the API for more."
        )

    payloads = [to_payload(schedule, name) for schedule, name in zip(schedules, workflow_names)]
    for payload in filter(None, payloads):
        logger.info("Loading schedule", payload=payload)
        add_unique_scheduled_task_to_queue(payload, recreate=recreate)

    return [name for name, payload in zip(workflow_names, payloads) if payload is None]


def get_linker_entries_by_schedule_ids(schedule_ids: list[str]) -> list[WorkflowApschedulerJob]:
    """Get linker table entries for multiple schedule IDs in a single query.

    Args:
        schedule_ids: list[str] — One or many schedule IDs.

    Returns:
        list[WorkflowApschedulerJob]: All linker table rows matching those IDs.
    """
    if not schedule_ids:
        return []

    stmt = select(WorkflowApschedulerJob).where(WorkflowApschedulerJob.schedule_id.in_(schedule_ids))
    return list(db.session.scalars(stmt))


async def get_linker_entries_by_schedule_ids_async(
    schedule_ids: list[str], session: AsyncSession
) -> list[WorkflowApschedulerJob]:
    """Async counterpart to :func:`get_linker_entries_by_schedule_ids` for use in async endpoints."""
    if not schedule_ids:
        return []

    stmt = select(WorkflowApschedulerJob).where(WorkflowApschedulerJob.schedule_id.in_(schedule_ids))
    return list(await session.scalars(stmt))


def _add_linker_entry(workflow_id: UUID, schedule_id: str) -> None:
    """Add an entry to the linker table workflows_apscheduler_jobs.

    Args:
        workflow_id: UUID The workflow ID.
        schedule_id: str The schedule ID.
    """
    workflows_apscheduler_job = WorkflowApschedulerJob(workflow_id=workflow_id, schedule_id=schedule_id)
    db.session.add(workflows_apscheduler_job)
    db.session.commit()


def _delete_linker_entry(workflow_id: UUID, schedule_id: str) -> None:
    """Delete an entry from the linker table workflows_apscheduler_jobs.

    Args:
        workflow_id: UUID The workflow ID.
        schedule_id: str The schedule ID.
    """
    db.session.execute(
        delete(WorkflowApschedulerJob).where(
            WorkflowApschedulerJob.workflow_id == workflow_id, WorkflowApschedulerJob.schedule_id == schedule_id
        )
    )
    db.session.commit()


def _linker_entry_exists(workflow_id: UUID, schedule_id: str) -> bool:
    """Check whether the linker table workflows_apscheduler_jobs links the schedule to the workflow.

    Args:
        workflow_id: UUID The workflow ID.
        schedule_id: str The schedule ID.
    """
    stmt = select(WorkflowApschedulerJob.schedule_id).where(
        WorkflowApschedulerJob.workflow_id == workflow_id, WorkflowApschedulerJob.schedule_id == schedule_id
    )
    return db.session.scalar(stmt) is not None


def index_schedule(schedule_id: str) -> None:
    """Bring the search index in line with one schedule.

    Indexing a schedule that no longer exists removes it from the index. A schedule exists as long as it has
    a linker entry; that entry disappears on delete and, through its foreign key, when APScheduler removes a
    job that has no run times left.

    Args:
        schedule_id: The APScheduler job id.

    Raises:
        Exception: Only when `llm_settings.SEARCH_INDEXING_STRICT` is True. Otherwise failures are logged
            and swallowed, so the search index never blocks scheduling.
    """
    try:
        run_indexing_for_entity(EntityType.SCHEDULE, schedule_id)
    except Exception as ex:
        if llm_settings.SEARCH_INDEXING_STRICT:
            raise
        logger.warning("Failed to index schedule", schedule_id=schedule_id, error=str(ex))


# One worker, so index updates run one at a time and in the order they were submitted.
_schedule_index_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="schedule-index")


def _index_schedule_in_background(schedule_id: str) -> None:
    """Index one schedule on the index worker thread, which needs a database scope of its own."""
    try:
        with db.database_scope():
            index_schedule(schedule_id)
    except Exception:
        logger.exception("Failed to index schedule in the background", schedule_id=schedule_id)
        raise


def submit_schedule_index(schedule_id: str) -> Future[None]:
    """Queue a search index update for one schedule, without waiting for it.

    Indexing can call the embedding API, which may take as long as its timeout. The scheduler thread and the thread
    that processes schedule changes must not wait for that, or schedules run late and miss their grace time.

    All updates run on one worker thread, in the order they were submitted. An update therefore never overtakes an
    earlier one for the same schedule: the update that removes a finished schedule can't be undone by an older
    update that is still writing.

    Args:
        schedule_id: The APScheduler job id.

    Returns:
        The pending update. It holds the error when indexing failed with `llm_settings.SEARCH_INDEXING_STRICT` set;
        the error is logged either way, so the result can be ignored.
    """
    return _schedule_index_executor.submit(_index_schedule_in_background, schedule_id)


def run_start_workflow_scheduler_task(workflow_name: str, user_inputs: list[State] | None = None) -> None:
    """Function to start a workflow from the scheduler.

    Warning: Do not move or rename this function. Its fully qualified path is persisted in
        pickled APScheduler job state (``apscheduler_jobs.job_state``). Changing the
        path will invalidate all existing scheduled tasks. If a rename is unavoidable,
        add a data migration to rewrite the stored ``func`` references — see
        ``2026-05-18_cab8b6a0ac92_fix_scheduled_tasks_issue.py`` for an example.

    Args:
        workflow_name: str The name of the workflow to start.
        user_inputs: user inputs for the workflow to start.
    """
    log = logger.bind(workflow_name=workflow_name)
    try:
        with db.database_scope():
            log.info("Starting workflow")
            process_id = start_process(workflow_name, user_inputs)
            log.info("Started workflow", process_id=process_id)
    except FormValidationError:
        log.info("Skipping scheduled task -> the user inputs have become invalid")
    except StartPredicateError:
        log.info("Skipping scheduled task -> start predicate not satisfied")
    except Exception as e:
        log.exception("Failed to start scheduled task - unexpected error", error=e)


def _add_scheduled_task(payload: APSchedulerJobCreate, scheduler_connection: BaseScheduler) -> None:
    """Create a new scheduled task in the scheduler and also in the linker table.

    Args:
        payload: APSchedulerJobCreate The scheduled task to create.
        scheduler_connection: BaseScheduler The scheduler connection.
    """
    logger.info("Adding scheduled task", payload=payload)

    workflow_description = None
    # Check if a workflow exists - we cannot schedule a non-existing workflow
    workflow = get_workflow_by_workflow_id(str(payload.workflow_id))
    if not workflow:
        raise ValueError(f"Workflow with id {payload.workflow_id} does not exist.")
    if workflow.name != payload.workflow_name:
        raise ValueError(f"Workflow with id {payload.workflow_id} is not the workflow '{payload.workflow_name}'.")
    workflow_description = workflow.description

    # This function is always the same for scheduled tasks, it will run the workflow
    func = run_start_workflow_scheduler_task

    # Ensure payload has required data
    if not payload.trigger or not payload.workflow_name or not payload.trigger_kwargs or not payload.workflow_id:
        raise ValueError("Trigger must be specified for scheduled tasks.")

    schedule_id = str(uuid4())
    scheduler_connection.add_job(
        func=func,
        trigger=payload.trigger,
        id=schedule_id,
        name=payload.name or workflow_description,
        kwargs={"workflow_name": payload.workflow_name, "user_inputs": payload.user_inputs},
        **payload.job_options(),
        **(payload.trigger_kwargs or {}),
    )

    _add_linker_entry(workflow_id=payload.workflow_id, schedule_id=schedule_id)
    broadcast_relay.submit(broadcast_schedule_update_to_websocket, schedule_id)
    submit_schedule_index(schedule_id)


def _build_trigger_on_update(trigger_name: str | None, trigger_kwargs: dict) -> BaseTrigger | None:
    if not trigger_name or not trigger_kwargs:
        logger.info("Skipping building trigger as no trigger information is provided")
        return None

    return build_trigger(trigger_name, trigger_kwargs)


def _update_scheduled_task(payload: APSchedulerJobUpdate, scheduler_connection: BaseScheduler) -> None:
    """Update an existing scheduled task in the scheduler.

    Only allow update of name, trigger and the job options (misfire_grace_time, coalesce)
    Job id must be that of an existing job
    Do not insert in linker table - it should already exist.

    Args:
        payload: APSchedulerJobUpdate The scheduled task to update.
        scheduler_connection: BaseScheduler The scheduler connection.
    """
    logger.info("Updating scheduled task", payload=payload)

    schedule_id = str(payload.schedule_id)
    job = scheduler_connection.get_job(job_id=schedule_id)
    if not job:
        raise ValueError(f"Schedule Job with id {schedule_id} does not exist.")

    trigger = _build_trigger_on_update(payload.trigger, payload.trigger_kwargs or {})
    modify_kwargs = payload.job_options()

    if trigger:
        job = job.reschedule(trigger=trigger)

    if payload.name:
        modify_kwargs["name"] = payload.name

    job.modify(**modify_kwargs)
    broadcast_relay.submit(broadcast_schedule_update_to_websocket, schedule_id)
    submit_schedule_index(schedule_id)


def _delete_scheduled_task(payload: APSchedulerJobDelete, scheduler_connection: BaseScheduler) -> None:
    """Delete an existing scheduled task in the scheduler and also in the linker table.

    The task is only deleted when the linker table links the schedule to the workflow of the payload, so a
    payload can never remove a schedule that belongs to another workflow.

    Args:
        payload: APSchedulerJobDelete The scheduled task to delete.
        scheduler_connection: BaseScheduler The scheduler connection.
    """
    logger.info("Deleting scheduled task", payload=payload)

    if payload.schedule_id is None:
        logger.warning("Not deleting scheduled task: no schedule_id given", payload=payload)
        return

    schedule_id = str(payload.schedule_id)
    if not _linker_entry_exists(workflow_id=payload.workflow_id, schedule_id=schedule_id):
        logger.warning("Not deleting scheduled task: the schedule is not linked to the workflow", payload=payload)
        return

    scheduler_connection.remove_job(job_id=schedule_id)
    _delete_linker_entry(workflow_id=payload.workflow_id, schedule_id=schedule_id)
    submit_schedule_index(schedule_id)
    broadcast_relay.submit(broadcast_schedule_update_to_websocket, schedule_id)


def workflow_scheduler_queue(queue_item: tuple[str, bytes], scheduler_connection: BaseScheduler) -> None:
    """Process an item from the scheduler queue.

    Args:
        queue_item: tuple[str, bytes] The item from the scheduler queue.
        scheduler_connection: BaseScheduler The scheduler connection.
    """
    try:
        _, bytes_dump = queue_item
        payload = deserialize_payload(bytes_dump)
        match payload:
            case APSchedulerJobCreate():
                _add_scheduled_task(payload, scheduler_connection)
            case APSchedulerJobUpdate():
                _update_scheduled_task(payload, scheduler_connection)
            case APSchedulerJobDelete():
                _delete_scheduled_task(payload, scheduler_connection)
    except Exception:
        logger.exception("Error processing scheduler queue item")
