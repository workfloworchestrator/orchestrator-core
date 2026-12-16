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

"""Unit tests for the parent side of the Celery worker executor of the beta parallel steps.

The parent side is ``exec_parallel_branches``: it creates the fork row, sends the branch tasks that are still pending
and returns ``Waiting``. These tests live here rather than with the branching helpers because they cover the executor.

"""

from __future__ import annotations

from functools import partial
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from orchestrator.core.beta.parallel import map_parallel, parallel
from orchestrator.core.beta.parallel.engine import exec_parallel_branches
from orchestrator.core.beta.parallel.executor import decide_fork_save, dispatch_branches
from orchestrator.core.services.processes import fork_save_var
from orchestrator.core.settings import ExecutorType, app_settings
from orchestrator.core.workflow import BranchKind, ProcessStat, Success, Waiting, begin, init, step, workflow
from test.helpers import no_fork_save  # noqa: F401

# -- the step of a parallel group --


@step("Branch A")
def branch_a() -> dict:
    return {"a": 1}


@step("Branch B")
def branch_b() -> dict:
    return {"b": 2}


_PARALLEL_STEP = parallel("Parallel group", begin >> branch_a, begin >> branch_b)
_MAP_PARALLEL_STEP = map_parallel("Map group", "items", begin >> branch_a)


# -- exec_parallel_branches --


@pytest.fixture()
def process_stat() -> ProcessStat:
    """Return a process stat of a workflow that holds both parallel steps."""
    wf = workflow()(lambda: init >> _PARALLEL_STEP >> _MAP_PARALLEL_STEP)
    return ProcessStat(process_id=uuid4(), workflow=wf, state=Success({}), log=wf.steps, current_user="test_user")


@pytest.mark.parametrize(
    ("parallel_step", "branch_kind", "item_seeds"),
    [
        pytest.param(_PARALLEL_STEP, BranchKind.PARALLEL, None, id="parallel"),
        pytest.param(
            _MAP_PARALLEL_STEP,
            BranchKind.MAP_PARALLEL,
            [{"item": "x", "item_index": 0}, {"item": "y", "item_index": 1}],
            id="map_parallel",
        ),
    ],
)
def test_parallel_step_creates_the_fork_and_sends_the_pending_branches(
    process_stat: ProcessStat, parallel_step, branch_kind: BranchKind, item_seeds: list[dict] | None
) -> None:
    """A parallel step creates the fork row with the item seeds, then sends the branches that are still pending."""
    fork_step_id = uuid4()
    dispatch = MagicMock()
    assert parallel_step.branching is not None

    with (
        patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
        patch("orchestrator.core.beta.parallel.engine.process_stat_var") as process_stat_var,
        patch("orchestrator.core.beta.parallel.engine.create_fork_step", return_value=fork_step_id) as mock_create,
        patch("orchestrator.core.beta.parallel.engine.pending_branch_indices", return_value=[1]) as mock_pending,
        patch("orchestrator.core.beta.parallel.executor.dispatch_branches", dispatch),
        patch("orchestrator.core.services.workflows.get_workflow_by_name", return_value=None),
    ):
        process_stat_var.get.return_value = process_stat

        # when
        result = exec_parallel_branches(parallel_step.branching, {"x": 1}, item_seeds=item_seeds)

    # then: the fork row holds the parent state and the item seeds of every branch
    mock_create.assert_called_once_with(
        process_id=process_stat.process_id,
        name=parallel_step.name,
        branch_kind=branch_kind,
        initial_state={"x": 1},
        item_seeds=item_seeds,
        n_branches=2,
        current_user="test_user",
    )
    mock_pending.assert_called_once_with(fork_step_id, 2)
    dispatch.assert_called_once_with(process_stat.process_id, fork_step_id, "test_user", False, [1])

    # The parent asks to replace the fork row with its Waiting result. The state carries nothing else: the decision on
    # saving it under the lock of the fork row is set on the context variable of the logger.
    assert isinstance(result, Waiting)
    assert result.unwrap() == {"x": 1, "__replace_last_state": True}
    decide = fork_save_var.get()
    assert isinstance(decide, partial)
    assert (decide.func, decide.args) == (decide_fork_save, (process_stat.process_id, fork_step_id))


def test_parallel_step_continues_when_every_branch_is_inherited(process_stat) -> None:
    """A retry that inherits every branch sends no branch task, and the step succeeds in the same run.

    Its save is decided under the lock of the fork row, as the save of a step that waits for its branches.
    """
    fork_step_id = uuid4()
    dispatch = MagicMock()

    with (
        patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
        patch("orchestrator.core.beta.parallel.engine.process_stat_var") as process_stat_var,
        patch("orchestrator.core.beta.parallel.engine.create_fork_step", return_value=fork_step_id),
        patch("orchestrator.core.beta.parallel.engine.pending_branch_indices", return_value=[]),
        patch("orchestrator.core.beta.parallel.executor.dispatch_branches", dispatch),
    ):
        process_stat_var.get.return_value = process_stat

        assert _PARALLEL_STEP.branching is not None
        result = exec_parallel_branches(_PARALLEL_STEP.branching, {"x": 1})

    dispatch.assert_not_called()
    assert isinstance(result, Success)
    assert result.unwrap() == {"x": 1, "__replace_last_state": True}
    decide = fork_save_var.get()
    assert isinstance(decide, partial)
    assert (decide.func, decide.args) == (decide_fork_save, (process_stat.process_id, fork_step_id))


def test_parallel_step_sends_the_branches_of_a_task_on_the_task_queue(process_stat) -> None:
    """A parallel step of a task sends its branches as tasks, not as workflows."""
    with (
        patch.object(app_settings, "EXECUTOR", ExecutorType.WORKER),
        patch("orchestrator.core.beta.parallel.engine.process_stat_var") as process_stat_var,
        patch("orchestrator.core.beta.parallel.engine.create_fork_step", return_value=uuid4()),
        patch("orchestrator.core.beta.parallel.engine.pending_branch_indices", return_value=[0, 1]),
        patch("orchestrator.core.beta.parallel.executor.dispatch_branches") as dispatch,
        patch("orchestrator.core.services.workflows.get_workflow_by_name", return_value=MagicMock(is_task=True)),
    ):
        process_stat_var.get.return_value = process_stat

        assert _PARALLEL_STEP.branching is not None
        exec_parallel_branches(_PARALLEL_STEP.branching, {})

    assert dispatch.call_args.args[3] is True


# -- dispatch_branches --


@pytest.mark.parametrize("is_task", [pytest.param(True, id="task"), pytest.param(False, id="workflow")])
@patch("orchestrator.core.services.tasks.get_celery_task")
def test_worker_branches_submits_the_branches_by_id(mock_get_task: MagicMock, is_task: bool) -> None:
    # given
    mock_task = MagicMock()
    mock_get_task.return_value = mock_task

    fork_id = uuid4()
    process_id = uuid4()

    # when
    result = dispatch_branches(  # type: ignore[func-returns-value]
        process_id, fork_id, "test_user", is_task, branch_indices=[0, 2]
    )

    # then
    assert result is None
    assert mock_task.delay.call_args_list == [
        ((process_id, fork_id, 0, "test_user"),),
        ((process_id, fork_id, 2, "test_user"),),
    ]

    # Verify correct task name was requested
    from orchestrator.core.services.tasks import (
        EXECUTE_PARALLEL_BRANCH_TASK,
        EXECUTE_PARALLEL_BRANCH_WORKFLOW,
    )

    expected_task = EXECUTE_PARALLEL_BRANCH_TASK if is_task else EXECUTE_PARALLEL_BRANCH_WORKFLOW
    mock_get_task.assert_called_once_with(expected_task)
