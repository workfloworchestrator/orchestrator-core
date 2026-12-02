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

from collections.abc import Collection
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Generator

import structlog
from apscheduler.events import EVENT_JOB_MISSED, EVENT_JOB_SUBMITTED, JobExecutionEvent, JobSubmissionEvent
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.jobstores.sqlalchemy import Job, SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from more_itertools import partition
from pydantic import BaseModel, Field

from orchestrator.core.db import db
from orchestrator.core.db.filters import Filter
from orchestrator.core.db.filters.filters import CallableErrorHandler
from orchestrator.core.db.sorting import Sort
from orchestrator.core.db.sorting.sorting import SortOrder
from orchestrator.core.schedules.service import get_linker_entries_by_schedule_ids, submit_schedule_index
from orchestrator.core.services.subscriptions import get_subscription
from orchestrator.core.settings import app_settings
from orchestrator.core.utils.helpers import camel_to_snake, to_camel
from orchestrator.core.websocket import broadcast_relay, broadcast_schedule_update_to_websocket
from pydantic_forms.types import State

logger = structlog.get_logger(__name__)

executors = {
    "default": ThreadPoolExecutor(app_settings.SCHEDULER_EXECUTOR_THREADS),
}
job_defaults = {
    "coalesce": True,
}


def log_missed_job(event: JobExecutionEvent) -> None:
    """Log a scheduled task that APScheduler skipped because it was picked up after its misfire_grace_time.

    APScheduler itself only logs this as a warning; an error makes the skip noticeable.
    Only the data the event carries is logged. APScheduler calls this listener on an executor thread, and looking up
    the job there would take the scheduler's job store lock: that deadlocks with a scheduler shutdown, which holds the
    lock while it waits for the executor threads, and it slows down the pool during the very burst that causes misfires.

    Args:
        event: The ``EVENT_JOB_MISSED`` event.
    """
    logger.error(
        "Scheduled task was skipped because it was not started within its misfire_grace_time",
        schedule_id=event.job_id,
        scheduled_run_time=event.scheduled_run_time,
    )


def broadcast_executed_schedule(event: JobSubmissionEvent) -> None:
    """Broadcast that a scheduled task has been submitted for execution.

    APScheduler dispatches this event after it has advanced the job's next run time, so clients
    refetching the schedule see the new next run time. The broadcast is only queued here and runs on the broadcast
    relay thread: waiting for the broadcast server on the scheduler thread would make other jobs miss their
    misfire_grace_time.

    Args:
        event: The ``EVENT_JOB_SUBMITTED`` event.
    """
    broadcast_relay.submit(broadcast_schedule_update_to_websocket, event.job_id)


def index_submitted_schedule(event: JobSubmissionEvent) -> None:
    """Update the search index of a schedule that was just handed to an executor, as its next run time changed.

    APScheduler calls this listener on the scheduler thread, after it stored the job's new next run time or removed
    a job that has no run times left. The update is only queued here and runs on the index worker thread: a schedule
    that is not in the index yet needs an embedding call, and waiting for that on the scheduler thread would make
    other jobs miss their misfire_grace_time. Indexing reads the job through a job store of its own, so it never
    takes the scheduler's job store lock (see `log_missed_job`).

    Args:
        event: The ``EVENT_JOB_SUBMITTED`` event.
    """
    submit_schedule_index(event.job_id)


scheduler = BackgroundScheduler(executors=executors, job_defaults=job_defaults)
scheduler.add_listener(log_missed_job, EVENT_JOB_MISSED)
scheduler.add_listener(broadcast_executed_schedule, EVENT_JOB_SUBMITTED)
scheduler.add_listener(index_submitted_schedule, EVENT_JOB_SUBMITTED)


class OrchestratorJobStore(SQLAlchemyJobStore):
    """SQLAlchemy job store that can also load a chosen set of jobs."""

    def get_jobs_by_ids(self, job_ids: Collection[str]) -> list[Job]:
        """Return the jobs with the given ids, like `get_all_jobs` does for every job.

        Args:
            job_ids: The APScheduler job ids to load. Ids without a job are left out.
        """
        if not job_ids:
            return []

        # `jobs_t` is APScheduler's jobs table; `_get_jobs` adds each condition to the WHERE clause of its query.
        job_id_column = self.jobs_t.c.id
        is_requested_job = job_id_column.in_(job_ids)
        jobs = self._get_jobs(is_requested_job)
        # Same ordering as `get_all_jobs`: paused jobs (no next run time) go last.
        self._fix_paused_jobs_sorting(jobs)
        return jobs


@contextmanager
def get_scheduler_store() -> Generator[OrchestratorJobStore, Any, None]:
    store = OrchestratorJobStore(engine=db.engine)
    try:
        yield store
    finally:
        store.shutdown()


def get_all_scheduler_tasks() -> list[Job]:
    with get_scheduler_store() as scheduler_store:
        return scheduler_store.get_all_jobs()


def get_scheduler_tasks_by_ids(job_ids: Collection[str]) -> list[Job]:
    with get_scheduler_store() as scheduler_store:
        return scheduler_store.get_jobs_by_ids(job_ids)


def get_scheduler_task(job_id: str) -> Job | None:
    with get_scheduler_store() as scheduler_store:
        return scheduler_store.lookup_job(job_id)


@contextmanager
def get_scheduler(paused: bool = False) -> Generator[BackgroundScheduler, Any, None]:
    with get_scheduler_store() as store:
        try:
            scheduler.add_jobstore(store)
        except ValueError:
            pass
        scheduler.start(paused=paused)

        try:
            yield scheduler
        finally:
            scheduler.shutdown()


class ScheduledTask(BaseModel):
    id: str
    workflow_id: str | None = None
    workflow_name: str | None = None
    name: str | None = None
    next_run_time: datetime | None = None
    trigger: str
    subscription_id: str | None = None
    subscription_description: str | None = None
    form_inputs: list[State] = Field(default_factory=list)


SCHEDULED_TASK_NON_FILTERABLE_KEYS: set[str] = {
    "subscription_id",
    "subscription_description",
    "form_inputs",
    # Displayed only: the name lives in the job kwargs and API-managed jobs always have one.
    "workflow_name",
}
scheduled_task_keys = set(ScheduledTask.model_fields.keys()) - SCHEDULED_TASK_NON_FILTERABLE_KEYS
scheduled_task_filter_keys = sorted(scheduled_task_keys | {to_camel(key) for key in scheduled_task_keys})
scheduled_task_sort_keys = scheduled_task_filter_keys


def scheduled_task_in_filter(job: ScheduledTask, filter_by: list[Filter]) -> bool:
    return any(f.value.lower() in getattr(job, camel_to_snake(f.field), "").lower() for f in filter_by)


def filter_scheduled_tasks(
    scheduled_tasks: list[ScheduledTask],
    handle_filter_error: CallableErrorHandler,
    filter_by: list[Filter] | None = None,
) -> list[ScheduledTask]:
    if not filter_by:
        return scheduled_tasks

    try:
        invalid_filters, valid_filters = partition(lambda x: x.field in scheduled_task_filter_keys, filter_by)

        if invalid_list := [item.field for item in invalid_filters]:
            handle_filter_error(
                "Invalid filter arguments", invalid_filters=invalid_list, valid_filter_keys=scheduled_task_filter_keys
            )

        valid_filter_list = list(valid_filters)
        return [task for task in scheduled_tasks if scheduled_task_in_filter(task, valid_filter_list)]
    except Exception as e:
        handle_filter_error(str(e))
        return []


def _invert(value: Any) -> Any:
    """Invert value for descending order."""
    if isinstance(value, (int, float)):
        return -value
    if isinstance(value, str):
        return tuple(-ord(c) for c in value)
    if isinstance(value, datetime):
        return -value.timestamp()
    return value


def sort_key(sort_field: str, sort_order: SortOrder) -> Any:
    def _sort_key(task: Any) -> Any:
        value = getattr(task, camel_to_snake(sort_field), None)
        if sort_field == "next_run_time" and value is None:
            return float("inf") if sort_order == SortOrder.ASC else float("-inf")
        return value if sort_order == SortOrder.ASC else _invert(value)

    return _sort_key


def sort_scheduled_tasks(
    scheduled_tasks: list[ScheduledTask], handle_sort_error: CallableErrorHandler, sort_by: list[Sort] | None = None
) -> list[ScheduledTask]:
    if not sort_by:
        return scheduled_tasks

    try:
        invalid_sorting, valid_sorting = partition(lambda x: x.field in scheduled_task_sort_keys, sort_by)
        if invalid_list := [item.field for item in invalid_sorting]:
            handle_sort_error(
                "Invalid sort arguments", invalid_sorting=invalid_list, valid_sort_keys=scheduled_task_sort_keys
            )

        valid_sort_list = list(valid_sorting)
        return sorted(
            scheduled_tasks, key=lambda task: tuple(sort_key(sort.field, sort.order)(task) for sort in valid_sort_list)
        )
    except Exception as e:
        handle_sort_error(str(e))
        return []


def default_error_handler(message: str, **context) -> None:  # type: ignore
    from orchestrator.core.graphql.utils.create_resolver_error_handler import _format_context

    raise ValueError(f"{message} {_format_context(context)}")


def _workflow_ids_by_job_id(jobs: list[Job]) -> dict[str, str]:
    """Return the workflow_id the linker table records for each of the jobs, keyed by job id.

    Jobs without an entry, such as those created by the scheduler decorator, are left out: they are not API managed.
    """
    return {
        str(entry.schedule_id): str(entry.workflow_id)
        for entry in get_linker_entries_by_schedule_ids([job.id for job in jobs])
    }


def scheduled_task_kwargs(job: Job) -> tuple[str | None, str | None, list[State]]:
    """Derive the workflow, subscription and form inputs a scheduled job will run with.

    The inputs live in the job's kwargs, under ``user_inputs``: the same list ``run_start_workflow_scheduler_task``
    posts as the workflow's form. Jobs added without kwargs (by the decorator) or with inputs of another shape have
    none.

    Args:
        job: The APScheduler job, or any object exposing ``kwargs``.

    Returns:
        - subscription_id: the ``subscription_id`` of the first input or None
        - workflow_name: the ``workflow_name`` of the job or None for a job added by the decorator
        - inputs: the input states, with everything that is not a dict dropped
    """
    kwargs = getattr(job, "kwargs", None) or {}
    workflow_name = kwargs.get("workflow_name")
    user_inputs = kwargs.get("user_inputs")
    if not isinstance(user_inputs, list):
        return None, workflow_name, []
    inputs = [item for item in user_inputs if isinstance(item, dict)]
    subscription_id = inputs[0].get("subscription_id") if inputs else None
    if not isinstance(subscription_id, str) or not subscription_id:
        subscription_id = None
    return subscription_id, workflow_name, inputs


def _get_subscription_description(subscription_id: str | None) -> str | None:
    """Return the description of a subscription, or None when there is no id or no such subscription.

    A deleted or malformed subscription id is logged rather than raised: the schedule that runs with it is still worth
    reporting. Failures to read the database are not caught.
    """
    if not subscription_id:
        return None
    try:
        return get_subscription(subscription_id).description
    except ValueError as e:
        logger.warning(
            "Could not look up the description of a schedule's subscription",
            subscription_id=subscription_id,
            error=str(e),
        )
        return None


def _scheduled_task_from_job(task: Job, workflow_id: str | None) -> ScheduledTask:
    """Build the GraphQL-facing task for an APScheduler job, including the inputs it will run with.

    This looks up the description of the task's subscription, so build tasks only for the jobs that are reported.

    Args:
        task: The APScheduler job.
        workflow_id: The workflow the linker table records for the job, or None when it records none.

    Returns:
        The task as the query reports it.
    """
    subscription_id, workflow_name, form_inputs = scheduled_task_kwargs(task)
    return ScheduledTask(
        id=task.id,
        workflow_id=workflow_id,
        workflow_name=workflow_name,
        name=task.name,
        next_run_time=task.next_run_time,
        trigger=str(task.trigger),
        subscription_id=subscription_id,
        subscription_description=_get_subscription_description(subscription_id),
        form_inputs=form_inputs,
    )


def scheduled_tasks_from_jobs(
    jobs: list[Job],
    include_decorator_scheduled_tasks: bool = False,
) -> list[ScheduledTask]:
    """Build the GraphQL-facing tasks for APScheduler jobs, adding each one's workflow_id from the linker table.

    Args:
        jobs: The APScheduler jobs to build tasks for.
        include_decorator_scheduled_tasks: Whether to keep jobs without a workflow_id in the linker table. When False,
            those jobs are excluded from the result.

    Returns:
        The tasks of the jobs that have a workflow_id, or of all jobs when decorator tasks are included.
    """
    workflow_ids = _workflow_ids_by_job_id(jobs)

    return [
        _scheduled_task_from_job(job, workflow_ids.get(job.id))
        for job in jobs
        if job.id in workflow_ids or include_decorator_scheduled_tasks
    ]


def get_scheduler_tasks(
    first: int = 10,
    after: int = 0,
    filter_by: list[Filter] | None = None,
    sort_by: list[Sort] | None = None,
    error_handler: CallableErrorHandler = default_error_handler,
) -> tuple[list[ScheduledTask], int]:
    scheduled_tasks = get_all_scheduler_tasks()
    scheduled_tasks = filter_scheduled_tasks(scheduled_tasks, error_handler, filter_by)
    scheduled_tasks = sort_scheduled_tasks(scheduled_tasks, error_handler, sort_by)

    workflow_ids = _workflow_ids_by_job_id(scheduled_tasks)
    api_managed_jobs = [job for job in scheduled_tasks if job.id in workflow_ids]
    total = len(api_managed_jobs)
    # One job more than the page, to tell whether a next page follows.
    page_jobs = api_managed_jobs[after : after + first + 1]

    return [_scheduled_task_from_job(job, workflow_ids[job.id]) for job in page_jobs], total
