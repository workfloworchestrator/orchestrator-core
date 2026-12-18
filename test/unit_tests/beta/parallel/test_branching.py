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

"""Unit tests for the beta parallel steps DSL, branching helpers and executor dispatch.

Every test here covers ``orchestrator.core.beta.parallel``: the branch step naming, the branch reconstruction, the
worst-branch status, the definition-time validation, the executor check and the worker dispatch. The behaviour that
stays in stable code (the step tree walk and the group-name check) are tested in ``test/unit_tests/test_workflow.py``.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from orchestrator.core.beta.parallel import map_parallel, parallel
from orchestrator.core.beta.parallel.branching import (
    BRANCH_MARKER_KEY,
    BranchProgress,
    _branch_histories,
    _progress_of,
    branch_step_name,
    pending_branch_indices,
    reconstruct_branch,
)
from orchestrator.core.beta.parallel.engine import ParallelStepsUnsupportedError, exec_parallel_branches
from orchestrator.core.config.assignee import Assignee
from orchestrator.core.settings import ExecutorType, app_settings
from orchestrator.core.workflow import (
    BranchKind,
    BranchSpec,
    Process,
    Step,
    Suspend,
    begin,
    callback_step,
    conditional,
    inputstep,
    make_step_function,
    process_stat_var,
    retrystep,
    step,
    step_group,
)
from pydantic_forms.core import FormPage
from pydantic_forms.types import FormGenerator, State


@step("Step A")
def _step_a() -> dict:
    return {"a": 1}


@step("Step B")
def _step_b() -> dict:
    return {"b": 2}


def test_dict_form_of_a_parallel_step_is_rejected() -> None:
    """A dict on the right of ``>>`` is not a step: parallel steps are built with ``parallel()``."""
    with pytest.raises(
        ValueError, match="Expected @step decorated function or type Step or StepList, got <class 'dict'>"
    ):
        # The type checker rejects a dict here as well; this is the runtime error for the same mistake.
        begin >> {"Parallel": [begin >> _step_a, begin >> _step_b]}  # type: ignore[operator]


# -- executor support --


@pytest.mark.parametrize(
    ("executor", "error", "message"),
    [
        pytest.param(ExecutorType.THREADPOOL, ParallelStepsUnsupportedError, "threadpool", id="executor-is-not-worker"),
        pytest.param(ExecutorType.WORKER, RuntimeError, "needs a process", id="without-a-process"),
    ],
)
def test_parallel_step_raises_before_it_creates_the_fork_row(executor, error, message) -> None:
    """Only the worker executor runs parallel steps, and it needs a running process: both are checked first."""
    branching = BranchSpec("Parallel", BranchKind.PARALLEL, (begin >> _step_a, begin >> _step_b))

    with (
        patch.object(app_settings, "EXECUTOR", executor),
        patch("orchestrator.core.beta.parallel.engine.create_fork_step") as mock_create_fork_step,
        pytest.raises(error, match=message),
    ):
        # A new context holds no process, whatever an earlier test left in the context of this thread.
        contextvars.Context().run(exec_parallel_branches, branching, {})

    mock_create_fork_step.assert_not_called()


@pytest.mark.parametrize(
    ("executor", "error"),
    [
        pytest.param(ExecutorType.THREADPOOL, ParallelStepsUnsupportedError, id="executor-is-not-worker"),
        pytest.param(ExecutorType.WORKER, None, id="worker-executor"),
    ],
)
def test_empty_map_parallel_runs_the_configuration_checks(executor, error) -> None:
    """An empty item list gets the same executor check as a list with items, so a wrong setup shows at once."""
    map_step = map_parallel("Per item", "items", begin >> _step_a)
    pstat = SimpleNamespace(workflow=SimpleNamespace(steps=begin >> map_step))

    def run() -> Process:
        process_stat_var.set(pstat)  # type: ignore[arg-type]
        return map_step({"items": []})

    with patch.object(app_settings, "EXECUTOR", executor), patch("orchestrator.core.beta.parallel.dsl.transactional"):
        if error:
            with pytest.raises(error):
                contextvars.Context().run(run)
        else:
            assert contextvars.Context().run(run).issuccess()


# -- max_concurrency is gone --


def test_parallel_and_map_parallel_reject_max_concurrency() -> None:
    """The option is gone: the type checker rejects it, and passing it is a TypeError at runtime."""
    with pytest.raises(TypeError):
        parallel("P", begin >> _step_a, begin >> _step_b, max_concurrency=2)  # type: ignore[call-arg]

    with pytest.raises(TypeError):
        map_parallel("M", "items", begin >> _step_a, max_concurrency=2)  # type: ignore[call-arg]


def test_parallel_step_without_max_concurrency_is_built() -> None:
    par_step = parallel("P", begin >> _step_a, begin >> _step_b)

    assert par_step.name == "P"
    assert par_step.branching is not None
    assert len(par_step.branching.branches) == 2


def test_callback_step_in_parallel_raises() -> None:
    @step("CB Action")
    def _cb_action() -> dict:
        return {}

    @step("CB Validate")
    def _cb_validate() -> dict:
        return {}

    _test_callback = callback_step("Test callback", _cb_action, _cb_validate)

    @step("Branch A")
    def branch_a() -> dict:
        return {"a": 1}

    with pytest.raises(ValueError, match="callback"):
        # Tests both a StepList and Step
        parallel("Invalid parallel", begin >> branch_a, _test_callback)


# -- unsupported step types in a branch are rejected --


def _inputstep() -> Step:
    @inputstep("Ask the user", assignee=Assignee.SYSTEM)
    def ask() -> type[FormPage]:
        return FormPage

    return ask


def _retrystep() -> Step:
    return retrystep("Try again")(lambda: {})


def _callback_step() -> Step:
    return callback_step("Call back", action_step=_step_a, validate_step=_step_b)


def _step_with_own_form() -> Step:
    """A step with a form of its own and a sub step: a hand-built group that suspends for input."""

    def suspend(state: State) -> Process:
        return Suspend(state)

    return make_step_function(suspend, "Own form", form=_form_generator, sub_steps=begin >> _step_b)


def _form_generator(state: State) -> FormGenerator:
    yield FormPage
    return {}


def _in_step_group(step: Step) -> Step:
    return step_group("Wrapped", begin >> step)


def _in_conditional(step: Step) -> Step:
    return conditional(lambda _state: True)(step)[0]


def _bare(step: Step) -> Step:
    return step


def _parallel_builder(step: Step) -> Step:
    return parallel("Group", begin >> _step_a, begin >> step)


def _map_parallel_builder(step: Step) -> Step:
    return map_parallel("Group", "items", step)


_WRAPS: list[Callable[[Step], Step]] = [_bare, _in_step_group, _in_conditional]
_BUILDERS = [
    pytest.param(_parallel_builder, "branch 1", id="parallel"),
    pytest.param(_map_parallel_builder, "the template", id="map_parallel"),
]


@pytest.mark.parametrize(("builder", "where"), _BUILDERS)
@pytest.mark.parametrize(
    "bad_step, kind",
    [
        pytest.param(_inputstep, "inputstep", id="inputstep"),
        pytest.param(_retrystep, "retrystep", id="retrystep"),
        pytest.param(_callback_step, "callback_step", id="callback_step"),
        pytest.param(_step_with_own_form, "inputstep", id="step with its own form and a sub step"),
    ],
)
@pytest.mark.parametrize("wrap", _WRAPS, ids=["bare", "in a step group", "conditional"])
def test_unsupported_step_in_a_branch_is_rejected(builder, where, bad_step, kind, wrap) -> None:
    """inputstep, retrystep and callback_step are rejected anywhere inside a branch or a template, wrapped or not.

    The error names the offending step itself, not the step group or conditional around it.
    """
    offender = bad_step()

    with pytest.raises(ValueError, match=f"{kind} '{offender.name}' in {where} of parallel group 'Group'"):
        builder(wrap(offender))


@pytest.mark.parametrize("builder", [_parallel_builder, _map_parallel_builder], ids=["parallel", "map_parallel"])
@pytest.mark.parametrize("wrap", _WRAPS, ids=["bare", "in a step group", "conditional"])
def test_supported_step_in_a_branch_is_accepted(builder, wrap) -> None:
    """A plain step is accepted anywhere inside a branch or a template, also in a step group or a conditional."""
    assert builder(wrap(_step_b)).branching is not None


# -- reconstruct_branch --


def test_reconstruct_branch_returns_the_branch_at_the_index() -> None:
    par_step = parallel("Test group", begin >> _step_a, begin >> _step_b)
    assert par_step.branching is not None
    assert reconstruct_branch(par_step, 1) == par_step.branching.branches[1]


def test_reconstruct_branch_index_out_of_range_raises() -> None:
    par_step = parallel("Test group", begin >> _step_a, begin >> _step_b)
    with pytest.raises(IndexError):
        reconstruct_branch(par_step, 5)


def test_reconstruct_branch_of_a_step_that_does_not_branch_raises() -> None:
    with pytest.raises(ValueError, match="not a parallel step"):
        reconstruct_branch(_step_a, 0)


@pytest.mark.parametrize("branch_index", [0, 1, 7])
def test_reconstruct_branch_of_map_parallel_returns_the_template(branch_index: int) -> None:
    """Every item of a map_parallel runs the same template, whatever the branch index."""
    template = begin >> _step_a
    step_fn = map_parallel("Per item", "items", template)

    assert reconstruct_branch(step_fn, branch_index) == template


# -- branch step names --


@pytest.mark.parametrize(
    "branch_index, step_name, expected",
    [
        pytest.param(0, "Provision", "[Branch 0] Provision", id="first-branch"),
        pytest.param(12, "[x] y", "[Branch 12] [x] y", id="keeps-brackets-in-the-step-name"),
        pytest.param(1, "", "[Branch 1] ", id="empty-step-name"),
    ],
)
def test_branch_step_name_prefixes_the_branch_index(branch_index: int, step_name: str, expected: str) -> None:
    """A branch step row is named after its step, prefixed with the branch the step belongs to."""
    assert branch_step_name(branch_index, step_name) == expected


# -- branch progress --


def _relation(
    branch_index: int, step_name: str, status: str = "success", is_start_row: bool = False, marker: str | None = None
) -> SimpleNamespace:
    """Return a relation row of ``branch_index`` that points at a step row named ``step_name``.

    Only the Start row of a branch has a seed on its relation row, and only a Paused or a Resumed row has a marker.
    """
    seed = {"seed": branch_index} if is_start_row else None
    state = {BRANCH_MARKER_KEY: marker} if marker else {}
    return SimpleNamespace(
        branch_index=branch_index,
        seed_state=seed,
        child_step=SimpleNamespace(name=step_name, status=status, state=state),
    )


def _paused(branch_index: int) -> SimpleNamespace:
    return _relation(branch_index, f"[Branch {branch_index}] Paused", status="suspend", marker="paused")


def _resumed(branch_index: int) -> SimpleNamespace:
    return _relation(branch_index, f"[Branch {branch_index}] Resumed", marker="resumed")


def _start(branch_index: int) -> SimpleNamespace:
    return _relation(branch_index, f"[Branch {branch_index}] Start", is_start_row=True)


def _done(branch_index: int) -> SimpleNamespace:
    return _relation(branch_index, f"[Branch {branch_index}] Done", status="complete")


#: The relations of a fork, latest row first within each branch, as ``_select_branch_relations`` returns them.
@pytest.mark.parametrize(
    "relations, expected",
    [
        pytest.param([_start(0)], {0: BranchProgress.PENDING}, id="start-row"),
        pytest.param(
            [_relation(0, "[Branch 0] Provision"), _start(0)], {0: BranchProgress.RUNNING}, id="step-that-succeeded"
        ),
        pytest.param(
            [_relation(0, "[Branch 0] Provision", status="skipped"), _start(0)],
            {0: BranchProgress.RUNNING},
            id="step-that-was-skipped",
        ),
        pytest.param(
            [_done(0), _relation(0, "[Branch 0] Provision"), _start(0)], {0: BranchProgress.DONE}, id="done-row"
        ),
        pytest.param(
            [_relation(0, "[Branch 0] Provision", status="failed"), _start(0)],
            {0: BranchProgress.FAILED},
            id="step-that-failed",
        ),
        pytest.param(
            [_relation(0, "[Branch 0] Provision", status="waiting"), _start(0)],
            {0: BranchProgress.FAILED},
            id="step-that-waits-ends-the-branch",
        ),
        pytest.param(
            [_relation(0, "[Branch 0] Start"), _start(0)], {0: BranchProgress.RUNNING}, id="step-named-Start-is-a-step"
        ),
        pytest.param(
            [_paused(0), _relation(0, "[Branch 0] Provision"), _start(0)], {0: BranchProgress.PAUSED}, id="paused-row"
        ),
        pytest.param([_paused(0), _start(0)], {0: BranchProgress.PAUSED}, id="paused-before-the-first-step"),
        pytest.param(
            [_resumed(0), _paused(0), _relation(0, "[Branch 0] Provision"), _start(0)],
            {0: BranchProgress.PENDING},
            id="resumed-row-after-a-step-may-run",
        ),
        pytest.param(
            [_resumed(0), _paused(0), _start(0)], {0: BranchProgress.PENDING}, id="resumed-before-the-first-step"
        ),
        pytest.param(
            [_resumed(0), _paused(0), _relation(0, "[Branch 0] Group", status="failed"), _start(0)],
            {0: BranchProgress.FAILED},
            id="step-group-that-failed-after-the-resume",
        ),
        pytest.param(
            [_resumed(0), _paused(0), _done(0), _start(0)], {0: BranchProgress.DONE}, id="done-row-before-the-markers"
        ),
        pytest.param(
            [_relation(0, "[Branch 0] Resumed"), _relation(0, "[Branch 0] Provision"), _start(0)],
            {0: BranchProgress.RUNNING},
            id="step-named-Resumed-is-a-step",
        ),
        pytest.param(
            [_relation(0, "[Branch 0] Paused", status="suspend"), _relation(0, "[Branch 0] Provision"), _start(0)],
            {0: BranchProgress.FAILED},
            id="step-named-Paused-that-suspends-fails-the-branch",
        ),
        pytest.param(
            [_start(0), _done(1), _start(1), _relation(2, "[Branch 2] Provision", status="failed"), _start(2)],
            {0: BranchProgress.PENDING, 1: BranchProgress.DONE, 2: BranchProgress.FAILED},
            id="every-branch-on-its-own-latest-row",
        ),
    ],
)
def test_progress_is_told_by_the_latest_row_of_each_branch(
    relations: list, expected: dict[int, BranchProgress]
) -> None:
    """A branch is as far as its latest row says: Start is pending, a step that succeeded or was skipped is running.

    The Done row ends the branch successfully and a step that did not succeed ends it as failed. The Start row is the
    row whose relation row holds a seed, so a step that is named "Start" is a step like any other.
    """
    progress = {branch_index: _progress_of(history) for branch_index, history in _branch_histories(relations).items()}

    assert progress == expected


# -- pending branches --


@pytest.mark.parametrize(
    "relations, n_branches, expected",
    [
        pytest.param([_start(0), _start(1)], 2, [0, 1], id="no-branch-has-run"),
        pytest.param(
            [_done(0), _relation(0, "[Branch 0] Provision"), _start(1)], 2, [1], id="the-done-branch-is-skipped"
        ),
        pytest.param([_done(0), _done(1)], 2, [], id="every-branch-is-done"),
        pytest.param(
            [_relation(0, "[Branch 0] Provision", status="failed"), _start(1)],
            2,
            [1],
            id="the-failed-branch-is-skipped-too",
        ),
        pytest.param(
            [_relation(0, "[Branch 0] Provision"), _start(1)],
            2,
            [0, 1],
            id="a-branch-that-stopped-after-a-step-still-has-to-run",
        ),
        pytest.param([_start(2), _done(1), _start(0)], 3, [0, 2], id="first-and-last-of-three"),
        pytest.param([_start(0)], 2, [0, 1], id="a-branch-without-rows-has-to-run"),
    ],
)
def test_pending_branch_indices_returns_the_branches_that_are_neither_done_nor_failed(
    relations: list, n_branches: int, expected: list[int]
) -> None:
    """A branch has to run unless its latest row is its Done row or a failed step.

    A fresh fork row starts every branch it has to run with a Start row. A branch it inherits from an earlier fork
    keeps the rows of that fork, so its latest row is a Done row.
    """
    progress = {
        branch_index: (_progress_of(history), uuid4()) for branch_index, history in _branch_histories(relations).items()
    }
    with patch("orchestrator.core.beta.parallel.branching.branch_progress", return_value=progress):
        assert pending_branch_indices(uuid4(), n_branches) == expected
