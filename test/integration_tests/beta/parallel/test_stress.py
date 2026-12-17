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
blocks in sequence, uneven branches, scale and error propagation. All tests run with real DB persistence via the
engine-pool session fixture.

Every test here is marked ``slow``: they are the heaviest integration tests in
the suite. Select just them with ``-m slow``, or exclude them with
``-m "not slow"``; the default run includes them.
"""

from functools import reduce
from itertools import accumulate

import pytest

from orchestrator.core.beta.parallel import (
    map_parallel,
    parallel,
)
from orchestrator.core.db import ProcessStepTable, db
from orchestrator.core.testing import (
    WorkflowInstanceForTests,
    assert_complete,
    assert_failed,
)
from orchestrator.core.workflow import (
    begin,
    conditional,
    done,
    init,
    step,
    workflow,
)
from test.integration_tests.beta.parallel._worker_helpers import (
    create_process_with_state,
    get_branch_rows,
    get_relations,
    run_on_worker,
    run_process_on_worker,
)

pytestmark = [pytest.mark.slow, pytest.mark.usefixtures("connection_pool_sessions")]

_wf_counter = 0


def register_test_workflow(wf):
    """Register a workflow for testing and return a WorkflowInstanceForTests context manager."""
    global _wf_counter
    _wf_counter += 1
    return WorkflowInstanceForTests(wf, f"test_parallel_stress_{_wf_counter}")


def _get_fork_steps(process_id):
    """Return all fork steps for a given process, in the order they were created."""
    return (
        db.session.query(ProcessStepTable)
        .filter(ProcessStepTable.process_id == process_id, ProcessStepTable.branch_count.isnot(None))
        .order_by(ProcessStepTable.completed_at)
        .all()
    )


def _branch_order_ids(fork_step_id, branch_count: int) -> list[list[int]]:
    """Return the sorted order_ids of the relation rows of every branch of a fork."""
    relations = get_relations(fork_step_id)
    return [sorted(r.order_id for r in relations if r.branch_index == index) for index in range(branch_count)]


@step("Outer A")
def outer_a() -> dict:
    return {"outer_a": "done"}


@step("Outer B")
def outer_b() -> dict:
    return {"outer_b": "done"}


@step("Static Left")
def static_left() -> dict:
    return {"left": "done"}


@step("Static Right")
def static_right() -> dict:
    return {"right": "done"}


@step("Scalar Echo")
def scalar_echo(item: int, item_index: int) -> dict:
    return {f"echo_{item_index}": item}


@step("Empty Branch Step")
def empty_branch_step() -> dict:
    return {}


@step("Conditional Target")
def conditional_target() -> dict:
    return {"conditional_ran": True}


@step("OK Step")
def ok_step() -> dict:
    return {"ok": True}


@step("Failing Inner")
def fail_inner() -> dict:
    raise ValueError("inner fail")


def _make_chain_step(name: str, key: str):
    """Factory that creates a named step returning {key: 'done'}."""

    @step(name)
    def _step() -> dict:
        return {key: "done"}

    return _step


# A pool of chain steps for the branches of the uneven-branch test
chain_steps: list = [_make_chain_step(f"Chain {i}", f"chain_{i}") for i in range(20)]


def _build_branch(step_count: int, offset: int = 0):
    """Build a branch of ``step_count`` steps drawn from the pool, starting at ``offset``."""
    return reduce(lambda acc, s: acc >> s, chain_steps[offset : offset + step_count], begin)


@pytest.mark.workflow
def test_chain_of_parallel_blocks_keeps_the_state_and_the_branch_results_apart() -> None:
    """Adjacent and separated blocks in one workflow: parallel, parallel, map_parallel, parallel.

    Branches cover a conditional step that skips, and steps that return an empty dict. The initial state is large.

    Verifies:
    - the workflow completes and every fork is persisted with all its branches completed, in order
    - branch results do not leak into the main state, the initial state (including 150 nested keys) survives
    - map_parallel over scalar items gives every branch its item and index
    """
    skip_always = conditional(lambda _state: False)

    # given
    @workflow()
    def chain_wf():
        return (
            init
            >> parallel("P1", begin >> outer_a >> skip_always(conditional_target), begin >> empty_branch_step)
            >> parallel("P2", begin >> outer_b, begin >> empty_branch_step)
            >> map_parallel("FE", "values", begin >> scalar_echo)
            >> parallel("P3", begin >> static_left, begin >> static_right)
            >> done
        )

    large_state = {f"key_{i}": {"nested": list(range(i)), "label": f"item_{i}"} for i in range(150)}
    initial_state = {**large_state, "values": [10, 20, 30]}

    with register_test_workflow(chain_wf) as wf_table:
        # when
        run = run_process_on_worker(create_process_with_state(wf_table.name, initial_state))

        # then
        assert_complete(run.result)
        state = run.result.unwrap()
        leaked = {"outer_a", "outer_b", "conditional_ran", "echo_0", "left", "right"} & state.keys()
        assert not leaked
        assert {k: state[k] for k in initial_state} == initial_state

        forks = _get_fork_steps(run.pstat.process_id)
        assert [(f.name, f.branch_count, f.branches_completed) for f in forks] == [
            ("P1", 2, 2),
            ("P2", 2, 2),
            ("FE", 3, 3),
            ("P3", 2, 2),
        ]
        for fork in forks:
            assert {r.branch_index for r in get_relations(fork.step_id)} == set(range(fork.branch_count))

        # every item reached its own branch
        echoes = [
            next(r.state for r in get_branch_rows(forks[2].step_id, index) if r.name.endswith("] Scalar Echo"))
            for index in range(3)
        ]
        assert [echo[f"echo_{index}"] for index, echo in enumerate(echoes)] == [10, 20, 30]


@pytest.mark.workflow
@pytest.mark.parametrize(
    "branch_lengths",
    [
        pytest.param([1, 5, 3], id="short-long-medium"),
        pytest.param([5, 4, 3, 2, 1], id="descending"),
    ],
)
def test_uneven_branches_each_have_their_own_contiguous_order_ids(branch_lengths: list[int]) -> None:
    """Branches of very different length complete, and each has order_ids 0..N, its Start and Done row included."""
    # given
    offsets = [0, *accumulate(branch_lengths[:-1])]
    branches = tuple(_build_branch(length, offset) for length, offset in zip(branch_lengths, offsets))

    @workflow()
    def uneven_wf():
        return init >> parallel("Uneven", *branches) >> done

    with register_test_workflow(uneven_wf) as wf_table:
        # when
        run = run_on_worker(wf_table.name)

        # then
        assert_complete(run.result)
        state = run.result.unwrap()
        assert not {f"chain_{i}" for i in range(sum(branch_lengths))} & state.keys()

        (fork,) = _get_fork_steps(run.pstat.process_id)
        assert (fork.branch_count, fork.branches_completed) == (len(branch_lengths), len(branch_lengths))
        assert _branch_order_ids(fork.step_id, len(branch_lengths)) == [
            list(range(length + 2)) for length in branch_lengths
        ]


@pytest.mark.workflow
@pytest.mark.parametrize("item_count", [pytest.param(1, id="single-item"), pytest.param(20, id="twenty-items")])
def test_map_parallel_runs_every_item(item_count: int) -> None:
    """A map_parallel over one and over many items gives every item a branch that completes."""

    # given
    @workflow()
    def fan_out_wf():
        return init >> map_parallel("Fan out", "items", begin >> scalar_echo) >> done

    with register_test_workflow(fan_out_wf) as wf_table:
        # when
        run = run_process_on_worker(create_process_with_state(wf_table.name, {"items": list(range(item_count))}))

        # then
        assert_complete(run.result)
        (fork,) = _get_fork_steps(run.pstat.process_id)
        assert (fork.branch_count, fork.branches_completed) == (item_count, item_count)
        assert _branch_order_ids(fork.step_id, item_count) == [[0, 1, 2]] * item_count


@pytest.mark.workflow
def test_partial_db_state_consistent_after_failure() -> None:
    """One branch succeeds and one fails: the fork is persisted as failed and both branches are linked to it."""

    # given
    @workflow()
    def partial_fail_wf():
        return init >> parallel("Outer", begin >> ok_step, begin >> fail_inner) >> done

    with WorkflowInstanceForTests(partial_fail_wf, "partial_fail_wf"):
        # when
        run = run_on_worker("partial_fail_wf")

        # then
        assert_failed(run.result)
        (fork,) = _get_fork_steps(run.pstat.process_id)
        assert (fork.branch_count, fork.status) == (2, "failed")

        relations = get_relations(fork.step_id)
        assert {r.branch_index for r in relations} == {0, 1}
        statuses = {
            r.child_step.name.removeprefix(f"[Branch {r.branch_index}] "): r.child_step.status for r in relations
        }
        assert statuses["OK Step"] == "success"
        assert statuses["Failing Inner"] == "failed"
