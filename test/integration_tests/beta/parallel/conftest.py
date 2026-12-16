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

"""Fixtures for the integration tests of the parallel steps."""

from __future__ import annotations

from collections.abc import Iterator
from typing import cast
from unittest.mock import patch

import pytest
from sqlalchemy.orm.scoping import scoped_session
from sqlalchemy.orm.session import close_all_sessions, sessionmaker

from orchestrator.core.db import db
from orchestrator.core.db.database import SESSION_ARGUMENTS, BaseModel, SearchQuery
from orchestrator.core.testing.fixtures import _wrapped_database


@pytest.fixture(autouse=True)
def keep_processes_out_of_the_search_index() -> Iterator[None]:
    """Keep the processes of these tests out of the search index.

    Creating a process also adds it to the search index. Some tests in this package use the connection pool of the
    engine instead of the test transaction, so those rows stay behind for later tests, such as the tests of the
    indexer, which expect an index that holds only their own rows. Parallel steps do not involve search.
    """
    with patch("orchestrator.core.services.processes.index_process_and_subscriptions"):
        yield


def bind_sessions_to(engine) -> None:
    """Let every database scope get a session of its own on ``engine``."""
    database = _wrapped_database()
    database.session_factory = sessionmaker(**SESSION_ARGUMENTS, bind=engine)  # type: ignore[call-overload]
    database.scoped_session = scoped_session(db.session_factory, db._scopefunc)
    BaseModel.set_query(cast(SearchQuery, database.scoped_session.query_property()))


@pytest.fixture
def connection_pool_sessions(database) -> Iterator[None]:
    """Use the engine's connection pool, so that every database scope gets a connection of its own.

    The standard ``db_session`` fixture binds all sessions to a single shared connection in a rollback transaction.
    The tests that use this fixture (through ``pytestmark``) commit from several sessions and threads, as workers do.
    Cleanup relies on the cascades of the database: deleting the workflow deletes its processes, steps and relations.
    """
    bind_sessions_to(_wrapped_database().engine)
    try:
        yield
    finally:
        close_all_sessions()


@pytest.fixture(params=["READ COMMITTED", "REPEATABLE READ"])
def isolation_level(request, connection_pool_sessions) -> str:
    """Run every database session of the test at an isolation level, as ``ENGINE_ARGUMENTS`` can configure it."""
    bind_sessions_to(_wrapped_database().engine.execution_options(isolation_level=request.param))
    return request.param
