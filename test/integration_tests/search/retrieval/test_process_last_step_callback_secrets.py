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

"""The process last-step search must not match on, or return, workflow callback secrets.

The retriever returns the matched step state as the highlight text and filters on it with ILIKE, so an unredacted
token would be both readable and guessable one substring at a time by any user who may search processes.
"""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import String, cast, literal, select, union_all
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy_utils import UUIDType

from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.search.retrieval.retrievers.process import ProcessHybridRetriever
from orchestrator.core.targets import Target
from orchestrator.core.utils.datetime import nowtz
from orchestrator.core.workflow import CALLBACK_TOKEN_KEY, ProcessStatus, StepStatus, done, init, workflow
from test.integration_tests.workflows import WorkflowInstanceForTests

pytestmark = pytest.mark.search

TOKEN = "Zq9-secretTOKENvalue_0123456789abcdefghijk"  # noqa: S105
PROCESS_ID = uuid4()
ROUTE = f"/api/processes/{PROCESS_ID}/callback/{TOKEN}"


@pytest.mark.parametrize(
    "state, expected_contains, expected_missing",
    [
        pytest.param(
            {CALLBACK_TOKEN_KEY: TOKEN, "callback_route": ROUTE, "phase": "DRY_RUN"},
            ["phase", "DRY_RUN", "[REDACTED]", f"/api/processes/{PROCESS_ID}/callback/[REDACTED]"],
            [TOKEN],
            id="token_and_route",
        ),
        pytest.param(
            {"custom_route_key": ROUTE},
            [f"/api/processes/{PROCESS_ID}/callback/[REDACTED]"],
            [TOKEN],
            id="custom_route_key_without_token_key",
        ),
        pytest.param(
            {"nested": {CALLBACK_TOKEN_KEY: TOKEN}},
            ["nested"],
            [TOKEN],
            id="nested_token_key",
        ),
        pytest.param({"phase": "DRY_RUN"}, ["DRY_RUN"], [], id="no_secrets_untouched"),
    ],
)
def test_without_callback_secrets_in_postgres(state, expected_contains, expected_missing):
    text = db.session.scalar(
        select(ProcessHybridRetriever._without_callback_secrets(cast(literal(state, JSONB), String)))
    )
    assert all(fragment in text for fragment in expected_contains)
    assert all(fragment not in text for fragment in expected_missing)


@pytest.fixture
def awaiting_callback_process():
    @workflow(target=Target.CREATE)
    def callback_search_wf():
        return init >> done

    with WorkflowInstanceForTests(callback_search_wf, "callback_search_wf") as wf:
        db.session.add(
            ProcessTable(
                process_id=PROCESS_ID,
                workflow_id=wf.workflow_id,
                last_status=ProcessStatus.AWAITING_CALLBACK,
                last_step="Await callback",
                assignee=Assignee.SYSTEM,
            )
        )
        db.session.add(
            ProcessStepTable(
                process_id=PROCESS_ID,
                name="Await callback",
                status=StepStatus.AWAITING_CALLBACK,
                state={CALLBACK_TOKEN_KEY: TOKEN, "callback_route": ROUTE, "phase": "DRY_RUN"},
            )
        )
        db.session.commit()
        yield PROCESS_ID


def _last_step_rows(fuzzy_term: str, *process_ids: UUID) -> list:
    candidates = union_all(
        *(
            select(literal(process_id, UUIDType).label("entity_id"), literal("title").label("entity_title"))
            for process_id in process_ids or (PROCESS_ID,)
        )
    ).subquery()
    retriever = ProcessHybridRetriever(q_vec=None, fuzzy_term=fuzzy_term, cursor=None)
    return list(db.session.execute(retriever._last_step_results(select(candidates))).mappings().all())


@pytest.mark.parametrize(
    "fuzzy_term, expect_match",
    [
        pytest.param("DRY_RUN", True, id="ordinary_state_value_still_matches"),
        pytest.param(TOKEN, False, id="full_token_does_not_match"),
        pytest.param(TOKEN[:10], False, id="token_prefix_does_not_match"),
        pytest.param(TOKEN[10:25], False, id="token_infix_does_not_match"),
    ],
)
def test_last_step_search_is_not_a_token_oracle(awaiting_callback_process, fuzzy_term, expect_match):
    rows = _last_step_rows(fuzzy_term)

    assert bool(rows) is expect_match
    assert all(TOKEN not in str(row["highlight_text"]) for row in rows)


@pytest.fixture
def make_process():
    """Create a process whose steps have the given states, oldest first (the last one is the last step)."""

    @workflow(target=Target.CREATE)
    def callback_search_by_value_wf():
        return init >> done

    with WorkflowInstanceForTests(callback_search_by_value_wf, "callback_search_by_value_wf") as wf:

        def make(step_states: list[dict]) -> UUID:
            process_id = uuid4()
            started = nowtz()
            db.session.add(
                ProcessTable(
                    process_id=process_id,
                    workflow_id=wf.workflow_id,
                    last_status=ProcessStatus.COMPLETED,
                    last_step="last",
                    assignee=Assignee.SYSTEM,
                )
            )
            db.session.add_all(
                ProcessStepTable(
                    process_id=process_id,
                    name=f"step {index}",
                    status=StepStatus.SUCCESS,
                    state=state,
                    completed_at=started + timedelta(seconds=index),
                )
                for index, state in enumerate(step_states)
            )
            db.session.commit()
            return process_id

        yield make


@pytest.mark.parametrize(
    "step_states, fuzzy_term, expect_match, expected_contains, expected_missing",
    [
        pytest.param(
            [{CALLBACK_TOKEN_KEY: TOKEN}, {"copied": TOKEN, "phase": "DRY_RUN"}],
            "DRY_RUN",
            True,
            ["DRY_RUN", '"copied": "[REDACTED]"'],
            [TOKEN],
            id="copy_under_other_key_after_cleanup_removed_the_token_key",
        ),
        pytest.param(
            [{CALLBACK_TOKEN_KEY: TOKEN}, {"copied": TOKEN}],
            TOKEN,
            False,
            [],
            [TOKEN],
            id="copy_is_not_matchable_by_full_token",
        ),
        pytest.param(
            [{CALLBACK_TOKEN_KEY: TOKEN}, {"copied": TOKEN}],
            TOKEN[10:25],
            False,
            [],
            [TOKEN],
            id="copy_is_not_matchable_by_infix",
        ),
        pytest.param(
            [{CALLBACK_TOKEN_KEY: TOKEN}, {"note": f"see {TOKEN} for details"}],
            "details",
            True,
            ["see [REDACTED] for details"],
            [TOKEN],
            id="token_inside_longer_text_is_masked_not_dropped",
        ),
        pytest.param(
            [{CALLBACK_TOKEN_KEY: "abc"}, {CALLBACK_TOKEN_KEY: "abcdef"}, {"copied": "abcdef"}],
            "copied",
            True,
            ['"copied": "[REDACTED]"'],
            ["def"],
            id="longest_token_is_replaced_as_a_whole",
        ),
        pytest.param(
            [{CALLBACK_TOKEN_KEY: "a.b(c*"}, {"literal": "a.b(c*", "other": "aXb(cc"}],
            "other",
            True,
            ['"literal": "[REDACTED]"', '"other": "aXb(cc"'],
            ["a.b(c*"],
            id="regex_metacharacters_in_the_token_match_literally",
        ),
        pytest.param(
            [{CALLBACK_TOKEN_KEY: ""}, {"key": "value"}],
            "value",
            True,
            ['"key": "value"'],
            [],
            id="empty_token_masks_nothing",
        ),
        pytest.param(
            [{"phase": "DRY_RUN"}, {"phase": "DRY_RUN", "copied": TOKEN}],
            "DRY_RUN",
            True,
            [TOKEN],
            [],
            id="no_known_token_means_nothing_is_masked_by_value",
        ),
    ],
)
def test_last_step_search_masks_known_tokens_by_value(
    make_process, step_states, fuzzy_term, expect_match, expected_contains, expected_missing
):
    rows = _last_step_rows(fuzzy_term, make_process(step_states))
    highlights = [str(row["highlight_text"]) for row in rows]

    assert bool(rows) is expect_match
    assert all(fragment in highlight for highlight in highlights for fragment in expected_contains)
    assert all(fragment not in highlight for highlight in highlights for fragment in expected_missing)


def test_last_step_search_only_masks_the_tokens_of_the_matched_process(make_process):
    own_token, other_token = "own-token-value-0123456789", "other-token-value-9876543210"
    own = make_process([{CALLBACK_TOKEN_KEY: own_token}, {"copied": own_token, "shared": "marker"}])
    other = make_process([{CALLBACK_TOKEN_KEY: other_token}, {"copied": own_token, "shared": "marker"}])

    highlights = {row["entity_id"]: row["highlight_text"] for row in _last_step_rows("marker", own, other)}

    assert own_token not in highlights[own]
    assert own_token in highlights[other]
