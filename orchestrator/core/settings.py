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

import secrets
import string
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, NonNegativeInt, PositiveInt, PostgresDsn, RedisDsn, Secret, SecretStr, field_validator
from pydantic.main import BaseModel
from pydantic_settings import BaseSettings

from oauth2_lib.settings import oauth2lib_settings
from orchestrator.core.services.settings_env_variables import expose_settings
from orchestrator.core.targets import Target
from orchestrator.core.utils.auth import AuthContext, Authorizer
from pydantic_forms.types import strEnum

SecretRedisDsn = Secret[RedisDsn]
SecretPostgresDsn = Secret[PostgresDsn]

EMBEDDING_DIMENSION_MIN = 100
EMBEDDING_DIMENSION_MAX = 2000
EMBEDDING_DIMENSION_DEFAULT = 1536

EMBEDDING_DIMENSION_FIELD = Annotated[
    int,
    Field(
        ge=EMBEDDING_DIMENSION_MIN,
        le=EMBEDDING_DIMENSION_MAX,
        default=EMBEDDING_DIMENSION_DEFAULT,
        description="Embedding dimension: when embeddings are generated at a higher resolution than this setting, the least significant numbers will be truncated",
    ),
]


class ExecutorType(strEnum):
    WORKER = "celery"
    THREADPOOL = "threadpool"


# Defaults for the connection pool settings (see ``orchestrator.core.db.database.make_engine_arguments``).
DATABASE_POOL_SIZE_DEFAULT = 60
DATABASE_MAX_OVERFLOW_DEFAULT = 10
DATABASE_POOL_TIMEOUT_DEFAULT = 30


class LifecycleValidationMode(strEnum):
    STRICT = "strict"
    LOOSE = "loose"
    IGNORED = "ignored"


class AppSettings(BaseSettings):
    TESTING: bool = False
    SESSION_SECRET: SecretStr = "".join(secrets.choice(string.ascii_letters) for i in range(16))  # type: ignore
    CORS_ORIGINS: str = "*"
    CORS_ALLOW_METHODS: list[str] = ["GET", "PUT", "PATCH", "POST", "DELETE", "OPTIONS", "HEAD"]
    CORS_ALLOW_HEADERS: list[str] = ["If-None-Match", "Authorization", "If-Match", "Content-Type"]
    CORS_EXPOSE_HEADERS: list[str] = [
        "Cache-Control",
        "Content-Language",
        "Content-Length",
        "Content-Type",
        "Expires",
        "Last-Modified",
        "Pragma",
        "Content-Range",
        "ETag",
    ]
    ENVIRONMENT: str = "local"
    EXECUTOR: str = ExecutorType.THREADPOOL
    WORKFLOWS_SWAGGER_HOST: str = "localhost"
    WORKFLOWS_GUI_URI: str = "http://localhost:3000"
    BASE_URL: str = "http://localhost:8080"  # Base URL for the API (used for generating export URLs)
    DATABASE_URI: SecretPostgresDsn = "postgresql+psycopg://nwa:nwa@localhost/orchestrator-core"  # type: ignore
    DATABASE_POOL_SIZE: PositiveInt = Field(
        DATABASE_POOL_SIZE_DEFAULT,
        description=(
            "Persistent connections per engine (sync and async). Each process has two engines. "
            "Overridden by a pool_size patched into ENGINE_ARGUMENTS."
        ),
    )
    DATABASE_MAX_OVERFLOW: NonNegativeInt = Field(
        DATABASE_MAX_OVERFLOW_DEFAULT,
        description=(
            "Extra connections per engine above DATABASE_POOL_SIZE, closed when returned. 0 caps the pool. "
            "Overridden by a max_overflow patched into ENGINE_ARGUMENTS."
        ),
    )
    DATABASE_POOL_TIMEOUT: NonNegativeInt = Field(
        DATABASE_POOL_TIMEOUT_DEFAULT,
        description=(
            "Seconds to wait for a connection before giving up with a 503. 0 fails fast. "
            "Overridden by a pool_timeout patched into ENGINE_ARGUMENTS."
        ),
    )
    GRAPHQL_MAX_SESSIONS: PositiveInt = Field(
        10,
        description=(
            "Maximum number of database sessions a single GraphQL operation has open at the same time. "
            "Further resolvers wait for a session to be released."
        ),
    )
    MAX_WORKERS: PositiveInt = Field(
        5,
        description="Maximum number of workflows that the threadpool executor runs at the same time (default 5).",
    )
    WORKER_STATUS_INTERVAL: int = Field(
        5, description="Interval in seconds for updating worker status count in the background monitor"
    )
    MAIL_SERVER: str = "localhost"
    MAIL_PORT: int = 25
    MAIL_STARTTLS: bool = False
    CACHE_URI: SecretRedisDsn = "redis://localhost:6379/0"  # type: ignore
    REDIS_RETRY_COUNT: NonNegativeInt = Field(
        2, description="Number of retries for redis connection errors/timeouts, 0 to disable"
    )  # More info: https://redis-py.readthedocs.io/en/stable/retry.html
    ENABLE_DISTLOCK_MANAGER: bool = True
    DISTLOCK_BACKEND: str = "memory"
    SERVICE_NAME: str = "orchestrator-core"
    LOGGING_HOST: str = "localhost"
    LOG_LEVEL: str = "DEBUG"
    SLACK_ENGINE_SETTINGS_HOOK_ENABLED: bool = False
    SLACK_ENGINE_SETTINGS_HOOK_URL: str = ""
    FLOWER_URL: str = Field(
        "",
        description=(
            "Base URL of a Flower instance to fetch worker/queue status from instead of Celery's inspect() "
            "API. Empty disables Flower."
        ),
    )
    FLOWER_REQUEST_TIMEOUT: float = Field(2.0, description="Timeout in seconds for requests to the Flower API")
    TRACING_ENABLED: bool = False
    TRACE_HOST: str = "http://localhost:4317"
    TRANSLATIONS_DIR: Path | None = None
    WORKFLOW_USER_GUIDE_DIR: Path | None = None
    WEBSOCKET_BROADCASTER_URL: SecretStr = "memory://"  # type: ignore
    ENABLE_WEBSOCKETS: bool = True
    DISABLE_INSYNC_CHECK: bool = False
    DEFAULT_PRODUCT_WORKFLOWS: list[str] = ["modify_note"]
    SKIP_MODEL_FOR_MIGRATION_DB_DIFF: list[str] = []
    SERVE_GRAPHQL_UI: str | None = "graphiql"
    FEDERATION_VERSION: Literal[
        "2.0", "2.1", "2.2", "2.3", "2.4", "2.5", "2.6", "2.7", "2.8", "2.9", "2.10", "2.11"
    ] = "2.9"
    DEFAULT_CUSTOMER_FULLNAME: str = "Default::Orchestrator-Core Customer"
    DEFAULT_CUSTOMER_SHORTCODE: str = "default-cust"
    DEFAULT_CUSTOMER_IDENTIFIER: str = "59289a57-70fb-4ff5-9c93-10fe67b12434"
    TASK_LOG_RETENTION_DAYS: int = 3
    SCHEDULER_EXECUTOR_THREADS: PositiveInt = Field(
        1,
        description=(
            "Number of threads the scheduler uses to start due schedules. With one thread, schedules that share a "
            "trigger time start one after the other, and those picked up after their misfire_grace_time are skipped"
        ),
    )
    ENABLE_GRAPHQL_DEPRECATION_CHECKER: bool = True
    ENABLE_GRAPHQL_PROFILING_EXTENSION: bool = False
    ENABLE_GRAPHQL_STATS_EXTENSION: bool = False
    ENABLE_PROMETHEUS_METRICS_ENDPOINT: bool = False
    VALIDATE_OUT_OF_SYNC_SUBSCRIPTIONS: bool = False
    FILTER_BY_MODE: Literal["partial", "exact"] = "exact"
    EXPOSE_SETTINGS: bool = False
    EXPOSE_OAUTH_SETTINGS: bool = False
    LIFECYCLE_VALIDATION_MODE: LifecycleValidationMode = LifecycleValidationMode.LOOSE
    MCP_ENABLED: bool = False

    PARALLEL_BRANCH_QUEUE: str = Field(
        "new_tasks", description="Use this to override the celery queue for parallel branches in a task"
    )
    PARALLEL_BRANCH_WORKFLOW_QUEUE: str = Field(
        "new_workflows", description="Use this to override the celery queue for parallel branches in a workflow"
    )
    CELERY_TARGET_QUEUES: dict[Target, str] = Field(
        default_factory=dict,
        description=(
            "Optional mapping of workflow Target to a dedicated Celery queue. "
            "Workflows whose target appears in this mapping are routed to the given queue for both new "
            "starts and resumes, instead of the default new_*/resume_* queues. Targets not listed keep "
            "the default routing. Only used when EXECUTOR is 'celery'. "
            'Example (env var, JSON): CELERY_TARGET_QUEUES=\'{"RECONCILE": "reconcile"}\''
        ),
    )
    SEARCH_MAX_EXPORT_LIMIT: int = Field(
        1000,
        gt=0,
        description="Maximum number of results a single export request may return.",
    )

    @field_validator("CELERY_TARGET_QUEUES")
    @classmethod
    def validate_celery_target_queues(cls, value: dict[Target, str]) -> dict[Target, str]:
        if any(not queue.strip() for queue in value.values()):
            raise ValueError("CELERY_TARGET_QUEUES queue names must be non-empty")
        return value


app_settings = AppSettings()


class LLMSettings(BaseSettings):
    # Embedding settings
    EMBEDDING_DIMENSION: EMBEDDING_DIMENSION_FIELD = 1536
    EMBEDDING_MODEL: str = Field(
        "openai/text-embedding-3-small",
        pattern=r".+/.+",
        description="Embedding model in 'vendor/model' format. See litellm docs for supported models.",
    )
    EMBEDDING_SAFE_MARGIN_PERCENT: float = Field(
        0.1, description="Safety margin as a percentage (e.g., 0.1 for 10%) for token budgeting.", ge=0, le=1
    )

    # The following settings are only needed for local models or system constraints.
    # By default, they are set conservative assuming a small model like All-MiniLM-L6-V2.
    EMBEDDING_API_ENABLED: bool = False  # Set to True to use an embedding service
    EMBEDDING_API_KEY: str = ""  # Change per provider (Azure, etc).
    EMBEDDING_API_BASE: str | None = None
    EMBEDDING_ENCODING_FORMAT: str = "float"  # e.g. "float", "base64" — depends on provider
    EMBEDDING_FALLBACK_MAX_TOKENS: int | None = 512
    EMBEDDING_MAX_BATCH_SIZE: int | None = None

    # General LiteLLM settings
    LLM_MAX_RETRIES: int = 3
    LLM_TIMEOUT: int = 30

    # Toggle creation of extensions
    LLM_FORCE_EXTENSION_MIGRATION: bool = False

    # Retrieval behaviour
    SEARCH_SEMANTIC_CANDIDATE_TEXT_LIMIT: int = Field(
        100,
        gt=0,
        description=(
            "How many distinct field texts the semantic retriever, and the semantic source of the hybrid "
            "retriever, pull from the HNSW index per search. A text many entities share takes one place. The "
            "default is small because there are far fewer distinct texts than fields: above about 2% of an "
            "entity type's texts Postgres stops using the HNSW index and sorts every vector instead. Higher "
            "reaches further down the result list at the cost of a slower scan. Semantic exports are not capped."
        ),
    )
    SEARCH_SEMANTIC_CANDIDATE_LIMIT: int = Field(
        2000,
        gt=0,
        description=(
            "How many index rows the semantic retriever, and the semantic source of the hybrid retriever, rank "
            "per search. The window of distinct texts can cover many more rows than it has places, because one "
            "shared text stands for every field that carries it; this caps those rows, nearest first, so a common "
            "text cannot inflate the ranking. Raise it only to reach deeper through a shared text. Semantic "
            "exports are not capped."
        ),
    )

    # Indexing behaviour
    SEARCH_INDEXING_STRICT: bool = False  # Raise on indexing errors (dev/test); log and continue by default


llm_settings = LLMSettings()

# Set oauth2lib_settings variables to the same (default) value of settings
oauth2lib_settings.SERVICE_NAME = app_settings.SERVICE_NAME
oauth2lib_settings.ENVIRONMENT = app_settings.ENVIRONMENT

if app_settings.EXPOSE_SETTINGS:
    expose_settings("app_settings", app_settings)
if app_settings.EXPOSE_OAUTH_SETTINGS:
    expose_settings("oauth2lib_settings", oauth2lib_settings)

# Always expose whether semantic search is enabled or not
expose_settings("search_settings", llm_settings, include={"EMBEDDING_API_ENABLED"})


class Authorizers(BaseModel):
    # Callbacks specifically for orchestrator-core callbacks.
    # Separate from defaults for user-defined workflows and steps.
    internal_authorize_callback: Authorizer | None = None
    internal_retry_auth_callback: Authorizer | None = None

    async def authorize_callback(self, context: AuthContext | None) -> bool:
        """This is the authorize_callback to be registered for workflows defined within orchestrator-core.

        If Authorizers.internal_authorize_callback is None, this function will return True.
        i.e. any user will be authorized to start all internal workflows.
        """
        if self.internal_authorize_callback is None:
            return True
        return await self.internal_authorize_callback(context)

    async def retry_auth_callback(self, context: AuthContext | None) -> bool:
        """This is the retry_auth_callback to be registered for workflows defined within orchestrator-core.

        If Authorizers.internal_retry_auth_callback is None, this function will return True.
        i.e. any user will be authorized to retry all internal workflows on failure.
        """
        if self.internal_retry_auth_callback is None:
            return True
        return await self.internal_retry_auth_callback(context)


_authorizers = Authorizers()


def get_authorizers() -> Authorizers:
    """Acquire singleton of app authorizers to assign these callbacks at app setup.

    Ensures downstream users can acquire singleton without being tempted to do
    from orchestrator.core.settings import authorizers
    authorizers = my_authorizers
    or
    from orchestrator.core import settings
    settings.authorizers = my_authorizers

    ...each of which goes wrong in its own way.
    """
    return _authorizers
