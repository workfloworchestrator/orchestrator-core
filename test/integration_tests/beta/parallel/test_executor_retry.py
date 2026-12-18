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

One fail then retry workflow covers three bugs surfaced by the SURF orchestrator parallel-demo workflow:

1. A failed parallel step must not leave a duplicate "main-log" row for the parallel step in addition to the fork row.
2. A retry inserts a fresh fork row and keeps the original fork, with its branch rows, inspectable next to it.
3. A retry reruns only the failed branches, and the retry outcome is recorded on the new fork.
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
def test_failed_fork_stays_inspectable_and_a_retry_reruns_only_the_failed_branch() -> None:
    """A failure leaves one row for the group; the retry reruns the failed branch only and adds a successful fork."""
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
        # when the first attempt fails
        run = run_on_worker("selective_retry_wf")

        # then there is one row for the group, the fork row, which is failed
        assert run.result.isfailed()
        process_id = run.pstat.process_id
        assert [(r.status, r.branch_count) for r in _rows_with_name(process_id, "Fan out")] == [("failed", 2)]

        # when the retry runs
        retry = resume_on_worker(process_id)

        # then only the failed branch ran again
        assert retry.result.iscomplete()
        assert invocations == {"good": 1, "flaky": 2}
        assert len(_rows_with_name(process_id, branch_step_name(0, "Counted Good"))) == 1
        flaky_rows = _rows_with_name(process_id, branch_step_name(1, "Counted Flaky"))
        assert sorted(r.status for r in flaky_rows) == ["failed", "success"]

        # the failed fork is preserved next to the new, successful one
        forks = sorted(_fork_rows(process_id, "Fan out"), key=lambda f: f.completed_at)
        assert [f.status for f in forks] == ["failed", "success"]

        # the new fork holds both branches, with the inherited branch's rows
        new_fork = forks[-1]
        assert sorted(c.name for c in new_fork.child_steps) == [
            branch_step_name(0, "Counted Good"),
            branch_step_name(0, "Done"),
            branch_step_name(0, "Start"),
            branch_step_name(1, "Counted Flaky"),
            branch_step_name(1, "Done"),
            branch_step_name(1, "Start"),
        ]
        assert all(c.status == ("complete" if c.name.endswith("] Done") else "success") for c in new_fork.child_steps)
