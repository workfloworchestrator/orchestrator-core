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

import hashlib
from collections.abc import Generator, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from functools import lru_cache
from itertools import chain
from typing import Any, NamedTuple
from uuid import UUID

import structlog
from more_itertools import chunked
from sqlalchemy import String, case, cast, delete, exists, select, text, tuple_
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.dialects.postgresql.dml import Insert
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy_utils.types.ltree import Ltree

from orchestrator.core.db import db
from orchestrator.core.db.models import AiSearchEmbedding, AiSearchIndex
from orchestrator.core.domain.context_cache import cache_subscription_models
from orchestrator.core.search.core.embedding import EmbeddingIndexer, compute_embedding_hash
from orchestrator.core.search.core.types import EmbeddingRecord, EntityType, ExtractedField, IndexableRecord
from orchestrator.core.search.core.validators import is_uuid
from orchestrator.core.search.indexing.registry import PG_UUID_PATTERN, EntityConfig
from orchestrator.core.search.indexing.traverse import DatabaseEntity
from orchestrator.core.settings import llm_settings

logger = structlog.get_logger(__name__)

_SEARCH_INDEX_WRITE_LOCK = text(
    "SELECT pg_advisory_xact_lock(hashtext('orchestrator.search.indexer'), hashtext(:entity_type))"
)


def acquire_search_index_write_lock(session: Session, entity_kind: EntityType) -> None:
    """Serialize writes for this entity type within the current transaction.

    The `ai_search_paths` trigger updates shared path rows. A bulk chunk and a
    single-entity chunk can touch those rows in opposite orders and deadlock.
    Entity types use separate locks because their trigger keys cannot overlap.

    The lock is transaction-scoped: it is released when the caller's transaction
    commits, so acquire it in the same transaction as the writes it protects.
    """
    session.execute(_SEARCH_INDEX_WRITE_LOCK, {"entity_type": entity_kind.value})


def _has_external_transaction(session: Session) -> bool:
    """Check an idle Session's bind without opening a connection or autobeginning.

    Call before beginning a Session transaction: an engine binding is owned, whereas
    a bound Connection can already carry a transaction that Session.commit() cannot end.
    """
    bind = session.get_bind()
    return isinstance(bind, Connection) and bind.in_transaction()


class IndexBatch(NamedTuple):
    """What one flush writes: the index rows, and the vectors they point at that are not stored yet."""

    records: list[IndexableRecord]
    embeddings: list[EmbeddingRecord]


class StoredHashes(NamedTuple):
    """The hashes stored on an existing index row."""

    content_hash: str
    embedding_hash: str | None


def _index_entity_id(entity_id: UUID) -> str:
    """The lowercase canonical string of an entity id from the `ai_search_index` UUID column."""
    return str(entity_id)


def _source_entity_id(entity_id: str) -> str:
    """The lowercase canonical string of a source primary key, via a `UUID()` round-trip.

    A source table can spell the same UUID differently, e.g. in uppercase; the index column cannot. Ids that
    are not UUIDs pass through unchanged: they can never match an index row, and a real query against the
    UUID column rejects them before this point anyway.
    """
    try:
        return str(UUID(entity_id))
    except ValueError:
        return entity_id


@contextmanager
def _maybe_begin(session: Session | None, *, allow_borrow: bool = True) -> Iterator[None]:
    if session is None:
        yield
    elif session.in_transaction():
        if not allow_borrow:
            raise RuntimeError(
                "The write session already has an active transaction that this indexer does not "
                "own: joining it would mean no one ever commits, so every write would silently "
                "roll back when the session scope ends. Most likely the entities iterable lazily "
                "queried db.session while Indexer.run() was setting up its own session — pass a "
                "materialized sequence (list(...)) to run(), or commit per chunk when driving "
                "_process_chunk directly."
            )
        # The caller already owns an open transaction: join it, do not begin or commit.
        yield
    else:
        if not allow_borrow and _has_external_transaction(session):
            raise RuntimeError(
                "The write session is bound to a Connection with an externally begun transaction: "
                "Session.commit() cannot release its advisory locks or guarantee persistence. "
                "Use an engine-bound session or a Connection without an active transaction; "
                "only the caller may commit or roll back the external transaction."
            )
        with session.begin():
            yield


@contextmanager
def _maybe_progress(show_progress: bool, total_count: int | None, label: str) -> Iterator[Any]:
    """Context manager that optionally creates a progress bar."""
    if show_progress:
        import typer

        bar: Any = typer.progressbar(
            length=total_count,
            label=label,
            show_eta=True,
            show_percent=bool(total_count),
        )
        with bar as progress:
            yield progress
    else:
        yield None


class Indexer:
    """Index entities into `AiSearchIndex` using streaming reads and batched writes.

    Entities are read from a streaming iterator and accumulated into chunks of
    size `chunk_size`. For each chunk, the indexer extracts fields, diffs via
    content hashes, deletes stale paths, and prepares upserts. `embedding_hash`
    points an embeddable field at its vector, so only distinct unseen texts go to
    the embedding API. They are buffered against a token budget (model context
    window minus a safety margin) and flushed when the next text would exceed it.

    Each flush (or end-of-chunk) emits an `IndexBatch`. All batches of a chunk are built before any is written. The
    new vectors of the chunk are then inserted in one pass sorted by hash, before the rows that reference them, in the
    same chunk transaction. A text without a vector is written without its hash, so the next run embeds it again.

    Args:
        config (EntityConfig): Registry config describing the entity kind,
            ORM table, and traverser.
        dry_run (bool): If True, skip DELETE/UPSERT statements and external
            embedding calls.
        force_index (bool): If True, re-index all fields for each entity and re-embed every text.
        chunk_size (int): Number of entities to process per batch. Defaults to 1000.
        cleanup_orphans (bool): If True, after a full run of the entity type delete the index rows of entities
            that don't have a source, then the embeddings that no index row references.

    Notes:
        - Non-dry-run runs open a write session and wrap each processed chunk in
          a transaction (`Session.begin()`).
        - Writes for the same entity kind are serialized per transaction. This prevents
          concurrent chunks from deadlocking in the `ai_search_paths` maintenance trigger.
        - Upsert batches are built (including embedding API calls) before the lock is
          acquired, so embedding latency is not spent holding the lock. This holds one
          chunk's worth of embedded records in memory before the first write; the chunk's
          fields are already fully materialized by `determine_changes`.
        - Read queries use the passed session when available, otherwise the
          generic `db.session`.
        - The batches of a chunk are written together, so the embedding calls of a
          chunk happen before its writes and no lock is held across an API call.

    Workflow:
        1) Stream entities (yield_per=chunk_size) and accumulate into a chunk.
        2) Begin transaction for the chunk.
        3) determine_changes() → fields_to_upsert, paths_to_delete, baseline_hashes.
        4) Build batches: buffer the distinct unseen texts of embeddable fields and track
            a running token count, flushing when the next text would exceed the token
            budget (model max context - safety margin). All other records accumulate in
            parallel and do not affect flushing. A text sent to the API costs no call
            again in the same run, also when it failed; the next run retries it.
        5) Acquire an entity-kind write lock when the chunk has changes, then revalidate
            the prepared work against the stored state under the lock and drop what went stale.
        6) Delete stale paths (skipped in dry_run).
        7) Insert all new vectors of the chunk sorted by hash, then UPSERT the index rows of each batch
            (skip in dry_run).
        8) Commit transaction (auto on context exit).
        9) Repeat until the stream is exhausted.
        10) Retry dropped entities once, then if `cleanup_orphans`, delete the index rows of entities
            that don't have a source, and the embeddings that no index row points at (skip in dry_run).
    """

    def __init__(
        self,
        config: EntityConfig,
        dry_run: bool,
        force_index: bool,
        chunk_size: int = 1000,
        show_progress: bool = False,
        total_count: int | None = None,
        cleanup_orphans: bool = False,
    ) -> None:
        self.config = config
        self.cleanup_orphans = cleanup_orphans
        self.dry_run = dry_run
        self.force_index = force_index
        self.chunk_size = chunk_size
        self.show_progress = show_progress
        self.total_count = total_count
        self.embedding_model = llm_settings.EMBEDDING_MODEL
        self.logger = logger.bind(entity_kind=config.entity_kind.value)
        self._entity_titles: dict[str, str] = {}
        # Hashes of the texts that need no embedding call for the rest of this run: those that already have a stored
        # vector, and those already sent to the API, also when the call failed. Reset per run, so a failed text is
        # retried by the next run.
        self._handled_embedding_hashes: set[str] = set()
        # The sent texts that got no vector. Their rows are written without the hash.
        self._failed_embedding_hashes: set[str] = set()
        # Entities whose prepared work lost the race under the write lock; run() retries them once.
        self._dropped_entity_ids: set[str] = set()
        # Entities the planning reload could not find in the source. They have no prepared work to
        # drop, so they are queued here instead and picked up by the retry's late cleanup.
        self._missing_source_ids: set[str] = set()

    def run(self, entities: Iterable[DatabaseEntity]) -> int:
        """Orchestrates the entire indexing process.

        ``entities`` must not lazily query ``db.session`` while being consumed inside
        ``run()`` (e.g. an unfinished ``yield from db.session.scalars(...)``): that
        autobegins the very session ``run()`` intends to own, and the first chunk
        raises instead of writing. Materialize the stream before calling ``run()``.

        The session factory must bind to an engine or a connection without an externally
        begun transaction. External transactions are rejected before chunk planning:
        Session-level commits cannot release their advisory locks or guarantee persistence.
        """
        self._dropped_entity_ids.clear()  # a failed earlier run's drops belong to no one but the next reindex
        chunk: list[DatabaseEntity] = []
        total_records_processed = 0
        total_identical_records = 0
        self._handled_embedding_hashes = set()
        self._failed_embedding_hashes = set()

        write_scope = db.database_scope() if not self.dry_run else nullcontext()

        def flush() -> None:
            nonlocal total_records_processed, total_identical_records
            with _maybe_begin(session, allow_borrow=False):
                processed_in_chunk, identical_in_chunk, dropped_in_chunk = self._process_chunk(chunk, session)
                total_records_processed += processed_in_chunk
                total_identical_records += identical_in_chunk
                self._dropped_entity_ids.update(dropped_in_chunk)
            chunk.clear()

        with write_scope as database:
            session: Session | None = getattr(database, "session", None)

            with _maybe_progress(
                self.show_progress, self.total_count, f"Indexing {self.config.entity_kind.value}"
            ) as progress:
                for entity in entities:
                    chunk.append(entity)

                    if len(chunk) >= self.chunk_size:
                        flush()
                        if progress:
                            progress.update(self.chunk_size)

                if chunk:
                    flush()
                    if progress:
                        progress.update(len(chunk))

            if session is not None and not self.dry_run and self._dropped_entity_ids:
                retry_processed, retry_identical = self._retry_dropped(session)
                total_records_processed += retry_processed
                total_identical_records += retry_identical

            self._cleanup_orphan_indexes(session)
            self._cleanup_orphan_embeddings(session)

        final_log_message = (
            f"processed {total_records_processed} records and skipped {total_identical_records} identical records."
        )
        self.logger.info(
            f"Dry run, would have indexed {final_log_message}"
            if self.dry_run
            else f"Indexing done, {final_log_message}"
        )
        return total_records_processed

    def _cleanup_orphan_indexes(self, session: Session | None) -> None:
        """Delete the index rows of entities of this type whose source no longer exists.

        A reindex only streams entities the source still has, so rows left behind by an entity that was
        deleted without reindexing it were never revisited. A dry run only reports how many entities it
        would clean up.
        """
        if not self.cleanup_orphans:
            return
        if session is None or self.dry_run:
            with db.session.no_autoflush:
                orphan_entity_ids = self._get_entity_ids_with_removed_sources(db.session)
            self.logger.info(
                "Dry run, would have deleted index rows of entities that have no source",
                deleted=len(orphan_entity_ids),
            )
            return
        with _maybe_begin(session, allow_borrow=False):
            orphan_entity_ids = self._get_entity_ids_with_removed_sources(session)

        def delete_partition(partition: list[str]) -> set[str]:
            # Each chunk gets its own transaction, so a failure rolls back one chunk and not the whole cleanup.
            with _maybe_begin(session, allow_borrow=False):
                return self._delete_rows_for_missing_entities(partition, session)

        deleted_entity_ids = {
            entity_id
            for partition in chunked(orphan_entity_ids, self.chunk_size)
            for entity_id in delete_partition(partition)
        }
        if deleted_entity_ids:
            self.logger.info("Deleted index rows of entities that have no source", deleted=len(deleted_entity_ids))

    def _cleanup_orphan_embeddings(self, session: Session | None) -> None:
        if session is None or self.dry_run or not self.cleanup_orphans:
            return
        with _maybe_begin(session, allow_borrow=False):
            self._ensure_statement_fresh_isolation(session)
            acquire_search_index_write_lock(session, self.config.entity_kind)
            deleted = self._delete_orphan_embeddings(session)
        self.logger.debug(f"Deleted {deleted} orphan embeddings.")

    def _delete_orphan_embeddings(self, session: Session) -> int:
        """Delete the embeddings of this run's entity type that no index row references.

        The caller holds this entity type's write lock. Chunks revalidate reused
        vector existence under the same lock, because cleanup can delete a vector
        between a chunk's unlocked planning and its lock acquisition.

        Returns:
            The number of embeddings deleted.
        """
        referenced = exists().where(
            AiSearchIndex.entity_type == AiSearchEmbedding.entity_type,
            AiSearchIndex.embedding_hash == AiSearchEmbedding.embedding_hash,
        )
        result = session.execute(
            delete(AiSearchEmbedding).where(AiSearchEmbedding.entity_type == self.config.entity_kind.value, ~referenced)
        )
        return result.rowcount  # type: ignore[attr-defined]

    def _retry_dropped(self, session: Session) -> tuple[int, int]:
        """Reprocess entities whose prepared work lost the race, exactly once.

        Each partition is reloaded through the config's own query inside the transaction that is
        about to write, so the retry plans from state at least as fresh as the drop. Every planning
        attempt opens its own empty model cache and refreshes ORM state after its baseline read, so
        a caller must not hold an active model cache around indexing. Work dropped again is logged
        and abandoned: looping on a continuously updated entity would starve the run, and the next
        scheduled reindex picks the leftovers up.

        The retry is skipped when the caller owns the transaction (on the Session or its bound
        Connection): the advisory lock is transaction-scoped, so the first pass's lock is still
        held and the retry's embedding would run under it, blocking same-type hook writers.
        """
        entity_ids = sorted(self._dropped_entity_ids)
        self._dropped_entity_ids.clear()

        borrowed_reason = None
        if session.in_transaction():
            borrowed_reason = "transaction_borrowed"
        elif _has_external_transaction(session):
            borrowed_reason = "external_connection_transaction"

        if borrowed_reason is not None:
            self.logger.warning(
                "Skipped retry of dropped index work: caller transaction still open",
                entity_kind=self.config.entity_kind.value,
                dropped=len(entity_ids),
                dropped_entity_ids=entity_ids,
                reason=borrowed_reason,
            )
            return 0, 0

        processed = 0
        identical = 0
        second_pass_drops: set[str] = set()
        for i in range(0, len(entity_ids), self.chunk_size):
            partition = entity_ids[i : i + self.chunk_size]
            with _maybe_begin(session, allow_borrow=False):
                # Reload inside the transaction: executing before it would autobegin and
                # the next session.begin() would raise. Only rows still in the source
                # (config filters included) are retried.
                rows = self._load_source_entities(partition, session)
                if rows:
                    chunk_processed, chunk_identical, chunk_dropped = self._process_chunk(rows, session)
                    processed += chunk_processed
                    identical += chunk_identical
                    second_pass_drops.update(chunk_dropped)
                # Late cleanup: the source may have lost an id since the reload above, and running
                # it here keeps the embedding calls out of the write lock.
                self._delete_rows_for_missing_entities(partition, session)

        if second_pass_drops:
            self.logger.warning(
                "Dropped stale index work after retry",
                dropped=len(second_pass_drops),
                dropped_entity_ids=sorted(second_pass_drops),
            )

        return processed, identical

    def _delete_rows_for_missing_entities(self, entity_ids: list[str], session: Session) -> set[str]:
        """Delete the index rows of queued entities the source no longer returns, and return their ids.

        The retry calls it late in the partition — after embedding — under the write lock. Ids that
        vanished mid-run would lose their cancelled deletes for good otherwise, and bulk reindexes
        never stream missing entities again, so a stale row would stay searchable indefinitely.

        One DELETE scoped to this entity kind and the queued ids decides what to remove, with a
        correlated NOT EXISTS re-checking source existence (config filters included) at the delete's
        own statement snapshot, so a restore committed before it still wins. The re-check can only
        match the canonical spelling of an id — that is what the index stores — so an id spelled
        differently from its own UUID is skipped and its rows are left as they were.

        Two limitations are accepted rather than engineered around:

        * The NOT EXISTS is authoritative only at the delete's snapshot. A restore committed after
          it is not seen, so its rows are still removed and the entity is unindexed until its next
          reindex rebuilds them. Closing the window would mean serializing source restores against
          this cleanup or making identical-row reindexes take the lock.
        * Vectors left unreferenced by this cleanup are not pruned here. A full run reclaims whatever
          is still unreferenced in its own final orphan sweep; a single-entity run deliberately does no
          vector cleanup. A reused vector hanging around a little longer is a reasonable trade for not
          tracking it.
        """
        if not entity_ids:
            return set()
        self._ensure_statement_fresh_isolation(session)
        acquire_search_index_write_lock(session, self.config.entity_kind)
        # Skip an id the canonical-spelling re-check below cannot match; see the docstring.
        queued_ids = [
            UUID(entity_id) for entity_id in entity_ids if is_uuid(entity_id) and str(UUID(entity_id)) == entity_id
        ]
        if not queued_ids:
            return set()
        deleted = session.execute(
            delete(AiSearchIndex)
            .where(AiSearchIndex.entity_type == self.config.entity_kind.value)
            .where(AiSearchIndex.entity_id.in_(queued_ids))
            .where(~self._source_has_index_row_entity())
            .returning(AiSearchIndex.entity_id)
        )
        return {str(entity_id) for entity_id in deleted.scalars()}

    def _source_has_index_row_entity(self) -> ColumnElement[bool]:
        """Correlated EXISTS: the source, filters included, still returns the entity of an index row.

        A string pk is compared as a UUID, so a source id spelled differently (uppercase) still matches
        the canonical id in the index.
        """
        pk_column = getattr(self.config.table, self.config.pk_name)
        if isinstance(pk_column.type, String):
            source_uuid = case((pk_column.op("~")(PG_UUID_PATTERN), cast(pk_column, postgresql.UUID)))
            same_entity = source_uuid == AiSearchIndex.entity_id
        else:
            same_entity = pk_column == cast(AiSearchIndex.entity_id, pk_column.type)
        return exists(self.config.get_all_query(None).with_only_columns(pk_column).where(same_entity))

    def _get_entity_ids_with_removed_sources(self, session: Session) -> list[str]:
        """The ids of entities of this type that still have index rows although their source was removed.

        A reindex only streams entities the source still has, so these rows were never revisited.
        """
        removed_entities = session.scalars(
            select(AiSearchIndex.entity_id)
            .where(AiSearchIndex.entity_type == self.config.entity_kind.value)
            .where(~self._source_has_index_row_entity())
            .distinct()
        ).all()
        return list(map(str, removed_entities))

    def _process_chunk(
        self, entity_chunk: list[DatabaseEntity], session: Session | None = None
    ) -> tuple[int, int, list[str]]:
        """Process a chunk of entities.

        Returns (processed_records, identical_records, dropped_entity_ids): work that lost the race
        to a concurrent writer under the lock, plus entities the planning reload could not find in
        the source at all. ``run()`` collects them for the single bounded retry pass.

        Direct callers must end the underlying database transaction per chunk (or use ``run()``):
        Session.commit() alone cannot end an external bound-Connection transaction. The advisory
        lock is transaction-scoped, so a caller holding one transaction open across chunks keeps the
        lock from the first acquisition — later chunks embed under it, and ``_retry_dropped`` skips
        its retry entirely.
        """
        if not entity_chunk:
            return 0, 0, []

        self._entity_titles.clear()
        self._missing_source_ids.clear()

        fields_to_upsert, paths_to_delete, identical_count, baseline_hashes = self._determine_changes(
            entity_chunk, session
        )

        # The revalidation's correctness (and the delete/resurrection guards) depend on each
        # statement seeing the latest committed data; fixed-snapshot isolation levels defeat
        # it silently. Reject such sessions before spending embedding calls or taking locks.
        write_work_planned = bool(fields_to_upsert or paths_to_delete)
        if session is not None and not self.dry_run and write_work_planned:
            self._ensure_statement_fresh_isolation(session)

        # Build all batches (embedding API calls happen here) before the lock so external
        # latency does not stall same-type indexers waiting on the advisory lock. Delete-only
        # chunks skip this entirely: they need neither embeddings nor the tokenization setup.
        batches = list(self._generate_upsert_batches(fields_to_upsert)) if fields_to_upsert else []

        dropped_entity_ids: list[str] = sorted(self._missing_source_ids)
        if session is not None and not self.dry_run and write_work_planned:
            acquire_search_index_write_lock(session, self.config.entity_kind)
            # Prepared work may have gone stale while it was being embedded: a concurrent
            # indexer may have written newer values, or a removal may have deleted rows.
            # Revalidation logs the drop summary by reason.
            batches, paths_to_delete, revalidated_drops = self._revalidate_planned_writes(
                batches, paths_to_delete, baseline_hashes, session
            )
            dropped_entity_ids = sorted(set(dropped_entity_ids) | set(revalidated_drops))

        self._delete_stale_records(paths_to_delete, session)
        self._write_batches(batches, session)

        return sum(len(batch.records) for batch in batches), identical_count, dropped_entity_ids

    def _delete_stale_records(self, paths_to_delete: list[tuple[str, Ltree]], session: Session | None) -> None:
        """Delete planned stale index rows, or log them instead in dry-run mode."""
        if not paths_to_delete or session is None:
            return
        if self.dry_run:
            self.logger.debug(f"Dry Run: would have deleted {len(paths_to_delete)} stale records.")
        else:
            self.logger.debug(f"Deleting {len(paths_to_delete)} stale records in chunk.")
            self._execute_batched_deletes(paths_to_delete, session)

    @staticmethod
    def _reject_pending_changes(session: Session) -> None:
        """Require a clean planning session before any autoflush-capable read.

        The source-fresh reload refreshes eager-loaded related rows as well as roots.
        Restricting this check to planned roots would silently discard related edits;
        checking after a query would instead let autoflush hide the pending changes.
        """
        if len(session.dirty) or len(session.new) or len(session.deleted):
            raise RuntimeError(
                "The planning session has pending, unflushed changes; flush before indexing "
                "or plan from a clean session. The fresh reload also refreshes related rows "
                "and could discard pending edits."
            )

    def _ensure_statement_fresh_isolation(self, session: Session) -> None:
        """Require statement-fresh PostgreSQL isolation for the under-lock recheck.

        PostgreSQL implements READ UNCOMMITTED with READ COMMITTED semantics.
        Under REPEATABLE READ the transaction snapshot is fixed at the first read: the
        under-lock recheck would still see the pre-baseline world, admitting stale upserts
        and resurrecting entities deleted (and hook-removal-indexed) after planning — with
        no serialization error to surface it. The application never pins an isolation
        level, so a database or role default can set it silently; refuse such sessions
        instead of indexing unsafely.
        """
        connection = session.connection()
        # get_isolation_level() reports the server's isolation, NOT DBAPI AUTOCOMMIT.
        # Both supported PostgreSQL drivers expose their actual mode via this flag.
        dbapi_connection = connection.connection.dbapi_connection
        if dbapi_connection is not None and dbapi_connection.autocommit is True:
            raise RuntimeError(
                "Indexing requires a transaction-scoped advisory lock; DBAPI AUTOCOMMIT "
                "releases that lock after its statement and is unsupported."
            )
        level = connection.get_isolation_level()
        if isinstance(level, str) and level.strip().upper() not in {"READ COMMITTED", "READ UNCOMMITTED"}:
            raise RuntimeError(
                f"Indexing requires READ COMMITTED or READ UNCOMMITTED, found {level!r}: the under-lock "
                "revalidation must see data committed after the plan's baseline read, which fixed-"
                "snapshot isolation levels cannot."
            )

    def _load_source_entities(self, entity_ids: list[str], session: Session) -> list[DatabaseEntity]:
        """Reload entities through the config's own query.

        Filters (e.g. soft-delete), column types and eager loads are exactly what the indexer
        would see on a fresh run, so plans are never built from a stale stream snapshot.

        SubscriptionModel.from_subscription() reads rows through the ambient db.session, so
        subscription planning is only correct on that session — which run() always is.
        """
        if not entity_ids:
            return []
        self._reject_pending_changes(session)
        pk_column = getattr(self.config.table, self.config.pk_name)
        stmt = (
            self.config.get_all_query(None).where(pk_column.in_(entity_ids)).execution_options(populate_existing=True)
        )
        return list(session.execute(stmt).scalars().all())

    def _expire_planning_session_orm(self, session: Session | None) -> None:
        """Expire the clean planning Session so its reload repopulates from committed state.

        Only subscription write planning owns this: computed fields rebuild dependency
        models through the identity map, and a strongly pinned row stays stale without
        expiry. Cached domain models are the attempt cache scope's concern, not this.
        """
        if session is None or self.dry_run or self.config.entity_kind != EntityType.SUBSCRIPTION:
            return
        self._reject_pending_changes(session)
        session.expire_all()

    def _reload_entities_for_planning(self, entity_ids: list[str], session: Session) -> list[DatabaseEntity]:
        """Reload source entities and report any that disappeared before planning."""
        entities = self._load_source_entities(entity_ids, session)
        fresh_ids = {str(getattr(entity, self.config.pk_name)) for entity in entities}
        missing = set(entity_ids) - fresh_ids
        if missing:
            self.logger.info(
                "Skipped entities that disappeared before planning",
                entity_kind=self.config.entity_kind.value,
                missing=len(missing),
            )
            # Nothing is planned for them, so revalidation drops nothing for them either: queue them
            # for the retry's cleanup, or their rows stay searchable and no later run streams the id.
            self._missing_source_ids |= missing
        return entities

    def _write_batches(self, batches: list[IndexBatch], session: Session | None) -> None:
        """Insert the new vectors of a chunk sorted by hash, then upsert the index rows of each batch.

        The caller holds this entity type's advisory write lock (taken in ``_process_chunk``
        before revalidation), so these index-row writes are serialized against other same-type
        indexers.

        Concurrent runs, such as a process-exit hook and `index all`, can insert the same vectors. Sorting by hash
        gives those inserts a consistent order. A run that needs a vector being inserted by another chunk waits until
        that chunk commits or rolls back. This ordering covers only vectors; index-row deletes and upserts from
        writers that do not take this lock can still deadlock against these, causing PostgreSQL to abort one chunk
        transaction with SQLSTATE 40P01.
        """
        if self.dry_run:
            self._log_dry_run(batches)
        elif session is not None:
            self._insert_vectors(batches, session)
            self._upsert_rows(batches, session)

    def _log_dry_run(self, batches: list[IndexBatch]) -> None:
        for batch in batches:
            self.logger.debug(f"Dry Run: Would upsert {len(batch.records)} records.")

    def _insert_vectors(self, batches: list[IndexBatch], session: Session) -> None:
        """Insert the new vectors of the chunk in one statement sorted by hash."""
        embeddings = chain.from_iterable(batch.embeddings for batch in batches)
        vectors = {embedding["embedding_hash"]: embedding for embedding in embeddings}

        if vectors:
            session.execute(
                self._get_embedding_insert_statement(replace=self.force_index),
                [vectors[key] for key in sorted(vectors)],
            )

    def _upsert_rows(self, batches: list[IndexBatch], session: Session) -> None:
        upsert_stmt = self._get_upsert_statement()
        batches_with_records = (batch.records for batch in batches if batch.records)
        for batch_records in batches_with_records:
            session.execute(upsert_stmt, [self._without_failed_hash(record) for record in batch_records])

    def _without_failed_hash(self, record: IndexableRecord) -> IndexableRecord:
        if record["embedding_hash"] in self._failed_embedding_hashes:
            return {**record, "embedding_hash": None}
        return record

    def _determine_changes(
        self, entities: list[DatabaseEntity], session: Session | None = None
    ) -> tuple[list[tuple[str, ExtractedField]], list[tuple[str, Ltree]], int, dict[str, dict[str, StoredHashes]]]:
        """Identifies all changes across all entities using pre-fetched data.

        Returns (fields_to_upsert, paths_to_delete, identical_count, baseline_hashes). The
        baseline hash map is the stored state this plan was derived from; callers pass it to
        ``_revalidate_planned_writes`` under the write lock. Force mode forces every field
        into the plan but still reads real baselines, so a drifted row is repaired, not dropped.
        The stored vectors are marked as handled, so their texts cost no API call.
        """
        read_session = session or db.session
        if session is not None and not self.dry_run:
            self._reject_pending_changes(read_session)

        # Dry-run must not turn reads (including expired attributes and traversal's
        # relationship queries) into DML by autoflushing caller-owned pending changes.
        with read_session.no_autoflush if self.dry_run else nullcontext():
            entity_ids = [str(getattr(e, self.config.pk_name)) for e in entities]
            # Force mode still reads the real baselines: revalidation then repairs a drifted
            # row instead of dropping it as overwritten by a newer value.
            existing_hashes = self._get_all_existing_hashes(entity_ids, read_session)

            # Baseline first, then fresh ORM AND domain state. Every planning attempt gets its
            # own empty model cache; pre-baseline dependency cache hits can otherwise downgrade
            # an already-newer computed path even when the source root is freshly populated.
            with cache_subscription_models():
                self._expire_planning_session_orm(session)
                if session is not None and not self.dry_run:
                    entities = self._reload_entities_for_planning(entity_ids, read_session)

                fields_by_entity = self._extract_fields(entities)
                titles = {
                    entity_id: self.config.get_title_from_fields(fields)
                    for entity_id, fields in fields_by_entity.items()
                }
                self._entity_titles.update(titles)

                stored_embedding_hashes = self._stored_hashes_of_embeddable_fields(fields_by_entity, read_session)
                # A missing vector is a change only when the API can make it.
                vectors_expected = stored_embedding_hashes if llm_settings.EMBEDDING_API_ENABLED else None
                # Force mode rebuilds every field (an empty baseline marks them all changed) and
                # leaves removal of paths the entity no longer exposes to plain-reindex behavior.
                fields_to_upsert = self._changed_fields(
                    fields_by_entity, titles, {} if self.force_index else existing_hashes, vectors_expected
                )
                self._handled_embedding_hashes |= stored_embedding_hashes or set()
                paths_to_delete = [] if self.force_index else self._stale_paths(fields_by_entity, existing_hashes)
                identical_records_count = sum(len(fields) for fields in fields_by_entity.values()) - len(
                    fields_to_upsert
                )

                return fields_to_upsert, paths_to_delete, identical_records_count, existing_hashes

    def _fetch_alive_ids(self, entity_ids: list[str], session: Session) -> set[str]:
        """Return the subset of ``entity_ids`` that is still indexable in the source.

        Built on the config's own query so its filters apply (e.g. workflows soft-delete
        via ``deleted_at``), and ids bind as the strings the indexer keys on — schedule ids
        live in a string column and PostgreSQL has no varchar-vs-uuid comparison.
        """
        if not entity_ids:
            return set()
        # with_only_columns keeps the config query's FROM and filters (soft-delete included)
        # while projecting just the pk column object itself — so ids bind with the column's own
        # column type (no UUID coercion for string schedule ids) and synonym-named pks (process pid)
        # resolve to their real column.
        pk_column = getattr(self.config.table, self.config.pk_name)
        stmt = self.config.get_all_query(None).with_only_columns(pk_column).where(pk_column.in_(entity_ids))
        rows = session.execute(stmt).all()
        return {str(row[0]) for row in rows}

    def _stale_upsert_reason(
        self,
        record: IndexableRecord,
        alive: set[str],
        stored: dict[str, dict[str, StoredHashes]],
        baseline_hashes: dict[str, dict[str, StoredHashes]],
        missing_vectors: set[str],
    ) -> str | None:
        """Why this prepared upsert must not be written, or None when it is still valid.

        ``stored`` is the under-lock state and ``baseline_hashes`` the state the plan was
        derived from. A stored value that differs from both means a third writer won.

        Known limitation: content hashes establish value equality, not write ordering. If a
        value changes and then changes back to the baseline value within the comparison
        interval — from the baseline read under this chunk's transaction through the
        under-lock recheck, spanning the source reload, traversal, embedding and any wait
        for the advisory lock (which can be long even with no embedding at all) — the
        stored hash again equals the baseline and the prepared write is admitted. The index
        may converge on a later fresh hook write or scheduled reindex. Such admitted
        work is not detected or retried. Stronger write-order/source validation requires
        a separate design; hashes alone cannot establish it.
        """
        entity_id = record["entity_id"]
        if entity_id not in alive:
            # Entity was deleted after we read it; writing would resurrect its row.
            return "entity_deleted"
        baseline = baseline_hashes.get(entity_id, {}).get(str(record["path"]))
        current = stored.get(entity_id, {}).get(str(record["path"]))
        if current is None and baseline is not None:
            # Its index row was removed since planning; do not resurrect it.
            return "row_removed_since_planning"
        planned = StoredHashes(record["content_hash"], record["embedding_hash"])
        if current is not None and current not in (planned, baseline):
            # Include the pointer: a newer same-content embedding repair must
            # not be cleared by an older failed embedding attempt.
            return "overwritten_by_newer"
        if record["embedding_hash"] in missing_vectors:
            return "embedding_missing"
        return None

    def _revalidate_planned_writes(
        self,
        batches: list[IndexBatch],
        paths_to_delete: list[tuple[str, Ltree]],
        baseline_hashes: dict[str, dict[str, StoredHashes]],
        session: Session,
    ) -> tuple[list[IndexBatch], list[tuple[str, Ltree]], list[str]]:
        """Re-check prepared work against the state stored under the write lock.

        The chunk was planned at T0 and embedded outside the lock; meanwhile a single-entity
        indexer may have indexed newer values, or a removal may have deleted rows. Call this
        after ``acquire_search_index_write_lock`` and before writing. Returns the operations
        that are still valid plus the entity ids whose dropped upserts or cancelled deletes
        deserve a retry.
        """
        if not batches and not paths_to_delete:
            return batches, paths_to_delete, []

        entity_ids = sorted(
            {record["entity_id"] for batch in batches for record in batch.records}
            | {entity_id for entity_id, _ in paths_to_delete}
        )
        stored = self._get_all_existing_hashes(entity_ids, session)
        alive = self._fetch_alive_ids(entity_ids, session)
        missing_vectors = self._missing_embedding_hashes(batches, session)

        dropped_entity_ids: set[str] = set()
        counts: dict[str, int] = {
            "overwritten_by_newer": 0,
            "entity_deleted": 0,
            "row_removed_since_planning": 0,
            "embedding_missing": 0,
        }
        kept_batches: list[IndexBatch] = []
        for batch in batches:
            kept_batch: list[IndexableRecord] = []
            for record in batch.records:
                record = self._without_failed_hash(record)
                reason = self._stale_upsert_reason(record, alive, stored, baseline_hashes, missing_vectors)
                if reason is None:
                    kept_batch.append(record)
                else:
                    dropped_entity_ids.add(record["entity_id"])
                    counts[reason] += 1
            if kept_batch or batch.embeddings:
                # Handled hashes survive across chunks/retries, so their vector
                # payloads must be stored even when none of these records survive.
                kept_batches.append(IndexBatch(kept_batch, batch.embeddings))

        kept_batches = self._drop_unreferenced_vectors(batches, kept_batches)

        kept_deletes, cancelled_delete_entity_ids = self._revalidate_stale_deletes(
            paths_to_delete, baseline_hashes, stored
        )
        # A cancelled delete means the row was touched after planning; retry the entity so the
        # retry re-plans it from fresh state — deleting it if the field is still absent, keeping
        # it if it came back. An entity with both a dropped upsert and a cancelled delete is
        # queued once either way.
        dropped_entity_ids |= cancelled_delete_entity_ids
        delete_cancelled = len(paths_to_delete) - len(kept_deletes)

        if delete_cancelled or any(counts.values()):
            self.logger.info(
                "Dropped stale index work under lock",
                entity_kind=self.config.entity_kind.value,
                delete_cancelled=delete_cancelled,
                **counts,
            )
        return kept_batches, kept_deletes, sorted(dropped_entity_ids)

    def _drop_unreferenced_vectors(self, batches: list[IndexBatch], kept_batches: list[IndexBatch]) -> list[IndexBatch]:
        """Drop generated vectors no surviving record references, releasing their handled hashes.

        A vector whose every referencing record was dropped is only worth keeping if a surviving
        record in another batch references the same text. Anything else would be committed as an
        orphan that a single-entity run never cleans up, so drop it here and release its handled
        hash: the bounded retry re-plans the entity and re-embeds the text.
        """
        generated_by_hash = {vector["embedding_hash"]: vector for batch in batches for vector in batch.embeddings}
        surviving_references = {
            record["embedding_hash"] for batch in kept_batches for record in batch.records if record["embedding_hash"]
        }
        orphan_hashes = set(generated_by_hash) - surviving_references
        if not orphan_hashes:
            return kept_batches
        self._handled_embedding_hashes.difference_update(orphan_hashes)
        return [
            IndexBatch(batch.records, [v for v in batch.embeddings if v["embedding_hash"] not in orphan_hashes])
            for batch in kept_batches
        ]

    def _missing_embedding_hashes(self, batches: list[IndexBatch], session: Session) -> set[str]:
        """Refresh reuse/failure state under the lock before validating effective pointers."""
        generated = {vector["embedding_hash"] for batch in batches for vector in batch.embeddings}
        referenced = {
            record["embedding_hash"]
            for batch in batches
            for record in batch.records
            if record["embedding_hash"] is not None
        }
        reused = referenced - generated
        stored = self._existing_embedding_hashes(reused, session) if reused else set()
        # Another writer (or an earlier run) may have a usable vector despite this
        # run's failed refresh. Never let failure bookkeeping erase that repair.
        self._failed_embedding_hashes.difference_update(stored)
        missing = reused - stored - self._failed_embedding_hashes
        self._handled_embedding_hashes.difference_update(missing)
        return missing

    def _revalidate_stale_deletes(
        self,
        paths_to_delete: list[tuple[str, Ltree]],
        baseline_hashes: dict[str, dict[str, StoredHashes]],
        stored: dict[str, dict[str, StoredHashes]],
    ) -> tuple[list[tuple[str, Ltree]], set[str]]:
        """Keep only deletes whose rows were not touched after the baseline.

        Returns the deletes still to run plus the entity ids whose deletes were cancelled.
        A cancelled delete means the row changed after planning — a re-index or a pointer
        repair. The cancelled entities are handed to the bounded retry, which re-plans them
        from state at least as fresh as the cancellation: a field that is still absent is
        deleted again, a restored one is kept. The retry is best effort — a run that skips it
        (borrowed transaction) or a second cancellation leaves the row until the next
        scheduled reindex.
        """
        kept: list[tuple[str, Ltree]] = []
        cancelled_entity_ids: set[str] = set()
        for entity_id, path in paths_to_delete:
            if self._delete_was_cancelled(entity_id, str(path), baseline_hashes, stored):
                cancelled_entity_ids.add(entity_id)
            else:
                kept.append((entity_id, path))
        return kept, cancelled_entity_ids

    @staticmethod
    def _delete_was_cancelled(
        entity_id: str,
        path: str,
        baseline_hashes: dict[str, dict[str, StoredHashes]],
        stored: dict[str, dict[str, StoredHashes]],
    ) -> bool:
        """Cancel a planned delete when any stored hash change reveals a write after T0.

        The full tuple is compared: a changed content hash means the row was re-indexed, and a
        pointer-only change means it was touched another way (a vector repair, or a field that
        came back and was re-indexed). Both cancel, because only a fresh re-plan can tell a row
        that is still stale from one that is live again — the bounded retry makes that call.
        Same hash-equality-not-ordering limitation as the upsert rule above.
        """
        baseline = baseline_hashes.get(entity_id, {}).get(path)
        current = stored.get(entity_id, {}).get(path)
        return baseline is not None and current is not None and current != baseline

    def _extract_fields(self, entities: list[DatabaseEntity]) -> dict[str, list[ExtractedField]]:
        """The fields of each entity by entity ID."""
        return {
            str(getattr(entity, self.config.pk_name)): self.config.traverser.get_fields(
                entity, pk_name=self.config.pk_name, root_name=self.config.root_name
            )
            for entity in entities
        }

    def _changed_fields(
        self,
        fields_by_entity: dict[str, list[ExtractedField]],
        titles: dict[str, str],
        existing_hashes: dict[str, dict[str, StoredHashes]],
        stored_embedding_hashes: set[str] | None,
    ) -> list[tuple[str, ExtractedField]]:
        """The `(entity_id, field)` pairs that must be written again."""
        return [
            (entity_id, field)
            for entity_id, fields in fields_by_entity.items()
            for field in fields
            if self._is_changed(
                field, titles[entity_id], existing_hashes.get(entity_id, {}).get(field.path), stored_embedding_hashes
            )
        ]

    @staticmethod
    def _stale_paths(
        fields_by_entity: dict[str, list[ExtractedField]], existing_hashes: dict[str, dict[str, StoredHashes]]
    ) -> list[tuple[str, Ltree]]:
        """The `(entity_id, path)` pairs stored for an entity whose fields no longer have that path."""
        return [
            (entity_id, Ltree(path))
            for entity_id, fields in fields_by_entity.items()
            for path in set(existing_hashes.get(entity_id, {})) - {field.path for field in fields}
        ]

    def _stored_hashes_of_embeddable_fields(
        self, fields_by_entity: dict[str, list[ExtractedField]], session: Session
    ) -> set[str] | None:
        """The stored vector hashes among the embeddable fields, or None when nothing is looked up.

        None in a dry run (no writes) and with force_index (every text is embedded again and replaces its vector).
        """
        if self.dry_run or self.force_index:
            return None
        return self._existing_embedding_hashes(
            self._embeddable_hashes(chain.from_iterable(fields_by_entity.values())), session
        )

    def _embeddable_hashes(self, fields: Iterable[ExtractedField]) -> set[str]:
        """The vector hashes of the embeddable fields."""
        return {self._embedding_hash(field) for field in fields if field.value_type.is_embeddable(field.value)}

    def _is_changed(
        self, field: ExtractedField, title: str, stored: StoredHashes | None, stored_embedding_hashes: set[str] | None
    ) -> bool:
        """Whether a field must be written again, given its stored hashes and the vectors that exist."""
        if stored is None:
            return True
        if stored.content_hash != self._compute_content_hash(field.path, field.value, field.value_type, title):
            return True
        if stored_embedding_hashes is None or not field.value_type.is_embeddable(field.value):
            return False
        current = self._embedding_hash(field)
        return stored.embedding_hash != current or current not in stored_embedding_hashes

    def _execute_batched_deletes(self, paths_to_delete: list[tuple[str, Ltree]], session: Session) -> None:
        """Execute delete operations in batches to avoid PostgreSQL stack depth limits."""
        for i in range(0, len(paths_to_delete), self.chunk_size):
            batch = paths_to_delete[i : i + self.chunk_size]
            delete_stmt = (
                delete(AiSearchIndex)
                .where(AiSearchIndex.entity_type == self.config.entity_kind.value)
                .where(tuple_(AiSearchIndex.entity_id, AiSearchIndex.path).in_(batch))
            )
            session.execute(delete_stmt)
            self.logger.debug(f"Deleted batch of {len(batch)} records.")

    def _get_all_existing_hashes(self, entity_ids: list[str], session: Session) -> dict[str, dict[str, StoredHashes]]:
        """Fetches all existing hashes for a list of entity IDs in a single query.

        The result is keyed by the entity ids exactly as they were passed in. `ai_search_index.entity_id` is a
        UUID column, so rows come back in the canonical UUID spelling, while a string source primary key such as
        `WorkflowApschedulerJob.schedule_id` can hold the same UUID in another spelling.
        """
        if not entity_ids:
            return {}

        results = session.execute(
            select(
                AiSearchIndex.entity_id, AiSearchIndex.path, AiSearchIndex.content_hash, AiSearchIndex.embedding_hash
            ).where(
                AiSearchIndex.entity_id.in_(entity_ids),
                # Defensively scope the hash lookup to this indexer's entity type,
                # consistent with the per-type write lock and delete query.
                AiSearchIndex.entity_type == self.config.entity_kind.value,
            )
        ).all()

        # The UUID column returns canonical spellings, so group the rows by canonical id: every input spelling of
        # the same UUID receives the same hashes, whatever order the chunk lists them in. Ids that are not valid
        # UUIDs never reach this point: the query above compares them against the UUID column, which rejects them.
        rows_by_canonical_id: dict[str, dict[str, StoredHashes]] = {}
        for entity_id, path, content_hash, embedding_hash in results:
            rows_by_canonical_id.setdefault(_index_entity_id(entity_id), {})[str(path)] = StoredHashes(
                content_hash, embedding_hash
            )

        # A copy per spelling, so two spellings of one UUID never share a mutable inner dict.
        return {eid: dict(rows_by_canonical_id.get(_source_entity_id(eid), {})) for eid in entity_ids}

    def _embedding_hash(self, field: ExtractedField) -> str:
        """The hash that identifies the vector of an embeddable field."""
        return compute_embedding_hash(self.embedding_model, self._prepare_text_for_embedding(field))

    def _existing_embedding_hashes(self, hashes: set[str], session: Session) -> set[str]:
        """The subset of `hashes` that has a stored vector for this entity type."""

        def stored(batch: list[str]) -> set[str]:
            return set(
                session.scalars(
                    select(AiSearchEmbedding.embedding_hash).where(
                        AiSearchEmbedding.entity_type == self.config.entity_kind.value,
                        AiSearchEmbedding.embedding_hash.in_(batch),
                    )
                )
            )

        return {found for batch in chunked(sorted(hashes), self.chunk_size) for found in stored(batch)}

    def _generate_upsert_batches(
        self, fields_to_upsert: Iterable[tuple[str, ExtractedField]]
    ) -> Generator[IndexBatch, None, None]:
        """Buffers the distinct unseen texts by token count and yields batches of records plus new vectors.

        A text that is stored, buffered or sent earlier in this run is in `_handled_embedding_hashes` and costs no
        API call.
        """
        fields = list(fields_to_upsert)

        pending_texts: dict[str, str] = {}
        records: list[IndexableRecord] = []
        current_tokens = 0

        max_ctx = self._get_max_tokens()
        safe_margin = int(max_ctx * llm_settings.EMBEDDING_SAFE_MARGIN_PERCENT)
        token_budget = max(1, max_ctx - safe_margin)

        max_batch_size = llm_settings.EMBEDDING_MAX_BATCH_SIZE

        for entity_id, field, embedding_hash, item_tokens in self._price_fields(fields, max_ctx):
            if item_tokens is None:
                records.append(self._make_indexable_record(field, entity_id, embedding_hash))
            else:
                if pending_texts and (
                    current_tokens + item_tokens > token_budget
                    or (max_batch_size and len(pending_texts) >= max_batch_size)
                ):
                    yield self._flush_buffer(pending_texts, records)
                    pending_texts = {}
                    records = []
                    current_tokens = 0

                pending_texts[str(embedding_hash)] = self._prepare_text_for_embedding(field)
                current_tokens += item_tokens
                records.append(self._make_indexable_record(field, entity_id, embedding_hash))

        if pending_texts or records:
            yield self._flush_buffer(pending_texts, records)

    def _price_fields(
        self, fields: list[tuple[str, ExtractedField]], max_ctx: int
    ) -> Iterator[tuple[str, ExtractedField, str | None, int | None]]:
        """Yields `(entity_id, field, embedding_hash, tokens)` and drops fields that cannot be tokenized.

        `tokens` is None when no new vector is needed. A text joins `_handled_embedding_hashes` when its first field
        is yielded, so a failed request is not retried later in the same run. A field that exceeds the context window
        is yielded without embedding hash, so it stays text-searchable.

        When `EMBEDDING_API_ENABLED` is off no vector can be created, so no text is hashed or tokenized and the row
        is written without an embedding hash.
        """
        api_enabled = llm_settings.EMBEDDING_API_ENABLED
        for entity_id, field in fields:
            is_embeddable = api_enabled and field.value_type.is_embeddable(field.value)
            embedding_hash = self._embedding_hash(field) if is_embeddable else None
            if embedding_hash is None or embedding_hash in self._handled_embedding_hashes:
                yield entity_id, field, embedding_hash, None
            else:
                item_tokens = self._count_tokens(field)
                if item_tokens is None:
                    pass
                elif item_tokens > max_ctx:
                    self.logger.warning(
                        "Field exceeds context; indexing without embedding.",
                        path=field.path,
                        tokens=item_tokens,
                        max_ctx=max_ctx,
                    )
                    yield entity_id, field, None, None
                else:
                    self._handled_embedding_hashes.add(embedding_hash)
                    yield entity_id, field, embedding_hash, item_tokens

    def _count_tokens(self, field: ExtractedField) -> int | None:
        """The token count of the text of a field, or None when tokenization fails and the field is skipped."""
        # Imported lazily because importing litellm is expensive (multiple seconds).
        from litellm.utils import encode

        try:
            return len(encode(model=self.embedding_model, text=self._prepare_text_for_embedding(field)))
        except Exception as e:
            self.logger.warning("Tokenization failed; skipping.", path=field.path, err=str(e))
            return None

    def _flush_buffer(self, pending_texts: dict[str, str], records: list[IndexableRecord]) -> IndexBatch:
        """Embeds the buffered texts and combines them with the buffered records into one batch.

        Returns:
            The batch. A text whose vector came back empty gets no embedding and is remembered as failed, so the
            rows that point at it are written without its hash.

        Raises:
            ValueError: If the API returns another number of vectors than texts.
        """
        return IndexBatch(records, self._embed(pending_texts))

    def _embed(self, texts_by_hash: dict[str, str]) -> list[EmbeddingRecord]:
        """Embeds the texts in one API call. The texts that get no vector are added to the failed hashes."""
        if not texts_by_hash:
            return []

        vectors = EmbeddingIndexer.get_embeddings_from_api_batch(list(texts_by_hash.values()), self.dry_run)

        if len(texts_by_hash) != len(vectors):
            raise ValueError(f"Embedding mismatch: sent {len(texts_by_hash)}, received {len(vectors)}")

        entity_type = self.config.entity_kind.value
        self._failed_embedding_hashes.update(key for key, vector in zip(texts_by_hash, vectors) if not vector)
        return [
            EmbeddingRecord(entity_type=entity_type, embedding_hash=key, embedding=vector)
            for key, vector in zip(texts_by_hash, vectors)
            if vector
        ]

    def _get_max_tokens(self) -> int:
        """Gets max tokens, using a fallback from settings if necessary."""
        # Imported lazily because importing litellm is expensive (multiple seconds).
        from litellm.utils import get_max_tokens

        try:
            max_ctx = get_max_tokens(self.embedding_model)
            if isinstance(max_ctx, int):
                return max_ctx
        except Exception:
            # Allow local(unknown) models to fall back.
            self.logger.warning("Could not auto-detect max tokens.", model=self.embedding_model)

        max_ctx = llm_settings.EMBEDDING_FALLBACK_MAX_TOKENS
        if not isinstance(max_ctx, int):
            raise RuntimeError("Model not recognized and EMBEDDING_FALLBACK_MAX_TOKENS not set.")
        self.logger.warning("Using configured fallback token limit.", fallback=max_ctx)
        return max_ctx

    @staticmethod
    def _prepare_text_for_embedding(field: ExtractedField) -> str:
        return f"{field.path}: {str(field.value)}"

    @staticmethod
    def _compute_content_hash(path: str, value: Any, value_type: Any, entity_title: str = "") -> str:
        v = "" if value is None else str(value)
        content = f"{path}:{v}:{value_type}:{entity_title}"
        return hashlib.sha256(content.encode("utf-8")).hexdigest()

    def _make_indexable_record(
        self, field: ExtractedField, entity_id: str, embedding_hash: str | None
    ) -> IndexableRecord:
        entity_title = self._entity_titles[entity_id]
        return IndexableRecord(
            entity_id=entity_id,
            entity_type=self.config.entity_kind.value,
            entity_title=entity_title,
            path=Ltree(field.path),
            value=field.value,
            value_type=field.value_type,
            content_hash=self._compute_content_hash(field.path, field.value, field.value_type, entity_title),
            embedding_hash=embedding_hash,
        )

    @staticmethod
    @lru_cache(maxsize=1)
    def _get_upsert_statement() -> Insert:
        stmt = insert(AiSearchIndex)
        return stmt.on_conflict_do_update(
            index_elements=[AiSearchIndex.entity_id, AiSearchIndex.path],
            set_={
                AiSearchIndex.entity_title: stmt.excluded.entity_title,
                AiSearchIndex.value: stmt.excluded.value,
                AiSearchIndex.value_type: stmt.excluded.value_type,
                AiSearchIndex.content_hash: stmt.excluded.content_hash,
                AiSearchIndex.embedding_hash: stmt.excluded.embedding_hash,
            },
        )

    @staticmethod
    @lru_cache(maxsize=2)
    def _get_embedding_insert_statement(replace: bool = False) -> Insert:
        """The insert of new vectors.

        A concurrent run may have stored the same text, and both vectors are equally valid, so a conflict keeps the
        stored one. With `replace` (force_index) the new vector must win, because the stored one is what is refreshed.
        """
        stmt = insert(AiSearchEmbedding)
        if not replace:
            return stmt.on_conflict_do_nothing()
        return stmt.on_conflict_do_update(
            index_elements=[AiSearchEmbedding.entity_type, AiSearchEmbedding.embedding_hash],
            set_={AiSearchEmbedding.embedding: stmt.excluded.embedding},
        )
