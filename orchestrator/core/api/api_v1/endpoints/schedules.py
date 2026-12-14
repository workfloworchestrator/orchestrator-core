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
from collections.abc import Iterator
from http import HTTPStatus

import structlog
from fastapi import Depends
from fastapi.routing import APIRouter
from more_itertools import first, unique_everseen

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.api.error_handling import raise_status
from orchestrator.core.db.models import WorkflowApschedulerJob
from orchestrator.core.schedules.scheduler import get_scheduler_task
from orchestrator.core.schedules.service import add_scheduled_task_to_queue, get_linker_entries_by_schedule_ids
from orchestrator.core.schemas.schedules import APSchedulerJobCreate, APSchedulerJobDelete, APSchedulerJobUpdate
from orchestrator.core.security import authenticate
from orchestrator.core.services.workflows import get_workflow_by_name, get_workflow_by_workflow_id
from orchestrator.core.utils.auth import AuthContext
from orchestrator.core.workflow import Workflow
from orchestrator.core.workflows import get_workflow

logger = structlog.get_logger(__name__)

router: APIRouter = APIRouter()


async def validate_schedule_authorization(task: Workflow | None, user_model: OIDCUserModel | None) -> None:
    if not task:
        raise_status(HTTPStatus.NOT_FOUND, "Task does not exist")
    context = AuthContext(user=user_model, workflow=task, action="start_workflow")
    if not await task.authorize_callback(context):
        raise_status(HTTPStatus.FORBIDDEN, f"User is not authorized to manage schedule with '{task.name}' task")


def schedule_workflow_names(schedule: WorkflowApschedulerJob, linked_workflow_name: str) -> Iterator[str]:
    """Name every workflow a stored schedule is tied to.

    A schedule is tied to the workflow of its linker table row and to the workflow its job actually runs (the
    `workflow_name` in the job's kwargs). They are the same for schedules created through the API, but a schedule
    created before create checked `workflow_id` against `workflow_name` can link one workflow and run another.
    A job that is gone or carries no `workflow_name` (added by the scheduler decorator) is tied to the linked
    workflow only.

    Args:
        schedule: The linker table row of the schedule.
        linked_workflow_name: The name of the workflow the linker table row links.

    Returns:
        The distinct workflow names, the linked workflow first.
    """
    job = get_scheduler_task(str(schedule.schedule_id))
    executed_workflow_name = (getattr(job, "kwargs", None) or {}).get("workflow_name")
    return unique_everseen(filter(None, (linked_workflow_name, executed_workflow_name)))


async def authorize_schedule(
    schedule: WorkflowApschedulerJob, linked_workflow_name: str, user_model: OIDCUserModel | None
) -> None:
    """Authorize the user for every workflow a stored schedule is tied to.

    Such a schedule needs authorization for both its linked and its executed workflow, so linking a workflow the user
    may manage never grants control over a schedule that runs a workflow the user may not.

    Args:
        schedule: The linker table row of the schedule.
        linked_workflow_name: The name of the workflow the linker table row links.
        user_model: The user making the request.
    """
    for workflow_name in schedule_workflow_names(schedule, linked_workflow_name):
        await validate_schedule_authorization(get_workflow(workflow_name), user_model)


@router.post("/", status_code=HTTPStatus.CREATED)
async def create_scheduled_task(
    payload: APSchedulerJobCreate, user_model: OIDCUserModel | None = Depends(authenticate)
) -> dict[str, str]:
    """Create a scheduled task.

    The schedule is linked to the workflow named by `workflow_name`, which is the workflow the user is authorized
    for and the one that runs. A `workflow_id` that belongs to another workflow is rejected.
    """
    task_key = payload.workflow_name
    task = get_workflow(task_key)

    await validate_schedule_authorization(task, user_model)
    if not (workflow_table := get_workflow_by_name(task_key)):
        raise_status(HTTPStatus.NOT_FOUND, "Task does not exist")
    if workflow_table.workflow_id != payload.workflow_id:
        raise_status(HTTPStatus.UNPROCESSABLE_ENTITY, f"workflow_id does not match workflow '{task_key}'")
    add_scheduled_task_to_queue(payload)
    return {"message": "Added to Create Queue", "status": "CREATED"}


@router.put("/", status_code=HTTPStatus.OK)
async def update_scheduled_task(
    payload: APSchedulerJobUpdate, user_model: OIDCUserModel | None = Depends(authenticate)
) -> dict[str, str]:
    """Update a scheduled task.

    The user must be authorized for the workflow the schedule is linked to and for the one it runs.
    """
    schedules = get_linker_entries_by_schedule_ids([str(payload.schedule_id)])
    if not (schedule := first(schedules, None)):
        raise_status(HTTPStatus.NOT_FOUND, "Schedule does not exist")
    if not (workflow_table := get_workflow_by_workflow_id(str(schedule.workflow_id))):
        raise_status(HTTPStatus.NOT_FOUND, "Task does not exist")

    await authorize_schedule(schedule, workflow_table.name, user_model)
    add_scheduled_task_to_queue(payload)
    return {"message": "Added to Update Queue", "status": "UPDATED"}


@router.delete("/", status_code=HTTPStatus.OK)
async def delete_scheduled_task(
    payload: APSchedulerJobDelete, user_model: OIDCUserModel | None = Depends(authenticate)
) -> dict[str, str]:
    """Delete a scheduled task.

    The user must be authorized for the workflow the schedule is linked to and for the one it runs. A `workflow_id`
    that belongs to another workflow than the schedule's is rejected.
    """
    if payload.schedule_id is None:
        raise_status(HTTPStatus.UNPROCESSABLE_ENTITY, "schedule_id is required")

    schedules = get_linker_entries_by_schedule_ids([str(payload.schedule_id)])
    if not (schedule := first(schedules, None)):
        raise_status(HTTPStatus.NOT_FOUND, "Schedule does not exist")
    if not (workflow_table := get_workflow_by_workflow_id(str(schedule.workflow_id))):
        raise_status(HTTPStatus.NOT_FOUND, "Task does not exist")

    await authorize_schedule(schedule, workflow_table.name, user_model)
    if schedule.workflow_id != payload.workflow_id:
        raise_status(HTTPStatus.UNPROCESSABLE_ENTITY, "workflow_id does not match the workflow of the schedule")
    add_scheduled_task_to_queue(payload)
    return {"message": "Added to Delete Queue", "status": "DELETED"}
