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

"""Module that implements subscription related API endpoints."""

import itertools
from collections.abc import Awaitable, Callable
from functools import partial
from http import HTTPStatus
from operator import attrgetter
from typing import Any
from uuid import UUID

import structlog
from fastapi import Body, Depends
from fastapi.routing import APIRouter
from more_itertools import map_reduce, unique_everseen
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, defer, joinedload
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.api.api_v1.endpoints.processes import check_global_lock, user_name
from orchestrator.core.api.error_handling import raise_status
from orchestrator.core.api.helpers import add_response_range, add_subscription_search_query_filter
from orchestrator.core.db import (
    ProcessSubscriptionTable,
    ProcessTable,
    ProductTable,
    SubscriptionMetadataTable,
    SubscriptionTable,
    WorkflowTable,
    db,
    get_async_session,
)
from orchestrator.core.mcp.server import AGENT_EXPOSED_TAG, READONLY_TOOL
from orchestrator.core.schemas import (
    SubscriptionBulkAction,
    SubscriptionBulkItemResult,
    SubscriptionBulkResultSchema,
    SubscriptionBulkSchema,
    SubscriptionWorkflowListsSchema,
)
from orchestrator.core.schemas.subscription import SubscriptionDomainModelSchema, SubscriptionWithMetadata
from orchestrator.core.search.core.types import EntityType
from orchestrator.core.search.indexing.hooks import reindex_entity
from orchestrator.core.security import authenticate
from orchestrator.core.services.process_broadcast_thread import api_broadcast_process_data
from orchestrator.core.services.processes import start_process
from orchestrator.core.services.subscriptions import (
    format_extended_domain_model,
    format_special_types,
    get_subscription_async,
    subscription_workflows,
)
from orchestrator.core.settings import app_settings
from orchestrator.core.targets import Target
from orchestrator.core.utils.auth import AuthContext
from orchestrator.core.utils.errors import DBInternalError
from orchestrator.core.utils.get_subscription_dict import get_subscription_dict
from orchestrator.core.websocket import broadcast_invalidate_status_counts_async, invalidate_subscription_cache
from orchestrator.core.workflow import ProcessStatus
from orchestrator.core.workflows import get_workflow

router = APIRouter()

logger = structlog.get_logger(__name__)

MODIFY_NOTE = "modify_note"


async def _apply_auth_reason(workflow_dict: dict[str, Any], current_user: OIDCUserModel | None) -> None:
    """Stamp ``workflow_dict`` with an insufficient-permissions reason when the user cannot run it."""
    workflow = get_workflow(workflow_dict["name"])
    if workflow is None:
        return

    context = AuthContext(user=current_user, workflow=workflow, action="start_workflow")
    if (
        "reason" not in workflow_dict  # There isn't already a reason why this workflow cannot run
        and not await workflow.authorize_callback(context)  # and the current user isn't allowed to run it
    ):
        workflow_dict["reason"] = "subscription.insufficient_workflow_permissions"


async def _authorized_subscription_workflows(
    subscription: SubscriptionTable, current_user: OIDCUserModel | None
) -> dict[str, list[dict[str, list[Any] | str]]]:
    subscription_workflows_dict = await run_in_threadpool(subscription_workflows, subscription)

    # Canonical uppercase keys only: the deprecated lowercase keys alias these same lists.
    all_workflow_dicts = itertools.chain.from_iterable(
        subscription_workflows_dict[target] for target in Target.values()
    )
    for workflow_dict in all_workflow_dicts:
        await _apply_auth_reason(workflow_dict, current_user)

    return subscription_workflows_dict


@router.get(
    "/domain-model/{subscription_id}",
    response_model=SubscriptionDomainModelSchema | None,
    tags=[AGENT_EXPOSED_TAG],
    operation_id="get_subscription_domain_model",
    openapi_extra=READONLY_TOOL,
)
async def subscription_details_by_id_with_domain_model(
    request: Request, subscription_id: UUID, response: Response, filter_owner_relations: bool = True
) -> dict[str, Any] | None:
    """Get a subscription's full domain model: the nested product-block tree and relations.

    May be large: returns the entire instantiated product-block tree. Prefer
    ``resolve_entity`` for a flat header; use this only when the full
    tree is required.
    """

    def _build_response(model: dict, etag: str) -> dict[str, Any] | None:
        if etag == request.headers.get("If-None-Match"):
            response.status_code = HTTPStatus.NOT_MODIFIED
            return None
        response.headers["ETag"] = etag
        filtered = format_extended_domain_model(model, filter_owner_relations=filter_owner_relations)
        return format_special_types(filtered)

    try:
        subscription, etag = await get_subscription_dict(subscription_id)
        return _build_response(subscription, etag)
    except ValueError as e:
        if str(e) == f"Subscription with id: {subscription_id}, does not exist":
            raise_status(HTTPStatus.NOT_FOUND, f"Subscription with id: {subscription_id}, not found")
        else:
            raise_status(HTTPStatus.INTERNAL_SERVER_ERROR, str(e))


@router.get(
    "/search",
    response_model=list[SubscriptionWithMetadata],
)
async def subscriptions_search(
    response: Response,
    query: str,
    range: str | None = None,
    sort: str | None = None,
    session: AsyncSession = Depends(get_async_session),
) -> list[dict]:
    """Get subscriptions filtered based on a search query string.

    Args:
        response: Fastapi Response object
        query: The search query
        range: Range
        sort: Sort
        session: AsyncSession dependency

    Returns:
        List of subscriptions

    """
    range_ = list(map(int, range.split(","))) if range else None
    sort_ = sort.split(",") if sort else None
    logger.info("subscriptions_search() called", range=range_, sort=sort_)
    stmt = select(SubscriptionTable, SubscriptionMetadataTable.metadata_).join_from(
        SubscriptionTable, SubscriptionMetadataTable, isouter=True
    )

    stmt = stmt.join(SubscriptionTable.product).options(
        contains_eager(SubscriptionTable.product), defer(SubscriptionTable.product_id)
    )
    stmt = add_subscription_search_query_filter(stmt, query)
    stmt = await add_response_range(stmt, range_, response, session, unit="subscriptions")
    result = await session.execute(stmt)
    sequence = result.all()
    return [{**s.__dict__, "metadata": md} for s, md in sequence]


@router.get(
    "/workflows/{subscription_id}",
    response_model=SubscriptionWorkflowListsSchema,
    response_model_by_alias=True,
    response_model_exclude_none=True,
)
async def subscription_workflows_by_id(
    subscription_id: UUID,
    current_user: OIDCUserModel | None = Depends(authenticate),
    session: AsyncSession = Depends(get_async_session),
) -> dict[str, list[dict[str, list[Any] | str]]]:
    """List the workflows that can be started for a subscription, grouped by workflow target.

    Each target is returned twice: under its uppercase name (``CREATE``, ``MODIFY``,
    ``TERMINATE``, ``SYSTEM``, ``VALIDATE``, ``RECONCILE``) and under a **deprecated**
    lowercase alias (``create``, ``modify``, ...). Both keys hold the same workflows. The
    lowercase aliases are removed in 6.0.0; clients should read the uppercase keys.
    """
    subscription = await session.get(
        SubscriptionTable,
        subscription_id,
        options=[
            joinedload(SubscriptionTable.product),
            joinedload(SubscriptionTable.product).joinedload(ProductTable.workflows),
        ],
    )
    if not subscription:
        raise_status(HTTPStatus.NOT_FOUND)

    return await _authorized_subscription_workflows(subscription, current_user)


async def _failed_processes_by_subscription(
    subscription_ids: list[UUID], session: AsyncSession
) -> dict[UUID, list[str]]:
    """Map each subscription to the ids of its processes that are neither completed nor aborted."""
    if app_settings.DISABLE_INSYNC_CHECK:
        return {}

    stmt = (
        select(ProcessSubscriptionTable.subscription_id, ProcessSubscriptionTable.process_id)
        .join(ProcessTable)
        .filter(ProcessSubscriptionTable.subscription_id.in_(subscription_ids))
        .filter(~ProcessTable.is_task)
        .filter(ProcessTable.last_status.not_in((ProcessStatus.COMPLETED, ProcessStatus.ABORTED)))
    )
    rows = await session.execute(stmt)
    return dict(map_reduce(rows, keyfunc=attrgetter("subscription_id"), valuefunc=lambda row: str(row.process_id)))


async def _failed_processes(subscription_id: UUID, session: AsyncSession) -> list[str]:
    return (await _failed_processes_by_subscription([subscription_id], session)).get(subscription_id, [])


@router.put("/{subscription_id}/set_in_sync", response_model=None, status_code=HTTPStatus.OK)
async def subscription_set_in_sync(
    subscription_id: UUID,
    current_user: OIDCUserModel | None = Depends(authenticate),
    session: AsyncSession = Depends(get_async_session),
) -> None:
    try:
        subscription: SubscriptionTable = await get_subscription_async(subscription_id, session, for_update=True)
        if not subscription.insync:
            logger.info(
                "Subscription not in sync, trying to change..", subscription_id=subscription_id, user=current_user
            )
            failed_processes_list = await _failed_processes(subscription_id, session)
            if not failed_processes_list:
                subscription.insync = True
                await session.commit()
                await reindex_entity(EntityType.SUBSCRIPTION, subscription_id)
                logger.info("Subscription set in sync", user=current_user)
                await invalidate_subscription_cache(subscription.subscription_id)
            else:
                raise_status(
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    f"Subscription {subscription_id} has still failed processes with id's: {failed_processes_list}",
                )
        else:
            logger.info("Subscription already in sync")
    except ValueError as e:
        raise_status(HTTPStatus.NOT_FOUND, str(e))
    except DBInternalError:
        raise_status(HTTPStatus.INTERNAL_SERVER_ERROR)


async def _actionable_subscriptions(subscription_ids: list[UUID]) -> dict[UUID, SubscriptionTable]:
    """Return the requested subscriptions in request order, without duplicates.

    Raises:
        HTTPException: 404 when a subscription is unknown.
    """
    unique_ids = list(unique_everseen(subscription_ids))
    stmt = (
        select(SubscriptionTable)
        .where(SubscriptionTable.subscription_id.in_(unique_ids))
        .options(joinedload(SubscriptionTable.product).selectinload(ProductTable.workflows))
    )
    found = {s.subscription_id: s for s in await run_in_threadpool(lambda: db.session.scalars(stmt).all())}
    if unknown := [sid for sid in unique_ids if sid not in found]:
        raise_status(HTTPStatus.NOT_FOUND, f"Subscriptions not found: {', '.join(map(str, unknown))}")
    return {sid: found[sid] for sid in unique_ids}


async def _refresh_subscriptions(subscription_ids: list[UUID]) -> None:
    """Re-index changed subscriptions (note and insync are part of the search index) and invalidate their caches."""
    for subscription_id in subscription_ids:
        try:
            await reindex_entity(EntityType.SUBSCRIPTION, subscription_id)
            await invalidate_subscription_cache(subscription_id, invalidate_all=False)
        except Exception:  # noqa: S110
            # The change is already committed: never fail the request on indexing or cache errors, not even when
            # llm_settings.SEARCH_INDEXING_STRICT is set. Indexing failures are logged by reindex_entity.
            pass


async def _startable_workflows(
    subscription: SubscriptionTable,
    wanted: Callable[[WorkflowTable], bool],
    label: str,
    user_model: OIDCUserModel | None,
) -> tuple[list[str], str | None]:
    """Return the names of the `wanted` workflows of the product that the user may start, or why there are none."""
    workflows = {w.name: get_workflow(w.name) for w in subscription.product.workflows if wanted(w)}
    registered = {name: workflow for name, workflow in workflows.items() if workflow is not None}
    if not registered:
        return [], f"No {label} workflow for product '{subscription.product.name}'"

    for name, workflow in registered.items():
        context = AuthContext(user=user_model, workflow=workflow, action="start_workflow")
        if not await workflow.authorize_callback(context):
            return [], f"User is not authorized to start '{name}' workflow"
    return list(registered), None


def _start_workflow(
    subscription_id: UUID, workflow_name: str, pages: list[dict[str, Any]], start: Callable[..., UUID]
) -> UUID | Exception:
    """Start one workflow for the subscription and return its process id, or the error when it fails to start.

    The subscription id is the first form page, `pages` are the pages that follow it.
    """
    try:
        return start(workflow_name, [{"subscription_id": str(subscription_id)}, *pages])
    except Exception as e:
        logger.exception("Bulk workflow start failed", subscription_id=subscription_id, workflow=workflow_name)
        return e


def _start_workflows(
    subscription_id: UUID, workflow_names: list[str], pages: list[dict[str, Any]], start: Callable[..., UUID]
) -> SubscriptionBulkItemResult:
    """Start every workflow for the subscription; failures are reported on the item instead of raised."""
    outcomes = [_start_workflow(subscription_id, name, pages, start) for name in workflow_names]
    process_ids = [outcome for outcome in outcomes if isinstance(outcome, UUID)]
    errors = [str(outcome) for outcome in outcomes if isinstance(outcome, Exception)]
    return SubscriptionBulkItemResult(
        subscription_id=subscription_id, success=not errors, error="; ".join(errors) or None, process_ids=process_ids
    )


async def _bulk_start_workflows(
    request: Request,
    subscriptions: dict[UUID, SubscriptionTable],
    wanted: Callable[[WorkflowTable], bool],
    label: str,
    user: str,
    user_model: OIDCUserModel | None,
    pages: list[dict[str, Any]] | None = None,
) -> list[SubscriptionBulkItemResult]:
    await run_in_threadpool(check_global_lock)

    startable = {sid: await _startable_workflows(sub, wanted, label, user_model) for sid, sub in subscriptions.items()}
    start = partial(start_process, user=user, user_model=user_model, broadcast_func=api_broadcast_process_data(request))

    def start_item(sid: UUID, names: list[str], error: str | None) -> SubscriptionBulkItemResult:
        if error is not None:
            return SubscriptionBulkItemResult(subscription_id=sid, success=False, error=error)
        return _start_workflows(sid, names, pages or [], start)

    def run() -> list[SubscriptionBulkItemResult]:
        return [start_item(sid, names, error) for sid, (names, error) in startable.items()]

    results = await run_in_threadpool(run)
    await broadcast_invalidate_status_counts_async()
    return results


async def _bulk_set_note(
    note: str | None, start_workflows: Callable[..., Awaitable[list[SubscriptionBulkItemResult]]]
) -> list[SubscriptionBulkItemResult]:
    """Set the note of the subscriptions by starting the `modify_note` workflow for each of them."""
    # The form does not accept `None`, so clearing the note means an empty one
    return await start_workflows(lambda w: w.name == MODIFY_NOTE, MODIFY_NOTE, pages=[{"note": note or ""}])


async def _bulk_set_in_sync(
    subscriptions: dict[UUID, SubscriptionTable], session: AsyncSession
) -> list[SubscriptionBulkItemResult]:
    failed = await _failed_processes_by_subscription(list(subscriptions), session)
    to_sync = [sid for sid, sub in subscriptions.items() if not sub.insync and sid not in failed]
    if to_sync:
        stmt = update(SubscriptionTable).where(SubscriptionTable.subscription_id.in_(to_sync)).values(insync=True)
        await session.execute(stmt)
        await session.commit()
        await _refresh_subscriptions(to_sync)

    return [
        SubscriptionBulkItemResult(
            subscription_id=sid,
            success=sid not in failed,
            error=f"Subscription has still failed processes with id's: {failed[sid]}" if sid in failed else None,
        )
        for sid in subscriptions
    ]


@router.post("/bulk", response_model=SubscriptionBulkResultSchema)
async def bulk_subscription_action(
    request: Request,
    data: SubscriptionBulkSchema = Body(...),
    user: str = Depends(user_name),
    user_model: OIDCUserModel | None = Depends(authenticate),
    session: AsyncSession = Depends(get_async_session),
) -> SubscriptionBulkResultSchema:
    """Apply one action to many subscriptions.

    The whole request is rejected when a subscription is unknown (404). Per action:

    - `set_in_sync`: skips subscriptions that still have failed processes and reports them per item.
    - `note`: starts the `modify_note` workflow.
    - `validate`: starts every validate workflow of the product of each subscription.
    - `reconcile`: starts every reconcile workflow of the product of each subscription.

    A product without such a workflow, an unauthorized user or a failing start is reported per item. The ids of the
    started processes are returned per subscription.
    """
    subscriptions = await _actionable_subscriptions(data.subscription_ids)

    start_workflows = partial(_bulk_start_workflows, request, subscriptions, user=user, user_model=user_model)
    match data.action:
        case SubscriptionBulkAction.NOTE:
            results = await _bulk_set_note(data.note, start_workflows)
        case SubscriptionBulkAction.SET_IN_SYNC:
            results = await _bulk_set_in_sync(subscriptions, session)
        case SubscriptionBulkAction.VALIDATE:
            results = await start_workflows(lambda w: w.target == Target.VALIDATE, "validate")
        case SubscriptionBulkAction.RECONCILE:
            results = await start_workflows(lambda w: w.target == Target.RECONCILE, "reconcile")

    count = sum(result.success for result in results)
    return SubscriptionBulkResultSchema(action=data.action, count=count, results=results)
