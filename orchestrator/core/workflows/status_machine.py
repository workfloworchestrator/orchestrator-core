# Copyright 2019-2026 SURF.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Transition table of the process lifecycle, expressed as a python-statemachine `StateMachine`.

States are the persisted `ProcessStatus` values; the failure statuses are grouped in the compound state `failure`. Events are either step results (`step_<StepStatus value>`), or user
and engine actions. The machine is a pure lookup table: it is instantiated from a stored `last_status` and never
holds state of its own, so the database column stays the single source of truth.

A failed task is refined into `API_UNAVAILABLE` or `INCONSISTENT_DATA` by guards on the `error_class` of the step.
The table mirrors the behaviour that was previously implicit in `Process.overall_status` and the resume/abort guards.
Step results are accepted from every status, exactly like `overall_status` which ignores the previous status.
"""

from typing import Any

from more_itertools import one
from requests.adapters import MaxRetryError
from statemachine import State, StateMachine
from statemachine.exceptions import TransitionNotAllowed

from orchestrator.core.utils.errors import ApiException, InconsistentDataError
from orchestrator.core.workflow import ProcessStatus, StepStatus

__all__ = [
    "ProcessStatusMachine",
    "TransitionNotAllowed",
    "allowed_events",
    "can_transition",
    "next_status",
    "step_event",
]

_API_UNAVAILABLE_ERRORS = frozenset({MaxRetryError.__name__, ApiException.__name__})


class ProcessStatusMachine(StateMachine):
    """All allowed transitions between process statuses."""

    created = State(value=ProcessStatus.CREATED, initial=True)
    running = State(value=ProcessStatus.RUNNING)
    suspended = State(value=ProcessStatus.SUSPENDED)
    waiting = State(value=ProcessStatus.WAITING)
    awaiting_callback = State(value=ProcessStatus.AWAITING_CALLBACK)
    awaiting_branches = State(value=ProcessStatus.AWAITING_BRANCHES)
    aborted = State(value=ProcessStatus.ABORTED)
    completed = State(value=ProcessStatus.COMPLETED)
    resumed = State(value=ProcessStatus.RESUMED)

    class failure(State.Compound):  # noqa: N801
        """Every kind of failure; API_UNAVAILABLE and INCONSISTENT_DATA are subtypes of FAILED."""

        failed = State(value=ProcessStatus.FAILED, initial=True)
        api_unavailable = State(value=ProcessStatus.API_UNAVAILABLE)
        inconsistent_data = State(value=ProcessStatus.INCONSISTENT_DATA)

    _any = (
        created,
        running,
        suspended,
        waiting,
        awaiting_callback,
        awaiting_branches,
        aborted,
        failure,
        completed,
        resumed,
    )
    _cancellable = (created, running, suspended, waiting, awaiting_callback, awaiting_branches, failure, resumed)

    # Step results: the next status does not depend on the current one, like `Process.overall_status`.
    step_success = running.from_(*_any)
    step_skipped = running.from_(*_any)
    step_suspend = suspended.from_(*_any)
    step_waiting = waiting.from_(*_any)
    step_awaiting_callback = awaiting_callback.from_(*_any)
    # A parallel step saved while its branches still run. Not resumable: it continues when they finish.
    await_branches = awaiting_branches.from_(*_any)
    step_abort = aborted.from_(*_any)
    step_complete = completed.from_(*_any)
    # A failed step is refined by the class of its error, see `_default_process_func`.
    step_failed = (
        failure.inconsistent_data.from_(*_any, cond="is_inconsistent_data")
        | failure.api_unavailable.from_(*_any, cond="is_api_unavailable")
        | failure.failed.from_(*_any)
    )

    # User and engine actions.
    resume_workflow = resumed.from_(suspended, resumed)  # needs the resume authorization callback
    retry_workflow = resumed.from_(waiting, failure, resumed)  # needs the retry authorization callback
    resume = resumed.from_(suspended, waiting, awaiting_callback, failure, resumed)  # see `can_be_resumed`
    bulk_resume = resumed.from_(waiting, failure)  # retry_workflow, but not for a process that is already resumed
    restart = resumed.from_(running)  # engine unlock, see `marshall_processes`
    cancel = aborted.from_(*_cancellable)  # see `_abort_error`

    def is_inconsistent_data(self, error_class: str | None = None) -> bool:
        """Guard: the failed step raised `InconsistentDataError`."""
        return error_class == InconsistentDataError.__name__

    def is_api_unavailable(self, error_class: str | None = None) -> bool:
        """Guard: the failed step could not reach an API."""
        return error_class in _API_UNAVAILABLE_ERRORS


def step_event(status: StepStatus) -> str:
    """Return the event id for a step result."""
    return f"step_{status.value}"


def next_status(current: ProcessStatus, event: str, **event_kwargs: Any) -> ProcessStatus:
    """Return the status reached by firing `event` on `current`.

    Args:
        current: The stored status.
        event: Event id, see `ProcessStatusMachine`.
        event_kwargs: Passed on to the guards of the event, e.g. `error_class` for `step_failed`.

    Raises:
        TransitionNotAllowed: When `event` is not allowed in `current`.
    """
    machine = ProcessStatusMachine(start_value=current)
    machine.send(event, **event_kwargs)
    return ProcessStatus(one(s.value for s in machine.configuration if not s.is_compound))


def allowed_events(current: ProcessStatus) -> frozenset[str]:
    """Return the ids of all events that are allowed in `current`."""
    return frozenset(e.id for e in ProcessStatusMachine(start_value=current).allowed_events)


def can_transition(current: ProcessStatus, event: str) -> bool:
    """Return whether `event` is allowed in `current`."""
    return event in allowed_events(current)
