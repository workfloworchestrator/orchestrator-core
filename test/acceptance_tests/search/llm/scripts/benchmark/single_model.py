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

"""Run benchmark for a single embedding model in isolated environment.

This module is designed to run in a fresh Python process (subprocess)
to avoid SQLAlchemy Vector dimension caching issues. It benchmarks ONE model and outputs
results as JSON.
"""

import asyncio
import json
import os
from time import perf_counter

from rich.console import Console


async def reindex_with_model(model_config, target_dimension: int, console) -> None:
    """Re-index all entities using the specified model's embeddings.

    Note: This function is called from within an isolated subprocess where
    EMBEDDING_DIMENSION is already set correctly before any imports, so we can
    safely use the ORM without dimension caching issues.

    Args:
        model_config: Model configuration
        target_dimension: Target embedding dimension (already capped at 2000)
        console: Rich console for output
    """
    from sqlalchemy import select, text

    from orchestrator.core.cli.search.resize_embedding import alter_embedding_column_dimension
    from orchestrator.core.db import SubscriptionTable, db
    from orchestrator.core.search.core.embedding import EmbeddingIndexer
    from test.acceptance_tests.search.llm.fixtures import TEST_SUBSCRIPTIONS
    from test.acceptance_tests.search.llm.helpers import index_subscription

    console.print(f"Re-indexing with {model_config.name}...")

    # Truncate existing data and resize columns
    console.print(f"Resizing embedding column to {target_dimension} dimensions...")
    async with db.async_session() as session:
        await session.execute(text("TRUNCATE TABLE ai_search_index CASCADE"))
        await session.execute(text("TRUNCATE TABLE ai_search_embeddings CASCADE"))
        await session.execute(text("TRUNCATE TABLE search_queries CASCADE"))
        await session.commit()

    alter_embedding_column_dimension(target_dimension)
    console.print(f"Resized to {target_dimension} dimensions")

    # Generate embeddings for all test subscriptions
    descriptions = [str(sub["description"]) for sub in TEST_SUBSCRIPTIONS]
    embeddings = EmbeddingIndexer.get_embeddings_from_api_batch(descriptions, dry_run=False)

    embedding_map = {}
    for sub_data, embedding in zip(TEST_SUBSCRIPTIONS, embeddings):
        embedding_map[str(sub_data["subscription_id"])] = embedding

    async with db.async_session() as session:
        subscriptions = (await session.execute(select(SubscriptionTable))).scalars().all()
        for subscription in subscriptions:
            sub_id = str(subscription.subscription_id)
            if sub_id in embedding_map:
                await index_subscription(subscription, embedding_map[sub_id], session)

        await session.commit()

    console.print(f"Re-indexed {len(embedding_map)} entities with {model_config.name}")


async def benchmark_single_model(
    model_name: str,
    model_id: str,
    dimension: int,
    output_file: str,
    database_uri: str,
) -> None:
    """Benchmark a single embedding model in isolated process.

    Args:
        model_name: Display name for the model (e.g., "OpenAI Large")
        model_id: LiteLLM model identifier (e.g., "openai/text-embedding-3-large")
        dimension: Native embedding dimension
        output_file: Path to write JSON results
        database_uri: Database connection string
    """
    target_dimension = min(dimension, 2000)

    # CRITICAL: Set dimension BEFORE any orchestrator imports
    # This ensures Vector columns in SQLAlchemy models are created with correct dimensions
    os.environ["EMBEDDING_DIMENSION"] = str(target_dimension)

    # Now safe to import orchestrator modules - they'll use correct dimension
    from orchestrator.core.db import db
    from orchestrator.core.db.database import Database
    from orchestrator.core.search.core.embedding import EmbeddingIndexer
    from orchestrator.core.search.core.types import EntityType
    from orchestrator.core.search.query import engine
    from orchestrator.core.search.query.queries import SelectQuery
    from orchestrator.core.settings import app_settings, llm_settings
    from test.acceptance_tests.search.llm.helpers import ModelConfig, load_benchmark_queries
    from test.acceptance_tests.search.llm.scripts.benchmark.benchmark import BenchmarkResult
    from test.acceptance_tests.search.llm.scripts.benchmark.metrics import (
        calculate_spearman_correlation,
        calculate_top_k_overlap,
    )

    db.update(Database(database_uri, app_settings))  # type: ignore[attr-defined]

    llm_settings.EMBEDDING_MODEL = model_id
    llm_settings.EMBEDDING_DIMENSION = target_dimension

    console = Console()
    console.print(f"Benchmarking {model_name} with dimension {target_dimension}")

    model = ModelConfig(name=model_name, model=model_id, dimension=dimension)

    # Re-index with this model
    await reindex_with_model(model, target_dimension, console)

    queries = load_benchmark_queries()

    results = []

    for query in queries:
        # Generate query embedding
        query_embedding = EmbeddingIndexer.get_embeddings_from_api_batch([query.query_text], dry_run=False)[0]

        # Execute search
        async with db.async_session() as session:
            start_time = perf_counter()
            response = await engine.execute_search(
                query=SelectQuery(entity_type=EntityType.SUBSCRIPTION, query_text=query.query_text, limit=10),
                db_session=session,
                cursor=None,
                query_embedding=query_embedding,
            )
            end_time = perf_counter()

        # Extract results and calculate metrics
        result_ids = [str(r.entity_id) for r in response.results]
        rank_correlation = (
            calculate_spearman_correlation(result_ids, query.expected_ranking) if query.expected_ranking else None
        )
        top_k_overlap = (
            calculate_top_k_overlap(result_ids, query.expected_ranking, [5]) if query.expected_ranking else None
        )

        results.append(
            BenchmarkResult(
                query_text=query.query_text,
                model_name=model_name,
                latency_ms=(end_time - start_time) * 1000,
                result_count=len(result_ids),
                top_results=result_ids,
                scores=[float(r.score) for r in response.results],
                search_type=response.metadata.search_type,
                rank_correlation=rank_correlation,
                top_k_overlap=top_k_overlap,
                expected_ranking=query.expected_ranking,
            )
        )

        console.print(f"  Completed query: {query.query_text[:40]}...")

    # Output results as JSON to file
    results_data = [r.to_dict() for r in results]
    with open(output_file, "w") as f:
        json.dump(results_data, f, indent=2)

    console.print(f"Completed benchmark for {model_name} - wrote {len(results)} results")


if __name__ == "__main__":
    """Entry point when run as subprocess.

    Reads arguments from environment variables:
    - MODEL_NAME: Display name
    - MODEL_ID: LiteLLM identifier
    - DIMENSION: Native dimension
    - OUTPUT_FILE: JSON output path
    - DATABASE_URI: Database connection
    """
    model_name = os.environ["MODEL_NAME"]
    model_id = os.environ["MODEL_ID"]
    dimension = int(os.environ["DIMENSION"])
    output_file = os.environ["OUTPUT_FILE"]
    database_uri = os.environ["DATABASE_URI"]

    asyncio.run(
        benchmark_single_model(
            model_name=model_name,
            model_id=model_id,
            dimension=dimension,
            output_file=output_file,
            database_uri=database_uri,
        )
    )
