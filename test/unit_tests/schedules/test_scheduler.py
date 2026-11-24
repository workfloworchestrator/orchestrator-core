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

"""Tests for the scheduler job options (misfire_grace_time, coalesce) and the reporting of missed jobs."""

import threading
import time
from collections.abc import Iterator, MutableMapping
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest import mock
from uuid import uuid4

import pytest
from apscheduler.events import (
    EVENT_JOB_EXECUTED,
    EVENT_JOB_MISSED,
    EVENT_JOB_SUBMITTED,
    JobExecutionEvent,
    JobSubmissionEvent,
)
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from structlog.testing import capture_logs

from orchestrator.core.schedules.scheduler import (
    broadcast_executed_schedule,
    get_scheduler_tasks,
    get_subscription_description,
    index_submitted_schedule,
    job_defaults,
    log_missed_job,
    scheduled_task_inputs,
    scheduled_tasks_from_jobs,
)
from orchestrator.core.schedules.service import _add_scheduled_task, _delete_scheduled_task, _update_scheduled_task
from orchestrator.core.schemas.schedules import APSchedulerJobCreate, APSchedulerJobDelete, APSchedulerJobUpdate
from orchestrator.core.utils.errors import DBInternalError
from orchestrator.core.websocket import broadcast_schedule_update_to_websocket

JOB_COUNT = 25
# Roughly the time start_process takes; with one thread, JOB_COUNT jobs take ~2.5s, far beyond the 1s default grace.
JOB_DURATION = 0.1


def create_payload(**options) -> APSchedulerJobCreate:
    return APSchedulerJobCreate(
        workflow_name="task_validate_products",
        workflow_id=uuid4(),
        trigger="interval",
        trigger_kwargs={"hours": 1},
        **options,
    )


@pytest.fixture(autouse=True)
def mock_submit_schedule_index() -> Iterator[mock.Mock]:
    """Keep the search index out of these tests; schedule changes would otherwise reach for the database."""
    with mock.patch("orchestrator.core.schedules.service.submit_schedule_index") as mock_submit:
        yield mock_submit


@pytest.fixture
def known_workflow() -> Iterator[None]:
    with (
        mock.patch(
            "orchestrator.core.schedules.service.get_workflow_by_workflow_id",
            return_value=SimpleNamespace(description="Validate products"),
        ),
        mock.patch("orchestrator.core.schedules.service._add_linker_entry"),
    ):
        yield


@pytest.mark.parametrize(
    "options,expected",
    [
        pytest.param({}, {}, id="defaults-not-passed"),
        pytest.param({"misfire_grace_time": 60}, {"misfire_grace_time": 60}, id="misfire-grace-time"),
        pytest.param({"coalesce": False}, {"coalesce": False}, id="coalesce"),
        pytest.param(
            {"misfire_grace_time": 300, "coalesce": True}, {"misfire_grace_time": 300, "coalesce": True}, id="both"
        ),
    ],
)
def test_add_scheduled_task_passes_only_set_job_options(known_workflow, options, expected):
    scheduler_connection = mock.Mock()

    _add_scheduled_task(create_payload(**options), scheduler_connection)

    add_job_kwargs = scheduler_connection.add_job.call_args.kwargs
    assert {key: add_job_kwargs[key] for key in ("misfire_grace_time", "coalesce") if key in add_job_kwargs} == expected
    assert add_job_kwargs["hours"] == 1


@pytest.mark.parametrize(
    "options,expected",
    [
        pytest.param({}, {}, id="defaults-unchanged"),
        pytest.param({"misfire_grace_time": 60}, {"misfire_grace_time": 60}, id="misfire-grace-time"),
        pytest.param({"coalesce": False, "name": "renamed"}, {"coalesce": False, "name": "renamed"}, id="with-name"),
    ],
)
def test_update_scheduled_task_modifies_only_set_job_options(options, expected):
    job = mock.Mock()
    scheduler_connection = mock.Mock(get_job=mock.Mock(return_value=job))

    _update_scheduled_task(APSchedulerJobUpdate(schedule_id=uuid4(), **options), scheduler_connection)

    job.reschedule.assert_not_called()
    job.modify.assert_called_once_with(**expected)


def test_add_scheduled_task_broadcasts_the_new_schedule(known_workflow, mock_submit_schedule_index):
    scheduler_connection = mock.Mock()

    with mock.patch("orchestrator.core.schedules.service.broadcast_relay") as relay:
        _add_scheduled_task(create_payload(), scheduler_connection)

    schedule_id = scheduler_connection.add_job.call_args.kwargs["id"]
    relay.submit.assert_called_once_with(broadcast_schedule_update_to_websocket, schedule_id)
    # Only queueing here means a failed broadcast cannot skip the index update.
    mock_submit_schedule_index.assert_called_once_with(schedule_id)


def test_update_scheduled_task_broadcasts_the_schedule():
    schedule_id = uuid4()
    scheduler_connection = mock.Mock(get_job=mock.Mock(return_value=mock.Mock()))

    with mock.patch("orchestrator.core.schedules.service.broadcast_relay") as relay:
        _update_scheduled_task(APSchedulerJobUpdate(schedule_id=schedule_id), scheduler_connection)

    relay.submit.assert_called_once_with(broadcast_schedule_update_to_websocket, str(schedule_id))


def test_delete_scheduled_task_broadcasts_the_schedule():
    schedule_id = uuid4()
    payload = APSchedulerJobDelete(workflow_id=uuid4(), schedule_id=schedule_id)
    scheduler_connection = mock.Mock()

    with (
        mock.patch("orchestrator.core.schedules.service._delete_linker_entry"),
        mock.patch("orchestrator.core.schedules.service.broadcast_relay") as relay,
    ):
        _delete_scheduled_task(payload, scheduler_connection)

    relay.submit.assert_called_once_with(broadcast_schedule_update_to_websocket, str(schedule_id))


def test_job_options_are_applied_to_the_apscheduler_job(known_workflow):
    scheduler_connection = BackgroundScheduler(job_defaults=job_defaults)

    _add_scheduled_task(create_payload(misfire_grace_time=120, coalesce=False), scheduler_connection)
    _add_scheduled_task(create_payload(), scheduler_connection)

    # APScheduler applies the job defaults to pending jobs when the scheduler starts
    scheduler_connection.start(paused=True)
    try:
        configured, default = scheduler_connection.get_jobs()
    finally:
        scheduler_connection.shutdown()
    assert (configured.misfire_grace_time, configured.coalesce) == (120, False)
    assert (default.misfire_grace_time, default.coalesce) == (1, True)


def _create_schedule(scheduler_connection: mock.Mock) -> str:
    _add_scheduled_task(create_payload(), scheduler_connection)
    return scheduler_connection.add_job.call_args.kwargs["id"]


def _update_schedule(scheduler_connection: mock.Mock) -> str:
    schedule_id = uuid4()
    _update_scheduled_task(APSchedulerJobUpdate(schedule_id=schedule_id, name="Renamed"), scheduler_connection)
    return str(schedule_id)


def _delete_schedule(scheduler_connection: mock.Mock) -> str:
    schedule_id = uuid4()
    with mock.patch("orchestrator.core.schedules.service._delete_linker_entry"):
        _delete_scheduled_task(APSchedulerJobDelete(workflow_id=uuid4(), schedule_id=schedule_id), scheduler_connection)
    return str(schedule_id)


@pytest.mark.parametrize(
    "change_schedule",
    [
        pytest.param(_create_schedule, id="create"),
        pytest.param(_update_schedule, id="update"),
        pytest.param(_delete_schedule, id="delete"),
    ],
)
def test_schedule_changes_queue_a_search_index_update(known_workflow, mock_submit_schedule_index, change_schedule):
    schedule_id = change_schedule(mock.Mock())

    mock_submit_schedule_index.assert_called_once_with(schedule_id)


@pytest.mark.parametrize(
    ("trigger", "trigger_kwargs", "job_remains"),
    [
        pytest.param("interval", {"seconds": 1}, True, id="recurring-job-has-its-next-run-time"),
        pytest.param("date", {}, False, id="job-without-further-runs-is-removed"),
    ],
)
def test_schedule_is_indexed_after_the_scheduler_stored_the_outcome_of_a_run(trigger, trigger_kwargs, job_remains):
    """index_submitted_schedule relies on the job store being up to date when APScheduler reports a submission."""
    scheduler_connection = BackgroundScheduler()
    scheduler_connection.add_listener(index_submitted_schedule, EVENT_JOB_SUBMITTED)
    stored_jobs: list[Any] = []
    indexed = threading.Event()

    def record_stored_job(schedule_id: str) -> None:
        stored_jobs.append(scheduler_connection.get_job(schedule_id))
        indexed.set()

    scheduled_at = datetime.now(timezone.utc)
    with mock.patch("orchestrator.core.schedules.scheduler.submit_schedule_index", side_effect=record_stored_job):
        scheduler_connection.add_job(
            lambda: None, trigger, id="schedule-1", next_run_time=scheduled_at, misfire_grace_time=60, **trigger_kwargs
        )
        scheduler_connection.start()
        try:
            assert indexed.wait(timeout=10), "the schedule was not indexed"
        finally:
            scheduler_connection.shutdown()

    (stored_job,) = stored_jobs[:1]
    assert (stored_job is not None) == job_remains
    assert not job_remains or stored_job.next_run_time > scheduled_at


def test_log_missed_job_logs_an_error_with_the_event_data():
    run_time = datetime(2026, 10, 5, 11, tzinfo=timezone.utc)

    with capture_logs() as logs:
        log_missed_job(JobExecutionEvent(EVENT_JOB_MISSED, "schedule-1", "default", run_time))

    assert logs == [
        {
            "event": "Scheduled task was skipped because it was not started within its misfire_grace_time",
            "log_level": "error",
            "schedule_id": "schedule-1",
            "scheduled_run_time": run_time,
        }
    ]


def test_broadcast_executed_schedule_broadcasts_the_schedule_id():
    schedule_id = "schedule-1"
    event = JobSubmissionEvent(EVENT_JOB_SUBMITTED, schedule_id, "default", [datetime.now(timezone.utc)])

    with mock.patch("orchestrator.core.schedules.scheduler.broadcast_relay") as relay:
        broadcast_executed_schedule(event)

    relay.submit.assert_called_once_with(broadcast_schedule_update_to_websocket, schedule_id)


def run_simultaneous_jobs(threads: int, **options) -> tuple[list[str], list[str], list[MutableMapping[str, Any]]]:
    """Schedule JOB_COUNT jobs on the same trigger time through _add_scheduled_task and wait until all are handled.

    Returns:
        The ids of the jobs that ran, the ids of the jobs that were missed, and the logs of log_missed_job.
    """
    scheduler_connection = BackgroundScheduler(
        executors={"default": ThreadPoolExecutor(threads)}, job_defaults=job_defaults
    )
    executed: list[str] = []
    missed: list[str] = []
    all_handled = threading.Event()

    def on_event(event: JobExecutionEvent) -> None:
        (executed if event.code == EVENT_JOB_EXECUTED else missed).append(event.job_id)
        if len(executed) + len(missed) == JOB_COUNT:
            all_handled.set()

    scheduler_connection.add_listener(on_event, EVENT_JOB_EXECUTED | EVENT_JOB_MISSED)
    scheduler_connection.add_listener(log_missed_job, EVENT_JOB_MISSED)

    run_date = datetime.now(timezone.utc) + timedelta(seconds=1)
    with (
        mock.patch(
            "orchestrator.core.schedules.service.run_start_workflow_scheduler_task",
            side_effect=lambda **_: time.sleep(JOB_DURATION),
        ),
        capture_logs() as logs,
    ):
        for _ in range(JOB_COUNT):
            payload = create_payload(**options).model_copy(
                update={"trigger": "date", "trigger_kwargs": {"run_date": run_date}}
            )
            _add_scheduled_task(payload, scheduler_connection)

        scheduler_connection.start()
        try:
            assert all_handled.wait(timeout=1 + JOB_COUNT * JOB_DURATION + 10), "not all jobs were handled"
        finally:
            scheduler_connection.shutdown()

    return executed, missed, [log for log in logs if log["log_level"] == "error"]


@pytest.mark.parametrize(
    "threads,options",
    [
        pytest.param(1, {"misfire_grace_time": 60}, id="single-thread-with-misfire-grace-time"),
        pytest.param(JOB_COUNT, {}, id="thread-per-job-with-default-grace-time"),
    ],
)
def test_all_jobs_on_the_same_trigger_time_are_executed(known_workflow, threads, options):
    executed, missed, error_logs = run_simultaneous_jobs(threads, **options)

    assert len(executed) == JOB_COUNT
    assert missed == []
    assert error_logs == []


def test_jobs_missed_with_default_grace_time_are_reported(known_workflow):
    executed, missed, error_logs = run_simultaneous_jobs(1)

    assert missed, "with a single thread and the 1s default grace time some jobs should be missed"
    assert len(executed) + len(missed) == JOB_COUNT
    assert sorted(log["schedule_id"] for log in error_logs) == sorted(missed)


def _job(kwargs=None):
    return SimpleNamespace(id="job-1", name="Job", trigger="interval(hours=1)", kwargs=kwargs)


@pytest.mark.parametrize(
    "job,expected",
    [
        pytest.param(_job(None), (None, []), id="no-kwargs"),
        pytest.param(_job({}), (None, []), id="no-user-inputs"),
        pytest.param(_job({"workflow_name": "wf"}), (None, []), id="only-workflow-name"),
        pytest.param(_job({"user_inputs": {}}), (None, []), id="user-inputs-not-a-list"),
        pytest.param(_job({"user_inputs": []}), (None, []), id="empty-user-inputs"),
        pytest.param(_job({"user_inputs": [{"a": 1}]}), (None, [{"a": 1}]), id="input-without-subscription"),
        pytest.param(
            _job({"user_inputs": [{"subscription_id": "abc", "a": 1}, {"b": 2}]}),
            ("abc", [{"subscription_id": "abc", "a": 1}, {"b": 2}]),
            id="with-subscription",
        ),
        pytest.param(
            _job({"user_inputs": [{"subscription_id": ""}]}), (None, [{"subscription_id": ""}]), id="empty-subscription"
        ),
        pytest.param(
            _job({"user_inputs": [{"subscription_id": 5}]}), (None, [{"subscription_id": 5}]), id="non-str-subscription"
        ),
    ],
)
def test_scheduled_task_inputs(job, expected):
    assert scheduled_task_inputs(job) == expected


def test_scheduled_task_inputs_on_object_without_kwargs_attribute():
    assert scheduled_task_inputs(SimpleNamespace(id="job-1")) == (None, [])


def test_scheduled_tasks_from_jobs_populates_inputs():
    mock_linker = mock.patch(
        "orchestrator.core.schedules.scheduler.get_linker_entries_by_schedule_ids",
        return_value=[SimpleNamespace(schedule_id="job-1", workflow_id=uuid4())],
    )
    job = SimpleNamespace(
        id="job-1",
        name="Job",
        trigger="interval(hours=1)",
        next_run_time=None,
        kwargs={"workflow_name": "wf", "user_inputs": [{"subscription_id": "abc"}]},
    )

    with mock_linker:
        (task,) = scheduled_tasks_from_jobs([job])

    assert task.subscription_id == "abc"
    assert task.form_inputs == [{"subscription_id": "abc"}]


@mock.patch("orchestrator.core.schedules.scheduler.get_subscription")
def test_get_subscription_description_of_an_unknown_subscription_is_none_and_logged(mock_get_subscription):
    mock_get_subscription.side_effect = ValueError("Subscription with sub-1 does not exist in the database")

    with capture_logs() as logs:
        assert get_subscription_description("sub-1") is None

    (warning,) = [log for log in logs if log["log_level"] == "warning"]
    assert warning["subscription_id"] == "sub-1"


@mock.patch("orchestrator.core.schedules.scheduler.get_subscription")
def test_get_subscription_description_does_not_hide_database_failures(mock_get_subscription):
    mock_get_subscription.side_effect = DBInternalError("Database error while looking up subscription")

    with pytest.raises(DBInternalError):
        get_subscription_description("sub-1")


@mock.patch("orchestrator.core.schedules.scheduler.get_all_scheduler_tasks")
@mock.patch("orchestrator.core.schedules.scheduler.get_linker_entries_by_schedule_ids")
def test_get_scheduler_tasks_only_builds_the_tasks_of_the_page(mock_linker, mock_all):
    """Describing a task costs a query, so tasks are built after paging: the page plus the one deciding hasNextPage."""
    mock_all.return_value = [_job_with_inputs(f"job-{index}", f"sub-{index}") for index in range(5)]
    mock_linker.return_value = [SimpleNamespace(schedule_id=f"job-{index}", workflow_id=uuid4()) for index in range(5)]
    get_subscription = mock.Mock(side_effect=lambda subscription_id: SimpleNamespace(description=subscription_id))

    with mock.patch("orchestrator.core.schedules.scheduler.get_subscription", get_subscription):
        tasks, total = get_scheduler_tasks(first=2, after=1)

    assert total == 5
    assert [(task.id, task.subscription_description) for task in tasks] == [
        ("job-1", "sub-1"),
        ("job-2", "sub-2"),
        ("job-3", "sub-3"),
    ]
    assert [call.args for call in get_subscription.call_args_list] == [("sub-1",), ("sub-2",), ("sub-3",)]


@mock.patch("orchestrator.core.schedules.scheduler.get_linker_entries_by_schedule_ids")
def test_scheduled_tasks_from_jobs_keeps_decorator_jobs_when_included(mock_linker):
    mock_linker.return_value = [SimpleNamespace(schedule_id="job-1", workflow_id="wf-id")]
    jobs = [_job_with_inputs("job-1"), _job_with_inputs("decorator")]

    tasks = scheduled_tasks_from_jobs(jobs, include_decorator_scheduled_tasks=True)

    assert [(task.id, task.workflow_id) for task in tasks] == [("job-1", "wf-id"), ("decorator", None)]


def _job_with_inputs(job_id, subscription_id=None):
    user_inputs = [{"subscription_id": subscription_id}] if subscription_id else []
    return SimpleNamespace(
        id=job_id,
        name=job_id.title(),
        trigger="interval(hours=1)",
        next_run_time=None,
        kwargs={"workflow_name": "wf", "user_inputs": user_inputs},
    )


@mock.patch("orchestrator.core.schedules.scheduler.get_linker_entries_by_schedule_ids")
@mock.patch("orchestrator.core.schedules.scheduler.get_all_scheduler_tasks")
def test_get_scheduler_tasks_returns_api_managed_tasks_with_their_inputs(mock_all, mock_linker):
    """Decorator-only jobs are left out of both the page and the total, and the page keeps its linker workflow_id."""
    workflow_ids = {job_id: uuid4() for job_id in ("job-1", "job-2", "job-3")}
    mock_all.return_value = [
        _job_with_inputs("job-1", "sub-1"),
        _job_with_inputs("decorator-only"),
        _job_with_inputs("job-2"),
        _job_with_inputs("job-3", "sub-3"),
    ]
    mock_linker.return_value = [
        SimpleNamespace(schedule_id=job_id, workflow_id=workflow_id) for job_id, workflow_id in workflow_ids.items()
    ]

    tasks, total = get_scheduler_tasks(first=2)

    assert total == 3
    assert [task.id for task in tasks] == ["job-1", "job-2", "job-3"]
    assert [task.workflow_id for task in tasks] == [str(workflow_ids[job_id]) for job_id in ("job-1", "job-2", "job-3")]
    assert [task.subscription_id for task in tasks] == ["sub-1", None, "sub-3"]


@mock.patch("orchestrator.core.schedules.scheduler.get_linker_entries_by_schedule_ids")
@mock.patch("orchestrator.core.schedules.scheduler.get_all_scheduler_tasks")
def test_get_scheduler_tasks_reads_the_linker_table_once(mock_all, mock_linker):
    """The page is built from the linker rows already read, so a page fetch costs one query."""
    mock_all.return_value = [_job_with_inputs("job-1"), _job_with_inputs("job-2")]
    mock_linker.return_value = [SimpleNamespace(schedule_id="job-1", workflow_id=uuid4())]

    get_scheduler_tasks()

    mock_linker.assert_called_once()


@mock.patch("orchestrator.core.schedules.scheduler.get_linker_entries_by_schedule_ids")
@mock.patch("orchestrator.core.schedules.scheduler.get_all_scheduler_tasks")
def test_get_scheduler_tasks_paginates_the_api_managed_tasks(mock_all, mock_linker):
    mock_all.return_value = [_job_with_inputs(f"job-{index}") for index in range(5)]
    mock_linker.return_value = [SimpleNamespace(schedule_id=f"job-{index}", workflow_id=uuid4()) for index in range(5)]

    task_ids, total = get_scheduler_tasks(first=2, after=2)

    assert total == 5
    assert [task.id for task in task_ids] == ["job-2", "job-3", "job-4"]
