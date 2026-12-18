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

"""Integration tests for parallel branch execution on the worker executor.

Tests exercise real DB persistence through the parallel execution path. The shared helper runs the parent workflow,
every branch task and the resume inside the test process, in the order of production but without Celery.

"""

import contextvars
from contextlib import contextmanager
from functools import partial
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update

from orchestrator.core.beta.parallel import (
    map_parallel,
    parallel,
)
from orchestrator.core.beta.parallel.branching import (
    branch_step_name,
)
from orchestrator.core.beta.parallel.executor import (
    _join,
    _process_was_stopped,
)
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.services.processes import (
    SYSTEM_USER,
    can_be_resumed,
    create_process,
    load_process,
    safe_logstep,
)
from orchestrator.core.settings import ExecutorType, app_settings
from orchestrator.core.testing import (
    WorkflowInstanceForTests,
    assert_complete,
    assert_failed,
)
from orchestrator.core.workflow import (
    Process,
    ProcessStatus,
    StepImportance,
    StepStatus,
    Success,
    begin,
    conditional,
    done,
    init,
    make_step_function,
    runwf,
    step,
    step_group,
    step_log_fn_var,
    workflow,
)
from test.helpers import get_main_log
from test.integration_tests.beta.parallel._worker_helpers import (
    WorkerRun,
    _RecordingTask,
    _ResumeRecorder,
    _run_branch_inline,
    abort_in_scope,
    create_process_with_state,
    end_process,
    get_branch_rows,
    get_fork_step,
    get_forks_of_group,
    get_relations,
    resume_on_worker,
    run_on_worker,
    run_process_on_worker,
    without_marker_rows,
)

# --- Step definitions ---


@step("Celery Branch A")
def cel_branch_a() -> dict:
    return {"cel_a": "done"}


@step("Celery Branch B")
def cel_branch_b() -> dict:
    return {"cel_b": "done"}


@step("Celery Failing Branch")
def cel_failing_branch() -> dict:
    raise ValueError("the branch failed")


@step("Seq Step")
def seq_step() -> dict:
    return {"seq": "done"}


@step("Final Step")
def final_step() -> dict:
    return {"final": "done"}


@step("Process FE Item")
def process_fe_item(item: object, item_index: int) -> dict:
    return {f"result_{item_index}": f"processed_{item}"}


@step("Use Port")
def use_port(port_id: str) -> dict:
    return {f"result_{port_id}": "done"}


@step("Seed FE Items")
def seed_fe_items() -> dict:
    return {"items": ["alpha", "beta", "gamma"]}


# --- Query helpers ---


def _get_step_row(process_id: object, name: str) -> ProcessStepTable:
    """Return the one step row of the main log that is named ``name``."""
    return db.session.scalars(
        select(ProcessStepTable).where(ProcessStepTable.process_id == process_id, ProcessStepTable.name == name)
    ).one()


def _get_all_steps(process_id: object) -> list[ProcessStepTable]:
    """Return all process steps ordered by creation."""
    return (
        db.session.query(ProcessStepTable)
        .filter(ProcessStepTable.process_id == process_id)
        .order_by(ProcessStepTable.step_id)
        .all()
    )


# --- Tests ---


def test_parallel_workflow_runs_the_step_after_the_group_once_and_completes() -> None:
    """A workflow with a parallel step completes: the step after the group runs once and the fork is logged once.

    The join asks for one resume of the parent. The fork row is the row of the group in the main log: there is no
    second row for the group, and the rows of the branches are branch rows of the fork.
    """

    # given
    final_calls: list[str] = []

    @step("Counted Final Step")
    def counted_final_step() -> dict:
        final_calls.append("called")
        return {"final": "done"}

    @workflow()
    def cel_full_wf():
        return (
            init
            >> seq_step
            >> parallel("full group", begin >> cel_branch_a, begin >> cel_branch_b)
            >> counted_final_step
            >> done
        )

    with WorkflowInstanceForTests(cel_full_wf, "cel_full_wf"):
        # when
        run = run_on_worker("cel_full_wf")

        # then
        assert_complete(run.result)
        assert final_calls == ["called"]
        assert run.resume_calls == [run.pstat.process_id]
        logged_step_names = [s.name for s, _process in run.step_log]
        assert "Counted Final Step" in logged_step_names
        assert logged_step_names[-1] == "Done"

        # The fork is the one row of the group in the main log, it is resolved and holds the state before the group
        db.session.expire_all()
        assert [(r.status, r.branch_count) for r in _get_all_steps(run.pstat.process_id) if r.name == "full group"] == [
            (StepStatus.SUCCESS, 2)
        ]
        fork_step = get_fork_step(run.pstat.process_id)
        assert fork_step.branches_completed == 2
        assert "cel_a" not in fork_step.state
        assert "cel_b" not in fork_step.state

        # The fork row links every branch step row, the Start and Done row of each branch included
        assert {cs.name for cs in fork_step.child_steps} == {
            branch_step_name(0, cel_branch_a.name),
            branch_step_name(1, cel_branch_b.name),
            branch_step_name(0, "Start"),
            branch_step_name(1, "Start"),
            branch_step_name(0, "Done"),
            branch_step_name(1, "Done"),
        }


def test_map_parallel_worker_dispatches_all_branches() -> None:
    """map_parallel on the worker executor must dispatch and execute every branch, not just the first."""

    # given
    call_log: list[int] = []

    @step("Track FE Item")
    def track_fe_item(item: object, item_index: int) -> dict:
        call_log.append(item_index)
        return {f"tracked_{item_index}": f"done_{item}"}

    @step("Seed FE Items Worker")
    def seed_fe_items_worker() -> dict:
        return {"items": ["x", "y", "z"]}

    @workflow()
    def fe_worker_wf():
        return init >> seed_fe_items_worker >> map_parallel("fe worker group", "items", begin >> track_fe_item) >> done

    with WorkflowInstanceForTests(fe_worker_wf, "fe_worker_wf"):
        # when
        run = run_on_worker("fe_worker_wf")

        # then
        assert_complete(run.result)

        # All 3 branches must have been called
        assert sorted(call_log) == [0, 1, 2], f"Expected branches 0,1,2 but got {call_log}"

        # DB: fork step must show all branches completed
        fork_step = get_fork_step(run.pstat.process_id)
        assert fork_step.branch_count == 3
        assert fork_step.branches_completed == 3

        # Each branch produced its expected key
        branch_states = [row.state for row in without_marker_rows(fork_step)]
        assert {f"tracked_{index}" for index in range(3)} <= {key for state in branch_states for key in state}

        # The join must have resolved the fork step and asked to resume the parent exactly once
        assert fork_step.status == "success"
        assert len(run.resume_calls) == 1, f"Expected exactly 1 resume call, got {len(run.resume_calls)}"
        assert run.resume_calls[0] == run.pstat.process_id


def test_parallel_branch_failure_does_not_retry_with_worker() -> None:
    """A failed parallel branch must result in a Failed workflow, not infinite retries.

    Verifies that:
    1. A workflow with a failing branch reaches terminal Failed state (not Waiting/retrying)
    2. The failing branch is called exactly once (no infinite retry)
    3. Steps after the failed parallel block are not executed
    4. The fork row of the group records the failure
    """

    # given
    fail_call_count = 0
    post_parallel_call_count = 0

    @step("Always Fail")
    def always_fail() -> dict:
        nonlocal fail_call_count
        fail_call_count += 1
        raise RuntimeError("Intentional branch failure")

    @step("Always Succeed")
    def always_succeed() -> dict:
        return {"ok": True}

    @step("After Parallel")
    def after_parallel() -> dict:
        nonlocal post_parallel_call_count
        post_parallel_call_count += 1
        return {"after": True}

    @workflow()
    def fail_worker_wf():
        return init >> parallel("fail group", begin >> always_fail, begin >> always_succeed) >> after_parallel >> done

    with WorkflowInstanceForTests(fail_worker_wf, "fail_worker_wf"):
        # when
        run = run_on_worker("fail_worker_wf")

        # then
        # Workflow must reach a terminal non-success state
        assert not run.result.issuccess(), f"Expected failure but got success: {run.result}"
        assert not run.result.iswaiting(), f"Workflow stuck in Waiting (retry loop?): {run.result}"
        assert run.result.isfailed(), f"Expected Failed but got: {run.result}"

        # The failing step must have been called exactly once — no retries
        assert fail_call_count == 1, f"Failing branch was called {fail_call_count} times, expected 1"

        # Steps after the failed parallel block must NOT have executed
        assert post_parallel_call_count == 0, (
            f"Post-parallel step was called {post_parallel_call_count} times, expected 0"
        )

        # Verify the step log shows the failure propagated from the parallel group
        logged_step_names = [s.name for s, _process in run.step_log]
        assert "After Parallel" not in logged_step_names, (
            f"After Parallel should not appear in step log: {logged_step_names}"
        )

        # The fork row records the failure
        fork_step = get_fork_step(run.pstat.process_id)
        assert fork_step.status == "failed"


def test_map_parallel_single_branch_failure_with_worker() -> None:
    """In map_parallel on the worker executor, one failing branch must fail the whole workflow.

    All branches must still execute (no short-circuit), but the final status is Failed and the fork row of the
    group records the failure.
    """

    # given
    executed_indices: list[int] = []

    @step("Maybe Fail Item")
    def maybe_fail_item(item: object, item_index: int) -> dict:
        executed_indices.append(item_index)
        if item == "poison":
            raise RuntimeError(f"Branch {item_index} hit poison item")
        return {f"result_{item_index}": f"ok_{item}"}

    @step("Seed With Poison")
    def seed_with_poison() -> dict:
        return {"items": ["good", "poison", "fine"]}

    @workflow()
    def fe_fail_worker_wf():
        return init >> seed_with_poison >> map_parallel("fe fail group", "items", begin >> maybe_fail_item) >> done

    with WorkflowInstanceForTests(fe_fail_worker_wf, "fe_fail_worker_wf"):
        # when
        run = run_on_worker("fe_fail_worker_wf")

        # then
        # Workflow must reach a terminal non-success state
        assert not run.result.issuccess(), f"Expected failure but got success: {run.result}"
        assert not run.result.iswaiting(), f"Workflow stuck in Waiting (retry loop?): {run.result}"
        assert run.result.isfailed(), f"Expected Failed but got: {run.result}"

        # All three foreach branches must have executed (no short-circuit)
        assert sorted(executed_indices) == [0, 1, 2], f"Expected all branches to run, got {executed_indices}"

        # The fork row records the failure
        fork_step = get_fork_step(run.pstat.process_id)
        assert fork_step.status == "failed"
        assert fork_step.branch_count == 3
        assert fork_step.branches_completed == 3


def test_load_process_continues_after_the_group_once_the_join_ran() -> None:
    """Between the join of a successful group and the resume, the recovered process continues after the group.

    The parent has saved that it waits and every branch has finished. The row of the group counts as its step, and
    the rows of the branches do not count as steps of the main workflow.
    """
    task = _RecordingTask()
    resumes = _ResumeRecorder()

    @workflow()
    def joined_wf():
        return init >> parallel("joined group", begin >> cel_branch_a, begin >> cel_branch_b) >> final_step >> done

    with WorkflowInstanceForTests(joined_wf, "joined_wf"):
        with (
            patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
            patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
            patch("orchestrator.core.services.processes.get_execution_context", return_value=resumes),
        ):
            pstat = create_process("joined_wf", [{}])
            assert runwf(pstat, partial(safe_logstep)).iswaiting()
            for args in task.dispatched:
                _run_branch_inline(*args)

        db.session.expire_all()
        remaining_step_names = [s.name for s in load_process(db.session.get_one(ProcessTable, pstat.process_id)).log]
        assert remaining_step_names == ["Final Step", "Done"]
        # The join asked for the resume of the parent, which has not been run here.
        assert resumes.process_ids == [pstat.process_id]


# --- Tests: parallel steps wrapped by conditional ---
#
# conditional() copies the wrapped step's attributes (functools.wraps), so the step tree walk sees the parallel step
# inside it. A worker can therefore look the parallel step up by its group name and rebuild its branch. A step group
# around a parallel step is rejected when the workflow is built (see test_engine.py).


def _assert_worker_dispatched_and_joined(run: WorkerRun, n_branches: int) -> None:
    """Assert that every branch ran on the worker path and that the join resumed the process exactly once."""
    assert_complete(run.result)

    fork_step = get_fork_step(run.pstat.process_id)
    assert fork_step.branch_count == n_branches
    assert fork_step.branches_completed == n_branches
    assert len(run.resume_calls) == 1, f"Expected exactly 1 resume call, got {len(run.resume_calls)}"
    assert run.resume_calls[0] == run.pstat.process_id


def test_parallel_inside_conditional_dispatches_on_worker() -> None:
    """A parallel step wrapped by conditional() dispatches and joins all branches on the worker executor."""
    par = parallel("conditional worker group", begin >> cel_branch_a, begin >> cel_branch_b)
    gated = conditional(lambda _state: True)(par)

    @workflow()
    def conditional_worker_wf():
        return init >> gated >> done

    with WorkflowInstanceForTests(conditional_worker_wf, "conditional_worker_wf"):
        _assert_worker_dispatched_and_joined(run_on_worker("conditional_worker_wf"), n_branches=2)


# --- Tests: the fork row, the Start rows and the branch tasks ---
#
# A parallel step commits its fork row and a Start row per branch before it sends a branch task. The relation row of a
# Start row holds the full input of its branch in `seed_state`, and a branch task carries only ids.


@step("Seed two items")
def seed_two_items() -> dict:
    return {"items": ["alpha", "beta"]}


@step("Seed ports")
def seed_ports() -> dict:
    return {"ports": [{"port_id": "p1"}, {"port_id": "p2"}]}


#: The steps up to and including the group, the name of the step before the group and the item seed per branch.
_SEEDED_GROUPS = [
    pytest.param(
        lambda: begin >> seq_step >> parallel("Seeded group", begin >> cel_branch_a, begin >> cel_branch_b),
        "Seq Step",
        [{}, {}],
        id="parallel",
    ),
    pytest.param(
        lambda: begin >> seed_two_items >> map_parallel("Seeded group", "items", begin >> process_fe_item),
        "Seed two items",
        [{"item": "alpha", "item_index": 0}, {"item": "beta", "item_index": 1}],
        id="map-parallel-with-scalar-items",
    ),
    pytest.param(
        lambda: begin >> seed_ports >> map_parallel("Seeded group", "ports", begin >> use_port),
        "Seed ports",
        [{"port_id": "p1"}, {"port_id": "p2"}],
        id="map-parallel-with-dict-items",
    ),
]


@pytest.mark.parametrize(("steps", "step_before_group", "item_seeds"), _SEEDED_GROUPS)
def test_fork_creation_writes_start_rows_with_the_full_seed(
    steps, step_before_group: str, item_seeds: list[dict]
) -> None:
    """Every branch starts with a Start row whose relation row holds the full input of the branch.

    The full input is the state the parallel step got, merged with the item seed for ``map_parallel``. The Start row
    itself holds only the item seed, which shows which item the branch handles. The branch tasks carry only ids.
    """

    # given
    @workflow()
    def seeded_wf():
        return init >> steps() >> done

    with WorkflowInstanceForTests(seeded_wf, "seeded_wf"):
        # when
        run = run_on_worker("seeded_wf")

        # then
        assert_complete(run.result)
        db.session.expire_all()
        process_id = run.pstat.process_id
        parent_state = _get_step_row(process_id, step_before_group).state
        fork_step = get_fork_step(process_id)
        assert fork_step.state == parent_state

        relations = get_relations(fork_step.step_id)
        start_relations = [rel for rel in relations if rel.order_id == 0]
        assert [rel.branch_index for rel in start_relations] == [0, 1]
        for rel, item_seed in zip(start_relations, item_seeds, strict=True):
            assert rel.child_step.name == branch_step_name(rel.branch_index, "Start")
            assert rel.child_step.status == StepStatus.SUCCESS
            assert rel.child_step.state == item_seed
            assert rel.seed_state == parent_state | item_seed

        # The full input is stored once: the rows the steps wrote come after the Start row and hold no seed. The
        # branch of each ends with its Done row.
        step_relations = [rel for rel in relations if rel.order_id > 0]
        assert all(rel.seed_state is None for rel in step_relations)
        assert sorted(rel.order_id for rel in step_relations) == [1, 1, 2, 2]

        # A branch task carries the process, the fork row, the branch index and the user, and nothing else.
        assert sorted(run.dispatched) == [
            (process_id, fork_step.step_id, 0, run.pstat.current_user),
            (process_id, fork_step.step_id, 1, run.pstat.current_user),
        ]


def test_process_is_awaiting_branches_while_branches_run() -> None:
    """The process awaits its branches from the moment the parent has saved until the last one has joined.

    While the branches run, the status does not accept a resume, so a retry cannot start the parallel step a second
    time. The last branch hands the process to the resume as `resumed`, which a resume does accept.
    """
    task = _RecordingTask()
    resumes = _ResumeRecorder()

    # given
    @workflow()
    def awaiting_wf():
        return init >> parallel("Awaiting group", begin >> cel_branch_a, begin >> cel_branch_b) >> done

    with WorkflowInstanceForTests(awaiting_wf, "awaiting_wf"):
        with (
            patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
            patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
            patch("orchestrator.core.services.processes.get_execution_context", return_value=resumes),
        ):
            pstat = create_process("awaiting_wf", [{}])

            # when: the parent has sent both branches and none has run yet
            assert runwf(pstat, partial(safe_logstep)).iswaiting()

            # then
            db.session.expire_all()
            process = db.session.get_one(ProcessTable, pstat.process_id)
            assert process.last_status == ProcessStatus.AWAITING_BRANCHES
            assert not can_be_resumed(process.last_status)
            fork_step = get_fork_step(pstat.process_id)
            assert fork_step.status == StepStatus.WAITING
            assert fork_step.branches_completed == 0

            # One branch finished; the other still runs.
            _run_branch_inline(*task.dispatched[0])
            db.session.expire_all()
            process = db.session.get_one(ProcessTable, pstat.process_id)
            assert process.last_status == ProcessStatus.AWAITING_BRANCHES
            assert not can_be_resumed(process.last_status)

            # The last branch finished and joined.
            _run_branch_inline(*task.dispatched[1])
            db.session.expire_all()
            process = db.session.get_one(ProcessTable, pstat.process_id)
            assert process.last_status == ProcessStatus.RESUMED
            assert can_be_resumed(process.last_status)

        # The join asked for the resume, which the stand-in accepted.
        assert resumes.process_ids == [pstat.process_id]


def test_retry_builds_seeds_from_the_new_attempt() -> None:
    """A retry builds the input of every new branch from the state of that attempt, not from the earlier fork.

    The first attempt fails on the second port. Before the retry, the stored state of the step before the group names
    another prefix, as it would when that step ran again. The retry inherits the first branch with its own rows and
    runs the second with the new prefix.
    """

    # given
    @step("Sets the prefix and the ports")
    def set_prefix_and_ports() -> dict:
        return {"prefix": "first", "ports": [{"port_id": "good"}, {"port_id": "bad"}]}

    attempts: list[str] = []

    @step("Fails on the bad port")
    def fails_on_the_bad_port(prefix: str, port_id: str) -> dict:
        attempts.append(port_id)
        if port_id == "bad" and attempts.count("bad") == 1:
            raise ValueError("bad port")
        return {"seen": prefix}

    @workflow()
    def retry_seed_wf():
        return (
            init
            >> set_prefix_and_ports
            >> map_parallel("Seeded again", "ports", begin >> fails_on_the_bad_port)
            >> done
        )

    with WorkflowInstanceForTests(retry_seed_wf, "retry_seed_wf"):
        run = run_on_worker("retry_seed_wf")
        assert run.result.isfailed()
        (first_fork,) = get_forks_of_group(run.pstat.process_id, "Seeded again")
        first_state = _get_step_row(run.pstat.process_id, set_prefix_and_ports.name).state

        # The state of the attempt changes before the retry.
        db.session.execute(
            update(ProcessStepTable)
            .where(
                ProcessStepTable.process_id == run.pstat.process_id,
                ProcessStepTable.name == set_prefix_and_ports.name,
            )
            .values(state=first_state | {"prefix": "second"})
        )
        db.session.commit()

        # when
        retry = resume_on_worker(run.pstat.process_id)

        # then
        assert_complete(retry.result)
        db.session.expire_all()
        (second_fork,) = [
            fork for fork in get_forks_of_group(run.pstat.process_id, "Seeded again") if fork != first_fork
        ]
        assert [(args[1], args[2]) for args in retry.dispatched] == [(second_fork.step_id, 1)]

        start_seeds = {
            rel.branch_index: rel.seed_state for rel in get_relations(second_fork.step_id) if rel.order_id == 0
        }
        assert start_seeds == {
            0: first_state | {"port_id": "good"},
            1: first_state | {"prefix": "second", "port_id": "bad"},
        }
        seen_prefixes = {
            rel.branch_index: rel.child_step.state["seen"]
            for rel in get_relations(second_fork.step_id)
            if rel.order_id > 0
        }
        assert seen_prefixes == {0: "first", 1: "second"}
        assert second_fork.state == first_state | {"prefix": "second"}


@pytest.mark.parametrize(
    ("steps", "item_keys"),
    [
        pytest.param(
            lambda: begin >> seed_fe_items >> map_parallel("Item keys group", "items", begin >> process_fe_item),
            {"item", "item_index"},
            id="scalar-items",
        ),
        pytest.param(
            lambda: begin >> seed_ports >> map_parallel("Item keys group", "ports", begin >> use_port),
            {"port_id"},
            id="dict-items",
        ),
    ],
)
def test_join_leaves_no_item_keys_in_the_main_state(steps, item_keys: set[str]) -> None:
    """The state after a map_parallel group is the state before it: no item key of a branch leaks into it.

    The join writes the state of the fork row, not the input of the branch that joined last.
    """
    seen_keys: list[list[str]] = []

    def lists_keys(state: dict) -> Process:
        seen_keys.append(sorted(state))
        return Success({})

    # given
    lists_the_keys = make_step_function(lists_keys, "Lists the keys of its state")

    @workflow()
    def item_keys_wf():
        return init >> steps() >> lists_the_keys >> done

    with WorkflowInstanceForTests(item_keys_wf, "item_keys_wf"):
        # when
        run = run_on_worker("item_keys_wf")

        # then
        assert_complete(run.result)
        assert len(seen_keys) == 1
        assert item_keys.isdisjoint(seen_keys[0])
        db.session.expire_all()
        fork_step = get_fork_step(run.pstat.process_id)
        assert item_keys.isdisjoint(fork_step.state)
        # The branches did get their item.
        branch_states = [row.state for row in without_marker_rows(fork_step)]
        assert any(item_key in state for state in branch_states for item_key in item_keys)


@pytest.mark.usefixtures("connection_pool_sessions")
def test_run_branch_without_a_start_row_raises() -> None:
    """A branch task of a fork row without a Start row for its branch fails before it runs a step.

    The Start row holds the input of the branch, so there is nothing to run the branch with.
    """

    # given
    @workflow()
    def no_start_row_wf():
        return init >> parallel("No start row group", begin >> cel_branch_a, begin >> cel_branch_b) >> done

    with WorkflowInstanceForTests(no_start_row_wf, "no_start_row_wf"):
        run = run_on_worker("no_start_row_wf")
        fork_step_id = get_fork_step(run.pstat.process_id).step_id
        db.session.execute(
            delete(ProcessStepRelationTable).where(ProcessStepRelationTable.parent_step_id == fork_step_id)
        )
        db.session.commit()

        # when / then
        with pytest.raises(ValueError, match=f"Fork step {fork_step_id} has no Start row for branch 0"):
            _run_branch_inline(run.pstat.process_id, fork_step_id, 0, run.pstat.current_user)


# --- Tests: a retry of a map_parallel group whose item list changed --- #
#
# The branches a retry inherits are the branches of the earlier fork that succeeded. A branch the new item list no
# longer has is left out, with its rows, and the fork row of the retry counts only the branches it still has.


@contextmanager
def failed_map_group(ports_after_retry: list[str]):
    """Run a map_parallel group over ``good``, ``bad`` and ``removed`` that fails on ``bad``, then change the ports.

    The branches of ``good`` and ``removed`` succeed in the first attempt and are candidates to inherit; ``bad``
    fails. Before the retry, the stored state names ``ports_after_retry`` instead.

    Yields the failed run, the fork row of that attempt, and the state the parallel step got in that attempt and in
    the retry.
    """

    @step("Sets the ports")
    def sets_ports() -> dict:
        return {"ports": [{"port_id": "good"}, {"port_id": "bad"}, {"port_id": "removed"}]}

    attempts: list[str] = []

    @step("Provisions a port")
    def provisions_port(port_id: str) -> dict:
        attempts.append(port_id)
        if port_id == "bad" and attempts.count("bad") == 1:
            raise ValueError("bad port")
        return {f"seen_{port_id}": True}

    @workflow()
    def changed_ports_wf():
        return init >> sets_ports >> map_parallel("Changed ports", "ports", begin >> provisions_port) >> done

    with WorkflowInstanceForTests(changed_ports_wf, "changed_ports_wf"):
        run = run_on_worker("changed_ports_wf")
        assert run.result.isfailed()
        (first_fork,) = get_forks_of_group(run.pstat.process_id, "Changed ports")
        state = _get_step_row(run.pstat.process_id, "Sets the ports").state

        db.session.execute(
            update(ProcessStepTable)
            .where(
                ProcessStepTable.process_id == run.pstat.process_id,
                ProcessStepTable.name == "Sets the ports",
            )
            .values(state=state | {"ports": [{"port_id": port} for port in ports_after_retry]})
        )
        db.session.commit()

        yield run, first_fork, state, state | {"ports": [{"port_id": port} for port in ports_after_retry]}


def test_retry_with_a_shorter_item_list_runs_the_branches_it_does_not_inherit():
    """A retry with fewer items inherits only the branches the new list still has, and runs the rest.

    The first attempt has three ports. The first and the third succeed, but the new list drops the third one, so its
    branch is neither inherited nor counted: the retry inherits the first branch, runs the second and completes on
    two branches.
    """
    with failed_map_group(["good", "other"]) as (run, first_fork, first_state, state):
        # when
        retry = resume_on_worker(run.pstat.process_id)

        # then
        assert_complete(retry.result)
        db.session.expire_all()
        second_fork = next(
            fork for fork in get_forks_of_group(run.pstat.process_id, "Changed ports") if fork != first_fork
        )
        assert second_fork.branch_count == 2
        assert second_fork.branches_completed == 2
        # Only the branch of the new item ran again; the branch of "good" kept its rows.
        assert [(args[1], args[2]) for args in retry.dispatched] == [(second_fork.step_id, 1)]
        start_seeds = {
            rel.branch_index: rel.seed_state for rel in get_relations(first_fork.step_id) if rel.order_id == 0
        }
        assert start_seeds == {
            0: first_state | {"port_id": "good"},
            1: first_state | {"port_id": "bad"},
            2: first_state | {"port_id": "removed"},
        }
        # The branch of "good" kept its rows. The branch of "removed" is not part of the new list: none of its rows
        # is copied, and it is not counted, so the fork completes on its two branches.
        inherited_rows = {rel.child_step_id for rel in get_relations(first_fork.step_id) if rel.branch_index == 0}
        removed_rows = {rel.child_step_id for rel in get_relations(first_fork.step_id) if rel.branch_index == 2}
        second_fork_rows = {rel.child_step_id for rel in get_relations(second_fork.step_id)}
        assert inherited_rows <= second_fork_rows
        assert removed_rows.isdisjoint(second_fork_rows)
        assert {rel.branch_index for rel in get_relations(second_fork.step_id)} == {0, 1}
        new_start_seeds = {
            rel.branch_index: rel.seed_state for rel in get_relations(second_fork.step_id) if rel.order_id == 0
        }
        assert new_start_seeds == {0: start_seeds[0], 1: state | {"port_id": "other"}}


def test_retry_where_every_branch_is_inherited_resolves_the_fork_when_it_is_created():
    """A retry whose item list only holds items that succeeded inherits every branch, so it runs none.

    The fork row of the retry is created as resolved: no branch task is sent, the process does not await its
    branches, and the workflow continues in the same run.
    """
    with failed_map_group(["good"]) as (run, first_fork, _first_state, state):
        # when
        retry = resume_on_worker(run.pstat.process_id)

        # then
        assert_complete(retry.result)
        assert retry.dispatched == []
        assert retry.resume_calls == []
        db.session.expire_all()
        second_fork = next(
            fork for fork in get_forks_of_group(run.pstat.process_id, "Changed ports") if fork != first_fork
        )
        assert second_fork.branch_count == 1
        assert second_fork.branches_completed == 1
        assert second_fork.status == StepStatus.SUCCESS
        assert second_fork.state == state
        assert [(row.name, row.status) for row in get_main_log(run.pstat.process_id)] == [
            ("Start", StepStatus.SUCCESS),
            ("Sets the ports", StepStatus.SUCCESS),
            ("Changed ports", StepStatus.FAILED),
            ("Changed ports", StepStatus.SUCCESS),
            ("Done", StepStatus.COMPLETE),
        ]
        inherited_rows = {rel.child_step_id for rel in get_relations(first_fork.step_id) if rel.branch_index == 0}
        assert {rel.child_step_id for rel in get_relations(second_fork.step_id)} == inherited_rows
        assert db.session.get_one(ProcessTable, run.pstat.process_id).last_status == ProcessStatus.COMPLETED


def test_an_abort_after_an_all_inherited_fork_was_created_is_not_undone():
    """An abort that commits after a retry created its fork resolved, and before the parent saves, stays in force.

    The parent then writes no row and no status, and the workflow does not continue after the group.
    """

    def abort_process_now(pstat, _task, _dispatched) -> None:
        abort_in_scope(pstat.process_id)

    with failed_map_group(["good"]) as (run, first_fork, _first_state, _state):
        # when
        retry = resume_on_worker(run.pstat.process_id, before_parent_save=abort_process_now)

        # then
        assert retry.result.isabort()
        assert retry.dispatched == []
        db.session.expire_all()
        process = db.session.get_one(ProcessTable, run.pstat.process_id)
        assert process.last_status == ProcessStatus.ABORTED
        assert process.last_step == "User Aborted"
        second_fork = next(
            fork for fork in get_forks_of_group(run.pstat.process_id, "Changed ports") if fork != first_fork
        )
        assert second_fork.status == StepStatus.SUCCESS
        main_log = get_main_log(run.pstat.process_id)
        assert main_log[-1].name == "User Aborted"
        assert [row.name for row in main_log].count("Done") == 0


def test_a_branch_step_named_start_is_not_the_start_row() -> None:
    """A step of a branch that is named "Start" is a step like any other.

    The Start row of a branch is told apart by the seed on its relation row, not by its name. The step named "Start"
    runs with the input of the branch and, once it has run, the branch is not pending any more.
    """

    # given
    @step("Start")
    def starts_the_branch(prefix: str) -> dict:
        return {"seen_prefix": prefix}

    @step("Ends the branch")
    def ends_the_branch() -> dict:
        return {}

    runs: list[bool] = []

    @step("Fails once")
    def fails_once() -> dict:
        if not runs:
            runs.append(True)
            raise ValueError("first attempt fails")
        return {}

    @workflow()
    def step_named_start_wf():
        return (
            init
            >> parallel("Step named Start", begin >> starts_the_branch >> ends_the_branch, begin >> fails_once)
            >> done
        )

    with WorkflowInstanceForTests(step_named_start_wf, "step_named_start_wf"):
        state = {"prefix": "env"}
        run = run_process_on_worker(create_process_with_state("step_named_start_wf", state))
        assert run.result.isfailed()
        first_fork = get_fork_step(run.pstat.process_id)

        # when
        retry = resume_on_worker(run.pstat.process_id)

        # then
        assert_complete(retry.result)
        db.session.expire_all()
        rows_named_start = sorted(
            (
                (rel.seed_state, rel.child_step.state)
                for rel in get_relations(first_fork.step_id)
                if rel.child_step.name == branch_step_name(0, "Start")
            ),
            key=lambda row: row[0] is not None,
        )
        # The Start row holds the seed on its relation row and nothing in its own state; the step named "Start" is
        # the other way round, and it got the input of the branch.
        assert [seed for seed, _ in rows_named_start] == [None, state]
        assert rows_named_start[0][1]["seen_prefix"] == "env"
        assert rows_named_start[1][1] == {}

        # The branch of the step named "Start" succeeded, so the retry inherits it and runs only the other branch.
        assert [args[2] for args in retry.dispatched] == [1]


# --- Tests: a step group inside a branch ---
#
# A step group logs its sub-steps through `step_log_fn_var`. A branch sets it to its own step logger, so the group
# writes one branch step row, which every sub-step replaces, and no row of the main log.


def test_step_group_inside_a_branch_logs_one_row_into_the_branch() -> None:
    """The group is one row of its branch, finished by its last sub-step, and the main log holds none of its steps."""

    # given
    @workflow()
    def group_in_branch_wf():
        group = step_group("G", begin >> cel_branch_a >> cel_branch_b, importance=StepImportance.HIGH)
        return init >> parallel("Group in branch", begin >> group, begin >> seq_step) >> done

    with WorkflowInstanceForTests(group_in_branch_wf, "group_in_branch_wf"):
        # when
        run = run_on_worker("group_in_branch_wf")

        # then
        assert_complete(run.result)
        db.session.expire_all()
        fork_step = get_fork_step(run.pstat.process_id)
        group_branch = get_branch_rows(fork_step.step_id, 0)
        assert [row.name for row in group_branch] == [branch_step_name(0, name) for name in ("Start", "G", "Done")]
        _start_row, group_row, done_row = group_branch
        assert (group_row.status, group_row.importance) == (StepStatus.SUCCESS, StepImportance.HIGH)
        assert {"cel_a", "cel_b"} <= group_row.state.keys()
        assert not [key for key in group_row.state if key.startswith("__") and key != "__last_step_started_at"]
        assert done_row.state == group_row.state
        assert [row.name for row in get_branch_rows(fork_step.step_id, 1)] == [
            branch_step_name(1, name) for name in ("Start", seq_step.name, "Done")
        ]
        assert [row.name for row in get_main_log(run.pstat.process_id)] == ["Start", "Group in branch", "Done"]


def test_step_group_inside_a_branch_whose_sub_step_fails_ends_the_branch_on_one_failed_row() -> None:
    """A failing sub-step fails the row of the group, and the steps after it do not run."""
    after_failure: list[str] = []

    @step("Fails in a group")
    def fails_in_a_group() -> dict:
        raise RuntimeError("sub-step failed")

    @step("After the failure")
    def after_the_failure() -> dict:
        after_failure.append("ran")
        return {}

    # given
    @workflow()
    def failing_group_in_branch_wf():
        group = step_group("G", begin >> cel_branch_a >> fails_in_a_group >> after_the_failure)
        return init >> parallel("Failing group in branch", begin >> group, begin >> seq_step) >> done

    with WorkflowInstanceForTests(failing_group_in_branch_wf, "failing_group_in_branch_wf"):
        # when
        run = run_on_worker("failing_group_in_branch_wf")

        # then
        assert_failed(run.result)
        assert after_failure == []
        db.session.expire_all()
        group_branch = get_branch_rows(get_fork_step(run.pstat.process_id).step_id, 0)
        assert [(row.name, row.status) for row in group_branch] == [
            (branch_step_name(0, "Start"), StepStatus.SUCCESS),
            (branch_step_name(0, "G"), StepStatus.FAILED),
        ]
        assert group_branch[-1].state["error"] == "sub-step failed"


def _context_with_a_step_logger_of_another_process() -> contextvars.Context:
    """Return a context in which a worker that ran another process earlier left its step logger behind."""

    def logger_of_another_process(step_, process):
        raise AssertionError(f"the branch logged {step_.name} through a step logger that it did not set")

    context = contextvars.Context()
    context.run(step_log_fn_var.set, logger_of_another_process)
    return context


@pytest.mark.parametrize(
    "make_context",
    [
        pytest.param(contextvars.Context, id="fresh-worker"),
        pytest.param(_context_with_a_step_logger_of_another_process, id="reused-worker"),
    ],
)
def test_step_group_inside_a_branch_logs_through_the_logger_of_its_branch_in_any_context(make_context) -> None:
    """A branch task does not depend on the step logger that its context holds, and it leaves that logger as it was."""
    task = _RecordingTask()

    # given
    @workflow()
    def group_in_context_wf():
        return (
            init
            >> parallel("Group in context", begin >> step_group("G", begin >> cel_branch_a), begin >> seq_step)
            >> done
        )

    with (
        WorkflowInstanceForTests(group_in_context_wf, "group_in_context_wf"),
        patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
        patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
        patch("orchestrator.core.services.processes.get_execution_context", return_value=_ResumeRecorder()),
    ):
        pstat = create_process("group_in_context_wf", [{}])
        runwf(pstat, partial(safe_logstep))
        context = make_context()
        logger_before = context.run(step_log_fn_var.get, None)

        # when
        for args in task.dispatched:
            context.run(_run_branch_inline, *args)

        # then
        assert context.run(step_log_fn_var.get, None) is logger_before
        db.session.expire_all()
        fork_step = get_fork_step(pstat.process_id)
        assert [row.name for row in get_branch_rows(fork_step.step_id, 0)] == [
            branch_step_name(0, name) for name in ("Start", "G", "Done")
        ]
        assert [row.name for row in get_main_log(pstat.process_id)] == ["Start", "Group in context"]


# --- Tests: a process that ended while its branches were queued or running ---


@contextmanager
def _sent_branches(*branches):
    """Run a parent with a parallel step over ``branches`` until it awaits them; yield its ids, fork row and tasks."""

    @workflow()
    def ended_wf():
        return init >> parallel("Ended group", *branches) >> final_step >> done

    task, resumes = _RecordingTask(), _ResumeRecorder()
    with (
        WorkflowInstanceForTests(ended_wf, "ended_wf"),
        patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
        patch("orchestrator.core.services.tasks.get_celery_task", return_value=task),
        patch("orchestrator.core.services.processes.get_execution_context", return_value=resumes),
    ):
        pstat = create_process("ended_wf", [{}])
        assert runwf(pstat, partial(safe_logstep)).iswaiting()
        db.session.expire_all()
        yield pstat.process_id, get_fork_step(pstat.process_id), task.dispatched, resumes


@pytest.mark.parametrize(
    ("stop_process", "ended_as"),
    [
        pytest.param(abort_in_scope, ProcessStatus.ABORTED, id="aborted"),
        pytest.param(partial(end_process, ended_as=ProcessStatus.COMPLETED), ProcessStatus.COMPLETED, id="completed"),
    ],
)
def test_branch_task_after_abort_runs_nothing(stop_process, ended_as) -> None:
    """A branch task that is delivered after its process ended writes no row, does not join and starts no resume."""
    # given: both branches were sent, and the process ended before either started
    with _sent_branches(begin >> cel_branch_a, begin >> cel_branch_b) as (process_id, fork_step, tasks, resumes):
        stop_process(process_id)

        # when
        for args in tasks:
            _run_branch_inline(*args)

        # then
        db.session.expire_all()
        assert [[row.name for row in get_branch_rows(fork_step.step_id, index)] for index in (0, 1)] == [
            [branch_step_name(index, "Start")] for index in (0, 1)
        ]
        assert db.session.get_one(ProcessStepTable, fork_step.step_id).branches_completed == 0
        assert db.session.get_one(ProcessStepTable, fork_step.step_id).status == StepStatus.WAITING
        assert db.session.get_one(ProcessTable, process_id).last_status == ended_as
        assert resumes.process_ids == []


def test_running_branch_stops_at_its_next_step_after_abort() -> None:
    """A step that is running when the abort commits finishes, and the branch writes nothing after its row."""

    @step("Aborts the process")
    def aborts_the_process() -> dict:
        abort_in_scope(abort_target[0])
        return {"aborted_it": True}

    abort_target: list = []

    # given
    with _sent_branches(begin >> aborts_the_process >> cel_branch_a, begin >> cel_branch_b) as (
        process_id,
        fork_step,
        tasks,
        resumes,
    ):
        abort_target.append(process_id)

        # when
        _run_branch_inline(*tasks[0])

        # then: the row of the running step is there, the next step and the Done row are not
        db.session.expire_all()
        assert [row.name for row in get_branch_rows(fork_step.step_id, 0)] == [
            branch_step_name(0, name) for name in ("Start", "Aborts the process")
        ]
        assert db.session.get_one(ProcessStepTable, fork_step.step_id).branches_completed == 0
        assert db.session.get_one(ProcessTable, process_id).last_status == ProcessStatus.ABORTED
        assert resumes.process_ids == []


@pytest.mark.parametrize(
    "branches",
    [
        pytest.param((begin >> cel_branch_a, begin >> cel_branch_b), id="success"),
        pytest.param((begin >> cel_branch_a, begin >> cel_failing_branch), id="failure"),
    ],
)
def test_join_of_an_aborted_process_continues_nothing_and_leaves_the_fork_waiting(branches) -> None:
    """The last branch that joins after the abort counts its branches and leaves the fork and the process as they are.

    The abort row follows the fork row, so the fork is no longer the latest row of the main log: it is not resolved.
    """
    # given: both branches are done, with their joins held back, and the process was aborted afterwards
    with _sent_branches(*branches) as (process_id, fork_step, tasks, resumes):
        with patch("orchestrator.core.beta.parallel.executor._join"):
            for args in tasks:
                _run_branch_inline(*args)
        abort_in_scope(process_id)
        db.session.expire_all()
        main_log = [row.name for row in get_main_log(process_id)]

        # when
        with db.database_scope():
            _join(process_id, fork_step.step_id, SYSTEM_USER)

        # then
        db.session.expire_all()
        resolved = db.session.get_one(ProcessStepTable, fork_step.step_id)
        assert (resolved.branches_completed, resolved.status) == (2, StepStatus.WAITING)
        process = db.session.get_one(ProcessTable, process_id)
        assert (process.last_status, process.failed_reason) == (ProcessStatus.ABORTED, None)
        assert [row.name for row in get_main_log(process_id)] == main_log
        assert resumes.process_ids == []


def test_process_was_stopped_leaves_no_open_transaction() -> None:
    """The read is its own transaction, so a branch step does not leave one open between its steps."""
    assert _process_was_stopped(uuid4()) is False
    assert not db.session.in_transaction()
