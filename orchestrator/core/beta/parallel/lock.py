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

"""The lock that lets one worker at a time run a parallel branch.

A branch task can be delivered more than once, also while the worker of an earlier delivery still runs the branch. The
rows of a branch only refuse the second *write* at a position, which is after the step ran. This lock is taken before
the first step, so the second worker runs nothing.

It is a session-level advisory lock of PostgreSQL, on a connection of its own that is held for as long as the branch
runs. PostgreSQL releases it when that connection ends, so the lock of a worker that died is free again without a
timeout, and a redelivery continues the branch.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

import structlog
from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError

from orchestrator.core.db import db

logger = structlog.get_logger(__name__)

# One 64-bit key per branch: a collision would keep a branch from running, so the 32-bit ``hashtext`` is not used.
_TRY_LOCK = text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))")
_UNLOCK = text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))")
_PING = text("SELECT 1")


def branch_lock_key(fork_step_id: UUID, branch_index: int) -> str:
    """Return the text that the advisory lock of a branch is derived from."""
    return f"orchestrator.parallel.branch:{fork_step_id}:{branch_index}"


class BranchLock:
    """The advisory lock of a branch, held on ``connection`` by the worker that runs the branch."""

    def __init__(self, connection: Connection, key: str) -> None:
        self._connection = connection
        self._key = key
        self._lost = False

    def is_held(self) -> bool:
        """Return whether the connection that holds the lock is still alive, so that the lock is still held.

        A connection that ended released the lock, and another worker can run the branch from then on. Once the lock
        is lost it stays lost: a connection that failed is replaced by a new one, which does not hold the lock.
        """
        if self._lost:
            return False
        try:
            self._connection.execute(_PING)
        except SQLAlchemyError:
            logger.warning("The connection that holds the lock of the branch was lost", lock_key=self._key)
            self._lost = True
        return not self._lost

    def release(self) -> None:
        """Release the lock, and discard the connection when the lock cannot be released on it.

        A connection that goes back to the pool with the lock on it would keep the branch locked for every worker, so
        that connection is closed instead: PostgreSQL releases the lock with it.
        """
        try:
            if self.is_held():
                self._connection.execute(_UNLOCK, {"key": self._key})
                return
        except SQLAlchemyError:
            logger.warning("The lock of the branch could not be released, its connection is closed", lock_key=self._key)
        self._connection.invalidate()


@contextmanager
def branch_lock(fork_step_id: UUID, branch_index: int) -> Iterator[BranchLock | None]:
    """Take the lock of a branch for the block, without waiting for it.

    The lock is taken on a connection of its own from the pool of the engine, which the worker holds next to the
    connection of its session until the block ends. The connection commits every statement by itself, so it is idle
    while the branch runs, not idle in a transaction.

    A session-level advisory lock belongs to a server connection. It does not work through a connection pooler that
    gives every transaction another server connection, such as PgBouncer in transaction pooling mode.

    Yields:
        The lock, or ``None`` when another worker holds it: that worker runs the branch.
    """
    key = branch_lock_key(fork_step_id, branch_index)
    with db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        if not connection.scalar(_TRY_LOCK, {"key": key}):
            yield None
            return
        lock = BranchLock(connection, key)
        try:
            yield lock
        finally:
            lock.release()
