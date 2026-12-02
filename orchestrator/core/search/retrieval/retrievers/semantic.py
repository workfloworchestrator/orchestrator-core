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

from collections.abc import Sequence

from sqlalchemy import Select, and_, cast, func, literal, or_, select
from sqlalchemy.sql.expression import ColumnElement

from orchestrator.core.db.models import AiSearchEmbedding, AiSearchIndex
from orchestrator.core.search.core.types import EntityType, SearchMetadata
from orchestrator.core.search.retrieval.pagination import PageCursor
from orchestrator.core.search.retrieval.retrievers.base import Retriever
from orchestrator.core.search.retrieval.session import HNSW_ITERATIVE_SCAN, SessionSetting
from orchestrator.core.settings import llm_settings


class SemanticRetriever(Retriever):
    """Ranks results based on the minimum semantic vector distance."""

    def __init__(
        self,
        vector_query: list[float],
        cursor: PageCursor | None,
        entity_type: EntityType | None = None,
        candidates_limit: int | None = None,
    ) -> None:
        self.vector_query = vector_query
        self.cursor = cursor
        self.entity_type = entity_type
        self.candidates_limit = candidates_limit

    @property
    def is_bounded(self) -> bool:
        """Whether this instance ranks a capped candidate window instead of the whole corpus."""
        return self.candidates_limit is not None and self.entity_type is not None

    @property
    def session_settings(self) -> Sequence[SessionSetting]:
        """Session settings needed by the bounded HNSW plan."""
        return (HNSW_ITERATIVE_SCAN,) if self.is_bounded else ()

    def apply(self, candidate_query: Select) -> Select:
        use_bounded_plan = self.is_bounded and self._can_inline_candidate_filters(candidate_query)

        if use_bounded_plan:
            source = self._candidate_window(candidate_query).cte("semantic_candidates")
            entity_id = source.c.entity_id
            entity_title = source.c.entity_title
            value = source.c.value
            path = source.c.path
            dist = source.c.semantic_distance
            from_clause = source
        else:
            cand = candidate_query.subquery()
            entity_id = AiSearchIndex.entity_id
            entity_title = AiSearchIndex.entity_title
            value = AiSearchIndex.value
            path = AiSearchIndex.path
            dist = AiSearchEmbedding.embedding.l2_distance(self.vector_query)
            from_clause = AiSearchIndex.__table__.join(cand, cand.c.entity_id == AiSearchIndex.entity_id).join(
                AiSearchEmbedding,
                and_(
                    AiSearchEmbedding.entity_type == AiSearchIndex.entity_type,
                    AiSearchEmbedding.embedding_hash == AiSearchIndex.embedding_hash,
                ),
            )

        raw_min = func.min(dist).over(partition_by=entity_id)

        # Normalize score to preserve ordering in accordance with other retrievers:
        # smaller distance = higher score
        similarity = literal(1.0, type_=self.SCORE_NUMERIC_TYPE) / (
            literal(1.0, type_=self.SCORE_NUMERIC_TYPE) + cast(raw_min, self.SCORE_NUMERIC_TYPE)
        )

        score = cast(
            func.round(cast(similarity, self.SCORE_NUMERIC_TYPE), self.SCORE_PRECISION), self.SCORE_NUMERIC_TYPE
        ).label(self.SCORE_LABEL)

        combined_query = (
            select(
                entity_id,
                entity_title,
                score,
                func.first_value(value)
                .over(partition_by=entity_id, order_by=[dist.asc(), path.asc()])
                .label(self.HIGHLIGHT_TEXT_LABEL),
                func.first_value(path)
                .over(partition_by=entity_id, order_by=[dist.asc(), path.asc()])
                .label(self.HIGHLIGHT_PATH_LABEL),
            )
            .select_from(from_clause)
            .distinct(entity_id, entity_title)
        )
        final_query = combined_query.subquery("ranked_semantic")

        stmt = select(
            final_query.c.entity_id,
            final_query.c.entity_title,
            final_query.c.score,
            final_query.c.highlight_text,
            final_query.c.highlight_path,
        ).select_from(final_query)

        stmt = self._apply_semantic_pagination(stmt, final_query.c.score, final_query.c.entity_id)

        return stmt.order_by(final_query.c.score.desc().nulls_last(), final_query.c.entity_id.asc())

    def _candidate_window(self, candidate_query: Select) -> Select:
        """The `candidates_limit` index rows nearest to the query embedding, within the window of distinct texts.

        `SEARCH_SEMANTIC_CANDIDATE_TEXT_LIMIT` counts distinct embedded texts, not index rows, so a text shared by
        thousands of entities takes one place and cannot fill the text window. `candidates_limit` then bounds what
        those texts pull in, nearest first, so a shared text cannot make the ranking grow with its entity count.
        """
        # A literal, so the planner can prove the predicate of that type's partial HNSW index.
        entity_type = literal(self.entity_type.value, literal_execute=True)  # type: ignore[union-attr]
        distance = AiSearchEmbedding.embedding.l2_distance(self.vector_query)
        if not all(
            criterion.compare(AiSearchIndex.entity_type == self.entity_type.value)  # type: ignore[union-attr]
            for criterion in candidate_query._where_criteria
        ):
            return self._filtered_candidate_window(candidate_query, entity_type, distance)
        rows_with_text = select(AiSearchIndex.entity_id).where(
            AiSearchIndex.entity_type == AiSearchEmbedding.entity_type,
            AiSearchIndex.embedding_hash == AiSearchEmbedding.embedding_hash,
        )
        # The candidate conditions run inside the scan, so it keeps walking until the window is full and an orphaned
        # vector never takes a place.
        nearest_texts = (
            select(AiSearchEmbedding.embedding_hash, distance.label("semantic_distance"))
            .where(
                AiSearchEmbedding.entity_type == entity_type,
                self._restrict_to_candidates(rows_with_text, candidate_query)
                .correlate(AiSearchEmbedding)
                .limit(1)
                .scalar_subquery()
                .is_not(None),
            )
            .order_by(distance.asc())
            .limit(llm_settings.SEARCH_SEMANTIC_CANDIDATE_TEXT_LIMIT)
            .cte("semantic_texts")
            .prefix_with("MATERIALIZED")
        )
        matching_rows = (
            self._restrict_to_candidates(
                select(
                    AiSearchIndex.entity_id, AiSearchIndex.entity_title, AiSearchIndex.path, AiSearchIndex.value
                ).where(
                    AiSearchIndex.entity_type == entity_type,
                    AiSearchIndex.embedding_hash == nearest_texts.c.embedding_hash,
                ),
                candidate_query,
            )
            .order_by(AiSearchIndex.entity_id.asc(), AiSearchIndex.path.asc())
            .limit(self.candidates_limit)
            .correlate(nearest_texts)
            .lateral("matching_rows")
        )
        return (
            select(
                matching_rows.c.entity_id,
                matching_rows.c.entity_title,
                matching_rows.c.path,
                matching_rows.c.value,
                nearest_texts.c.semantic_distance,
            )
            .select_from(nearest_texts.join(matching_rows, literal(True)))
            .order_by(
                nearest_texts.c.semantic_distance.asc(), matching_rows.c.entity_id.asc(), matching_rows.c.path.asc()
            )
            .limit(self.candidates_limit)
        )

    def _filtered_candidate_window(
        self, candidate_query: Select, entity_type: ColumnElement, distance: ColumnElement
    ) -> Select:
        """Drive filtered searches from eligible entities, not the global approximate vector scan."""
        candidates = candidate_query.subquery("eligible_entities")
        rows = (
            select(
                AiSearchIndex.entity_id,
                AiSearchIndex.entity_title,
                AiSearchIndex.path,
                AiSearchIndex.value,
                AiSearchIndex.embedding_hash,
            )
            .join(candidates, candidates.c.entity_id == AiSearchIndex.entity_id)
            .where(AiSearchIndex.entity_type == entity_type, AiSearchIndex.embedding_hash.is_not(None))
            .cte("eligible_rows")
            .prefix_with("MATERIALIZED")
        )
        hashes = select(rows.c.embedding_hash).distinct().subquery("eligible_hashes")
        texts = (
            select(AiSearchEmbedding.embedding_hash, distance.label("semantic_distance"))
            .join(hashes, hashes.c.embedding_hash == AiSearchEmbedding.embedding_hash)
            .where(AiSearchEmbedding.entity_type == entity_type)
            .order_by(distance.asc())
            .limit(llm_settings.SEARCH_SEMANTIC_CANDIDATE_TEXT_LIMIT)
            .cte("semantic_texts")
            .prefix_with("MATERIALIZED")
        )
        return (
            select(rows.c.entity_id, rows.c.entity_title, rows.c.path, rows.c.value, texts.c.semantic_distance)
            .join(texts, texts.c.embedding_hash == rows.c.embedding_hash)
            .order_by(texts.c.semantic_distance.asc(), rows.c.entity_id.asc(), rows.c.path.asc())
            .limit(self.candidates_limit)
        )

    @property
    def metadata(self) -> SearchMetadata:
        return SearchMetadata.semantic()

    def _apply_semantic_pagination(
        self, stmt: Select, score_column: ColumnElement, entity_id_column: ColumnElement
    ) -> Select:
        """Apply semantic score pagination with precise Decimal handling."""
        if self.cursor is not None:
            score_param = self._quantize_score_for_pagination(self.cursor.score)
            stmt = stmt.where(
                or_(
                    score_column < score_param,
                    and_(score_column == score_param, entity_id_column > self.cursor.id),
                )
            )
        return stmt
