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

"""A response key (alias) must not change the path that GraphQL authorization checks (GHSA-hcm8-vr94-fx3q).

oauth2-lib < 3.2.1 built the policy path from the response key, so `{ processes: settings { ... } }` was authorized
as `/processes/` while resolving `settings`. This guards the dependency fix from the core side.
"""

from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest

from oauth2_lib.fastapi import OIDCUserModel
from oauth2_lib.settings import oauth2lib_settings

GQL = "/api/graphql"
ALLOWED_PATH = "/processes/"


@contextmanager
def authorization_allowing_only(fastapi_app, allowed_path: str):
    """Activate authentication and authorization with an authorizer that only allows `allowed_path`.

    Yields the mocked authorizer so the tests can inspect which paths were evaluated.
    """

    async def authorize(path: str, *_args, **_kwargs) -> bool:
        return path == allowed_path

    authorizer = AsyncMock(side_effect=authorize)
    with (
        patch.multiple(oauth2lib_settings, OAUTH2_ACTIVE=True, OAUTH2_AUTHORIZATION_ACTIVE=True, SERVICE_NAME=""),
        patch.object(
            fastapi_app.auth_manager.authentication, "authenticate", AsyncMock(return_value=OIDCUserModel({"sub": "u"}))
        ),
        patch.object(fastapi_app.auth_manager.graphql_authorization, "authorize", authorizer),
    ):
        yield authorizer


def post(client, query: str) -> dict:
    response = client.post(GQL, json={"query": query}, headers={"Authorization": "Bearer dummy"})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    "query,denied_path",
    [
        pytest.param("{ settings { cacheNames } }", "/settings/", id="no-alias"),
        pytest.param("{ processes: settings { cacheNames } }", "/settings/", id="alias-of-allowed-field"),
        pytest.param("{ a: settings { cacheNames } b: settings { cacheNames } }", "/settings/", id="repeated-alias"),
    ],
)
def test_alias_cannot_borrow_the_path_of_an_allowed_field(test_client_graphql, fastapi_app, query, denied_path):
    """The authorized path is the schema field `settings`, never the alias `processes` that the policy allows."""
    with authorization_allowing_only(fastapi_app, ALLOWED_PATH) as authorizer:
        body = post(test_client_graphql, query)

    assert body["data"] is None
    assert [error["extensions"]["error_type"] for error in body["errors"]] == ["not_authorized"]
    assert [error["message"] for error in body["errors"]] == [f"User is not authorized to query `{denied_path}`"]
    assert {call.args[0] for call in authorizer.await_args_list} == {denied_path}


def test_allowed_field_is_still_authorized(test_client_graphql, fastapi_app):
    """Control: the field that the policy allows is resolved, so the denials above are due to the path only."""
    with authorization_allowing_only(fastapi_app, ALLOWED_PATH) as authorizer:
        body = post(test_client_graphql, "{ processes(first: 1) { page { processId } } }")

    assert "errors" not in body, body
    assert body["data"]["processes"]["page"] == []
    assert {call.args[0] for call in authorizer.await_args_list} >= {ALLOWED_PATH}
