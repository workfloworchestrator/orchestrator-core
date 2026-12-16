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

"""REST endpoints designed as LLM tools.

These routes exist alongside the standard REST API (`/api/processes`,
`/api/subscriptions`, etc.) but are created specifically for LLM agent
consumption.

Every route is tagged ``AGENT_EXPOSED_TAG`` so ``orchestrator.core.mcp.server``
auto-generates them as MCP tools alongside the action endpoints in
``processes.py`` and ``products.py``. The route ``operation_id`` becomes the
MCP tool name. Each route also declares its ``ToolAnnotations`` via
``openapi_extra`` (the ``READONLY_TOOL`` constant — all these are read-only).

Why these are curated rather than auto-generated from the existing REST API:

* ``list_workflows`` —> no list route exists on ``/workflows`` (only
  ``/{id}`` and PATCH).
* ``get_workflow_form`` —> multi-page form pagination has stateful semantics
  (page N's schema depends on inputs from pages 0..N-1) that don't map to a
  single REST resource.
* ``get_subscription_available_workflows`` —> the equivalent REST route
  (``/subscriptions/workflows/{id}``) is deprecated and returns a richer
  schema.
* ``get_process_status`` —> REST ``GET /processes/{id}`` returns the full
  enriched payload including step history; this curated subset keeps the
  LLM context budget reasonable.
* ``list_recent_processes`` —> REST ``GET /processes/?filter=k,v,k,v`` uses
  a flat positional filter syntax that LLMs handle poorly; this exposes
  named kwargs.
* ``list_subscriptions`` —> no list route exists on ``/subscriptions``
  (browsing lives in GraphQL) and ``search`` deliberately refuses to
  enumerate without criteria; this gives agents a deterministic listing.
"""

from collections.abc import Mapping, Sequence
from http import HTTPStatus
from typing import Any
from uuid import UUID

import structlog
from fastapi import Request
from fastapi.param_functions import Body, Depends
from fastapi.routing import APIRouter
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, raiseload
from starlette.concurrency import run_in_threadpool

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.api.error_handling import raise_status
from orchestrator.core.api.start_checks import get_workflow_authorized
from orchestrator.core.db import (
    ProcessSubscriptionTable,
    ProcessTable,
    ProductTable,
    SubscriptionTable,
    WorkflowTable,
    get_async_session,
)
from orchestrator.core.mcp.server import AGENT_EXPOSED_TAG, READONLY_TOOL
from orchestrator.core.schemas.mcp_search import (
    AggregateToolRequest,
    AggregateToolResponse,
    DiscoverFilterPathsRequest,
    ExportQueryRequest,
    ExportQueryResponse,
    FieldPathDiscovery,
    ResolveEntityRequest,
    ResolveEntityResponse,
    SearchToolRequest,
    SearchToolResponse,
    SearchToolResultItem,
)
from orchestrator.core.schemas.mcp_tools import (
    FormFieldOption,
    GetWorkflowFormOptionsRequest,
    GetWorkflowFormRequest,
    ListRecentProcessesRequest,
    ListSubscriptionsRequest,
    ListSubscriptionsResponse,
    ListWorkflowsRequest,
    ProcessIdRequest,
    ProcessStatusResponse,
    ProcessSummary,
    ProductSummary,
    SubscriptionDetails,
    SubscriptionIdRequest,
    SubscriptionSummary,
    WorkflowFormOptions,
    WorkflowFormPage,
)
from orchestrator.core.schemas.workflow import (
    DEPRECATED_TARGET_FIELDS,
    SubscriptionWorkflowListsSchema,
    WorkflowSchema,
)
from orchestrator.core.search.aggregations import FieldAggregation
from orchestrator.core.search.core.exceptions import QueryStateNotFoundError
from orchestrator.core.search.core.types import EntityType, FilterOp
from orchestrator.core.search.entity_lookup import IdForm, _classify_id, resolve_entity_id_prefix
from orchestrator.core.search.fallback import execute_search_with_fallback
from orchestrator.core.search.filters.definitions import generate_definitions
from orchestrator.core.search.query import QueryState, engine
from orchestrator.core.search.query.builder import build_paths_query, process_path_rows
from orchestrator.core.search.query.queries import AggregateQuery, CountQuery, SelectQuery
from orchestrator.core.search.query.validation import (
    validate_aggregation_field,
    validate_filter_tree,
    validate_grouping_fields,
    validate_order_by_fields,
    validate_temporal_grouping_field,
)
from orchestrator.core.security import authenticate
from orchestrator.core.services.forms import (
    Fetch,
    judge_submitted,
    options_of,
    own_api,
    sourced_fields,
    walk,
    write_options,
)
from orchestrator.core.services.processes import get_process_async, load_process
from orchestrator.core.services.subscriptions import get_subscription_async, subscription_workflows
from orchestrator.core.services.translations import form_field_labels, label_schema
from orchestrator.core.services.workflows import get_workflows_async
from orchestrator.core.utils.enrich_process import enrich_process
from orchestrator.core.utils.errors import DBInternalError
from pydantic_forms.core import Complete, FormFieldError, NextPage, Rejected, form_errors, page_schema
from pydantic_forms.types import InputForm
from pydantic_forms.utils.schema import DEPENDS_ON, OPTIONS_SOURCE

logger = structlog.get_logger(__name__)

_PREFIX_MATCH_LIMIT = 10

router = APIRouter()


@router.post(
    "/list_workflows",
    response_model=list[WorkflowSchema],
    tags=[AGENT_EXPOSED_TAG],
    operation_id="list_workflows",
    openapi_extra=READONLY_TOOL,
)
async def list_workflows_endpoint(
    params: ListWorkflowsRequest = Body(default_factory=ListWorkflowsRequest),
    session: AsyncSession = Depends(get_async_session),
) -> list[WorkflowSchema]:
    """List all registered workflows in the orchestrator.

    Use this to discover what workflows are available before starting one. Without arguments it lists
    everything, tasks included; may return many rows, so pass ``target``/``is_task`` to narrow.
    """
    filters: dict[str, Any] = {}
    if params.target is not None:
        filters["target"] = params.target.upper()
    if params.is_task is not None:
        filters["is_task"] = params.is_task
    return await get_workflows_async(session, filters=filters or None, include_steps=False)


@router.post(
    "/get_workflow_form",
    response_model=WorkflowFormPage,
    tags=[AGENT_EXPOSED_TAG],
    operation_id="get_workflow_form",
    openapi_extra=READONLY_TOOL,
)
async def get_workflow_form_endpoint(
    params: GetWorkflowFormRequest,
    request: Request,
    user_model: OIDCUserModel | None = Depends(authenticate),
) -> WorkflowFormPage:
    """Get a workflow's input form page by page, each page as a JSON Schema to fill.

    Forms are multi-page and a later page depends on the answers before it, so walk them: call with the
    pages filled so far in ``page_inputs`` (``[]`` first) until ``status`` is ``"complete"``, then call
    ``create_workflow`` with the same ``page_inputs``. Each result is one page; its ``schema`` is standard
    JSON Schema with every reference inlined, so ``properties`` and ``required`` say what to submit. A
    property with ``readOnly: true`` is shown to a person and takes no value: submit nothing for it. ``enum``
    lists the values a property takes; where a value has a label, ``options`` maps value to label: submit
    the value. ``format: "accept"`` is a confirmation: submit ``"ACCEPTED"``. A nullable property is an
    ``anyOf`` with ``{"type": "null"}``. A property with ``optionsSource`` has a list of options too long for
    the schema, or one that depends on another field of the page: find its value with
    ``get_workflow_form_options`` and submit one it returned, anything else is rejected. ``labels`` then says
    how the values of the page just accepted are shown to a person.

    A page that does not validate is a tool error, or with ``verdict="result"`` a result with
    ``status: "rejected"``, ``errors`` (``loc``, ``msg``, ``type``) naming the values to fix, and that page's
    ``schema``: resubmit the page corrected. ``create_workflow`` validates the pages again.

    A property's ``title`` and ``description`` are the field's label and help text as the frontend shows them,
    from core's form translations in ``language`` (default ``en-GB``); a field without one keeps the schema's
    own title.
    """
    wf = await get_workflow_authorized(params.workflow_key, user_model)
    user_inputs = params.page_inputs or []
    fetch = own_api(request)

    async def page(
        model: InputForm, index: int, errors: Sequence[FormFieldError] = (), **more: Any
    ) -> WorkflowFormPage:
        return await _form_page(model, index, errors, fetch=fetch, language=params.language, **more)

    before, strangers, labels = await judge_submitted(wf, params.workflow_key, user_inputs, fetch)
    if before is not None and strangers:
        if params.verdict == "error":
            raise_status(HTTPStatus.BAD_REQUEST, "; ".join(f"{e.loc[0]}: {e.msg}" for e in strangers))
        return await page(before.model, before.index, strangers, values=user_inputs[-1])
    match await walk(wf, params.workflow_key, user_inputs):
        case Complete():
            return WorkflowFormPage(page=len(user_inputs), complete=True, status="complete", labels=labels)
        case NextPage(model=model, index=index):
            return await page(model, index, labels=labels)
        case Rejected(model=model, index=index, error=error):
            if params.verdict == "error":
                raise error
            return await page(model, index, form_errors(error), values=user_inputs[index])


async def _form_page(
    model: InputForm,
    index: int,
    errors: Sequence[FormFieldError] = (),
    *,
    fetch: Fetch,
    language: str,
    values: Mapping[str, Any] | None = None,
    labels: Mapping[str, Any] | None = None,
) -> WorkflowFormPage:
    """One page of the walk: its schema as one self-contained document, labelled as the frontend shows it, and the verdict when it was rejected.

    A short sourced list is written into the schema as a choice; ``values`` are the page's own, where a
    source depends on one.
    """
    title = model.model_config.get("title")
    schema = label_schema(page_schema(model, inline_refs=True), form_field_labels(language))
    return WorkflowFormPage(
        page=index,
        complete=False,
        status="rejected" if errors else "next",
        title=None if title in (None, "unknown") else title,  # "unknown" is pydantic-forms' placeholder
        schema=await write_options(schema, values or {}, fetch),
        errors=list(errors),
        labels=dict(labels or {}),
    )


@router.post(
    "/get_workflow_form_options",
    response_model=WorkflowFormOptions,
    tags=[AGENT_EXPOSED_TAG],
    operation_id="get_workflow_form_options",
    openapi_extra=READONLY_TOOL,
)
async def get_workflow_form_options_endpoint(
    params: GetWorkflowFormOptionsRequest,
    request: Request,
    user_model: OIDCUserModel | None = Depends(authenticate),
) -> WorkflowFormOptions:
    """Find the options of a form field whose page schema carries ``optionsSource`` instead of a list.

    Such a field's list is too long for the schema, or depends on another field of the page. Pass the pages
    filled before the field's page in ``page_inputs`` (as for ``get_workflow_form``) and the field's name; for
    a field that depends on another field of its page, pass that field's value in ``page_values``. A list of
    at most ``limit`` options comes back whole: pick the one meant. A longer list is narrowed to the options
    that fit the words in ``search``. Submit the ``value`` of an option; its ``label`` is what a person
    reads. Only a value among the field's options is accepted for it.
    """
    wf = await get_workflow_authorized(params.workflow_key, user_model)
    outcome = await walk(wf, params.workflow_key, params.page_inputs or [])
    if not isinstance(outcome, NextPage):
        raise_status(HTTPStatus.BAD_REQUEST, "page_inputs must be the accepted pages before the field's page")
    schema = page_schema(outcome.model, inline_refs=True)
    if (node := sourced_fields(schema).get(params.field)) is None:
        raise_status(
            HTTPStatus.BAD_REQUEST,
            f"Field '{params.field}' has no options source on this page: its options, if any, are in the page schema",
        )
    source = node[OPTIONS_SOURCE]
    try:
        options = await options_of(source, params.page_values, own_api(request), params.search, params.limit)
    except Exception as exc:
        raise_status(HTTPStatus.BAD_GATEWAY, f"The options of '{params.field}' could not be read: {exc}")
    if options is None:
        needs = ", ".join(source.get(DEPENDS_ON) or {})
        raise_status(
            HTTPStatus.BAD_REQUEST, f"The options of '{params.field}' depend on {needs}: pass it in page_values"
        )
    return WorkflowFormOptions(
        field=params.field,
        options=[FormFieldOption(value=option.value, label=option.label) for option in options[: params.limit]],
        total=len(options),
    )


@router.post(
    "/get_subscription_available_workflows",
    response_model=SubscriptionWorkflowListsSchema,
    # Agents get the canonical uppercase targets only; the deprecated lowercase aliases would
    # double the payload for no gain (removed in 6.0.0).
    response_model_exclude=set(DEPRECATED_TARGET_FIELDS),
    tags=[AGENT_EXPOSED_TAG],
    operation_id="get_subscription_available_workflows",
    openapi_extra=READONLY_TOOL,
)
async def get_subscription_available_workflows_endpoint(
    params: SubscriptionIdRequest, session: AsyncSession = Depends(get_async_session)
) -> SubscriptionWorkflowListsSchema:
    """Get workflows available for a specific subscription.

    Shows which workflows can be run on this subscription and why some may be
    blocked (e.g. subscription not in sync, wrong lifecycle state). Workflows
    are grouped by target (CREATE, MODIFY, TERMINATE, etc.); blocked
    entries carry a ``reason`` field.
    """
    try:
        subscription: SubscriptionTable = await get_subscription_async(
            UUID(params.subscription_id),
            session,
            options=[joinedload(SubscriptionTable.product).joinedload(ProductTable.workflows)],
        )
    except ValueError as exc:
        raise_status(HTTPStatus.NOT_FOUND, f"Subscription not found: {exc}")
    except DBInternalError:
        raise_status(HTTPStatus.INTERNAL_SERVER_ERROR)
    workflows = await run_in_threadpool(subscription_workflows, subscription)
    return SubscriptionWorkflowListsSchema.model_validate(workflows)


@router.post(
    "/get_process_status",
    response_model=ProcessStatusResponse,
    tags=[AGENT_EXPOSED_TAG],
    operation_id="get_process_status",
    openapi_extra=READONLY_TOOL,
)
async def get_process_status_endpoint(
    params: ProcessIdRequest, session: AsyncSession = Depends(get_async_session)
) -> ProcessStatusResponse:
    """Get the current status and details of a workflow process.

    If the process is SUSPENDED, the response includes the form schema for the
    input needed to resume it.
    """
    process = await get_process_async(
        UUID(params.process_id),
        session,
        options=[
            joinedload(ProcessTable.process_subscriptions)
            .joinedload(ProcessSubscriptionTable.subscription)
            .joinedload(SubscriptionTable.product),
        ],
    )
    pstat = load_process(process)
    enriched = enrich_process(process, pstat)
    return ProcessStatusResponse(
        process_id=process.process_id,
        workflow_name=process.workflow.name if process.workflow else None,
        last_status=process.last_status,
        last_step=process.last_step,
        started_at=process.started_at,
        last_modified_at=process.last_modified_at,
        created_by=process.created_by,
        is_task=process.is_task,
        failed_reason=process.failed_reason,
        traceback=process.traceback,
        form=enriched.get("form"),
        current_state=enriched.get("current_state"),
    )


@router.post(
    "/list_recent_processes",
    response_model=list[ProcessSummary],
    tags=[AGENT_EXPOSED_TAG],
    operation_id="list_recent_processes",
    openapi_extra=READONLY_TOOL,
)
async def list_recent_processes_endpoint(
    params: ListRecentProcessesRequest, session: AsyncSession = Depends(get_async_session)
) -> list[ProcessSummary]:
    """List recent workflow processes, optionally filtered by status or workflow.

    May return many rows; pass ``status``/``workflow_name`` or a smaller ``limit`` to narrow.
    """
    stmt = (
        select(ProcessTable)
        .options(joinedload(ProcessTable.workflow), raiseload("*"))
        .order_by(ProcessTable.started_at.desc())
        .limit(params.limit)
    )
    if params.status is not None:
        stmt = stmt.where(ProcessTable.last_status == params.status)
    if params.is_task is not None:
        stmt = stmt.where(ProcessTable.is_task.is_(params.is_task))
    if params.workflow_name is not None:
        stmt = stmt.join(WorkflowTable).where(WorkflowTable.name == params.workflow_name)

    result = await session.scalars(stmt)
    processes = result.unique().all()
    return [
        ProcessSummary(
            process_id=p.process_id,
            workflow_name=p.workflow.name if p.workflow else None,
            last_status=p.last_status,
            last_step=p.last_step,
            started_at=p.started_at,
            last_modified_at=p.last_modified_at,
            created_by=p.created_by,
            is_task=p.is_task,
        )
        for p in processes
    ]


@router.post(
    "/list_subscriptions",
    response_model=ListSubscriptionsResponse,
    tags=[AGENT_EXPOSED_TAG],
    operation_id="list_subscriptions",
    openapi_extra=READONLY_TOOL,
)
async def list_subscriptions_endpoint(
    params: ListSubscriptionsRequest, session: AsyncSession = Depends(get_async_session)
) -> ListSubscriptionsResponse:
    """List the newest subscriptions, at most 20.

    Returns flat summary rows without product blocks; use
    get_subscription_domain_model for one subscription's full data. When
    ``has_more`` is true the listing is truncated; use ``search`` to find
    or filter subscriptions instead of listing further.
    """
    stmt = (
        select(SubscriptionTable)
        .options(joinedload(SubscriptionTable.product), raiseload("*"))
        # NULL start_date means not yet provisioned, i.e. the newest lifecycle stage.
        .order_by(SubscriptionTable.start_date.desc().nulls_first(), SubscriptionTable.subscription_id)
        .limit(params.limit + 1)
    )
    result = await session.scalars(stmt)
    rows = result.unique().all()
    return ListSubscriptionsResponse(
        subscriptions=[
            SubscriptionSummary(
                subscription_id=s.subscription_id,
                description=s.description,
                status=s.status,
                insync=s.insync,
                product_name=s.product.name,
                customer_id=s.customer_id,
                start_date=s.start_date,
                end_date=s.end_date,
            )
            for s in rows[: params.limit]
        ],
        has_more=len(rows) > params.limit,
    )


async def _subscription_details(session: AsyncSession, subscription_id: UUID) -> SubscriptionDetails:
    """A subscription's flat header: status, product, customer and dates, no product blocks or relations."""
    subscription: SubscriptionTable = await get_subscription_async(
        subscription_id, session, options=[joinedload(SubscriptionTable.product)]
    )
    return SubscriptionDetails(
        subscription_id=subscription.subscription_id,
        description=subscription.description,
        status=subscription.status,
        insync=subscription.insync,
        product=ProductSummary(
            product_id=subscription.product.product_id,
            name=subscription.product.name,
            product_type=subscription.product.product_type,
            tag=subscription.product.tag,
            description=subscription.product.description,
        ),
        customer_id=subscription.customer_id,
        start_date=subscription.start_date,
        end_date=subscription.end_date,
        note=subscription.note,
    )


# ---------------------------------------------------------------------------
# Search-engine tools
#
# These expose orchestrator-core's search/aggregation engine as self-contained
# MCP tools. They were previously implemented inside orchestrator-agent, which
# reached into the engine directly; moving them here lets any agent drive search
# over MCP with no DB/engine coupling. Each search/aggregate call persists its
# query (run_id=NULL) so the returned query_id can drive export_query.
# ---------------------------------------------------------------------------


@router.post(
    "/search",
    response_model=SearchToolResponse,
    tags=[AGENT_EXPOSED_TAG],
    operation_id="search",
    openapi_extra=READONLY_TOOL,
)
async def search_endpoint(
    params: SearchToolRequest, session: AsyncSession = Depends(get_async_session)
) -> SearchToolResponse:
    """Find and rank entities of any searchable type (subscriptions, processes, products, workflows, ...).

    Pass ``query_text`` for semantic/fuzzy ranking, structured ``filters`` and/or ``entity_ids``; at
    least one is required, a call without criteria is rejected, use the ``list_*`` tools (e.g.
    ``list_subscriptions``) to enumerate entities instead. To filter: first call
    discover_filter_paths for the fields you need, check operators with get_valid_operators, then build
    the filter_tree from ONLY those exact paths. If a filtered search returns nothing, it automatically
    broadens (relaxes, then drops the filters) unless ``allow_fallback`` is false, and sets
    ``fallback_used=true`` — those are approximate, closest matches.

    Building good filters:
    - FILTER ON STATED DIMENSIONS: when a word qualifies the entities by a dimension the data stores as
      a fixed set of values (a status, a lifecycle, a date range), or the request asks for a filter
      outright, include it as a filter even if you also pass ``query_text`` — filters narrow the
      candidate set *before* ranking. Use `eq` when the exact value is known, `like` when unsure of the
      stored value. Words that say what the thing is (its name, kind or description) are not filters:
      they go in ``query_text``, which ranks on titles, and the entity is ``entity_type``.
    - EXTRACT IDENTIFIERS: pull the high-signal identifiers from the request — entity/subscription ids,
      customer names, reference codes (e.g. `IS4443`), or numbers (e.g. `4433`, `id 1234`) — find the
      field that holds them via discover_filter_paths and filter with `like`. Never silently ignore an
      identifier the user gave; but if no discovered field clearly matches an opaque identifier, do NOT
      invent a filter — ``query_text`` already ranks on the full request.

    Several known entities at once: pass their ids as ``entity_ids`` (at most 100, all of ``entity_type``),
    alone to get those entities, or with filters/``query_text`` to keep only those that match (e.g.
    "which of these failed"). The search never leaves that scope, broadening included. The results are not
    in the order of ``entity_ids``; map them back by ``entity_id``. Ids missing from the results do not
    match, or are not in the search index yet.

    Returns a ``query_id`` that export_query can turn into a CSV download; it keeps the ``entity_ids``
    scope. For counts or statistics use ``aggregate`` instead.
    """
    if params.filters is not None:
        await validate_filter_tree(params.filters, params.entity_type, session)

    try:
        response, query, fallback_used = await execute_search_with_fallback(
            entity_type=params.entity_type,
            query_text=params.query_text,
            filters=params.filters,
            limit=params.limit,
            retriever=params.retriever,
            allow_fallback=params.allow_fallback,
            db_session=session,
            entity_ids=params.entity_ids,
        )
    except (ValidationError, ValueError) as exc:
        raise_status(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc))

    query_id = await QueryState(query=query, query_embedding=response.query_embedding).save(session)
    return SearchToolResponse(
        query_id=query_id,
        entity_type=params.entity_type,
        returned=len(response.results),
        has_more=response.has_more,
        search_type=response.metadata.search_type,
        fallback_used=fallback_used,
        results=[
            SearchToolResultItem(
                entity_id=r.entity_id,
                entity_type=r.entity_type,
                title=r.entity_title,
                score=r.score,
            )
            for r in response.results
        ],
    )


def _build_aggregate_query(params: AggregateToolRequest) -> CountQuery | AggregateQuery:
    """Construct the CountQuery/AggregateQuery, surfacing model errors as 422s."""
    if params.operation == "aggregate" and not params.aggregations:
        raise_status(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            "operation='aggregate' requires at least one aggregation (SUM/AVG/MIN/MAX/COUNT). "
            "Use operation='count' to only count rows.",
        )
    try:
        if params.operation == "aggregate":
            return AggregateQuery(
                entity_type=params.entity_type,
                filters=params.filters,
                entity_ids=params.entity_ids,
                aggregations=params.aggregations or [],
                group_by=params.group_by,
                temporal_group_by=params.temporal_group_by,
                cumulative=params.cumulative,
                order_by=params.order_by,
            )
        return CountQuery(
            entity_type=params.entity_type,
            filters=params.filters,
            entity_ids=params.entity_ids,
            group_by=params.group_by,
            temporal_group_by=params.temporal_group_by,
            cumulative=params.cumulative,
            order_by=params.order_by,
        )
    except ValidationError as exc:
        raise_status(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc))


@router.post(
    "/aggregate",
    response_model=AggregateToolResponse,
    tags=[AGENT_EXPOSED_TAG],
    operation_id="aggregate",
    openapi_extra=READONLY_TOOL,
)
async def aggregate_endpoint(
    params: AggregateToolRequest, session: AsyncSession = Depends(get_async_session)
) -> AggregateToolResponse:
    """Count entities or compute statistics (SUM/AVG/MIN/MAX), optionally grouped.

    The result is numbers only, never entities. A request for the entities themselves, filtered or not,
    is a ``search``, which returns the matching rows; this tool is for a quantity about them.

    operation='count' counts rows (optionally grouped by ``group_by`` / ``temporal_group_by``);
    operation='aggregate' computes ``aggregations`` over the matching rows. To filter, first discover
    field paths with discover_filter_paths and check operators with get_valid_operators (same filter
    guidance as search). ``entity_ids`` limits the rows to those entities, e.g. the ones on the user's page.

    A comparison or breakdown ("X vs Y", "per status", "by product", "across regions") is a SINGLE
    ``group_by`` on that field — one call that returns one bucket per value. Do NOT issue separate
    per-value counts; that loses the distribution.
    """
    await validate_grouping_fields(params.group_by or [], session)
    for agg in params.aggregations or []:
        if isinstance(agg, FieldAggregation):
            await validate_aggregation_field(agg.type, agg.field, session)
    for tg in params.temporal_group_by or []:
        await validate_temporal_grouping_field(tg.field, session)
    await validate_order_by_fields(params.order_by, session)

    if params.filters is not None:
        await validate_filter_tree(params.filters, params.entity_type, session)

    query = _build_aggregate_query(params)
    response = await engine.execute_aggregation(query, session)
    query_id = await QueryState(query=query).save(session)
    return AggregateToolResponse(
        query_id=query_id,
        total_results=response.total_results,
        visualization=params.visualization_type or str(response.visualization_type.type),
        results=response.results,
    )


@router.post(
    "/discover_filter_paths",
    response_model=dict[str, FieldPathDiscovery],
    tags=[AGENT_EXPOSED_TAG],
    operation_id="discover_filter_paths",
    openapi_extra=READONLY_TOOL,
)
async def discover_filter_paths_endpoint(
    params: DiscoverFilterPathsRequest, session: AsyncSession = Depends(get_async_session)
) -> dict[str, FieldPathDiscovery]:
    """Discover the valid, database-specific filter paths for field names — the MANDATORY first step before filtering.

    Filter and group-by paths cannot be guessed: ALWAYS call this before building a filter_tree for
    search or aggregate, and use ONLY the exact paths it returns (do not modify or invent them). Pass
    simple field names (e.g. "status", "id", "start_date") — not dotted paths like "subscription.status".
    If a returned path does not match the intended field, try alternative field names in another call.
    A field reported NOT_FOUND has no filterable path — do not create a filter for it.
    """
    results: dict[str, FieldPathDiscovery] = {}
    for field_name in params.field_names:
        stmt = build_paths_query(entity_type=params.entity_type, prefix="", q=field_name).limit(100)
        result = await session.execute(stmt)
        rows = result.all()
        leaves, components = process_path_rows(rows)

        matching_leaves = [
            {"name": leaf.name, "value_kind": leaf.ui_types, "paths": leaf.paths}
            for leaf in leaves
            if field_name.lower() in leaf.name.lower()
        ]
        matching_components = [
            {"name": comp.name, "value_kind": comp.ui_types}
            for comp in components
            if field_name.lower() in comp.name.lower()
        ]
        if not matching_leaves and not matching_components:
            results[field_name] = FieldPathDiscovery(
                status="NOT_FOUND",
                guidance=f"No filterable paths found containing '{field_name}'. Do not create a filter for this.",
            )
        else:
            results[field_name] = FieldPathDiscovery(
                status="OK",
                guidance=(
                    f"Found {len(matching_leaves)} field(s) and "
                    f"{len(matching_components)} component(s) for '{field_name}'."
                ),
                leaves=matching_leaves,
                components=matching_components,
            )
    return results


@router.post(
    "/get_valid_operators",
    response_model=dict[str, list[FilterOp]],
    tags=[AGENT_EXPOSED_TAG],
    operation_id="get_valid_operators",
    openapi_extra=READONLY_TOOL,
)
async def get_valid_operators_endpoint() -> dict[str, list[FilterOp]]:
    """Return the mapping of field types to their valid filter operators — check before choosing an operator.

    Use only an operator compatible with the field's type, and prefer the BROADEST operator that still
    captures the intent:
    - Text, names, titles, descriptions, or partial values -> `like` (substring match, e.g. `%acme%`), NOT `eq`.
    - Dates and numbers ("in 2025", "after X", "between X and Y", "more than 100") -> range operators
      `between`/`gt`/`gte`/`lt`/`lte`, NOT `eq`.
    - Reserve `eq` for exact identifiers (UUIDs), enum/status values, and booleans.
    An over-strict filter that matches nothing is worse than a broad one.
    """
    definitions = generate_definitions()
    return {
        ui_type.value: type_def.operators for ui_type, type_def in definitions.items() if hasattr(type_def, "operators")
    }


@router.post(
    "/resolve_entity",
    response_model=ResolveEntityResponse,
    tags=[AGENT_EXPOSED_TAG],
    operation_id="resolve_entity",
    openapi_extra=READONLY_TOOL,
)
async def resolve_entity_endpoint(
    params: ResolveEntityRequest, session: AsyncSession = Depends(get_async_session)
) -> ResolveEntityResponse:
    """Resolve a full UUID or partial id-prefix to one entity, or list candidates to disambiguate.

    A unique SUBSCRIPTION match comes with the subscription's flat header in
    ``subscription`` (status, product, customer, dates), so looking one up by
    id takes this call alone.
    """
    form, normalized = _classify_id(params.id_or_prefix)
    if form is IdForm.NON_HEX:
        return ResolveEntityResponse(
            status="not_found",
            entity_type=params.entity_type,
            message=f"'{params.id_or_prefix.strip()}' is not a UUID; search by name instead.",
        )
    if form is IdForm.TOO_SHORT:
        return ResolveEntityResponse(
            status="not_found",
            entity_type=params.entity_type,
            message="Need at least 4 characters of the id to look it up.",
        )

    matches = await resolve_entity_id_prefix(session, params.entity_type, normalized, limit=_PREFIX_MATCH_LIMIT)
    if not matches:
        return ResolveEntityResponse(
            status="not_found",
            entity_type=params.entity_type,
            message=f"No {params.entity_type.value} found with id starting with {normalized}.",
        )
    if len(matches) == 1:
        subscription = None
        if params.entity_type is EntityType.SUBSCRIPTION:
            subscription = await _subscription_details(session, UUID(matches[0].entity_id))
        return ResolveEntityResponse(
            status="unique",
            entity_type=params.entity_type,
            entity_id=matches[0].entity_id,
            title=matches[0].title,
            subscription=subscription,
            message=f"Resolved to a single {params.entity_type.value}.",
        )

    capped = matches[:_PREFIX_MATCH_LIMIT]
    message = f"Multiple {params.entity_type.value} ids start with {normalized}; ask the user to refine or pick one."
    if len(matches) > _PREFIX_MATCH_LIMIT:
        message += f" Showing the first {_PREFIX_MATCH_LIMIT}."
    return ResolveEntityResponse(
        status="candidates",
        entity_type=params.entity_type,
        candidates=capped,
        message=message,
    )


@router.post(
    "/export_query",
    response_model=ExportQueryResponse,
    tags=[AGENT_EXPOSED_TAG],
    operation_id="export_query",
    openapi_extra=READONLY_TOOL,
)
async def export_query_endpoint(
    params: ExportQueryRequest, session: AsyncSession = Depends(get_async_session)
) -> ExportQueryResponse:
    """Prepare a CSV export download of a search's results, by the ``query_id`` that search returned.

    An export needs a search. When the rows to export have not been searched for yet, call ``search``
    for them first and then this tool with its ``query_id``, in the same turn: do not stop after the
    search, and do not ask the user to search.
    """
    try:
        await QueryState.load_from_id(str(params.query_id), SelectQuery, session)
    except QueryStateNotFoundError:
        raise_status(HTTPStatus.NOT_FOUND, f"Query {params.query_id} not found. Run a search first.")
    return ExportQueryResponse(
        query_id=params.query_id,
        download_path=f"/api/search/queries/{params.query_id}/export",
        message="Export ready. Provide this link to the user to download the results as CSV.",
    )
