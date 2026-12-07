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

from typing import Any

from sqlalchemy import ColumnElement, ScalarSelect, Select, String, and_, cast, func, literal, select
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.orm import aliased
from sqlalchemy.sql.expression import Subquery
from sqlalchemy_utils import LtreeType

from orchestrator.core.db.models import ProcessStepTable
from orchestrator.core.search.core.types import SearchMetadata
from orchestrator.core.search.retrieval.retrievers.hybrid import RrfHybridRetriever
from orchestrator.core.utils.callback_secrets import (
    CALLBACK_ROUTE_REGEX,
    CALLBACK_ROUTE_TOKEN_REPLACEMENT,
    REDACTED,
)
from orchestrator.core.workflow import CALLBACK_TOKEN_KEY


class ProcessHybridRetriever(RrfHybridRetriever):
    """Process-specific hybrid retriever with process.last_step JSONB search.

    Extends RrfHybridRetriever so the fuzzy side also covers the ``state`` JSONB of the
    process's most recent step. For process searches:
    - Indexed fields (from AiSearchIndex): semantic + fuzzy search
    - Last step JSONB field: fuzzy search only (no embeddings for dynamic data)

    ``q_vec`` may be None, in which case only the fuzzy side runs (fuzzy-only search).
    """

    LAST_STEP_PATH = "process.last_step.state"
    LAST_STEP_CANDIDATES_LIMIT = 100

    def _fuzzy_results(self, candidate_query: Select) -> Subquery:
        """The fuzzy retriever's rows united with the last-step matches, keeping each process's best score."""
        indexed = self.fuzzy.apply(candidate_query).order_by(None)
        sources = indexed.union_all(self._last_step_results(candidate_query)).subquery("fuzzy_sources")
        return (
            select(
                sources.c.entity_id,
                sources.c.entity_title,
                sources.c.score,
                sources.c.highlight_text,
                sources.c.highlight_path,
            )
            .distinct(sources.c.entity_id)
            .order_by(sources.c.entity_id, sources.c.score.desc(), sources.c.highlight_path)
            .subquery("fuzzy_results")
        )

    @staticmethod
    def _callback_tokens_pattern(process_id: ColumnElement[Any]) -> ScalarSelect[str]:
        """Regex alternation of the callback tokens stored in any step state of the process (NULL if there are none).

        Mirrors ``collect_callback_tokens``: top-level ``__callback_token`` values, escaped so they match literally,
        longest first so a token that contains another one is replaced as a whole.
        """
        steps = aliased(ProcessStepTable)
        token = steps.state[CALLBACK_TOKEN_KEY].astext
        escaped_token = func.regexp_replace(token, r"([\\.^$*+?()\[\]{}|])", r"\\\1", "g")
        return (
            select(func.string_agg(escaped_token, pg.aggregate_order_by(literal("|"), func.length(token).desc())))
            .where(steps.process_id == process_id, token.isnot(None), token != "")
            # Reference the candidate row of the enclosing query instead of selecting the candidates again.
            .correlate_except(steps)
            .scalar_subquery()
        )

    @staticmethod
    def _without_callback_secrets(
        state_text: ColumnElement[str], tokens_pattern: ColumnElement[str] | None = None
    ) -> ColumnElement[str]:
        """Mask callback secrets in the JSON text of a step state.

        Masks the callback token entry and callback routes by shape and, like the Python redaction, every occurrence of
        the process's known callback tokens by value, so a token copied to another key is covered as well.

        Args:
            state_text: The JSON text of the step state.
            tokens_pattern: Regex alternation of the process's callback tokens (see ``_callback_tokens_pattern``).
                A NULL pattern, or None, masks nothing by value.

        Returns:
            The state text without callback secrets.
        """
        by_value = (
            state_text
            if tokens_pattern is None
            else func.coalesce(func.regexp_replace(state_text, tokens_pattern, REDACTED, "g"), state_text)
        )
        token_entry = rf'("{CALLBACK_TOKEN_KEY}": ")[^"]*"'
        token_redacted = func.regexp_replace(by_value, token_entry, rf'\1{REDACTED}"', "g")
        return func.regexp_replace(token_redacted, CALLBACK_ROUTE_REGEX, CALLBACK_ROUTE_TOKEN_REPLACEMENT, "g")

    def _last_step_results(self, candidate_query: Select) -> Select:
        """Candidate processes whose last step state contains the term, in the fuzzy retriever's row shape.

        Capped like the indexed candidates were before: the lateral lookup runs per candidate process,
        so the limit lets Postgres stop once enough matching steps are found.
        """
        cand = candidate_query.subquery()
        # The last step per process, through a LATERAL subquery
        # The process's callback tokens are looked up once per lateral row, from all of its steps: the cleanup of a
        # callback step removes the token key from later states, while copies of the token may remain.
        last_step = (
            select(
                ProcessStepTable.process_id,
                ProcessStepTable.state,
                self._callback_tokens_pattern(cand.c.entity_id).label("tokens_pattern"),
            )
            .where(ProcessStepTable.process_id == cand.c.entity_id)
            .order_by(ProcessStepTable.completed_at.desc())
            .limit(1)
            .lateral("last_step")
        )

        # Cast JSONB to text for substring search, without workflow callback secrets: the matched text is returned as
        # the highlight and the term match itself would let a searcher guess the token one substring at a time.
        state_text = self._without_callback_secrets(cast(last_step.c.state, String), last_step.c.tokens_pattern)
        score = cast(
            func.round(
                cast(func.word_similarity(self.fuzzy_term, state_text), self.SCORE_NUMERIC_TYPE), self.SCORE_PRECISION
            ),
            self.SCORE_NUMERIC_TYPE,
        )

        return (
            select(
                cand.c.entity_id,
                cand.c.entity_title,
                score.label(self.SCORE_LABEL),
                state_text.label(self.HIGHLIGHT_TEXT_LABEL),
                cast(literal(self.LAST_STEP_PATH), LtreeType).label(self.HIGHLIGHT_PATH_LABEL),
            )
            .select_from(cand)
            .join(last_step, literal(True))
            .where(and_(last_step.c.state.isnot(None), state_text.ilike(f"%{self.fuzzy_term}%")))
            .limit(self.LAST_STEP_CANDIDATES_LIMIT)
        )

    @property
    def metadata(self) -> SearchMetadata:
        return SearchMetadata.hybrid()
