# Copyright 2019-2026 SURF, GÉANT, ESnet.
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

"""Tests for the lock of a parallel branch, without a database."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import OperationalError

from orchestrator.core.beta.parallel.lock import _PING, _TRY_LOCK, _UNLOCK, BranchLock, branch_lock, branch_lock_key

_FORK_STEP_ID = UUID("11111111-2222-3333-4444-555555555555")
_CONNECTION_LOST = OperationalError("SELECT 1", {}, Exception("server closed the connection unexpectedly"))


def _connection(*, ping=None, unlock=None) -> MagicMock:
    """Return a connection whose ping and unlock statements have the side effects ``ping`` and ``unlock``."""
    side_effects = {_PING: ping, _UNLOCK: unlock}

    def execute(statement, *_args):
        if (side_effect := side_effects[statement]) is not None:
            raise side_effect

    connection = MagicMock()
    connection.execute.side_effect = execute
    return connection


def _statements(connection: MagicMock) -> list:
    return [call.args[0] for call in connection.execute.call_args_list]


def test_branch_lock_key_names_the_fork_and_the_branch():
    assert branch_lock_key(_FORK_STEP_ID, 3) == f"orchestrator.parallel.branch:{_FORK_STEP_ID}:3"


@pytest.mark.parametrize(
    ("ping", "expected"),
    [
        pytest.param(None, [True, True], id="the connection is alive"),
        pytest.param(_CONNECTION_LOST, [False, False], id="the connection was lost"),
    ],
)
def test_is_held_tells_whether_the_connection_of_the_lock_is_alive(ping, expected: list[bool]):
    lock = BranchLock(_connection(ping=ping), "key")

    assert [lock.is_held(), lock.is_held()] == expected


def test_a_lost_lock_stays_lost_and_its_connection_is_not_used_again():
    """A connection that failed is replaced by one that does not hold the lock, so it is not asked again."""
    connection = _connection(ping=_CONNECTION_LOST)
    lock = BranchLock(connection, "key")

    # given: the lock was lost, and the connection works again as a new connection
    assert lock.is_held() is False
    connection.execute.side_effect = None

    # when / then
    assert lock.is_held() is False
    assert _statements(connection) == [_PING]


@pytest.mark.parametrize(
    ("ping", "unlock", "expected_statements", "is_invalidated"),
    [
        pytest.param(None, None, [_PING, _UNLOCK], False, id="the lock is released on its connection"),
        pytest.param(None, _CONNECTION_LOST, [_PING, _UNLOCK], True, id="the unlock fails"),
        pytest.param(_CONNECTION_LOST, None, [_PING], True, id="the lock was lost"),
    ],
)
def test_release_unlocks_or_discards_the_connection(ping, unlock, expected_statements: list, is_invalidated: bool):
    connection = _connection(ping=ping, unlock=unlock)

    BranchLock(connection, "key").release()

    assert _statements(connection) == expected_statements
    assert connection.invalidate.called is is_invalidated


@contextmanager
def _engine_connection(acquired: bool):
    """Let ``branch_lock`` connect to a connection on which the lock is or is not acquired."""
    connection = _connection()
    connection.scalar.return_value = acquired
    connection.execution_options.return_value = connection
    connection.__enter__.return_value = connection
    with patch("orchestrator.core.beta.parallel.lock.db") as db:
        db.engine.connect.return_value = connection
        yield connection


def test_branch_lock_yields_no_lock_and_unlocks_nothing_when_another_worker_holds_it():
    fork_step_id = uuid4()
    with _engine_connection(acquired=False) as connection, branch_lock(fork_step_id, 2) as lock:
        assert lock is None

    connection.scalar.assert_called_once_with(_TRY_LOCK, {"key": branch_lock_key(fork_step_id, 2)})
    assert _statements(connection) == []
    assert connection.__exit__.called


def test_branch_lock_holds_the_lock_on_an_autocommit_connection_and_releases_it_when_the_block_raises():
    fork_step_id = uuid4()
    with _engine_connection(acquired=True) as connection:
        with pytest.raises(ValueError, match="the branch raised"), branch_lock(fork_step_id, 0) as lock:
            assert lock is not None
            assert lock.is_held()
            raise ValueError("the branch raised")

    connection.execution_options.assert_called_once_with(isolation_level="AUTOCOMMIT")
    connection.execute.assert_called_with(_UNLOCK, {"key": branch_lock_key(fork_step_id, 0)})
    assert connection.__exit__.called
