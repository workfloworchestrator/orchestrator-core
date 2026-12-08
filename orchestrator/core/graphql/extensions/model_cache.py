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
from collections.abc import Iterator

from strawberry.extensions import SchemaExtension
from strawberry.types.graphql import OperationType

from orchestrator.core.domain.context_cache import cache_subscription_models


class ModelCacheExtension(SchemaExtension):
    """Caches SubscriptionModels for GraphQL query operations.

    For more background, please refer to the documentation of the contextmanager.

    Mutations are deliberately excluded: they can trigger search indexing (the
    startProcess mutation indexes synchronously inside its resolver), and index
    planning opens its own per-attempt cache scope assuming no cache is active.
    The scope is opened in on_execute rather than on_operation because the
    operation type is only known once the document is parsed.
    """

    def on_execute(self) -> Iterator[None]:
        if self.execution_context.operation_type is not OperationType.QUERY:
            yield
            return
        with cache_subscription_models():
            yield
