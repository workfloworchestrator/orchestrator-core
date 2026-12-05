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

from unittest.mock import MagicMock
from uuid import uuid4

from orchestrator.core.domain.context_cache import cache_subscription_models, get_from_cache, store_in_cache


def test_nested_cache_reuses_the_active_cache() -> None:
    """Nested scopes are reentrant: they join the active cache instead of creating an empty one."""
    model = MagicMock(subscription_id=uuid4())
    with cache_subscription_models():
        store_in_cache(model)
        with cache_subscription_models():
            assert get_from_cache(model.subscription_id) is model
            replacement = MagicMock(subscription_id=model.subscription_id)
            store_in_cache(replacement)
        assert get_from_cache(model.subscription_id) is replacement
