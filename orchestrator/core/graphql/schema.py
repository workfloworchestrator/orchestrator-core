# Copyright 2022-2026 SURF, GÉANT.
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
import inspect
from collections.abc import Awaitable, Callable, Iterable
from http import HTTPStatus
from pathlib import Path
from typing import Any, Coroutine, Protocol

import strawberry
import structlog
from fastapi.routing import APIRouter
from graphql import GraphQLError, GraphQLResolveInfo, default_field_resolver
from strawberry.extensions import SchemaExtension
from strawberry.fastapi import GraphQLRouter
from strawberry.schema.config import StrawberryConfig
from strawberry.tools import merge_types
from strawberry.types import ExecutionContext, Info
from strawberry.types.field import StrawberryField
from strawberry.utils.logging import StrawberryLogger

from nwastdlib.graphql.extensions.deprecation_checker_extension import make_deprecation_checker_extension
from nwastdlib.graphql.extensions.error_handler_extension import ErrorHandlerExtension, ErrorType
from oauth2_lib.fastapi import AuthManager
from oauth2_lib.strawberry import IsAuthenticatedForQuery, IsAuthorizedForQuery, authenticated_field
from orchestrator.core.domain.base import SubscriptionModel
from orchestrator.core.graphql.autoregistration import create_subscription_strawberry_type, register_domain_models
from orchestrator.core.graphql.extensions.db_session import DbSessionExtension
from orchestrator.core.graphql.extensions.model_cache import ModelCacheExtension
from orchestrator.core.graphql.extensions.stats import StatsExtension
from orchestrator.core.graphql.mutations.customer_description import CustomerSubscriptionDescriptionMutation
from orchestrator.core.graphql.mutations.start_process import ProcessMutation
from orchestrator.core.graphql.pagination import Connection
from orchestrator.core.graphql.resolvers import (
    SettingsMutation,
    resolve_customer,
    resolve_process,
    resolve_processes,
    resolve_product_blocks,
    resolve_products,
    resolve_resource_types,
    resolve_settings,
    resolve_subscription,
    resolve_subscriptions,
    resolve_version,
    resolve_workflows,
)
from orchestrator.core.graphql.resolvers.scheduled_tasks import resolve_scheduled_tasks
from orchestrator.core.graphql.resolvers.search import (
    resolve_search,
    resolve_search_definitions,
    resolve_search_paths,
    resolve_search_query,
    resolve_search_query_export,
    resolve_search_query_results,
)
from orchestrator.core.graphql.schemas import DEFAULT_GRAPHQL_MODELS
from orchestrator.core.graphql.schemas.customer import CustomerType
from orchestrator.core.graphql.schemas.process import ProcessType
from orchestrator.core.graphql.schemas.product import ProductType
from orchestrator.core.graphql.schemas.product_block import ProductBlock
from orchestrator.core.graphql.schemas.resource_type import ResourceType
from orchestrator.core.graphql.schemas.scheduled_task import ScheduledTaskGraphql
from orchestrator.core.graphql.schemas.search import (
    ExportResponseType,
    PathsResponseType,
    QueryResultsResponseType,
    SearchResultsConnection,
    TypeDefinitionType,
)
from orchestrator.core.graphql.schemas.settings import StatusType
from orchestrator.core.graphql.schemas.subscription import SubscriptionInterface
from orchestrator.core.graphql.schemas.version import VersionType
from orchestrator.core.graphql.schemas.workflow import Workflow
from orchestrator.core.graphql.types import (
    SCALAR_OVERRIDES,
    OrchestratorContext,
    ScalarOverrideType,
    StrawberryModelType,
)
from orchestrator.core.services.process_broadcast_thread import ProcessDataBroadcastThread
from orchestrator.core.settings import app_settings

api_router = APIRouter()

logger = structlog.get_logger(__name__)


@strawberry.federation.type(description="Orchestrator queries")
class OrchestratorQuery:
    process: ProcessType | None = authenticated_field(resolver=resolve_process, description="Returns a single process")
    processes: Connection[ProcessType] = authenticated_field(
        resolver=resolve_processes,
        description="Returns list of processes",
    )
    products: Connection[ProductType] = authenticated_field(
        resolver=resolve_products,
        description="Returns list of products",
    )
    product_blocks: Connection[ProductBlock] = authenticated_field(
        resolver=resolve_product_blocks,
        description="Returns list of product blocks",
    )
    resource_types: Connection[ResourceType] = authenticated_field(
        resolver=resolve_resource_types,
        description="Returns list of resource types",
    )
    workflows: Connection[Workflow] = authenticated_field(
        resolver=resolve_workflows,
        description="Returns list of workflows",
    )
    subscription: SubscriptionInterface | None = authenticated_field(
        resolver=resolve_subscription, description="Returns a single Subscription"
    )
    subscriptions: Connection[SubscriptionInterface] = authenticated_field(
        resolver=resolve_subscriptions,
        description="Returns list of subscriptions",
    )
    settings: StatusType = authenticated_field(
        resolver=resolve_settings,
        description="Returns information about cache, workers, and global engine settings",
    )
    version: VersionType = authenticated_field(resolver=resolve_version, description="Returns version information")
    scheduled_tasks: Connection[ScheduledTaskGraphql] = authenticated_field(
        resolver=resolve_scheduled_tasks, description="Returns scheduled job information"
    )


@strawberry.federation.type(description="Orchestrator customer Query")
class CustomerQuery:
    customers: Connection[CustomerType] = authenticated_field(
        resolver=resolve_customer, description="Returns default customer information"
    )


@strawberry.federation.type(description="Search queries")
class SearchQuery:
    search: SearchResultsConnection = authenticated_field(
        resolver=resolve_search,
        description="Unified search across entity types",
    )
    search_paths: PathsResponseType = authenticated_field(
        resolver=resolve_search_paths,
        description="Path autocomplete suggestions for search filter UI",
    )
    search_definitions: list[TypeDefinitionType] = authenticated_field(
        resolver=resolve_search_definitions,
        description="Filter operator definitions for all UI types",
    )
    search_query_results: QueryResultsResponseType = authenticated_field(
        resolver=resolve_search_query_results,
        description="Fetch full query results by query_id (aggregations, counts, or search)",
    )
    search_query: SearchResultsConnection = authenticated_field(
        resolver=resolve_search_query,
        description="Retrieve and execute a saved search by query_id",
    )
    search_query_export: ExportResponseType = authenticated_field(
        resolver=resolve_search_query_export,
        description="Export search results using a saved query_id",
    )


Query: type = merge_types("Query", (OrchestratorQuery, CustomerQuery, SearchQuery))
Mutation: type = merge_types("Mutation", (SettingsMutation, CustomerSubscriptionDescriptionMutation, ProcessMutation))

OrchestratorGraphqlRouter = GraphQLRouter


def _is_not_found(error: BaseException | None) -> bool:
    """Whether a resolver failed on a 404, whichever HTTP client it happened to use."""
    response = getattr(error, "response", None)
    return getattr(response, "status_code", None) == HTTPStatus.NOT_FOUND


FEDERATION_ROOT_FIELDS = ("_entities", "_service")
"""Root fields that strawberry's federation schema adds to `Query` itself, outside of any permission class."""


def _require_permissions(resolve: Callable[..., Any]) -> Callable[..., Awaitable[Any]]:
    """Wrap a graphql-core field resolver so it only runs for a user that is authenticated and authorized.

    Runs the same checks, in the same order, as oauth2-lib's `authenticated_field` (`IsAuthenticatedForQuery`, then
    `IsAuthorizedForQuery`) and raises the error of the first one that fails, so a missing or invalid token yields a
    `not_authenticated` error and a policy denial a `not_authorized` error. Both checks are no-ops when their oauth2-lib
    setting (`OAUTH2_ACTIVE`, `OAUTH2_AUTHORIZATION_ACTIVE`) is off.

    Args:
        resolve: The graphql-core resolver of the field, called as `resolve(root, info, **arguments)`.

    Returns:
        An async resolver that raises the oauth2-lib permission error before `resolve` is called.
    """

    async def resolver(root: Any, info: GraphQLResolveInfo, **arguments: Any) -> Any:
        # oauth2-lib >= 3.2.1 resolves the authorized path from `info._raw_info`, which only strawberry's `Info` has.
        oauth_info = Info(_raw_info=info, _field=StrawberryField(python_name=info.field_name))
        for permission in (IsAuthenticatedForQuery(), IsAuthorizedForQuery()):
            if not await permission.has_permission(root, oauth_info):
                permission.on_unauthorized()
        result = resolve(root, info, **arguments)
        return await result if inspect.isawaitable(result) else result

    return resolver


class OrchestratorSchema(strawberry.federation.Schema):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Create the federation schema and protect its `_entities` and `_service` root fields.

        Strawberry adds these fields to `Query` without permission classes. `_entities` builds an entity from the
        client supplied representation and resolves its fields, bypassing the protected `subscription(s)` root
        fields, and `_service` returns the SDL of the schema. Both now require an authenticated and authorized user,
        so with `OAUTH2_AUTHORIZATION_ACTIVE` the authorization policy must allow the paths `/_entities/` and
        `/_service/` (prefixed with `SERVICE_NAME` when that is set).
        """
        super().__init__(*args, **kwargs)
        query_fields = self._schema.query_type.fields if self._schema.query_type else {}
        for field in (query_fields[name] for name in FEDERATION_ROOT_FIELDS if name in query_fields):
            field.resolve = _require_permissions(field.resolve or default_field_resolver)

    def process_errors(
        self,
        errors: list[GraphQLError],
        execution_context: ExecutionContext | None = None,
    ) -> None:
        """Override error processing to reduce verbosity of the logging.

        https://strawberry.rocks/docs/types/schema#handling-execution-errors
        """
        for error in errors:
            error_type = error.extensions.get("error_type") if error.extensions else None
            if _is_not_found(error.original_error):
                message = str(error.original_error).splitlines()[0]  # Strip "For more info"
                StrawberryLogger.logger.debug(message)
            elif error_type in (ErrorType.NOT_AUTHORIZED, ErrorType.NOT_AUTHENTICATED):
                StrawberryLogger.logger.info(error.message)
            else:
                StrawberryLogger.error(error, execution_context)


class ContextGetterFactory(Protocol):
    def __call__(
        self,
        auth_manager: AuthManager,
        graphql_models: StrawberryModelType,
        broadcast_thread: ProcessDataBroadcastThread | None = None,
    ) -> Callable[[], Coroutine[Any, Any, OrchestratorContext]]: ...


def default_context_getter(
    auth_manager: AuthManager,
    graphql_models: StrawberryModelType,
    broadcast_thread: ProcessDataBroadcastThread | None = None,
) -> Callable[[], Coroutine[Any, Any, OrchestratorContext]]:
    async def context_getter() -> OrchestratorContext:
        return OrchestratorContext(
            auth_manager=auth_manager, graphql_models=graphql_models, broadcast_thread=broadcast_thread
        )

    return context_getter


def get_extensions(mutation: Any, query: Any) -> Iterable[type[SchemaExtension]]:
    yield DbSessionExtension
    yield ModelCacheExtension
    yield ErrorHandlerExtension
    if app_settings.ENABLE_GRAPHQL_DEPRECATION_CHECKER:
        yield make_deprecation_checker_extension(query=query, mutation=mutation)
    if app_settings.ENABLE_GRAPHQL_STATS_EXTENSION:
        yield StatsExtension
    if app_settings.ENABLE_GRAPHQL_PROFILING_EXTENSION:
        from strawberry.extensions import pyinstrument

        yield pyinstrument.PyInstrument(report_path=Path("pyinstrument.html"))  # type: ignore


def create_graphql_router(
    auth_manager: AuthManager,
    query: Any = Query,
    mutation: Any = Mutation,
    register_models: bool = True,
    subscription_interface: type = SubscriptionInterface,
    broadcast_thread: ProcessDataBroadcastThread | None = None,
    graphql_models: StrawberryModelType | None = None,
    scalar_overrides: ScalarOverrideType | None = None,
    extensions: list | None = None,
    custom_context_getter: ContextGetterFactory | None = None,
) -> OrchestratorGraphqlRouter:
    scalar_overrides = scalar_overrides if scalar_overrides else dict(SCALAR_OVERRIDES)
    models = graphql_models if graphql_models else dict(DEFAULT_GRAPHQL_MODELS)
    models["subscription"] = create_subscription_strawberry_type(
        "Subscription", SubscriptionModel, subscription_interface
    )

    if register_models:
        models = register_domain_models(subscription_interface, existing_models=models)

    extensions = extensions or list(get_extensions(mutation, query))

    schema = OrchestratorSchema(
        query=query,
        mutation=mutation,
        federation_version=app_settings.FEDERATION_VERSION,
        types=tuple(models.values()),
        extensions=extensions,
        config=StrawberryConfig(
            scalar_map=scalar_overrides,
        ),
    )

    context_getter_factory = custom_context_getter or default_context_getter
    return OrchestratorGraphqlRouter(
        schema,
        context_getter=context_getter_factory(auth_manager, models, broadcast_thread),
        graphql_ide=app_settings.SERVE_GRAPHQL_UI if app_settings.SERVE_GRAPHQL_UI else None,  # type: ignore
    )
