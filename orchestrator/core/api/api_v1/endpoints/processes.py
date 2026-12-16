# Copyright 2019-2026 SURF, GÉANT, ESnet.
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

"""Module that implements process related API endpoints."""

import struct
import zlib
from collections.abc import AsyncGenerator, Callable
from functools import partial
from http import HTTPStatus
from typing import Any, Literal
from uuid import UUID

import structlog
from fastapi import Request
from fastapi.param_functions import Body, Depends, Header
from fastapi.routing import APIRouter
from fastapi.websockets import WebSocket
from fastapi_etag.dependency import CacheHit
from more_itertools import chunked, first, last, unique_everseen
from sentry_sdk.tracing import trace
from sqlalchemy import CompoundSelect, Delete, Select, Update, select, update
from sqlalchemy import delete as delete_stmt
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.sql.functions import count
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.api.error_handling import raise_status
from orchestrator.core.api.helpers import add_response_range
from orchestrator.core.api.start_checks import get_workflow_authorized
from orchestrator.core.db import ProcessSubscriptionTable, ProcessTable, SubscriptionTable, db, get_async_session
from orchestrator.core.db.database import transactional
from orchestrator.core.db.filters import Filter
from orchestrator.core.db.filters.process import filter_processes
from orchestrator.core.db.sorting import Sort, SortOrder
from orchestrator.core.db.sorting.process import sort_processes
from orchestrator.core.mcp.server import (
    AGENT_EXPOSED_TAG,
    DESTRUCTIVE_TOOL,
    IDEMPOTENT_WRITE_TOOL,
    READONLY_TOOL,
    WRITE_TOOL,
)
from orchestrator.core.schemas import (
    ProcessBulkAction,
    ProcessBulkItemResult,
    ProcessBulkResultSchema,
    ProcessBulkSchema,
    ProcessIdSchema,
    ProcessResumeAllSchema,
    ProcessSchema,
    ProcessStatusCounts,
    Reporter,
)
from orchestrator.core.schemas.process import ProcessPatchSchema
from orchestrator.core.search.core.types import EntityType
from orchestrator.core.search.indexing import run_indexing_for_entity
from orchestrator.core.search.indexing.hooks import reindex_entity
from orchestrator.core.security import authenticate
from orchestrator.core.services.process_broadcast_thread import api_broadcast_process_data
from orchestrator.core.services.processes import (
    SYSTEM_USER,
    ProcessResumeSnapshot,
    _async_resume_processes,
    _get_process,
    abort_process,
    continue_awaiting_process,
    get_process_async,
    load_process,
    resume_process,
    resume_snapshot,
    start_process,
    update_awaiting_process_progress_async,
)
from orchestrator.core.services.settings import get_engine_settings_table
from orchestrator.core.settings import app_settings
from orchestrator.core.utils.auth import AuthContext, Authorizer
from orchestrator.core.utils.enrich_process import enrich_process
from orchestrator.core.utils.errors import StartPredicateError
from orchestrator.core.websocket import (
    WS_CHANNELS,
    broadcast_invalidate_status_counts_async,
    broadcast_process_update_to_websocket_async,
    websocket_manager,
)
from orchestrator.core.workflow import ProcessStat, ProcessStatus, StepList, Workflow
from orchestrator.core.workflows.status_machine import can_transition
from pydantic_forms.types import JSON, State

router = APIRouter()

logger = structlog.get_logger(__name__)

ResumeAction = Literal["resume_workflow", "retry_workflow"]


def check_global_lock() -> None:
    """Check the global lock of the engine.

    Returns:
        None or raises an exception

    """
    engine_settings = get_engine_settings_table()
    if engine_settings.global_lock:
        logger.info("Unable to interact with processes at this time. Engine StatusEnum is locked")
        raise_status(
            HTTPStatus.SERVICE_UNAVAILABLE, detail="Engine is locked cannot accept changes on processes at this time"
        )


def get_steps_to_evaluate_for_rbac(pstat: ProcessStat) -> StepList:
    """Extract all steps from the ProcessStat for a process that should be evaluated for a RBAC callback.

    For a suspended process this includes all previously completed steps as well as the current step.
    For a completed process this includes all steps.
    """
    if not (remaining_steps := pstat.log):
        return pstat.workflow.steps

    past_steps = pstat.workflow.steps[: -len(remaining_steps)]
    return StepList(past_steps >> first(remaining_steps))


def get_auth_callbacks(steps: StepList, workflow: Workflow | None) -> tuple[Authorizer | None, Authorizer | None]:
    """Iterate over workflow and prior steps to determine correct authorization callbacks for the current step.

    It's safest to always iterate through the steps. We could track these callbacks statefully
    as we progress through the workflow, but if we fail a step and the system restarts, the previous
    callbacks will be lost if they're only available in the process state.

    Priority:
    - RESUME callback is explicit RESUME callback, else previous START/RESUME callback
    - RETRY callback is explicit RETRY, else explicit RESUME, else previous RETRY
    """
    if not workflow:
        return None, None

    # Default to workflow start callbacks
    auth_resume = workflow.authorize_callback
    # auth_retry defaults to the workflow start callback if not otherwise specified.
    # A workflow SHOULD have both callbacks set to not-None. This enforces the correct default regardless.
    auth_retry = workflow.retry_auth_callback or auth_resume  # type: ignore[unreachable, truthy-function]

    # Choose the most recently established value for resume.
    auth_resume = last(filter(None, (step.resume_auth_callback for step in steps)), auth_resume)
    # Choose the most recently established value for retry, unless there is a more recent value for resume.
    auth_retry = last(
        filter(None, (step.retry_auth_callback or step.resume_auth_callback for step in steps)), auth_retry
    )
    return auth_resume, auth_retry


async def resume_denial(process: ProcessTable, user_model: OIDCUserModel | None) -> tuple[HTTPStatus, str] | None:
    """Return why `user_model` may not resume or retry `process`, or None when it may.

    Deny by default: every status is mapped explicitly to the workflow callbacks that guard it, and a status without
    a mapping is refused.
    - SUSPENDED uses the resume callback.
    - FAILED, WAITING, API_UNAVAILABLE and INCONSISTENT_DATA use the retry callback.
    - RESUMED needs both: an earlier resume or retry never finished, and resuming it again re-runs the step, which can
      be either.
    - AWAITING_CALLBACK is refused: it can only be completed through its callback route, or aborted.

    Args:
        process: The process that should be resumed or retried.
        user_model: The user that requests it.

    Returns:
        None when allowed, otherwise the HTTP status and message to refuse the request with.

    """
    match process.last_status:
        case ProcessStatus.SUSPENDED:
            actions: tuple[ResumeAction, ...] = ("resume_workflow",)
        case ProcessStatus.RESUMED:
            actions = ("resume_workflow", "retry_workflow")
        case (
            ProcessStatus.FAILED
            | ProcessStatus.WAITING
            | ProcessStatus.API_UNAVAILABLE
            | ProcessStatus.INCONSISTENT_DATA
        ):
            actions = ("retry_workflow",)
        case ProcessStatus.AWAITING_CALLBACK:
            return (
                HTTPStatus.CONFLICT,
                "A workflow awaiting a callback cannot be resumed, complete it through its callback route or abort it",
            )
        case _:
            return HTTPStatus.CONFLICT, f"Resuming a {process.last_status.lower()} workflow is not possible"

    pstat = await run_in_threadpool(load_process, process)
    steps = get_steps_to_evaluate_for_rbac(pstat)
    auth_resume, auth_retry = get_auth_callbacks(steps, pstat.workflow)
    authorizers = {"resume_workflow": auth_resume, "retry_workflow": auth_retry}

    async def allowed(action: ResumeAction) -> bool:
        authorizer = authorizers[action]
        context = AuthContext(user=user_model, workflow=pstat.workflow, step=steps[-1], action=action)
        return authorizer is None or await authorizer(context)

    if denied := [action for action in actions if not await allowed(action)]:
        return HTTPStatus.FORBIDDEN, f"User is not authorized to {first(denied).removesuffix('_workflow')} step"
    return None


async def _may_resume(process: ProcessTable, user_model: OIDCUserModel | None) -> bool:
    """Return whether `user_model` may resume `process`; a process that cannot be evaluated is not resumed."""
    try:
        return await resume_denial(process, user_model) is None
    except Exception:
        logger.exception("Cannot determine whether the process may be resumed", process_id=process.process_id)
        return False


def resolve_user_name(
    *,
    reporter: Reporter | None,
    resolved_user: OIDCUserModel | None,
) -> str:
    if reporter:
        return reporter

    if resolved_user:
        return resolved_user.name if resolved_user.name else resolved_user.user_name

    return SYSTEM_USER


def user_name(
    reporter: Reporter | None = None,
    user: OIDCUserModel | None = Depends(authenticate),
) -> str:
    return resolve_user_name(reporter=reporter, resolved_user=user)


@router.delete("/{process_id}", response_model=None, status_code=HTTPStatus.NO_CONTENT)
async def delete(process_id: UUID, session: AsyncSession = Depends(get_async_session)) -> None:
    stmt = select(ProcessTable).filter_by(process_id=process_id)
    result = await session.execute(stmt)
    process = result.scalar_one_or_none()

    if not process:
        raise_status(HTTPStatus.NOT_FOUND)

    if not process.is_task:
        raise_status(HTTPStatus.BAD_REQUEST)

    await session.delete(process)
    await session.commit()

    await reindex_entity(EntityType.PROCESS, process_id)
    await broadcast_invalidate_status_counts_async()
    await broadcast_process_update_to_websocket_async(process.process_id)


# A bulk resume cannot send form input, so only statuses that resume without it are allowed.
BULK_RESUME_STATUSES = (
    ProcessStatus.FAILED,
    ProcessStatus.WAITING,
    ProcessStatus.API_UNAVAILABLE,
    ProcessStatus.INCONSISTENT_DATA,
)


def _abort_error(process: ProcessTable) -> str | None:
    """Return why `process` cannot be aborted, or None when it can."""
    if not can_transition(process.last_status, "cancel"):
        return f"Aborting a {process.last_status.lower()} process is not possible"
    return None


async def _bulk_validation_error(
    action: ProcessBulkAction, process: ProcessTable, user_model: OIDCUserModel | None
) -> str | None:
    """Return why `action` cannot be applied to `process`, or None when it can."""
    match action:
        case ProcessBulkAction.RESUME:
            if process.last_status not in BULK_RESUME_STATUSES:
                return f"Resuming a {process.last_status.lower()} process is not possible in bulk"
            if denial := await resume_denial(process, user_model):
                return denial[1]
        case ProcessBulkAction.ABORT:
            return _abort_error(process)
        case ProcessBulkAction.DELETE:
            if not process.is_task:
                return "Only tasks can be deleted"
    return None


def _execute_in_transaction(stmt: Update | Delete) -> None:
    with transactional(db, logger):
        db.session.execute(stmt)


def _all_succeeded(process_ids: list[UUID]) -> list[ProcessBulkItemResult]:
    return [ProcessBulkItemResult(process_id=process_id, success=True) for process_id in process_ids]


def _run_bulk_item(run: Callable[[ProcessTable], Any], process: ProcessTable) -> ProcessBulkItemResult:
    try:
        run(process)
    except Exception as e:
        logger.exception("Bulk action failed for process", process_id=process.process_id)
        return ProcessBulkItemResult(process_id=process.process_id, success=False, error=str(e))
    return ProcessBulkItemResult(process_id=process.process_id, success=True)


async def _actionable_processes(
    data: ProcessBulkSchema, user_model: OIDCUserModel | None
) -> tuple[dict[UUID, ProcessTable], dict[UUID, ProcessResumeSnapshot]]:
    """Return the requested processes in request order, with pre-authorization snapshots for bulk resume.

    Raises 404 when a process is unknown and 409 when the action cannot be applied to one, before anything is changed.
    """
    process_ids = list(unique_everseen(data.process_ids))
    stmt = select(ProcessTable).where(ProcessTable.process_id.in_(process_ids))
    found = {p.process_id: p for p in await run_in_threadpool(lambda: db.session.scalars(stmt).all())}
    if missing := set(process_ids) - found.keys():
        raise_status(HTTPStatus.NOT_FOUND, f"Processes not found: {', '.join(map(str, missing))}")

    processes = {process_id: found[process_id] for process_id in process_ids}
    snapshots: dict[UUID, ProcessResumeSnapshot] = {}
    if data.action == ProcessBulkAction.RESUME:
        snapshots = await run_in_threadpool(
            lambda: {process_id: resume_snapshot(process) for process_id, process in processes.items()}
        )
    errors = [
        f"{process_id}: {error}"
        for process_id, process in processes.items()
        if (error := await _bulk_validation_error(data.action, process, user_model))
    ]
    if errors:
        raise_status(HTTPStatus.CONFLICT, "; ".join(errors))
    return processes, snapshots


@router.post("/bulk", response_model=ProcessBulkResultSchema)
async def bulk_process_action(
    request: Request,
    data: ProcessBulkSchema = Body(...),
    user: str = Depends(user_name),
    user_model: OIDCUserModel | None = Depends(authenticate),
) -> ProcessBulkResultSchema:
    """Apply one action to many processes.

    The whole request is rejected when a process is unknown (404) or the action cannot be applied to it (409).
    `note` and `delete` run in a single transaction. `abort` is executed by the engine, which commits per process, so
    its outcome is reported per item and `count` is the number that succeeded. `resume` is started in the background,
    shared with resume-all so concurrent resumes are refused (409); its results mean "resume started", and a process
    that fails to resume is only logged.
    """
    if data.action == ProcessBulkAction.RESUME:
        await run_in_threadpool(check_global_lock)

    processes, authorized = await _actionable_processes(data, user_model)
    process_ids = list(processes)
    selected = ProcessTable.process_id.in_(process_ids)
    match data.action:
        case ProcessBulkAction.NOTE:
            await run_in_threadpool(
                _execute_in_transaction, update(ProcessTable).where(selected).values(note=data.note)
            )
            for process_id in process_ids:  # side effect: the note is part of the search index
                await run_in_threadpool(run_indexing_for_entity, EntityType.PROCESS, str(process_id))
            results = _all_succeeded(process_ids)
        case ProcessBulkAction.DELETE:
            await run_in_threadpool(_execute_in_transaction, delete_stmt(ProcessTable).where(selected))
            for process_id in process_ids:  # side effect: deleted processes must vanish from the index and open views
                await reindex_entity(EntityType.PROCESS, process_id)
                await broadcast_process_update_to_websocket_async(process_id)
            results = _all_succeeded(process_ids)
        case ProcessBulkAction.RESUME:
            broadcast_func = api_broadcast_process_data(request)
            if not await _async_resume_processes(
                list(processes.values()), user, authorized, broadcast_func=broadcast_func
            ):
                raise_status(HTTPStatus.CONFLICT, "Another request to resume processes is in progress")
            results = _all_succeeded(process_ids)
        case ProcessBulkAction.ABORT:
            run = partial(abort_process, user=user, broadcast_func=api_broadcast_process_data(request))
            results = await run_in_threadpool(lambda: [_run_bulk_item(run, process) for process in processes.values()])
    await broadcast_invalidate_status_counts_async()

    return ProcessBulkResultSchema(action=data.action, count=sum(result.success for result in results), results=results)


@router.post(
    "/{workflow_key}",
    response_model=ProcessIdSchema,
    status_code=HTTPStatus.CREATED,
    dependencies=[Depends(check_global_lock, use_cache=False)],
    tags=[AGENT_EXPOSED_TAG],
    operation_id="create_workflow",
    openapi_extra=WRITE_TOOL,
)
async def new_process(
    workflow_key: str,
    request: Request,
    json_data: list[dict[str, Any]] | None = Body(...),
    user: str = Depends(user_name),
    user_model: OIDCUserModel | None = Depends(authenticate),
) -> dict[str, UUID]:
    """Start a new workflow process by its workflow key.

    Provide the workflow's filled form pages as ``json_data`` (build them with
    ``get_workflow_form``). Returns the id of the created process.
    """
    broadcast_func = api_broadcast_process_data(request)

    await get_workflow_authorized(workflow_key, user_model)

    try:
        process_id = await run_in_threadpool(
            start_process,
            workflow_key,
            user_inputs=json_data,
            user_model=user_model,
            user=user,
            broadcast_func=broadcast_func,
        )
    except StartPredicateError as e:
        raise_status(HTTPStatus.PRECONDITION_FAILED, str(e))

    return {"id": process_id}


@router.put(
    "/{process_id}/resume",
    response_model=None,
    status_code=HTTPStatus.NO_CONTENT,
    dependencies=[Depends(check_global_lock, use_cache=False)],
    tags=[AGENT_EXPOSED_TAG],
    operation_id="resume_workflow_process",
    openapi_extra=IDEMPOTENT_WRITE_TOOL,
)
async def resume_process_endpoint(
    process_id: UUID,
    request: Request,
    json_data: JSON = Body(...),
    user: str = Depends(user_name),
    user_model: OIDCUserModel | None = Depends(authenticate),
) -> None:
    """Resume a SUSPENDED workflow process with the next page of form input.

    Provide the awaited input as ``json_data`` — fetch its schema from
    ``get_process_status`` for the suspended process.
    """
    process = await run_in_threadpool(_get_process, process_id)

    if denial := await resume_denial(process, user_model):
        raise_status(*denial)

    await broadcast_invalidate_status_counts_async()
    broadcast_func = api_broadcast_process_data(request)

    await run_in_threadpool(resume_process, process, user=user, user_inputs=json_data, broadcast_func=broadcast_func)


@router.post(
    "/{process_id}/callback/{token}",
    response_model=None,
    status_code=HTTPStatus.OK,
    dependencies=[Depends(check_global_lock, use_cache=False)],
)
async def continue_awaiting_process_endpoint(
    process_id: UUID,
    token: str,
    request: Request,
    json_data: State = Body(...),
) -> None:
    check_global_lock()

    process = await run_in_threadpool(_get_process, process_id)

    if process.last_status != ProcessStatus.AWAITING_CALLBACK:
        raise_status(HTTPStatus.CONFLICT, "This process is not in an awaiting state.")

    try:
        broadcast_func = api_broadcast_process_data(request)
        await run_in_threadpool(
            continue_awaiting_process, process, token=token, input_data=json_data, broadcast_func=broadcast_func
        )
    except AssertionError as e:
        raise_status(HTTPStatus.NOT_FOUND, str(e))
    except ValueError as e:
        raise_status(HTTPStatus.BAD_REQUEST, str(e))


@router.post(
    "/{process_id}/callback/{token}/progress",
    response_model=None,
    status_code=HTTPStatus.OK,
    dependencies=[Depends(check_global_lock, use_cache=False)],
)
async def update_progress_on_awaiting_process_endpoint(
    process_id: UUID,
    token: str,
    data: str | State = Body(...),
    session: AsyncSession = Depends(get_async_session),
) -> None:
    process = await get_process_async(process_id, session)

    if process.last_status != ProcessStatus.AWAITING_CALLBACK:
        raise_status(HTTPStatus.CONFLICT, "This process is not in an awaiting state.")

    try:
        await update_awaiting_process_progress_async(process, token=token, data=data, session=session)
    except AssertionError as exc:
        raise_status(HTTPStatus.NOT_FOUND, str(exc))


@router.put(
    "/resume-all", response_model=ProcessResumeAllSchema, dependencies=[Depends(check_global_lock, use_cache=False)]
)
async def resume_all_processes_endpoint(
    request: Request,
    user: str = Depends(user_name),
    user_model: OIDCUserModel | None = Depends(authenticate),
) -> dict[str, int]:
    """Retry all task processes in status Failed, Waiting, API Unavailable or Inconsistent Data.

    Processes the user is not authorized to retry (`retry_auth_callback` of the workflow) are skipped and reported
    as `skipped`. The retry is started in the background, returning status 200 and number of processes in message.
    When it is already running, refuse and return status 409 instead.
    """

    # Retrieve processes eligible for resuming
    stmt = (
        select(ProcessTable)
        .filter(ProcessTable.last_status.in_(BULK_RESUME_STATUSES))
        .filter(ProcessTable.is_task.is_(True))
    )
    candidates = await run_in_threadpool(lambda: db.session.scalars(stmt).all())
    authorized = await run_in_threadpool(
        lambda: {process.process_id: resume_snapshot(process) for process in candidates}
    )
    verdicts = [(process, await _may_resume(process, user_model)) for process in candidates]
    processes_to_resume = [process for process, may_resume in verdicts if may_resume]
    skipped = [process.process_id for process, may_resume in verdicts if not may_resume]

    broadcast_func = api_broadcast_process_data(request)
    if not await _async_resume_processes(processes_to_resume, user, authorized, broadcast_func=broadcast_func):
        raise_status(HTTPStatus.CONFLICT, "Another request to resume all processes is in progress")

    logger.info("Resuming all processes", count=len(processes_to_resume), skipped=len(skipped))
    if skipped:
        logger.warning("Skipped processes the user is not authorized to resume", user=user, process_ids=skipped)

    return {"count": len(processes_to_resume), "skipped": len(skipped)}


@router.put(
    "/{process_id}/abort",
    response_model=None,
    status_code=HTTPStatus.NO_CONTENT,
    tags=[AGENT_EXPOSED_TAG],
    operation_id="abort_workflow_process",
    openapi_extra=DESTRUCTIVE_TOOL,
)
async def abort_process_endpoint(
    process_id: UUID,
    request: Request,
    user: str = Depends(user_name),
) -> None:
    """Abort a running workflow process. This is irreversible."""
    process = await run_in_threadpool(_get_process, process_id)
    if error := _abort_error(process):
        raise_status(HTTPStatus.CONFLICT, error)

    broadcast_func = api_broadcast_process_data(request)
    try:
        await run_in_threadpool(abort_process, process, user, broadcast_func=broadcast_func)
        await broadcast_invalidate_status_counts_async()
        return
    except Exception as e:
        raise_status(HTTPStatus.INTERNAL_SERVER_ERROR, str(e))


async def _index_processes(process_id: UUID) -> AsyncGenerator[None, Any]:
    yield
    await run_in_threadpool(run_indexing_for_entity, EntityType.PROCESS, str(process_id))


@router.patch(
    "/{process_id}",
    response_model=ProcessSchema,
    status_code=HTTPStatus.OK,
    dependencies=[Depends(_index_processes)],
)
async def update_process(
    process_id: UUID, data: ProcessPatchSchema = Body(...), session: AsyncSession = Depends(get_async_session)
) -> ProcessTable:
    process = await get_process_async(
        process_id,
        session,
        options=[
            joinedload(ProcessTable.process_subscriptions)
            .joinedload(ProcessSubscriptionTable.subscription)
            .options(
                joinedload(SubscriptionTable.product),
                selectinload(SubscriptionTable.customer_descriptions),
            ),
        ],
    )
    if not process:
        raise_status(HTTPStatus.NOT_FOUND, f"Process id {process_id} not found")

    return await _patch_process(data, process, session)


async def _patch_process(data: ProcessPatchSchema, process: ProcessTable, session: AsyncSession) -> ProcessTable:
    updated_properties = data.model_dump(exclude_unset=True)  # `None` is allowed, but must be explicitly set

    for field, value in updated_properties.items():
        setattr(process, field, value)

    await session.commit()
    return process


@router.get(
    "/status-counts",
    response_model=ProcessStatusCounts,
    tags=[AGENT_EXPOSED_TAG],
    operation_id="get_process_status_counts",
    openapi_extra=READONLY_TOOL,
)
async def status_counts(session: AsyncSession = Depends(get_async_session)) -> ProcessStatusCounts:
    """Get aggregate counts of processes and tasks grouped by status.

    Cheap dashboard-style summary; use before listing to gauge system state.
    """

    stmt = (
        select(ProcessTable)
        .with_only_columns(ProcessTable.is_task, ProcessTable.last_status, count(ProcessTable.last_status))
        .group_by(ProcessTable.is_task, ProcessTable.last_status)
    )
    result = await session.execute(stmt)
    rows = result.all()
    return ProcessStatusCounts(
        process_counts={status: num_processes for is_task, status, num_processes in rows if not is_task},
        task_counts={status: num_processes for is_task, status, num_processes in rows if is_task},
    )


@router.get("/{process_id}", response_model=ProcessSchema)
async def show(process_id: UUID) -> dict[str, Any]:
    process = await run_in_threadpool(_get_process, process_id)
    p = load_process(process)

    return enrich_process(process, p)


def handle_process_error(message: str, **kwargs: Any) -> None:
    logger.debug(message, **kwargs)
    raise_status(HTTPStatus.BAD_REQUEST, message)


@trace
def _calculate_processes_crc32_checksum(results: list[ProcessTable]) -> int:
    """Calculate a CRC32 checksum of all the process id's and last_modified_at dates in order."""
    checksum = 0
    for p in results:
        checksum = zlib.crc32(p.process_id.bytes, checksum)
        last_modified_as_bytes = struct.pack("d", p.last_modified_at.timestamp())
        checksum = zlib.crc32(last_modified_as_bytes, checksum)
    return checksum


@router.get("/", response_model=list[ProcessSchema])
async def processes_filterable(  # noqa: C901
    response: Response,
    range: str | None = None,
    sort: str | None = None,
    filter: str | None = None,
    if_none_match: str | None = Header(None),
    session: AsyncSession = Depends(get_async_session),
) -> list[dict[str, Any]]:
    _range: list[int] | None = list(map(int, range.split(","))) if range else None
    _sort: list[str] | None = sort.split(",") if sort else None
    _filter: list[str] | None = filter.split(",") if filter else None

    # the joinedload on ProcessSubscriptionTable.subscription via ProcessBaseSchema.process_subscriptions prevents a query for every subscription later.
    processes: Select | CompoundSelect
    processes = select(ProcessTable).options(
        joinedload(ProcessTable.workflow),
        joinedload(ProcessTable.process_subscriptions)
        .joinedload(ProcessSubscriptionTable.subscription)
        .joinedload(SubscriptionTable.product),
    )

    if _filter is not None:
        if len(_filter) == 0 or (len(_filter) % 2) > 0:
            raise_status(HTTPStatus.BAD_REQUEST, "Invalid number of filter arguments")

        pydantic_filters = [Filter(field=field, value=value) for field, value in chunked(_filter, 2)]
        processes = filter_processes(processes, pydantic_filters, handle_process_error)

    if _sort is not None and len(_sort) >= 2:
        pydantic_sorting = [Sort(field=field, order=SortOrder[value.upper()]) for field, value in chunked(_sort, 2)]
        processes = sort_processes(processes, pydantic_sorting, handle_process_error)

    processes = await add_response_range(processes, _range, response, session, unit="processes")

    result = await session.scalars(processes)
    results = list(result.unique())

    # Calculate a CRC32 checksum of all the process id's and last_modified_at dates in order as entity tag
    checksum = _calculate_processes_crc32_checksum(results)

    entity_tag = hex(checksum)
    response.headers["ETag"] = f'W/"{entity_tag}"'

    # When the If-None-Match header contains the same CRC we can be sure that the resource has not changed,
    # so we can skip serialization at the backend and rerendering at the frontend.
    if if_none_match == entity_tag:
        raise CacheHit(HTTPStatus.NOT_MODIFIED, headers=dict(response.headers))

    return [enrich_process(p) for p in results]


ws_router = APIRouter()

if app_settings.ENABLE_WEBSOCKETS:

    @ws_router.websocket("/all/")
    async def websocket_process_list(websocket: WebSocket, token: str) -> None:
        error = await websocket_manager.authorize(websocket, token)

        await websocket.accept()
        if error:
            await websocket_manager.disconnect(websocket, reason=error)
            return

        channel = WS_CHANNELS.ALL_PROCESSES
        await websocket_manager.connect(websocket, channel)
