# Copyright 2019-2026 SURF, ESnet, GÉANT.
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
"""The main application module.

This module contains the main `OrchestratorCore` class for the `FastAPI` backend and
provides the ability to run the CLI.
"""

import inspect
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, cast

import sentry_sdk
import structlog
import typer
from fastapi.applications import FastAPI
from fastapi_etag.dependency import add_exception_handler
from prometheus_client import make_asgi_app
from sentry_sdk.integrations import Integration
from sentry_sdk.integrations.asyncio import AsyncioIntegration
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.redis import RedisIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
from sentry_sdk.integrations.strawberry import StrawberryIntegration
from sentry_sdk.integrations.threading import ThreadingIntegration
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import JSONResponse, Response

from nwastdlib.logging import ClearStructlogContextASGIMiddleware, initialise_logging
from oauth2_lib.fastapi import AuthManager, Authorization, GraphqlAuthorization, OIDCAuth
from orchestrator.core import __version__
from orchestrator.core.api.api_v1.api import api_router
from orchestrator.core.api.error_handling import ProblemDetailException
from orchestrator.core.cli.main import app as cli_app
from orchestrator.core.db import db, init_database, warn_db_uri_scheme
from orchestrator.core.db.database import BaseModel, DBSessionMiddleware
from orchestrator.core.db.listeners import monitor_sqlalchemy_queries
from orchestrator.core.db.loaders import init_model_loaders
from orchestrator.core.distlock import init_distlock_manager
from orchestrator.core.domain import SUBSCRIPTION_MODEL_REGISTRY, SubscriptionModel
from orchestrator.core.exception_handlers import (
    database_timeout_handler,
    problem_detail_handler,
    query_validation_handler,
)
from orchestrator.core.graphql import Mutation, Query, create_graphql_router
from orchestrator.core.graphql.schema import ContextGetterFactory
from orchestrator.core.graphql.schemas.subscription import SubscriptionInterface
from orchestrator.core.graphql.types import ScalarOverrideType, StrawberryModelType
from orchestrator.core.log_config import LOGGER_OVERRIDES
from orchestrator.core.metrics import ORCHESTRATOR_METRICS_REGISTRY, initialize_default_metrics
from orchestrator.core.search.core.embedding import prewarm_embedding_dependencies
from orchestrator.core.search.indexing.field_types import clear_field_type_cache
from orchestrator.core.search.query.exceptions import QueryValidationError
from orchestrator.core.services.process_broadcast_thread import ProcessDataBroadcastThread
from orchestrator.core.services.worker_status_monitor import get_worker_status_monitor
from orchestrator.core.settings import AppSettings, ExecutorType, app_settings, get_authorizers
from orchestrator.core.utils.auth import Authorizer
from orchestrator.core.version import GIT_COMMIT_HASH
from orchestrator.core.websocket import init_websocket_manager
from pydantic_forms.exception_handlers.fastapi import form_error_handler
from pydantic_forms.exceptions import FormException

logger = structlog.get_logger(__name__)


def _build_lifespan(
    startup_functions: list[Callable],
    shutdown_functions: list[Callable],
    start_mcp_app: Callable[[], Starlette | None],
) -> Callable[[FastAPI], Any]:
    """Build an ASGI lifespan that runs the app's startup/shutdown callbacks.

    ``start_mcp_app`` is called at startup time (not build time) so the MCP
    server is generated from every route registered by then, including the
    ones an application adds after constructing ``OrchestratorCore``. It
    returns the MCP sub-app, or ``None`` when MCP is disabled. The sub-app's
    lifespan is composed in so the streamable HTTP session manager starts
    and stops with the parent app.
    """

    async def _run_all(fns: list[Callable]) -> None:
        for fn in fns:
            result = fn()
            if inspect.isawaitable(result):
                await result

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await _run_all(startup_functions)
        try:
            mcp_app = start_mcp_app()
            if mcp_app is not None:
                async with mcp_app.router.lifespan_context(app):
                    yield
            else:
                yield
        finally:
            await _run_all(shutdown_functions)

    return lifespan


sentry_integrations: list[Integration] = [
    SqlalchemyIntegration(),
    RedisIntegration(),
    FastApiIntegration(),
    AsyncioIntegration(),
    ThreadingIntegration(propagate_hub=True),
]


class OrchestratorCore(FastAPI):
    graphql_router: Any | None = None
    broadcast_thread: ProcessDataBroadcastThread | None = None

    def __init__(
        self,
        title: str = "The Orchestrator",
        description: str = "The orchestrator is a project that enables users to run workflows.",
        openapi_url: str = "/api/openapi.json",
        docs_url: str = "/api/docs",
        redoc_url: str = "/api/redoc",
        version: str = __version__,
        default_response_class: type[Response] = JSONResponse,
        base_settings: AppSettings = app_settings,
        **kwargs: Any,
    ) -> None:
        """Initialize the Orchestrator.

        Args:
            title: Name of the application.
            description: Description of the application.
            openapi_url: Location of the OpenAPI endpoint.
            docs_url: Location of the docs endpoint.
            redoc_url: Location of the redoc endpoint.
            version: Version of the application.
            default_response_class: Override the default response class.
            base_settings: Settings for the application.
            **kwargs: Any additional keyword arguments are sent to the

        Returns:
            None
        """
        initialise_logging(LOGGER_OVERRIDES)
        init_model_loaders()
        if base_settings.ENABLE_GRAPHQL_STATS_EXTENSION:
            monitor_sqlalchemy_queries()

        self.auth_manager = AuthManager()
        self.base_settings = base_settings
        websocket_manager = init_websocket_manager(base_settings)
        distlock_manager = init_distlock_manager(base_settings)

        startup_functions: list[Callable] = [distlock_manager.connect_redis]
        shutdown_functions: list[Callable] = [distlock_manager.disconnect_redis]
        if websocket_manager.enabled:
            startup_functions.append(websocket_manager.connect_redis)
            shutdown_functions.extend([websocket_manager.disconnect_all, websocket_manager.disconnect_redis])

        # Initialize worker status monitor for accurate running process counts
        self.worker_status_monitor = get_worker_status_monitor()
        shutdown_functions.append(self.worker_status_monitor.stop)

        if base_settings.EXECUTOR == ExecutorType.THREADPOOL:
            # Only need broadcast thread when using threadpool executor
            self.broadcast_thread = ProcessDataBroadcastThread(websocket_manager)
            startup_functions.append(self.broadcast_thread.start)
            shutdown_functions.append(self.broadcast_thread.stop)

        self._mcp_app: Starlette | None = None

        super().__init__(
            title=title,
            description=description,
            openapi_url=openapi_url,
            docs_url=docs_url,
            redoc_url=redoc_url,
            version=version,
            default_response_class=default_response_class,
            lifespan=_build_lifespan(startup_functions, shutdown_functions, self._mount_mcp),
            **kwargs,
        )

        self.include_router(api_router, prefix="/api")

        db_uri = str(base_settings.DATABASE_URI.get_secret_value())
        warn_db_uri_scheme(db_uri)

        init_database(base_settings)

        self.add_middleware(ClearStructlogContextASGIMiddleware)
        self.add_middleware(SessionMiddleware, secret_key=base_settings.SESSION_SECRET.get_secret_value())
        self.add_middleware(DBSessionMiddleware, database=db)
        origins = base_settings.CORS_ORIGINS.split(",")
        self.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=base_settings.CORS_ALLOW_METHODS,
            allow_headers=base_settings.CORS_ALLOW_HEADERS,
            expose_headers=base_settings.CORS_EXPOSE_HEADERS,
        )

        self.add_exception_handler(FormException, form_error_handler)  # type: ignore[arg-type]
        self.add_exception_handler(ProblemDetailException, problem_detail_handler)  # type: ignore[arg-type]
        self.add_exception_handler(QueryValidationError, query_validation_handler)  # type: ignore[arg-type]
        self.add_exception_handler(SQLAlchemyTimeoutError, database_timeout_handler)  # type: ignore[arg-type]
        add_exception_handler(self)

        if base_settings.ENABLE_PROMETHEUS_METRICS_ENDPOINT:
            initialize_default_metrics()
            metrics_app = make_asgi_app(registry=ORCHESTRATOR_METRICS_REGISTRY)
            self.mount("/api/metrics", metrics_app)

        # Pre-warm the lazily imported litellm so the first embedding call at runtime
        # does not pay the import cost (no-op unless EMBEDDING_API_ENABLED is set).
        prewarm_embedding_dependencies()

        @self.router.get("/", response_model=str, response_class=JSONResponse, include_in_schema=False)
        async def _index() -> str:
            return "Orchestrator Core"

    def _mount_mcp(self) -> Starlette | None:
        """Mount the MCP server when ``MCP_ENABLED``, generated from the routes registered so far.

        Runs at startup rather than in ``__init__``: the server's tools are a snapshot of the app's routes, and an
        application includes its own routers after constructing ``OrchestratorCore``.
        """
        if self.base_settings.MCP_ENABLED:
            from orchestrator.core.mcp.server import mount_mcp

            self._mcp_app = mount_mcp(self)
        return self._mcp_app

    def add_sentry(
        self,
        sentry_dsn: str,
        trace_sample_rate: float,
        server_name: str,
        environment: str,
        release: str | None = GIT_COMMIT_HASH,
        **sentry_kwargs: Any,
    ) -> None:
        """Register sentry to your application.

        Sentry is an application monitoring toolkit.

        Args:
            sentry_dsn: The location where sentry traces are posted to.
            trace_sample_rate: The sample rate
            server_name: The name of the application
            environment: Production or development
            release: Version of the application
            **sentry_kwargs: Any sentry keyword arguments

        Returns:
            None

        """
        logger.info("Adding Sentry middleware to app", app=self.title)
        if self.base_settings.EXECUTOR == ExecutorType.WORKER:
            from sentry_sdk.integrations.celery import CeleryIntegration

            sentry_integrations.append(CeleryIntegration())

        if self.graphql_router:
            sentry_integrations.append(StrawberryIntegration(async_execution=True))

        sentry_sdk.init(
            dsn=sentry_dsn,
            traces_sample_rate=trace_sample_rate,
            server_name=server_name,
            environment=environment,
            release=f"orchestrator@{release}",
            integrations=sentry_integrations,
            propagate_traces=True,
            profiles_sample_rate=trace_sample_rate,
            **sentry_kwargs,
        )

    @staticmethod
    def register_subscription_models(product_to_subscription_model_mapping: dict[str, type[SubscriptionModel]]) -> None:
        """Register your subscription models.

        This method is needed to register your subscription models inside the orchestrator core.

        Args:
            product_to_subscription_model_mapping: The dictionary should contain a mapping of products to SubscriptionModels.
                The selection will be done depending on the name of the product.

        Returns:
            None:

        Examples:
            >>> product_to_subscription_model_mapping = { # doctest:+SKIP
            ...     "Generic Product One": GenericProductModel,
            ...     "Generic Product Two": GenericProductModel,
            ... }

        """
        SUBSCRIPTION_MODEL_REGISTRY.update(product_to_subscription_model_mapping)
        clear_field_type_cache()

    @staticmethod
    def register_table(base_class: type[BaseModel], custom_class: type[BaseModel]) -> None:
        """Copy extra column_properties from custom_class onto base_class's mapper.

        Only column_property attributes are copied; relationships and hybrid
        properties are not transferred.
        """
        from sqlalchemy import inspect as sa_inspect
        from sqlalchemy.orm import Mapper

        base_mapper = cast(Mapper[Any], sa_inspect(base_class))
        custom_mapper = cast(Mapper[Any], sa_inspect(custom_class))
        existing_keys = set(base_mapper.column_attrs.keys())

        for key, attr in custom_mapper.column_attrs.items():
            if key not in existing_keys:
                base_mapper.add_property(key, attr)

    def register_graphql(
        self: "OrchestratorCore",
        query: Any = Query,
        mutation: Any = Mutation,
        register_models: bool = True,
        subscription_interface: Any = SubscriptionInterface,
        graphql_models: StrawberryModelType | None = None,
        scalar_overrides: ScalarOverrideType | None = None,
        extensions: list | None = None,
        custom_context_getter: ContextGetterFactory | None = None,
    ) -> None:
        new_router = create_graphql_router(
            self.auth_manager,
            query,
            mutation,
            register_models,
            subscription_interface,
            self.broadcast_thread,
            graphql_models,
            scalar_overrides,
            extensions=extensions,
            custom_context_getter=custom_context_getter,
        )
        if not self.graphql_router:
            self.graphql_router = new_router
            self.include_router(new_router, prefix="/api/graphql")
        else:
            self.graphql_router.schema = new_router.schema

    def register_authentication(self, authentication_instance: OIDCAuth) -> None:
        """Registers a custom authentication instance for the application.

        Use this method to replace the default OIDC authentication mechanism with a custom one,
        enhancing the security and tailoring user authentication to specific needs of the application.

        Args:
            authentication_instance (OIDCAuth): The custom OIDCAuth instance to use.

        Returns:
            None
        """
        self.auth_manager.authentication = authentication_instance

    def register_authorization(self, authorization_instance: Authorization) -> None:
        """Registers a custom authorization instance to manage user permissions and access controls.

        This method enables customization of the authorization logic, defining what authenticated users
        can do within the application. It integrates with the application's security framework to enforce
        permission checks tailored to your requirements.

        Args:
            authorization_instance (Authorization): The custom Authorization instance to use.

        Returns:
            None
        """
        self.auth_manager.authorization = authorization_instance

    def register_graphql_authorization(self, graphql_authorization_instance: GraphqlAuthorization) -> None:
        """Registers a custom GraphQL-specific authorization instance for managing access controls in GraphQL operations.

        This provides an opportunity to apply specialized authorization rules and policies for GraphQL interactions,
        enhancing security where the default settings do not suffice.

        Args:
            graphql_authorization_instance (GraphqlAuthorization): The instance responsible for GraphQL-specific authorization.

        Returns:
            None
        """
        self.auth_manager.graphql_authorization = graphql_authorization_instance

    def register_internal_authorize_callback(self, callback: Authorizer) -> None:
        """Registers the authorize_callback for WFO's internal workflows and tasks.

        Since RBAC policies are applied to workflows via decorator, this enables registration of callbacks
        for workflows defined in orchestrator-core itself.
        However, this assignment MUST be made before any workflows are run.

        Args:
            callback (Authorizer): The async Authorizer to run for the `authorize_callback` argument of internal workflows.

        Returns:
            None
        """
        authorizers = get_authorizers()
        authorizers.internal_authorize_callback = callback

    def register_internal_retry_auth_callback(self, callback: Authorizer) -> None:
        """Registers the retry_auth_callback for WFO's internal workflows and tasks.

        Since RBAC policies are applied to workflows via decorator, this enables registration of callbacks
        for workflows defined in orchestrator-core itself.
        However, this assignment MUST be made before any workflows are run.

        Args:
            callback (Authorizer): The async Authorizer to run for the `retry_auth_callback` argument of internal workflows.

        Returns:
            None
        """
        authorizers = get_authorizers()
        authorizers.internal_retry_auth_callback = callback


main_typer_app = typer.Typer()
main_typer_app.add_typer(cli_app, name="orchestrator", help="The orchestrator CLI commands")

if __name__ == "__main__":
    main_typer_app()
