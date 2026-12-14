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

"""Federation root fields `_entities` and `_service` must require authentication (GHSA-pjxv-rv84-vww3).

Note: the subscription fixture must come before `test_client_graphql` in a test signature, otherwise the domain types
are not registered in the GraphQL schema yet.
"""

import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest

from oauth2_lib.fastapi import OIDCUserModel
from oauth2_lib.settings import oauth2lib_settings

GQL = "/api/graphql"
ZERO_UUID = "00000000-0000-0000-0000-000000000000"


def to_literal(value) -> str:
    """Render a JSON value as a GraphQL input literal (object keys unquoted)."""
    match value:
        case dict():
            return "{" + ", ".join(f"{key}: {to_literal(item)}" for key, item in value.items()) + "}"
        case list():
            return "[" + ", ".join(map(to_literal, value)) + "]"
        case _:
            return json.dumps(value)


def subscription_representation(subscription_id) -> dict:
    return {
        "__typename": "Subscription",
        "subscriptionId": str(subscription_id),
        "customerId": "x",
        "description": "x",
        "status": "active",
        "insync": True,
        "version": 1,
        "startDate": None,
        "endDate": None,
        "note": None,
    }


def product_block_representation(owner_subscription_id) -> dict:
    return {
        "__typename": "GenericProductBlockOneInactive",
        "subscriptionInstanceId": ZERO_UUID,
        "ownerSubscriptionId": str(owner_subscription_id),
        "name": "x",
        "label": None,
        "title": None,
        "rt1": None,
    }


ENTITY_CASES = [
    pytest.param(
        subscription_representation,
        "Subscription",
        "metadata productBlockInstances { productBlockInstanceValues }",
        id="subscription",
    ),
    pytest.param(
        product_block_representation,
        "GenericProductBlockOneInactive",
        "subscription { subscriptionId customerId description status }",
        id="product-block",
    ),
]


def entities_query(representation: dict, typename: str, selection: str) -> str:
    return f"{{ _entities(representations: [{to_literal(representation)}]) {{ ... on {typename} {{ {selection} }} }} }}"


SERVICE_QUERY = "{ _service { sdl } }"


@contextmanager
def oauth(
    fastapi_app,
    *,
    active: bool,
    authorization_active: bool = False,
    user: OIDCUserModel | None = None,
    allowed: bool = True,
):
    """Configure oauth2-lib; `user` is what a valid token resolves to (None means invalid or no token).

    Yields the mocked authorization decision, which returns `allowed` for every path.
    """
    authenticate = AsyncMock(return_value=user)
    authorize = AsyncMock(return_value=allowed)
    with (
        patch.multiple(
            oauth2lib_settings, OAUTH2_ACTIVE=active, OAUTH2_AUTHORIZATION_ACTIVE=authorization_active, SERVICE_NAME=""
        ),
        patch.object(fastapi_app.auth_manager.authentication, "authenticate", authenticate),
        patch.object(fastapi_app.auth_manager.graphql_authorization, "authorize", authorize),
    ):
        yield authorize


def post(client, query: str, authorization: bool = False) -> dict:
    headers = {"Authorization": "Bearer dummy"} if authorization else {}
    response = client.post(GQL, json={"query": query}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def assert_not_authenticated(body: dict) -> None:
    assert body["data"] is None
    assert [error["message"] for error in body["errors"]] == ["User is not authenticated"]
    assert [error["extensions"]["error_type"] for error in body["errors"]] == ["not_authenticated"]


@pytest.mark.parametrize("representation_factory,typename,selection", ENTITY_CASES)
def test_entities_unauthenticated_returns_no_data(
    generic_subscription_1, test_client_graphql, fastapi_app, representation_factory, typename, selection
):
    query = entities_query(representation_factory(generic_subscription_1), typename, selection)

    with oauth(fastapi_app, active=True):
        body = post(test_client_graphql, query)

    assert_not_authenticated(body)


@pytest.mark.parametrize("authorization_active", [False, True])
@pytest.mark.parametrize("representation_factory,typename,selection", ENTITY_CASES)
def test_entities_invalid_token_returns_no_data(
    generic_subscription_1,
    test_client_graphql,
    fastapi_app,
    representation_factory,
    typename,
    selection,
    authorization_active,
):
    """A token that the authentication backend rejects is treated like no token."""
    query = entities_query(representation_factory(generic_subscription_1), typename, selection)

    with oauth(fastapi_app, active=True, authorization_active=authorization_active, user=None):
        body = post(test_client_graphql, query, authorization=True)

    assert_not_authenticated(body)


def assert_not_authorized(body: dict, path: str) -> None:
    assert body["data"] is None
    assert [error["message"] for error in body["errors"]] == [f"User is not authorized to query `{path}`"]
    assert [error["extensions"]["error_type"] for error in body["errors"]] == ["not_authorized"]


@pytest.mark.parametrize("representation_factory,typename,selection", ENTITY_CASES)
def test_entities_authenticated_but_not_authorized_returns_no_data(
    generic_subscription_1, test_client_graphql, fastapi_app, representation_factory, typename, selection
):
    """A user whose policy denies the query still cannot read the data through `_entities`."""
    query = entities_query(representation_factory(generic_subscription_1), typename, selection)

    with oauth(
        fastapi_app, active=True, authorization_active=True, user=OIDCUserModel({"sub": "user"}), allowed=False
    ) as authorize:
        body = post(test_client_graphql, query, authorization=True)

    assert_not_authorized(body, "/_entities/")
    authorize.assert_awaited_once()
    assert authorize.await_args.args[:2] == ("/_entities/", "QUERY")


def test_service_authenticated_but_not_authorized_returns_no_data(
    generic_subscription_1, test_client_graphql, fastapi_app
):
    with oauth(
        fastapi_app, active=True, authorization_active=True, user=OIDCUserModel({"sub": "user"}), allowed=False
    ) as authorize:
        body = post(test_client_graphql, SERVICE_QUERY, authorization=True)

    assert_not_authorized(body, "/_service/")
    assert authorize.await_args.args[:2] == ("/_service/", "QUERY")


def test_entities_unauthenticated_is_not_authorized_first(generic_subscription_1, test_client_graphql, fastapi_app):
    """Authentication is checked before authorization, so an anonymous caller is never evaluated by the policy."""
    query = entities_query(subscription_representation(generic_subscription_1), "Subscription", "metadata")

    with oauth(fastapi_app, active=True, authorization_active=True, user=None) as authorize:
        body = post(test_client_graphql, query)

    assert_not_authenticated(body)
    authorize.assert_not_awaited()


def test_service_unauthenticated_returns_no_data(generic_subscription_1, test_client_graphql, fastapi_app):
    with oauth(fastapi_app, active=True):
        body = post(test_client_graphql, SERVICE_QUERY)

    assert_not_authenticated(body)


@pytest.mark.parametrize("authorization_active", [False, True], ids=["authn-only", "authn-and-authz"])
def test_service_authenticated_returns_sdl(
    generic_subscription_1, test_client_graphql, fastapi_app, authorization_active
):
    with oauth(
        fastapi_app, active=True, authorization_active=authorization_active, user=OIDCUserModel({"sub": "user"})
    ):
        body = post(test_client_graphql, SERVICE_QUERY, authorization=True)

    assert "errors" not in body
    assert "union _Entity" in body["data"]["_service"]["sdl"]


def test_service_oauth_inactive_returns_sdl(generic_subscription_1, test_client_graphql, fastapi_app):
    with oauth(fastapi_app, active=False):
        body = post(test_client_graphql, SERVICE_QUERY)

    assert "errors" not in body
    assert "union _Entity" in body["data"]["_service"]["sdl"]


@pytest.mark.parametrize(
    "oauth_settings",
    [
        pytest.param({"active": True, "user": OIDCUserModel({"sub": "user"})}, id="authenticated"),
        pytest.param(
            {"active": True, "authorization_active": True, "user": OIDCUserModel({"sub": "user"})},
            id="authenticated-and-authorized",
        ),
        pytest.param({"active": False}, id="oauth-inactive"),
    ],
)
@pytest.mark.parametrize(
    "representation_factory,typename,selection,expected",
    [
        pytest.param(
            subscription_representation,
            "Subscription",
            "metadata productBlockInstances { productBlockInstanceValues }",
            {"metadata": {"description": "Some metadata description"}},
            id="subscription",
        ),
        pytest.param(
            product_block_representation,
            "GenericProductBlockOneInactive",
            "subscription { description }",
            {"subscription": {"description": "Generic Subscription One"}},
            id="product-block",
        ),
    ],
)
def test_entities_authenticated_still_resolves(
    generic_subscription_1,
    test_client_graphql,
    fastapi_app,
    oauth_settings,
    representation_factory,
    typename,
    selection,
    expected,
):
    query = entities_query(representation_factory(generic_subscription_1), typename, selection)

    with oauth(fastapi_app, **oauth_settings):
        body = post(test_client_graphql, query, authorization=True)

    assert "errors" not in body
    (entity,) = body["data"]["_entities"]
    assert expected.items() <= entity.items()


@pytest.mark.parametrize(
    "oauth_settings",
    [
        pytest.param({"active": True, "user": OIDCUserModel({"sub": "user"})}, id="authenticated"),
        pytest.param(
            {"active": True, "authorization_active": True, "user": OIDCUserModel({"sub": "user"})},
            id="authenticated-and-authorized",
        ),
        pytest.param({"active": False}, id="oauth-inactive"),
    ],
)
def test_subscription_query_with_protected_fields_still_works(
    generic_subscription_1, test_client_graphql, fastapi_app, oauth_settings
):
    """The fields that are now individually protected keep working below the authenticated root field."""
    query = f"""{{ subscription(id: "{generic_subscription_1}") {{
        description _schema metadata lastValidatedAt productBlockInstances {{ productBlockInstanceValues }}
        product {{ name }} fixedInputs customerDescriptions {{ description }}
        ... on GenericProductOneSubscription {{ pb1 {{ subscription {{ description }} }} }}
    }} }}"""

    with oauth(fastapi_app, **oauth_settings):
        body = post(test_client_graphql, query, authorization=True)

    assert "errors" not in body, body
    subscription = body["data"]["subscription"]
    assert subscription["description"] == "Generic Subscription One"
    assert subscription["metadata"] == {"description": "Some metadata description"}
    assert subscription["pb1"]["subscription"]["description"] == "Generic Subscription One"
