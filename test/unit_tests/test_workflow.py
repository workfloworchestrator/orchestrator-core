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

import contextlib
import contextvars
import sys
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

import pytest

from orchestrator.core import begin, step
from orchestrator.core.beta.parallel import map_parallel, parallel
from orchestrator.core.config.assignee import Assignee
from orchestrator.core.services.processes import SYSTEM_USER
from orchestrator.core.targets import Target
from orchestrator.core.workflow import (
    ENGINE_PAUSED_KEY,
    Abort,
    Complete,
    Failed,
    Process,
    ProcessStat,
    Skipped,
    Step,
    StepImportance,
    StepList,
    Success,
    Suspend,
    Waiting,
    _can_run_next_step,
    _validate_unique_parallel_group_names,
    callback_step,
    conditional,
    done,
    focussteps,
    init,
    is_paused,
    make_step_function,
    make_workflow,
    retrystep,
    runwf,
    step_group,
    step_log_fn_var,
    workflow,
)
from pydantic_forms.core import FormPage
from pydantic_forms.types import FormGenerator, State
from test.helpers import EXIT_WRAPPERS, contains_key, wrap_the_exit_of


@step("Step A")
def _step_a() -> dict:
    return {"a": 1}


@step("Step B")
def _step_b() -> dict:
    return {"b": 2}


def test_steps_without_branching_have_no_branches() -> None:
    """A step that doesn't fan out has no branches and no sub steps."""
    assert _step_a.branching is None
    assert _step_a.sub_steps is None


# -- parallel group names are unique --


def test_duplicate_group_name_at_top_level_raises() -> None:
    """Two parallel blocks with the same name are rejected when the workflow is built."""
    with pytest.raises(ValueError, match=r"Duplicate parallel group name\(s\) \['Same group'\]"):

        @workflow()
        def duplicate_top_level_wf():
            return (
                init
                >> parallel("Same group", begin >> _step_a, begin >> _step_b)
                >> parallel("Same group", begin >> _step_a, begin >> _step_b)
                >> done
            )


def test_duplicate_group_name_nested_in_branch_raises() -> None:
    """A nested parallel block that reuses an outer group name is rejected by the group-name check.

    The check runs on the step list directly: ``make_workflow`` only sees nested parallel steps to reject them (see
    ``test_nested_parallel_step_is_rejected``).
    """
    steps = init >> parallel(
        "Outer",
        begin >> _step_a >> parallel("Outer", begin >> _step_a, begin >> _step_b),
        begin >> _step_b,
    )

    with pytest.raises(ValueError, match=r"Duplicate parallel group name\(s\) \['Outer'\]"):
        _validate_unique_parallel_group_names(steps)


def test_duplicate_group_name_across_parallel_and_map_parallel_raises() -> None:
    """parallel() and map_parallel() share the group-name namespace of a workflow."""
    with pytest.raises(ValueError, match=r"Duplicate parallel group name\(s\) \['Shared name'\]"):

        @workflow()
        def duplicate_map_parallel_wf():
            return (
                init
                >> parallel("Shared name", begin >> _step_a, begin >> _step_b)
                >> map_parallel("Shared name", "items", begin >> _step_a)
                >> done
            )


def test_duplicate_group_name_inside_map_parallel_template_raises() -> None:
    """A duplicate inside a map_parallel template is found by walking the template, like the nested one above."""
    steps = init >> map_parallel("Repeated", "items", begin >> parallel("Repeated", begin >> _step_a, begin >> _step_b))

    with pytest.raises(ValueError, match=r"Duplicate parallel group name\(s\) \['Repeated'\]"):
        _validate_unique_parallel_group_names(steps)


def test_duplicate_group_name_reported_once_per_name() -> None:
    """A name used three times is reported once, not once per extra occurrence."""
    with pytest.raises(ValueError, match=r"Duplicate parallel group name\(s\) \['Trio'\]"):

        @workflow()
        def triple_duplicate_wf():
            return (
                init
                >> parallel("Trio", begin >> _step_a, begin >> _step_b)
                >> parallel("Trio", begin >> _step_a, begin >> _step_b)
                >> parallel("Trio", begin >> _step_a, begin >> _step_b)
                >> done
            )


# -- nested parallel steps are rejected --


def _inner_parallel() -> Step:
    return parallel("Inner", begin >> _step_a, begin >> _step_b)


@pytest.mark.parametrize(
    ("build", "outer"),
    [
        pytest.param(lambda: parallel("Outer", begin >> _inner_parallel(), _step_a), "'Outer'", id="in a branch"),
        pytest.param(lambda: map_parallel("Outer", "items", _inner_parallel()), "'Outer'", id="in a template"),
        pytest.param(lambda: step_group("G", begin >> _inner_parallel()), "'G'", id="in a step group"),
        pytest.param(
            lambda: callback_step("CB", action_step=_inner_parallel(), validate_step=_step_b),
            "'CB'",
            id="as the action of a callback step",
        ),
        pytest.param(
            lambda: parallel("Outer", begin >> step_group("G", begin >> _inner_parallel()), _step_a),
            "'Outer'",
            id="in a step group in a branch",
        ),
        pytest.param(
            lambda: parallel("Outer", begin >> conditional(lambda _state: True)(_inner_parallel()), _step_a),
            "'Outer'",
            id="wrapped by a conditional in a branch",
        ),
        pytest.param(lambda: focussteps("sub")(_inner_parallel()), "a lens", id="in a lens"),
        pytest.param(
            lambda: focussteps("sub")(map_parallel("Inner", "items", begin >> _step_a)),
            "a lens",
            id="map_parallel in a lens",
        ),
    ],
)
def test_nested_parallel_step_is_rejected(build, outer) -> None:
    """A parallel step inside a branch or a step group is rejected when the workflow is built; a lens rejects one.

    A lens rejects it as soon as it wraps the step; the other constructs are rejected by ``make_workflow``. The
    outermost enclosing step is named: the inner step is found by walking from it.
    """
    with pytest.raises(ValueError, match=f"Parallel step 'Inner' is nested in {outer}; nested parallel steps"):
        make_workflow(lambda: None, "wf", None, Target.SYSTEM, init >> build() >> done)


def test_parallel_step_wrapped_by_conditional_is_allowed() -> None:
    """``conditional`` wraps a parallel step directly, which leaves it a step of the main path."""
    gated = conditional(lambda _state: True)(_inner_parallel())

    wf = make_workflow(lambda: None, "wf", None, Target.SYSTEM, init >> gated >> done)

    assert [s.name for s in wf.steps] == ["Start", "Inner", "Done"]
    assert wf.steps[1].branching is not None


# -- typed step metadata --


class _Form(FormPage):
    answer: int


def _form_generator(state: State) -> FormGenerator:
    """A form generator that yields ``_Form``, the shape ``make_step_function`` expects for ``form``."""
    user_input = yield _Form
    return user_input.model_dump()


async def _retry_allow(_context) -> bool:
    return True


async def _resume_allow(_context) -> bool:
    return True


def _step_attributes(step_fn: Step) -> tuple:
    """Everything a rewrap has to copy, in a form that compares by identity for the callables."""
    return (
        step_fn.name,
        step_fn.form,
        step_fn.assignee,
        step_fn.resume_auth_callback,
        step_fn.retry_auth_callback,
        step_fn.importance,
        step_fn.branching,
        step_fn.sub_steps,
        step_fn.is_callback_step,
        step_fn.is_retry_step,
    )


def _conditional(step_fn: Step) -> Step:
    return conditional(lambda _state: True)(step_fn)[0]


def _focus(step_fn: Step) -> Step:
    return focussteps("sub")(step_fn)[0]


def _plain_step() -> Step:
    return make_step_function(
        lambda state: Success(state),
        "Plain",
        _form_generator,
        Assignee.NOC,
        resume_auth_callback=_resume_allow,
        retry_auth_callback=_retry_allow,
        importance=StepImportance.HIGH,
    )


def _retry_step() -> Step:
    return retrystep("Retryable", retry_auth_callback=_retry_allow)(lambda: {"retried": True})


_STEP_FACTORIES = {
    "plain-step": _plain_step,
    "retry-step": _retry_step,
    "parallel-step": lambda: parallel("Wrapped group", begin >> _step_a, begin >> _step_b),
    "map-parallel-step": lambda: map_parallel("Wrapped map", "items", begin >> _step_a),
    "step-group": lambda: step_group("Wrapped group", begin >> _step_a),
}

# A lens rejects a parallel step (see test_nested_parallel_step_is_rejected), so it only wraps the other steps.
_REWRAPPED_STEPS = [
    pytest.param(_conditional, factory, id=f"conditional-{factory_id}")
    for factory_id, factory in _STEP_FACTORIES.items()
] + [
    pytest.param(_focus, factory, id=f"focussteps-{factory_id}")
    for factory_id, factory in _STEP_FACTORIES.items()
    if factory_id not in ("parallel-step", "map-parallel-step")
]


@pytest.mark.parametrize(("rewrap", "step_fn_factory"), _REWRAPPED_STEPS)
def test_wrapping_a_step_copies_every_step_attribute(rewrap, step_fn_factory) -> None:
    """Conditional and steplens (and so focussteps) keep all Step attributes, including both auth callbacks."""
    step_fn = step_fn_factory()

    wrapped = rewrap(step_fn)

    assert _step_attributes(wrapped) == _step_attributes(step_fn)


def test_step_group_and_callback_step_expose_their_sub_steps() -> None:
    """step_group stores its steps on the Step, so the tree walk reaches them; callback_step is one too."""
    # given
    inner = begin >> _step_a

    # when
    group = step_group("Group", inner)
    cb = callback_step("Callback", action_step=_step_a, validate_step=_step_b)

    # then
    # The group's own Enter step and the given steps, followed by its Exit step.
    assert group.sub_steps is not None
    assert [s.name for s in group.sub_steps] == ["Group - Enter", "Step A", "Group - Exit"]
    assert group.branching is None
    assert not group.is_callback_step

    assert cb.is_callback_step
    assert cb.sub_steps is not None
    assert [s.name for s in cb.sub_steps] == [
        "Callback - Enter",
        "Callback - Create endpoint",
        "Step A",
        "Callback - Await callback",
        "Step B",
        "Callback - Cleanup callback step",
        "Callback - Exit",
    ]


def test_focussteps_keeps_the_retry_auth_callback() -> None:
    """Focussteps zooms its input state, but the step it represents keeps its authorization callbacks."""
    step_fn = make_step_function(
        lambda state: Success(state),
        "Authorized",
        retry_auth_callback=_retry_allow,
        resume_auth_callback=_resume_allow,
    )

    wrapped = focussteps("sub")(step_fn)[0]

    assert wrapped.retry_auth_callback is _retry_allow
    assert wrapped.resume_auth_callback is _resume_allow


# -- the engine pause stops the step loop --

# `orchestrator.core.workflow` is shadowed by the re-exported `workflow` function, so patch the module itself.
workflow_module = sys.modules["orchestrator.core.workflow"]


def _recording_step(name: str, executed: list[str]) -> Step:
    """A step that records its name in ``executed`` when it runs."""

    def run(state: State) -> Process:
        executed.append(name)
        return Success(state)

    return make_step_function(run, name)


@contextlib.contextmanager
def _sub_steps_logging_to(dblogstep) -> Iterator[None]:
    """Let the sub-steps of a step group log through ``dblogstep`` for the duration of the block."""
    token = step_log_fn_var.set(dblogstep)
    try:
        yield
    finally:
        step_log_fn_var.reset(token)


def _logging_into(logged: list[tuple[str, State]]) -> Callable[[Step, Process], Process]:
    """Return a step log function that records the name of each step and its state in ``logged``."""

    def dblogstep(step: Step, process: Process) -> Process:
        logged.append((step.name, process.unwrap()))
        return process

    return dblogstep


def _lock_checks(monkeypatch, answers: list[bool]) -> Iterator[bool]:
    """Answer the engine's lock checks with ``answers``, in order; a check too many stops the workflow."""
    remaining = iter(answers)
    monkeypatch.setattr(
        workflow_module, "get_engine_settings_table", lambda: SimpleNamespace(global_lock=next(remaining))
    )
    monkeypatch.setattr(workflow_module, "transactional", lambda *_a, **_k: contextlib.nullcontext())
    return remaining


def test_is_paused_is_false_without_the_pause_marker() -> None:
    """Only the engine's own marker makes a process paused; a look-alike key does not."""
    assert not is_paused(Success({"engine_paused": True}))
    assert not is_paused(Skipped({}))
    assert not is_paused(Failed({"error": "x"}))
    assert not is_paused(Failed(ValueError("x")))  # a Failed process can hold the exception itself, not a dict
    assert is_paused(Success({"__engine_paused": True}))


@pytest.mark.parametrize(
    ("process", "expected"),
    [
        pytest.param(Success({}), True, id="success"),
        pytest.param(Skipped({}), True, id="skipped"),
        pytest.param(Success({"__engine_paused": True}), False, id="paused"),
        pytest.param(Complete({}), False, id="complete"),
        pytest.param(Failed({"error": "x"}), False, id="failed"),
        pytest.param(Waiting({"error": "x"}), False, id="waiting"),
        pytest.param(Suspend({}), False, id="suspend"),
        pytest.param(Abort({}), False, id="abort"),
    ],
)
def test_can_run_next_step_only_after_a_success_or_a_skip_that_is_not_paused(process: Process, expected: bool) -> None:
    assert _can_run_next_step(process) is expected


@pytest.mark.parametrize(
    ("lock_checks", "expected_executed", "expected_state"),
    [
        # locked for s1, released before s2 would be checked
        pytest.param([True, False, False, False], [], {"seed": 1, "__engine_paused": True}, id="at-the-first-step"),
        # locked for s3, released before s4 would be checked
        pytest.param(
            [False, False, True, False],
            ["s1", "s2"],
            {"seed": 1, "__last_step_started_at": mock.ANY, "__engine_paused": True},
            id="where-the-engine-is-paused-midway",
        ),
    ],
)
def test_exec_steps_stops_at_the_first_paused_step(monkeypatch, lock_checks, expected_executed, expected_state):
    """The steps before the pause run; the process of the paused step is returned unchanged, apart from the marker."""
    executed = []
    steps = StepList([_recording_step(name, executed) for name in ("s1", "s2", "s3", "s4")])
    answers = _lock_checks(monkeypatch, lock_checks)
    logged: list[tuple[str, State]] = []

    result = workflow_module._exec_steps(steps, Success({"seed": 1}), _logging_into(logged))

    executed_state = {"seed": 1, "__last_step_started_at": mock.ANY}
    assert executed == expected_executed
    assert logged == [(name, executed_state) for name in expected_executed]  # the paused step is not logged
    assert is_paused(result)
    assert result.unwrap() == expected_state
    assert next(answers) is False  # one lock check per step up to the paused one, none after it


def test_exec_steps_keeps_the_pause_of_a_focused_step_group_out_of_the_nested_state(monkeypatch):
    """A lens zooms in on a key, so the marker of a paused group must not end up nested under that key."""
    executed = []
    group = focussteps("sub")(step_group("Group", StepList([_recording_step(name, executed) for name in ("g1", "g2")])))
    steps = StepList([group[0], _recording_step("after", executed)])
    _lock_checks(monkeypatch, [False, False, False, True, False])  # locked for g2, released before "after"
    logged: list[tuple[str, State]] = []
    dblogstep = _logging_into(logged)

    with _sub_steps_logging_to(dblogstep):
        result = workflow_module._exec_steps(steps, Success({"seed": 1, "sub": {"in": True}}), dblogstep)

    assert executed == ["g1"], "the step after the group ran although the group was paused"
    assert [name for name, _ in logged] == ["Group - Enter", "g1"]
    assert all(not contains_key(state, ENGINE_PAUSED_KEY) for _, state in logged), logged
    # The marker is on top, where `_exec_steps` looks for it, and nowhere under the lens' key.
    assert result.unwrap()["__engine_paused"] is True
    assert is_paused(result)
    assert not contains_key(result.unwrap()["sub"], ENGINE_PAUSED_KEY)
    assert result.unwrap()["seed"] == 1  # the lens kept the state outside its key
    assert result.unwrap()["sub"]["in"] is True


def test_runwf_returns_a_paused_focused_group_without_any_pause_marker(monkeypatch):
    """`runwf` strips the marker of a paused focused group, also from the state nested under the lens' key."""
    executed = []
    group = focussteps("sub")(step_group("Group", StepList([_recording_step(name, executed) for name in ("g1", "g2")])))
    wf = workflow()(lambda: init >> group[0] >> _recording_step("after", executed))
    remaining = _lock_checks(monkeypatch, [False, False, False, False, True, False])  # locked for g2, then released
    logged = []

    def logstep(_stat: ProcessStat, step: Step, process: Process) -> Process:
        logged.append((step.name, process.unwrap()))
        return process

    pstat = ProcessStat(
        process_id=uuid4(), workflow=wf, state=Success({"sub": {"in": True}}), log=wf.steps, current_user=SYSTEM_USER
    )

    # runwf sets the process stat and the logger of its context, so it runs in a copy of the context of the test
    result = contextvars.copy_context().run(runwf, pstat, logstep)

    assert executed == ["g1"], "the step after the group ran although the group was paused"
    assert list(remaining) == [False]  # the step after the group was never offered to the engine
    assert all(not contains_key(state, ENGINE_PAUSED_KEY) for _, state in logged), logged
    assert not is_paused(result)
    assert not contains_key(result.unwrap(), ENGINE_PAUSED_KEY)
    assert result.unwrap()["sub"]["in"] is True


@pytest.mark.parametrize(
    ("lock_checks", "expected_executed", "expected_logged"),
    [
        pytest.param([False, False, False, True], ["g1"], ["Group - Enter", "g1"], id="paused-at-the-second-sub-step"),
        pytest.param(
            [False, False, False, False, True],
            ["g1", "g2"],
            ["Group - Enter", "g1", "g2"],
            id="paused-at-the-last-sub-step",
        ),
    ],
)
def test_a_step_group_logs_its_sub_steps_up_to_the_pause_and_the_step_around_it_stops(
    monkeypatch, lock_checks, expected_executed, expected_logged
):
    """The sub-steps log one row, each replacing the row before. The step around the group logs nothing and stops."""
    executed = []
    group = step_group("Group", StepList([_recording_step(name, executed) for name in ("g1", "g2")]))
    steps = StepList([group, _recording_step("after", executed)])
    _lock_checks(monkeypatch, lock_checks)
    logged: list[tuple[str, State]] = []
    dblogstep = _logging_into(logged)

    with _sub_steps_logging_to(dblogstep):
        result = workflow_module._exec_steps(steps, Success({"seed": 1}), dblogstep)

    assert executed == expected_executed
    assert [name for name, _ in logged] == expected_logged
    assert ["__replace_last_state" in state for _, state in logged] == [False] + [True] * (len(expected_logged) - 1)
    assert logged[-1][1]["__sub_step"] == expected_logged[-1], "the row of the group must tell where it continues"
    assert all(not contains_key(state, ENGINE_PAUSED_KEY) for _, state in logged)
    assert is_paused(result)


@pytest.mark.parametrize(
    ("state", "expected_executed", "first_log_replaces"),
    [
        pytest.param({}, ["g1", "g2"], False, id="no-marker"),
        pytest.param({"__step_group": "Group", "__sub_step": "g1"}, ["g2"], True, id="marker-of-this-group"),
        pytest.param(
            {"__step_group": "Old group", "__sub_step": "g1"}, ["g1", "g2"], False, id="stale-marker-of-another-group"
        ),
        pytest.param({"__sub_step": "g1"}, ["g1", "g2"], False, id="sub-step-without-a-group-name"),
    ],
)
def test_a_step_group_continues_after_its_sub_step_only_when_the_marker_names_the_group(
    monkeypatch, state, expected_executed, first_log_replaces
):
    """A later step can carry the marker of an earlier group forward. It is no checkpoint of this group."""
    executed = []
    group = step_group("Group", StepList([_recording_step(name, executed) for name in ("g1", "g2")]))
    _lock_checks(monkeypatch, [False] * 10)
    logged = []

    def dblogstep(step: Step, process: Process) -> Process:
        logged.append(process.unwrap())
        return process

    with _sub_steps_logging_to(dblogstep):
        workflow_module._exec_steps(StepList([group]), Success(state), dblogstep)

    assert executed == expected_executed
    assert ("__replace_last_state" in logged[0]) is first_log_replaces


@pytest.mark.parametrize("wrap", EXIT_WRAPPERS)
def test_a_finished_step_group_completes_its_row_with_its_own_result_not_with_a_write_of_its_last_sub_step(
    monkeypatch, wrap
):
    """The last sub-step takes the keys of the group off the state and is not written: the result of the group is.

    The step around the group writes that result, so the write that completes the row of the group is the write of a
    step, whose error is handled as for any step, not a failure of the group. A wrapper of the last sub-step keeps it.
    """
    executed = []
    group = wrap_the_exit_of(step_group("Group", StepList([_recording_step("g1", executed)])), wrap)
    _lock_checks(monkeypatch, [False] * 10)
    logged: list[tuple[str, State]] = []
    dblogstep = _logging_into(logged)

    with _sub_steps_logging_to(dblogstep):
        result = workflow_module._exec_steps(StepList([group]), Success({"seed": 1}), dblogstep)

    assert result.issuccess()
    assert executed == ["g1"]
    assert [name for name, _ in logged] == ["Group - Enter", "g1", "Group"]
    group_result = logged[-1][1]
    assert group_result["__replace_last_state"] is True
    assert not {"__step_group", "__sub_step", "__remove_keys"} & group_result.keys()
    assert group_result["seed"] == 1


@pytest.mark.parametrize(
    ("commit_fails_after", "expected_logged"),
    [
        pytest.param("Group - Enter", ["Group - Enter", "Group"], id="enter-is-not-durable"),
        pytest.param("g1", ["Group - Enter", "g1", "Group"], id="enter-is-durable"),
    ],
)
def test_a_step_group_whose_log_does_not_commit_fails_without_deciding_which_row_it_replaces(
    monkeypatch, commit_fails_after, expected_logged
):
    """What the group logs does not depend on counting its own log attempts: the logger decides from the database."""
    group = step_group("Group", StepList([_recording_step("g1", [])]))
    logged = []
    failures: list[str] = []

    @contextlib.contextmanager
    def transactional(*_args, **_kwargs):
        yield
        if logged and logged[-1][0] == commit_fails_after and not failures:
            failures.append(commit_fails_after)
            raise RuntimeError("commit failed")

    monkeypatch.setattr(workflow_module, "get_engine_settings_table", lambda: SimpleNamespace(global_lock=False))
    monkeypatch.setattr(workflow_module, "transactional", transactional)

    dblogstep = _logging_into(logged)

    with _sub_steps_logging_to(dblogstep):
        result = workflow_module._exec_steps(StepList([group]), Success({}), dblogstep)

    assert failures == [commit_fails_after]
    assert result.isfailed()
    assert [name for name, _ in logged] == expected_logged
    assert "__replace_last_state" not in logged[-1][1]


def test_runwf_returns_a_paused_process_without_the_pause_marker(monkeypatch) -> None:
    """A paused top-level process is returned as it was before the paused step: no marker, no new state."""

    @step("Step A")
    def step_a() -> dict:
        return {"a": 1}

    wf = workflow()(lambda: init >> step_a >> done)
    answers = _lock_checks(monkeypatch, [False, False, True])  # locked for Done
    pstat = ProcessStat(
        process_id=uuid4(),
        workflow=wf,
        state=Success({}),
        log=wf.steps,
        current_user=SYSTEM_USER,
    )

    result = contextvars.copy_context().run(runwf, pstat, lambda _stat, _step, process: process)

    assert list(answers) == []  # every step up to the paused one checked the lock
    assert not is_paused(result)
    assert result.issuccess()
    assert set(result.unwrap()) == {"a", "__last_step_started_at"}
