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
from http import HTTPStatus

import structlog
from fastapi import Depends
from fastapi.routing import APIRouter
from more_itertools import first
from sqlalchemy.ext.asyncio import AsyncSession

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.api.error_handling import raise_status
from orchestrator.core.db import get_async_session
from orchestrator.core.schedules.service import (
    add_scheduled_task_to_queue_async,
    get_linker_entries_by_schedule_ids_async,
)
from orchestrator.core.schemas.schedules import APSchedulerJobCreate, APSchedulerJobDelete, APSchedulerJobUpdate
from orchestrator.core.security import authenticate
from orchestrator.core.services.workflows import get_workflow_by_name_async, get_workflow_by_workflow_id_async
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


@router.post("/", status_code=HTTPStatus.CREATED)
async def create_scheduled_task(
    payload: APSchedulerJobCreate,
    user_model: OIDCUserModel | None = Depends(authenticate),
    session: AsyncSession = Depends(get_async_session),
) -> dict[str, str]:
    """Create a scheduled task.

    The schedule is linked to the workflow named by `workflow_name`, which is the workflow the user is authorized
    for and the one that runs. A `workflow_id` that belongs to another workflow is rejected.
    """
    task_key = payload.workflow_name
    task = get_workflow(task_key)

    await validate_schedule_authorization(task, user_model)
    if not (workflow_table := await get_workflow_by_name_async(task_key, session)):
        raise_status(HTTPStatus.NOT_FOUND, "Task does not exist")
    if workflow_table.workflow_id != payload.workflow_id:
        raise_status(HTTPStatus.UNPROCESSABLE_ENTITY, f"workflow_id does not match workflow '{task_key}'")
    await add_scheduled_task_to_queue_async(payload)
    return {"message": "Added to Create Queue", "status": "CREATED"}


@router.put("/", status_code=HTTPStatus.OK)
async def update_scheduled_task(
    payload: APSchedulerJobUpdate,
    user_model: OIDCUserModel | None = Depends(authenticate),
    session: AsyncSession = Depends(get_async_session),
) -> dict[str, str]:
    """Update a scheduled task."""
    schedules = await get_linker_entries_by_schedule_ids_async([str(payload.schedule_id)], session)
    if not (schedule := first(schedules, None)):
        raise_status(HTTPStatus.NOT_FOUND, "Schedule does not exist")
    if not (workflow_table := await get_workflow_by_workflow_id_async(str(schedule.workflow_id), session)):
        raise_status(HTTPStatus.NOT_FOUND, "Task does not exist")

    task_key = workflow_table.name
    task = get_workflow(task_key)

    await validate_schedule_authorization(task, user_model)
    await add_scheduled_task_to_queue_async(payload)
    return {"message": "Added to Update Queue", "status": "UPDATED"}


@router.delete("/", status_code=HTTPStatus.OK)
async def delete_scheduled_task(
    payload: APSchedulerJobDelete,
    user_model: OIDCUserModel | None = Depends(authenticate),
    session: AsyncSession = Depends(get_async_session),
) -> dict[str, str]:
    """Delete a scheduled task.

    The user must be authorized for the workflow the schedule is linked to. A `workflow_id` that belongs to
    another workflow than the schedule's is rejected.
    """
    if payload.schedule_id is None:
        raise_status(HTTPStatus.UNPROCESSABLE_ENTITY, "schedule_id is required")

    schedules = await get_linker_entries_by_schedule_ids_async([str(payload.schedule_id)], session)
    if not (schedule := first(schedules, None)):
        raise_status(HTTPStatus.NOT_FOUND, "Schedule does not exist")
    if not (workflow_table := await get_workflow_by_workflow_id_async(str(schedule.workflow_id), session)):
        raise_status(HTTPStatus.NOT_FOUND, "Task does not exist")

    task = get_workflow(workflow_table.name)

    await validate_schedule_authorization(task, user_model)
    if schedule.workflow_id != payload.workflow_id:
        raise_status(HTTPStatus.UNPROCESSABLE_ENTITY, "workflow_id does not match the workflow of the schedule")
    await add_scheduled_task_to_queue_async(payload)
    return {"message": "Added to Delete Queue", "status": "DELETED"}
