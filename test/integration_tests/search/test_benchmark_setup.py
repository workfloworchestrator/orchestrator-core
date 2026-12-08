# Copyright 2019-2026 ESnet, GÉANT, SURF.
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

"""Committed benchmark preparation must respect the real indexer's source/transaction contract."""

from dataclasses import replace

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from orchestrator.core.db import ProductTable, SubscriptionTable, db
from orchestrator.core.search.indexing.indexer import Indexer
from test.benchmarks.search.corpus import build_corpus, corpus_entity_config
from test.benchmarks.search.profiles.network_services import NetworkServicesProfile

pytestmark = [pytest.mark.search, pytest.mark.timeout(60)]


@pytest.fixture
def corpus():
    full = build_corpus(NetworkServicesProfile(), 1, 0)
    return replace(full, entities=full.entities[:2])


def assert_clean(corpus):
    with db.engine.connect() as reader:
        assert not reader.scalars(
            select(SubscriptionTable.subscription_id).where(
                SubscriptionTable.subscription_id.in_([entity.entity_id for entity in corpus.entities])
            )
        ).all()
        assert (
            reader.scalar(
                select(func.count()).select_from(ProductTable).where(ProductTable.name.like("search-benchmark-%"))
            )
            == 0
        )
        assert reader.scalar(text("SELECT count(*) FROM ai_search_index")) == 0
        assert reader.scalar(text("SELECT count(*) FROM ai_search_paths")) == 0
        assert "autovacuum_enabled=false" not in (
            reader.scalar(text("SELECT reloptions FROM pg_class WHERE oid = 'ai_search_index'::regclass")) or []
        )


def test_indexed_corpus_commits_and_restores_sessions(corpus):
    from test.benchmarks.search import _database

    database = db.wrapped_database
    factory, scoped = database.session_factory, database.scoped_session
    with _database.indexed_corpus(corpus) as written:
        assert database.session_factory is factory
        assert database.scoped_session is scoped
        assert SubscriptionTable.query.session is scoped()
        with db.engine.connect() as reader:
            assert set(reader.scalars(select(SubscriptionTable.subscription_id))) == {
                entity.entity_id for entity in corpus.entities
            }
            assert written == reader.scalar(text("SELECT count(*) FROM ai_search_index"))
            assert written > len(corpus.entities)
            assert set(reader.scalars(text("SELECT DISTINCT entity_id FROM ai_search_index"))) == {
                entity.entity_id for entity in corpus.entities
            }
        with db.engine.begin() as writer:
            writer.execute(
                delete(SubscriptionTable).where(SubscriptionTable.subscription_id == corpus.entities[0].entity_id)
            )
        with Session(db.engine) as session:
            indexer = Indexer(corpus_entity_config(corpus), dry_run=False, force_index=True)
            assert indexer._fetch_alive_ids([str(entity.entity_id) for entity in corpus.entities], session) == {
                str(corpus.entities[1].entity_id)
            }
    assert_clean(corpus)


@pytest.mark.parametrize("stage", ["load_corpus", "settle_index"])
def test_failed_setup_cleans_committed_work(corpus, monkeypatch, stage):
    from test.benchmarks.search import _database

    database = db.wrapped_database
    factory, scoped = database.session_factory, database.scoped_session
    real_stage = getattr(_database, stage)

    def fail_after_commit(*args):
        real_stage(*args)
        raise RuntimeError("injected setup failure")

    monkeypatch.setattr(_database, stage, fail_after_commit)
    with pytest.raises(RuntimeError, match="injected setup failure"):
        with _database.indexed_corpus(corpus):
            pytest.fail("failed setup must not yield")
    assert database.session_factory is factory
    assert database.scoped_session is scoped
    assert SubscriptionTable.query.session is scoped()
    assert_clean(corpus)
