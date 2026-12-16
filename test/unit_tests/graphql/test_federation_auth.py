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

"""Authentication of the federation root fields and of the entity fields (GHSA-pjxv-rv84-vww3)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import strawberry
from graphql import parse
from graphql.pyutils import Path

from oauth2_lib.fastapi import OIDCUserModel
from oauth2_lib.settings import oauth2lib_settings
from oauth2_lib.strawberry import IsAuthenticatedForQuery, IsAuthorizedForQuery
from orchestrator.core.graphql.schema import OrchestratorSchema, _require_permissions
from orchestrator.core.graphql.schemas.process import ProcessType
from orchestrator.core.graphql.schemas.product_block import BaseProductBlockType
from orchestrator.core.graphql.schemas.subscription import SubscriptionInterface

USER = OIDCUserModel({"sub": "user"})


class FakeContext:
    """Stands in for `OauthContext`: `get_current_user` is awaitable, like the cached property of oauth2-lib."""

    def __init__(self, user: OIDCUserModel | None, allowed: bool = True) -> None:
        self.user = user
        self.authorize = AsyncMock(return_value=allowed)
        self.auth_manager = SimpleNamespace(graphql_authorization=SimpleNamespace(authorize=self.authorize))

    @property
    def get_current_user(self):
        async def current_user() -> OIDCUserModel | None:
            return self.user

        return current_user()


@strawberry.federation.type(keys=["id"])
class Thing:
    id: strawberry.ID
    name: str


@strawberry.type
class Query:
    @strawberry.field
    def things(self) -> list[Thing]:
        return []


@strawberry.type
class QueryWithoutEntities:
    @strawberry.field
    def hello(self) -> str:
        return "hello"


@pytest.fixture
def schema() -> OrchestratorSchema:
    return OrchestratorSchema(query=Query)


def thing_variables() -> dict:
    """Fresh on every call: strawberry's entities resolver pops `__typename` from the representations."""
    return {"r": [{"__typename": "Thing", "id": "1", "name": "secret"}]}


ENTITIES_QUERY = "query($r: [_Any!]!) { _entities(representations: $r) { ... on Thing { name } } }"
SERVICE_QUERY = "{ _service { sdl } }"

NOT_AUTHENTICATED = ("User is not authenticated", "not_authenticated")


@pytest.mark.parametrize(
    ("query", "variables", "extract", "path"),
    [
        pytest.param(ENTITIES_QUERY, thing_variables, lambda data: data["_entities"], "/_entities/", id="_entities"),
        pytest.param(SERVICE_QUERY, dict, lambda data: data["_service"]["sdl"], "/_service/", id="_service"),
    ],
)
@pytest.mark.parametrize(
    ("oauth_active", "authorization_active", "user", "allowed", "expected_error"),
    [
        pytest.param(True, False, None, True, NOT_AUTHENTICATED, id="anonymous"),
        pytest.param(True, True, None, True, NOT_AUTHENTICATED, id="anonymous-authorization-active"),
        pytest.param(True, False, USER, True, None, id="authenticated"),
        pytest.param(True, False, USER, False, None, id="authenticated-authorization-inactive-ignores-policy"),
        pytest.param(True, True, USER, True, None, id="authenticated-authorized"),
        pytest.param(
            True,
            True,
            USER,
            False,
            ("User is not authorized to query `{path}`", "not_authorized"),
            id="authenticated-not-authorized",
        ),
        pytest.param(False, False, None, True, None, id="oauth-inactive-anonymous"),
        pytest.param(False, True, None, False, None, id="oauth-inactive-ignores-authorization"),
    ],
)
async def test_federation_root_fields_require_permissions(
    schema, query, variables, extract, path, oauth_active, authorization_active, user, allowed, expected_error
):
    context = FakeContext(user, allowed)

    with patch.multiple(
        oauth2lib_settings,
        OAUTH2_ACTIVE=oauth_active,
        OAUTH2_AUTHORIZATION_ACTIVE=authorization_active,
        SERVICE_NAME="",
    ):
        result = await schema.execute(query, variable_values=variables(), context_value=context)

    if expected_error:
        message, error_type = expected_error
        assert result.data is None
        assert [error.message for error in result.errors] == [message.format(path=path)]
        assert [error.extensions for error in result.errors] == [{"error_type": error_type}]
    else:
        assert result.errors is None
        assert extract(result.data)


async def test_authorization_policy_is_asked_for_the_federation_path(schema):
    with patch.multiple(oauth2lib_settings, OAUTH2_ACTIVE=True, OAUTH2_AUTHORIZATION_ACTIVE=True, SERVICE_NAME=""):
        context = FakeContext(USER)
        await schema.execute(ENTITIES_QUERY, variable_values=thing_variables(), context_value=context)

    context.authorize.assert_awaited_once_with("/_entities/", "QUERY", USER)


async def test_service_is_guarded_in_a_schema_without_entities():
    schema = OrchestratorSchema(query=QueryWithoutEntities)

    with patch.object(oauth2lib_settings, "OAUTH2_ACTIVE", True):
        anonymous = await schema.execute(SERVICE_QUERY, context_value=FakeContext(None))
        authenticated = await schema.execute(SERVICE_QUERY, context_value=FakeContext(USER))

    assert anonymous.data is None
    assert [error.message for error in anonymous.errors] == ["User is not authenticated"]
    assert "hello" in authenticated.data["_service"]["sdl"]


async def test_regular_query_fields_are_not_affected(schema):
    with patch.object(oauth2lib_settings, "OAUTH2_ACTIVE", True):
        result = await schema.execute("{ things { name } }", context_value=FakeContext(None))

    assert result.errors is None
    assert result.data == {"things": []}


def raw_info(context: FakeContext, field_name: str = "_entities") -> SimpleNamespace:
    """The parts of a graphql-core `GraphQLResolveInfo` that oauth2-lib reads to resolve the path of a root field."""
    operation = parse(f"{{ {field_name} }}").definitions[0]
    return SimpleNamespace(
        context=context,
        field_name=field_name,
        operation=operation,
        path=Path(None, field_name, "Query"),
        fragments={},
        schema=None,
    )


async def _as_awaitable(value):
    return value


@pytest.mark.parametrize("make_result", [lambda value: value, _as_awaitable], ids=["sync", "async"])
@pytest.mark.parametrize("oauth_active", [True, False])
async def test_require_permissions_passes_arguments_and_result_of_permitted_calls(make_result, oauth_active):
    calls = []

    def resolve(root, info, **arguments):
        calls.append((root, info, arguments))
        return make_result("result")

    info = raw_info(FakeContext(USER))
    with patch.object(oauth2lib_settings, "OAUTH2_ACTIVE", oauth_active):
        result = await _require_permissions(resolve)("root", info, representations=[1])

    assert result == "result"
    assert calls == [("root", info, {"representations": [1]})]


@pytest.mark.parametrize(
    ("user", "allowed", "message"),
    [
        pytest.param(None, True, "not authenticated", id="anonymous"),
        pytest.param(USER, False, "not authorized", id="not-authorized"),
    ],
)
async def test_require_permissions_does_not_call_resolver_when_denied(user, allowed, message):
    calls = []
    info = raw_info(FakeContext(user, allowed))

    with (
        patch.multiple(oauth2lib_settings, OAUTH2_ACTIVE=True, OAUTH2_AUTHORIZATION_ACTIVE=True),
        pytest.raises(Exception, match=message),
    ):
        await _require_permissions(lambda *args, **kwargs: calls.append(args))("root", info)

    assert calls == []


@pytest.mark.parametrize(
    ("strawberry_type", "field_name"),
    [
        pytest.param(SubscriptionInterface, "product_block_instances", id="productBlockInstances"),
        pytest.param(SubscriptionInterface, "metadata", id="metadata"),
        pytest.param(SubscriptionInterface, "schema", id="_schema"),
        pytest.param(SubscriptionInterface, "last_validated_at", id="lastValidatedAt"),
        pytest.param(SubscriptionInterface, "product", id="product"),
        pytest.param(SubscriptionInterface, "fixed_inputs", id="fixedInputs"),
        pytest.param(SubscriptionInterface, "customer_descriptions", id="customerDescriptions"),
        pytest.param(ProcessType, "user_permissions", id="userPermissions"),
        pytest.param(ProcessType, "traceback", id="traceback"),
        pytest.param(BaseProductBlockType, "subscription", id="product-block-subscription"),
    ],
)
def test_database_backed_entity_fields_require_authentication_and_authorization(strawberry_type, field_name):
    """Defense in depth: these fields must not resolve for anonymous users, however the parent object is reached."""
    (field,) = (f for f in strawberry_type.__strawberry_definition__.fields if f.python_name == field_name)

    assert {IsAuthenticatedForQuery, IsAuthorizedForQuery} <= set(field.permission_classes)
