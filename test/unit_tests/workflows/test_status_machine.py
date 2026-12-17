"""Characterization of the process status machine against the pre-existing, implicit transition logic."""

from pathlib import Path

import pytest

from orchestrator.core.api.api_v1.endpoints.processes import BULK_RESUME_STATUSES, _abort_error
from orchestrator.core.services.processes import RESUMABLE_STATUSES, can_be_resumed
from orchestrator.core.workflow import Process, ProcessStatus, StepStatus
from orchestrator.core.workflows.status_machine import (
    ProcessStatusMachine,
    TransitionNotAllowed,
    allowed_events,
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


LEGACY_BULK_RESUMABLE = {
    ProcessStatus.FAILED,
    ProcessStatus.WAITING,
    ProcessStatus.API_UNAVAILABLE,
    ProcessStatus.INCONSISTENT_DATA,
}


def test_bulk_resume_statuses_constant_is_unchanged():
    assert set(BULK_RESUME_STATUSES) == LEGACY_BULK_RESUMABLE


@pytest.mark.parametrize("current", ALL_STATUSES)
def test_bulk_resume_matches_legacy_list(current):
    assert ("bulk_resume" in allowed_events(current)) == (current in LEGACY_BULK_RESUMABLE)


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
    ],
)
def test_action_transitions(current, event, expected):
    assert next_status(current, event) == expected


@pytest.mark.parametrize("current", ALL_STATUSES)
@pytest.mark.parametrize(
    ("error_class", "expected"),
    [
        ("InconsistentDataError", ProcessStatus.INCONSISTENT_DATA),
        ("MaxRetryError", ProcessStatus.API_UNAVAILABLE),
        ("ApiException", ProcessStatus.API_UNAVAILABLE),
        ("ValueError", ProcessStatus.FAILED),
        ("", ProcessStatus.FAILED),
        (None, ProcessStatus.FAILED),
    ],
)
def test_failed_step_is_refined_by_error_class(current, error_class, expected):
    assert next_status(current, step_event(StepStatus.FAILED), error_class=error_class) == expected


def test_failed_step_without_error_class_is_failed():
    assert next_status(ProcessStatus.RUNNING, step_event(StepStatus.FAILED)) == ProcessStatus.FAILED


# Pinned copy of the status to authorization action mapping that `resume_denial` used to hard-code.
LEGACY_RESUME_ACTIONS = {
    ProcessStatus.SUSPENDED: {"resume_workflow"},
    ProcessStatus.RESUMED: {"resume_workflow", "retry_workflow"},
    ProcessStatus.FAILED: {"retry_workflow"},
    ProcessStatus.WAITING: {"retry_workflow"},
    ProcessStatus.API_UNAVAILABLE: {"retry_workflow"},
    ProcessStatus.INCONSISTENT_DATA: {"retry_workflow"},
}


@pytest.mark.parametrize("current", ALL_STATUSES)
def test_resume_and_retry_actions_match_legacy_mapping(current):
    actions = allowed_events(current) & {"resume_workflow", "retry_workflow"}
    assert actions == LEGACY_RESUME_ACTIONS.get(current, set())


@pytest.mark.parametrize("current", [ProcessStatus.API_UNAVAILABLE, ProcessStatus.INCONSISTENT_DATA])
def test_failure_subtypes_behave_like_failed(current):
    assert allowed_events(current) == allowed_events(ProcessStatus.FAILED)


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
    assert {s.value for s in ProcessStatusMachine.states_map.values() if not s.is_compound} == set(ProcessStatus)


def test_docs_mention_every_event():
    docs = (Path(__file__).parents[3] / "docs/reference-docs/workflows/process-status-machine.md").read_text()
    events = {
        event.id for state in ProcessStatusMachine.states_map.values() for event in state.transitions.unique_events
    }
    assert events
    assert all(f"`{event}`" in docs for event in events)
