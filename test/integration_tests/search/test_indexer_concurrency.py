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

"""Real-transaction regressions for deduplication combined with index write locks."""

import time
from contextlib import contextmanager
from threading import Event, Thread
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from orchestrator.core.db import db
from orchestrator.core.db.models import AiSearchEmbedding, AiSearchIndex, WorkflowTable
from orchestrator.core.search.core.embedding import EmbeddingIndexer
from orchestrator.core.search.core.types import EntityType, ExtractedField, FieldType
from orchestrator.core.search.indexing.indexer import Indexer, acquire_search_index_write_lock
from orchestrator.core.search.indexing.registry import ENTITY_CONFIG_REGISTRY
from orchestrator.core.settings import llm_settings
from test.integration_tests._committing_session import committing_db_session as committing_fixture

pytestmark = [pytest.mark.search, pytest.mark.timeout(30)]


def _vector():
    return [0.1] + [0.0] * (llm_settings.EMBEDDING_DIMENSION - 1)


@pytest.fixture
def workflow_entity(committing_db_session, monkeypatch):
    root = WorkflowTable(workflow_id=uuid4(), name=f"vector-race-{uuid4()}", target="SYSTEM", description="shared text")
    with Session(db.engine, expire_on_commit=False) as session, session.begin():
        session.add(root)
    field = ExtractedField(path="workflow.description", value="shared text", value_type=FieldType.STRING)
    config = ENTITY_CONFIG_REGISTRY[EntityType.WORKFLOW]
    monkeypatch.setattr(config.traverser, "get_fields", lambda *_args, **_kwargs: [field])
    with (
        patch("litellm.utils.get_max_tokens", return_value=8191),
        patch("litellm.utils.encode", return_value=[1]),
        patch.object(llm_settings, "EMBEDDING_API_ENABLED", True),
    ):
        yield root, field, config


def _seed_vector(embedding_hash):
    with Session(db.engine) as session, session.begin():
        session.add(AiSearchEmbedding(entity_type="WORKFLOW", embedding_hash=embedding_hash, embedding=_vector()))


def _stored_pointer(entity_id):
    with Session(db.engine) as session:
        pointer = session.scalar(select(AiSearchIndex.embedding_hash).where(AiSearchIndex.entity_id == entity_id))
        assert pointer is not None
        assert session.get(AiSearchEmbedding, ("WORKFLOW", pointer)) is not None
        return pointer


def test_cleanup_between_planning_and_locking_is_recovered_in_same_run(workflow_entity, monkeypatch):
    root, field, config = workflow_entity
    indexer = Indexer(config, dry_run=False, force_index=False)
    embedding_hash = indexer._embedding_hash(field)
    _seed_vector(embedding_hash)  # an orphan that the unlocked plan will choose to reuse
    cleanup_ran = False
    sent = []

    def lock_after_cleanup(session, kind):
        nonlocal cleanup_ran
        if not cleanup_ran:
            cleanup_ran = True
            with Session(db.engine) as cleaner:
                Indexer(config, dry_run=False, force_index=False, cleanup_orphans=True)._cleanup_orphan_embeddings(
                    cleaner
                )
        acquire_search_index_write_lock(session, kind)

    def embed(texts, dry_run):
        # run()'s ambient write session is the one executing this API boundary.
        assert not db.session.scalar(
            text("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid())")
        )
        sent.extend(texts)
        return [_vector() for _ in texts]

    monkeypatch.setattr("orchestrator.core.search.indexing.indexer.acquire_search_index_write_lock", lock_after_cleanup)
    monkeypatch.setattr(EmbeddingIndexer, "get_embeddings_from_api_batch", embed)

    assert indexer.run([root]) == 1
    assert cleanup_ran
    assert sent == ["workflow.description: shared text"]
    assert _stored_pointer(root.workflow_id) == embedding_hash


def test_orphan_cleanup_waits_for_a_writer_transaction(workflow_entity, monkeypatch):
    _, field, config = workflow_entity
    indexer = Indexer(config, dry_run=False, force_index=False, cleanup_orphans=True)
    embedding_hash = indexer._embedding_hash(field)
    _seed_vector(embedding_hash)
    ready = Event()
    done = Event()
    waiter = {}
    errors = []

    def observed_lock(session, kind):
        waiter["pid"] = session.scalar(text("SELECT pg_backend_pid()"))
        ready.set()
        acquire_search_index_write_lock(session, kind)

    def clean():
        try:
            with Session(db.engine) as session:
                indexer._cleanup_orphan_embeddings(session)
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()

    monkeypatch.setattr("orchestrator.core.search.indexing.indexer.acquire_search_index_write_lock", observed_lock)
    thread = Thread(target=clean)
    try:
        with Session(db.engine) as holder, holder.begin():
            acquire_search_index_write_lock(holder, EntityType.WORKFLOW)
            holder_pid = holder.scalar(text("SELECT pg_backend_pid()"))
            thread.start()
            assert ready.wait(timeout=5)
            deadline = time.monotonic() + 5
            blockers = []
            with db.engine.connect() as observer:
                while time.monotonic() < deadline and not done.is_set():
                    blockers = observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": waiter["pid"]})
                    if holder_pid in blockers:
                        break
                    time.sleep(0.01)
            assert holder_pid in blockers
            assert not done.is_set()
    finally:
        if thread.ident is not None:
            thread.join(timeout=5)

    assert not thread.is_alive()
    assert errors == []
    with Session(db.engine) as reader:
        assert reader.get(AiSearchEmbedding, ("WORKFLOW", embedding_hash)) is None


@pytest.mark.parametrize("force_index", [False, True])
def test_failed_older_embedding_preserves_concurrent_same_content_repair(workflow_entity, monkeypatch, force_index):
    root, field, config = workflow_entity
    indexer = Indexer(config, dry_run=False, force_index=force_index)
    indexer._entity_titles[str(root.workflow_id)] = field.value
    baseline = indexer._make_indexable_record(field, str(root.workflow_id), None)
    with Session(db.engine) as session, session.begin():
        session.execute(indexer._get_upsert_statement(), [baseline])
    calls = []

    def failing_after_repair(texts, dry_run):
        calls.extend(texts)
        with patch.object(
            EmbeddingIndexer,
            "get_embeddings_from_api_batch",
            side_effect=lambda values, dry: [_vector() for _ in values],
        ):
            with Session(db.engine) as hook, hook.begin():
                fresh = hook.get_one(WorkflowTable, root.workflow_id)
                Indexer(config, dry_run=False, force_index=False)._process_chunk([fresh], hook)
        return [[] for _ in texts]

    monkeypatch.setattr(EmbeddingIndexer, "get_embeddings_from_api_batch", failing_after_repair)
    assert indexer.run([root]) == 1
    assert calls == ["workflow.description: shared text"]
    assert _stored_pointer(root.workflow_id) == indexer._embedding_hash(field)


def test_committing_fixture_removes_new_vectors_and_preserves_existing_ones(db_session):
    """Drive the fixture's real scope so cleanup is observable before this test ends."""
    existing_hash, new_hash = uuid4().hex, uuid4().hex
    _seed_vector(existing_hash)
    try:
        with contextmanager(committing_fixture.__wrapped__)(db_session):
            _seed_vector(new_hash)
        with Session(db.engine) as reader:
            assert reader.get(AiSearchEmbedding, ("WORKFLOW", existing_hash)) is not None
            assert reader.get(AiSearchEmbedding, ("WORKFLOW", new_hash)) is None
    finally:
        with Session(db.engine) as cleanup, cleanup.begin():
            cleanup.execute(
                delete(AiSearchEmbedding).where(AiSearchEmbedding.embedding_hash.in_([existing_hash, new_hash]))
            )
