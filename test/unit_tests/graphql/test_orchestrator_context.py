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
"""Unit tests for the bounded `async_session()` of the GraphQL `OrchestratorContext`."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest

from oauth2_lib.fastapi import AuthManager
from orchestrator.core.db import db
from orchestrator.core.graphql.types import OrchestratorContext


class SessionCounter:
    """Stand-in for `db.async_session` that tracks how many sessions are open at once."""

    def __init__(self) -> None:
        self.open = 0
        self.max_open = 0

    @asynccontextmanager
    async def __call__(self):
        self.open += 1
        self.max_open = max(self.max_open, self.open)
        try:
            yield object()
        finally:
            self.open -= 1


@pytest.fixture
def counter():
    session_counter = SessionCounter()
    with patch.object(db, "async_session", session_counter):
        yield session_counter


def _context(max_sessions):
    return OrchestratorContext(auth_manager=AuthManager(), max_sessions=max_sessions)


async def _use_session(context):
    async with context.async_session():
        await asyncio.sleep(0)


async def test_async_session_yields_a_session_per_call(counter):
    context = _context(max_sessions=2)

    async with context.async_session() as first, context.async_session() as second:
        assert first is not second


@pytest.mark.parametrize(
    "max_sessions,callers",
    [
        pytest.param(1, 4, id="one-at-a-time"),
        pytest.param(2, 5, id="two-at-a-time"),
        pytest.param(10, 3, id="below-limit"),
    ],
)
async def test_async_session_bounds_concurrent_sessions(counter, max_sessions, callers):
    context = _context(max_sessions)

    await asyncio.gather(*(_use_session(context) for _ in range(callers)))

    assert counter.max_open == min(max_sessions, callers)
    assert counter.open == 0


async def test_async_session_releases_the_slot_when_the_body_raises(counter):
    context = _context(max_sessions=1)

    with pytest.raises(RuntimeError, match="boom"):
        async with context.async_session():
            raise RuntimeError("boom")

    await asyncio.wait_for(_use_session(context), timeout=1)


async def test_async_session_does_not_acquire_a_slot_when_opening_the_session_fails(counter):
    context = _context(max_sessions=1)

    @asynccontextmanager
    async def failing_session():
        raise ConnectionError("pool exhausted")
        yield

    with patch.object(db, "async_session", failing_session):
        with pytest.raises(ConnectionError):
            await _use_session(context)

    await asyncio.wait_for(_use_session(context), timeout=1)


def test_context_default_limit_comes_from_settings():
    from orchestrator.core.settings import app_settings

    assert app_settings.GRAPHQL_MAX_SESSIONS == 10
