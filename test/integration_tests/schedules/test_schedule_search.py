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

"""Schedules in the search index: indexing through the shared indexer, removal, export and id lookup.

Embeddings are disabled in the tests, so indexing stores the fields without calling an embedding service.
"""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from orchestrator.core.db import db
from orchestrator.core.db.models import AiSearchIndex, WorkflowApschedulerJob
from orchestrator.core.schedules.scheduler import get_scheduler
from orchestrator.core.schedules.service import _delete_linker_entry, index_schedule
from orchestrator.core.search.core.types import EntityType
from orchestrator.core.search.entity_lookup import ResolvedEntity, resolve_entity_id_prefix
from orchestrator.core.search.indexing import run_indexing_for_entity
from orchestrator.core.search.query.export import fetch_export_data
from orchestrator.core.services.workflows import get_workflow_by_name

pytestmark = [pytest.mark.search, pytest.mark.usefixtures("committing_db_session")]

WORKFLOW_NAME = "task_resume_workflows"


def _indexed_fields(schedule_id: str) -> dict[str, str]:
    stmt = select(AiSearchIndex.path, AiSearchIndex.value).where(
        AiSearchIndex.entity_type == EntityType.SCHEDULE.value, AiSearchIndex.entity_id == UUID(schedule_id)
    )
    return {str(path): value for path, value in db.session.execute(stmt)}


@pytest.fixture
def schedule_id(clear_all_scheduler_jobs, create_schedules_via_api) -> str:
    """A schedule as the API makes it: an APScheduler job with a linker entry."""
    clear_all_scheduler_jobs()
    schedule_id = str(uuid4())
    create_schedules_via_api(job_name="Resume nightly", workflow_name=WORKFLOW_NAME, schedule_id=schedule_id)
    return schedule_id


def test_index_schedule_indexes_the_workflow_and_the_job(schedule_id):
    workflow = get_workflow_by_name(WORKFLOW_NAME)

    index_schedule(schedule_id)

    fields = _indexed_fields(schedule_id)
    next_run_time = fields.pop("schedule.next_run_time")
    assert next_run_time
    assert fields == {
        "schedule.schedule_id": schedule_id,
        "schedule.name": "Resume nightly",
        "schedule.trigger": "interval[1:00:00]",
        "schedule.workflow_id": str(workflow.workflow_id),
        "schedule.workflow_name": WORKFLOW_NAME,
        "schedule.workflow_description": workflow.description,
        "schedule.workflow_target": "SYSTEM",
        "schedule.is_task": "True",
    }


def test_index_schedule_indexes_the_subscription_id(schedule_id, product_type_1_subscription_factory):
    subscription_id = product_type_1_subscription_factory(description="Scheduled maintenance subscription")
    with get_scheduler() as scheduler:
        scheduler.get_job(schedule_id).modify(
            kwargs={"workflow_name": WORKFLOW_NAME, "user_inputs": [{"subscription_id": subscription_id}]}
        )

    index_schedule(schedule_id)

    fields = _indexed_fields(schedule_id)
    assert fields["schedule.subscription_id"] == subscription_id
    assert "schedule.subscription_description" not in fields


def test_index_schedule_removes_a_schedule_that_no_longer_exists(schedule_id):
    index_schedule(schedule_id)
    workflow = get_workflow_by_name(WORKFLOW_NAME)
    _delete_linker_entry(workflow_id=workflow.workflow_id, schedule_id=schedule_id)

    index_schedule(schedule_id)

    assert _indexed_fields(schedule_id) == {}


@pytest.mark.parametrize(
    "stored_id",
    [
        pytest.param("ABCDEF01-2345-5678-9ABC-DEF012345678", id="uppercase"),
        pytest.param("abcdef01234556789abcdef012345678", id="no_hyphens"),
        pytest.param("abcd-ef01-2345-5678-9abc-def0-1234-5678", id="hyphens_after_every_group"),
    ],
)
def test_targeted_reindex_finds_a_schedule_stored_under_another_spelling(
    stored_id, clear_all_scheduler_jobs, create_schedules_via_api
):
    """A caller that supplies the canonical UUID must find a schedule stored in another spelling (#2212).

    The linker table's schedule_id is a string column and can hold the same UUID in another spelling. An exact
    string match would report the schedule as gone and delete its index rows, removing a live schedule from
    search until it is indexed again.
    """
    clear_all_scheduler_jobs()
    create_schedules_via_api(job_name="Resume nightly", workflow_name=WORKFLOW_NAME, schedule_id=stored_id)

    # Seed the index through the stored spelling, the way the scheduler itself would.
    index_schedule(stored_id)
    assert _indexed_fields(stored_id)

    # A targeted reindex with the canonical spelling must keep the schedule, not delete it.
    run_indexing_for_entity(EntityType.SCHEDULE, str(UUID(stored_id)))

    assert _indexed_fields(stored_id)["schedule.name"] == "Resume nightly"


@pytest.mark.parametrize(
    "non_uuid_schedule_id",
    [
        pytest.param("function_name", id="function_name"),
        pytest.param("not a uuid", id="words"),
        pytest.param("{11111111-2222-3333-4444-555555555555", id="unmatched_brace"),
    ],
)
def test_targeted_reindex_survives_a_non_uuid_linker_row(
    non_uuid_schedule_id, clear_all_scheduler_jobs, create_schedules_via_api, scheduler_with_jobs
):
    """A linker row whose id is not a UUID must not break the reindex of a valid schedule.

    Comparing schedule ids as UUIDs casts the stored values; an unrelated row whose id is not a UUID — data
    written outside the API — would make that cast raise and fail the query for every candidate, including the
    valid schedule, which used to be reindexable before the comparison changed. An unmatched brace is not a
    UUID for PostgreSQL even though it spells one.
    """
    stored_id = "ABCDEF01-2345-5678-9ABC-DEF012345678"
    clear_all_scheduler_jobs()
    workflow = get_workflow_by_name(WORKFLOW_NAME)

    # A job without a UUID id, as the deprecated scheduler decorator makes them, plus a linker row for it:
    # the foreign key only requires the job to exist.
    scheduler_with_jobs(job_name="Decorator job", workflow_name=WORKFLOW_NAME, schedule_id=non_uuid_schedule_id)
    db.session.add(WorkflowApschedulerJob(workflow_id=workflow.workflow_id, schedule_id=non_uuid_schedule_id))
    db.session.commit()

    create_schedules_via_api(job_name="Resume nightly", workflow_name=WORKFLOW_NAME, schedule_id=stored_id)

    index_schedule(stored_id)
    assert _indexed_fields(stored_id)["schedule.name"] == "Resume nightly"

    run_indexing_for_entity(EntityType.SCHEDULE, str(UUID(stored_id)))

    assert _indexed_fields(stored_id)["schedule.name"] == "Resume nightly"


def test_indexing_the_entity_type_indexes_every_linked_schedule(schedule_id, scheduler_with_jobs):
    # A job without a linker entry, as the deprecated scheduler decorator makes them, is not a schedule
    unlinked_job_id = str(uuid4())
    scheduler_with_jobs(schedule_id=unlinked_job_id)

    run_indexing_for_entity(EntityType.SCHEDULE)

    assert _indexed_fields(schedule_id)["schedule.name"] == "Resume nightly"
    assert _indexed_fields(unlinked_job_id) == {}


def test_schedule_export_returns_the_indexed_fields(schedule_id):
    workflow = get_workflow_by_name(WORKFLOW_NAME)

    (export,) = fetch_export_data(EntityType.SCHEDULE, [schedule_id, str(uuid4())])

    assert export.pop("next_run_time")
    assert export == {
        "schedule_id": schedule_id,
        "name": "Resume nightly",
        "trigger": "interval[1:00:00]",
        "workflow_id": str(workflow.workflow_id),
        "workflow_name": WORKFLOW_NAME,
        "workflow_description": workflow.description,
        "workflow_target": "SYSTEM",
        "is_task": True,
        "subscription_id": None,
    }


async def test_schedule_id_prefix_resolves_to_the_workflow_name(schedule_id, async_session):
    resolved = await resolve_entity_id_prefix(async_session, EntityType.SCHEDULE, schedule_id[:8], limit=5)

    assert resolved == [ResolvedEntity(entity_id=schedule_id, title=WORKFLOW_NAME)]
