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

"""Integration tests for parallel step DB persistence.

These tests verify that fork steps and branch step relations are
correctly persisted in the database during parallel workflow execution.

"""

import contextlib
from uuid import UUID, uuid4

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from orchestrator.core.beta.parallel import (
    map_parallel,
    parallel,
)
from orchestrator.core.beta.parallel.branching import (
    BRANCH_MARKER_KEY,
    BranchProgress,
    branch_progress,
    branch_step_name,
)
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.testing import WorkflowInstanceForTests, assert_complete
from orchestrator.core.workflow import (
    BranchKind,
    begin,
    done,
    init,
    step,
    workflow,
)
from test.integration_tests.beta.parallel._worker_helpers import (
    get_fork_step,
    get_relations,
    run_on_worker,
)

WAITING_FORKS_INDEX = "ix_process_steps_waiting_forks"


@step("Int Branch A")
def int_branch_a() -> dict:
    return {"int_a": "done"}


@step("Int Branch B")
def int_branch_b() -> dict:
    return {"int_b": "done"}


@step("Branch A Step 1")
def branch_a1() -> dict:
    return {"a1": "done"}


@step("Branch A Step 2")
def branch_a2(a1: str) -> dict:
    return {"a2": f"{a1}_continued"}


@step("Branch B Step 1")
def branch_b1() -> dict:
    return {"b1": "done"}


@step("Branch B Step 2")
def branch_b2(b1: str) -> dict:
    return {"b2": f"{b1}_continued"}


@step("Process Item")
def process_item(item: object, item_index: int) -> dict:
    return {f"result_{item_index}": f"processed_{item}"}


@pytest.fixture()
def parallel_workflow_run():
    """Run a canonical two-branch parallel workflow on the worker executor and yield the run."""

    @workflow()
    def parallel_db_wf():
        return init >> parallel("DB test group", begin >> int_branch_a, begin >> int_branch_b) >> done

    with WorkflowInstanceForTests(parallel_db_wf, "parallel_db_wf"):
        run = run_on_worker("parallel_db_wf")
        assert_complete(run.result)
        yield run


@pytest.mark.workflow
def test_fork_step_created_with_branch_count(parallel_workflow_run) -> None:
    pstat = parallel_workflow_run.pstat
    fork_steps = (
        db.session.query(ProcessStepTable)
        .filter(
            ProcessStepTable.process_id == pstat.process_id,
            ProcessStepTable.branch_count.isnot(None),
        )
        .all()
    )
    assert len(fork_steps) == 1
    assert fork_steps[0].branch_count == 2
    assert fork_steps[0].branches_completed == 2
    assert fork_steps[0].branch_kind == BranchKind.PARALLEL


@pytest.mark.workflow
def test_ordinary_steps_have_no_branch_kind(parallel_workflow_run) -> None:
    pstat = parallel_workflow_run.pstat
    fork_step = get_fork_step(pstat.process_id)
    child_ids = {rel.child_step_id for rel in get_relations(fork_step.step_id)}
    others = (
        db.session.query(ProcessStepTable)
        .filter(ProcessStepTable.process_id == pstat.process_id, ProcessStepTable.step_id != fork_step.step_id)
        .all()
    )
    assert others
    assert all(s.branch_kind is None and s.branch_count is None for s in others)
    assert child_ids <= {s.step_id for s in others}


@pytest.mark.workflow
def test_branch_steps_linked_via_relation_table(parallel_workflow_run) -> None:
    pstat = parallel_workflow_run.pstat
    fork_step = get_fork_step(pstat.process_id)

    relations = get_relations(fork_step.step_id)
    assert len(relations) >= 2
    branch_indices = {rel.branch_index for rel in relations}
    assert branch_indices == {0, 1}


@pytest.mark.workflow
def test_branch_step_names_include_branch_index(parallel_workflow_run) -> None:
    pstat = parallel_workflow_run.pstat
    branch_steps = (
        db.session.query(ProcessStepTable)
        .filter(
            ProcessStepTable.process_id == pstat.process_id,
            ProcessStepTable.name.like("[Branch %]%"),
        )
        .order_by(ProcessStepTable.name)
        .all()
    )
    assert len(branch_steps) >= 2
    names = [s.name for s in branch_steps]
    assert branch_step_name(0, int_branch_a.name) in names
    assert branch_step_name(1, int_branch_b.name) in names


# --- New tests ---


@pytest.mark.workflow
def test_fork_step_status_is_success_after_completion(parallel_workflow_run) -> None:
    """Verify fork step status is 'success' and state is the initial (pre-parallel) state."""
    pstat = parallel_workflow_run.pstat
    fork_step = get_fork_step(pstat.process_id)

    assert fork_step.status == "success"
    assert fork_step.state is not None
    # Fork step stores initial_state, NOT merged branch results
    assert "int_a" not in fork_step.state
    assert "int_b" not in fork_step.state


@pytest.mark.workflow
def test_fork_step_child_steps_via_association_proxy(parallel_workflow_run) -> None:
    """Verify fork_step.child_steps returns branch step objects with correct states."""
    pstat = parallel_workflow_run.pstat
    fork_step = get_fork_step(pstat.process_id)

    child_steps = list(fork_step.child_steps)
    # Each branch has a Start row, the row of its step and a Done row.
    assert len(child_steps) == 6

    child_names = {cs.name for cs in child_steps}
    assert child_names == {
        branch_step_name(0, int_branch_a.name),
        branch_step_name(1, int_branch_b.name),
        branch_step_name(0, "Start"),
        branch_step_name(1, "Start"),
        branch_step_name(0, "Done"),
        branch_step_name(1, "Done"),
    }

    for cs in child_steps:
        assert cs.status == ("complete" if cs.name.endswith("] Done") else "success")
        assert cs.process_id == pstat.process_id


@pytest.mark.workflow
def test_multi_step_branches_create_ordered_relations() -> None:
    """Workflow with 2 branches of 2 steps each creates 8 relation rows with sequential order_ids.

    Each branch has a Start row before its two steps and a Done row after them.
    """

    # given
    @workflow()
    def multi_step_branch_wf():
        return (
            init
            >> parallel("Multi step branches", begin >> branch_a1 >> branch_a2, begin >> branch_b1 >> branch_b2)
            >> done
        )

    with WorkflowInstanceForTests(multi_step_branch_wf, "multi_step_branch_wf"):
        # when
        run = run_on_worker("multi_step_branch_wf")

        # then
        assert_complete(run.result)

        fork_step = get_fork_step(run.pstat.process_id)
        relations = get_relations(fork_step.step_id)

        assert len(relations) == 8

        branch_0_rels = [r for r in relations if r.branch_index == 0]
        branch_1_rels = [r for r in relations if r.branch_index == 1]
        assert len(branch_0_rels) == 4
        assert len(branch_1_rels) == 4

        # order_ids should be sequential within each branch
        branch_0_orders = [r.order_id for r in branch_0_rels]
        branch_1_orders = [r.order_id for r in branch_1_rels]
        assert branch_0_orders == [0, 1, 2, 3]
        assert branch_1_orders == [0, 1, 2, 3]


@pytest.mark.workflow
def test_branch_step_states_contain_branch_results(parallel_workflow_run) -> None:
    """Branch step rows contain the state produced by each branch."""
    pstat = parallel_workflow_run.pstat
    fork_step = get_fork_step(pstat.process_id)

    relations = get_relations(fork_step.step_id)
    child_step_ids = {rel.child_step_id for rel in relations}

    branch_steps = db.session.query(ProcessStepTable).filter(ProcessStepTable.step_id.in_(child_step_ids)).all()
    states = [s.state for s in branch_steps]

    # One branch should have produced int_a, the other int_b
    all_keys = {k for state in states for k in state}
    assert "int_a" in all_keys
    assert "int_b" in all_keys


@pytest.mark.workflow
def test_map_parallel_creates_per_item_branch_relations() -> None:
    """map_parallel over 3 items creates 3 branches with correct tracking."""

    # given
    @step("Seed Items")
    def seed_items() -> dict:
        return {"items": ["alpha", "beta", "gamma"]}

    @workflow()
    def foreach_wf():
        return init >> seed_items >> map_parallel("Per item", "items", begin >> process_item) >> done

    with WorkflowInstanceForTests(foreach_wf, "foreach_wf"):
        # when
        run = run_on_worker("foreach_wf")

        # then
        assert_complete(run.result)

        fork_step = get_fork_step(run.pstat.process_id)
        assert fork_step.branch_count == 3
        assert fork_step.branches_completed == 3
        assert fork_step.branch_kind == BranchKind.MAP_PARALLEL

        relations = get_relations(fork_step.step_id)
        branch_indices = {rel.branch_index for rel in relations}
        assert branch_indices == {0, 1, 2}


@pytest.mark.workflow
def test_cascade_delete_removes_branch_relations(parallel_workflow_run) -> None:
    """Deleting the fork step cascade-deletes all relation rows."""
    pstat = parallel_workflow_run.pstat
    fork_step = get_fork_step(pstat.process_id)
    fork_step_id = fork_step.step_id

    # Verify relations exist before deletion
    relations_before = get_relations(fork_step_id)
    assert len(relations_before) >= 2

    db.session.delete(fork_step)
    db.session.flush()

    relations_after = (
        db.session.query(ProcessStepRelationTable)
        .filter(ProcessStepRelationTable.parent_step_id == fork_step_id)
        .count()
    )
    assert relations_after == 0


# --- Fork column check constraint (migration 18a7c2676fd3) ---


@pytest.fixture()
def empty_process(test_workflow) -> UUID:
    """A process without steps, to hang test step rows on."""
    process_id = uuid4()
    db.session.add(ProcessTable(process_id=process_id, workflow_id=test_workflow.workflow_id, last_status="created"))
    db.session.commit()
    return process_id


@pytest.mark.parametrize(
    "branch_kind,branch_count",
    [
        pytest.param(BranchKind.PARALLEL, 2, id="fork-step-both-set"),
        pytest.param(None, None, id="ordinary-step-neither-set"),
    ],
)
def test_step_accepts_both_or_neither_fork_column(empty_process, branch_kind, branch_count) -> None:
    step_row = ProcessStepTable(
        process_id=empty_process,
        name="Step",
        status="success",
        state={},
        branch_kind=branch_kind,
        branch_count=branch_count,
    )

    db.session.add(step_row)
    db.session.commit()

    assert db.session.get(ProcessStepTable, step_row.step_id) is not None


@pytest.mark.parametrize(
    "branch_kind,branch_count",
    [
        pytest.param(BranchKind.PARALLEL, None, id="kind-without-count"),
        pytest.param(None, 2, id="count-without-kind"),
    ],
)
def test_step_rejects_half_set_fork_columns(empty_process, branch_kind, branch_count) -> None:
    """The check constraint from migration 18a7c2676fd3 refuses a step with only one of the fork columns."""
    with (
        pytest.raises(IntegrityError, match="ck_process_steps_branch_kind_count_set_together"),
        db.session.begin_nested(),
    ):
        db.session.add(
            ProcessStepTable(
                process_id=empty_process,
                name="Half set",
                status="success",
                state={},
                branch_kind=branch_kind,
                branch_count=branch_count,
            )
        )
        db.session.flush()


def test_parallel_run_writes_no_half_set_fork_rows(parallel_workflow_run) -> None:
    """Every step of a parallel run satisfies the fork-column check constraint."""
    pstat = parallel_workflow_run.pstat

    half_set = db.session.execute(
        text(
            "SELECT name FROM process_steps "
            "WHERE pid = :pid AND ((branch_kind IS NULL) IS DISTINCT FROM (branch_count IS NULL))"
        ),
        {"pid": pstat.process_id},
    ).all()

    assert half_set == []


# --- One row per branch position (migration 18a7c2676fd3) ---


@pytest.mark.parametrize(
    "branch_index,order_id,accepted",
    [
        pytest.param(0, 1, True, id="next-position"),
        pytest.param(1, 0, True, id="same-position-in-another-branch"),
        pytest.param(0, 0, False, id="same-position-in-the-same-branch"),
    ],
)
def test_relation_takes_a_branch_position_only_once(empty_process, branch_index, order_id, accepted) -> None:
    """The unique constraint from migration 18a7c2676fd3 keeps one relation row per position of a branch."""
    fork_row, first_row, second_row = (
        ProcessStepTable(process_id=empty_process, name=name, status="success", state={})
        for name in ("Fork", "First", "Second")
    )
    db.session.add_all([fork_row, first_row, second_row])
    db.session.flush()
    db.session.add(
        ProcessStepRelationTable(
            parent_step_id=fork_row.step_id, child_step_id=first_row.step_id, order_id=0, branch_index=0
        )
    )
    db.session.flush()

    with (
        contextlib.nullcontext()
        if accepted
        else pytest.raises(IntegrityError, match="uq_process_step_relations_branch_position"),
        db.session.begin_nested(),
    ):
        db.session.add(
            ProcessStepRelationTable(
                parent_step_id=fork_row.step_id,
                child_step_id=second_row.step_id,
                order_id=order_id,
                branch_index=branch_index,
            )
        )
        db.session.flush()


def test_process_step_relations_has_no_index_duplicating_the_primary_key() -> None:
    """The primary key of process_step_relations already enforces what the index enforced."""
    names = {i["name"] for i in inspect(db.engine).get_indexes("process_step_relations")}

    assert "process_step_relation_p_c_o_ix" not in names


def test_process_steps_has_no_index_on_waiting_forks() -> None:
    """The upgrade adds no index to process_steps: building it scans the table under an exclusive lock."""
    names = {i["name"] for i in inspect(db.engine).get_indexes("process_steps")}

    assert WAITING_FORKS_INDEX not in names


# --- The classification of the branches reads no state (see branch_progress) ---

_START, _OK, _FAILED, _SUSPENDED, _DONE = "start", "ok", "failed", "suspended", "done"
_PAUSED, _RESUMED = "paused", "resumed"

#: Per kind of row: its status, the state it holds, and whether it is the Start row, which holds a seed.
_ROWS = {
    _START: ("success", {"item": 1}, True),
    _OK: ("success", {"x": 1}, False),
    _FAILED: ("failed", {"error": "boom"}, False),
    _SUSPENDED: ("suspend", {"x": 1}, False),
    _DONE: ("complete", {"x": 1}, False),
    _PAUSED: ("suspend", {BRANCH_MARKER_KEY: "paused"}, False),
    _RESUMED: ("success", {BRANCH_MARKER_KEY: "resumed"}, False),
}


@pytest.mark.parametrize(
    "branches, expected",
    [
        pytest.param([[_START]], [BranchProgress.PENDING], id="start"),
        pytest.param([[_START, _OK]], [BranchProgress.RUNNING], id="step"),
        pytest.param([[_START, _OK, _DONE]], [BranchProgress.DONE], id="done"),
        pytest.param([[_START, _FAILED]], [BranchProgress.FAILED], id="failed"),
        pytest.param([[_START, _SUSPENDED]], [BranchProgress.FAILED], id="a-step-that-suspends-fails"),
        pytest.param([[_START, _OK, _PAUSED]], [BranchProgress.PAUSED], id="paused-after-a-step"),
        pytest.param([[_START, _PAUSED]], [BranchProgress.PAUSED], id="paused-before-the-first-step"),
        pytest.param([[_START, _OK, _PAUSED, _RESUMED]], [BranchProgress.PENDING], id="resumed-after-a-step"),
        pytest.param([[_START, _PAUSED, _RESUMED]], [BranchProgress.PENDING], id="resumed-before-the-first-step"),
        pytest.param([[_START, _FAILED, _PAUSED, _RESUMED]], [BranchProgress.FAILED], id="failed-before-the-markers"),
        pytest.param([[_START, _DONE, _PAUSED, _RESUMED]], [BranchProgress.DONE], id="done-before-the-markers"),
        pytest.param([[_START, _OK, _PAUSED, _RESUMED, _OK]], [BranchProgress.RUNNING], id="a-step-after-the-markers"),
        pytest.param(
            [[_START], [_START, _OK, _DONE], [_START, _OK, _FAILED], [_START, _PAUSED]],
            [BranchProgress.PENDING, BranchProgress.DONE, BranchProgress.FAILED, BranchProgress.PAUSED],
            id="every-branch-on-its-own-latest-rows",
        ),
    ],
)
def test_branch_progress_classifies_the_branches_without_loading_their_rows(
    empty_process, branches: list[list[str]], expected: list[BranchProgress]
) -> None:
    """The progress of each branch is what the full rows of its history say, and no row is loaded to tell.

    The join runs under the lock of the fork row, so it must not read the state of every row of every branch: only the
    status, the marker and the seed of the latest rows are read, and the id of the latest step row of each branch is
    returned for a caller that needs its state.
    """
    # given: the rows of each branch, in the order they were written
    fork_row = ProcessStepTable(process_id=empty_process, name="Fork", status="waiting", state={})
    db.session.add(fork_row)
    db.session.flush()
    step_ids: list[list[UUID]] = []
    for branch_index, kinds in enumerate(branches):
        rows = [
            ProcessStepTable(process_id=empty_process, name=kind, status=status, state=state)
            for kind, (status, state, _is_start) in ((kind, _ROWS[kind]) for kind in kinds)
        ]
        db.session.add_all(rows)
        db.session.flush()
        db.session.add_all(
            ProcessStepRelationTable(
                parent_step_id=fork_row.step_id,
                child_step_id=row.step_id,
                order_id=order_id,
                branch_index=branch_index,
                seed_state=row.state if _ROWS[kind][2] else None,
            )
            for order_id, (kind, row) in enumerate(zip(kinds, rows, strict=True))
        )
        step_ids.append([row.step_id for row in rows])
    db.session.flush()
    db.session.expunge_all()

    # when
    progress = branch_progress(fork_row.step_id)

    # then: the progress is told, with the latest step row of each branch, and nothing was loaded
    assert [progress[index][0] for index in range(len(branches))] == expected
    latest_step_ids = [
        ids[max(position for position, kind in enumerate(kinds) if kind not in (_PAUSED, _RESUMED))]
        for ids, kinds in zip(step_ids, branches, strict=True)
    ]
    assert [progress[index][1] for index in range(len(branches))] == latest_step_ids
    assert not db.session.identity_map
