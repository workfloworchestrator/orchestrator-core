---
# tutorial | how-to | reference | explanation | mixed
diataxis: mixed
reviewed: false
---

# AI / Hybrid Search
<!-- diataxis: mixed -->

AI / Hybrid Search finds subscriptions, products, processes and workflows by combining several
kinds of matching (by meaning, by spelling, by structure and by exact value) over a single
PostgreSQL index.

It exists because keyword search answers only one kind of question. A user who types
`amsterdam node` wants results even if the description says "Amsterdam router"; a user who types
`nod` wants results despite the typo; and a UI that offers "status is active **and** start date
after 2025-01-01" needs typed, per-field filtering. Classic keyword search does none of these
well. AI / Hybrid Search indexes **every field of every entity as its own row**, so all four
kinds of matching run against the same data.

It is the successor to the [classic search](search.md) implementations and is the search behind
`/api/search`, the GraphQL `search` field, and the orchestrator's agent tools.

## How it compares to classic search
<!-- diataxis: -->

|                | Classic search                                                          | AI / Hybrid Search                                                  |
|----------------|-------------------------------------------------------------------------|---------------------------------------------------------------------|
| Data structure | `subscriptions_search` materialized view, plus `WHERE` clauses on entity tables | `ai_search_index` table, one row per entity field                    |
| Matches on     | whole-word keywords in one text blob per subscription                    | individual field values, by meaning, spelling, exact value or path  |
| Query shape    | a query string, e.g. `tag:L2VPN -status:active`                          | free text plus a typed filter tree                                   |
| Entities       | subscriptions (text search); others by DB-column filtering               | subscriptions, products, processes, workflows                        |
| Freshness      | view refreshed at most once every two minutes                            | index updated automatically on process exit, or on demand via the CLI |
| Status         | text search on subscriptions is **deprecated** since 5.0                 | current                                                              |

Classic search is still in place and still documented in [Search](search.md). New integrations
should use AI / Hybrid Search.

## Key ideas
<!-- diataxis: -->

### One row per field
<!-- diataxis: -->

A traditional search index stores one document per record. This subsystem stores one row per
**field**, in a table called `ai_search_index`. A subscription with 40 fields contributes 40 rows. This includes, besides the fields of the domain model of a subscription, all "depends-on" products fields.

Each row records where the value came from as a dotted path like `subscription.node.name`,
stored in a PostgreSQL [`ltree`](https://www.postgresql.org/docs/current/ltree.html) column.
`ltree` is a column type for hierarchical labels; it lets the database ask "is this path below
`subscription.node`?" using an index, rather than by string matching.

Two things follow from this layout:

- A query can address one field precisely ("status equals active") without the engine knowing
  anything about the product model. The subsystem is schema-agnostic: new product blocks become
  searchable simply by being indexed.
- The number of *rows* grows with your data, but the number of distinct *paths* only grows with
  your schema. A UI that needs "which fields can I filter on?" reads the much smaller
  [`ai_search_paths`](#the-distinct-paths-table) table instead.

### Three ways to match
<!-- diataxis: -->

| Match type          | Answers                                    | Built on                                                        |
|---------------------|--------------------------------------------|-----------------------------------------------------------------|
| **Semantic**        | "which values *mean* something similar?"    | vector embeddings, compared with [pgvector](https://github.com/pgvector/pgvector) |
| **Fuzzy**           | "which values are *spelled* similarly?"     | trigrams, via the `pg_trgm` extension                            |
| **Structured**      | "which entities have a field under this path?" | `ltree` path operators                                        |

**Trigrams** are three-character slices of a word: `node` becomes `nod`, `ode`. Two strings that
share many trigrams are similar, so `nod` still matches `node` and typos still find their target.
This is what makes fuzzy matching tolerant of spelling.

### What embeddings add
<!-- diataxis: explanation -->

An **embedding** is a vector (list) of numbers that represents the meaning of a piece of text. Texts with
similar meanings get numerically close vectors, so "closeness" becomes a distance calculation the
database can index and sort by.

Embeddings are what let a search for `amsterdam router` return a subscription described as
"AMS core node". There is no shared keyword, only shared meaning. They are generated by an
external embedding API (through [LiteLLM](https://docs.litellm.ai/)) and stored once per distinct
text in their own table, see [One vector per distinct text](#one-vector-per-distinct-text).

Embeddings are **optional**. See [Running without embeddings](#running-without-embeddings).

### One vector per distinct text
<!-- diataxis: explanation -->

Many fields carry the same text. Thousands of subscriptions share a status, a product name or a
speed, and each of them would otherwise be embedded and stored again. The vectors therefore live in
the `ai_search_embeddings` table, one row per distinct text of an entity type, and an index row points
at its vector through an **embedding hash**.

The hash is the SHA-256 of the embedding model id, a NUL byte and the lowercased text
`"{path}: {value}"`. The text is lowercased because the embedding call lowercases its input, so texts
that differ only in case share one vector. Including the model id means that switching
`EMBEDDING_MODEL` produces new hashes, and the next index run embeds each distinct text once under the
new model. The entity type is part of the key because each type has its own HNSW index.

Storing a vector once per text is also what keeps the semantic search fast. The HNSW index is
built over the distinct texts, a far smaller set than the fields.

## How it works
<!-- diataxis: mixed -->

### Indexing (write path)
<!-- diataxis: explanation -->

```mermaid
flowchart LR
    A["Domain models<br/>Subscription, Product,<br/>Process, Workflow"] --> B["Traverse<br/>model to field paths"]
    B --> C["Diff<br/>content hash per field"]
    C --> D["Embed<br/>batched, distinct texts only"]
    D --> G[("ai_search_embeddings<br/>one row per distinct text")]
    D --> E[("ai_search_index<br/>one row per entity field")]
    C -.->|unchanged| F["skipped"]
```

A traverser walks a domain model and emits one `(path, value, type)` triple per leaf field.
Nested models extend the path; list elements get a numeric segment (`block.0`, `block.1`). The
field's type comes from the model's *type hint*, not from the value, so a field declared `str`
is still compared as a string when its value happens to look like a number.

Each field is hashed. Only fields whose hash changed are written, and paths that traversal no
longer produces are deleted, so re-indexing an unchanged entity does almost no work. Text values
are embedded in batches sized against the embedding model's context window. Each distinct text is
embedded once per run, however many fields carry it, and texts that already have a stored vector are
not sent to the API at all, unless `--force-index` is given: it embeds every distinct text again and replaces
the stored vectors. Everything that is not embeddable is stored with no embedding hash.

**Retry.** The index row stores its embedding hash only when the vector is stored. When the embedding
call failed or the API is disabled, the row is written without a hash, and a field with no stored hash is treated as changed
on the next run. A plain re-index therefore embeds exactly the texts that are still missing, without
`--force-index`. Rows whose text already has a vector are skipped.

**Cleanup.** The vectors of a chunk are written in the same transaction as the index rows that
reference them. At the end of a full run of one entity type, which is a run that is not limited to one
entity, the indexer first deletes the index rows of entities that don't have a source, so a database
that already holds rows of deleted entities repairs itself. It does this in chunks of `chunk_size` entities
through the same cleanup as the retry, described under **Stale rows**. It then deletes the embeddings of that
type that no index row references anymore, for
example after a field changed or an entity was removed. Runs for a single entity, such as the
re-index on process exit, do not clean up, and neither does `--dry-run`. Embeddings of other entity
types are left alone. Embeddings written by the same run are safe. An orphan that a concurrent run
reuses can be deleted by a full run before the concurrent run commits its index row. Work planned
against a vector the re-check under the lock finds missing is dropped and queued for the bounded
retry — which costs no embedding call, because the text is embedded again from the dropped work. A
hash with no embeddings row is treated as changed by the next run in any case, so this heals itself.

**Stale rows.** Before writing a chunk, its prepared work is re-checked under the index write lock and
everything no longer valid is dropped: upserts a newer write already overwrote, deletes cancelled
because the row moved on, entities that disappeared. Entities the source no longer returns at the
planning reload are dropped the same way, although nothing was prepared for them. Every dropped entity
id is retried once at the end of the run. A cancelled delete is never issued, and the rest of the
chunk still commits, so nothing rolls the stale row back for you; bulk re-indexes never stream missing
entities again either, so the row would stay searchable indefinitely. The retry therefore ends with a
cleanup: late in each partition, after the embedding calls and under the index write lock, one `DELETE`
removes the rows of every queued id the source no longer returns, with a correlated `NOT EXISTS`
re-checking source existence (its filters included) at the delete's own statement snapshot. A live
entity's rows are never removed.

Two limitations are accepted rather than engineered around:

- The `NOT EXISTS` is authoritative only at the delete's snapshot. An entity restored after that
  snapshot has its rows removed and stays unsearchable until its next re-index rebuilds them. Closing
  the window would mean serializing source restores against this cleanup, or making re-indexes that
  find their rows identical take the write lock.
- The vectors that this cleanup leaves unreferenced are not pruned. A full run reclaims whatever is
  still unreferenced in its own final orphan sweep, described above, and a single-entity run
  deliberately does no vector cleanup at all. A reused vector persisting a little longer is a
  reasonable trade for not tracking which vectors the cleanup orphaned.

The cleanup also skips a queued id that is not spelled as its own canonical UUID. The index keys
entities by UUID, so the re-check can only match the canonical spelling; a string-keyed source spelled
differently would look gone and lose the rows of an entity that is still there. Those rows are left
exactly as they were. Core generates canonical ids, so this only ever skips source rows written
outside core, and only the canonical spelling of a UUID is protected when two spellings of it exist.

**Concurrent runs.** Writers of one entity type take that type's advisory write lock before they write,
so same-type index writes are serialized against each other. The batches of a chunk are built, embedding calls
included, before the chunk is written.
New vectors of the whole chunk are then inserted in one statement with `ON CONFLICT DO NOTHING`, sorted by hash, before
the index rows. Sorting gives concurrent vector inserts a consistent order, whatever the embedding batch size. A run
that needs a vector being inserted by another chunk waits until that chunk commits or rolls back. This ordering covers
only vectors. Index-row deletes and upserts from writers that bypass the advisory lock can still deadlock against each
other, causing PostgreSQL to abort one chunk transaction with SQLSTATE `40P01`.

Indexing is triggered from four places:

- **Process exit**: whenever a process reaches a normal exit through the workflow engine — completed, failed,
  aborted, suspended or timed out awaiting a callback (but not when execution fails before reaching
  that exit path, such as after losing database access) — the process record is re-indexed. Completed, aborted, suspended and
  callback-timeout exits also re-index the subscriptions referenced by their final state. A failed
  step replaces that state with an error record, so a failed exit re-indexes only the process.
  This runs after the terminal status has been committed, so the indexed process
  carries its real status. It applies to every workflow that reaches this exit hook, including
  `validate_workflow` and the bare `@workflow` decorator, so no step wiring is needed. Failures are
  logged and swallowed by default, so a failed re-index never breaks a process; set
  `SEARCH_INDEXING_STRICT` to raise instead.
- **REST endpoints**: product and process updates re-index the entity they changed.
- **The scheduler**: a schedule is re-indexed when the scheduler creates or updates it and each time it
  submits it for a run, which moves its next run time. Deleting a schedule, or a run that leaves it without
  further run times, removes it from the index. Only schedules made through the API or `load_schedules`
  are indexed. These updates run in the background, one at a time and in order, so the scheduler never waits
  for them and the index can briefly lag behind. Failures are always logged and never stop the scheduler.
- **The CLI**: see [Building and refreshing the index](#building-and-refreshing-the-index).

### Searching (read path)
<!-- diataxis: -->

```mermaid
flowchart TD
    Q["Search request<br/>free text and/or filters"] --> C["Candidate entities<br/>filters compiled to EXISTS subqueries"]
    Q --> P["Pick a retriever<br/>based on available signals"]
    C --> R["Rank the candidates"]
    P --> R
    R --> O["Ranked entities<br/>keyset paginated"]
```

A request becomes a typed query object. Filters narrow the candidate entities; the free-text part
decides *how* those candidates are ranked. The engine picks the retriever automatically unless the
request names one:

| Available signals                      | Retriever      | Ranking                                             |
|----------------------------------------|----------------|------------------------------------------------------|
| Text **and** an embedding               | **Hybrid**     | trigram and semantic rankings fused (see [RRF](#ranking-formulas)) |
| Text that is a UUID                     | **Fuzzy**      | highest trigram similarity wins                      |
| Filters only                            | **Structured** | no relevance ranking; ordered by a chosen field      |
| Explicit `retriever: semantic`          | **Semantic**   | closest embedding wins; never chosen automatically   |

Any free text, single-word or a whole phrase, is fuzzy-matched on the full text *and* ranked
semantically. In a domain where most searches are identifiers, names and descriptions, the
trigram signal is the strongest one, so it is always included; the semantic source keeps
plain-language queries working when no field contains the words. The only text that is not
embedded is a UUID, which has no meaning to embed and routes to fuzzy matching.

Callers can override the retriever explicitly with `retriever: fuzzy`, `semantic` or `hybrid`.
If an override needs an embedding and none can be produced, the request fails with a clear error
rather than silently returning different results; under automatic routing the same situation
falls back to fuzzy on the full text.

Process searches use a variant of the hybrid retriever that also searches the `state`
JSONB of the process's most recent step. Process steps are deliberately left out of the index to
keep its size manageable, so that column is read and matched at query time instead: candidates
are found with a substring `ILIKE`, then scored with the same trigram similarity used for indexed
fields. These rows never contribute a semantic score. Matches are reported under the path
`process.last_step.state`.

Results are entities, not fields, and are paginated with a keyset (cursor) rather than `OFFSET`,
so pages stay stable while data changes underneath.

## What you can search, and where
<!-- diataxis: -->

Four entity types are indexed: **subscriptions**, **products**, **processes** and **workflows**.
All three interfaces run the same engine.

- **REST** under `/api/search` (authenticated): search, field autocomplete, operator definitions,
  and re-running or exporting saved queries.
- **GraphQL** root fields that mirror the REST endpoints, plus a `search` argument on the list
  resources ([GraphQL](graphql.md#searching-list-resources)).
- **Agent tools** under `/api/agent`, which can also be exposed as read-only [MCP](mcp.md) tools.

### REST

All endpoints are under `/api/search`.

| Endpoint | Purpose |
|---|---|
| `POST /subscriptions`, `/products`, `/processes`, `/workflows` | Search an entity type, one page at a time |
| `POST /{entity}/export` | Export the results of a search in one unpaginated response |
| `GET /paths` | Field path autocomplete |
| `GET /definitions` | Operators valid per UI type |
| `GET /queries/{id}` | Re-run a saved search |
| `GET /queries/{id}/results` | Full results of a saved query of any type (select, count, aggregate) |
| `GET /queries/{id}/export` | Download a saved search as a CSV file |

The search and export endpoints take the same body: `query`, `filters` (a filter tree or
Elasticsearch DSL), `retriever`, `order_by` (only without `query`), `response_columns` and
`limit`. They differ in `limit`:

- **Search** defaults to 10 and is capped at 100. Use the cursor from the response to page further.
- **Export** defaults to, and is capped at, `SEARCH_MAX_EXPORT_LIMIT`, so clients can leave it out.
  The query is not saved and no cursor is returned; `page_info.has_next_page` is `true` when the
  export was cut off.

Saved-query exports hold up to `SEARCH_MAX_EXPORT_LIMIT` records as well. The response is the file itself:
`text/csv` as an attachment, semicolon-separated with every value quoted.

### GraphQL

| Field | REST equivalent |
|---|---|
| `search` | The `POST` search endpoints, with the entity type as an argument |
| `searchPaths` | `GET /paths` |
| `searchDefinitions` | `GET /definitions` |
| `searchQuery` | `GET /queries/{id}` |
| `searchQueryResults` | `GET /queries/{id}/results` |
| `searchQueryExport` | `GET /queries/{id}/export`, as records instead of a file |

### Agent tools
<!-- diataxis: reference -->

The tools are `search`, `aggregate`, `discover_filter_paths`, `get_valid_operators`,
`resolve_entity` and `export_query`. They are ordinary REST endpoints under `/api/agent` and are
always available, like the REST and GraphQL search routers. Only surfacing them over MCP is
opt-in: that needs `MCP_ENABLED=True` and the `mcp` extra installed. See [MCP Server](mcp.md).

`search` and `aggregate` take an optional `entity_ids`: 1 to 100 UUIDs of the given `entity_type`,
for example the rows a user has on screen. On its own, `search` returns those entities, and its
`limit` defaults to their number; with `query_text` or `filters`, it returns only the ones among them
that match. `aggregate` counts or aggregates only over them. Results are not returned in the order of
`entity_ids`. The scope is saved with the query, so paging, re-running and `export_query` stay within
it. An Orchestrator Core from before this field cannot load a saved query that has a scope.

### Saved queries

Queries are stored in `search_queries` and addressed by `query_id`, so a caller can page through,
re-run or export a search without re-sending it. The agent `search` and `aggregate` tools always
store their query and return the id. REST and GraphQL store it when a result has a next page, and
put the id in the page cursor, which is also what keeps paging consistent while data changes.

!!! note "The LLM agent itself is not part of orchestrator-core"

    Core provides the tools an agent calls and stores query and conversation state for it. The
    agent loop lives in a separate package. A typical agent sequence is
    `discover_filter_paths` → `get_valid_operators` → `search`/`aggregate` → `export_query`.

## Running it
<!-- diataxis: mixed -->

### Enabling embeddings
<!-- diataxis: -->

Search works out of the box without any embedding configuration. To enable semantic and hybrid
retrieval, point the orchestrator at an embedding provider:

```shell
EMBEDDING_API_ENABLED=True
EMBEDDING_API_KEY=sk-...                        # your provider's API key
EMBEDDING_MODEL=openai/text-embedding-3-small   # default; any LiteLLM model id
EMBEDDING_DIMENSION=1536                        # must match the model's output size
```

The [5.0 upgrade guide](../guides/upgrading/5.0.md) covers first-time setup end to end, including
the required PostgreSQL extensions. All settings are listed under
[Settings](#settings).

### Running without embeddings
<!-- diataxis: reference -->

`EMBEDDING_API_ENABLED` defaults to `False`. Indexing then stores every row with its embedding hash
but creates no row in `ai_search_embeddings`, and searches use fuzzy and structured retrieval only,
so anything that would have been ranked semantically falls back to fuzzy. Once the API is enabled,
the next index run embeds the texts that have no vector yet. Runtime embedding failures behave the
same way, except when a request names `semantic` or `hybrid` explicitly: those return an error
rather than falling back. See [Searching](#searching-read-path).

### Building and refreshing the index
<!-- diataxis: mixed -->

Workflows keep subscriptions and processes up to date on their own. Use the CLI for the initial
build, and after bulk changes:

```shell
python main.py index subscriptions
python main.py index products
python main.py index processes
python main.py index workflows
```

!!! note "Indexing is not part of `db upgrade` by default"
    `python main.py db upgrade` and `python main.py db downgrade` do **not** update the search index
    unless you pass `--index`. Indexing a large database can take a long time, so it is better to run
    the indexing commands above as a separate post-deployment step.

Each of the per-entity commands above accepts:

| Option                | Effect                                                     |
|-----------------------|------------------------------------------------------------|
| `--<entity>-id UUID`  | index a single entity, e.g. `--subscription-id`             |
| `--force-index`       | re-index every field and re-embed every text                |
| `--dry-run`           | make no database writes and no embedding calls              |
| `--show-progress`     | show a progress bar                                        |

To index every entity type in one go, use `python main.py index all`. It accepts `--force-index` and
`--chunk-size` (entities per index transaction, 1 to 1000, default 200; lower it if a reindex with
embeddings enabled needs too much memory, and note that the ceiling is what keeps the statements a
chunk binds inside PostgreSQL's limits). The entity ID, `--dry-run` and `--show-progress` options
are not available.

`python main.py index rebuild-paths` recomputes the
[distinct-paths table](#the-distinct-paths-table) from scratch. It takes no options.

`python main.py search` runs individual search strategies from a shell (`structured`, `semantic`,
`fuzzy`, `hierarchical`, `hybrid`, plus `generate-schema` and `nested-demo`), and
`python main.py speedtest quick` measures query performance (use `--retriever fuzzy|semantic|hybrid` to
force a retriever, default is automatic routing). These are exploration aids; the
`semantic`, `fuzzy` and `hybrid` commands force the retriever of the same name.

### Running a local embedding server
<!-- diataxis: -->

For a self-hosted endpoint, only OpenAI-compatible APIs are supported. To run
[all-MiniLM-L6-v2](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2) locally with
[Hugging Face TEI](https://github.com/huggingface/text-embeddings-inference):

```shell
docker run --rm -p 8080:80 ghcr.io/huggingface/text-embeddings-inference:cpu-1.8 \
    --model-id sentence-transformers/all-MiniLM-L6-v2
```

Point the orchestrator at it and declare the model's vector size:

```shell
EMBEDDING_API_BASE=http://localhost:8080/v1
EMBEDDING_DIMENSION=384
EMBEDDING_MAX_BATCH_SIZE=32
```

`EMBEDDING_MAX_BATCH_SIZE` and `EMBEDDING_FALLBACK_MAX_TOKENS` exist for models like this one,
whose limits LiteLLM cannot look up. They are not needed with hosted OpenAI models.

Changing `EMBEDDING_DIMENSION` also requires a resize (see below).

### Changing the embedding dimension
<!-- diataxis: how-to -->

`EMBEDDING_DIMENSION` is baked into the vector column type, so it cannot be changed by
configuration alone:

```shell
python main.py embedding resize
```

!!! warning

    `embedding resize` **deletes every row** from `ai_search_index`, `ai_search_embeddings` and
    `search_queries` before altering the vector columns and rebuilding the HNSW indexes. Re-index
    afterwards.

### Reclaiming disk space after the deduplication migration
<!-- diataxis: how-to -->

The migration that moved the vectors into `ai_search_embeddings` does not shrink `ai_search_index`
on disk. Dropping a column only marks it as dropped, so the old vectors stay in the table's TOAST
storage for every row that is not rewritten later, and the backfill leaves a dead version of each
embedded row behind. To reclaim the space, run this after the migration:

```shell
psql "$DATABASE_URI" -c "VACUUM FULL ai_search_index"
```

`pg_repack` does the same with a shorter lock. `VACUUM FULL` locks the table for its whole
duration, so run it in a maintenance window. The migration itself also holds an exclusive lock on
`ai_search_index`, which blocks indexing and searches until it commits.

## Implementation reference
<!-- diataxis: mixed -->

Everything below describes how the current implementation works. It is useful for debugging,
performance work and maintenance, but it is not a stable interface.

### Data model
<!-- diataxis: reference -->

`ai_search_index` is an entity-attribute-value (EAV) table: each scalar field of each entity is
one row.

| Column          | Type                          | Purpose                                                       |
|-----------------|-------------------------------|---------------------------------------------------------------|
| `entity_type`   | `TEXT NOT NULL`               | `SUBSCRIPTION` / `PRODUCT` / `PROCESS` / `WORKFLOW`            |
| `entity_id`     | `UUID NOT NULL`               | the entity this field belongs to                              |
| `entity_title`  | `TEXT`                        | human-readable label for the entity                           |
| `path`          | `LTREE NOT NULL`              | field path, e.g. `subscription.node.name`                     |
| `value`         | `TEXT NOT NULL`               | the field value, stringified                                  |
| `value_type`    | `field_type NOT NULL`         | how to interpret and compare `value`                          |
| `embedding_hash` | `VARCHAR(64)`                | key of the vector in `ai_search_embeddings`, `NULL` when not embeddable |
| `content_hash`  | `VARCHAR(64) NOT NULL`        | SHA-256 of the field, for change detection                    |

The primary key is `(entity_id, path)`. `value_type` is a PostgreSQL enum generated from
`FieldType`: `string`, `integer`, `float`, `boolean`, `datetime`, `uuid`, `block`,
`resource_type`.

The content hash covers `path`, `value`, `value_type` **and** `entity_title`, so renaming an
entity re-indexes all of its rows.

`embedding_hash` is not a foreign key. It is stored even when embedding the text failed, which is how
the indexer finds the rows to retry.

`ai_search_embeddings` holds the vectors, one row per distinct text of an entity type:

| Column           | Type                          | Purpose                                                       |
|------------------|-------------------------------|---------------------------------------------------------------|
| `entity_type`    | `TEXT NOT NULL`               | `SUBSCRIPTION` / `PRODUCT` / `PROCESS` / `WORKFLOW`            |
| `embedding_hash` | `VARCHAR(64) NOT NULL`        | SHA-256 hex digest of the model id, a NUL byte and the lowercased text, see [One vector per distinct text](#one-vector-per-distinct-text) |
| `embedding`      | `VECTOR(EMBEDDING_DIMENSION) NOT NULL` | the vector of the text                                |

The primary key is `(entity_type, embedding_hash)`.

Only non-empty text values that do not *look* like a UUID, number, boolean or date are embedded.
The embedded text is `"{path}: {value}"`, which gives the model the field name as context.

Supporting tables:

- **`search_queries`**: stored queries, with their parameters as JSONB and their embedding.
  `run_id` is `NULL` for ordinary API and agent-tool searches, and set when the query belongs to
  an agent run. This is what `query_id` re-run, paging and export read from.
- **`agent_runs`** and **`graph_snapshots`**: conversation and graph state for an external
  resumable agent. Core writes and reads them but contains no agent itself.

### Indexes
<!-- diataxis: mixed -->

Each index serves one match type:

| Index                            | Definition                                                        | Serves                                     |
|----------------------------------|-------------------------------------------------------------------|--------------------------------------------|
| `ix_ai_search_embeddings_hnsw_<entity type>` | on `ai_search_embeddings`: `HNSW (embedding vector_l2_ops) WITH (m=16, ef_construction=64)`, partial on one `entity_type` | nearest-neighbour search by L2 distance (`<->`) |
| `ix_ai_search_index_entity_type_embedding_hash` | `btree (entity_type, embedding_hash)` | joining index rows to their vectors, and the orphan cleanup |
| `ix_flat_value_trgm`             | `GIN (value gin_trgm_ops)`                                        | trigram similarity (`<%`, `word_similarity`) |
| `ix_flat_path_gist`              | `GIST (path gist_ltree_ops)`                                      | `ltree` matching (`~`, `@>`, `<@`)          |
| `ix_flat_path_btree`             | `btree (path)`                                                    | exact path equality, used by the EAV pivot  |
| `ix_ai_search_index_entity_id`   | `btree (entity_id)`                                               | candidate lookups by entity                 |
| `idx_ai_search_index_content_hash` | `btree (content_hash)`                                          | change detection during indexing            |

The HNSW indexes use `vector_l2_ops`, so semantic ranking uses **L2 distance (`<->`)**, not cosine
distance.

There is one partial HNSW index per entity type rather than a single shared one. A search covers a
single entity type, and on a shared index that restriction is a post-filter: the scan walks the
nearest vectors of *all* types and can exhaust its candidate frontier before reaching a single row
of the type being searched. A partial index makes the scan walk only that type's vectors. For the
planner to match the partial index the retriever renders the entity type as a **literal**, not a
bind parameter.

Reading a bounded window from the index also needs `hnsw.iterative_scan = relaxed_order`, which the
engine applies with `SET LOCAL` for the duration of each search transaction. Without it the scan
stops at roughly `ef_search` rows regardless of the requested limit. The setting arrived in
**pgvector 0.8**; on older versions Postgres rejects it, and because each setting is applied inside
its own savepoint the search still runs, just over a smaller candidate window.

The migration that creates these also creates the `uuid-ossp`, `ltree`, `unaccent`, `pg_trgm` and
`vector` extensions, unless `vector` already exists and `LLM_FORCE_EXTENSION_MIGRATION` is off.

### Ranking formulas
<!-- diataxis: mixed -->

**Fuzzy**: matches rows where `'<term>' <% value`, restricted to the string-like field types;
an entity's score is the highest `word_similarity(term, value)` among its matched fields.
Candidate membership is checked per trigram hit with a correlated probe on `entity_id` rather than by
joining the candidate set, so `ix_flat_value_trgm` drives the plan even under a broad structured filter.

**Semantic**: considers rows whose text has a stored vector. An entity's score is
`1 / (1 + min(embedding <-> query_vector))`, so a smaller distance gives a higher score, bounded
to `[0, 1]`.

It runs one of two plans. Interactive searches take the `SEARCH_SEMANTIC_CANDIDATE_TEXT_LIMIT` distinct texts
nearest the query embedding straight from the entity type's partial HNSW index on
`ai_search_embeddings`, join them to the index rows that carry them, apply the structured filters,
and rank the `SEARCH_SEMANTIC_CANDIDATE_LIMIT` nearest of those rows. A text that many entities share
takes one place in the text window, and every matching field with that text is a candidate for the
row window, but the row cap keeps a common text from making the ranking grow with the number of
entities that carry it. Ranking within the window is exact, only which texts and rows enter the
window is approximate, and the window bounds how deep pagination can reach. Exports keep the
exhaustive plan, which scores every embedded field of every candidate and
needs a sequential scan: an export is a single query, without a cursor, for up to `SEARCH_MAX_EXPORT_LIMIT`
(default 1000) entities, and bounded windows of texts and rows cannot guarantee that many distinct entities.

**Structured**: no relevance ranking (`score = 1.0`); results are ordered by an optional
`order_by` field materialized from the index rows.

**Hybrid** uses **Reciprocal Rank Fusion (RRF)**: rather than trying to make a distance and a
similarity score comparable, it ranks results separately by each signal and combines the *ranks*.

It runs the fuzzy and the semantic retriever on the same candidates, each producing one row per
entity with its score and the field to highlight, and fuses the two rankings:

- the **fuzzy retriever** ranks every entity with a trigram match on the full query text by its best
  `word_similarity`;
- the **semantic retriever** ranks the `SEARCH_SEMANTIC_CANDIDATE_LIMIT` nearest fields that carry one of
  the `SEARCH_SEMANTIC_CANDIDATE_TEXT_LIMIT` distinct texts closest to the query embedding (read from that
  entity type's HNSW index), or every embedded entity when the query is an export or asks for more entities
  than the windows hold, exactly as it does on its own.

Each side is dense-ranked on its own (equal scores share a rank). Equal fuzzy scores are ordered by
the depth of the matching path, so an entity whose own description matches ranks above entities that
carry the same text in a nested block. The two rankings are joined with a full outer join, so an
entity found by only one retriever still gets a score and the missing side contributes `0`.
Plain-language queries that no field trigram-matches therefore come out in the semantic order, while
identifiers and names that trigram-match are lifted. Note that `word_similarity` compares the whole
query text with a field, so an identifier surrounded by words that the field does not contain can
fall below the gate and rank on its embedding only. The reported matching field is the fuzzy
retriever's when there is one, otherwise the semantic retriever's.

```text
perfect = 1 if best_fuzzy_score >= 0.9 else 0
w_sem   = (k+1)/((k+R)(k+R+1)) if perfect else 1  # R = 1000: semantics only break ties between perfect matches
rrf     = w_sem/(k + sem_rank) + 1/(k + fuzzy_rank)   # k = 60; a NULL rank contributes 0
rrf_max = n_sources / (k + 1)                     # n_sources = 2
beta    = rrf_max * 1.05
score   = (rrf + beta * perfect) / (beta + rrf_max)   # normalized to [0, 1]
```

Because `beta` exceeds the largest possible `rrf`, any near-exact text match (best fuzzy
similarity ≥ 0.9) always outranks every non-perfect result, including entities that only semantic
ranking would have put on top. Among perfect matches the text decides: the semantic term is scaled
down so far that it cannot overturn a fuzzy-rank difference for the first `R = 1000` rank levels
(identical similarities share a rank, so real queries stay far below that), and only orders entities
with the same fuzzy score and matching depth. Ties break on `entity_id`.

Because the semantic retriever always contributes its window, a lookup query is followed by its
semantic neighbours: `has_next_page` stays true after the last text match, and an export includes
the neighbours up to its limit. Without an embedding (a UUID, or an embedder that produced none) the
process hybrid runs its fuzzy side alone and normalises with one source, so a perfect match then
scores `1.0` instead of about `0.76`.

### Filters
<!-- diataxis: reference -->

Structured filtering is a typed tree:

- A **`PathFilter`** is one predicate over one path, written as
  `{path, condition, value_kind}`. It adds a type guard so a numeric filter can never match a
  string row. A dotless path such as `status` matches any path *ending* in that component; a
  dotted path must match exactly, except that a `*` segment matches any list index:
  `subscription.port.*.node.name` matches `subscription.port.0.node.name` and
  `subscription.port.1.node.name`, but not `subscription.port.port.node.name`.
- A **`FilterTree`** nests `PathFilter`s under `AND` / `OR`, up to five levels deep. Each leaf
  compiles to a correlated `EXISTS (SELECT 1 FROM ai_search_index WHERE entity_id = ... AND ...)`;
  `not_has_component` compiles to `NOT EXISTS`.

Condition types are a union tried in order: date (timestamp casts, half-open `between`), numeric
(bigint/double casts), string (`ilike`, wildcard required), contains (POSIX `~*`), `ltree`
(`matches_lquery`, `is_ancestor`, `is_descendant`, `has_component`, `ends_with`), and equality
(`eq`/`neq`, case-insensitive, boolean-aware) last as the most general.

Requests may also send an Elasticsearch-style DSL, which is converted to a `FilterTree`.

`GET /api/search/definitions` returns the valid operators and value schemas for each UI type,
the `value_kind` a filter declares. Read it from there rather than from this page: it is generated
from the same definitions the query builder uses.

### Query types and persistence
<!-- diataxis: -->

A search is one of four typed query objects:

| Query            | Purpose                                   | Limit    |
|------------------|-------------------------------------------|----------|
| `SelectQuery`    | return matching entities                  | ≤ 100    |
| `ExportQuery`    | bulk export matching entities             | ≤ `SEARCH_MAX_EXPORT_LIMIT` (1000) |
| `CountQuery`     | count, optionally grouped                 | n/a      |
| `AggregateQuery` | `COUNT`/`SUM`/`AVG`/`MIN`/`MAX` over matches | n/a   |

Counts and aggregations need field values as columns, so the engine pivots the EAV rows with
`MAX(CASE WHEN path = :p THEN value END)` grouped by `entity_id`. The same pivot powers inline
`response_columns` on search results, temporal grouping (`date_trunc`) and cumulative window sums.

Before any SQL runs, queries are validated against the live index: lquery syntax, whether the
referenced paths exist, whether the filter matches the field's type, and grouping and aggregation
constraints.

### The distinct-paths table
<!-- diataxis: mixed -->

A filter UI needs to know which fields are queryable for an entity type, so it can offer
autocomplete and render the right control per field. That is what `GET /api/search/paths`
(GraphQL `searchPaths`, agent tool `discover_filter_paths`) answers.

Deriving that list by grouping `ai_search_index` on every request is slow, because the work scales
with the number of entities rather than with the schema. The distinct paths are therefore
materialized in a small companion table, `ai_search_paths`:

| Column        | Description                                                                     |
|---------------|---------------------------------------------------------------------------------|
| `entity_type` | `SUBSCRIPTION` / `PRODUCT` / `PROCESS` / `WORKFLOW`                              |
| `path`        | the `ltree` field path, e.g. `subscription.node.name`                            |
| `value_type`  | the field's type, used to pick the UI control                                    |
| `refcount`    | how many `ai_search_index` rows currently carry this `(entity_type, path, value_type)` |

The primary key is `(entity_type, path, value_type)`, so there is exactly one row per distinct
path, typically a few thousand against millions of index rows. The endpoint filters this table
by `entity_type`, matches an optional `ltree` prefix and, given a search term `q`, keeps the paths
that contain it (case-insensitive) and ranks them by `word_similarity`, so it stays fast no matter
how many subscriptions exist.

The response groups the paths by leaf (the field name). Each leaf is returned with all of its paths,
so a field that occurs in many blocks cannot crowd out the other matching fields. Paths that differ
only in a list index are returned once, with `*` in place of the index
(`subscription.port.*.node.name`); a filter on that path matches every list element.

The query reads at most 1000 path rows (`MAX_PATH_ROWS`). A search that matches more is cut, and the
response does not say so.

Unlike `subscriptions_search`, this table is never bulk-refreshed. A row trigger on
`ai_search_index`, `ai_search_paths_maintain_trg`, keeps it exact: inserts increment a tuple's
`refcount`, deletes decrement it and drop the row at zero, and updates move one count from the old
tuple to the new one only when the tuple actually changes. Re-indexing a changed *value* is a
no-op for this table.

```sql
SELECT tgname, tgenabled FROM pg_trigger WHERE tgname = 'ai_search_paths_maintain_trg';
```

Run `python main.py index rebuild-paths` to recompute the table if it drifts, for example after a
manual `TRUNCATE ai_search_index`, which (unlike `DELETE`) does not fire the trigger.

!!! note

    `ai_search_paths` was added by migration `ca79fd834ba0`. Installations below that revision do
    not have it, and `GET /api/search/paths` fails until they migrate.

### Empty-result broadening for the agent tool
<!-- diataxis: -->

The agent `search` tool runs a broadening waterfall rather than returning nothing. It first runs
the query as asked; if that returns no rows and free text is present, it retries with
progressively looser filters:

1. drop loose `like` filters, keep high-signal `eq`, range and component filters;
2. drop all filters.

Broadening is on by default; a request turns it off with `allow_fallback: false` to get an exact
answer. The first rung is skipped when it would be pointless (nothing loose to drop, or nothing
high-signal to keep), and an unfiltered search is never retried. The retriever never changes: the hybrid
retriever fuses the fuzzy and the semantic ranking, so with an embedding an empty result can only
mean the filters matched nothing, and a forced retriever stays forced. The query text is embedded
once and reused by every rung. The response reports which retriever produced the results and
whether broadening was used.

### Settings
<!-- diataxis: mixed -->

All embedding settings live in `LLMSettings` (`orchestrator/core/settings.py`).

| Setting                                 | Default                          | Purpose                                                    |
|-----------------------------------------|----------------------------------|------------------------------------------------------------|
| `EMBEDDING_API_ENABLED`                 | `False`                          | master switch; when off, search is fuzzy and structured only |
| `EMBEDDING_MODEL`                       | `openai/text-embedding-3-small`  | LiteLLM model id, in `provider/model` form                  |
| `EMBEDDING_DIMENSION`                   | `1536`                           | vector size (100 to 2000); baked into the column type          |
| `EMBEDDING_API_KEY` / `EMBEDDING_API_BASE` | `""` / `None`                 | credentials and endpoint                                    |
| `EMBEDDING_ENCODING_FORMAT`             | `float`                          | LiteLLM encoding format                                     |
| `EMBEDDING_SAFE_MARGIN_PERCENT`         | `0.1`                            | token-budget headroom per embedding batch                   |
| `EMBEDDING_FALLBACK_MAX_TOKENS`         | `512`                            | context window to assume when the model's is unknown        |
| `EMBEDDING_MAX_BATCH_SIZE`              | `None`                           | maximum items per embedding batch (`None` = unlimited)      |
| `LLM_MAX_RETRIES` / `LLM_TIMEOUT`       | `3` / `30`                       | LiteLLM retry and timeout, used during indexing             |
| `LLM_FORCE_EXTENSION_MIGRATION`         | `False`                          | force `CREATE EXTENSION` in the search migration            |
| `SEARCH_SEMANTIC_CANDIDATE_TEXT_LIMIT`  | `100`                            | distinct texts the semantic retriever, and the hybrid retriever's semantic source, read from the HNSW index per search (see below) |
| `SEARCH_SEMANTIC_CANDIDATE_LIMIT`       | `2000`                           | index rows that carry the `SEARCH_SEMANTIC_CANDIDATE_TEXT_LIMIT` texts may rank per search, nearest first (see below), which also bounds how deep pagination reaches |
| `SEARCH_MAX_EXPORT_LIMIT`               | `1000`                           | maximum and default `limit` of an export (`POST /{entity}/export`, saved-query export); normal search stays capped at 100 |

`SEARCH_SEMANTIC_CANDIDATE_TEXT_LIMIT` counts distinct texts, not index rows. The default limits scan
breadth because an entity type has far fewer distinct texts than fields. Above about 2% of a type's
distinct texts Postgres stops using the HNSW index and sorts every vector instead, so a higher value
reaches further down the result list but makes the scan slower.

`SEARCH_SEMANTIC_CANDIDATE_LIMIT` caps the joined rows, nearest first with ties broken by `entity_id`
and `path`, so a shared text cannot make ranking grow with its entity count. Raise it only to page deeper
through such a text. Exports use neither cap.

Live queries do not use `LLM_MAX_RETRIES`/`LLM_TIMEOUT`: they embed with a 5-second timeout and no
retries, because a slow search is worse than one without semantic ranking.

The only related `AppSettings` flag is `MCP_ENABLED` (default `False`), which mounts `/mcp`.

### Where the code lives
<!-- diataxis: -->

| Area                                             | Location                                                              |
|--------------------------------------------------|-----------------------------------------------------------------------|
| Traversal, change detection, embedding, upsert     | `orchestrator/core/search/indexing/`                                  |
| Query objects, validation, SQL building, persistence | `orchestrator/core/search/query/`                                   |
| Retrievers and pagination                          | `orchestrator/core/search/retrieval/`                                 |
| Filter tree and operator definitions               | `orchestrator/core/search/filters/`                                   |
| Field types and the embedding client               | `orchestrator/core/search/core/`                                      |
| Agent broadening waterfall                         | `orchestrator/core/search/fallback.py`                                |
| REST endpoints                                     | `orchestrator/core/api/api_v1/endpoints/search.py` and `mcp_tools.py` |
| GraphQL resolvers                                  | `orchestrator/core/graphql/resolvers/search.py`                       |
| CLI commands                                       | `orchestrator/core/cli/search/`                                       |
| Tables                                             | `orchestrator/core/db/models.py`                                      |
| Migrations                                         | `orchestrator/core/migrations/versions/schema/` (`262744958e0c`, `ca79fd834ba0`) |

For the reasoning behind this design, see
[PostgreSQL hybrid search](https://timfrohlich.com/blog/postgresql-hybrid-search).
