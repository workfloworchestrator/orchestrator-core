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

"""Unit tests for the thread pool executor of the beta parallel steps.

These cover the branch concurrency budget, which is computed from the synchronous connection pool of ``db.engine``
and ``MAX_WORKERS``; nothing here touches a real database.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy.pool import NullPool, QueuePool

from orchestrator.core.beta.parallel.threadpool import (
    _branch_step_list,
    _max_parallel_workers,
    _run_pending_branches,
    _warn_about_default_concurrency_budget,
    run_threadpool_branches,
)
from orchestrator.core.settings import app_settings
from orchestrator.core.utils.datetime import nowtz
from orchestrator.core.workflow import Process, StepList, Success, begin, step
from pydantic_forms.types import State


@step("Step A")
def _step_a() -> dict:
    return {"a": 1}


@step("Step B")
def _step_b() -> dict:
    return {"b": 2}


class _EngineWithPool:
    """Stand-in for ``db.engine`` that only exposes the connection pool ``_max_parallel_workers`` reads."""

    def __init__(self, pool) -> None:
        self.pool = pool


class _DbWithPool:
    """Stand-in for the ``db`` object with a given ``engine.pool``."""

    def __init__(self, pool) -> None:
        self.engine = _EngineWithPool(pool)


def _queue_pool(pool_size: int, max_overflow: int) -> QueuePool:
    """A real ``QueuePool`` that connects only on checkout, so tests never open a connection."""

    def connect_only_on_checkout() -> Any:
        raise AssertionError("the test pool must not open a connection")

    return QueuePool(connect_only_on_checkout, pool_size=pool_size, max_overflow=max_overflow)


@contextmanager
def _connection_pool(pool, max_workers: int) -> Iterator[None]:
    """Make ``_max_parallel_workers`` read ``pool`` as the engine pool and ``max_workers`` as ``MAX_WORKERS``."""
    with (
        patch("orchestrator.core.beta.parallel.threadpool.db", _DbWithPool(pool)),
        patch.object(app_settings, "MAX_WORKERS", max_workers),
    ):
        yield


@pytest.mark.parametrize(
    "pending, max_concurrency, pool_size, max_overflow, max_workers, expected",
    [
        pytest.param(200, None, 60, 10, 5, 5, id="defaults-to-outer-worker-count"),
        pytest.param(200, 200, 60, 10, 5, 9, id="explicit-value-capped-by-shared-connection-budget"),
        pytest.param(3, None, 60, 10, 5, 3, id="does-not-exceed-pending-branches"),
        pytest.param(2, 20, 1, 0, 200, 1, id="small-pool-still-runs-serially"),
    ],
)
def test_max_parallel_workers(pending, max_concurrency, pool_size, max_overflow, max_workers, expected):
    with _connection_pool(_queue_pool(pool_size, max_overflow), max_workers):
        # when
        workers = _max_parallel_workers(pending, max_concurrency)

    # then
    assert workers == expected


def test_max_parallel_workers_falls_back_to_engine_arguments_for_a_non_queue_pool():
    """A pool that has no size or overflow of its own (``NullPool``) uses the engine arguments instead."""
    with _connection_pool(NullPool(lambda: None), max_workers=5):
        # when
        workers = _max_parallel_workers(200, 200)

    # then
    # ENGINE_ARGUMENTS: pool_size 60, no max_overflow -> capacity 60, reserve 15, (60 - 15) // 5 - 1 == 8
    assert workers == 8


@pytest.mark.parametrize(
    "max_concurrency, max_workers",
    [
        pytest.param(200, 5, id="explicit-concurrency-above-budget"),
        pytest.param(None, 18, id="serial-floor-for-large-worker-count"),
    ],
)
def test_max_parallel_workers_warns_once_when_budget_throttles(max_concurrency, max_workers):
    # given
    _warn_about_default_concurrency_budget.cache_clear()

    # when
    with (
        _connection_pool(_queue_pool(60, 10), max_workers),
        patch("orchestrator.core.beta.parallel.threadpool.logger") as mock_logger,
    ):
        workers = [
            _max_parallel_workers(200, max_concurrency),
            _max_parallel_workers(200, max_concurrency),
        ]

    # then
    expected_requested = max_concurrency if max_concurrency is not None else max_workers
    expected_budget = 9 if max_workers == 5 else 1
    assert workers == [expected_budget] * 2
    attempted_calls = 2 if max_concurrency is not None else 1
    assert mock_logger.warning.call_count == attempted_calls
    if max_concurrency is None:
        assert _warn_about_default_concurrency_budget.cache_info().hits == 1
    mock_logger.warning.assert_called_with(
        "Reducing parallel branch concurrency to the connection-pool budget",
        requested_concurrency=expected_requested,
        branch_budget=expected_budget,
        connection_pool_capacity=70,
        max_workers=max_workers,
    )


# -- running the branches --


def test_threadpool_branches_reports_when_the_branches_started() -> None:
    """``__last_step_started_at`` is the moment the branches were started, not the moment they finished."""
    branch_ran_at: list[float] = []

    def record_when_the_branch_ran(*args, **kwargs) -> Success:
        branch_ran_at.append(nowtz().timestamp())
        return Success({})

    with (
        _connection_pool(_queue_pool(60, 10), max_workers=5),
        patch("orchestrator.core.beta.parallel.threadpool._run_branch", side_effect=record_when_the_branch_ran),
    ):
        result = run_threadpool_branches(
            [StepList([_step_a])], {"x": 1}, "group", None, None, "test_user", n_branches=1
        )

    assert result.unwrap()["__last_step_started_at"] <= branch_ran_at[0]


def _record_branch_run(calls: list[dict], failing: frozenset[int] = frozenset()) -> Callable[..., Process]:
    """A stand-in for ``_run_branch`` that records how it was called and fails for the branches in ``failing``."""

    def run_branch(branch: StepList, initial_state: State, **kwargs: Any) -> Process:
        calls.append({"branch": branch, "initial_state": initial_state, **kwargs})
        if kwargs["branch_index"] in failing:
            raise ValueError(f"branch {kwargs['branch_index']} failed")
        return Success({"branch": kwargs["branch_index"]})

    return run_branch


@pytest.mark.parametrize(
    "branches, branch_index, expected",
    [
        pytest.param([begin >> _step_a, begin >> _step_b], 1, begin >> _step_b, id="one-list-per-branch"),
        pytest.param([begin >> _step_a], 3, begin >> _step_a, id="one-template-for-every-branch"),
        pytest.param([begin >> _step_a], 0, begin >> _step_a, id="a-single-branch"),
    ],
)
def test_branch_step_list_returns_the_step_list_of_the_branch(branches, branch_index, expected) -> None:
    assert _branch_step_list(branches, branch_index) == expected


def test_run_pending_branches_without_pending_branches_runs_nothing() -> None:
    """Nothing to run means no thread pool: it would be created without a single worker."""
    with patch("orchestrator.core.beta.parallel.threadpool._run_branch") as mock_run_branch:
        results = _run_pending_branches(
            [StepList([_step_a])],
            {},
            [],
            name="group",
            process_id=None,
            fork_step_id=None,
            current_user="test_user",
            max_concurrency=None,
            seeds=None,
        )

    assert results == {}
    mock_run_branch.assert_not_called()


def test_run_pending_branches_returns_one_result_per_pending_branch() -> None:
    """Every pending branch runs with its own index and seed; branches that are not pending are skipped."""
    calls: list[dict] = []
    template = StepList([_step_a])
    seeds = [{"item": "a"}, {"item": "b"}, {"item": "c"}]

    with (
        _connection_pool(_queue_pool(60, 10), max_workers=5),
        patch("orchestrator.core.beta.parallel.threadpool._run_branch", side_effect=_record_branch_run(calls)),
    ):
        results = _run_pending_branches(
            [template],
            {"x": 1},
            [1, 2],
            name="group",
            process_id=None,
            fork_step_id=None,
            current_user="test_user",
            max_concurrency=None,
            seeds=seeds,
        )

    assert {idx: result.unwrap() for idx, result in results.items()} == {1: {"branch": 1}, 2: {"branch": 2}}
    assert [(call["branch"], call["branch_index"], call["initial_state"], call["state_seed"]) for call in calls] == [
        (template, 1, {"x": 1}, {"item": "b"}),
        (template, 2, {"x": 1}, {"item": "c"}),
    ]


def test_run_pending_branches_turns_a_branch_exception_into_a_failed_result() -> None:
    """A branch that raises fails on its own; the other branches keep their result."""
    calls: list[dict] = []

    with (
        _connection_pool(_queue_pool(60, 10), max_workers=5),
        patch(
            "orchestrator.core.beta.parallel.threadpool._run_branch",
            side_effect=_record_branch_run(calls, failing=frozenset({0})),
        ),
        patch("orchestrator.core.beta.parallel.threadpool.logger") as mock_logger,
    ):
        results = _run_pending_branches(
            [StepList([_step_a]), StepList([_step_b])],
            {},
            [0, 1],
            name="group",
            process_id=None,
            fork_step_id=None,
            current_user="test_user",
            max_concurrency=None,
            seeds=None,
        )

    assert results[0].isfailed()
    assert results[1].unwrap() == {"branch": 1}
    mock_logger.error.assert_called_once_with("Parallel branch exception", branch_idx=0, parallel_group="group")


def test_max_parallel_workers_does_not_warn_when_pending_fits_budget():
    _warn_about_default_concurrency_budget.cache_clear()
    with (
        _connection_pool(_queue_pool(60, 10), max_workers=5),
        patch("orchestrator.core.beta.parallel.threadpool.logger") as mock_logger,
    ):
        # when
        assert _max_parallel_workers(5, 200) == 5

    # then
    mock_logger.warning.assert_not_called()

    with (
        _connection_pool(_queue_pool(60, 10), max_workers=18),
        patch("orchestrator.core.beta.parallel.threadpool.logger") as mock_logger,
    ):
        # when
        assert _max_parallel_workers(1, None) == 1

    # then
    mock_logger.warning.assert_not_called()
