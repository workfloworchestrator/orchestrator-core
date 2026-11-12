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

"""Integration-test conftest shim.

Fixtures, hooks, and helpers live in :mod:`test.integration_tests._fixtures`
so sibling trees (e.g. ``test/acceptance_tests/celery``) can load them via
``pytest_plugins`` without the dual-registration error pluggy raises when
the same module is path-discovered AND named as a plugin.
"""

pytest_plugins = [
    "orchestrator.core.testing.fixtures",
    "test.integration_tests._fixtures",
    "test.integration_tests._committing_session",
]

# Re-export non-fixture symbols (constants, classes, plain helpers) that
# individual test files import by name. Fixtures and hooks are NOT
# re-exported — they reach tests through the plugin loaded above.
from collections.abc import Iterator  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402
from sqlalchemy.engine.url import make_url  # noqa: E402

from test.integration_tests._async_session import session_joined_async  # noqa: E402
from test.integration_tests._fixtures import (  # noqa: E402
    CUSTOMER_ID,
    TestOrchestratorCelery,
    do_refresh_subscriptions_search_view,
    wait_for_no_active_threadpool_jobs,
    wait_for_running_jobs_count,
)

__all__ = [
    "CUSTOMER_ID",
    "TestOrchestratorCelery",
    "do_refresh_subscriptions_search_view",
    "wait_for_running_jobs_count",
]


@pytest.fixture(autouse=True)
def idle_worker_status_monitor(fastapi_app) -> Iterator[None]:
    """Start every test with no running jobs and a fresh WorkerStatusMonitor cache (#2039).

    The monitor is a process-wide singleton whose cache is shared by every test on the same xdist
    worker. Waiting for the count to reach zero (instead of only refreshing) also covers a job from
    the previous test that is still finishing.

    In teardown, a job that never finishes is reset (after a short grace period) so the leak fails
    the test that caused it instead of every later test on this worker.
    """
    wait_for_running_jobs_count(expected=0)
    yield
    if (leaked := wait_for_no_active_threadpool_jobs()) != 0:
        pytest.fail(f"{leaked} threadpool job(s) still running at teardown (#2039)")


@pytest.fixture()
async def async_session(fastapi_app, db_session):
    """Test client whose async endpoints share the per-test transaction.

    The endpoints below depend on ``get_async_session``, which opens a connection on the async
    engine's own pool; that cannot see the uncommitted rows the async fixtures stage on the sync
    test connection.
    """

    async with session_joined_async() as session:
        yield session


@pytest.fixture()
def throwaway_migrate_uri(db_uri: str) -> Iterator[str]:
    """A URI of an empty database next to the test database, to run migrations against.

    Tests that exercise migrations need a schema of their own, so they can upgrade, downgrade and upgrade again
    without disturbing the test database. The database is dropped afterwards.

    The name is derived from the per-xdist-worker test database, so concurrent workers do not share (and drop) each
    other's database. The migration chain is pointed at it through its alembic config, not through the settings.
    """
    url = make_url(db_uri)
    scratch_name = f"{url.database}-migrate"
    scratch_uri = url.set(database=scratch_name).render_as_string(hide_password=False)

    def admin_engine() -> Engine:
        return create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")

    def drop(conn) -> None:
        conn.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = :dbname AND pid <> pg_backend_pid()"
            ),
            {"dbname": scratch_name},
        )
        conn.execute(text(f'DROP DATABASE IF EXISTS "{scratch_name}";'))

    admin = admin_engine()
    with admin.connect() as conn:
        drop(conn)
        conn.execute(
            text(f'CREATE DATABASE "{scratch_name}" LOCALE_PROVIDER icu ICU_LOCALE "en-US" TEMPLATE template0;')
        )
    admin.dispose()

    yield scratch_uri

    admin = admin_engine()
    with admin.connect() as conn:
        drop(conn)
    admin.dispose()
