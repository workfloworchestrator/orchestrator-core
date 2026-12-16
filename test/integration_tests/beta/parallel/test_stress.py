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

"""Stress / integration tests for parallel step execution.

These tests exercise compositions of parallel() and map_parallel():
blocks in sequence, asymmetric branches, scale, error propagation, and edge
cases. All tests run with real DB persistence via the engine-pool
session fixture.

Every test here is marked ``slow``: they are the heaviest integration tests in
the suite. Select just them with ``-m slow``, or exclude them with
``-m "not slow"``; the default run includes them.
"""

from itertools import accumulate
from uuid import uuid4

import pytest

from orchestrator.core.beta.parallel import (
    map_parallel,
    parallel,
)
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.services.processes import SYSTEM_USER
from orchestrator.core.testing import (
    WorkflowInstanceForTests,
    assert_complete,
    assert_failed,
)
from orchestrator.core.workflow import (
    ProcessStat,
    ProcessStatus,
    Success,
    begin,
    conditional,
    done,
    init,
    step,
    workflow,
)
from test.integration_tests.beta.parallel._worker_helpers import (
    get_relations,
    run_on_worker,
    run_process_on_worker,
)

pytestmark = [pytest.mark.slow, pytest.mark.usefixtures("connection_pool_sessions")]


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

_wf_counter = 0


def register_test_workflow(wf):
    """Register a workflow for testing and return a WorkflowInstanceForTests context manager."""
    global _wf_counter
    _wf_counter += 1
    return WorkflowInstanceForTests(wf, f"test_parallel_stress_{_wf_counter}")


def create_new_process_stat(wf_table, initial_state):
    """Create a ProcessTable row and return a ProcessStat ready for runwf."""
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


# ---------------------------------------------------------------------------
# DB query helpers
# ---------------------------------------------------------------------------


def _get_fork_steps(process_id):
    """Return all fork steps for a given process."""
    return (
        db.session.query(ProcessStepTable)
        .filter(
            ProcessStepTable.process_id == process_id,
            ProcessStepTable.branch_count.isnot(None),
        )
        .all()
    )


# ---------------------------------------------------------------------------
# Step definitions for sequential parallel / map_parallel tests
# ---------------------------------------------------------------------------


@step("Outer A")
def outer_a() -> dict:
    return {"outer_a": "done"}


@step("Outer B")
def outer_b() -> dict:
    return {"outer_b": "done"}


@step("Tag Item")
def tag_item(item: int, item_index: int) -> dict:
    return {f"tagged_{item_index}": item * 10}


@step("Static Left")
def static_left() -> dict:
    return {"left": "done"}


@step("Static Right")
def static_right() -> dict:
    return {"right": "done"}


# ---------------------------------------------------------------------------
# Sequential parallel / map_parallel tests
# ---------------------------------------------------------------------------


@pytest.mark.workflow
def test_sequential_parallel_map_parallel_chain() -> None:
    """Sequential chain: parallel >> map_parallel >> parallel.

    Structure:
        init >> parallel("P1", begin >> outer_a, begin >> outer_b)
             >> map_parallel("FE", "values", begin >> tag_item)
             >> parallel("P2", begin >> static_left, begin >> static_right)
             >> done

    Three parallel blocks executed in sequence, each completing before the next starts.

    Verifies:
    - Workflow completes successfully
    - Three fork steps persisted in DB (one per parallel/map_parallel block)
    - Branch results are NOT merged between blocks
    - Initial state key "values" is preserved through all blocks
    """

    # given
    @workflow()
    def chain_wf():
        return (
            init
            >> parallel("P1", begin >> outer_a, begin >> outer_b)
            >> map_parallel("FE", "values", begin >> tag_item)
            >> parallel("P2", begin >> static_left, begin >> static_right)
            >> done
        )

    with register_test_workflow(chain_wf) as wf_table:
        # when
        run = run_process_on_worker(create_new_process_stat(wf_table, {"values": [1, 2, 3]}))

        # then
        assert_complete(run.result)
        state = run.result.unwrap()

        # Branch results must NOT leak into main state
        assert "outer_a" not in state
        assert "outer_b" not in state
        assert "tagged_0" not in state
        assert "left" not in state
        assert "right" not in state

        # Initial state preserved through all blocks
        assert "values" in state

        # DB: three fork steps (P1, FE, P2)
        fork_steps = _get_fork_steps(run.pstat.process_id)
        assert len(fork_steps) == 3

        # Look up each fork step by name
        fork_by_name = {fs.name: fs for fs in fork_steps}
        assert set(fork_by_name.keys()) == {"P1", "FE", "P2"}

        # P1: 2 branches
        assert fork_by_name["P1"].branch_count == 2
        assert fork_by_name["P1"].branches_completed == 2

        # FE: 3 branches (one per item)
        assert fork_by_name["FE"].branch_count == 3
        assert fork_by_name["FE"].branches_completed == 3

        # P2: 2 branches
        assert fork_by_name["P2"].branch_count == 2
        assert fork_by_name["P2"].branches_completed == 2


# ---------------------------------------------------------------------------
# Step definitions for asymmetric branch tests
# ---------------------------------------------------------------------------


def _make_chain_step(name: str, key: str):
    """Factory that creates a named step returning {key: 'done'}."""

    @step(name)
    def _step() -> dict:
        return {key: "done"}

    return _step


# Pre-create a pool of chain steps for use in asymmetric branch tests
chain_steps: list = [_make_chain_step(f"Chain {i}", f"chain_{i}") for i in range(20)]


def _build_branch(step_count: int, offset: int = 0):
    """Build a branch pipeline with *step_count* steps drawn from the pool.

    Args:
        step_count: Number of steps in this branch.
        offset: Index offset into ``chain_steps`` to avoid reusing the same step objects across branches.

    Returns:
        A pipeline starting with ``begin`` followed by ``step_count`` chained steps.
    """
    from functools import reduce

    branch_steps = chain_steps[offset : offset + step_count]
    return reduce(lambda acc, s: acc >> s, branch_steps, begin)


# ---------------------------------------------------------------------------
# Asymmetric branch tests
# ---------------------------------------------------------------------------


@pytest.mark.workflow
@pytest.mark.parametrize(
    "branch_lengths,expected_relations_per_branch",
    [
        pytest.param(
            [1, 5],
            {0: 3, 1: 7},
            id="1_vs_5_steps",
        ),
        pytest.param(
            [5, 1],
            {0: 7, 1: 3},
            id="5_vs_1_steps",
        ),
        pytest.param(
            [1, 1],
            {0: 3, 1: 3},
            id="1_vs_1_baseline",
        ),
        pytest.param(
            [3, 4, 1],
            {0: 5, 1: 6, 2: 3},
            id="3_vs_4_vs_1_steps",
        ),
    ],
)
def test_asymmetric_branch_lengths(branch_lengths: list[int], expected_relations_per_branch: dict[int, int]) -> None:
    """Parallel block with branches of vastly different step counts.

    Verifies:
    - Workflow completes successfully
    - Correct number of branches in the fork step
    - Each branch has the expected number of ProcessStepRelationTable rows, its Start and Done row included
    - Branch results are NOT merged into main state
    """
    # given
    # Build branches with non-overlapping step pool offsets
    offsets = [0, *accumulate(branch_lengths[:-1])]
    branches = tuple(_build_branch(length, offset) for length, offset in zip(branch_lengths, offsets))

    @workflow()
    def asymmetric_wf():
        return init >> parallel("Asym", *branches) >> done

    with register_test_workflow(asymmetric_wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

        # then
        assert_complete(run.result)
        state = run.result.unwrap()

        # Branch results must NOT leak into main state
        for i in range(sum(branch_lengths)):
            assert f"chain_{i}" not in state, f"Branch result key 'chain_{i}' should not be in main state"

        # DB: one fork step for "Asym"
        fork_steps = _get_fork_steps(run.pstat.process_id)
        assert len(fork_steps) == 1

        fork = fork_steps[0]
        assert fork.branch_count == len(branch_lengths)
        assert fork.branches_completed == len(branch_lengths)

        relations = get_relations(fork.step_id)
        branch_indices = {rel.branch_index for rel in relations}
        assert branch_indices == set(range(len(branch_lengths)))

        # Verify each branch has the expected number of relation rows
        for branch_idx, expected_count in expected_relations_per_branch.items():
            branch_rels = [r for r in relations if r.branch_index == branch_idx]
            assert len(branch_rels) == expected_count, (
                f"Branch {branch_idx}: expected {expected_count} relations, got {len(branch_rels)}"
            )


@pytest.mark.workflow
@pytest.mark.parametrize(
    "branch_lengths",
    [
        pytest.param([1, 5], id="1_vs_5_order_ids"),
        pytest.param([5, 1], id="5_vs_1_order_ids"),
        pytest.param([1, 1], id="1_vs_1_order_ids"),
        pytest.param([3, 4, 1], id="3_vs_4_vs_1_order_ids"),
        pytest.param([1, 2, 3, 4, 5], id="ascending_1_to_5_order_ids"),
        pytest.param([5, 4, 3, 2, 1], id="descending_5_to_1_order_ids"),
    ],
)
def test_asymmetric_order_ids_sequential(branch_lengths: list[int]) -> None:
    """Verify ProcessStepRelationTable order_ids are sequential within each branch.

    For asymmetric branches, each branch must have order_ids 0..N where N is the
    number of steps in that branch: the Start row of the branch takes order_id 0 and its Done row the last one. This
    test explicitly checks the
    order_id values regardless of branch length differences.

    Verifies:
    - order_id values form a contiguous 0-based sequence per branch
    - No gaps or duplicates in order_ids within a branch
    - Branches with different lengths have independent order_id sequences
    """
    # given
    offsets = [0, *accumulate(branch_lengths[:-1])]
    branches = tuple(_build_branch(length, offset) for length, offset in zip(branch_lengths, offsets))

    @workflow()
    def order_id_wf():
        return init >> parallel("OrderCheck", *branches) >> done

    with register_test_workflow(order_id_wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

        # then
        assert_complete(run.result)

        fork_steps = _get_fork_steps(run.pstat.process_id)
        assert len(fork_steps) == 1

        fork = fork_steps[0]
        relations = get_relations(fork.step_id)

        for branch_idx, expected_length in enumerate(branch_lengths):
            branch_rels = [r for r in relations if r.branch_index == branch_idx]
            actual_order_ids = sorted(r.order_id for r in branch_rels)
            expected_order_ids = list(range(expected_length + 2))
            assert actual_order_ids == expected_order_ids, (
                f"Branch {branch_idx}: expected order_ids {expected_order_ids}, got {actual_order_ids}"
            )


# ---------------------------------------------------------------------------
# Step definitions for scale tests
# ---------------------------------------------------------------------------


@step("Map Item Step")
def map_item_step(item: object, item_index: int) -> dict:
    return {f"result_{item_index}": f"done_{item}"}


# ---------------------------------------------------------------------------
# Scale stress tests
# ---------------------------------------------------------------------------


@pytest.mark.workflow
def test_ten_branch_parallel() -> None:
    """A parallel() with 10 branches, each doing a small amount of work.

    Verifies:
    - Workflow completes successfully
    - Fork step has branch_count=10 and branches_completed=10
    - All 10 branch indices present in ProcessStepRelationTable
    - All branch steps have status "success", and the Done row of each branch "complete"
    """

    # given
    @workflow()
    def ten_branch_wf():
        return init >> parallel("Ten branches", *[begin >> chain_steps[i] for i in range(10)]) >> done

    with register_test_workflow(ten_branch_wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

        # then
        assert_complete(run.result)
        state = run.result.unwrap()

        # Branch results must NOT leak into main state
        for i in range(10):
            assert f"chain_{i}" not in state, f"Branch result key 'chain_{i}' should not be in main state"

        # DB: one fork step for "Ten branches"
        fork_steps = _get_fork_steps(run.pstat.process_id)
        assert len(fork_steps) == 1

        fork = fork_steps[0]
        assert fork.branch_count == 10
        assert fork.branches_completed == 10

        # All 10 branch indices present
        relations = get_relations(fork.step_id)
        branch_indices = {rel.branch_index for rel in relations}
        assert branch_indices == set(range(10))

        # All branch steps have status "success"
        child_step_ids = {rel.child_step_id for rel in relations}
        branch_steps = db.session.query(ProcessStepTable).filter(ProcessStepTable.step_id.in_(child_step_ids)).all()
        assert all(bs.status in {"success", "complete"} for bs in branch_steps), (
            f"Not all branch steps succeeded: {[(bs.name, bs.status) for bs in branch_steps]}"
        )


@pytest.mark.workflow
def test_twenty_item_map_parallel_runs_every_item() -> None:
    """A map_parallel over 20 items processes every item.

    Verifies:
    - Workflow completes successfully
    - Fork step has branch_count=20 and branches_completed=20
    - All 20 branch indices present in ProcessStepRelationTable
    """

    # given
    @workflow()
    def twenty_item_wf():
        return init >> map_parallel("Scale FE", "items", begin >> map_item_step) >> done

    with register_test_workflow(twenty_item_wf) as wf_table:
        # when
        run = run_process_on_worker(create_new_process_stat(wf_table, {"items": list(range(20))}))

        # then
        assert_complete(run.result)

        # DB: one fork step for "Scale FE"
        fork_steps = _get_fork_steps(run.pstat.process_id)
        assert len(fork_steps) == 1

        fork = fork_steps[0]
        assert fork.branch_count == 20
        assert fork.branches_completed == 20

        # All 20 branch indices present
        relations = get_relations(fork.step_id)
        branch_indices = {rel.branch_index for rel in relations}
        assert branch_indices == set(range(20))


# ---------------------------------------------------------------------------
# Step definitions for error propagation tests
# ---------------------------------------------------------------------------


@step("OK Step")
def ok_step() -> dict:
    return {"ok": True}


@step("Failing Inner")
def fail_inner() -> dict:
    raise ValueError("inner fail")


# ---------------------------------------------------------------------------
# Error propagation tests
# ---------------------------------------------------------------------------


@pytest.mark.workflow
def test_partial_db_state_consistent_after_failure() -> None:
    """After a failure, verify DB state is consistent: fork step exists, completed branches have relations.

    Structure:
        init >> parallel("Outer",
            begin >> ok_step,
            begin >> fail_inner,
        ) >> done

    One branch succeeds, the other fails. The fork step should exist and reflect
    the worst status. Completed branch steps should be linked via relations.

    Verifies:
    - Fork step exists with branch_count set
    - Fork step status reflects failure
    - Relations exist for branches that completed (at least the successful one)
    - Branch steps linked via relations have consistent status values
    """

    # given
    @workflow()
    def partial_fail_wf():
        return (
            init
            >> parallel(
                "Outer",
                begin >> ok_step,
                begin >> fail_inner,
            )
            >> done
        )

    with WorkflowInstanceForTests(partial_fail_wf, "partial_fail_wf"):
        # when
        run = run_on_worker("partial_fail_wf")

        # then
        assert_failed(run.result)

        # Fork step must exist
        fork_steps = _get_fork_steps(run.pstat.process_id)
        assert len(fork_steps) == 1

        fork = fork_steps[0]
        assert fork.branch_count == 2

        # Fork status should reflect the worst outcome (failed)
        assert fork.status == "failed"

        # Relations should exist for branches that ran
        relations = get_relations(fork.step_id)
        assert len(relations) >= 1  # At least the successful branch recorded steps

        # Check that branch steps linked via relations have valid status values
        child_step_ids = {rel.child_step_id for rel in relations}
        branch_steps = db.session.query(ProcessStepTable).filter(ProcessStepTable.step_id.in_(child_step_ids)).all()
        valid_statuses = {"success", "complete", "failed", "waiting"}
        assert all(bs.status in valid_statuses for bs in branch_steps), (
            f"Unexpected branch step statuses: {[(bs.name, bs.status) for bs in branch_steps]}"
        )


# ---------------------------------------------------------------------------
# Step definitions for edge case tests
# ---------------------------------------------------------------------------


@step("Noop Step")
def noop_step() -> dict:
    return {}


@step("Empty Branch Step")
def empty_branch_step() -> dict:
    return {}


@step("Identity Step")
def identity_step() -> dict:
    return {"identity": True}


@step("Conditional Target")
def conditional_target() -> dict:
    return {"conditional_ran": True}


@step("Scalar Echo")
def scalar_echo(item: int, item_index: int) -> dict:
    return {f"echo_{item_index}": item}


# ---------------------------------------------------------------------------
# Edge case tests
# ---------------------------------------------------------------------------


@pytest.mark.workflow
def test_map_parallel_single_item() -> None:
    """map_parallel over a list with exactly 1 item behaves like a single branch.

    Verifies:
    - Workflow completes successfully
    - Fork step has branch_count=1
    - Exactly one branch (index 0) in ProcessStepRelationTable
    """

    # given
    @workflow()
    def single_item_fe_wf():
        return init >> map_parallel("SingleFE", "items", begin >> scalar_echo) >> done

    with register_test_workflow(single_item_fe_wf) as wf_table:
        # when
        run = run_process_on_worker(create_new_process_stat(wf_table, {"items": [42]}))

        # then
        assert_complete(run.result)
        state = run.result.unwrap()

        # Initial state preserved
        assert "items" in state

        # DB: one fork step with exactly 1 branch
        fork_steps = _get_fork_steps(run.pstat.process_id)
        assert len(fork_steps) == 1

        fork = fork_steps[0]
        assert fork.branch_count == 1
        assert fork.branches_completed == 1

        relations = get_relations(fork.step_id)
        branch_indices = {rel.branch_index for rel in relations}
        assert branch_indices == {0}


@pytest.mark.workflow
def test_back_to_back_parallel_blocks() -> None:
    """Two parallel blocks immediately adjacent with no sequential step between them.

    Structure:
        init >> parallel("P1", begin >> outer_a, begin >> outer_b)
             >> parallel("P2", begin >> static_left, begin >> static_right)
             >> done

    Verifies:
    - Workflow completes successfully
    - Both fork steps are created in DB
    - Each fork step has the correct branch count
    """

    # given
    @workflow()
    def back_to_back_wf():
        return (
            init
            >> parallel("P1", begin >> outer_a, begin >> outer_b)
            >> parallel("P2", begin >> static_left, begin >> static_right)
            >> done
        )

    with register_test_workflow(back_to_back_wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

        # then
        assert_complete(run.result)

        # DB: two fork steps (P1 and P2)
        fork_steps = _get_fork_steps(run.pstat.process_id)
        assert len(fork_steps) == 2

        fork_by_name = {fs.name: fs for fs in fork_steps}
        assert set(fork_by_name.keys()) == {"P1", "P2"}

        for name in ("P1", "P2"):
            assert fork_by_name[name].branch_count == 2
            assert fork_by_name[name].branches_completed == 2

            relations = get_relations(fork_by_name[name].step_id)
            branch_indices = {rel.branch_index for rel in relations}
            assert branch_indices == {0, 1}


@pytest.mark.workflow
def test_large_state_through_parallel() -> None:
    """Pass a large dict (100+ keys, nested structures) through a parallel block.

    Verifies deep copy doesn't corrupt state — all original keys survive post-parallel.
    """

    # given
    @workflow()
    def large_state_wf():
        return init >> parallel("Large", begin >> noop_step, begin >> noop_step) >> done

    large_state = {f"key_{i}": {"nested": list(range(i)), "label": f"item_{i}"} for i in range(150)}

    with register_test_workflow(large_state_wf) as wf_table:
        # when
        run = run_process_on_worker(create_new_process_stat(wf_table, large_state))

        # then
        assert_complete(run.result)
        state = run.result.unwrap()

        # All 150 keys must survive through the parallel block
        assert all(f"key_{i}" in state for i in range(150)), "Some keys were lost through the parallel block"

        # Verify nested structure integrity for a sample of keys
        for i in (0, 50, 99, 149):
            assert state[f"key_{i}"]["nested"] == list(range(i))
            assert state[f"key_{i}"]["label"] == f"item_{i}"


@pytest.mark.workflow
def test_conditional_step_inside_parallel_branch() -> None:
    """A branch of a parallel block uses conditional() to skip a step.

    Structure:
        init >> parallel("With conditional",
            begin >> identity_step >> skip_always(conditional_target),
            begin >> ok_step,
        ) >> done

    Verifies:
    - Workflow completes successfully
    - The conditional_target step is skipped (its result key absent from branch state)
    - Fork step exists in DB with correct branch count
    """
    # given
    skip_always = conditional(lambda _state: False)

    @workflow()
    def conditional_parallel_wf():
        return (
            init
            >> parallel(
                "With conditional",
                begin >> identity_step >> skip_always(conditional_target),
                begin >> ok_step,
            )
            >> done
        )

    with register_test_workflow(conditional_parallel_wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

        # then
        assert_complete(run.result)
        state = run.result.unwrap()

        # Branch results must NOT leak into main state
        assert "conditional_ran" not in state
        assert "identity" not in state
        assert "ok" not in state

        # DB: one fork step
        fork_steps = _get_fork_steps(run.pstat.process_id)
        assert len(fork_steps) == 1

        fork = fork_steps[0]
        assert fork.branch_count == 2
        assert fork.branches_completed == 2


@pytest.mark.workflow
def test_map_parallel_with_scalar_items() -> None:
    """map_parallel with a list of scalar integers.

    Verifies that item and item_index are accessible in the step function
    and the workflow completes correctly for all items.
    """

    # given
    @workflow()
    def scalar_fe_wf():
        return init >> map_parallel("ScalarFE", "values", begin >> scalar_echo) >> done

    with register_test_workflow(scalar_fe_wf) as wf_table:
        # when
        run = run_process_on_worker(create_new_process_stat(wf_table, {"values": [10, 20, 30, 40, 50]}))

        # then
        assert_complete(run.result)
        state = run.result.unwrap()

        # Initial state preserved
        assert "values" in state
        assert state["values"] == [10, 20, 30, 40, 50]

        # DB: one fork step with 5 branches
        fork_steps = _get_fork_steps(run.pstat.process_id)
        assert len(fork_steps) == 1

        fork = fork_steps[0]
        assert fork.branch_count == 5
        assert fork.branches_completed == 5

        relations = get_relations(fork.step_id)
        branch_indices = {rel.branch_index for rel in relations}
        assert branch_indices == set(range(5))


@pytest.mark.workflow
def test_parallel_branches_return_empty_dicts() -> None:
    """Both branches of a parallel block return empty dicts.

    Verifies this doesn't break the merge logic or cause any issues.
    """

    # given
    @workflow()
    def empty_branches_wf():
        return init >> parallel("Empty", begin >> empty_branch_step, begin >> empty_branch_step) >> done

    with register_test_workflow(empty_branches_wf) as wf_table:
        # when
        run = run_process_on_worker(create_new_process_stat(wf_table, {"sentinel": "preserved"}))

        # then
        assert_complete(run.result)
        state = run.result.unwrap()

        # Initial state must survive
        assert state["sentinel"] == "preserved"

        # DB: one fork step with 2 branches
        fork_steps = _get_fork_steps(run.pstat.process_id)
        assert len(fork_steps) == 1

        fork = fork_steps[0]
        assert fork.branch_count == 2
        assert fork.branches_completed == 2

        relations = get_relations(fork.step_id)
        branch_indices = {rel.branch_index for rel in relations}
        assert branch_indices == {0, 1}
