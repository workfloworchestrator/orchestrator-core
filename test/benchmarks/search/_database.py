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

"""Committed, module-lived benchmark data without borrowing the per-test transaction."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast
from uuid import uuid4

from sqlalchemy import delete, insert, text
from sqlalchemy.orm import scoped_session, sessionmaker

from orchestrator.core.db import ProductTable, SubscriptionTable
from orchestrator.core.db.database import SESSION_ARGUMENTS, BaseModel, SearchQuery
from orchestrator.core.testing.fixtures import _wrapped_database
from test.benchmarks.search.corpus import Corpus
from test.benchmarks.search.runner import load_corpus, settle_index


@contextmanager
def indexed_corpus(corpus: Corpus) -> Iterator[int]:
    """Prepare once, let the indexer commit, and clean up even when setup fails."""
    database = _wrapped_database()
    product_id = uuid4()
    try:
        with database.engine.begin() as connection:
            connection.execute(text("ALTER TABLE ai_search_index SET (autovacuum_enabled = false)"))
            # TRUNCATE fires no row triggers, so derived paths must be emptied explicitly.
            connection.execute(text("TRUNCATE ai_search_index, ai_search_paths"))
            connection.execute(
                insert(ProductTable).values(
                    product_id=product_id,
                    name=f"search-benchmark-{product_id}",
                    description="Benchmark source roots",
                    product_type="Benchmark",
                    tag="BENCH",
                    status="active",
                )
            )
            if corpus.entities:
                connection.execute(
                    insert(SubscriptionTable),
                    [
                        {
                            "subscription_id": entity.entity_id,
                            "product_id": product_id,
                            "description": entity.key,
                            "customer_id": "benchmark",
                            "status": "active",
                            "insync": True,
                        }
                        for entity in corpus.entities
                    ],
                )
        # Preparation must commit first: its TRUNCATE lock would block the indexer's connection.
        factory, scoped = database.session_factory, database.scoped_session
        database.session_factory = sessionmaker(bind=database.engine, **SESSION_ARGUMENTS)  # type: ignore[call-overload]
        loading_sessions = scoped_session(database.session_factory, database._scopefunc)
        database.scoped_session = loading_sessions
        try:
            BaseModel.set_query(cast(SearchQuery, loading_sessions.query_property()))
            written = load_corpus(corpus)
        finally:
            try:
                loading_sessions.remove()
            finally:
                database.session_factory, database.scoped_session = factory, scoped
                BaseModel.set_query(cast(SearchQuery, scoped.query_property()))
        with database.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            settle_index(connection)
        yield written
    finally:
        with database.engine.begin() as connection:
            connection.execute(text("TRUNCATE ai_search_index, ai_search_paths"))
            connection.execute(delete(SubscriptionTable).where(SubscriptionTable.product_id == product_id))
            connection.execute(delete(ProductTable).where(ProductTable.product_id == product_id))
            connection.execute(text("ALTER TABLE ai_search_index RESET (autovacuum_enabled)"))
