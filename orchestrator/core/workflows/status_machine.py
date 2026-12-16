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

States are the persisted `ProcessStatus` values. Events are either step results (`step_<StepStatus value>`), or user
and engine actions. The machine is a pure lookup table: it is instantiated from a stored `last_status` and never
holds state of its own, so the database column stays the single source of truth.

The table mirrors the behaviour that was previously implicit in `Process.overall_status` and the resume/abort guards.
Step results are accepted from every status, exactly like `overall_status` which ignores the previous status.
"""

from statemachine import State, StateMachine
from statemachine.exceptions import TransitionNotAllowed

from orchestrator.core.workflow import ProcessStatus, StepStatus

__all__ = [
    "ProcessStatusMachine",
    "TransitionNotAllowed",
    "allowed_events",
    "can_transition",
    "next_status",
    "step_event",
]


class ProcessStatusMachine(StateMachine):
    """All allowed transitions between process statuses."""

    created = State(value=ProcessStatus.CREATED, initial=True)
    running = State(value=ProcessStatus.RUNNING)
    suspended = State(value=ProcessStatus.SUSPENDED)
    waiting = State(value=ProcessStatus.WAITING)
    awaiting_callback = State(value=ProcessStatus.AWAITING_CALLBACK)
    aborted = State(value=ProcessStatus.ABORTED)
    failed = State(value=ProcessStatus.FAILED)
    api_unavailable = State(value=ProcessStatus.API_UNAVAILABLE)
    inconsistent_data = State(value=ProcessStatus.INCONSISTENT_DATA)
    completed = State(value=ProcessStatus.COMPLETED)
    resumed = State(value=ProcessStatus.RESUMED)

    _any = (created, running, suspended, waiting, awaiting_callback, aborted, failed, api_unavailable, inconsistent_data, completed, resumed)  # fmt: skip
    _resumable = (suspended, waiting, awaiting_callback, failed, api_unavailable, inconsistent_data, resumed)
    _cancellable = (created, running, suspended, waiting, awaiting_callback, failed, api_unavailable, inconsistent_data, resumed)  # fmt: skip

    # Step results: the next status does not depend on the current one, like `Process.overall_status`.
    step_success = running.from_(*_any)
    step_skipped = running.from_(*_any)
    step_suspend = suspended.from_(*_any)
    step_waiting = waiting.from_(*_any)
    step_awaiting_callback = awaiting_callback.from_(*_any)
    step_abort = aborted.from_(*_any)
    step_failed = failed.from_(*_any)
    step_complete = completed.from_(*_any)

    # Refinements of a failed task, see `_default_process_func`.
    step_failed_api_unavailable = api_unavailable.from_(*_any)
    step_failed_inconsistent_data = inconsistent_data.from_(*_any)

    # User and engine actions.
    resume = resumed.from_(*_resumable)  # see `can_be_resumed`
    restart = resumed.from_(running)  # engine unlock, see `marshall_processes`
    cancel = aborted.from_(*_cancellable)  # see `_abort_error`


def step_event(status: StepStatus) -> str:
    """Return the event id for a step result."""
    return f"step_{status.value}"


def next_status(current: ProcessStatus, event: str) -> ProcessStatus:
    """Return the status reached by firing `event` on `current`.

    Raises:
        TransitionNotAllowed: When `event` is not allowed in `current`.
    """
    machine = ProcessStatusMachine(start_value=current)
    machine.send(event)
    return ProcessStatus(machine.current_state_value)


def allowed_events(current: ProcessStatus) -> frozenset[str]:
    """Return the ids of all events that are allowed in `current`."""
    return frozenset(e.id for e in ProcessStatusMachine(start_value=current).allowed_events)


def can_transition(current: ProcessStatus, event: str) -> bool:
    """Return whether `event` is allowed in `current`."""
    return event in allowed_events(current)
