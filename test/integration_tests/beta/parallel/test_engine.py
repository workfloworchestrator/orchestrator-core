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

"""Tests for parallel step execution in the workflow engine.

Branch results are NOT merged into the main workflow state. After a parallel
block, the next step receives the pre-parallel (initial) state. Branch data
is persisted in the DB and accessible via ProcessStepRelationTable / child_steps.

Every workflow in this file runs on the worker executor, inside the test process, through the helpers in
``_worker_helpers`` (``run_on_worker`` and ``run_process_on_worker``).
"""

import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial, reduce, wraps
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
import structlog
from psycopg.errors import DeadlockDetected, SerializationFailure
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import selectinload
from structlog.testing import capture_logs

from orchestrator.core.beta.parallel import (
    map_parallel,
    parallel,
)
from orchestrator.core.beta.parallel.branching import (
    BranchProgress,
    branch_position,
    branch_progress,
    branch_step_name,
    create_fork_step,
    make_branch_dblogstep,
    pending_branch_indices,
)
from orchestrator.core.beta.parallel.executor import (
    _SERIALIZATION_ATTEMPTS,
    _join,
    decide_fork_save,
    lock_row,
    run_branch,
)
from orchestrator.core.beta.parallel.lock import branch_lock
from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.db.database import WrappedSession, transactional
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.services import processes
from orchestrator.core.services.executors.types import ExecutorFunction
from orchestrator.core.services.processes import (
    SYSTEM_USER,
    can_be_resumed,
    create_process,
    load_process,
    record_step_outcome,
    safe_logstep,
)
from orchestrator.core.settings import ExecutorType, app_settings
from orchestrator.core.testing import (
    WorkflowInstanceForTests,
    assert_complete,
    assert_failed,
)
from orchestrator.core.testing.workflows import TEST_USER
from orchestrator.core.workflow import (
    Abort,
    BranchKind,
    Complete,
    ProcessStat,
    ProcessStatus,
    StepList,
    StepStatus,
    Success,
    Waiting,
    Workflow,
    _assert_parallel_step_is_visible,
    begin,
    conditional,
    done,
    init,
    inputstep,
    make_step_function,
    process_stat_var,
    runwf,
    step,
    step_group,
    workflow,
)
from pydantic_forms.core import FormPage
from test.helpers import EXIT_WRAPPERS, get_main_log, record_statements, wrap_the_exit_of
from test.integration_tests.beta.parallel._worker_helpers import (
    _RecordingTask,
    _run_branch_inline,
    abort_in_scope,
    create_process_with_state,
    end_the_connection_of_the_branch_lock,
    failing_commit,
    get_branch_rows,
    get_fork_step,
    get_forks_of_group,
    get_relations,
    join_before_parent_save,
    resume_on_worker,
    run_dispatched_branches,
    run_on_worker,
    run_process_on_worker,
    without_marker_rows,
)

workflow_module = sys.modules["orchestrator.core.workflow"]  # the package re-exports a function named `workflow`


pytestmark = pytest.mark.usefixtures("connection_pool_sessions")


# --- Helpers ---

_wf_counter = 0


def register_test_workflow(wf):
    """Register a Workflow in the DB and return a context manager that cleans up on exit."""
    global _wf_counter
    _wf_counter += 1
    return WorkflowInstanceForTests(wf, f"test_parallel_wf_{_wf_counter}")


# --- Step definitions for tests ---


@step("Branch A Step 1")
def branch_a_step1():
    return {"a1": "done"}


@step("Branch A Step 2")
def branch_a_step1_cont(a1):
    return {"a2": f"{a1}_continued"}


@step("Branch B Step 1")
def branch_b_step1():
    return {"b1": "done"}


@step("Branch B Step 2")
def branch_b_step1_cont(b1):
    return {"b2": f"{b1}_continued"}


@step("Sequential Before")
def seq_before():
    return {"before": True}


# A branch must not contain a retrystep (parallel() rejects it), so this plain step returns Waiting in its place.
waiting_branch_step = make_step_function(lambda state: Waiting(state), "Waiting Branch Step")


@step("Failing Branch Step")
def failing_branch_step():
    raise ValueError("Branch failed")


# --- Test: Basic parallel execution ---


def test_two_branches_pass_initial_state():
    """Two branches execute; post-parallel state is the pre-parallel state."""
    wf = workflow()(
        lambda: (
            init >> seq_before >> parallel("Parallel block", begin >> branch_a_step1, begin >> branch_b_step1) >> done
        )
    )

    with register_test_workflow(wf) as wf_table:
        run = run_on_worker(wf_table.name)

    assert_complete(run.result)
    state = run.result.unwrap()
    assert state["before"] is True
    assert "a1" not in state
    assert "b1" not in state


def test_multi_step_branches():
    """Branches with multiple steps each execute fully; state is not merged."""
    # given
    wf = workflow()(
        lambda: (
            init
            >> parallel(
                "branch a and b",
                begin >> branch_a_step1 >> branch_a_step1_cont,
                begin >> branch_b_step1 >> branch_b_step1_cont,
            )
            >> done
        )
    )

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

    # then
    assert_complete(run.result)
    state = run.result.unwrap()
    assert "a1" not in state
    assert "a2" not in state
    assert "b1" not in state
    assert "b2" not in state


def test_three_branches():
    """Three or more branches work correctly; state is not merged."""

    # given
    @step("Branch C")
    def branch_c():
        return {"c1": "done"}

    wf = workflow()(
        lambda: (
            init
            >> parallel("branch a b and c", begin >> branch_a_step1, begin >> branch_b_step1, begin >> branch_c)
            >> done
        )
    )

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

    # then
    assert_complete(run.result)
    state = run.result.unwrap()
    assert "a1" not in state
    assert "b1" not in state
    assert "c1" not in state


# --- Test: State isolation ---


def test_branches_dont_see_each_others_mutations():
    """Each branch gets a deep copy of state; mutations don't leak."""

    # given
    @step("Mutate shared key A")
    def mutate_a(shared_list):
        return {"result_a": len(shared_list), "a_list": [*shared_list, "a"]}

    @step("Mutate shared key B")
    def mutate_b(shared_list):
        return {"result_b": len(shared_list), "b_list": [*shared_list, "b"]}

    wf = workflow()(lambda: init >> parallel("mutate a and b", mutate_a, mutate_b) >> done)

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_process_on_worker(create_process_with_state(wf_table.name, {"shared_list": [1, 2, 3]}))

    # then
    assert_complete(run.result)
    state = run.result.unwrap()
    # Initial state preserved, branch results not merged
    assert state["shared_list"] == [1, 2, 3]
    assert "result_a" not in state
    assert "result_b" not in state


# --- Test: Error handling ---


@step("Sometimes fails")
def sometimes_fails(port_id):
    if port_id == "bad":
        raise ValueError("bad port")
    return {f"ok_{port_id}": True}


# A branch that waits, with the key that the parent uses to save its own Waiting result on the fork row. The process
# would then await its branches: the join ignores the key when it records the outcome of the group.
waiting_with_replace_key = make_step_function(
    lambda state: Waiting({**state, "__replace_last_state": True}), "Waiting with the replace key"
)


@pytest.mark.parametrize(
    ("group", "wf", "initial_state"),
    [
        pytest.param(
            "branch a and b",
            lambda: parallel("branch a and b", branch_a_step1, failing_branch_step),
            {},
            id="one-branch-fails",
        ),
        pytest.param(
            "branch a and b",
            lambda: parallel("branch a and b", branch_a_step1, waiting_branch_step),
            {},
            id="one-branch-waits",
        ),
        pytest.param(
            "name",
            lambda: parallel("name", waiting_branch_step, failing_branch_step),
            {},
            id="one-branch-fails-and-one-waits",
        ),
        pytest.param(
            "Replace key group",
            lambda: parallel("Replace key group", begin >> waiting_with_replace_key, begin >> branch_b_step1),
            {},
            id="one-branch-waits-with-the-replace-key",
        ),
        pytest.param(
            "Ports",
            lambda: map_parallel("Ports", "ports", sometimes_fails),
            {"ports": [{"port_id": "good"}, {"port_id": "bad"}]},
            id="map-parallel-one-item-fails",
        ),
    ],
)
def test_group_with_a_branch_that_does_not_succeed_fails(group, wf, initial_state):
    """A group fails when a branch fails, or waits: a branch cannot wait, so Waiting ends the branch as failed.

    Both branches ran and the join resolved the fork as failed. The process records the group as its last step and
    failed, it does not await its branches (they have all finished) and a resume may run the group again. The parent
    is not resumed.
    """
    workflow_ = workflow()(lambda: init >> wf() >> done)

    with register_test_workflow(workflow_) as wf_table:
        # when
        run = run_process_on_worker(create_process_with_state(wf_table.name, initial_state))

        # then
        assert_failed(run.result)
        db.session.expire_all()
        fork_step = get_fork_step(run.pstat.process_id)
        assert (fork_step.name, fork_step.status, fork_step.branches_completed) == (group, StepStatus.FAILED, 2)
        process = db.session.get_one(ProcessTable, run.pstat.process_id)
        assert (process.last_status, process.last_step) == (ProcessStatus.FAILED, group)
        assert can_be_resumed(process.last_status)
        assert run.resume_calls == []


def test_steps_after_failed_parallel_not_executed():
    """Steps after a failed parallel block should not execute."""
    side_effects = []

    @step("Should not run")
    def should_not_run():
        side_effects.append("ran")
        return {}

    wf = workflow()(lambda: init >> parallel("name", failing_branch_step, branch_a_step1) >> should_not_run >> done)

    with register_test_workflow(wf) as wf_table:
        run = run_on_worker(wf_table.name)

    assert_failed(run.result)
    assert side_effects == [], "Step after failed parallel should not execute"


# --- Test: Validation ---


def test_requires_at_least_two_branches():
    """parallel() with fewer than 2 branches raises ValueError."""
    with pytest.raises(ValueError, match="at least 2 branches"):
        parallel("Single branch", begin >> branch_a_step1)


def test_rejects_inputsteps_in_branches_via_parallel():
    """parallel() branches must not contain inputsteps."""

    @inputstep("User Input", assignee=Assignee.SYSTEM)  # type: ignore[untyped-decorator]
    def user_input() -> type[FormPage]:
        class Form(FormPage):
            name: str

        return Form

    with pytest.raises(ValueError, match="must not contain inputsteps"):
        parallel(
            "Invalid parallel",
            begin >> branch_a_step1,
            begin >> user_input,
        )


# --- Test: Conditional in parallel ---


def test_conditional_step_in_branch():
    """Conditional steps inside branches work correctly."""
    skip_b = conditional(lambda s: False)

    wf = workflow()(lambda: init >> parallel("name", branch_a_step1, skip_b(branch_b_step1)) >> done)

    with register_test_workflow(wf) as wf_table:
        run = run_on_worker(wf_table.name)

    assert_complete(run.result)
    state = run.result.unwrap()
    assert "a1" not in state


# --- Test: parallel steps the tree walk cannot see (safety net) ---
#
# _validate_unique_parallel_group_names only sees the steps the walk reaches. A parallel step hidden by a wrapper
# is not checked, and a worker cannot look it up by name. The safety net in exec_parallel_branches fails loudly
# when such a step runs, instead of letting a worker rebuild the wrong branch.


def test_parallel_inside_conditional_is_visible_and_duplicates_are_detected():
    """conditional() copies the wrapped step's attributes, so the walk sees the parallel step inside it."""
    par = parallel("Conditional group", begin >> branch_a_step1, begin >> branch_b_step1)
    gated = conditional(lambda _state: True)(par)

    with pytest.raises(ValueError, match=r"Duplicate parallel group name\(s\) \['Conditional group'\]"):

        @workflow()
        def duplicate_conditional_wf():
            return (
                init >> gated >> parallel("Conditional group", begin >> branch_a_step1, begin >> branch_b_step1) >> done
            )


@pytest.mark.parametrize(
    "predicate", [pytest.param(True, id="predicate-true"), pytest.param(False, id="predicate-false")]
)
def test_parallel_inside_conditional_runs_on_the_worker_executor(predicate):
    """A parallel step inside conditional() runs (or is skipped) without tripping the safety net."""
    par = parallel("Conditional run group", begin >> branch_a_step1, begin >> branch_b_step1)
    gated = conditional(lambda _state: predicate)(par)

    wf = workflow()(lambda: init >> gated >> done)

    with register_test_workflow(wf) as wf_table:
        run = run_on_worker(wf_table.name)

    assert_complete(run.result)
    state = run.result.unwrap()
    assert "a1" not in state
    assert "b1" not in state


def test_parallel_inside_step_group_fails_the_safety_net():
    """A wrapper that hides its sub steps fails loudly instead of running a parallel step unchecked."""
    # given
    par = parallel("Unreachable", begin >> branch_a_step1, begin >> branch_b_step1)

    @wraps(par)
    def hiding_wrapper(state):
        # Runs the parallel step like a user wrapper would, but doesn't expose it as a sub step.
        return par(state)

    wrapper = make_step_function(hiding_wrapper, "Wrapper")
    assert wrapper.sub_steps is None

    wf = workflow()(lambda: init >> wrapper >> done)

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

    # then
    assert_failed(run.result)
    assert "not visible in the workflow's step tree" in str(run.result.unwrap())


def test_parallel_step_with_a_reused_name_fails_the_safety_net():
    """A visible group name must belong to a step carrying this step's own branches."""
    first = parallel("Reused name", begin >> branch_a_step1, begin >> branch_b_step1)
    second = parallel("Reused name", begin >> branch_a_step1, begin >> branch_b_step1)

    @workflow()
    def reused_name_wf():
        return init >> first >> done

    # `second` was never added to this workflow, so the step found under its name has other branches.
    assert second.branching is not None
    with pytest.raises(ValueError, match="reused by a parallel step with different branches"):
        _assert_parallel_step_is_visible(reused_name_wf.steps, second.branching)


def test_parallel_step_missing_from_the_step_list_fails_the_safety_net():
    """A parallel step the walk cannot reach at all is rejected instead of running unchecked."""
    par = parallel("Hidden group", begin >> branch_a_step1, begin >> branch_b_step1)

    @workflow()
    def without_parallel_wf():
        return init >> branch_a_step1 >> done

    assert par.branching is not None
    with pytest.raises(ValueError, match="not visible in the workflow's step tree"):
        _assert_parallel_step_is_visible(without_parallel_wf.steps, par.branching)


# --- Test: Composition ---


def test_parallel_after_step_group():
    """Parallel block works after a step_group."""
    # given
    group = step_group("Group", begin >> branch_a_step1)

    @step("Independent C")
    def step_c():
        return {"c": True}

    wf = workflow()(lambda: init >> group >> parallel("name", branch_b_step1, step_c) >> done)

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

    # then
    assert_complete(run.result)
    state = run.result.unwrap()
    # step_group result IS in state (it's not a parallel branch)
    assert state["a1"] == "done"
    # parallel branch results are NOT in state
    assert "b1" not in state
    assert "c" not in state


def test_multiple_parallel_blocks_in_sequence():
    """Multiple parallel blocks can appear in the same workflow."""

    # given
    @step("Step D")
    def step_d():
        return {"d": True}

    @step("Step E")
    def step_e():
        return {"e": True}

    wf = workflow()(
        lambda: (
            init
            >> parallel("first block", branch_a_step1, branch_b_step1)
            >> parallel("second block", step_d, step_e)
            >> done
        )
    )

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

    # then
    assert_complete(run.result)
    state = run.result.unwrap()
    assert "a1" not in state
    assert "b1" not in state
    assert "d" not in state
    assert "e" not in state


# --- Test: Branch input state ---


def test_branches_receive_state_from_previous_step():
    """Each branch sees state produced by the step before the parallel block."""

    # given
    @step("Setup")
    def setup():
        return {"x": 42, "y": "hello"}

    @step("Use X")
    def use_x(x):
        return {"x_doubled": x * 2}

    @step("Use Y")
    def use_y(y):
        return {"y_upper": y.upper()}

    wf = workflow()(lambda: init >> setup >> parallel("name", use_x, use_y) >> done)

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

    # then
    assert_complete(run.result)
    state = run.result.unwrap()
    # Pre-parallel state preserved
    assert state["x"] == 42
    assert state["y"] == "hello"
    # Branch results NOT merged back
    assert "x_doubled" not in state
    assert "y_upper" not in state


# --- Test: Step logging ---


def test_named_parallel_group_appears_in_log():
    """A named parallel group appears with its name in the step log."""
    wf = workflow()(
        lambda: init >> parallel("My parallel block", begin >> branch_a_step1, begin >> branch_b_step1) >> done
    )

    with register_test_workflow(wf) as wf_table:
        run = run_on_worker(wf_table.name)

    assert_complete(run.result)
    step_names = [entry[0].name for entry in run.step_log]
    assert "My parallel block" in step_names
    assert "Done" in step_names


# --- Test: Branch execution ---


def test_branch_exception_does_not_crash_other_branches():
    """One branch raising does not prevent other branches from completing."""
    # given
    side_effects: list[str] = []

    @step("Good branch")
    def good_branch():
        side_effects.append("good_completed")
        return {"good": True}

    @step("Bad branch")
    def bad_branch():
        raise RuntimeError("boom")

    wf = workflow()(lambda: init >> parallel("name", good_branch, bad_branch) >> done)

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

    # then
    assert_failed(run.result)
    assert "good_completed" in side_effects, "Good branch should have completed despite other branch failing"


# --- Test: map_parallel ---


def test_map_parallel_dict_items_seed_branch_state():
    """Dict items are merged into each branch's initial state; results stay in DB."""

    # given
    @step("Use seeded keys")
    def use_seeded(port_id, vlan):
        return {f"result_{port_id}": vlan * 2}

    wf = workflow()(lambda: init >> map_parallel("Provision ports", "ports", use_seeded) >> done)

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_process_on_worker(
            create_process_with_state(
                wf_table.name, {"ports": [{"port_id": "p1", "vlan": 100}, {"port_id": "p2", "vlan": 200}]}
            )
        )

    # then
    assert_complete(run.result)
    state = run.result.unwrap()
    # Branch results NOT merged; initial state preserved
    assert "ports" in state
    assert "result_p1" not in state
    assert "result_p2" not in state


def test_map_parallel_scalar_items_injected_as_item_and_index():
    """Scalar items are injected as {"item": value, "item_index": idx}; results stay in DB."""

    # given
    @step("Use scalar item")
    def use_scalar(item, item_index):
        return {f"out_{item_index}": item * 10}

    wf = workflow()(lambda: init >> map_parallel("Process scalars", "values", use_scalar) >> done)

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_process_on_worker(create_process_with_state(wf_table.name, {"values": [3, 7, 11]}))

    # then
    assert_complete(run.result)
    state = run.result.unwrap()
    # Branch results NOT merged; initial state preserved
    assert "values" in state
    assert "out_0" not in state
    assert "out_1" not in state
    assert "out_2" not in state


def test_map_parallel_initial_state_accessible_in_branches():
    """Branches can read both the item seed and the full upstream state."""

    @step("Combine upstream and seed")
    def combine(prefix, port_id):
        return {f"{prefix}_{port_id}": "provisioned"}

    wf = workflow()(lambda: init >> map_parallel("Ports", "ports", combine) >> done)

    with register_test_workflow(wf) as wf_table:
        run = run_process_on_worker(
            create_process_with_state(wf_table.name, {"prefix": "env", "ports": [{"port_id": "A"}, {"port_id": "B"}]})
        )

    assert_complete(run.result)
    state = run.result.unwrap()
    # Initial state preserved, branch results not merged
    assert "prefix" in state
    assert "env_A" not in state
    assert "env_B" not in state


def test_map_parallel_empty_list_returns_success_unchanged():
    """An empty items list returns Success with the original state, without running a branch."""

    @step("Should not run")
    def should_not_run():
        return {"ran": True}

    wf = workflow()(lambda: init >> map_parallel("Nothing", "items", should_not_run) >> done)

    with register_test_workflow(wf) as wf_table:
        run = run_process_on_worker(create_process_with_state(wf_table.name, {"items": []}))

    assert_complete(run.result)
    assert "ran" not in run.result.unwrap()


def test_map_parallel_missing_key_raises_at_runtime():
    """Accessing a missing items_key raises ValueError during step execution."""

    @step("Noop")
    def noop():
        return {}

    wf = workflow()(lambda: init >> map_parallel("Oops", "nonexistent", noop) >> done)

    with register_test_workflow(wf) as wf_table:
        run = run_on_worker(wf_table.name)

    assert_failed(run.result)


def test_map_parallel_appears_as_single_step_in_log():
    """map_parallel appears as a single named step in the process log."""

    @step("Process item")
    def process_item(port_id):
        return {f"r_{port_id}": True}

    wf = workflow()(lambda: init >> map_parallel("Provision ports", "ports", process_item) >> done)

    with register_test_workflow(wf) as wf_table:
        run = run_process_on_worker(
            create_process_with_state(wf_table.name, {"ports": [{"port_id": "p1"}, {"port_id": "p2"}]})
        )

    assert_complete(run.result)
    step_names = [entry[0].name for entry in run.step_log]
    assert "Provision ports" in step_names
    assert "Done" in step_names


# --- Test: __replace_last_state on the parallel step must not corrupt branch rows ---


@pytest.mark.parametrize(
    "branch_count",
    [
        pytest.param(2, id="two-branches"),
        pytest.param(3, id="three-branches"),
        pytest.param(5, id="five-branches"),
    ],
)
def test_parallel_join_preserves_branch_row_state(branch_count):
    """Branch step rows retain their full state after the parallel join.

    Regression test. Before the fix, the parallel step returned ``__replace_last_state=True``
    and ``_get_current_step_to_update`` picked the most-recently-completed step row by
    ``completed_at DESC``. In a parallel context, that row is the last-finishing branch,
    so the parent workflow's state would overwrite that branch's state in the DB.

    Fix: ``_get_current_step_to_update`` excludes rows that are children of a fork step
    (via ``process_step_relations``) from the ``last_db_step`` query, and preserves the
    fork step's original timestamps when updating it.
    """

    # given
    @step("Capture item")
    def capture_item(item, item_index):
        return {f"branch_{item_index}_done": True, f"branch_{item_index}_label": item}

    @step("Seed items")
    def seed_items():
        return {"items": [f"item-{i}" for i in range(branch_count)]}

    wf = workflow()(lambda: init >> seed_items >> map_parallel("Fan out", "items", capture_item) >> done)

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

        # then
        assert_complete(run.result)

        # Queries must happen before the context manager exits — it cascade-deletes
        # the workflow row, taking the process and all its steps with it.
        db.session.commit()
        fan_out_rows = db.session.scalars(
            select(ProcessStepTable)
            .options(
                selectinload(ProcessStepTable.child_step_relations).selectinload(ProcessStepRelationTable.child_step)
            )
            .where(
                ProcessStepTable.process_id == run.pstat.process_id,
                ProcessStepTable.name == "Fan out",
            )
        ).all()
        assert len(fan_out_rows) == 1, f"expected 1 'Fan out' row, got {len(fan_out_rows)}"
        fork_step = fan_out_rows[0]
        children = without_marker_rows(fork_step)

        assert len(children) == branch_count, f"expected {branch_count} branch rows, got {len(children)}"

        def has_branch_marker(child):
            return any(child.state.get(f"branch_{i}_done") is True for i in range(branch_count))

        missing = [c for c in children if not has_branch_marker(c)]
        assert not missing, f"branch rows missing step return state: {[(c.name, c.state) for c in missing]}"

        # Fork step's completed_at must not have been bumped past the branches; it was set
        # by create_fork_step before branches ran and must stay there so the UI displays
        # the fork step before its children.
        assert all(fork_step.completed_at <= child.completed_at for child in children), (
            "fork step completed_at was bumped after branches — ordering broken"
        )


# --- Test: the last step of a branch decides the branch result ---


def test_last_step_of_a_branch_decides_the_branch_result():
    """A multi-step branch counts as failed when its last step failed, and fails the parallel step with it.

    Only the latest step of a branch (the highest order_id) is its result; the earlier, successful steps of the
    branch are its history.
    """

    # given
    @step("Succeeding First Step")
    def succeeding_first_step():
        return {"first": "done"}

    @step("Failing Last Step")
    def failing_last_step():
        raise ValueError("last step fails")

    @workflow()
    def last_step_decides_wf():
        return (
            init
            >> parallel(
                "Last step decides",
                begin >> succeeding_first_step >> failing_last_step,
                begin >> branch_b_step1,
            )
            >> done
        )

    with register_test_workflow(last_step_decides_wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

        # then
        assert_failed(run.result)
        db.session.expire_all()
        fork_step = (
            db.session.query(ProcessStepTable)
            .filter(
                ProcessStepTable.process_id == run.pstat.process_id,
                ProcessStepTable.name == "Last step decides",
            )
            .one()
        )
        assert fork_step.status == StepStatus.FAILED


# --- Test: the transaction around the join in run_branch ---
#
# The worker path runs each branch through ``run_branch``. The join counts the finished branches into
# ``branches_completed`` under the lock of the fork row and, for the last finisher, updates the fork row in the same
# transaction. That transaction is committed before the RESUME executor is called. The resume dispatch is stubbed, so
# these tests cover only the DB work of the worker.


def _make_fork_step(process_id, name: str, branch_count: int, state: dict) -> ProcessStepTable:
    """Create a fork step that waits for ``branch_count`` branches, as the parent does, and return its row.

    The branches are not dispatched: each test runs a branch with ``run_branch`` itself. The process awaits its
    branches, as it does once the parent has saved its Waiting result.
    """
    fork_step_id = create_fork_step(
        process_id=process_id,
        name=name,
        branch_kind=BranchKind.PARALLEL,
        initial_state=state,
        item_seeds=None,
        n_branches=branch_count,
        current_user=SYSTEM_USER,
    )
    db.session.get_one(ProcessTable, process_id).last_status = ProcessStatus.AWAITING_BRANCHES
    db.session.commit()
    return db.session.get_one(ProcessStepTable, fork_step_id)


def _assert_fork(fork_step: ProcessStepTable, status: StepStatus, branches_completed: int) -> None:
    """Assert the status of a fork row and how many branches it counts as finished, as the database has them now."""
    stored = db.session.get_one(ProcessStepTable, fork_step.step_id)
    assert (stored.status, stored.branches_completed) == (status, branches_completed)


def _make_branch_row(
    fork_step: ProcessStepTable,
    branch_index: int,
    status: str,
    step_name: str,
    state: dict,
) -> None:
    """Write a branch step row of ``fork_step`` with its relation row, as the branch's DB step logger would.

    The row follows the rows its branch has, the first being the Start row that the fork was created with.
    """
    child_step = ProcessStepTable(
        process_id=fork_step.process_id,
        name=branch_step_name(branch_index, step_name),
        status=status,
        state=state,
        created_by=SYSTEM_USER,
    )
    db.session.add(child_step)
    db.session.flush()
    rows_of_branch = db.session.scalar(
        select(func.count()).where(
            ProcessStepRelationTable.parent_step_id == fork_step.step_id,
            ProcessStepRelationTable.branch_index == branch_index,
        )
    )
    db.session.add(
        ProcessStepRelationTable(
            parent_step_id=fork_step.step_id,
            child_step_id=child_step.step_id,
            order_id=rows_of_branch,
            branch_index=branch_index,
        )
    )
    db.session.commit()


def _make_branch_result(fork_step: ProcessStepTable, branch_index: int, status: str, state: dict | None = None) -> None:
    """Link the last step of a branch to the fork, after the Start row of the branch.

    A branch that did not succeed carries its own state, for example the error of a failed step, and ends on that row;
    without ``state`` the branch is recorded with just its index. A branch that succeeded gets its Done row as well.
    """
    state = {"branch": branch_index} if state is None else state
    _make_branch_row(fork_step, branch_index, status, fork_step.name, state)
    if status == StepStatus.SUCCESS:
        _make_branch_row(fork_step, branch_index, StepStatus.COMPLETE, "Done", state)


class _ResumeCalls:
    """Stub for ``get_execution_context`` that records resume calls instead of handing over to an executor."""

    def __init__(self) -> None:
        self.process_ids: list = []

    def resume(self, process, user: str = SYSTEM_USER) -> None:  # noqa: ARG002
        self.process_ids.append(process.process_id)

    def __getitem__(self, executor_function: ExecutorFunction) -> Callable:
        if executor_function is not ExecutorFunction.RESUME:
            raise AssertionError(f"run_branch must only call the RESUME executor, not {executor_function}")
        return self.resume


@contextmanager
def _worker_branch_environment(
    workflow_key: str, join_group: str = "Worker join group", wf=None
) -> Iterator[_ResumeCalls]:
    """Register a workflow with a two-branch parallel step and stub the resume dispatch of ``run_branch``.

    Args:
        workflow_key: Name to register the workflow under.
        join_group: Group name of the default two-branch parallel step; ignored when ``wf`` is given.
        wf: The workflow to register instead of the default one.

    Yields:
        The stub that records resume calls.
    """
    resume_calls = _ResumeCalls()

    if wf is None:
        par = parallel(join_group, begin >> branch_a_step1, begin >> branch_b_step1)

        @workflow()
        def worker_join_wf():
            return init >> par >> done

        wf = worker_join_wf

    with (
        WorkflowInstanceForTests(wf, workflow_key),
        patch("orchestrator.core.services.processes.get_execution_context", return_value=resume_calls),
    ):
        yield resume_calls


@contextmanager
def _forked_process(
    workflow_key: str, group_name: str = "Worker join group", wf=None
) -> Iterator[tuple[ProcessStat, ProcessStepTable, _ResumeCalls]]:
    """Create a process with a fork of two branches in the worker environment, and yield them with the resume stub.

    Args:
        workflow_key: Name to register the workflow under.
        group_name: Name of the fork row and, for the default workflow, of its parallel step.
        wf: The workflow to register instead of the default one.

    Yields:
        The process stat, the fork row and the stub that records resume calls.
    """
    with _worker_branch_environment(workflow_key, group_name, wf) as resume_calls:
        pstat = create_process(workflow_key, [{}])
        yield pstat, _make_fork_step(pstat.process_id, group_name, 2, pstat.state.unwrap()), resume_calls


@pytest.mark.parametrize(
    ("branch_status", "branch_state", "fork_status", "process_status", "resumed", "last_step", "failed_reason"),
    [
        pytest.param(
            StepStatus.SUCCESS,
            None,
            StepStatus.SUCCESS,
            ProcessStatus.RESUMED,
            True,
            None,
            None,
            id="all-succeeded",
        ),
        *(
            pytest.param(
                branch_status,
                {"branch": 0, "error": "Branch 0 failed"},
                StepStatus.FAILED,
                ProcessStatus.FAILED,
                False,
                "Worker join group",
                "Branch 0 failed",
                id=branch_id,
            )
            for branch_status, branch_id in [
                (StepStatus.FAILED, "one-failed"),
                (StepStatus.WAITING, "one-waiting"),
                (StepStatus.AWAITING_CALLBACK, "one-awaiting-callback"),
                (StepStatus.SUSPEND, "one-suspend"),
            ]
        ),
    ],
)
def test_run_worker_branch_last_finisher_records_a_failed_group_without_resuming(
    branch_status, branch_state, fork_status, process_status, resumed, last_step, failed_reason
):
    """The last finisher resolves the fork and resumes the parent once, or records a failed group instead.

    A branch supports no state but success and failure, so a branch that ended on any other status counts as failed.
    Branch 1, the last finisher, always succeeds: when branch 0 succeeded too the process is resumed exactly once.
    Otherwise the group and the process end up failed, with the state of branch 0. Resuming would dispatch the failed
    branch again, so the parent is not resumed.
    """
    with _forked_process("worker_join_last_wf") as (pstat, fork_step, resume_calls):
        # given: branch 0 ran earlier and left its result in the DB
        _make_branch_result(fork_step, branch_index=0, status=branch_status, state=branch_state)

        # when: branch 1 is the last finisher and succeeds
        _run_branch_of(pstat, fork_step, 1)

        # then
        _assert_fork(fork_step, fork_status, 2)
        assert resume_calls.process_ids == ([pstat.process_id] if resumed else [])
        process = db.session.get_one(ProcessTable, pstat.process_id)
        assert process.last_status == process_status
        assert process.failed_reason == failed_reason
        assert process.last_step == last_step


def test_run_worker_branch_failing_resume_leaves_fork_resolved():
    """A failing RESUME must not undo the join: the fork row is committed before the hand-off.

    The failure comes from the real RESUME executor: the broker refuses the resume task. If the fork update were
    rolled back with that failure, the fork would stay ``waiting``. The parallel step then looks undone, and a later
    resume would run the branch again.

    Only the Celery task lookup is stubbed, which is where the executor leaves for the worker.
    """
    # given
    task = MagicMock()
    task.apply_async.side_effect = ConnectionError("broker down")

    @workflow()
    def worker_failing_resume_wf():
        return init >> parallel("Failing resume group", begin >> branch_a_step1, begin >> branch_b_step1) >> done

    with WorkflowInstanceForTests(worker_failing_resume_wf, "worker_failing_resume_wf"):
        with (
            patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
            patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
        ):
            pstat = create_process("worker_failing_resume_wf", [{}])
            initial_state = pstat.state.unwrap()
            # The only branch of the fork; the fork row itself records how many branches it waits for.
            fork_step = _make_fork_step(pstat.process_id, "Failing resume group", branch_count=1, state=initial_state)

            # when
            with pytest.raises(ConnectionError, match="broker down"):
                _run_branch_of(pstat, fork_step, 0)

        # then
        db.session.expire_all()
        fork_step = db.session.get_one(ProcessStepTable, fork_step.step_id)
        assert fork_step.branches_completed == 1
        assert fork_step.status == StepStatus.SUCCESS
        # The join handed the process over as resumed, and the executor asked for the resume task.
        assert db.session.get_one(ProcessTable, pstat.process_id).last_status == ProcessStatus.RESUMED
        task.apply_async.assert_called_once()
        task.delay.assert_not_called()


def test_run_worker_branch_runs_its_steps_under_the_process_and_user_of_the_branch_task():
    """A branch step finds the process and the user of its branch task in ``process_stat_var``.

    ``run_branch`` installs it before the branch runs. A plain branch step reads it here: a parallel step in a branch
    would read it to create its own fork row, but a branch cannot contain one.
    """
    seen = {}

    @step("Reads the branch context")
    def reads_branch_context():
        pstat = process_stat_var.get()
        seen["context"] = (pstat.process_id, pstat.current_user)
        return {}

    wf = workflow()(
        lambda: init >> parallel("Context group", begin >> reads_branch_context, begin >> branch_b_step1) >> done
    )

    with _worker_branch_environment("worker_branch_context_wf", wf=wf) as resume_calls:
        pstat = create_process("worker_branch_context_wf", [{}])
        initial_state = pstat.state.unwrap()
        fork_step = _make_fork_step(pstat.process_id, "Context group", branch_count=2, state=initial_state)

        # when
        run_branch(
            process_id=pstat.process_id,
            branch_index=0,
            fork_step_id=fork_step.step_id,
            current_user=TEST_USER,
        )

        # then
        assert seen["context"] == (pstat.process_id, TEST_USER)
        db.session.expire_all()
        fork_step = db.session.get(ProcessStepTable, fork_step.step_id)
        assert fork_step.branches_completed == 1
        # The branch that ran is not the last of the fork, so nothing resumes.
        assert resume_calls.process_ids == []


def test_run_worker_branch_with_unknown_fork_step_raises():
    """A worker that is handed a fork step that does not exist fails instead of resuming the process.

    The branch lookup runs first: the fork row names the parallel step, so without it there is nothing to run. The
    process must not be resumed with the parallel step unresolved.
    """
    with _worker_branch_environment("worker_unknown_fork_wf") as resume_calls:
        # given
        pstat = create_process("worker_unknown_fork_wf", [{}])
        fork_step_id = uuid4()

        # when
        with pytest.raises(ValueError, match=f"Fork step {fork_step_id} not found"):
            run_branch(
                process_id=pstat.process_id,
                branch_index=0,
                fork_step_id=fork_step_id,
                current_user=SYSTEM_USER,
            )

    # then
    assert resume_calls.process_ids == []


def test_failed_group_ends_the_process_as_failed_on_the_worker_executor():
    """A failing branch ends the process as failed, so a resume cannot dispatch it again.

    The parent records that it awaits its branches before the branches run, as in production: the dispatch only
    records the branch tasks,
    and the branches are run afterwards. The last branch to finish records the group's outcome on the process instead
    of resuming it. The parallel step is then the first remaining step, so a manual retry starts there and only the
    failed branch runs again.
    """

    @workflow()
    def failing_worker_group_wf():
        return (
            init
            >> parallel(
                "Failing worker group",
                begin >> failing_branch_step,
                begin >> branch_a_step1,
            )
            >> done
        )

    with WorkflowInstanceForTests(failing_worker_group_wf, "failing_worker_group_wf"):
        # when
        run = run_on_worker("failing_worker_group_wf")

        # then the group's failure is the result of the run
        assert_failed(run.result)
        assert "Branch failed" in str(run.result.unwrap())

        # and the process carries it
        db.session.expire_all()
        process = db.session.get(ProcessTable, run.pstat.process_id)
        assert process.last_status == ProcessStatus.FAILED
        assert process.last_step == "Failing worker group"
        assert "Branch failed" in (process.failed_reason or "")

        fork_step = db.session.scalars(
            select(ProcessStepTable).where(
                ProcessStepTable.process_id == run.pstat.process_id,
                ProcessStepTable.name == "Failing worker group",
                ProcessStepTable.branch_kind == BranchKind.PARALLEL,
            )
        ).one()
        assert fork_step.status == StepStatus.FAILED
        assert fork_step.branches_completed == 2

        # The parent was not resumed: a resume would dispatch the failing branch again.
        assert run.resume_calls == []

        # The failing step ran exactly once: its branch logged one step row.
        failing_step_rows = db.session.scalars(
            select(ProcessStepTable).where(
                ProcessStepTable.process_id == run.pstat.process_id,
                ProcessStepTable.name == branch_step_name(0, failing_branch_step.name),
            )
        ).all()
        assert len(failing_step_rows) == 1

        # A manual retry starts at the parallel step.
        loaded_pstat = load_process(process)
        assert [s.name for s in loaded_pstat.log] == ["Failing worker group", "Done"]


# --- Test: current behaviour when a worker crashes before the join ---
#
# A worker that commits its branch and then dies before the join leaves the process awaiting its branches; recovery is
# tracked separately. This test documents what happens today, so the follow-up has a starting point.


def test_worker_crash_before_the_join_leaves_the_process_awaiting_branches():
    """A worker that commits its branch and then dies before the join leaves the process awaiting its branches.

    The workflow runs on the worker path, so it stops on the fork row and dispatches both branches. The dispatch is
    stubbed, so no branch runs. Then one branch commits its Done row, and the worker dies before the join; the other
    branch never reports. Nobody resolves the fork row: it stays ``waiting`` and the process stays
    ``awaiting_branches``. That status accepts no resume, so the branch that finished does not run again, and nothing
    runs the missing branch either.

    From ``runwf`` to the patched ``get_celery_task``, the call path is::

        runwf → _exec_steps → _exec_step → process.execute_step
              → (the parallel step's func) → exec_parallel_branches
              → create_fork_step, then dispatch_branches → get_celery_task

    ``dispatch_branches`` imports ``get_celery_task`` inside the function, at call time, so patching it on
    ``orchestrator.core.services.tasks`` is seen here; a module-level import would have bound the real one already and
    would need Celery to be initialised.
    """
    task = MagicMock()

    @workflow()
    def worker_crash_wf():
        return init >> parallel("Worker crash group", begin >> branch_a_step1, begin >> branch_b_step1) >> done

    with WorkflowInstanceForTests(worker_crash_wf, "worker_crash_wf"):
        # given
        with (
            patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
            # Dispatching the branch tasks returns without running them, as the workers would run them out of band.
            patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
        ):
            pstat = create_process("worker_crash_wf", [{}])

            # when
            result = runwf(pstat, partial(safe_logstep))

        # then
        assert result.iswaiting(), f"Expected Waiting (WORKER mode), but was: {result}"
        assert len(task.delay.call_args_list) == 2, "both branches must be dispatched"

        db.session.expire_all()
        process = db.session.get_one(ProcessTable, pstat.process_id)
        assert process.last_status == ProcessStatus.AWAITING_BRANCHES
        assert not can_be_resumed(process.last_status)
        fork_step_id = task.delay.call_args_list[0].args[1]
        fork_step = db.session.get_one(ProcessStepTable, fork_step_id)
        assert fork_step.status == StepStatus.WAITING
        assert fork_step.branches_completed == 0

        # One branch commits its Done row; its worker dies before the join.
        _make_branch_result(fork_step, branch_index=0, status=StepStatus.SUCCESS)

        # Nothing resolves the fork row, so the process keeps awaiting its branches.
        db.session.expire_all()
        process = db.session.get_one(ProcessTable, pstat.process_id)
        assert process.last_status == ProcessStatus.AWAITING_BRANCHES
        assert not can_be_resumed(process.last_status)
        fork_step = db.session.get_one(ProcessStepTable, fork_step_id)
        assert fork_step.status == StepStatus.WAITING
        assert fork_step.branches_completed == 0

        # The fork row is not resolved, so the parallel step is not done and a recovered process still offers it.
        loaded_pstat = load_process(process)
        assert [s.name for s in loaded_pstat.log] == ["Worker crash group", "Done"]


def test_send_failure_then_retry_runs_the_parallel_step():
    """A broker that cannot take the first branch task fails the step, and a retry runs the parallel step again.

    The fork row and its Start rows are committed before the branch tasks are sent, so the retry finds them. The fork
    row stays `waiting`: no join resolves it and the step does not fail it. The parallel step is therefore not done,
    and the retry offers it again. The earlier fork has no branch to inherit, so the retry sends every branch again.

    The failing step rolls back the session it runs in. This test therefore uses the connection pool of the engine,
    where that session is not the one the process was created in.
    """

    # given
    broker_down = MagicMock()
    broker_down.delay.side_effect = ConnectionError("broker down")

    @workflow()
    def send_failure_wf():
        return init >> parallel("Send group", begin >> branch_a_step1, begin >> branch_b_step1) >> done

    with WorkflowInstanceForTests(send_failure_wf, "send_failure_wf"):
        # when: the broker is down
        with (
            patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
            patch("orchestrator.core.services.tasks.get_celery_task", return_value=broker_down),
        ):
            pstat = create_process("send_failure_wf", [{}])
            result = runwf(pstat, partial(safe_logstep))

        # then: the step failed and the fork row is not done
        assert result.isfailed()
        db.session.expire_all()
        process = db.session.get_one(ProcessTable, pstat.process_id)
        assert process.last_status == ProcessStatus.FAILED
        (first_fork,) = get_forks_of_group(pstat.process_id, "Send group")
        assert first_fork.status == StepStatus.WAITING
        assert first_fork.branches_completed == 0
        assert [s.name for s in load_process(process).log] == ["Send group", "Done"]

        # when: the user retries and the broker takes the tasks again
        retry = resume_on_worker(pstat.process_id)

        # then: the parallel step ran again and sent both branches of a new fork row
        assert_complete(retry.result)
        first_fork_id = first_fork.step_id
        db.session.expire_all()
        new_forks = [
            fork for fork in get_forks_of_group(pstat.process_id, "Send group") if fork.step_id != first_fork_id
        ]
        assert len(new_forks) == 1
        new_fork_id = new_forks[0].step_id
        assert sorted(args[1:3] for args in retry.dispatched) == [(new_fork_id, 0), (new_fork_id, 1)]
        # The first fork row is left as it was.
        assert db.session.get_one(ProcessStepTable, first_fork_id).status == StepStatus.WAITING


# --- Test: a branch of a failed fork that never ran a step ---


def test_retry_does_not_inherit_a_branch_that_only_got_its_start_row():
    """A branch of a failed fork with no step row after its Start row is not a success to inherit.

    Its Start row has status `success`, like every Start row, but the branch never ran. The retry gives it a new
    Start row and sends it again, together with the branch that failed.
    """

    # given
    @workflow()
    def start_only_wf():
        return init >> parallel("Start only group", begin >> branch_a_step1, begin >> branch_b_step1) >> done

    with WorkflowInstanceForTests(start_only_wf, "start_only_wf"):
        pstat = create_process("start_only_wf", [{}])
        state = pstat.state.unwrap()
        failed_fork = _make_fork_step(pstat.process_id, "Start only group", branch_count=2, state=state)
        # Branch 1 ran and failed. Branch 0 only got its Start row.
        _make_branch_result(fork_step=failed_fork, branch_index=1, status=StepStatus.FAILED, state={"error": "boom"})
        db.session.execute(
            update(ProcessStepTable)
            .where(ProcessStepTable.step_id == failed_fork.step_id)
            .values(status=StepStatus.FAILED)
        )
        db.session.commit()
        start_row_ids = {rel.child_step_id for rel in get_relations(failed_fork.step_id)}

        # when
        retry_fork_id = create_fork_step(
            process_id=pstat.process_id,
            name="Start only group",
            branch_kind=BranchKind.PARALLEL,
            initial_state=state,
            item_seeds=None,
            n_branches=2,
            current_user=SYSTEM_USER,
        )

        # then
        db.session.expire_all()
        retry_fork = db.session.get_one(ProcessStepTable, retry_fork_id)
        assert retry_fork.branches_completed == 0
        assert retry_fork.status == StepStatus.WAITING
        assert pending_branch_indices(retry_fork_id, 2) == [0, 1]
        # Both branches start over: no row of the failed fork is reused.
        assert {rel.child_step_id for rel in get_relations(retry_fork_id)}.isdisjoint(start_row_ids)
        assert db.session.get_one(ProcessTable, pstat.process_id).last_status == ProcessStatus.AWAITING_BRANCHES


# --- Tests: the Done row, the finished check and the idempotent join ---
#
# A branch ends with a Done row, or on its failed row. The join counts the branches that are done or failed from
# their rows, under the lock of the fork row, so a branch task that is delivered twice cannot finish the group early.


def _run_branch_of(pstat, fork_step: ProcessStepTable, branch_index: int) -> None:
    """Run one branch task for ``fork_step`` as its worker would."""
    run_branch(
        process_id=pstat.process_id,
        branch_index=branch_index,
        fork_step_id=fork_step.step_id,
        current_user=SYSTEM_USER,
    )
    db.session.expire_all()


def test_branch_writes_a_done_row_after_its_last_step():
    """A branch ends with a Done row that holds its final state, after the rows of its steps."""
    with _forked_process("worker_done_row_wf") as (pstat, fork_step, _):
        # given

        # when
        _run_branch_of(pstat, fork_step, 0)

        # then
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [(row.name, row.status) for row in rows] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, branch_a_step1.name), StepStatus.SUCCESS),
            (branch_step_name(0, "Done"), StepStatus.COMPLETE),
        ]
        assert rows[-1].state["a1"] == "done"
        assert rows[-1].state == rows[-2].state


def test_redelivered_finished_branch_does_nothing_and_cannot_complete_the_group_early():
    """A branch task delivered again after its branch finished writes no row and counts the branch once.

    The same branch delivered twice never stands in for a branch that has not run: the fork stays waiting with the
    pre-parallel state, until the other branch finishes and the process continues once.
    """
    with _forked_process("worker_redelivered_wf") as (pstat, fork_step, resume_calls):
        # given
        initial_state = pstat.state.unwrap()
        _run_branch_of(pstat, fork_step, 0)
        rows_before = [row.step_id for row in get_branch_rows(fork_step.step_id, 0)]

        # when
        _run_branch_of(pstat, fork_step, 0)

        # then
        assert [row.step_id for row in get_branch_rows(fork_step.step_id, 0)] == rows_before
        fork_row = db.session.get_one(ProcessStepTable, fork_step.step_id)
        assert (fork_row.status, fork_row.branches_completed) == (StepStatus.WAITING, 1)
        assert fork_row.state == {**initial_state, "process_id": str(pstat.process_id)}
        assert resume_calls.process_ids == []

        # when the other branch finishes
        _run_branch_of(pstat, fork_step, 1)

        # then the group completes and the process continues once
        fork_row = db.session.get_one(ProcessStepTable, fork_step.step_id)
        assert (fork_row.status, fork_row.branches_completed) == (StepStatus.SUCCESS, 2)
        assert resume_calls.process_ids == [pstat.process_id]


@pytest.mark.parametrize(
    ("failing_group", "outcome_calls"),
    [
        # The resumes, the outcomes recorded and the statuses set: a success hands the process over as resumed.
        pytest.param(False, (1, 0, 1), id="success"),
        pytest.param(True, (0, 1, 0), id="failure"),
    ],
)
def test_redelivery_after_the_fork_resolved_does_nothing(failing_group: bool, outcome_calls: tuple[int, int, int]):
    """A branch task that comes in after the group resolved neither resumes the parent nor records the outcome again."""
    wf = workflow()(
        lambda: (
            init
            >> parallel(
                "Resolved group",
                begin >> (failing_branch_step if failing_group else branch_a_step1),
                begin >> branch_b_step1,
            )
            >> done
        )
    )
    with (
        _worker_branch_environment("worker_resolved_wf", wf=wf) as resume_calls,
        patch("orchestrator.core.beta.parallel.executor.record_step_outcome") as record_outcome,
        patch("orchestrator.core.beta.parallel.executor.set_process_status") as set_status,
    ):
        # given
        pstat = create_process("worker_resolved_wf", [{}])
        fork_step = _make_fork_step(pstat.process_id, "Resolved group", 2, pstat.state.unwrap())
        _run_branch_of(pstat, fork_step, 0)
        _run_branch_of(pstat, fork_step, 1)
        assert (len(resume_calls.process_ids), record_outcome.call_count, set_status.call_count) == outcome_calls
        rows_before = [
            row.step_id for branch_index in (0, 1) for row in get_branch_rows(fork_step.step_id, branch_index)
        ]

        # when
        _run_branch_of(pstat, fork_step, 0)
        _run_branch_of(pstat, fork_step, 1)

        # then
        assert (len(resume_calls.process_ids), record_outcome.call_count, set_status.call_count) == outcome_calls
        assert rows_before == [
            row.step_id for branch_index in (0, 1) for row in get_branch_rows(fork_step.step_id, branch_index)
        ]
        assert db.session.get_one(ProcessStepTable, fork_step.step_id).branches_completed == 2


def test_second_join_of_a_group_with_a_waiting_branch_records_no_second_outcome():
    """A branch that returned Waiting fails the group once: the second join finds the fork resolved and does nothing.

    The branch row has the status `waiting`, which the join counts as failed. The fork row therefore resolves to
    `failed`, and the guard "the fork row is still waiting" holds for the first join only.
    """
    wf = workflow()(
        lambda: init >> parallel("Waiting group", begin >> waiting_branch_step, begin >> branch_b_step1) >> done
    )
    with (
        _worker_branch_environment("worker_waiting_twice_wf", wf=wf) as resume_calls,
        patch("orchestrator.core.beta.parallel.executor.record_step_outcome", wraps=record_step_outcome) as record,
    ):
        # given
        pstat = create_process("worker_waiting_twice_wf", [{}])
        fork_step = _make_fork_step(pstat.process_id, "Waiting group", 2, pstat.state.unwrap())
        _run_branch_of(pstat, fork_step, 0)
        _run_branch_of(pstat, fork_step, 1)
        assert record.call_count == 1

        # when: the task of a branch is delivered again, so the join runs a second time
        _run_branch_of(pstat, fork_step, 1)

        # then
        assert record.call_count == 1
        _assert_fork(fork_step, StepStatus.FAILED, 2)
        assert db.session.get_one(ProcessTable, pstat.process_id).last_status == ProcessStatus.FAILED
        assert resume_calls.process_ids == []


def test_join_writes_the_parent_state_not_a_branch_state():
    """The resolved fork row keeps the state of the parent: no item or branch key of the branch that joined last."""
    wf = workflow()(lambda: init >> map_parallel("Item group", "items", begin >> branch_a_step1) >> done)
    with _worker_branch_environment("worker_parent_state_wf", wf=wf):
        # given
        pstat = create_process("worker_parent_state_wf", [{}])
        parent_state = {**pstat.state.unwrap(), "items": ["x", "y"]}
        fork_step_id = create_fork_step(
            process_id=pstat.process_id,
            name="Item group",
            branch_kind=BranchKind.MAP_PARALLEL,
            initial_state=parent_state,
            item_seeds=[{"item": "x", "item_index": 0}, {"item": "y", "item_index": 1}],
            n_branches=2,
            current_user=SYSTEM_USER,
        )
        fork_step = db.session.get_one(ProcessStepTable, fork_step_id)
        state_at_creation = fork_step.state

        # when
        _run_branch_of(pstat, fork_step, 0)
        _run_branch_of(pstat, fork_step, 1)

        # then
        fork_step = db.session.get_one(ProcessStepTable, fork_step_id)
        assert fork_step.status == StepStatus.SUCCESS
        assert fork_step.state == state_at_creation
        assert {"item", "item_index", "a1"}.isdisjoint(fork_step.state)


def _unserializable_step(name: str):
    """Return a step whose state cannot be written to the database."""
    return make_step_function(lambda state: Success({**state, "unwritable": object()}), name)


@contextmanager
def commits_that_fail(row_name: str, failures: int, lose_acknowledgement: bool = False) -> Iterator[list[str]]:
    """Make the commit of the transaction that writes the row ``row_name`` fail ``failures`` times.

    Only the commit that a branch step's log transaction ends with fails: the row is in that transaction, flushed by the
    logger, and not committed yet. With ``lose_acknowledgement`` the commit succeeds first and the failure is raised
    after it, as when the connection drops before the worker gets the acknowledgement. Yields the failures that were
    raised.
    """
    with failing_commit(
        lambda session: bool(session.scalar(select(func.count()).where(ProcessStepTable.name == row_name))),
        row_name,
        failures=failures,
        lose_acknowledgement=lose_acknowledgement,
    ) as raised:
        yield raised


def _unwritable_workflow() -> Workflow:
    """Return a workflow whose first branch has a step whose state cannot be written to the database."""
    return workflow()(
        lambda: (
            init
            >> parallel("Worker join group", begin >> _unserializable_step("Unwritable"), begin >> branch_b_step1)
            >> done
        )
    )


@contextmanager
def error_state_that_cannot_be_written() -> Iterator[list[str]]:
    """Make the failure row of a step as unwritable as the step row was, so that the second attempt fails too."""
    with patch("orchestrator.core.beta.parallel.branching.error_state_to_dict", return_value={"error": object()}):
        yield []


_START_AND_A1 = [
    (branch_step_name(0, "Start"), StepStatus.SUCCESS),
    (branch_step_name(0, branch_a_step1.name), StepStatus.SUCCESS),
]


@pytest.mark.parametrize(
    ("wf", "failing_writes", "expected_failures", "expected_rows"),
    [
        pytest.param(
            None,
            lambda: commits_that_fail(branch_step_name(0, branch_a_step1.name), failures=1),
            1,
            [_START_AND_A1[0], (branch_step_name(0, branch_a_step1.name), StepStatus.FAILED)],
            id="step-row",
        ),
        pytest.param(
            None,
            lambda: commits_that_fail(branch_step_name(0, "Done"), failures=1),
            1,
            [*_START_AND_A1, (branch_step_name(0, "Done"), StepStatus.FAILED)],
            id="done-row",
        ),
        pytest.param(
            _unwritable_workflow(),
            lambda: nullcontext([]),
            0,
            [_START_AND_A1[0], (branch_step_name(0, "Unwritable"), StepStatus.FAILED)],
            id="flush",
        ),
    ],
)
def test_branch_whose_row_cannot_be_written_gets_a_failed_row_that_ends_and_joins_it(
    wf, failing_writes, expected_failures, expected_rows
):
    """A row that fails to write is written again, once and in a new transaction, as a failure that ends the branch.

    The flushes of the logger are fine in the commit cases; the commit that ends the log transaction of the row fails.
    The branch rolls back, writes the failed row, and joins as a failed branch, so the group fails.
    """
    with _forked_process("worker_write_fails_wf", wf=wf) as (pstat, fork_step, resume_calls):
        # given
        _run_branch_of(pstat, fork_step, 1)

        # when
        with failing_writes() as raised:
            _run_branch_of(pstat, fork_step, 0)

        # then
        assert len(raised) == expected_failures
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [(row.name, row.status) for row in rows] == expected_rows
        if expected_failures:
            assert "connection lost while committing" in rows[-1].state["error"]
        _assert_fork(fork_step, StepStatus.FAILED, 2)
        assert resume_calls.process_ids == []


@pytest.mark.parametrize(
    ("wf", "failing_writes", "expected_failures", "expected_rows", "expected_progress"),
    [
        pytest.param(
            None,
            lambda: commits_that_fail(branch_step_name(0, branch_a_step1.name), failures=2),
            2,
            [branch_step_name(0, "Start")],
            BranchProgress.PENDING,
            id="step-row",
        ),
        pytest.param(
            None,
            lambda: commits_that_fail(branch_step_name(0, "Done"), failures=2),
            2,
            [_START_AND_A1[0][0], _START_AND_A1[1][0]],
            BranchProgress.RUNNING,
            id="done-row",
        ),
        pytest.param(
            _unwritable_workflow(),
            error_state_that_cannot_be_written,
            0,
            [branch_step_name(0, "Start")],
            BranchProgress.PENDING,
            id="flush",
        ),
    ],
)
def test_branch_whose_failure_row_cannot_be_written_either_stays_at_its_last_durable_position(
    wf, failing_writes, expected_failures, expected_rows, expected_progress
):
    """When the second attempt to write fails too, the branch logs it, writes nothing more and does not join.

    No join ran: the fork row is untouched, whatever the count of finished branches would have been.
    """
    with _forked_process("worker_write_fails_twice_wf", wf=wf) as (pstat, fork_step, resume_calls):
        # when
        with failing_writes() as raised, patch("orchestrator.core.beta.parallel.executor._join") as join:
            _run_branch_of(pstat, fork_step, 0)

        # then
        assert len(raised) == expected_failures
        join.assert_not_called()
        assert [row.name for row in get_branch_rows(fork_step.step_id, 0)] == expected_rows
        assert branch_progress(fork_step.step_id)[0][0] is expected_progress
        _assert_fork(fork_step, StepStatus.WAITING, 0)
        assert resume_calls.process_ids == []


def test_branch_step_writes_no_commit_warning():
    """The step logger of a branch leaves the commit to the transaction of the step: nothing tries to commit twice."""
    with _forked_process("worker_commit_warning_wf") as (pstat, fork_step, _):
        # given

        # when
        with capture_logs() as logs:
            _run_branch_of(pstat, fork_step, 0)

        # then
        assert [log for log in logs if "tried to issue a `COMMIT`" in log["event"]] == []


def test_redelivered_unfinished_branch_continues_after_its_last_step():
    """A branch that a worker left after its first step continues with the second step, from the state it left."""
    calls: list[str] = []

    @step("First of three")
    def first_of_three():
        calls.append("first")
        return {"first": True}

    @step("Second of three")
    def second_of_three(first):
        calls.append("second")
        return {"second": first}

    @step("Third of three")
    def third_of_three(second):
        calls.append("third")
        return {"third": second}

    wf = workflow()(
        lambda: (
            init
            >> parallel(
                "Three steps", begin >> first_of_three >> second_of_three >> third_of_three, begin >> branch_b_step1
            )
            >> done
        )
    )
    with _worker_branch_environment("worker_continue_wf", wf=wf):
        # given: the worker wrote the Start row and the row of the first step, then died
        pstat = create_process("worker_continue_wf", [{}])
        state = pstat.state.unwrap()
        fork_step = _make_fork_step(pstat.process_id, "Three steps", 2, state)
        _make_branch_row(fork_step, 0, StepStatus.SUCCESS, "First of three", state | {"first": True})

        # when
        _run_branch_of(pstat, fork_step, 0)

        # then
        assert calls == ["second", "third"]
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [row.name for row in rows] == [
            branch_step_name(0, name)
            for name in ("Start", "First of three", "Second of three", "Third of three", "Done")
        ]
        assert rows[-1].status == StepStatus.COMPLETE
        assert rows[-1].state["third"] is True
        assert rows[-1].state == rows[-2].state


def test_redelivery_after_the_last_step_writes_the_done_row_with_the_state_of_that_step():
    """A branch that a worker left after its last step only gets its Done row, with exactly the state of that step."""
    with _worker_branch_environment("worker_last_step_wf") as resume_calls:
        # given: the worker wrote the Start row and the row of the only step, then died before the Done row
        pstat = create_process("worker_last_step_wf", [{}])
        state = pstat.state.unwrap()
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", 2, state)
        last_state = state | {"a1": "done"}
        _make_branch_row(fork_step, 0, StepStatus.SUCCESS, branch_a_step1.name, last_state)

        # when
        _run_branch_of(pstat, fork_step, 0)

        # then
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [row.name for row in rows] == [
            branch_step_name(0, name) for name in ("Start", branch_a_step1.name, "Done")
        ]
        assert rows[-1].state == rows[-2].state
        assert rows[-1].status == StepStatus.COMPLETE
        assert db.session.get_one(ProcessStepTable, fork_step.step_id).branches_completed == 1
        assert resume_calls.process_ids == []


# -- One worker at a time runs a branch --
#
# A branch task takes the advisory lock of its branch before it reads the position of the branch, so a task that is
# delivered while another worker runs the branch runs no step. The lock is released with its connection.

_LOCKED_STEPS = ("Locked first", "Locked second")
_LOCKED_STEP_GROUP = "Locked steps"


def _locked_branch_workflow(
    calls: list[str], during_the_first_step: Callable[[], None] = lambda: None, in_a_step_group: bool = False
):
    """Return a workflow whose branch 0 has two steps that record their calls, and the first of those steps.

    ``during_the_first_step`` is called while the first step runs, so while the worker holds the lock of the branch.
    With ``in_a_step_group`` the two steps are the sub-steps of one step group.
    """

    @step(_LOCKED_STEPS[0])
    def locked_first():
        calls.append("first")
        during_the_first_step()
        return {"first": True}

    @step(_LOCKED_STEPS[1])
    def locked_second(first):
        calls.append("second")
        return {"second": first}

    steps = begin >> locked_first >> locked_second
    branch = begin >> step_group(_LOCKED_STEP_GROUP, steps) if in_a_step_group else steps
    wf = workflow()(lambda: init >> parallel("Locked group", branch, begin >> branch_b_step1) >> done)
    return wf, locked_first


def _locked_branch_names(*step_names: str) -> list[str]:
    return [branch_step_name(0, name) for name in ("Start", *step_names)]


def _branch_names(fork_step_id, branch_index: int = 0) -> list[str]:
    return [row.name for row in get_branch_rows(fork_step_id, branch_index)]


@pytest.mark.parametrize(
    ("locked_branch", "expected_calls", "expected_rows", "expected_completed"),
    [
        pytest.param(0, [], _locked_branch_names(), 0, id="the lock of this branch is taken"),
        pytest.param(
            1, ["first", "second"], _locked_branch_names(*_LOCKED_STEPS, "Done"), 1, id="the lock of another branch"
        ),
    ],
)
def test_branch_task_runs_only_when_no_other_worker_holds_the_lock_of_its_branch(
    locked_branch: int, expected_calls: list[str], expected_rows: list[str], expected_completed: int
):
    """A task that finds the lock of its branch taken runs no step, writes no row and does not join."""
    calls: list[str] = []
    wf, _ = _locked_branch_workflow(calls)
    with _worker_branch_environment("worker_locked_wf", wf=wf) as resume_calls:
        # given: another worker holds the lock of a branch
        pstat = create_process("worker_locked_wf", [{}])
        fork_step = _make_fork_step(pstat.process_id, "Locked group", 2, pstat.state.unwrap())

        # when
        with branch_lock(fork_step.step_id, locked_branch) as lock:
            assert lock is not None
            _run_branch_of(pstat, fork_step, 0)

        # then
        assert calls == expected_calls
        assert _branch_names(fork_step.step_id) == expected_rows
        _assert_fork(fork_step, StepStatus.WAITING, expected_completed)
        assert resume_calls.process_ids == []


def test_branch_task_that_finds_the_lock_taken_leaves_no_open_transaction():
    """A task that does nothing because the lock is taken ends a transaction that an earlier task left open."""
    wf, _ = _locked_branch_workflow([])
    with _worker_branch_environment("worker_lock_taken_wf", wf=wf):
        # given: another worker holds the lock, and the session is in a transaction
        pstat = create_process("worker_lock_taken_wf", [{}])
        fork_step = _make_fork_step(pstat.process_id, "Locked group", 2, pstat.state.unwrap())
        db.session.commit()
        db.session.execute(text("SELECT 1"))
        assert db.session.in_transaction()

        # when
        with branch_lock(fork_step.step_id, 0) as lock:
            assert lock is not None
            _run_branch_of(pstat, fork_step, 0)

        # then
        assert not db.session.in_transaction()


def test_branch_task_delivered_again_while_a_step_of_the_branch_runs_does_nothing():
    """The worker holds the lock of its branch while a step runs: a second delivery then runs no step."""
    calls: list[str] = []
    ids: dict = {}

    def deliver_again() -> None:
        with db.database_scope():
            run_branch(**ids, branch_index=0, current_user=SYSTEM_USER)

    wf, _ = _locked_branch_workflow(calls, during_the_first_step=deliver_again)
    with _worker_branch_environment("worker_delivered_twice_wf", wf=wf):
        # given
        pstat = create_process("worker_delivered_twice_wf", [{}])
        fork_step = _make_fork_step(pstat.process_id, "Locked group", 2, pstat.state.unwrap())
        ids.update(process_id=pstat.process_id, fork_step_id=fork_step.step_id)

        # when: the task is delivered a second time while the first step runs
        with capture_logs() as logs:
            _run_branch_of(pstat, fork_step, 0)

        # then: every step ran once, in the worker that holds the lock
        assert calls == ["first", "second"]
        assert _branch_names(fork_step.step_id) == _locked_branch_names(*_LOCKED_STEPS, "Done")
        assert [log["event"] for log in logs].count("Another worker runs the branch, this task does nothing") == 1
        _assert_fork(fork_step, StepStatus.WAITING, 1)

        # and: the lock is free again
        with branch_lock(fork_step.step_id, 0) as lock:
            assert lock is not None


@pytest.mark.parametrize(
    ("in_a_step_group", "rows_when_the_lock_was_lost", "rows_when_the_branch_ended"),
    [
        pytest.param(
            False,
            _locked_branch_names(_LOCKED_STEPS[0]),
            _locked_branch_names(*_LOCKED_STEPS, "Done"),
            id="before the next step",
        ),
        pytest.param(
            True,
            _locked_branch_names(_LOCKED_STEP_GROUP),
            _locked_branch_names(_LOCKED_STEP_GROUP, "Done"),
            id="before the next sub-step of a step group",
        ),
    ],
)
def test_branch_whose_worker_lost_its_lock_stops_and_is_sent_again(
    in_a_step_group: bool, rows_when_the_lock_was_lost: list[str], rows_when_the_branch_ended: list[str]
):
    """A worker whose lock connection ended runs nothing more, and sends the branch for it to go on under a new lock."""
    calls: list[str] = []
    ended: list[int] = []
    ids: dict = {}
    task = _RecordingTask()

    wf, _ = _locked_branch_workflow(
        calls,
        during_the_first_step=lambda: ended.append(end_the_connection_of_the_branch_lock(ids["fork_step_id"], 0)),
        in_a_step_group=in_a_step_group,
    )
    with (
        _worker_branch_environment("worker_lost_lock_wf", wf=wf),
        patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
    ):
        # given
        pstat = create_process("worker_lost_lock_wf", [{}])
        fork_step = _make_fork_step(pstat.process_id, "Locked group", 2, pstat.state.unwrap())
        ids.update(fork_step_id=fork_step.step_id)

        # when: the database ends the connection that holds the lock while the first step runs
        _run_branch_of(pstat, fork_step, 0)

        # then: the step that was running has its row, and the branch stopped there without a join
        assert ended == [1]
        assert calls == ["first"]
        assert _branch_names(fork_step.step_id) == rows_when_the_lock_was_lost
        _assert_fork(fork_step, StepStatus.WAITING, 0)
        # and: the worker sent the branch again
        assert task.dispatched == [(pstat.process_id, fork_step.step_id, 0, SYSTEM_USER)]

        # when: that task runs
        calls.clear()
        _run_branch_inline(*task.dispatched.pop())
        db.session.expire_all()

        # then: the branch continues after the step that ran, and is not sent again
        assert calls == ["second"]
        assert _branch_names(fork_step.step_id) == rows_when_the_branch_ended
        _assert_fork(fork_step, StepStatus.WAITING, 1)
        assert task.dispatched == []


def test_branch_whose_worker_lost_its_lock_and_cannot_send_leaves_the_branch_without_a_task():
    """A send that fails after the lock was lost raises out of the task, and leaves the branch at its last row."""
    calls: list[str] = []
    ids: dict = {}
    task = MagicMock()
    task.delay.side_effect = OperationalError("SELECT 1", {}, Exception("connection lost"))

    wf, _ = _locked_branch_workflow(
        calls, during_the_first_step=lambda: end_the_connection_of_the_branch_lock(ids["fork_step_id"], 0)
    )
    with (
        _worker_branch_environment("worker_lost_lock_no_send_wf", wf=wf),
        patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
    ):
        # given
        pstat = create_process("worker_lost_lock_no_send_wf", [{}])
        fork_step = _make_fork_step(pstat.process_id, "Locked group", 2, pstat.state.unwrap())
        ids.update(fork_step_id=fork_step.step_id)

        # when: the lock is lost during the first step, and the send of the branch fails
        with pytest.raises(OperationalError):
            _run_branch_of(pstat, fork_step, 0)
        db.session.rollback()

        # then: the branch has the row of the step that ran, and no join happened
        assert task.delay.call_count == 1
        assert calls == ["first"]
        assert _branch_names(fork_step.step_id) == _locked_branch_names(_LOCKED_STEPS[0])
        _assert_fork(fork_step, StepStatus.WAITING, 0)


def test_branch_reads_its_position_after_it_took_the_lock(isolation_level: str):  # noqa: ARG001
    """A transaction that the session of the worker was in before the lock does not decide where the branch goes on.

    The session of a worker outlives its tasks. At `REPEATABLE READ` a transaction from before the lock reads the rows
    of the branch as they were then, without the step that another worker ran since.
    """
    calls: list[str] = []
    wf, locked_first = _locked_branch_workflow(calls)
    with _worker_branch_environment("worker_stale_position_wf", wf=wf):
        # given: the session of this worker is in a transaction that read the branch before any step ran
        pstat = create_process("worker_stale_position_wf", [{}])
        state = pstat.state.unwrap()
        process_id = pstat.process_id
        fork_step_id = _make_fork_step(process_id, "Locked group", 2, state).step_id
        assert branch_position(fork_step_id, 0, StepList()).order_id == 0
        # and: another worker ran the first step and released the lock
        write_rows_as_another_worker(process_id, fork_step_id, [(locked_first, state | {"first": True})])

        # when
        run_branch(process_id=process_id, fork_step_id=fork_step_id, branch_index=0, current_user=SYSTEM_USER)

        # then: the first step does not run again
        assert calls == ["second"]
        assert _branch_names(fork_step_id) == _locked_branch_names(*_LOCKED_STEPS, "Done")


def test_branch_with_a_skipped_last_step_is_done_and_is_not_run_again_on_retry():
    """A branch whose last step was skipped is done: a retry of the group inherits it instead of running it again."""
    calls: list[str] = []
    attempts: list[int] = []

    @step("Runs once")
    def runs_once():
        calls.append("runs once")
        return {"ran": True}

    @step("Skipped at the end")
    def skipped_at_the_end():
        calls.append("skipped")
        return {}

    @step("Fails the first time")
    def fails_the_first_time():
        attempts.append(1)
        if len(attempts) == 1:
            raise ValueError("first attempt fails")
        return {}

    wf = workflow()(
        lambda: (
            init
            >> parallel(
                "Skipped group",
                begin >> runs_once >> conditional(lambda _state: False)(skipped_at_the_end),
                begin >> fails_the_first_time,
            )
            >> done
        )
    )
    with _worker_branch_environment("worker_skipped_last_wf", wf=wf):
        run = run_on_worker("worker_skipped_last_wf")
        assert run.result.isfailed()
        assert calls == ["runs once"]

        # when
        retry = resume_on_worker(run.pstat.process_id)

        # then
        assert_complete(retry.result)
        assert calls == ["runs once"]
        assert [args[2] for args in retry.dispatched] == [1]
        db.session.expire_all()
        first_fork, second_fork = get_forks_of_group(run.pstat.process_id, "Skipped group")
        assert second_fork.branches_completed == 2
        assert get_branch_rows(first_fork.step_id, 0)[-1].status == StepStatus.COMPLETE
        assert [row.step_id for row in get_branch_rows(second_fork.step_id, 0)] == [
            row.step_id for row in get_branch_rows(first_fork.step_id, 0)
        ]


@pytest.mark.parametrize(
    ("branch_rows", "inherited"),
    [
        pytest.param([("Provision", StepStatus.SUCCESS)], False, id="last-step-without-a-done-row"),
        pytest.param([("Provision", StepStatus.SUCCESS), ("Done", StepStatus.COMPLETE)], True, id="done-row"),
        pytest.param([("Provision", StepStatus.FAILED)], False, id="failed-step"),
    ],
)
def test_retry_inherits_only_a_branch_that_has_its_done_row(branch_rows: list, inherited: bool):
    """A branch of a failed fork is inherited when its latest row is its Done row, and not otherwise.

    A branch that ended on a step that succeeded did not finish: its worker died before the Done row.
    """
    wf = workflow()(
        lambda: init >> parallel("Done rows group", begin >> branch_a_step1, begin >> branch_b_step1) >> done
    )
    with _worker_branch_environment("worker_inherit_wf", wf=wf):
        # given
        pstat = create_process("worker_inherit_wf", [{}])
        state = pstat.state.unwrap()
        failed_fork = _make_fork_step(pstat.process_id, "Done rows group", 2, state)
        for step_name, status in branch_rows:
            _make_branch_row(failed_fork, 0, status, step_name, state)
        _make_branch_result(failed_fork, 1, StepStatus.FAILED, {"error": "boom"})
        db.session.execute(
            update(ProcessStepTable)
            .where(ProcessStepTable.step_id == failed_fork.step_id)
            .values(status=StepStatus.FAILED)
        )
        db.session.commit()

        # when
        retry_fork_id = create_fork_step(
            process_id=pstat.process_id,
            name="Done rows group",
            branch_kind=BranchKind.PARALLEL,
            initial_state=state,
            item_seeds=None,
            n_branches=2,
            current_user=SYSTEM_USER,
        )

        # then
        db.session.expire_all()
        assert db.session.get_one(ProcessStepTable, retry_fork_id).branches_completed == int(inherited)
        assert pending_branch_indices(retry_fork_id, 2) == ([1] if inherited else [0, 1])


# --- Tests: failures that are not a lost step row, the Done row, and the error of a failed branch ---


def test_branch_whose_later_step_raises_before_it_is_logged_fails_at_that_step():
    """A step that raises outside its own log transaction fails the branch at that step, not at the step before it.

    The second step returns a `Waiting` whose state is not a dict, so converting its result raises before the logger
    runs. The first step was logged and succeeded: it keeps its success row, and the failed row is the second step's.
    """
    wf = workflow()(
        lambda: (
            init
            >> parallel(
                "Raises early group",
                begin >> branch_a_step1 >> make_step_function(lambda _state: Waiting("branch waiting"), "Waits"),
                begin >> branch_b_step1,
            )
            >> done
        )
    )
    with _forked_process("worker_raises_early_wf", "Raises early group", wf=wf) as (pstat, fork_step, resume_calls):
        # given
        _run_branch_of(pstat, fork_step, 1)

        # when
        _run_branch_of(pstat, fork_step, 0)

        # then
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [(row.name, row.status) for row in rows] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, branch_a_step1.name), StepStatus.SUCCESS),
            (branch_step_name(0, "Waits"), StepStatus.FAILED),
        ]
        assert branch_progress(fork_step.step_id)[0][0] is BranchProgress.FAILED
        _assert_fork(fork_step, StepStatus.FAILED, 2)
        assert resume_calls.process_ids == []


@pytest.mark.parametrize(
    ("error", "failed_reason"),
    [
        pytest.param({"code": "domain error"}, "{'code': 'domain error'}", id="dict-error"),
        pytest.param(["a", "b"], "['a', 'b']", id="list-error"),
        pytest.param(None, "Branch 0 failed", id="no-error"),
        pytest.param("plain message", "plain message", id="string-error"),
        pytest.param(0, "0", id="zero-error"),
        pytest.param(False, "False", id="false-error"),
        pytest.param([], "[]", id="empty-list-error"),
        pytest.param({}, "{}", id="empty-dict-error"),
        pytest.param("", "", id="empty-string-error"),
    ],
)
def test_join_records_an_aborted_branch_whatever_its_error_looks_like(error, failed_reason: str):
    """A branch that ended on `Abort` fails the group, also when its `error` is not a string.

    The process keeps the error as a string, so the failure that is recorded on it is built from the branch row. Only a
    missing error gets a message that names the branch: a falsey error (`0`, `False`, `[]`, `{}`) is kept as it is. The
    fork row keeps the state of the branch as it is, and the join is not rolled back.
    """
    state_of_abort = {} if error is None else {"error": error}
    aborts = make_step_function(lambda state: Abort({**state, **state_of_abort}), "Aborts")
    wf = workflow()(lambda: init >> parallel("Abort group", begin >> aborts, begin >> branch_b_step1) >> done)
    with _forked_process("worker_abort_error_wf", "Abort group", wf=wf) as (pstat, fork_step, resume_calls):
        # given

        # when
        _run_branch_of(pstat, fork_step, 0)
        _run_branch_of(pstat, fork_step, 1)

        # then
        assert get_branch_rows(fork_step.step_id, 0)[-1].status == StepStatus.ABORT
        fork_step = db.session.get_one(ProcessStepTable, fork_step.step_id)
        assert fork_step.status == StepStatus.FAILED
        assert fork_step.branches_completed == 2
        assert fork_step.state.get("error") == error
        process = db.session.get_one(ProcessTable, pstat.process_id)
        assert process.last_status == ProcessStatus.FAILED
        assert process.last_step == "Abort group"
        assert process.failed_reason == failed_reason
        assert resume_calls.process_ids == []


@pytest.mark.parametrize(
    ("steps", "lost_acknowledgement_of", "expected_rows"),
    [
        pytest.param(
            [branch_a_step1, branch_a_step1_cont],
            branch_a_step1.name,
            [branch_a_step1.name, branch_a_step1_cont.name, "Done"],
            id="first-of-two-steps",
        ),
        pytest.param([branch_a_step1], branch_a_step1.name, [branch_a_step1.name, "Done"], id="last-step"),
        pytest.param([branch_a_step1], "Done", [branch_a_step1.name, "Done"], id="done-row"),
    ],
)
def test_branch_whose_commit_was_durable_but_not_acknowledged_continues_without_a_failed_row(
    steps: list, lost_acknowledgement_of: str, expected_rows: list[str]
):
    """A commit that succeeded and then raised leaves the row of the step in place: that step did not fail.

    The attempted step is the one this invocation ran, and the rows only say what recovery is needed. Here its row is
    durable, so no failed row is written for it, and above all none for the step after it, which never ran. The
    branch continues after the step, and a branch whose last row was lost this way still ends and joins.
    """
    wf = workflow()(
        lambda: (
            init
            >> parallel("Acknowledged group", reduce(lambda acc, s: acc >> s, steps, begin), begin >> branch_b_step1)
            >> done
        )
    )
    with _forked_process("worker_acknowledged_wf", "Acknowledged group", wf=wf) as (pstat, fork_step, resume_calls):
        # given
        _run_branch_of(pstat, fork_step, 1)

        # when
        with commits_that_fail(
            branch_step_name(0, lost_acknowledgement_of), failures=1, lose_acknowledgement=True
        ) as raised:
            _run_branch_of(pstat, fork_step, 0)

        # then
        assert len(raised) == 1
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [row.name for row in rows] == [branch_step_name(0, name) for name in ["Start", *expected_rows]]
        assert all(row.status != StepStatus.FAILED for row in rows)
        assert branch_progress(fork_step.step_id)[0][0] is BranchProgress.DONE
        _assert_fork(fork_step, StepStatus.SUCCESS, 2)
        assert resume_calls.process_ids == [pstat.process_id]


def write_rows_as_another_worker(process_id, fork_step_id, rows: list[tuple]) -> None:
    """Commit ``rows``, ``(step, state)`` pairs, as another worker that runs branch 0 as well.

    The rows go through the real step logger of a branch, after the latest row of the branch, in a database scope of
    their own. The ids are plain values: reading them from an expired row would start a transaction in the session of
    this worker.
    """
    with db.database_scope(), transactional(db, structlog.get_logger()):
        latest_order_id = branch_position(fork_step_id, 0, StepList()).order_id
        dblogstep = make_branch_dblogstep(process_id, fork_step_id, 0, SYSTEM_USER, latest_order_id)
        for step_, state in rows:
            dblogstep(step_, Success(state))


@contextmanager
def another_worker_writes_rows(
    fork_step: ProcessStepTable, rows: list[tuple], failures: list, after_the_read: bool = False
) -> Iterator[None]:
    """Let another worker that runs branch 0 as well commit ``rows`` while this invocation recovers from a failure.

    The rows are written once, see :func:`write_rows_as_another_worker`, when the recovery reads the position of the
    branch, once ``failures`` has an entry: before that read, or with ``after_the_read`` just after it, so the recovery
    acts on a position that is out of date.
    """
    rows_to_write = list(rows)
    process_id, fork_step_id = fork_step.process_id, fork_step.step_id

    def write_rows() -> None:
        write_rows_as_another_worker(process_id, fork_step_id, rows_to_write)
        rows_to_write.clear()

    def read_position(fork_step_id, branch_index, branch):
        if not failures or not rows_to_write:
            return branch_position(fork_step_id, branch_index, branch)
        if not after_the_read:
            write_rows()
        position = branch_position(fork_step_id, branch_index, branch)
        if after_the_read:
            write_rows()
        return position

    with patch("orchestrator.core.beta.parallel.executor.branch_position", read_position):
        yield


@contextmanager
def results_that_fail_to_log(failures: int) -> Iterator[list[str]]:
    """Make converting the result of a step raise ``failures`` times, after the step ran and before its row is logged.

    Yields the failures that were raised.
    """
    raised: list[str] = []

    def log_mutations(_old_state):
        def raise_once(_new_state):
            if len(raised) < failures:
                raised.append("result")
                raise ValueError("result could not be logged")

        return raise_once

    with patch("orchestrator.core.workflow.log_mutations", log_mutations):
        yield raised


def test_branch_whose_step_row_another_worker_wrote_first_gets_no_failed_row_after_it(isolation_level: str):
    """A failure is written only at the position the recovery read: a row that another worker wrote first decides.

    The commit of the step fails and is not durable, so the recovery finds no row for the step. Right after that read,
    another worker that runs the same branch commits the row of the step. The failed row would follow that success, so
    it is not written: the branch goes on after the row of the other worker, ends with its Done row and joins. At
    `REPEATABLE READ` the recovery cannot see that row after its read, so the database refuses the failed row.
    """
    with _forked_process("worker_written_first_wf") as (pstat, fork_step, resume_calls):
        # given
        state = pstat.state.unwrap()
        _run_branch_of(pstat, fork_step, 1)
        step_state = state | {"a1": "done"}

        # when
        with (
            commits_that_fail(branch_step_name(0, branch_a_step1.name), failures=1) as raised,
            another_worker_writes_rows(fork_step, [(branch_a_step1, step_state)], raised, after_the_read=True),
        ):
            _run_branch_of(pstat, fork_step, 0)

        # then
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [(row.name, row.status) for row in rows] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, branch_a_step1.name), StepStatus.SUCCESS),
            (branch_step_name(0, "Done"), StepStatus.COMPLETE),
        ]
        assert rows[-1].state == rows[-2].state
        assert rows[-1].state["a1"] == "done"
        assert [rel.order_id for rel in get_relations(fork_step.step_id) if rel.branch_index == 0] == [0, 1, 2]
        _assert_fork(fork_step, StepStatus.SUCCESS, 2)
        assert resume_calls.process_ids == [pstat.process_id]


@pytest.mark.parametrize(
    "first_write_lost",
    [
        pytest.param(partial(commits_that_fail, branch_step_name(0, branch_a_step1.name), 1), id="commit-failed"),
        pytest.param(partial(results_that_fail_to_log, 1), id="raised-before-the-logger"),
    ],
)
def test_branch_that_another_worker_moved_on_writes_its_done_row_after_the_rows_of_that_worker(
    first_write_lost, isolation_level: str
):
    """The recovery continues after the rows another worker wrote, and writes its next row after them.

    The first step of this invocation leaves no row. Before the recovery reads the position, another worker that runs
    the same branch commits the rows of both steps. The branch goes on after them: its Done row is its latest row, so
    the branch is done and the group resolves.
    """
    wf = workflow()(
        lambda: (
            init
            >> parallel("Moved on group", begin >> branch_a_step1 >> branch_a_step1_cont, begin >> branch_b_step1)
            >> done
        )
    )
    with _forked_process("worker_moved_on_wf", "Moved on group", wf=wf) as (pstat, fork_step, resume_calls):
        # given
        state = pstat.state.unwrap()
        _run_branch_of(pstat, fork_step, 1)
        rows_of_other_worker = [
            (branch_a_step1, state | {"a1": "done"}),
            (branch_a_step1_cont, state | {"a1": "done", "a2": "done_continued"}),
        ]

        # when
        with (
            first_write_lost() as raised,
            another_worker_writes_rows(fork_step, rows_of_other_worker, raised),
        ):
            _run_branch_of(pstat, fork_step, 0)

        # then
        assert len(raised) == 1
        relations = [rel for rel in get_relations(fork_step.step_id) if rel.branch_index == 0]
        assert [rel.order_id for rel in relations] == [0, 1, 2, 3]
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [(row.name, row.status) for row in rows] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, branch_a_step1.name), StepStatus.SUCCESS),
            (branch_step_name(0, branch_a_step1_cont.name), StepStatus.SUCCESS),
            (branch_step_name(0, "Done"), StepStatus.COMPLETE),
        ]
        assert rows[-1].state == rows[-2].state
        assert rows[-1].state["a2"] == "done_continued"
        assert branch_progress(fork_step.step_id)[0][0] is BranchProgress.DONE
        _assert_fork(fork_step, StepStatus.SUCCESS, 2)
        assert resume_calls.process_ids == [pstat.process_id]


def test_branch_whose_step_row_another_worker_wrote_while_the_step_ran_writes_no_second_row(isolation_level: str):
    """A step row is written only after the row this invocation expects: a row of another worker decides instead.

    While this invocation runs the step, another worker that runs the same branch commits the row of that step. The
    row of this invocation is refused, and the branch goes on after the row of the other worker. That is expected when
    two workers run one branch, so it is not logged as a failure.
    """
    fork_steps: list[ProcessStepTable] = []
    fork_step_ids: list = []

    @step("Overtaken")
    def overtaken(process_id):
        write_rows_as_another_worker(
            process_id, fork_step_ids[0], [(overtaken, {"process_id": process_id, "by": "other"})]
        )
        return {"by": "this"}

    wf = workflow()(lambda: init >> parallel("Overtaken group", begin >> overtaken, begin >> branch_b_step1) >> done)
    with _worker_branch_environment("worker_overtaken_wf", wf=wf) as resume_calls:
        # given
        pstat = create_process("worker_overtaken_wf", [{}])
        fork_steps.append(_make_fork_step(pstat.process_id, "Overtaken group", 2, pstat.state.unwrap()))
        fork_step_ids.append(fork_steps[0].step_id)
        _run_branch_of(pstat, fork_steps[0], 1)

        # when
        with capture_logs() as logs:
            _run_branch_of(pstat, fork_steps[0], 0)

        # then
        assert [
            log["log_level"] for log in logs if log["event"] == "Another worker wrote a row of the branch first"
        ] == ["info"]
        assert [log for log in logs if log["log_level"] == "error"] == []
        rows = get_branch_rows(fork_steps[0].step_id, 0)
        assert [(row.name, row.status) for row in rows] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, "Overtaken"), StepStatus.SUCCESS),
            (branch_step_name(0, "Done"), StepStatus.COMPLETE),
        ]
        assert rows[-1].state["by"] == "other"
        assert [rel.order_id for rel in get_relations(fork_steps[0].step_id) if rel.branch_index == 0] == [0, 1, 2]
        assert db.session.get_one(ProcessStepTable, fork_steps[0].step_id).status == StepStatus.SUCCESS
        assert resume_calls.process_ids == [pstat.process_id]


def test_branches_of_one_fork_write_their_rows_without_waiting_for_each_other():
    """A branch writes its row while another branch of the same fork has written a row it has not committed yet.

    The transaction of branch 1 gives up when it has to wait for a lock, so it fails when the branches share one.
    """
    with _forked_process("worker_no_waiting_wf") as (pstat, fork_step, _):
        # given
        state = pstat.state.unwrap()

        def write_row(branch_index: int, step_) -> None:
            latest_order_id = branch_position(fork_step.step_id, branch_index, StepList()).order_id
            make_branch_dblogstep(pstat.process_id, fork_step.step_id, branch_index, SYSTEM_USER, latest_order_id)(
                step_, Success(state)
            )

        # when: branch 0 holds its uncommitted row while branch 1 writes and commits its own
        with db.database_scope(), transactional(db, structlog.get_logger()):
            write_row(0, branch_a_step1)
            with db.database_scope(), transactional(db, structlog.get_logger()):
                db.session.execute(text("SET LOCAL lock_timeout = '1s'"))
                write_row(1, branch_b_step1)

        # then
        db.session.expire_all()
        assert [row.name for row in get_branch_rows(fork_step.step_id, 0)][-1] == branch_step_name(
            0, branch_a_step1.name
        )
        assert [row.name for row in get_branch_rows(fork_step.step_id, 1)][-1] == branch_step_name(
            1, branch_b_step1.name
        )


def test_branch_whose_step_returns_complete_is_done_without_running_the_steps_after_it():
    """A step that returns `Complete` ends its branch as done, through its own row; the steps after it do not run."""
    ran: list[str] = []
    completes = make_step_function(lambda state: Complete(state), "Completes")

    @step("After complete")
    def after_complete():
        ran.append("after")
        return {}

    wf = workflow()(
        lambda: (
            init >> parallel("Complete group", begin >> completes >> after_complete, begin >> branch_b_step1) >> done
        )
    )
    with _forked_process("worker_complete_wf", "Complete group", wf=wf) as (pstat, fork_step, _):
        # given

        # when
        _run_branch_of(pstat, fork_step, 0)

        # then
        assert ran == []
        assert [row.name for row in get_branch_rows(fork_step.step_id, 0)] == [
            branch_step_name(0, "Start"),
            branch_step_name(0, "Completes"),
        ]
        assert branch_progress(fork_step.step_id)[0][0] is BranchProgress.DONE


# --- Tests: the parent and the join decide under the fork row lock ---
#
# The last branch can join before the parent has saved its Waiting result. Both sides then decide under the lock of the
# fork row: the join resolves the fork row and leaves the continuation to the parent, which finds the fork row resolved
# and continues in the same run. When the parent saved first, the join continues. Either way the workflow continues
# once.


def test_creating_the_fork_leaves_the_process_status_to_the_parents_save():
    """Only the parent's save makes the process await its branches, so creating the fork leaves the status alone.

    Until then the process is running, a status that no resume accepts, and a join does not continue the workflow.
    """
    with _worker_branch_environment("worker_fork_status_wf"):
        pstat = create_process("worker_fork_status_wf", [{}])
        db.session.execute(
            update(ProcessTable)
            .where(ProcessTable.process_id == pstat.process_id)
            .values(last_status=ProcessStatus.RUNNING)
        )
        db.session.commit()

        # when
        create_fork_step(
            process_id=pstat.process_id,
            name="Worker join group",
            branch_kind=BranchKind.PARALLEL,
            initial_state=pstat.state.unwrap(),
            item_seeds=None,
            n_branches=2,
            current_user=SYSTEM_USER,
        )

        # then
        db.session.expire_all()
        process = db.session.get_one(ProcessTable, pstat.process_id)
        assert process.last_status == ProcessStatus.RUNNING
        assert not can_be_resumed(process.last_status)


@pytest.mark.parametrize(
    ("join_first", "resumes"),
    [
        pytest.param(True, 0, id="join-before-the-parent-save"),
        pytest.param(False, 1, id="join-after-the-parent-save"),
    ],
)
def test_the_step_after_the_group_runs_once_whichever_side_comes_last(join_first: bool, resumes: int):
    """The step after the group runs once, with the state from before the group, whether the join or the parent is last.

    When the join comes first, the parent continues in the run that dispatched the branches and nothing is resumed.
    When the parent comes first, the join resumes the process once, and that resume is accepted.
    """
    seen: list[object] = []

    @step("After the group")
    def after_the_group(before: bool) -> dict:
        seen.append(before)
        return {}

    wf = workflow()(
        lambda: (
            init
            >> seq_before
            >> parallel("Race group", begin >> branch_a_step1, begin >> branch_b_step1)
            >> after_the_group
            >> done
        )
    )
    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name, before_parent_save=join_before_parent_save if join_first else None)

        # then
        assert_complete(run.result)
        assert seen == [True]
        assert len(run.resume_calls) == resumes
        assert [s.name for s, _ in run.step_log] == [
            "Start",
            "Sequential Before",
            "Race group",
            "After the group",
            "Done",
        ]
        db.session.expire_all()
        fork_step = get_forks_of_group(run.pstat.process_id, "Race group")
        assert [(fork.status, fork.branches_completed) for fork in fork_step] == [(StepStatus.SUCCESS, 2)]
        assert db.session.get_one(ProcessTable, run.pstat.process_id).last_status == ProcessStatus.COMPLETED


_ABORT_WITH_DICT_ERROR = make_step_function(lambda state: Abort({**state, "error": {"code": "domain error"}}), "Aborts")


@pytest.mark.parametrize(
    ("failing_step", "error"),
    [
        pytest.param(failing_branch_step, "Branch failed", id="step-raises"),
        pytest.param(_ABORT_WITH_DICT_ERROR, {"code": "domain error"}, id="abort-with-an-error-that-is-no-string"),
    ],
)
def test_failed_group_before_parent_save_records_failure_once(failing_step, error) -> None:
    """A group that fails before the parent saved fails the process, with the error of the branch as a string.

    The join only resolves the fork row. The parent finds it failed and takes the failure as the result of its step,
    so the process gets the outcome once and nothing is resumed or continued. The error that is no string can not
    crash the update of the process.
    """
    ran: list[str] = []

    @step("After the group")
    def after_the_group() -> dict:
        ran.append("after")
        return {}

    wf = workflow()(
        lambda: (
            init >> parallel("Failing race group", begin >> failing_step, begin >> branch_b_step1) >> after_the_group
        )
    )
    with (
        register_test_workflow(wf) as wf_table,
        patch.object(processes, "PROCESS_STEP_HANDLER", wraps=processes.PROCESS_STEP_HANDLER) as handler,
    ):
        # when
        run = run_on_worker(wf_table.name, before_parent_save=join_before_parent_save)

        # then
        assert_failed(run.result)
        assert run.result.unwrap()["error"] == str(error)
        assert ran == []
        assert run.resume_calls == []
        failed_group_outcomes = [call for call in handler.call_args_list if call.args[1].isfailed()]
        assert [call.args[0].last_step for call in failed_group_outcomes] == ["Failing race group"]
        db.session.expire_all()
        process = db.session.get_one(ProcessTable, run.pstat.process_id)
        assert process.last_status == ProcessStatus.FAILED
        assert process.last_step == "Failing race group"
        assert process.failed_reason == str(error)
        (fork_step,) = get_forks_of_group(run.pstat.process_id, "Failing race group")
        assert fork_step.status == StepStatus.FAILED
        assert fork_step.state["error"] == error


@pytest.mark.parametrize("failing_group", [pytest.param(False, id="success"), pytest.param(True, id="failure")])
def test_parent_save_does_not_overwrite_a_resolved_fork_row(failing_group: bool):
    """The fork row that the join resolved before the parent's save keeps its status and its state.

    A success keeps the state of the parent, which the parent continues with, and a failure keeps the state of the
    failed branch as it is: the string that the process keeps for the error is not written to the fork row.
    """
    branch = _ABORT_WITH_DICT_ERROR if failing_group else branch_a_step1
    wf = workflow()(
        lambda: init >> seq_before >> parallel("Resolved group", begin >> branch, begin >> branch_b_step1) >> done
    )
    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name, before_parent_save=join_before_parent_save)

        # then
        db.session.expire_all()
        (fork_step,) = get_forks_of_group(run.pstat.process_id, "Resolved group")
        if failing_group:
            assert fork_step.status == StepStatus.FAILED
            assert fork_step.state["error"] == {"code": "domain error"}
        else:
            assert fork_step.status == StepStatus.SUCCESS
            parent_state = db.session.scalars(
                select(ProcessStepTable.state).where(
                    ProcessStepTable.process_id == run.pstat.process_id, ProcessStepTable.name == "Sequential Before"
                )
            ).one()
            assert fork_step.state == parent_state
        assert fork_step.branches_completed == 2
        assert fork_step.completed_at == fork_step.started_at


def test_parent_takes_the_fork_row_lock_before_it_writes_the_process_row():
    """The parent locks the fork row before its save writes the process row, as the join does.

    The two sides lock the same two rows. Taking them in the same order, fork row first, cannot deadlock.
    """
    task = _RecordingTask()
    wf = workflow()(lambda: init >> parallel("Lock order group", begin >> branch_a_step1, begin >> branch_b_step1))
    with register_test_workflow(wf) as wf_table:
        with (
            patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
            patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
        ):
            pstat = create_process(wf_table.name, [{}])
            with record_statements() as statements:
                assert runwf(pstat, partial(safe_logstep)).iswaiting()

        # then: after the fork row and the Start rows were written, the fork row is locked, then the process written
        last_start_row_insert = max(i for i, s in enumerate(statements) if s.startswith("INSERT INTO process_step_rel"))
        parent_save = statements[last_start_row_insert + 1 :]
        fork_row_lock = next(
            i for i, s in enumerate(parent_save) if "FROM process_steps" in s and "FOR NO KEY UPDATE" in s
        )
        process_row_write = next(i for i, s in enumerate(parent_save) if s.startswith("UPDATE processes"))
        assert fork_row_lock < process_row_write


@pytest.mark.parametrize("failing_group", [pytest.param(False, id="success"), pytest.param(True, id="failure")])
def test_join_leaves_the_continuation_to_the_parent_unless_the_process_awaits_branches(failing_group: bool):
    """A join that finds the process in any other status than awaiting_branches only resolves the fork row.

    The parent has not saved that it waits. The join then neither resumes the process nor records an outcome on it: it
    leaves the status of the process as it is. An aborted process is left alone as well, see
    ``test_join_of_an_aborted_process_continues_nothing_and_leaves_the_fork_waiting``.
    """
    with _forked_process("worker_not_awaiting_wf") as (pstat, fork_step, resume_calls):
        # given
        db.session.execute(
            update(ProcessTable)
            .where(ProcessTable.process_id == pstat.process_id)
            .values(last_status=ProcessStatus.RUNNING)
        )
        db.session.commit()
        if failing_group:
            _make_branch_result(fork_step, 0, StepStatus.FAILED, {"error": "boom"})
        else:
            _make_branch_result(fork_step, 0, StepStatus.SUCCESS)

        # when
        _run_branch_of(pstat, fork_step, 1)

        # then
        fork_step = db.session.get_one(ProcessStepTable, fork_step.step_id)
        assert fork_step.status == (StepStatus.FAILED if failing_group else StepStatus.SUCCESS)
        process = db.session.get_one(ProcessTable, pstat.process_id)
        assert process.last_status == ProcessStatus.RUNNING
        assert process.failed_reason is None
        assert resume_calls.process_ids == []


@pytest.mark.parametrize("failing_group", [pytest.param(False, id="success"), pytest.param(True, id="failure")])
def test_join_of_a_fork_that_the_process_has_gone_past_does_not_continue_the_process(failing_group: bool):
    """The last branch of an earlier fork resolves that fork and leaves the process, which awaits a newer fork, alone.

    A parent that failed after it sent its branches is retried into a new fork, while the branches of the first fork
    still run. The join of the first fork finds the process awaiting branches, but for the other fork: it must neither
    resume the process nor fail it.
    """
    with _forked_process("worker_stale_fork_join_wf") as (pstat, earlier_fork, resume_calls):
        # given: the process was retried into a second fork, which it awaits
        later_fork = _make_fork_step(pstat.process_id, earlier_fork.name, 2, pstat.state.unwrap())
        if failing_group:
            _make_branch_result(earlier_fork, 0, StepStatus.FAILED, {"error": "boom"})
        else:
            _make_branch_result(earlier_fork, 0, StepStatus.SUCCESS)

        # when: the last branch of the earlier fork finishes
        _run_branch_of(pstat, earlier_fork, 1)

        # then: the earlier fork is left waiting, as a second resolved fork would make recovery skip the next step
        earlier_fork = db.session.get_one(ProcessStepTable, earlier_fork.step_id)
        assert (earlier_fork.status, earlier_fork.branches_completed) == (StepStatus.WAITING, 2)
        assert db.session.get_one(ProcessStepTable, later_fork.step_id).status == StepStatus.WAITING
        process = db.session.get_one(ProcessTable, pstat.process_id)
        assert process.last_status == ProcessStatus.AWAITING_BRANCHES
        assert process.failed_reason is None
        assert resume_calls.process_ids == []


def test_the_step_after_a_retried_group_runs_once_although_the_superseded_fork_joined_late() -> None:
    """The join of a superseded fork leaves it waiting, so recovery counts the group once and runs the next step.

    The parent failed after it sent the branches of the first fork and was retried into a second one. The branches of
    the first fork finish after that, and then those of the second: the step after the group runs exactly once.
    """
    ran: list[str] = []

    @step("After the group")
    def after_the_group() -> dict:
        ran.append("after")
        return {}

    wf = workflow()(
        lambda: (
            init
            >> parallel("Retried group", begin >> branch_a_step1, begin >> branch_b_step1)
            >> after_the_group
            >> done
        )
    )
    task = _RecordingTask()
    with (
        _worker_branch_environment("worker_retried_group_wf", "Retried group", wf) as resume_calls,
        patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
        patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
    ):
        # given: the first fork is dispatched, and the parent is retried into a second fork
        pstat = create_process("worker_retried_group_wf", [{}])
        assert runwf(pstat, partial(safe_logstep)).iswaiting()
        first_tasks, task.dispatched = task.dispatched, []
        db.session.expire_all()
        first_fork = get_fork_step(pstat.process_id)
        second_fork = _make_fork_step(pstat.process_id, first_fork.name, 2, pstat.state.unwrap())

        # when: the branches of the first fork finish, and then those of the second
        for args in first_tasks:
            _run_branch_inline(*args)
        first_fork_after_join = db.session.get_one(ProcessStepTable, first_fork.step_id)
        assert first_fork_after_join.status == StepStatus.WAITING
        assert resume_calls.process_ids == []
        _run_branch_of(pstat, second_fork, 0)
        _run_branch_of(pstat, second_fork, 1)
        assert resume_calls.process_ids == [pstat.process_id]
        result = runwf(load_process(db.session.get_one(ProcessTable, pstat.process_id)), partial(safe_logstep))

        # then
        assert result.iscomplete()
        assert ran == ["after"]
        db.session.expire_all()
        assert db.session.get_one(ProcessTable, pstat.process_id).last_status == ProcessStatus.COMPLETED


@contextmanager
def _in_scope(scope: str) -> Iterator[None]:
    """Make the database scope ``scope``, which another scope has replaced, the current one again."""
    token = db.request_context.set(scope)
    try:
        yield
    finally:
        db.request_context.reset(token)


def test_interleaved_joins_resolve_the_fork_at_every_isolation_level(isolation_level: str):
    """Two joins whose transactions overlap resolve the fork once, also when the first one counts too few branches.

    The join of branch 0 starts its transaction before branch 1 has written its Done row, and the join of branch 1
    starts after it. At `REPEATABLE READ` the first join counts one branch and commits, and the second one, whose
    snapshot is older than that commit, gets a serialization failure on the fork row. It starts over, counts both
    branches and resumes the process: a finished fork is not left waiting.
    """
    with _forked_process("worker_interleaved_joins_wf") as (pstat, fork_step, resume_calls):
        # given
        fork_step_id = fork_step.step_id
        _make_branch_result(fork_step, 0, StepStatus.SUCCESS)

        def start_transaction() -> str:
            """Open a database scope and start its transaction, so that its snapshot is taken now."""
            scope = db.request_context.get()
            db.session.scalar(select(func.count()).select_from(ProcessStepTable))
            return scope

        # when
        with ExitStack() as scopes:
            scopes.enter_context(db.database_scope())
            join_of_branch_0 = start_transaction()
            with db.database_scope():
                _make_branch_result(fork_step, 1, StepStatus.SUCCESS)
            scopes.enter_context(db.database_scope())
            join_of_branch_1 = start_transaction()
            for scope in (join_of_branch_0, join_of_branch_1):
                with _in_scope(scope):
                    _join(pstat.process_id, fork_step_id, SYSTEM_USER)

        # then: the session of the test took its snapshot before the joins, so it starts over to see them
        db.session.rollback()
        fork_step = db.session.get_one(ProcessStepTable, fork_step_id)
        assert (fork_step.status, fork_step.branches_completed) == (StepStatus.SUCCESS, 2)
        assert db.session.get_one(ProcessTable, pstat.process_id).last_status == ProcessStatus.RESUMED
        assert resume_calls.process_ids == [pstat.process_id]


def test_parent_decides_on_the_fork_row_that_a_join_resolved_after_its_snapshot(isolation_level: str):
    """The parent finds the fork row resolved when a join resolved it after the parent's transaction took its snapshot.

    At `REPEATABLE READ` the lock on the row that changed after the snapshot is refused. The parent starts over with a
    new snapshot, finds the fork row resolved and takes its result. At `READ COMMITTED` the lock reads the new row.
    """
    with _forked_process("worker_parent_snapshot_wf") as (pstat, fork_step, _):
        # given
        fork_step_id, state = fork_step.step_id, fork_step.state
        db.session.rollback()

        # when
        with db.database_scope():
            db.session.scalar(select(func.count()).select_from(ProcessStepTable))
            with db.database_scope():
                db.session.execute(
                    update(ProcessStepTable)
                    .where(ProcessStepTable.step_id == fork_step_id)
                    .values(status=StepStatus.SUCCESS)
                )
                db.session.commit()
            fork_save = decide_fork_save(pstat.process_id, fork_step_id)

        # then
        assert fork_save.result is not None
        assert fork_save.result.issuccess()
        assert fork_save.result.unwrap() == state


@pytest.mark.parametrize(
    ("refusals", "error", "joins"),
    [
        pytest.param(0, SerializationFailure, True, id="no-failure"),
        pytest.param(2, SerializationFailure, True, id="refused-twice"),
        pytest.param(_SERIALIZATION_ATTEMPTS, SerializationFailure, False, id="always-refused"),
        pytest.param(1, DeadlockDetected, False, id="another-operational-error"),
    ],
)
def test_a_join_is_tried_again_only_for_a_serialization_failure(refusals: int, error, joins: bool):
    """The registered branch task joins after a few serialization failures, and raises any other error, or the last.

    The database refuses the lock of the fork row the first ``refusals`` times, as it does at `REPEATABLE READ` for a
    row that another transaction changed. The group is then resolved and the process continued once, or not at all.
    """
    with _forked_process("worker_join_retry_wf") as (pstat, fork_step, resume_calls):
        # given
        real_lock_row = lock_row
        refused: list[int] = []

        def lock_row_that_is_refused(model, primary_key):
            if len(refused) < refusals:
                refused.append(1)
                raise OperationalError("SELECT 1", {}, error())
            return real_lock_row(model, primary_key)

        _run_branch_of(pstat, fork_step, 0)

        # when
        with patch("orchestrator.core.beta.parallel.executor.lock_row", lock_row_that_is_refused):
            if joins:
                _run_branch_of(pstat, fork_step, 1)
            else:
                with pytest.raises(OperationalError):
                    _run_branch_of(pstat, fork_step, 1)
        db.session.rollback()

        # then
        assert len(refused) == refusals
        fork_row = db.session.get_one(ProcessStepTable, fork_step.step_id)
        assert fork_row.status == (StepStatus.SUCCESS if joins else StepStatus.WAITING)
        assert resume_calls.process_ids == ([pstat.process_id] if joins else [])


@pytest.mark.parametrize(
    ("join_first", "fork_status"),
    [
        pytest.param(False, StepStatus.WAITING, id="fork-still-waiting"),
        pytest.param(True, StepStatus.SUCCESS, id="fork-resolved"),
    ],
)
def test_an_abort_before_the_parents_save_is_not_undone(join_first: bool, fork_status: StepStatus):
    """The parent saves a group of a process that was aborted meanwhile without undoing the abort.

    The abort commits after the parent dispatched the branches and before it saves, while the process is `running`. The
    parent then writes no row and no status, whether the branches finished before the save or not, and the workflow does
    not continue: the process stays aborted. The branches that start after the abort run nothing, so the fork row stays
    as it was.
    """
    ran: list[str] = []

    @step("After the group")
    def after_the_group() -> dict:
        ran.append("after")
        return {}

    wf = workflow()(
        lambda: init >> parallel("Aborted group", begin >> branch_a_step1, begin >> branch_b_step1) >> after_the_group
    )

    def abort_first(pstat, task, dispatched) -> None:
        if join_first:
            run_dispatched_branches(task, dispatched)
        abort_in_scope(pstat.process_id)

    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name, before_parent_save=abort_first)

        # then
        assert run.result.isabort()
        assert ran == []
        assert run.resume_calls == []
        db.session.expire_all()
        process = db.session.get_one(ProcessTable, run.pstat.process_id)
        assert process.last_status == ProcessStatus.ABORTED
        assert process.last_step == "User Aborted"
        main_log = db.session.scalars(
            select(ProcessStepTable)
            .where(ProcessStepTable.process_id == run.pstat.process_id, ~ProcessStepTable.name.startswith("[Branch"))
            .order_by(ProcessStepTable.completed_at)
        ).all()
        assert [(row.name, row.status) for row in main_log] == [
            ("Start", StepStatus.SUCCESS),
            ("Aborted group", fork_status),
            ("User Aborted", StepStatus.ABORT),
        ]


@pytest.mark.parametrize(
    ("key_value", "expected_key_value"),
    [
        pytest.param("no function", "no function", id="string"),
        pytest.param({"call": "me"}, {"call": "me"}, id="dict"),
        pytest.param(0, 0, id="falsey-number"),
    ],
)
def test_a_step_that_returns_the_key_an_earlier_design_used_for_the_decision_is_stored_as_it_is(
    key_value, expected_key_value
):
    """The state of an ordinary step is never read for a decision, also with a key an earlier design reserved.

    The key and its value come back in the result and in the stored row, and the workflow around it runs as usual.
    The input and the expectation are separate literals, so neither can change the other.
    """

    @step("Returns the old key")  # type: ignore[untyped-decorator]
    def returns_the_old_key() -> dict:
        return {"__decide_under_lock": key_value, "other": "kept"}

    wf = workflow()(lambda: init >> returns_the_old_key >> done)
    with register_test_workflow(wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

        # then
        assert_complete(run.result)
        expected = {"__decide_under_lock": expected_key_value, "other": "kept"}
        assert expected.items() <= run.result.unwrap().items()
        (row,) = [row for row in get_main_log(run.pstat.process_id) if row.name == "Returns the old key"]
        assert expected.items() <= row.state.items()


def test_the_waiting_log_event_of_a_parallel_step_has_no_function():
    """The engine logs the Waiting result of a parallel step, and that event holds no function.

    The decision on saving the step is on a context variable, not in the state that the engine logs and stores.
    """
    wf = workflow()(lambda: init >> parallel("Logged group", begin >> branch_a_step1, begin >> branch_b_step1) >> done)
    with register_test_workflow(wf) as wf_table, capture_logs() as logs:
        # when
        run = run_on_worker(wf_table.name)

    # then
    assert_complete(run.result)
    assert [log["event"] for log in logs].count("Workflow returned an error.") == 1
    assert all(not callable(value) for log in logs for value in log.values())


# --- Tests: a step group in a branch that stops or fails while it logs ---


def _group_branch(calls: list[str]) -> StepList:
    """Return a branch that is only the step group ``G`` with the sub-steps ``a`` and ``b``."""

    def sub_step(name: str):
        @step(name)
        def run() -> dict:
            calls.append(name)
            return {name: "done"}

        return run

    return begin >> step_group("G", begin >> sub_step("a") >> sub_step("b"))


def _group_in_branch_environment(workflow_key: str, calls: list[str], branch: StepList | None = None):
    """Register a workflow whose branch 0 is ``branch``, by default only the step group ``G``."""
    branch_0 = _group_branch(calls) if branch is None else branch
    wf = workflow()(lambda: init >> parallel("Worker join group", branch_0, begin >> branch_b_step1) >> done)
    return _worker_branch_environment(workflow_key, wf=wf)


@pytest.mark.parametrize(
    ("sub_step", "expected_calls"),
    [
        pytest.param("G - Enter", ["a", "b"], id="only-enter-was-logged"),
        pytest.param("a", ["b"], id="a-sub-step-was-logged"),
    ],
)
def test_redelivered_branch_continues_a_step_group_that_did_not_run_its_last_sub_step(sub_step, expected_calls):
    """The group row exists but the group is not done: the branch runs the group again and does not write Done yet."""
    calls: list[str] = []
    with _group_in_branch_environment("worker_group_redelivery_wf", calls) as resume_calls:
        # given: a worker wrote the Start row and the row of the group up to ``sub_step``, then stopped
        pstat = create_process("worker_group_redelivery_wf", [{}])
        state = pstat.state.unwrap()
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", 2, state)
        group_state = state | {"__step_group": "G", "__sub_step": sub_step} | ({"a": "done"} if sub_step == "a" else {})
        _make_branch_row(fork_step, 0, StepStatus.SUCCESS, "G", group_state)
        position = branch_position(fork_step.step_id, 0, _group_branch(calls))
        assert (position.steps_done, position.step_group_in_progress) == (0, True)
        _run_branch_of(pstat, fork_step, 1)

        # when
        _run_branch_of(pstat, fork_step, 0)

        # then: the group went on after its sub-step, in its row, and the branch ended with Done
        assert calls == expected_calls
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [(row.name, row.status) for row in rows] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, "G"), StepStatus.SUCCESS),
            (branch_step_name(0, "Done"), StepStatus.COMPLETE),
        ]
        assert {"a", "b"} <= rows[1].state.keys()
        assert not {"__step_group", "__sub_step"} & rows[1].state.keys()
        assert rows[2].state == rows[1].state
        assert db.session.get_one(ProcessStepTable, fork_step.step_id).status == StepStatus.SUCCESS
        assert resume_calls.process_ids == [pstat.process_id]


def test_redelivered_branch_does_not_rewind_a_plain_step_that_carries_the_marker_of_a_group_with_its_name():
    """The row of a plain step named like a group, with a stale marker in its state, is a finished step."""
    calls: list[str] = []
    plain_step = step("G")(lambda: calls.append("G") or {})
    with _group_in_branch_environment("worker_plain_marker_wf", calls, branch=begin >> plain_step) as resume_calls:
        pstat = create_process("worker_plain_marker_wf", [{}])
        state = pstat.state.unwrap()
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", 2, state)
        stale_state = state | {"__step_group": "G", "__sub_step": "a"}
        _make_branch_row(fork_step, 0, StepStatus.SUCCESS, "G", stale_state)
        _run_branch_of(pstat, fork_step, 1)

        # when
        _run_branch_of(pstat, fork_step, 0)

        # then: the step did not run again, and the branch ended
        assert calls == []
        assert [(row.name, row.status) for row in get_branch_rows(fork_step.step_id, 0)] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, "G"), StepStatus.SUCCESS),
            (branch_step_name(0, "Done"), StepStatus.COMPLETE),
        ]
        assert resume_calls.process_ids == [pstat.process_id]


@contextmanager
def commit_fails_while_the_group_row_is_at(sub_step: str) -> Iterator[list[str]]:
    """Make the commit of the transaction that leaves the row of group ``G`` in branch 0 at ``sub_step`` fail, once."""

    def row_is_at_the_sub_step(session: WrappedSession) -> bool:
        row_state = session.scalar(
            select(ProcessStepTable.state).where(ProcessStepTable.name == branch_step_name(0, "G"))
        )
        return row_state is not None and row_state.get("__sub_step") == sub_step

    with failing_commit(row_is_at_the_sub_step, sub_step) as raised:
        yield raised


def test_step_group_whose_replacement_in_a_branch_fails_ends_as_one_failed_row():
    """Enter is committed, the write of the next sub-step fails: the group row fails, no second row is written."""
    calls: list[str] = []
    with _group_in_branch_environment("worker_group_write_fails_wf", calls) as resume_calls:
        pstat = create_process("worker_group_write_fails_wf", [{}])
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", 2, pstat.state.unwrap())
        _run_branch_of(pstat, fork_step, 1)

        # when
        with commit_fails_while_the_group_row_is_at("a") as raised:
            _run_branch_of(pstat, fork_step, 0)

        # then
        assert raised == ["a"]
        assert calls == ["a"]
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [(row.name, row.status) for row in rows] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, "G"), StepStatus.FAILED),
        ]
        assert [rel.order_id for rel in get_relations(fork_step.step_id) if rel.branch_index == 0] == [0, 1]
        assert "connection lost" in rows[-1].state["error"]
        assert branch_progress(fork_step.step_id)[0][0] is BranchProgress.FAILED
        assert db.session.get_one(ProcessStepTable, fork_step.step_id).status == StepStatus.FAILED
        assert resume_calls.process_ids == []


def test_position_conflict_inside_a_step_group_in_a_branch_is_recovered_not_failed():
    """Another worker wrote a row after the group's row: the conflict goes to the recovery, as for an ordinary step.

    The group is not failed, and the group row of this worker does not get a failed row behind the row of the other
    worker: the branch goes on after it.
    """
    calls: list[str] = []
    with _group_in_branch_environment("worker_group_conflict_wf", calls) as resume_calls:
        pstat = create_process("worker_group_conflict_wf", [{}])
        state = pstat.state.unwrap()
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", 2, state)
        _run_branch_of(pstat, fork_step, 1)
        other_rows = [(branch_b_step1, state | {"by": "other"})]

        # when: the other worker wrote its row just after the group's row, before this worker's next sub-step
        real_exec_step = workflow_module._exec_step
        pending = [True]

        def exec_step_then_conflict(process, step_, dblogstep, consolelogger):
            result = real_exec_step(process, step_, dblogstep, consolelogger)
            if step_.name == "G - Enter" and pending:
                pending.clear()
                write_rows_as_another_worker(pstat.process_id, fork_step.step_id, other_rows)
            return result

        with patch.object(workflow_module, "_exec_step", exec_step_then_conflict):
            _run_branch_of(pstat, fork_step, 0)

        # then
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [row.name for row in rows][:3] == [
            branch_step_name(0, "Start"),
            branch_step_name(0, "G"),
            branch_step_name(0, branch_b_step1.name),
        ]
        assert all(row.status != StepStatus.FAILED for row in rows)
        assert "by" not in rows[1].state
        assert rows[2].state["by"] == "other"
        assert rows[-1].name == branch_step_name(0, "Done")
        assert resume_calls.process_ids == [pstat.process_id]


def test_step_group_whose_enter_commit_fails_on_the_main_path_fails_as_a_new_row_after_the_step_before() -> None:
    """Enter was rolled back: there is no group row to replace, so the failed group row must not replace a step."""
    calls: list[str] = []

    @step("Before the group")
    def before_the_group() -> dict:
        return {"before": True}

    group = step_group("G", begin >> step("a")(lambda: calls.append("a") or {}))  # type: ignore[func-returns-value]
    wf = workflow()(lambda: init >> before_the_group >> group >> done)

    with register_test_workflow(wf) as wf_table:
        pstat = create_process(wf_table.name, [{}])

        # when
        with commits_that_fail("G", failures=1) as raised:
            result = runwf(pstat, partial(safe_logstep))

        # then
        assert raised == ["G"]
        assert result.isfailed()
        assert calls == []
        db.session.expire_all()
        assert [(row.name, row.status) for row in get_main_log(pstat.process_id)] == [
            ("Start", StepStatus.SUCCESS),
            ("Before the group", StepStatus.SUCCESS),
            ("G", StepStatus.FAILED),
        ]
        assert db.session.get_one(ProcessTable, pstat.process_id).last_status == ProcessStatus.FAILED


def test_step_group_whose_enter_commit_fails_in_a_branch_fails_as_a_new_row_after_the_start_row():
    """Enter was rolled back in a branch: the failed group row is a new row, and the Start row stays as it was."""
    calls: list[str] = []
    with _group_in_branch_environment("worker_group_enter_fails_wf", calls) as resume_calls:
        pstat = create_process("worker_group_enter_fails_wf", [{}])
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", 2, pstat.state.unwrap())
        _run_branch_of(pstat, fork_step, 1)

        # when
        with commits_that_fail(branch_step_name(0, "G"), failures=1) as raised:
            _run_branch_of(pstat, fork_step, 0)

        # then
        assert raised == [branch_step_name(0, "G")]
        assert calls == []
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [(row.name, row.status) for row in rows] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, "G"), StepStatus.FAILED),
        ]
        assert [rel.order_id for rel in get_relations(fork_step.step_id) if rel.branch_index == 0] == [0, 1]
        assert branch_progress(fork_step.step_id)[0][0] is BranchProgress.FAILED
        assert db.session.get_one(ProcessStepTable, fork_step.step_id).status == StepStatus.FAILED
        assert resume_calls.process_ids == []


def test_branch_goes_on_after_the_group_row_that_another_worker_committed_first_instead_of_failing_the_group():
    """Another worker commits Enter before this worker's Enter insert: its group row is in progress, not replaced."""
    calls: list[str] = []
    with _group_in_branch_environment("worker_group_enter_conflict_wf", calls) as resume_calls:
        pstat = create_process("worker_group_enter_conflict_wf", [{}])
        state = pstat.state.unwrap()
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", 2, state)
        _run_branch_of(pstat, fork_step, 1)
        enter_row_of_other = state | {"__step_name_override": "G", "__step_group": "G", "__sub_step": "G - Enter"}

        real_exec_step = workflow_module._exec_step
        pending = [True]

        def exec_step_after_the_other_worker_wrote_enter(process, step_, dblogstep, consolelogger):
            if step_.name == "G - Enter" and pending:
                pending.clear()
                write_rows_as_another_worker(
                    pstat.process_id, fork_step.step_id, [(branch_a_step1, enter_row_of_other | {"by": "other"})]
                )
            return real_exec_step(process, step_, dblogstep, consolelogger)

        # when
        with patch.object(workflow_module, "_exec_step", exec_step_after_the_other_worker_wrote_enter):
            _run_branch_of(pstat, fork_step, 0)

        # then: the group went on after the sub-step that the row of the other worker names, in that row
        assert calls == ["a", "b"]
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [(row.name, row.status) for row in rows] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, "G"), StepStatus.SUCCESS),
            (branch_step_name(0, "Done"), StepStatus.COMPLETE),
        ]
        assert rows[1].state["by"] == "other"
        assert not {"__step_group", "__sub_step"} & rows[1].state.keys()
        assert resume_calls.process_ids == [pstat.process_id]


@contextmanager
def conversion_of_a_result_that_fails(key: str) -> Iterator[list[str]]:
    """Make converting the result of the step that adds ``key`` to the state raise once, before that result is logged.

    The sub-steps of a group log their own rows, so the step before it has its row already: the failure comes before
    the logger of the failing step starts. Yields the failures that were raised.
    """
    raised: list[str] = []

    def log_mutations(_old_state):
        def raise_once(new_state):
            if key in new_state and not raised:
                raised.append(key)
                raise ValueError("result could not be converted")

        return raise_once

    with patch("orchestrator.core.workflow.log_mutations", log_mutations):
        yield raised


@pytest.mark.parametrize(
    ("failure", "id_of_the_failure"),
    [
        pytest.param(
            partial(commits_that_fail, "G", 1, lose_acknowledgement=True),
            "lost acknowledgement",
            id="lost-acknowledgement-of-enter",
        ),
        pytest.param(partial(conversion_of_a_result_that_fails, "g1"), "converted", id="failure-before-the-log-of-g1"),
    ],
)
def test_step_group_that_fails_after_a_durable_enter_on_the_main_path_fails_on_the_one_row_it_has(
    failure, id_of_the_failure
) -> None:
    """Enter committed: the group has its row, which the failure of the group replaces instead of adding another one.

    Two rows, `G(success)` and `G(failed)`, would let a retry count the successful one as a cleared group and skip it.
    """
    calls: list[str] = []

    @step("Before the group")
    def before_the_group() -> dict:
        return {"before": True}

    group = step_group("G", begin >> step("g1")(lambda: calls.append("g1") or {"g1": True}))  # type: ignore[func-returns-value]
    wf = workflow()(lambda: init >> before_the_group >> group >> done)

    with register_test_workflow(wf) as wf_table:
        pstat = create_process(wf_table.name, [{}])

        # when
        with failure() as raised:
            result = runwf(pstat, partial(safe_logstep))

        # then
        assert raised, id_of_the_failure
        assert result.isfailed()
        db.session.expire_all()
        assert [(row.name, row.status) for row in get_main_log(pstat.process_id)] == [
            ("Start", StepStatus.SUCCESS),
            ("Before the group", StepStatus.SUCCESS),
            ("G", StepStatus.FAILED),
        ]
        assert not {"retries", "completed_at"} & get_main_log(pstat.process_id)[-1].state.keys(), "a first failure"
        recovered = load_process(db.session.get_one(ProcessTable, pstat.process_id))
        assert [step_.name for step_ in recovered.log] == ["G", "Done"]


@contextmanager
def commit_of_the_completed_group_row_loses_its_acknowledgement(row_name: str) -> Iterator[list[str]]:
    """Make the commit that leaves the row ``row_name`` of a step group completed succeed, then raise, once.

    The row is completed when it is a success without the ``__sub_step`` of the group. Yields the failures raised.
    """

    def completes_the_row(session: WrappedSession) -> bool:
        row = session.scalar(select(ProcessStepTable).where(ProcessStepTable.name == row_name))
        return row is not None and row.status == StepStatus.SUCCESS and "__sub_step" not in row.state

    with failing_commit(
        completes_the_row, row_name, lose_acknowledgement=True, message="connection lost after committing"
    ) as raised:
        yield raised


@pytest.mark.parametrize("wrap_exit", EXIT_WRAPPERS)
def test_step_group_whose_completing_write_is_not_acknowledged_on_the_main_path_keeps_its_one_successful_row(
    wrap_exit,
) -> None:
    """The group ran all its sub-steps and its row is completed: a lost acknowledgement is no failure of the group.

    The error goes to the caller of the workflow, as for any step whose commit is not acknowledged. A retry continues
    after the group, which runs once and has one row. An author can wrap the Exit sub-step of the group; it stays Exit.
    """
    calls: list[str] = []

    @step("Before the group")
    def before_the_group() -> dict:
        return {"before": True}

    group = wrap_the_exit_of(
        step_group("G", begin >> step("g1")(lambda: calls.append("g1") or {"g1": True})),  # type: ignore[func-returns-value]
        wrap_exit,
    )
    wf = workflow()(lambda: init >> before_the_group >> group >> done)

    with register_test_workflow(wf) as wf_table:
        pstat = create_process(wf_table.name, [{}])

        # when
        with (
            commit_of_the_completed_group_row_loses_its_acknowledgement("G") as raised,
            pytest.raises(OperationalError),
        ):
            runwf(pstat, partial(safe_logstep))

        # then
        assert raised == ["G"]
        db.session.expire_all()
        assert [(row.name, row.status) for row in get_main_log(pstat.process_id)] == [
            ("Start", StepStatus.SUCCESS),
            ("Before the group", StepStatus.SUCCESS),
            ("G", StepStatus.SUCCESS),
        ]
        recovered = load_process(db.session.get_one(ProcessTable, pstat.process_id))
        assert [step_.name for step_ in recovered.log] == ["Done"]

        # when the process is retried
        assert runwf(recovered, partial(safe_logstep)).iscomplete()

        # then
        assert calls == ["g1"]
        db.session.expire_all()
        rows = get_main_log(pstat.process_id)
        assert [(row.name, row.status) for row in rows] == [
            ("Start", StepStatus.SUCCESS),
            ("Before the group", StepStatus.SUCCESS),
            ("G", StepStatus.SUCCESS),
            ("Done", StepStatus.COMPLETE),
        ]
        assert not {"__step_group", "__sub_step"} & rows[2].state.keys()


def test_step_group_whose_completing_write_is_not_acknowledged_in_a_branch_keeps_its_one_successful_row():
    """In a branch, the rows decide: the completed group row is durable, and the branch goes on after it."""
    calls: list[str] = []
    with _group_in_branch_environment("worker_group_completion_unacknowledged_wf", calls) as resume_calls:
        pstat = create_process("worker_group_completion_unacknowledged_wf", [{}])
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", 2, pstat.state.unwrap())
        _run_branch_of(pstat, fork_step, 1)

        # when
        with commit_of_the_completed_group_row_loses_its_acknowledgement(branch_step_name(0, "G")) as raised:
            _run_branch_of(pstat, fork_step, 0)

        # then
        assert raised == [branch_step_name(0, "G")]
        assert calls == ["a", "b"]
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [(row.name, row.status) for row in rows] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, "G"), StepStatus.SUCCESS),
            (branch_step_name(0, "Done"), StepStatus.COMPLETE),
        ]
        assert not {"__step_group", "__sub_step"} & rows[1].state.keys()
        assert resume_calls.process_ids == [pstat.process_id]


@pytest.mark.parametrize(
    ("failure", "expected_calls"),
    [
        pytest.param(
            partial(commits_that_fail, branch_step_name(0, "G"), 1, lose_acknowledgement=True),
            [],
            id="lost-acknowledgement-of-enter",
        ),
        pytest.param(partial(conversion_of_a_result_that_fails, "a"), ["a"], id="failure-before-the-log-of-a"),
    ],
)
def test_step_group_that_fails_after_a_durable_enter_in_a_branch_fails_on_the_one_row_it_has(failure, expected_calls):
    """Enter committed in a branch: the failed group row replaces it, at the position of Enter, without a gap."""
    calls: list[str] = []
    with _group_in_branch_environment("worker_group_durable_enter_fails_wf", calls) as resume_calls:
        pstat = create_process("worker_group_durable_enter_fails_wf", [{}])
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", 2, pstat.state.unwrap())
        _run_branch_of(pstat, fork_step, 1)

        # when
        with failure() as raised:
            _run_branch_of(pstat, fork_step, 0)

        # then
        assert raised
        assert calls == expected_calls
        rows = get_branch_rows(fork_step.step_id, 0)
        assert [(row.name, row.status) for row in rows] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, "G"), StepStatus.FAILED),
        ]
        assert [rel.order_id for rel in get_relations(fork_step.step_id) if rel.branch_index == 0] == [0, 1]
        assert branch_progress(fork_step.step_id)[0][0] is BranchProgress.FAILED
        assert resume_calls.process_ids == []
