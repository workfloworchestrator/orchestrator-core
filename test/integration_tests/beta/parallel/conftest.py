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

"""Fixtures for the integration tests of the parallel steps."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def keep_processes_out_of_the_search_index() -> Iterator[None]:
    """Keep the processes of these tests out of the search index.

    Creating a process also adds it to the search index. Some tests in this package use the connection pool of the
    engine instead of the test transaction, so those rows stay behind for later tests, such as the tests of the
    indexer, which expect an index that holds only their own rows. Parallel steps do not involve search.
    """
    with patch("orchestrator.core.services.processes.index_process_and_subscriptions"):
        yield
