"""Characterization of the process status machine against the pre-existing, implicit transition logic."""

import pytest

from orchestrator.core.api.api_v1.endpoints.processes import _abort_error
from orchestrator.core.services.processes import RESUMABLE_STATUSES, can_be_resumed
from orchestrator.core.workflow import Process, ProcessStatus, StepStatus
from orchestrator.core.workflows.status_machine import (
    ProcessStatusMachine,
    TransitionNotAllowed,
    next_status,
    step_event,
)

ALL_STATUSES = list(ProcessStatus)


class _FakeProcess:
    def __init__(self, last_status: ProcessStatus):
        self.last_status = last_status


@pytest.mark.parametrize("current", ALL_STATUSES)
@pytest.mark.parametrize("step_status", list(StepStatus))
def test_step_result_matches_overall_status(current, step_status):
    expected = Process.from_status(step_status, {}).overall_status
    assert next_status(current, step_event(step_status)) == expected


# Pinned copies of the lists that were hard-coded before the machine existed.
LEGACY_RESUMABLE = {
    ProcessStatus.SUSPENDED,
    ProcessStatus.WAITING,
    ProcessStatus.AWAITING_CALLBACK,
    ProcessStatus.FAILED,
    ProcessStatus.API_UNAVAILABLE,
    ProcessStatus.INCONSISTENT_DATA,
    ProcessStatus.RESUMED,
}
LEGACY_NOT_ABORTABLE = {ProcessStatus.COMPLETED, ProcessStatus.ABORTED}


@pytest.mark.parametrize("current", ALL_STATUSES)
def test_resume_matches_legacy_list(current):
    assert can_be_resumed(current) == (current in LEGACY_RESUMABLE)


def test_resumable_statuses_constant_is_unchanged():
    assert set(RESUMABLE_STATUSES) == LEGACY_RESUMABLE


@pytest.mark.parametrize("current", ALL_STATUSES)
def test_cancel_matches_legacy_abort_guard(current):
    error = _abort_error(_FakeProcess(current))
    assert (error is None) == (current not in LEGACY_NOT_ABORTABLE)
    assert error is None or error == f"Aborting a {current.lower()} process is not possible"


@pytest.mark.parametrize(
    ("current", "event", "expected"),
    [
        (ProcessStatus.RUNNING, "restart", ProcessStatus.RESUMED),
        (ProcessStatus.FAILED, "resume", ProcessStatus.RESUMED),
        (ProcessStatus.SUSPENDED, "cancel", ProcessStatus.ABORTED),
        (ProcessStatus.CREATED, "step_failed_api_unavailable", ProcessStatus.API_UNAVAILABLE),
        (ProcessStatus.RUNNING, "step_failed_inconsistent_data", ProcessStatus.INCONSISTENT_DATA),
    ],
)
def test_action_transitions(current, event, expected):
    assert next_status(current, event) == expected


@pytest.mark.parametrize(
    ("current", "event"),
    [
        (ProcessStatus.COMPLETED, "cancel"),
        (ProcessStatus.ABORTED, "cancel"),
        (ProcessStatus.COMPLETED, "resume"),
        (ProcessStatus.CREATED, "restart"),
        (ProcessStatus.RUNNING, "resume"),
    ],
)
def test_disallowed_transitions_raise(current, event):
    with pytest.raises(TransitionNotAllowed):
        next_status(current, event)


def test_unknown_event_raises():
    with pytest.raises(TransitionNotAllowed):
        next_status(ProcessStatus.RUNNING, "nonsense")


def test_every_process_status_is_a_state():
    assert {s.value for s in ProcessStatusMachine.states} == set(ProcessStatus)
