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

"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial, wraps
from typing import cast
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.scoping import scoped_session
from sqlalchemy.orm.session import close_all_sessions, sessionmaker

from orchestrator.core.beta.parallel import (
    map_parallel,
    parallel,
)
from orchestrator.core.beta.parallel.branching import (
    branch_step_name,
)
from orchestrator.core.beta.parallel.worker import run_branch
from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.db.database import SESSION_ARGUMENTS, BaseModel, SearchQuery
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.services.executors.types import ExecutorFunction
from orchestrator.core.services.processes import SYSTEM_USER, create_process, load_process, safe_logstep
from orchestrator.core.settings import ExecutorType, app_settings
from orchestrator.core.testing import (
    WorkflowInstanceForTests,
    assert_complete,
    assert_failed,
    assert_waiting,
)
from orchestrator.core.testing.workflows import TEST_USER
from orchestrator.core.workflow import (
    BranchKind,
    ProcessStat,
    ProcessStatus,
    StepStatus,
    Success,
    _assert_parallel_step_is_visible,
    begin,
    callback_step,
    conditional,
    done,
    init,
    inputstep,
    make_step_function,
    retrystep,
    runwf,
    step,
    step_group,
    workflow,
)
from pydantic_forms.core import FormPage


@pytest.fixture(autouse=True)
def db_session(database):
    """Use the engine's connection pool so each thread gets its own connection.

    The standard ``db_session`` fixture binds all sessions to a single shared
    connection wrapped in a rollback transaction. That approach breaks for
    parallel tests because multiple threads sharing one PostgreSQL connection
    causes savepoint conflicts.

    Instead, bind the session factory to the **engine** (connection pool).
    Each ``database_scope()`` in a branch thread obtains its own connection,
    matching production behaviour. Cleanup relies on ORM/DB cascades: when
    ``WorkflowInstanceForTests.__exit__`` deletes the workflow, all associated
    processes, steps, and relations are cascade-deleted.
    """
    db.wrapped_database.session_factory = sessionmaker(**SESSION_ARGUMENTS, bind=db.wrapped_database.engine)
    db.wrapped_database.scoped_session = scoped_session(db.session_factory, db._scopefunc)
    BaseModel.set_query(cast(SearchQuery, db.wrapped_database.scoped_session.query_property()))

    try:
        yield
    finally:
        close_all_sessions()


# --- Helpers ---

_wf_counter = 0


def register_test_workflow(wf):
    """Register a Workflow in the DB and return a context manager that cleans up on exit."""
    global _wf_counter
    _wf_counter += 1
    return WorkflowInstanceForTests(wf, f"test_parallel_wf_{_wf_counter}")


def create_new_process_stat(wf_table, initial_state):
    """Create a ProcessStat with a real DB-backed process.

    Args:
        wf_table: WorkflowTable instance (from WorkflowInstanceForTests context manager).
        initial_state: Initial workflow state dict.
    """
    from orchestrator.core.workflows import get_workflow

    process_id = uuid4()
    p = ProcessTable(
        process_id=process_id,
        workflow_id=wf_table.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=SYSTEM_USER,
        is_task=wf_table.is_task,
    )
    db.session.add(p)
    db.session.commit()

    wf_obj = get_workflow(wf_table.name)
    return ProcessStat(
        process_id=process_id,
        workflow=wf_obj,
        state=Success(initial_state),
        log=wf_obj.steps,
        current_user=SYSTEM_USER,
    )


def store(log):
    def _store(_pstat, step_, process):
        state = process.unwrap()
        step_name = state.pop("__step_name_override", step_.name)
        for k in [*state.get("__remove_keys", []), "__remove_keys"]:
            state.pop(k, None)
        if state.pop("__replace_last_state", None):
            log[-1] = (step_name, process)
        else:
            log.append((step_name, process))
        return process

    return _store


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


@step("Callback validate")
def cb_validate_step():
    return {}


@step("Sequential Before")
def seq_before():
    return {"before": True}


@retrystep("Retryable Branch Step")
def retryable_branch_step():
    raise ValueError("Retry me")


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
        log = []
        pstat = create_new_process_stat(wf_table, {})
        result = runwf(pstat, store(log))

    assert_complete(result)
    state = result.unwrap()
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
        log = []
        pstat = create_new_process_stat(wf_table, {})

        # when
        result = runwf(pstat, store(log))

    # then
    assert_complete(result)
    state = result.unwrap()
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
        log = []
        pstat = create_new_process_stat(wf_table, {})

        # when
        result = runwf(pstat, store(log))

    # then
    assert_complete(result)
    state = result.unwrap()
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
        log = []
        pstat = create_new_process_stat(wf_table, {"shared_list": [1, 2, 3]})

        # when
        result = runwf(pstat, store(log))

    # then
    assert_complete(result)
    state = result.unwrap()
    # Initial state preserved, branch results not merged
    assert state["shared_list"] == [1, 2, 3]
    assert "result_a" not in state
    assert "result_b" not in state


# --- Test: Error handling ---


def test_single_branch_failure_fails_group():
    """If one branch fails, the parallel group fails."""
    wf = workflow()(lambda: init >> parallel("branch a and b", branch_a_step1, failing_branch_step) >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {})
        result = runwf(pstat, store(log))

    assert_failed(result)


def test_retryable_branch_returns_waiting():
    """If one branch is retryable (Waiting), the parallel group returns Waiting."""
    wf = workflow()(lambda: init >> parallel("branch a and b", branch_a_step1, retryable_branch_step) >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {})
        result = runwf(pstat, store(log))

    assert_waiting(result)


def test_failure_takes_precedence_over_waiting():
    """Failed status takes precedence over Waiting."""
    wf = workflow()(lambda: init >> parallel("name", retryable_branch_step, failing_branch_step) >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {})
        result = runwf(pstat, store(log))

    assert_failed(result)


def test_steps_after_failed_parallel_not_executed():
    """Steps after a failed parallel block should not execute."""
    side_effects = []

    @step("Should not run")
    def should_not_run():
        side_effects.append("ran")
        return {}

    wf = workflow()(lambda: init >> parallel("name", failing_branch_step, branch_a_step1) >> should_not_run >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {})
        result = runwf(pstat, store(log))

    assert_failed(result)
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
        log = []
        pstat = create_new_process_stat(wf_table, {})
        result = runwf(pstat, store(log))

    assert_complete(result)
    state = result.unwrap()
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
def test_parallel_inside_conditional_runs_on_threadpool(predicate):
    """A parallel step inside conditional() runs (or is skipped) without tripping the safety net."""
    par = parallel("Conditional run group", begin >> branch_a_step1, begin >> branch_b_step1)
    gated = conditional(lambda _state: predicate)(par)

    wf = workflow()(lambda: init >> gated >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {})
        result = runwf(pstat, store(log))

    assert_complete(result)
    state = result.unwrap()
    assert "a1" not in state
    assert "b1" not in state


@pytest.mark.parametrize(
    "wrapper",
    [
        pytest.param(step_group, id="step_group"),
        pytest.param(
            lambda name, steps: callback_step(name, action_step=steps, validate_step=cb_validate_step),
            id="callback_step",
        ),
    ],
)
def test_parallel_inside_step_group_is_visible(wrapper):
    """step_group and callback_step keep their sub steps on ``Step.sub_steps``, so the walk sees the parallel step."""
    group = wrapper("Wrapper", begin >> parallel("Grouped", begin >> branch_a_step1, begin >> branch_b_step1))

    with pytest.raises(ValueError, match=r"Duplicate parallel group name\(s\) \['Grouped'\]"):

        @workflow()
        def duplicate_step_group_wf():
            return init >> group >> parallel("Grouped", begin >> branch_a_step1, begin >> branch_b_step1) >> done


def test_parallel_inside_step_group_runs():
    """A parallel step inside step_group runs without tripping the safety net."""
    group = step_group("Wrapper", begin >> parallel("Grouped run", begin >> branch_a_step1, begin >> branch_b_step1))

    wf = workflow()(lambda: init >> group >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {})
        result = runwf(pstat, store(log))

    assert_complete(result)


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
        log = []
        pstat = create_new_process_stat(wf_table, {})

        # when
        result = runwf(pstat, store(log))

    # then
    assert_failed(result)
    assert "not visible in the workflow's step tree" in str(result.unwrap())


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
        log = []
        pstat = create_new_process_stat(wf_table, {})

        # when
        result = runwf(pstat, store(log))

    # then
    assert_complete(result)
    state = result.unwrap()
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
        log = []
        pstat = create_new_process_stat(wf_table, {})

        # when
        result = runwf(pstat, store(log))

    # then
    assert_complete(result)
    state = result.unwrap()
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
        log = []
        pstat = create_new_process_stat(wf_table, {})

        # when
        result = runwf(pstat, store(log))

    # then
    assert_complete(result)
    state = result.unwrap()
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
        log = []
        pstat = create_new_process_stat(wf_table, {})
        result = runwf(pstat, store(log))

    assert_complete(result)
    step_names = [entry[0] for entry in log]
    assert "My parallel block" in step_names
    assert "Done" in step_names


# --- Test: Thread execution ---


def test_branch_exception_does_not_crash_other_branches():
    """One branch raising does not prevent other branches from completing."""
    # given
    side_effects: list[str] = []

    @step("Good branch")
    def good_branch():
        time.sleep(0.05)
        side_effects.append("good_completed")
        return {"good": True}

    @step("Bad branch")
    def bad_branch():
        raise RuntimeError("boom")

    wf = workflow()(lambda: init >> parallel("name", good_branch, bad_branch) >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {})

        # when
        result = runwf(pstat, store(log))

    # then
    assert_failed(result)
    assert "good_completed" in side_effects, "Good branch should have completed despite other branch failing"


def test_each_branch_has_own_db_session():
    """Each branch thread should get its own database session via database_scope."""
    # given
    session_ids: list[int] = []
    lock = threading.Lock()

    @step("Record session A")
    def record_session_a():
        with lock:
            session_ids.append(id(db.session))
        return {"session_a": True}

    @step("Record session B")
    def record_session_b():
        with lock:
            session_ids.append(id(db.session))
        return {"session_b": True}

    wf = workflow()(lambda: init >> parallel("name", record_session_a, record_session_b) >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {})

        # when
        result = runwf(pstat, store(log))

    # then
    assert_complete(result)
    assert len(session_ids) == 2
    assert session_ids[0] != session_ids[1], "Each branch should have a distinct database session"


def test_deepcopy_isolation_with_threads():
    """Branches receive deep-copied state; shared mutable objects are independent copies."""
    # given
    observed_lengths: list[int] = []
    lock = threading.Lock()

    @step("Process list A")
    def process_list_a(items):
        with lock:
            observed_lengths.append(len(items))
        return {"a_snapshot": list(items), "a_len": len(items)}

    @step("Process list B")
    def process_list_b(items):
        with lock:
            observed_lengths.append(len(items))
        return {"b_snapshot": list(items), "b_len": len(items)}

    wf = workflow()(lambda: init >> parallel("name", process_list_a, process_list_b) >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {"items": [1, 2, 3]})

        # when
        result = runwf(pstat, store(log))

    # then
    assert_complete(result)
    state = result.unwrap()
    assert all(length == 3 for length in observed_lengths)
    # Initial state preserved, branch results not merged
    assert state["items"] == [1, 2, 3]
    assert "a_len" not in state
    assert "b_len" not in state


# --- Test: map_parallel ---


def test_map_parallel_dict_items_seed_branch_state():
    """Dict items are merged into each branch's initial state; results stay in DB."""

    # given
    @step("Use seeded keys")
    def use_seeded(port_id, vlan):
        return {f"result_{port_id}": vlan * 2}

    wf = workflow()(lambda: init >> map_parallel("Provision ports", "ports", use_seeded) >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(
            wf_table, {"ports": [{"port_id": "p1", "vlan": 100}, {"port_id": "p2", "vlan": 200}]}
        )

        # when
        result = runwf(pstat, store(log))

    # then
    assert_complete(result)
    state = result.unwrap()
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
        log = []
        pstat = create_new_process_stat(wf_table, {"values": [3, 7, 11]})

        # when
        result = runwf(pstat, store(log))

    # then
    assert_complete(result)
    state = result.unwrap()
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
        log = []
        pstat = create_new_process_stat(wf_table, {"prefix": "env", "ports": [{"port_id": "A"}, {"port_id": "B"}]})
        result = runwf(pstat, store(log))

    assert_complete(result)
    state = result.unwrap()
    # Initial state preserved, branch results not merged
    assert "prefix" in state
    assert "env_A" not in state
    assert "env_B" not in state


def test_map_parallel_empty_list_returns_success_unchanged():
    """An empty items list returns Success with the original state, no threads."""

    @step("Should not run")
    def should_not_run():
        return {"ran": True}

    wf = workflow()(lambda: init >> map_parallel("Nothing", "items", should_not_run) >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {"items": []})
        result = runwf(pstat, store(log))

    assert_complete(result)
    assert "ran" not in result.unwrap()


def test_map_parallel_missing_key_raises_at_runtime():
    """Accessing a missing items_key raises ValueError during step execution."""

    @step("Noop")
    def noop():
        return {}

    wf = workflow()(lambda: init >> map_parallel("Oops", "nonexistent", noop) >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {})
        result = runwf(pstat, store(log))

    assert_failed(result)


def test_map_parallel_branch_failure_fails_group():
    """If one item's branch fails, the whole map_parallel group fails."""

    @step("Sometimes fails")
    def sometimes_fails(port_id):
        if port_id == "bad":
            raise ValueError("bad port")
        return {f"ok_{port_id}": True}

    wf = workflow()(lambda: init >> map_parallel("Ports", "ports", sometimes_fails) >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {"ports": [{"port_id": "good"}, {"port_id": "bad"}]})
        result = runwf(pstat, store(log))

    assert_failed(result)


def test_map_parallel_appears_as_single_step_in_log():
    """map_parallel appears as a single named step in the process log."""

    @step("Process item")
    def process_item(port_id):
        return {f"r_{port_id}": True}

    wf = workflow()(lambda: init >> map_parallel("Provision ports", "ports", process_item) >> done)

    with register_test_workflow(wf) as wf_table:
        log = []
        pstat = create_new_process_stat(wf_table, {"ports": [{"port_id": "p1"}, {"port_id": "p2"}]})
        result = runwf(pstat, store(log))

    assert_complete(result)
    step_names = [entry[0] for entry in log]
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
        pstat = create_new_process_stat(wf_table, {})

        # when
        result = runwf(pstat, partial(safe_logstep))

        # then
        assert_complete(result)

        # Queries must happen before the context manager exits — it cascade-deletes
        # the workflow row, taking the process and all its steps with it.
        db.session.commit()
        fan_out_rows = db.session.scalars(
            select(ProcessStepTable)
            .options(
                selectinload(ProcessStepTable.child_step_relations).selectinload(ProcessStepRelationTable.child_step)
            )
            .where(
                ProcessStepTable.process_id == pstat.process_id,
                ProcessStepTable.name == "Fan out",
            )
        ).all()
        assert len(fan_out_rows) == 1, f"expected 1 'Fan out' row, got {len(fan_out_rows)}"
        fork_step = fan_out_rows[0]
        children = list(fork_step.child_steps)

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
        pstat = create_new_process_stat(wf_table, {})

        # when
        result = runwf(pstat, partial(safe_logstep))

        # then
        assert_failed(result)
        db.session.expire_all()
        fork_step = (
            db.session.query(ProcessStepTable)
            .filter(
                ProcessStepTable.process_id == pstat.process_id,
                ProcessStepTable.name == "Last step decides",
            )
            .one()
        )
        assert fork_step.status == StepStatus.FAILED


# --- Test: the transaction around the join in run_branch ---
#
# The worker path runs each branch through ``run_branch``. The increment of ``branches_completed`` and, for the
# last finisher, the fork update form one transaction that is committed before the RESUME executor is called. The
# resume dispatch is stubbed, so these tests cover only the DB work of the worker.


def _make_fork_step(process_id, name: str, branch_count: int, state: dict) -> ProcessStepTable:
    """Insert a fork step that is waiting for ``branch_count`` branches, like ``create_fork_step`` does.

    Branches are not dispatched: each test runs a branch with ``run_branch`` itself.
    """
    fork_step = ProcessStepTable(
        process_id=process_id,
        name=name,
        status=ProcessStatus.WAITING,
        state=state,
        created_by=SYSTEM_USER,
        branch_count=branch_count,
        branch_kind=BranchKind.PARALLEL,
        branches_completed=0,
    )
    db.session.add(fork_step)
    db.session.commit()
    return fork_step


def _make_branch_result(fork_step: ProcessStepTable, branch_index: int, status: str, state: dict | None = None) -> None:
    """Link a finished branch step to the fork, as the branch's DB step logger would.

    A branch that did not succeed carries its own state, for example the error of a failed step; without ``state`` the
    branch is recorded with just its index.
    """
    child_step = ProcessStepTable(
        process_id=fork_step.process_id,
        name=branch_step_name(branch_index, fork_step.name),
        status=status,
        state={"branch": branch_index} if state is None else state,
        created_by=SYSTEM_USER,
    )
    db.session.add(child_step)
    db.session.flush()
    db.session.add(
        ProcessStepRelationTable(
            parent_step_id=fork_step.step_id,
            child_step_id=child_step.step_id,
            order_id=0,
            branch_index=branch_index,
        )
    )
    db.session.commit()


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


def test_run_worker_branch_non_last_branch_increments_without_resuming():
    """A branch that is not the last one increments the counter, leaves the fork unresolved and doesn't resume."""
    with _worker_branch_environment("worker_join_non_last_wf") as resume_calls:
        # given
        pstat = create_process("worker_join_non_last_wf", [{}])
        initial_state = pstat.state.unwrap()
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", branch_count=2, state=initial_state)
        _make_branch_result(fork_step, branch_index=0, status=StepStatus.SUCCESS)

        # when
        run_branch(
            process_id=pstat.process_id,
            branch_index=0,
            fork_step_id=fork_step.step_id,
            initial_state=initial_state,
            current_user=SYSTEM_USER,
        )

        # then
        db.session.expire_all()
        fork_step = db.session.get(ProcessStepTable, fork_step.step_id)
        assert fork_step.branches_completed == 1
        assert fork_step.status == ProcessStatus.WAITING
        # The fork keeps the pre-parallel state until the last branch resolves it.
        assert fork_step.state == {**initial_state, "process_id": str(pstat.process_id)}
        assert resume_calls.process_ids == []


def test_run_worker_branch_last_finisher_resumes_once_when_all_succeed():
    """When every branch succeeded, the last finisher resolves the fork and resumes the process exactly once.

    Branch 0 succeeded earlier and branch 1, the last finisher, succeeds too, so the group is successful.
    """
    with _worker_branch_environment("worker_join_last_success_wf") as resume_calls:
        # given
        pstat = create_process("worker_join_last_success_wf", [{}])
        initial_state = pstat.state.unwrap()
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", branch_count=2, state=initial_state)

        # Branch 0 ran earlier and left its result in the DB.
        _make_branch_result(fork_step, branch_index=0, status=StepStatus.SUCCESS)
        db.session.execute(
            update(ProcessStepTable).where(ProcessStepTable.step_id == fork_step.step_id).values(branches_completed=1)
        )
        db.session.commit()

        # when
        # Branch 1 is the last finisher and succeeds.
        run_branch(
            process_id=pstat.process_id,
            branch_index=1,
            fork_step_id=fork_step.step_id,
            initial_state=initial_state,
            current_user=SYSTEM_USER,
        )

        # then
        db.session.expire_all()
        fork_step = db.session.get(ProcessStepTable, fork_step.step_id)
        assert fork_step.branches_completed == 2
        assert fork_step.status == StepStatus.SUCCESS
        assert resume_calls.process_ids == [pstat.process_id]


@pytest.mark.parametrize(
    ("branch_status", "expected_status"),
    [
        pytest.param(StepStatus.FAILED, "failed", id="one-failed"),
        pytest.param(StepStatus.WAITING, "waiting", id="one-waiting"),
        pytest.param(StepStatus.AWAITING_CALLBACK, "awaiting_callback", id="one-awaiting-callback"),
        pytest.param(StepStatus.SUSPEND, "suspended", id="one-suspend"),
    ],
)
def test_run_worker_branch_last_finisher_records_the_group_status_without_resuming(branch_status, expected_status):
    """A group that did not succeed is recorded on the process instead of resuming the parent.

    Branch 1, the last finisher, always succeeds, so branch 0's status is the worst of the two: the group and the
    process end up with it. Resuming would dispatch the failed branch again, so the parent is not resumed.
    """
    with _worker_branch_environment("worker_join_last_wf") as resume_calls:
        # given
        pstat = create_process("worker_join_last_wf", [{}])
        initial_state = pstat.state.unwrap()
        fork_step = _make_fork_step(pstat.process_id, "Worker join group", branch_count=2, state=initial_state)
        branch_state = {"branch": 0, "error": "Branch 0 failed"}

        # Branch 0 ran earlier and left its result in the DB.
        _make_branch_result(fork_step, branch_index=0, status=branch_status, state=branch_state)
        db.session.execute(
            update(ProcessStepTable).where(ProcessStepTable.step_id == fork_step.step_id).values(branches_completed=1)
        )
        db.session.commit()

        # when
        # Branch 1 is the last finisher and succeeds.
        run_branch(
            process_id=pstat.process_id,
            branch_index=1,
            fork_step_id=fork_step.step_id,
            initial_state=initial_state,
            current_user=SYSTEM_USER,
        )

        # then
        db.session.expire_all()
        fork_step = db.session.get(ProcessStepTable, fork_step.step_id)
        assert fork_step.branches_completed == 2
        assert fork_step.status == branch_status

        assert resume_calls.process_ids == []

        process = db.session.get(ProcessTable, pstat.process_id)
        assert process.last_status == expected_status
        assert process.last_step == "Worker join group"
        if branch_status is StepStatus.FAILED:
            assert process.failed_reason == "Branch 0 failed"


def test_run_worker_branch_runs_a_nested_parallel_step_under_its_process():
    """A parallel step nested in a worker branch runs, and creates its own fork row under the same process.

    ``run_branch`` installs ``process_stat_var`` before the branch runs. A nested parallel step reads
    ``process_id``, ``current_user`` and ``workflow.name`` from it to create the nested fork row and dispatch its
    branches. Without it, ``exec_parallel_branches`` gets ``process_id = None``, writes no fork row and runs the
    nested branches without database logging.
    """

    # given
    @step("Nested Other Branch Step")
    def nested_other_branch_step():
        return {"nested_other": "done"}

    @workflow()
    def worker_nested_parallel_wf():
        return (
            init
            >> parallel(
                "Outer",
                begin >> parallel("Inner", begin >> branch_a_step1, begin >> branch_b_step1),
                begin >> nested_other_branch_step,
            )
            >> done
        )

    with _worker_branch_environment("worker_nested_parallel_wf", wf=worker_nested_parallel_wf) as resume_calls:
        pstat = create_process("worker_nested_parallel_wf", [{}])
        initial_state = pstat.state.unwrap()
        outer_fork = _make_fork_step(pstat.process_id, "Outer", branch_count=2, state=initial_state)

        # when
        run_branch(
            process_id=pstat.process_id,
            branch_index=0,
            fork_step_id=outer_fork.step_id,
            initial_state=initial_state,
            current_user=TEST_USER,
        )

        # then
        db.session.expire_all()
        inner_forks = (
            db.session.query(ProcessStepTable)
            .filter(
                ProcessStepTable.process_id == pstat.process_id,
                ProcessStepTable.name == "Inner",
                ProcessStepTable.branch_kind == BranchKind.PARALLEL,
            )
            .all()
        )
        assert len(inner_forks) == 1
        inner_fork = inner_forks[0]
        assert inner_fork.created_by == TEST_USER
        assert inner_fork.branch_count == 2
        assert inner_fork.status == StepStatus.SUCCESS

        outer_fork = db.session.get(ProcessStepTable, outer_fork.step_id)
        assert outer_fork.branches_completed == 1
        # The branch that ran is not the last of the outer fork, so nothing resumes.
        assert resume_calls.process_ids == []


def test_run_worker_branch_failing_resume_leaves_fork_resolved():
    """A failing RESUME must not undo the join: the fork row is committed before the hand-off.

    The failure comes from the real RESUME executor: the process is still ``created``, so the Celery resume executor
    refuses to set it to ``resumed``. If the fork update were rolled back with that failure, the fork would stay
    ``waiting``. The parallel step then looks undone, and a manual resume would run every branch again.

    Only the Celery task lookup is stubbed, which is where the executor leaves for the worker: without initialised
    Celery it raises ``AssertionError`` before it ever checks the status.
    """
    # given
    task = MagicMock()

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
            with pytest.raises(ValueError, match="Process has incorrect status to resume: created"):
                run_branch(
                    process_id=pstat.process_id,
                    branch_index=0,
                    fork_step_id=fork_step.step_id,
                    initial_state=initial_state,
                    current_user=SYSTEM_USER,
                )

        # then
        db.session.expire_all()
        fork_step = db.session.get(ProcessStepTable, fork_step.step_id)
        assert fork_step.branches_completed == 1
        assert fork_step.status == StepStatus.SUCCESS
        task.apply_async.assert_not_called()
        task.delay.assert_not_called()


def test_run_worker_branch_with_unknown_fork_step_raises():
    """A worker that is handed a fork step that does not exist fails instead of resuming the process.

    The branch lookup runs first: the fork row names the parallel step, so without it there is nothing to run. The
    process must not be resumed with the parallel step unresolved.
    """
    with _worker_branch_environment("worker_unknown_fork_wf") as resume_calls:
        # given
        pstat = create_process("worker_unknown_fork_wf", [{}])
        initial_state = pstat.state.unwrap()
        fork_step_id = uuid4()

        # when
        with pytest.raises(ValueError, match=f"Fork step {fork_step_id} not found"):
            run_branch(
                process_id=pstat.process_id,
                branch_index=0,
                fork_step_id=fork_step_id,
                initial_state=initial_state,
                current_user=SYSTEM_USER,
            )

    # then
    assert resume_calls.process_ids == []


class _RecordingTask:
    """Stand-in for the Celery task: ``delay`` only records the branch task arguments."""

    def __init__(self) -> None:
        self.dispatched: list[tuple] = []

    def delay(self, *args: object) -> None:
        self.dispatched.append(args)


def test_failed_group_ends_the_process_as_failed_on_the_worker_executor():
    """A failing branch ends the process as failed, so a resume cannot dispatch it again.

    The parent records Waiting before the branches run, as in production: the dispatch only records the branch tasks,
    and the branches are run afterwards. The last branch to finish records the group's outcome on the process instead
    of resuming it. The parallel step is then the first remaining step, so a manual retry starts there and only the
    failed branch runs again.
    """
    task = _RecordingTask()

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

    with _worker_branch_environment("failing_worker_group_wf", wf=failing_worker_group_wf) as resume_calls:
        with (
            patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
            patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
        ):
            # when
            # ``safe_logstep`` persists the parent's Waiting, so ``load_process`` can recover the process below;
            # ``run_workflow`` keeps its step log in memory.
            pstat = create_process("failing_worker_group_wf", [{}])
            result = runwf(pstat, partial(safe_logstep))

            # then the parent suspends on the fork, and both branches are dispatched
            assert result.iswaiting(), f"Expected Waiting (WORKER mode), but was: {result}"
            assert len(task.dispatched) == 2

            # Run the recorded branch tasks as the Celery workers would.
            for args in task.dispatched:
                process_id, branch_index, fork_step_id, initial_state, user, seed_state = args
                with db.database_scope():
                    run_branch(
                        process_id=process_id,
                        branch_index=branch_index,
                        fork_step_id=fork_step_id,
                        initial_state=initial_state,
                        current_user=user,
                        seed_state=seed_state,
                    )

        # then the process carries the group's failure
        db.session.expire_all()
        process = db.session.get(ProcessTable, pstat.process_id)
        assert process.last_status == ProcessStatus.FAILED
        assert process.last_step == "Failing worker group"
        assert "Branch failed" in (process.failed_reason or "")

        fork_step = db.session.get(ProcessStepTable, task.dispatched[0][2])
        assert fork_step.status == StepStatus.FAILED
        assert fork_step.branches_completed == 2

        # The parent was not resumed: a resume would dispatch the failing branch again.
        assert resume_calls.process_ids == []

        # The failing step ran exactly once: its branch logged one step row.
        failing_step_rows = db.session.scalars(
            select(ProcessStepTable).where(
                ProcessStepTable.process_id == pstat.process_id,
                ProcessStepTable.name == branch_step_name(0, failing_branch_step.name),
            )
        ).all()
        assert len(failing_step_rows) == 1

        # A manual retry starts at the parallel step.
        loaded_pstat = load_process(process)
        assert [s.name for s in loaded_pstat.log] == ["Failing worker group", "Done"]


# --- Test: current behaviour when a worker crashes before the join ---
#
# A worker that commits its branch and then dies before the join leaves the process Waiting; recovery is tracked
# separately. This test documents what happens today, so the follow-up has a starting point.


def test_worker_crash_before_the_join_leaves_the_process_stuck_in_waiting():
    """A worker that commits its branch and then dies before the join leaves the process stuck in Waiting.

    The workflow runs on the worker path, so it suspends on the fork row and dispatches both branches. The dispatch is
    stubbed, so no branch runs. Then one branch commits its result and its increment, and the worker dies before the
    join; the other branch never reports. Nobody resolves the fork row: it stays ``waiting`` with one branch completed,
    the process stays Waiting, and a resume runs the whole parallel step again instead of just the missing branch.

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
        process = db.session.get(ProcessTable, pstat.process_id)
        assert process.last_status == ProcessStatus.WAITING
        fork_step = db.session.get(ProcessStepTable, result.unwrap()["__fork_step_id"])
        assert fork_step.status == StepStatus.WAITING
        assert fork_step.branches_completed == 0

        # One branch commits its result and its increment; its worker dies before the join.
        _make_branch_result(fork_step, branch_index=0, status=StepStatus.SUCCESS)
        db.session.execute(
            update(ProcessStepTable).where(ProcessStepTable.step_id == fork_step.step_id).values(branches_completed=1)
        )
        db.session.commit()

        # Nothing resolves the fork row, so the process stays Waiting on it.
        db.session.expire_all()
        assert db.session.get(ProcessTable, pstat.process_id).last_status == ProcessStatus.WAITING
        fork_step = db.session.get(ProcessStepTable, fork_step.step_id)
        assert fork_step.status == StepStatus.WAITING
        assert fork_step.branches_completed == 1

        # A resume offers the parallel step again. The fork row is not failed, so its finished branch is not inherited
        # and every branch runs again, including the branch that already finished.
        loaded_pstat = load_process(db.session.get(ProcessTable, pstat.process_id))
        assert [s.name for s in loaded_pstat.log] == ["Worker crash group", "Done"]
