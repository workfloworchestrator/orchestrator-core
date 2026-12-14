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
"""A client alias must not change the path that the GraphQL authorization policy is asked about (GHSA-hcm8-vr94-fx3q)."""

import json
from http import HTTPStatus
from unittest.mock import AsyncMock

import pytest

from oauth2_lib.fastapi import GraphqlAuthorization, OIDCUserModel, RequestPath
from oauth2_lib.settings import oauth2lib_settings
from test.integration_tests.config import GRAPHQL_ENDPOINT, GRAPHQL_HEADERS


class RecordingAuthorization(GraphqlAuthorization):
    """Allows only `allowed_paths` and records every (path, method) it is asked about."""

    def __init__(self, allowed_paths: set[str]) -> None:
        self.allowed_paths = allowed_paths
        self.requested: list[tuple[str, str]] = []

    async def authorize(self, request: RequestPath, method: str, user: OIDCUserModel) -> bool | None:
        self.requested.append((request, method))
        return request in self.allowed_paths


@pytest.fixture
def graphql_authorization(fastapi_app_graphql, monkeypatch):
    """Authenticate every request as a user and let the policy only allow the `/processes/` query."""
    authorization = RecordingAuthorization(allowed_paths={"/processes/"})
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_ACTIVE", True)
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_AUTHORIZATION_ACTIVE", True)
    monkeypatch.setattr(oauth2lib_settings, "SERVICE_NAME", "")
    monkeypatch.setattr(
        fastapi_app_graphql.auth_manager.authentication,
        "authenticate",
        AsyncMock(return_value=OIDCUserModel({"sub": "reader"})),
    )
    monkeypatch.setattr(fastapi_app_graphql.auth_manager, "graphql_authorization", authorization)
    return authorization


def _query(test_client_graphql, query: str) -> dict:
    response = test_client_graphql.post(
        GRAPHQL_ENDPOINT,
        content=json.dumps({"query": query}).encode(),
        headers={**GRAPHQL_HEADERS, "Authorization": "Bearer dummy"},
    )
    assert HTTPStatus.OK == response.status_code
    return response.json()


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("{ settings { engineSettings { globalLock } } }", id="no-alias"),
        pytest.param("{ processes: settings { engineSettings { globalLock } } }", id="alias-to-allowed-path"),
        pytest.param("{ processes: settings { __typename } }", id="alias-typename-only"),
        pytest.param(
            "{ ...F } fragment F on Query { processes: settings { engineSettings { globalLock } } }",
            id="alias-in-named-fragment",
        ),
        pytest.param(
            "{ ... on Query { processes: settings { engineSettings { globalLock } } } }", id="alias-in-inline-fragment"
        ),
    ],
)
def test_aliased_query_is_authorized_on_the_schema_field(test_client_graphql, graphql_authorization, query):
    result = _query(test_client_graphql, query)

    assert result["data"] is None
    assert result["errors"][0]["message"] == "User is not authorized to query `/settings/`"
    assert graphql_authorization.requested == [("/settings/", "QUERY")]


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("{ processes { page { processId } } }", id="no-alias"),
        pytest.param("{ myProcesses: processes { page { processId } } }", id="alias"),
    ],
)
def test_alias_on_allowed_query_is_allowed(test_client_graphql, graphql_authorization, query):
    result = _query(test_client_graphql, query)

    assert "errors" not in result
    assert graphql_authorization.requested == [("/processes/", "QUERY")]


def test_alias_on_allowed_settings_is_allowed(test_client_graphql, graphql_authorization):
    graphql_authorization.allowed_paths = {"/settings/"}

    result = _query(test_client_graphql, "{ processes: settings { engineSettings { globalLock } } }")

    assert "errors" not in result
    assert result["data"]["processes"]["engineSettings"]["globalLock"] is False
    assert graphql_authorization.requested == [("/settings/", "QUERY")]
