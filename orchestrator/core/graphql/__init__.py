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
from orchestrator.core.graphql.autoregistration import (
    EnumDict,
    add_class_to_strawberry,
    graphql_subscription_name,
    register_domain_models,
)
from orchestrator.core.graphql.field_path_authorization import patch_oauth2_lib_field_paths
from orchestrator.core.graphql.schema import (
    CustomerQuery,
    Mutation,
    OrchestratorGraphqlRouter,
    OrchestratorQuery,
    OrchestratorSchema,
    Query,
    SearchQuery,
    create_graphql_router,
    default_context_getter,
)
from orchestrator.core.graphql.schemas import DEFAULT_GRAPHQL_MODELS
from orchestrator.core.graphql.types import SCALAR_OVERRIDES

# oauth2-lib < 3.2.1 authorizes GraphQL fields on client aliases instead of schema field names (GHSA-hcm8-vr94-fx3q)
patch_oauth2_lib_field_paths()

__all__ = [
    "DEFAULT_GRAPHQL_MODELS",
    "SCALAR_OVERRIDES",
    "Query",
    "OrchestratorQuery",
    "CustomerQuery",
    "SearchQuery",
    "Mutation",
    "OrchestratorGraphqlRouter",
    "OrchestratorSchema",
    "default_context_getter",
    "create_graphql_router",
    "EnumDict",
    "add_class_to_strawberry",
    "graphql_subscription_name",
    "register_domain_models",
]
