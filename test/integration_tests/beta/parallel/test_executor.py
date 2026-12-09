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

from functools import partial
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy.orm import selectinload

from orchestrator.core.beta.parallel import (
    map_parallel,
    parallel,
)
from orchestrator.core.beta.parallel.branching import (
    branch_step_name,
    collect_branch_results,
)
from orchestrator.core.beta.parallel.executor import (
    _atomic_increment_completed,
    _resolve_branch_from_db,
)
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.services.processes import create_process, load_process, safe_logstep
from orchestrator.core.settings import ExecutorType, app_settings
from orchestrator.core.testing import (
    WorkflowInstanceForTests,
    assert_complete,
)
from orchestrator.core.workflow import (
    begin,
    conditional,
    done,
    init,
    runwf,
    step,
    step_group,
    workflow,
)
from test.integration_tests.beta.parallel._worker_helpers import (
    WorkerRun,
    _RecordingTask,
    _ResumeRecorder,
    _run_branch_inline,
    run_on_worker,
)

# --- Step definitions ---


@step("Celery Branch A")
def cel_branch_a() -> dict:
    return {"cel_a": "done"}


@step("Celery Branch B")
def cel_branch_b() -> dict:
    return {"cel_b": "done"}


@step("Seq Step")
def seq_step() -> dict:
    return {"seq": "done"}


@step("Final Step")
def final_step() -> dict:
    return {"final": "done"}


@step("Process FE Item")
def process_fe_item(item: object, item_index: int) -> dict:
    return {f"result_{item_index}": f"processed_{item}"}


@step("Seed FE Items")
def seed_fe_items() -> dict:
    return {"items": ["alpha", "beta", "gamma"]}


# --- Query helpers ---


def _get_fork_step(process_id: object) -> ProcessStepTable:
    """Return the single fork step for a given process."""
    return (
        db.session.query(ProcessStepTable)
        .options(selectinload(ProcessStepTable.child_step_relations).selectinload(ProcessStepRelationTable.child_step))
        .filter(
            ProcessStepTable.process_id == process_id,
            ProcessStepTable.branch_count.isnot(None),
        )
        .one()
    )


def _get_all_steps(process_id: object) -> list[ProcessStepTable]:
    """Return all process steps ordered by creation."""
    return (
        db.session.query(ProcessStepTable)
        .filter(ProcessStepTable.process_id == process_id)
        .order_by(ProcessStepTable.step_id)
        .all()
    )


# --- Tests ---


def test_atomic_increment_completed_with_real_db() -> None:
    """Run a 2-branch parallel workflow, reset counter, then verify atomic increment."""

    # given
    @workflow()
    def cel_incr_wf():
        return init >> parallel("incr group", begin >> cel_branch_a, begin >> cel_branch_b) >> done

    with WorkflowInstanceForTests(cel_incr_wf, "cel_incr_wf"):
        run = run_on_worker("cel_incr_wf")
        assert_complete(run.result)

        fork_step = _get_fork_step(run.pstat.process_id)
        assert fork_step.branches_completed == 2
        assert fork_step.branch_count == 2

        # Reset counter to test _atomic_increment_completed directly
        fork_step.branches_completed = 0
        db.session.commit()

        # when
        first_completed, first_total = _atomic_increment_completed(fork_step.step_id)
        second_completed, second_total = _atomic_increment_completed(fork_step.step_id)

        # then
        assert (first_completed, first_total) == (1, 2)
        assert (second_completed, second_total) == (2, 2)
        # The function must not commit; its caller owns the transaction.
        assert db.session.in_transaction()


def test_resolve_branch_from_db_finds_correct_branch() -> None:
    """Resolve branch metadata from DB after running a parallel workflow."""

    # given
    @workflow()
    def cel_resolve_wf():
        return init >> parallel("resolve group", begin >> cel_branch_a, begin >> cel_branch_b) >> done

    with WorkflowInstanceForTests(cel_resolve_wf, "cel_resolve_wf"):
        run = run_on_worker("cel_resolve_wf")
        assert_complete(run.result)

        fork_step = _get_fork_step(run.pstat.process_id)

        # when
        parallel_step_0, branch_steps_0, wf_0 = _resolve_branch_from_db(fork_step.step_id, run.pstat.process_id, 0)

        # then
        assert parallel_step_0.name == "resolve group"
        assert len(branch_steps_0) > 0
        assert wf_0 is not None

        parallel_step_1, branch_steps_1, wf_1 = _resolve_branch_from_db(fork_step.step_id, run.pstat.process_id, 1)
        assert parallel_step_1.name == "resolve group"
        assert len(branch_steps_1) > 0
        assert wf_1 is not None


def test_resolve_branch_from_db_invalid_fork_step_raises() -> None:
    """Non-existent fork step ID raises ValueError."""
    with pytest.raises(ValueError, match="not found"):
        _resolve_branch_from_db(uuid4(), uuid4(), 0)


def test_map_parallel_branch_results_in_db() -> None:
    """map_parallel over 3 dict items creates 3 branches with correct per-item states."""

    # given
    @workflow()
    def cel_foreach_wf():
        return init >> seed_fe_items >> map_parallel("fe group", "items", begin >> process_fe_item) >> done

    with WorkflowInstanceForTests(cel_foreach_wf, "cel_foreach_wf"):
        run = run_on_worker("cel_foreach_wf")
        assert_complete(run.result)

        fork_step = _get_fork_step(run.pstat.process_id)

        # when
        branch_results = collect_branch_results(fork_step.step_id)

        # then
        assert len(branch_results) == 3

        # Verify branch indices
        assert set(branch_results) == {0, 1, 2}

        # Each branch should have processed its item
        all_state_keys = {key for result in branch_results.values() for key in result.unwrap()}
        assert "result_0" in all_state_keys
        assert "result_1" in all_state_keys
        assert "result_2" in all_state_keys


def test_full_parallel_workflow_db_state_after_completion() -> None:
    """Complete workflow with sequential and parallel steps creates correct DB state.

    The step log of the run holds the main workflow steps; the branch steps are branch rows in the database.
    """

    # given
    @workflow()
    def cel_full_wf():
        return (
            init
            >> seq_step
            >> parallel("full group", begin >> cel_branch_a, begin >> cel_branch_b)
            >> final_step
            >> done
        )

    with WorkflowInstanceForTests(cel_full_wf, "cel_full_wf"):
        # when
        run = run_on_worker("cel_full_wf")

        # then
        assert_complete(run.result)

        # Verify workflow sequence via the step log of the main workflow.
        # Note: the parallel group step uses __replace_last_state which replaces
        # the preceding step in the log, so seq_step is overwritten by "full group".
        logged_step_names = [s.name for s, _process in run.step_log]
        assert "Start" in logged_step_names
        assert "full group" in logged_step_names
        assert "Final Step" in logged_step_names
        assert "Done" in logged_step_names

        # Verify fork step persisted with correct counts
        fork_step = _get_fork_step(run.pstat.process_id)
        assert fork_step.branch_count == 2
        assert fork_step.branches_completed == 2

        # Verify fork step has child_steps via association proxy
        child_steps = list(fork_step.child_steps)
        assert len(child_steps) == 2

        child_names = {cs.name for cs in child_steps}
        assert child_names == {branch_step_name(0, cel_branch_a.name), branch_step_name(1, cel_branch_b.name)}

        # Verify branch steps are in DB
        all_db_steps = _get_all_steps(run.pstat.process_id)
        db_step_names = [s.name for s in all_db_steps]
        branch_step_names = [n for n in db_step_names if "[Branch" in n]
        assert len(branch_step_names) >= 2

        # Verify fork step stores initial_state (NOT merged branch results)
        assert fork_step.status == "success"
        assert "cel_a" not in fork_step.state
        assert "cel_b" not in fork_step.state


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
        fork_step = _get_fork_step(run.pstat.process_id)
        assert fork_step.branch_count == 3
        assert fork_step.branches_completed == 3

        # DB: all branch results must be present
        branch_results = collect_branch_results(fork_step.step_id)
        assert len(branch_results) == 3

        indices = set(branch_results)
        assert indices == {0, 1, 2}

        # Each branch produced its expected key
        all_state_keys = {key for result in branch_results.values() for key in result.unwrap()}
        assert "tracked_0" in all_state_keys
        assert "tracked_1" in all_state_keys
        assert "tracked_2" in all_state_keys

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
        fork_step = _get_fork_step(run.pstat.process_id)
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
        fork_step = _get_fork_step(run.pstat.process_id)
        assert fork_step.status == "failed"
        assert fork_step.branch_count == 3
        assert fork_step.branches_completed == 3


def test_resume_after_parallel_executes_remaining_steps() -> None:
    """After a parallel group completes on the worker executor, the resume runs the post-parallel steps.

    The worker helper runs the parent, the branch tasks and the resume that the join asks for, in the order of
    production. It covers two fixed bugs:
    1. load_process included fork/branch child steps, inflating stepcount in _recoverwf
    2. the join didn't update the main Waiting step to Success
    """

    # given
    resume_final_called = False

    @step("Resume Branch A")
    def resume_branch_a() -> dict:
        return {"ra": "done"}

    @step("Resume Branch B")
    def resume_branch_b() -> dict:
        return {"rb": "done"}

    @step("Resume Final Step")
    def resume_final_step() -> dict:
        nonlocal resume_final_called
        resume_final_called = True
        return {"final_resume": "done"}

    @workflow()
    def resume_worker_wf():
        return (
            init
            >> parallel("resume group", begin >> resume_branch_a, begin >> resume_branch_b)
            >> resume_final_step
            >> done
        )

    with WorkflowInstanceForTests(resume_worker_wf, "resume_worker_wf"):
        # when
        run = run_on_worker("resume_worker_wf")

        # then
        # The workflow must complete successfully
        assert_complete(run.result)

        # The join asked for exactly one resume of the parent, and the helper ran it
        assert len(run.resume_calls) == 1, f"Expected exactly 1 resume call, got {len(run.resume_calls)}"
        assert run.resume_calls[0] == run.pstat.process_id

        # The resume ran the step after the group and then finished the workflow
        logged_step_names = [s.name for s, _process in run.step_log]
        assert "Resume Final Step" in logged_step_names
        assert "Done" in logged_step_names

        # resume_final_step must have actually been called
        assert resume_final_called, "resume_final_step was never called — post-parallel steps were skipped"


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


def test_join_writes_no_duplicate_main_row() -> None:
    """The fork row IS the main-log row for the parallel step (no separate Waiting row).

    Previously safe_logstep wrote a Waiting row alongside the fork in worker mode, and
    ``_update_main_parallel_step`` was responsible for syncing them. With the unified
    design ``dispatch_branches`` sets ``__replace_last_state`` so safe_logstep
    overwrites the fork in-place, and ``_resolve_fork_step`` resolves the same row.
    """

    # given
    @step("Join Branch A")
    def join_branch_a() -> dict:
        return {"ja": "done"}

    @step("Join Branch B")
    def join_branch_b() -> dict:
        return {"jb": "done"}

    @workflow()
    def join_update_wf():
        return init >> parallel("join group", begin >> join_branch_a, begin >> join_branch_b) >> done

    with WorkflowInstanceForTests(join_update_wf, "join_update_wf"):
        # when
        run = run_on_worker("join_update_wf")

        # then
        assert_complete(run.result)

        rows = (
            db.session.query(ProcessStepTable)
            .filter(
                ProcessStepTable.process_id == run.pstat.process_id,
                ProcessStepTable.name == "join group",
            )
            .all()
        )
        assert len(rows) == 1, (
            f"expected exactly one row named 'join group' (the fork), got {len(rows)}: "
            f"{[(r.status, r.branch_count) for r in rows]}"
        )
        assert rows[0].branch_count == 2
        assert rows[0].status == "success"


def test_load_process_excludes_fork_and_branch_steps() -> None:
    """load_process must not include fork steps or branch child steps in the recovered log."""

    # given
    @workflow()
    def load_process_wf():
        return init >> parallel("lp group", begin >> cel_branch_a, begin >> cel_branch_b) >> final_step >> done

    with WorkflowInstanceForTests(load_process_wf, "load_process_wf"):
        # when
        run = run_on_worker("load_process_wf")

        # then
        assert_complete(run.result)

        # Verify fork/branch steps exist in DB (precondition)
        fork_step = _get_fork_step(run.pstat.process_id)
        assert fork_step is not None

        # load_process should recover correctly despite fork/branch steps in DB
        process = db.session.get(ProcessTable, run.pstat.process_id)
        assert process is not None
        loaded = load_process(process)

        # The recovered state should be Complete (workflow finished)
        assert loaded.state.iscomplete(), f"Expected Complete state, got: {loaded.state}"
        assert len(loaded.log) == 0, f"Expected no remaining steps, got: {[s.name for s in loaded.log]}"


# --- Tests: parallel steps wrapped by conditional or step_group ---
#
# Both wrappers expose the parallel step to the step tree walk: conditional() copies the wrapped step's attributes
# (functools.wraps), and step_group/callback_step keep their sub steps on ``Step.sub_steps``. A worker can therefore
# look the parallel step up by its group name and rebuild its branch.


def _assert_worker_dispatched_and_joined(run: WorkerRun, n_branches: int) -> None:
    """Assert that every branch ran on the worker path and that the join resumed the process exactly once."""
    assert_complete(run.result)

    fork_step = _get_fork_step(run.pstat.process_id)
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


@pytest.mark.xfail(
    reason=(
        "Known gap, to be tracked in https://github.com/workfloworchestrator/orchestrator-core/issues/1780: a parallel "
        "step inside a step group leaves a second row in the main step log, so the resume after the join skips the "
        "next step"
    ),
    strict=True,
)
def test_parallel_inside_step_group_dispatches_on_worker() -> None:
    """A parallel step inside step_group dispatches and joins all branches on the worker executor.

    The branches run and the join resumes the parent once, but the workflow does not complete: the step group has
    written its own row before the parallel step wrote the row of the group, so the recovered workflow counts one
    step too many and skips the step after the step group. This test checks for a completed workflow until that is
    fixed.
    """
    group = step_group(
        "worker group wrapper", begin >> parallel("grouped worker", begin >> cel_branch_a, begin >> cel_branch_b)
    )

    @workflow()
    def step_group_worker_wf():
        return init >> group >> done

    with WorkflowInstanceForTests(step_group_worker_wf, "step_group_worker_wf"):
        _assert_worker_dispatched_and_joined(run_on_worker("step_group_worker_wf"), n_branches=2)
