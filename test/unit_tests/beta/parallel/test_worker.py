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

"""Unit tests for the Celery worker executor of the beta parallel steps.

The dispatch test lives here rather than with the branching helpers because it covers the parent side of the worker
executor, mirroring how ``test_threadpool.py`` covers the parent side of the thread pool executor.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from orchestrator.core.beta.parallel.worker import dispatch_worker_branches
from orchestrator.core.workflow import Waiting

# -- executor dispatch --


@pytest.mark.parametrize("is_task", [pytest.param(True, id="task"), pytest.param(False, id="workflow")])
@patch("orchestrator.core.beta.parallel.worker.pending_branch_indices", return_value=[0, 1])
@patch("orchestrator.core.services.tasks.get_celery_task")
def test_worker_branches_submits_tasks_and_returns_waiting(
    mock_get_task: MagicMock, _mock_pending: MagicMock, is_task: bool
) -> None:
    # given
    mock_task = MagicMock()
    mock_get_task.return_value = mock_task

    fork_id = uuid4()
    process_id = uuid4()

    # when
    result = dispatch_worker_branches(
        initial_state={"x": 1},
        process_id=process_id,
        current_user="test_user",
        fork_step_id=fork_id,
        is_task=is_task,
        n_branches=2,
    )

    # then
    assert isinstance(result, Waiting)
    assert result.unwrap()["__parallel_waiting"] is True
    assert result.unwrap()["__fork_step_id"] == str(fork_id)
    assert mock_task.delay.call_count == 2

    # Verify correct task name was requested
    from orchestrator.core.services.tasks import (
        EXECUTE_PARALLEL_BRANCH_TASK,
        EXECUTE_PARALLEL_BRANCH_WORKFLOW,
    )

    expected_task = EXECUTE_PARALLEL_BRANCH_TASK if is_task else EXECUTE_PARALLEL_BRANCH_WORKFLOW
    mock_get_task.assert_called_once_with(expected_task)


@patch("orchestrator.core.beta.parallel.worker.pending_branch_indices", return_value=[1])
@patch("orchestrator.core.services.tasks.get_celery_task")
def test_worker_branches_only_submits_the_pending_branches(mock_get_task: MagicMock, _mock_pending: MagicMock) -> None:
    """On a retry only the branches that did not succeed yet are submitted, each with its index and seed."""
    mock_task = MagicMock()
    mock_get_task.return_value = mock_task
    fork_id = uuid4()
    process_id = uuid4()

    result = dispatch_worker_branches(
        initial_state={"x": 1},
        process_id=process_id,
        current_user="test_user",
        fork_step_id=fork_id,
        is_task=False,
        n_branches=3,
        seeds=[{"item": "a"}, {"item": "b"}, {"item": "c"}],
    )

    assert isinstance(result, Waiting)
    mock_task.delay.assert_called_once_with(process_id, 1, fork_id, {"x": 1, "item": "b"}, "test_user", {"item": "b"})
