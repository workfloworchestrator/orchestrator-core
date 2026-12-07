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

from contextlib import nullcontext
from typing import Any
from uuid import UUID

import structlog
from more_itertools import peekable
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from orchestrator.core.db import db
from orchestrator.core.db.models import AiSearchIndex
from orchestrator.core.search.core.types import EntityType
from orchestrator.core.search.core.validators import is_uuid
from orchestrator.core.search.indexing.indexer import (
    Indexer,
    _has_external_transaction,
    _maybe_begin,
    acquire_search_index_write_lock,
)
from orchestrator.core.search.indexing.registry import ENTITY_CONFIG_REGISTRY

logger = structlog.get_logger(__name__)

#: Entities per index transaction for bulk runs. Conservative because embedding batches of a
#: chunk are materialized in memory before the write lock is taken; see
#: `run_indexing_for_all_entities`.
DEFAULT_BULK_CHUNK_SIZE = 200
#: The largest chunk size the statements a chunk binds stay inside PostgreSQL's limits for: the
#: stale-path delete binds two parameters per path and the cleanup and baseline lookups bind one
#: parameter per id, and a list that long also risks the server's expression depth.
MAX_CHUNK_SIZE = 1000


def _validate_chunk_size(chunk_size: int) -> None:
    """Reject a chunk size the SQL a chunk builds cannot carry.

    Raises:
        ValueError: Outside `1..MAX_CHUNK_SIZE`. Zero or fewer would break or silently skip
            stale-path delete batching; more would exceed PostgreSQL's bind-parameter limit or
            expression depth and abort the chunk.
    """
    if not 1 <= chunk_size <= MAX_CHUNK_SIZE:
        raise ValueError(f"chunk_size must be between 1 and {MAX_CHUNK_SIZE}, got {chunk_size}")


def _get_entity_count(stmt: Any) -> int | None:
    """Get total count of entities from a select statement."""

    count_stmt = select(func.count()).select_from(stmt.subquery())
    return db.session.execute(count_stmt).scalar()


def run_indexing_for_entity(
    entity_kind: EntityType,
    entity_id: str | None = None,
    dry_run: bool = False,
    force_index: bool = False,
    chunk_size: int = 1000,
    show_progress: bool = False,
) -> None:
    """Stream and index entities for the given kind.

    Builds a streaming query via the entity's registry config, disables ORM eager
    loads when applicable and delegates processing to `Indexer`.

    When `entity_id` is given and that entity no longer exists, its index records are
    removed instead, so indexing a deleted entity brings the index in line with it.

    Args:
        entity_kind (EntityType): The entity type to index (must exist in
            `ENTITY_CONFIG_REGISTRY`).
        entity_id (Optional[str]): If provided, restricts indexing to a single
            entity (UUID string).
        dry_run (bool): When True, runs the full pipeline without performing
            writes or external embedding calls.
        force_index (bool): When True, re-indexes all fields regardless of
            existing hashes.
        chunk_size (int): Number of rows fetched per round-trip and passed to
            the indexer per batch. Must be between 1 and `MAX_CHUNK_SIZE`.
        show_progress (bool): When True, logs progress for each processed entity.

    Returns:
        None

    Raises:
        ValueError: If `chunk_size` is outside `1..MAX_CHUNK_SIZE`.
    """
    _validate_chunk_size(chunk_size)
    config = ENTITY_CONFIG_REGISTRY[entity_kind]

    stmt = config.get_all_query(entity_id)

    read_session = db.session
    # Protect the originating Session for the complete read/iteration pipeline,
    # not just Indexer planning: counting and the initial execute can autoflush too.
    # The removal below owns a scope of its own and so needs this session's connection
    # back; only a transaction this call began on an engine-bound session is ours to end.
    # A transaction the caller brought, or one begun on a connection bound from outside,
    # is not ours to roll back.
    read_transaction_is_ours = not read_session.in_transaction() and not _has_external_transaction(read_session)
    with read_session.no_autoflush if dry_run else nullcontext():
        total_count = _get_entity_count(stmt) if show_progress else None

        stmt = stmt.execution_options(stream_results=True, yield_per=chunk_size)
        entities = peekable(read_session.execute(stmt).scalars())

        if entity_id and not entities:
            if read_transaction_is_ours:
                # A pool sized to a single connection would otherwise have none left to give
                # the removal's scope while this stream still holds one.
                read_session.rollback()
            _remove_entity_from_index(entity_kind, entity_id, dry_run)
            return

        indexer = Indexer(
            config=config,
            dry_run=dry_run,
            force_index=force_index,
            chunk_size=chunk_size,
            show_progress=show_progress,
            total_count=total_count,
            cleanup_orphans=entity_id is None,
        )

        indexer.run(entities)


def _remove_entity_from_index(
    entity_kind: EntityType, entity_id: str, dry_run: bool, session: Session | None = None
) -> None:
    """Delete every index record of one entity that no longer exists.

    The `Indexer` can't do this: it only cleans up the entities it is handed.

    Args:
        entity_kind (EntityType): The entity type the id belongs to.
        entity_id (str): The entity to remove. An id that is not a UUID can't be in the index and is ignored.
        dry_run (bool): When True, nothing is deleted.
        session (Optional[Session]): Idle Session to own for this removal. By default
            a fresh database scope supplies it. Active Session/external Connection
            transactions and DBAPI AUTOCOMMIT are rejected, as in Indexer.run().
    """
    if dry_run or not is_uuid(entity_id):
        return

    # The originating stream query already autobegan its read Session. Removal
    # must own a different write scope rather than commit/join that transaction.
    with db.database_scope() if session is None else nullcontext():
        target = session if session is not None else db.session
        with _maybe_begin(target, allow_borrow=False):
            config = ENTITY_CONFIG_REGISTRY[entity_kind]
            indexer = Indexer(config=config, dry_run=False, force_index=False)
            indexer._ensure_statement_fresh_isolation(target)
            acquire_search_index_write_lock(target, entity_kind)
            # A restore/recreate and newer hook can commit after the initial miss.
            # Respect config filters (including soft deletion) and do not delete
            # its newer index merely because the pre-lock stream found nothing.
            # Let the config normalize UUID input while retaining plain-string
            # schedule IDs. Compare existence, never input/returned ID spellings.
            pk_column = getattr(config.table, config.pk_name)
            source_query = config.get_all_query(entity_id).with_only_columns(pk_column)
            if target.scalar(source_query) is not None:
                logger.debug("Cancelled index removal: entity is indexable again", entity_id=entity_id)
                return
            target.execute(
                delete(AiSearchIndex)
                .where(AiSearchIndex.entity_type == entity_kind.value)
                .where(AiSearchIndex.entity_id == UUID(entity_id))
                .execution_options(synchronize_session=False)
            )
    logger.debug("Removed deleted entity from the search index", entity_kind=entity_kind.value, entity_id=entity_id)


def run_indexing_for_all_entities(force_index: bool = False, chunk_size: int = DEFAULT_BULK_CHUNK_SIZE) -> None:
    """Index every registered entity type, then resynchronize the distinct-paths table.

    Unchanged fields are skipped via the hash cache, so this is cheap to run after every
    migration unless `force_index` is set.

    Args:
        force_index (bool): When True, re-indexes all fields regardless of existing hashes.
        chunk_size (int): Entities per index transaction; must be between 1 and
            `MAX_CHUNK_SIZE`. The default is
            conservatively small because embedding batches of a chunk are materialized in
            memory before the write lock is taken, so retained embedding-vector memory scales
            as roughly chunk_size × embeddable fields per entity × 48 KiB per 1536-dim vector.
            Raise it for thin data models or when embeddings are disabled; lower it on
            memory-tight deployments. Changing the chunk size never duplicates embedding
            inputs: each field that passes the embeddability and token checks is placed in
            exactly one batch, but each chunk flushes its final batch at chunk end, so
            smaller chunks can issue more (smaller) embedding API requests.

    Raises:
        ValueError: If `chunk_size` is outside `1..MAX_CHUNK_SIZE`; a zero or negative size would
            break or silently skip stale-path delete batching, and a larger one would exceed
            PostgreSQL's bind-parameter limit or expression depth and abort the chunk.
    """
    _validate_chunk_size(chunk_size)

    for entity_kind in ENTITY_CONFIG_REGISTRY:
        logger.info("Indexing entities", entity_kind=entity_kind.value)
        run_indexing_for_entity(entity_kind=entity_kind, force_index=force_index, chunk_size=chunk_size)
    rebuild_search_paths()


def rebuild_search_paths() -> None:
    """Recompute the ai_search_paths distinct-paths table from ai_search_index.

    Truncates the derived table and repopulates it with exact reference counts in a
    single pass. Serves as the migration backfill logic and as a drift-recovery
    command if a refcount is ever corrupted (e.g. by manual DB surgery).
    """
    db.session.execute(text("TRUNCATE TABLE ai_search_paths"))
    db.session.execute(
        text(
            "INSERT INTO ai_search_paths (entity_type, path, value_type, refcount) "
            "SELECT entity_type, path, value_type, count(*) "
            "FROM ai_search_index GROUP BY entity_type, path, value_type"
        )
    )
    db.session.commit()
