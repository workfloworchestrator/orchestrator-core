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

"""Regression tests for parallel step retry semantics.

Covers three bugs surfaced by the SURF orchestrator parallel-demo workflow:

1. A failed parallel step must not leave a duplicate "main-log" row for the
   parallel step in addition to the fork row, so a query by name on a failed
   parallel step finds two rows.
2. ``create_fork_step`` is non-idempotent across retries: each retry inserts
   a fresh fork row, leaving the original fork (and its branch children)
   orphaned alongside the new one.
3. ``_update_main_parallel_step`` only matches ``status == WAITING``. After a
   failed retry, the old main-log row sits in ``failed`` state and is never
   updated to reflect the retry outcome.

"""

import pytest
from sqlalchemy.orm import selectinload

from orchestrator.core.beta.parallel import parallel
from orchestrator.core.beta.parallel.branching import (
    branch_step_name,
)
from orchestrator.core.db import ProcessStepTable, db
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.testing import WorkflowInstanceForTests
from orchestrator.core.workflow import (
    begin,
    done,
    init,
    step,
    workflow,
)
from test.integration_tests.beta.parallel._worker_helpers import resume_on_worker, run_on_worker


@step("Always Succeeds A")
def always_succeeds_a() -> dict:
    return {"a": "ok"}


def _rows_with_name(process_id, name: str) -> list[ProcessStepTable]:
    """All process step rows for this process with the given name (any kind)."""
    return (
        db.session.query(ProcessStepTable)
        .filter(ProcessStepTable.process_id == process_id, ProcessStepTable.name == name)
        .all()
    )


def _fork_rows(process_id, name: str) -> list[ProcessStepTable]:
    """Fork rows (rows carrying parallel branch metadata) for this group on this process."""
    return (
        db.session.query(ProcessStepTable)
        .options(selectinload(ProcessStepTable.child_step_relations).selectinload(ProcessStepRelationTable.child_step))
        .filter(
            ProcessStepTable.process_id == process_id,
            ProcessStepTable.name == name,
            ProcessStepTable.branch_count.isnot(None),
        )
        .all()
    )


@pytest.mark.workflow
def test_failure_does_not_duplicate_main_log_row() -> None:
    """Bug 1: a failed parallel step must not leave two rows for the same name.

    Before the fix: the fork row stays as one row, and ``safe_logstep`` writes a second
    row with the same name carrying the worst-branch error state. After the fix: exactly
    one row exists for the parallel group name (the fork row, which doubles as the
    main-log entry for the parallel step).
    """

    # given
    @step("Boom")
    def boom() -> dict:
        raise ValueError("boom")

    @workflow()
    def failing_wf():
        return init >> parallel("Fan out", begin >> always_succeeds_a, begin >> boom) >> done

    with WorkflowInstanceForTests(failing_wf, "failing_wf"):
        # when
        run = run_on_worker("failing_wf")

        # then
        assert run.result.isfailed(), f"expected failed, got {run.result}"

        rows = _rows_with_name(run.pstat.process_id, "Fan out")
        assert len(rows) == 1, (
            f"expected exactly one row named 'Fan out', got {len(rows)}: {[(r.status, r.branch_count) for r in rows]}"
        )


@pytest.mark.workflow
def test_retry_preserves_history_and_only_reruns_failed_branches() -> None:
    """Retry must skip branches that already succeeded and preserve their prior rows.

    The ``always_succeeds`` branch must run exactly once across both attempts; the
    flaky branch must run twice (once failed, once succeeded). All four child
    rows (1 success + 1 failed + 1 success) are kept in the DB.
    """
    # given
    invocations: dict[str, int] = {"good": 0, "flaky": 0}

    @step("Counted Good")
    def counted_good() -> dict:
        invocations["good"] += 1
        return {"good": "ok"}

    @step("Counted Flaky")
    def counted_flaky() -> dict:
        invocations["flaky"] += 1
        if invocations["flaky"] == 1:
            raise ValueError("first attempt fails")
        return {"flaky": "ok"}

    @workflow()
    def selective_retry_wf():
        return init >> parallel("Fan out", begin >> counted_good, begin >> counted_flaky) >> done

    with WorkflowInstanceForTests(selective_retry_wf, "selective_retry_wf"):
        run = run_on_worker("selective_retry_wf")
        assert run.result.isfailed()

        # when
        retry = resume_on_worker(run.pstat.process_id)

        # then
        assert retry.result.iscomplete()

        assert invocations["good"] == 1, f"good branch should run once, ran {invocations['good']} times"
        assert invocations["flaky"] == 2, f"flaky branch should run twice, ran {invocations['flaky']} times"

        good_rows = (
            db.session.query(ProcessStepTable)
            .filter(
                ProcessStepTable.process_id == run.pstat.process_id,
                ProcessStepTable.name == branch_step_name(0, "Counted Good"),
            )
            .all()
        )
        flaky_rows = (
            db.session.query(ProcessStepTable)
            .filter(
                ProcessStepTable.process_id == run.pstat.process_id,
                ProcessStepTable.name == branch_step_name(1, "Counted Flaky"),
            )
            .all()
        )
        assert len(good_rows) == 1, f"good branch row should appear once, found {len(good_rows)}"
        assert len(flaky_rows) == 2, f"flaky branch should have both attempts preserved, found {len(flaky_rows)}"
        assert sorted(r.status for r in flaky_rows) == ["failed", "success"]


@pytest.mark.workflow
def test_retry_preserves_old_fork_and_adds_new_one() -> None:

    # given
    attempts = {"count": 0}

    @step("Flaky")
    def flaky() -> dict:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise ValueError("first attempt fails")
        return {"flaky": "ok"}

    @workflow()
    def flaky_wf():
        return init >> parallel("Fan out", begin >> always_succeeds_a, begin >> flaky) >> done

    with WorkflowInstanceForTests(flaky_wf, "flaky_wf"):
        run = run_on_worker("flaky_wf")
        assert run.result.isfailed(), f"expected first run to fail, got {run.result}"

        # when
        retry = resume_on_worker(run.pstat.process_id)

        # then
        assert retry.result.iscomplete(), f"expected retry to complete, got {retry.result}"

        forks = sorted(_fork_rows(run.pstat.process_id, "Fan out"), key=lambda f: f.completed_at)
        assert len(forks) == 2, (
            f"expected two fork rows (old failed + new success), got {len(forks)}: "
            f"{[(f.status, f.branch_count, f.branches_completed) for f in forks]}"
        )
        assert [f.status for f in forks] == ["failed", "success"], (
            f"expected [failed, success] in completed_at order, got {[f.status for f in forks]}"
        )

        # The new fork must "see" all branches' final outcomes via inherited relations.
        new_fork = forks[-1]
        # Each branch has a Start row, the row of its step and a Done row.
        child_names = sorted(c.name for c in new_fork.child_steps)
        assert child_names == [
            branch_step_name(0, always_succeeds_a.name),
            branch_step_name(0, "Done"),
            branch_step_name(0, "Start"),
            branch_step_name(1, "Done"),
            branch_step_name(1, "Flaky"),
            branch_step_name(1, "Start"),
        ], f"new fork's child_steps should hold both branches, got {child_names}"
        assert all(c.status == ("complete" if c.name.endswith("] Done") else "success") for c in new_fork.child_steps)
