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

"""Tests for indexing task orchestration: entity counting and run_indexing_for_entity.

Covers count retrieval, indexer invocation, entity_id forwarding, dry_run/force_index
forwarding, and progress toggling.
"""

from unittest.mock import MagicMock, call, patch
from uuid import UUID, uuid4

import pytest

from orchestrator.core.db.models import SubscriptionTable
from orchestrator.core.domain.context_cache import get_from_cache, store_in_cache
from orchestrator.core.search.core.types import EntityType
from orchestrator.core.search.indexing.registry import ENTITY_CONFIG_REGISTRY
from orchestrator.core.search.indexing.tasks import (
    MAX_CHUNK_SIZE,
    _get_entity_count,
    _remove_entity_from_index,
    run_indexing_for_all_entities,
    run_indexing_for_entity,
)

pytestmark = pytest.mark.search

VALID_UUID = "12345678-1234-1234-1234-123456789abc"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_db(scalar_return: int | None = 42) -> MagicMock:
    """Build a mock db whose session.execute().scalar() returns scalar_return."""
    mock_db = MagicMock()
    mock_db.session.execute.return_value.scalar.return_value = scalar_return
    return mock_db


def _make_mock_stmt() -> MagicMock:
    """Build a mock Select statement that supports .subquery(), .execution_options()."""
    stmt = MagicMock()
    stmt.subquery.return_value = MagicMock()
    stmt.execution_options.return_value = stmt
    return stmt


def _make_mock_registry_config(query_return: MagicMock) -> dict[EntityType, MagicMock]:
    """Return a mock ENTITY_CONFIG_REGISTRY dict with a single SUBSCRIPTION entry."""
    config = MagicMock()
    config.get_all_query.return_value = query_return
    config.table = SubscriptionTable
    config.pk_name = "subscription_id"
    return {EntityType.SUBSCRIPTION: config}


def _build_patches(registry: dict, mock_db: MagicMock, mock_indexer_cls: MagicMock):
    """Return a list of patch context managers for run_indexing_for_entity dependencies."""
    return [
        patch("orchestrator.core.search.indexing.tasks.ENTITY_CONFIG_REGISTRY", registry),
        patch("orchestrator.core.search.indexing.tasks.db", mock_db),
        patch("orchestrator.core.search.indexing.tasks.Indexer", mock_indexer_cls),
    ]


def _run_indexing(
    registry: dict,
    mock_db: MagicMock,
    mock_indexer_cls: MagicMock,
    **kwargs,
) -> None:
    patches = _build_patches(registry, mock_db, mock_indexer_cls)
    with patches[0], patches[1], patches[2]:
        run_indexing_for_entity(EntityType.SUBSCRIPTION, **kwargs)


# ---------------------------------------------------------------------------
# _get_entity_count
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scalar_return", "expected"),
    [
        pytest.param(42, 42, id="returns_count"),
        pytest.param(None, None, id="returns_none"),
    ],
)
def test_get_entity_count(scalar_return, expected):
    mock_db = _make_mock_db(scalar_return=scalar_return)
    mock_subquery = MagicMock()

    with (
        patch("orchestrator.core.search.indexing.tasks.db", mock_db),
        patch("orchestrator.core.search.indexing.tasks.select") as mock_select,
        patch("orchestrator.core.search.indexing.tasks.func"),
    ):
        mock_stmt = MagicMock()
        mock_stmt.subquery.return_value = mock_subquery
        mock_select.return_value.select_from.return_value = MagicMock()
        result = _get_entity_count(mock_stmt)

    assert result == expected


# ---------------------------------------------------------------------------
# run_indexing_for_entity
# ---------------------------------------------------------------------------


def test_run_indexing_basic_calls_indexer_run():
    stmt = _make_mock_stmt()
    config = MagicMock()
    config.get_all_query.return_value = stmt
    registry = {EntityType.SUBSCRIPTION: config}

    mock_db = MagicMock()
    mock_db.session.execute.return_value.scalars.return_value = iter([])

    mock_indexer_instance = MagicMock()
    mock_indexer_cls = MagicMock(return_value=mock_indexer_instance)

    _run_indexing(registry, mock_db, mock_indexer_cls)

    mock_indexer_instance.run.assert_called_once()


def test_run_indexing_does_not_hold_an_open_cache_scope_across_run():
    """Cache scoping belongs to each planning attempt; the task must not wrap the whole run in one."""
    stmt = _make_mock_stmt()
    config = MagicMock()
    config.get_all_query.return_value = stmt
    registry = {EntityType.SUBSCRIPTION: config}

    mock_db = MagicMock()
    mock_db.session.execute.return_value.scalars.return_value = iter([])
    observed: list[bool] = []

    def fake_run(_entities):
        marker = MagicMock()
        marker.subscription_id = uuid4()
        store_in_cache(marker)  # only lands when a cache scope is active
        observed.append(get_from_cache(marker.subscription_id) is None)
        return 0

    mock_indexer = MagicMock()
    mock_indexer.run.side_effect = fake_run
    mock_indexer_cls = MagicMock(return_value=mock_indexer)

    _run_indexing(registry, mock_db, mock_indexer_cls)

    assert observed == [True]


def test_run_indexing_entity_id_forwarded():
    stmt = _make_mock_stmt()
    config = MagicMock()
    config.get_all_query.return_value = stmt
    registry = {EntityType.SUBSCRIPTION: config}

    mock_db = MagicMock()
    mock_db.session.execute.return_value.scalars.return_value = iter([object()])
    mock_indexer_cls = MagicMock(return_value=MagicMock())

    _run_indexing(registry, mock_db, mock_indexer_cls, entity_id=VALID_UUID)

    config.get_all_query.assert_called_once_with(VALID_UUID)


@pytest.mark.parametrize(
    ("entity_id", "expected"),
    [
        pytest.param(None, True, id="full_run_cleans_up"),
        pytest.param(VALID_UUID, False, id="single_entity_does_not"),
    ],
)
def test_run_indexing_cleans_up_orphans_only_for_full_runs(entity_id, expected):
    config = MagicMock()
    config.get_all_query.return_value = _make_mock_stmt()
    mock_db = MagicMock()
    mock_db.session.execute.return_value.scalars.return_value = iter([MagicMock()])
    mock_indexer_cls = MagicMock(return_value=MagicMock())

    _run_indexing({EntityType.SUBSCRIPTION: config}, mock_db, mock_indexer_cls, entity_id=entity_id)

    assert mock_indexer_cls.call_args.kwargs["cleanup_orphans"] is expected


@pytest.mark.parametrize(
    ("dry_run", "force_index"),
    [
        pytest.param(True, False, id="dry_run_only"),
        pytest.param(False, True, id="force_index_only"),
        pytest.param(True, True, id="both"),
    ],
)
def test_run_indexing_dry_run_force_index_forwarded(dry_run, force_index):
    stmt = _make_mock_stmt()
    config = MagicMock()
    config.get_all_query.return_value = stmt
    registry = {EntityType.SUBSCRIPTION: config}

    mock_db = MagicMock()
    mock_db.session.execute.return_value.scalars.return_value = iter([])
    mock_indexer_cls = MagicMock(return_value=MagicMock())

    _run_indexing(registry, mock_db, mock_indexer_cls, dry_run=dry_run, force_index=force_index)

    _, kwargs = mock_indexer_cls.call_args
    assert kwargs["dry_run"] is dry_run
    assert kwargs["force_index"] is force_index


def test_run_indexing_show_progress_triggers_entity_count():
    stmt = _make_mock_stmt()
    config = MagicMock()
    config.get_all_query.return_value = stmt
    registry = {EntityType.SUBSCRIPTION: config}

    mock_db = MagicMock()
    mock_db.session.execute.return_value.scalar.return_value = 7
    mock_db.session.execute.return_value.scalars.return_value = iter([])
    mock_indexer_cls = MagicMock(return_value=MagicMock())

    with (
        patch("orchestrator.core.search.indexing.tasks.ENTITY_CONFIG_REGISTRY", registry),
        patch("orchestrator.core.search.indexing.tasks.db", mock_db),
        patch("orchestrator.core.search.indexing.tasks.Indexer", mock_indexer_cls),
        patch("orchestrator.core.search.indexing.tasks._get_entity_count", return_value=7) as mock_count,
    ):
        run_indexing_for_entity(EntityType.SUBSCRIPTION, show_progress=True)

    mock_count.assert_called_once()


def test_run_indexing_show_progress_false_skips_entity_count():
    stmt = _make_mock_stmt()
    config = MagicMock()
    config.get_all_query.return_value = stmt
    registry = {EntityType.SUBSCRIPTION: config}

    mock_db = MagicMock()
    mock_db.session.execute.return_value.scalars.return_value = iter([])
    mock_indexer_cls = MagicMock(return_value=MagicMock())

    with (
        patch("orchestrator.core.search.indexing.tasks.ENTITY_CONFIG_REGISTRY", registry),
        patch("orchestrator.core.search.indexing.tasks.db", mock_db),
        patch("orchestrator.core.search.indexing.tasks.Indexer", mock_indexer_cls),
        patch("orchestrator.core.search.indexing.tasks._get_entity_count") as mock_count,
    ):
        run_indexing_for_entity(EntityType.SUBSCRIPTION, show_progress=False)

    mock_count.assert_not_called()


@pytest.mark.parametrize(
    ("entity_id", "entities", "dry_run", "expected_indexed", "expected_removed"),
    [
        pytest.param(VALID_UUID, [object()], False, True, False, id="existing-entity-is-indexed"),
        pytest.param(VALID_UUID, [], False, False, True, id="missing-entity-is-removed"),
        pytest.param(VALID_UUID, [], True, False, False, id="dry-run-removes-nothing"),
        pytest.param("not-a-uuid", [], False, False, False, id="non-uuid-id-cannot-be-indexed"),
        pytest.param(None, [], False, True, False, id="no-entity-id-never-removes"),
    ],
)
def test_run_indexing_removes_a_missing_entity_from_the_index(
    entity_id, entities, dry_run, expected_indexed, expected_removed
):
    registry = _make_mock_registry_config(_make_mock_stmt())
    mock_db = MagicMock()
    mock_db.session.in_transaction.return_value = False
    mock_db.session.scalar.return_value = None
    mock_db.session.execute.return_value.scalars.return_value = iter(entities)
    mock_indexer_cls = MagicMock()

    _run_indexing(registry, mock_db, mock_indexer_cls, entity_id=entity_id, dry_run=dry_run)

    assert mock_indexer_cls.return_value.run.call_count == expected_indexed
    assert mock_db.session.begin.call_count == expected_removed
    if expected_removed:
        delete_stmt = mock_db.session.execute.call_args.args[0]
        assert delete_stmt.compile().params == {"entity_type_1": "SUBSCRIPTION", "entity_id_1": UUID(VALID_UUID)}


# ---------------------------------------------------------------------------
# run_indexing_for_all_entities
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("force_index", [pytest.param(False, id="hash_cache"), pytest.param(True, id="force")])
def test_run_indexing_for_all_entities_indexes_each_entity_then_rebuilds_paths(force_index):
    manager = MagicMock()
    with (
        patch("orchestrator.core.search.indexing.tasks.run_indexing_for_entity", manager.index_entity),
        patch("orchestrator.core.search.indexing.tasks.rebuild_search_paths", manager.rebuild),
    ):
        run_indexing_for_all_entities(force_index=force_index)

    assert manager.mock_calls == [
        *(
            call.index_entity(entity_kind=entity_kind, force_index=force_index, chunk_size=200)
            for entity_kind in ENTITY_CONFIG_REGISTRY
        ),
        call.rebuild(),
    ]


def test_run_indexing_for_all_entities_forwards_chunk_size_to_each_entity():
    manager = MagicMock()
    with (
        patch("orchestrator.core.search.indexing.tasks.run_indexing_for_entity", manager.index_entity),
        patch("orchestrator.core.search.indexing.tasks.rebuild_search_paths", manager.rebuild),
    ):
        run_indexing_for_all_entities(chunk_size=42)

    assert manager.mock_calls == [
        *(
            call.index_entity(entity_kind=entity_kind, force_index=False, chunk_size=42)
            for entity_kind in ENTITY_CONFIG_REGISTRY
        ),
        call.rebuild(),
    ]


def test_run_indexing_for_all_entities_bounds_default_chunk_size():
    """The bulk default must stay memory-bounded: embedding batches are materialized in memory per chunk."""
    manager = MagicMock()
    with (
        patch("orchestrator.core.search.indexing.tasks.run_indexing_for_entity", manager.index_entity),
        patch("orchestrator.core.search.indexing.tasks.rebuild_search_paths", manager.rebuild),
    ):
        run_indexing_for_all_entities()

    assert [c.kwargs["chunk_size"] for c in manager.index_entity.call_args_list] == [200] * len(ENTITY_CONFIG_REGISTRY)


@pytest.mark.parametrize(
    "bad_size",
    [
        pytest.param(0, id="zero"),
        pytest.param(-1, id="negative"),
        pytest.param(MAX_CHUNK_SIZE + 1, id="above-the-ceiling"),
    ],
)
def test_run_indexing_for_all_entities_rejects_a_chunk_size_the_sql_cannot_carry(bad_size):
    """A nonpositive size breaks delete batching; one above the ceiling exceeds PostgreSQL's limits."""
    manager = MagicMock()
    with (
        patch("orchestrator.core.search.indexing.tasks.run_indexing_for_entity", manager.index_entity),
        patch("orchestrator.core.search.indexing.tasks.rebuild_search_paths", manager.rebuild),
    ):
        with pytest.raises(ValueError, match="chunk_size"):
            run_indexing_for_all_entities(chunk_size=bad_size)

    assert manager.mock_calls == []


def test_run_indexing_for_entity_accepts_the_ceiling_and_rejects_what_is_above_it():
    """The per-entity entry point carries the same bound, so both entry points agree on it."""
    query = MagicMock()
    query.execution_options.return_value = query
    _run_indexing(
        _make_mock_registry_config(query),
        _make_mock_db(),
        MagicMock(),
        chunk_size=MAX_CHUNK_SIZE,
    )
    with pytest.raises(ValueError, match="chunk_size"):
        _run_indexing(
            _make_mock_registry_config(query),
            _make_mock_db(),
            MagicMock(),
            chunk_size=MAX_CHUNK_SIZE + 1,
        )


@pytest.mark.parametrize(
    ("transaction_was_open", "bound_to_external", "rolls_back"),
    [
        pytest.param(False, False, True, id="the_stream_began_it"),
        pytest.param(True, False, False, id="the_caller_brought_it"),
        pytest.param(False, True, False, id="the_connection_brought_it"),
    ],
)
def test_missing_entity_removal_gets_its_connection_back_first(transaction_was_open, bound_to_external, rolls_back):
    """The removal owns a scope of its own, so the stream's transaction must end before it starts.

    A pool sized to a single connection has no second connection to give otherwise. A transaction
    the caller arrived with is not ours to end.
    """
    config = MagicMock()
    config.get_all_query.return_value = _make_mock_stmt()
    mock_db = MagicMock()
    mock_db.session.execute.return_value.scalars.return_value = iter([])
    mock_db.session.in_transaction.return_value = transaction_was_open
    order: list[str] = []
    mock_db.session.rollback.side_effect = lambda: order.append("rollback")

    def remove(*_args, **_kwargs):
        order.append("remove")

    with (
        patch("orchestrator.core.search.indexing.tasks.ENTITY_CONFIG_REGISTRY", {EntityType.SUBSCRIPTION: config}),
        patch("orchestrator.core.search.indexing.tasks.db", mock_db),
        patch("orchestrator.core.search.indexing.tasks._remove_entity_from_index", side_effect=remove),
        patch("orchestrator.core.search.indexing.tasks._has_external_transaction", return_value=bound_to_external),
    ):
        run_indexing_for_entity(EntityType.SUBSCRIPTION, entity_id=VALID_UUID)

    assert order == (["rollback", "remove"] if rolls_back else ["remove"])


# ---------------------------------------------------------------------------
# _remove_entity_from_index
# ---------------------------------------------------------------------------


def test_remove_entity_from_index_locks_before_delete() -> None:
    """The entity-type advisory lock must be taken before the DELETE fires the trigger."""
    mock_session = MagicMock()
    mock_session.in_transaction.return_value = False
    mock_session.scalar.return_value = None
    _remove_entity_from_index(EntityType.PROCESS, VALID_UUID, dry_run=False, session=mock_session)
    statements = [
        (str(c.args[0]), c.args[1] if len(c.args) > 1 else None)
        for c in mock_session.mock_calls
        if c[0] in {"execute", "scalar"}
    ]
    assert "pg_advisory_xact_lock" in statements[0][0]
    assert statements[0][1] == {"entity_type": EntityType.PROCESS.value}
    assert statements[1][0].strip().upper().startswith("SELECT")  # locked config-faithful existence recheck
    assert statements[2][0].strip().upper().startswith("DELETE")
    mock_session.begin.assert_called_once()


def test_remove_entity_from_index_dry_run_does_not_execute() -> None:
    mock_session = MagicMock()
    _remove_entity_from_index(EntityType.PROCESS, VALID_UUID, dry_run=True, session=mock_session)
    mock_session.execute.assert_not_called()
    mock_session.commit.assert_not_called()
