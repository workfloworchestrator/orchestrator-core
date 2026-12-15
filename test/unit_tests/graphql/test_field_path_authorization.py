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
"""Aliases in a query must not change the path that is authorized (GHSA-hcm8-vr94-fx3q).

These tests run against whatever oauth2-lib is installed: before 3.2.1 `orchestrator.core.graphql` patches it, from
3.2.1 on oauth2-lib itself authorizes on schema field names.
"""

import importlib.metadata
import re
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import asyncstdlib
import pytest
import strawberry
import structlog
from fastapi import FastAPI
from graphql import FragmentDefinitionNode, build_schema, parse
from graphql.pyutils import Path
from packaging.version import Version
from starlette.testclient import TestClient
from strawberry.fastapi import GraphQLRouter

import orchestrator.core.graphql  # noqa: F401  (applies the oauth2-lib patch)
from oauth2_lib import strawberry as oauth2_strawberry
from oauth2_lib.fastapi import AuthManager, GraphqlAuthorization, OIDCUserModel, RequestPath
from oauth2_lib.settings import oauth2lib_settings
from oauth2_lib.strawberry import OauthContext, authenticated_field, authenticated_mutation_field
from orchestrator.core.graphql import field_path_authorization
from orchestrator.core.graphql.field_path_authorization import (
    FIXED_OAUTH2_LIB_VERSION,
    UNRESOLVABLE_FIELD_PATH,
    UnresolvablePathError,
    get_field_path,
    installed_oauth2_lib_version,
    patch_oauth2_lib_field_paths,
)

ALLOWED = {
    ("/book/", "QUERY"),
    ("/book/title/", "QUERY"),
    ("/books/", "QUERY"),
    ("/books/0/title/", "QUERY"),
    ("/books/1/title/", "QUERY"),
    ("/shelf/", "QUERY"),
    ("/shelf/0/title/", "QUERY"),
    ("/shelf/1/title/", "QUERY"),
    ("/addBook", "POST"),
}

OAUTH2_LIB_ALREADY_FIXED = installed_oauth2_lib_version() >= FIXED_OAUTH2_LIB_VERSION


class RecordingAuthorization(GraphqlAuthorization):
    """Allows only the paths in ALLOWED (or everything when `allow_all`) and records every path it is asked about."""

    def __init__(self) -> None:
        self.requested: list[tuple[str, str]] = []
        self.allow_all = False

    async def authorize(self, request: RequestPath, method: str, user: OIDCUserModel) -> bool | None:
        self.requested.append((request, method))
        return self.allow_all or (request, method) in ALLOWED


@pytest.fixture
def authorization():
    return RecordingAuthorization()


@strawberry.interface
class ShelfItem:
    @authenticated_field("title")  # type: ignore[untyped-decorator]
    def title(self) -> str:
        return f"public {type(self).__name__} title"


@strawberry.type
class BookType(ShelfItem):
    @authenticated_field("isbn")  # type: ignore[untyped-decorator]
    def isbn(self) -> str:
        return "secret isbn"


@strawberry.type
class MagazineType(ShelfItem):
    @authenticated_field("issn")  # type: ignore[untyped-decorator]
    def issn(self) -> str:
        return "secret issn"


@strawberry.type
class Query:
    @authenticated_field("allowed")  # type: ignore[untyped-decorator]
    def book(self) -> BookType:
        return BookType()

    @authenticated_field("allowed list")  # type: ignore[untyped-decorator]
    def books(self) -> list[BookType]:
        return [BookType(), BookType()]

    @authenticated_field("not allowed")  # type: ignore[untyped-decorator]
    def secret_book(self) -> BookType:
        return BookType()

    @authenticated_field("allowed interface list")  # type: ignore[untyped-decorator]
    def shelf(self) -> list[ShelfItem]:
        return [BookType(), MagazineType()]


@strawberry.type
class Mutation:
    @authenticated_mutation_field("allowed")  # type: ignore[untyped-decorator]
    def add_book(self) -> BookType:
        return BookType()

    @authenticated_mutation_field("not allowed")  # type: ignore[untyped-decorator]
    def delete_book(self) -> BookType:
        return BookType()


class UserContext(OauthContext):
    @asyncstdlib.cached_property
    async def get_current_user(self) -> OIDCUserModel | None:
        return OIDCUserModel({"sub": "reader"})


@pytest.fixture
def graphql_client(authorization, monkeypatch):
    def get_context() -> OauthContext:
        auth_manager = AuthManager()
        auth_manager.graphql_authorization = authorization
        return UserContext(auth_manager=auth_manager)

    app = FastAPI()
    schema = strawberry.Schema(query=Query, mutation=Mutation, types=[BookType, MagazineType])
    app.include_router(GraphQLRouter(schema, context_getter=get_context), prefix="/graphql")

    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_ACTIVE", True)
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_AUTHORIZATION_ACTIVE", True)
    monkeypatch.setattr(oauth2lib_settings, "MUTATIONS_ENABLED", True)
    monkeypatch.setattr(oauth2lib_settings, "SERVICE_NAME", "")
    return TestClient(app)


def _post(client: TestClient, query: str) -> dict[str, Any]:
    response = client.post("/graphql", json={"query": query})
    assert response.status_code == 200
    response_data: dict[str, Any] = response.json()
    return response_data


def test_orchestrator_graphql_patches_old_oauth2_lib():
    patched = oauth2_strawberry.get_query_path is field_path_authorization.get_query_path
    assert patched is not OAUTH2_LIB_ALREADY_FIXED
    assert (oauth2_strawberry.get_mutation_path is field_path_authorization.get_mutation_path) is not (
        OAUTH2_LIB_ALREADY_FIXED
    )


@pytest.mark.parametrize(
    "query, expected_data",
    [
        pytest.param("{ book { title } }", {"book": {"title": "public BookType title"}}, id="no-alias"),
        pytest.param(
            "{ myBook: book { myTitle: title } }",
            {"myBook": {"myTitle": "public BookType title"}},
            id="alias-on-allowed-fields",
        ),
        pytest.param("{ books { title } }", {"books": [{"title": "public BookType title"}] * 2}, id="list"),
        pytest.param(
            "{ ... on Query { book { ...F } } } fragment F on BookType { title }",
            {"book": {"title": "public BookType title"}},
            id="fragments",
        ),
        pytest.param(
            "{ shelf { ... on BookType { title } ... on MagazineType { title } } }",
            {"shelf": [{"title": "public BookType title"}, {"title": "public MagazineType title"}]},
            id="type-conditions",
        ),
        pytest.param(
            "{ shelf { ... on ShelfItem { name: title } } }",
            {"shelf": [{"name": "public BookType title"}, {"name": "public MagazineType title"}]},
            id="alias-in-interface-fragment",
        ),
        pytest.param(
            "mutation { added: addBook { __typename } }", {"added": {"__typename": "BookType"}}, id="mutation"
        ),
    ],
)
def test_aliases_on_allowed_fields_are_allowed(graphql_client, query, expected_data):
    response_data = _post(graphql_client, query)

    assert "errors" not in response_data
    assert response_data["data"] == expected_data


@pytest.mark.parametrize(
    "query, expected_path",
    [
        pytest.param("{ secretBook { title } }", "/secretbook/", id="no-alias"),
        pytest.param("{ book: secretBook { title } }", "/secretbook/", id="alias"),
        pytest.param("{ book: secretBook { __typename } }", "/secretbook/", id="alias-typename-only"),
        pytest.param(
            "{ ...F } fragment F on Query { book: secretBook { title } }", "/secretbook/", id="alias-in-named-fragment"
        ),
        pytest.param("{ ... on Query { book: secretBook { title } } }", "/secretbook/", id="alias-in-inline-fragment"),
        pytest.param(
            "{ ...F } fragment F on Query { ... on Query { book: secretBook { title } } }",
            "/secretbook/",
            id="alias-in-nested-fragments",
        ),
        pytest.param("{ book { title: isbn } }", "/book/isbn/", id="nested-alias"),
        pytest.param("{ book { ...F } } fragment F on BookType { title: isbn }", "/book/isbn/", id="nested-fragment"),
        pytest.param("{ books { title: isbn } }", "/books/0/isbn/", id="nested-list-alias"),
        pytest.param(
            "{ shelf { ... on BookType { title: isbn } ... on MagazineType { title } } }",
            "/shelf/0/isbn/",
            id="interface-list-first-type",
        ),
        pytest.param(
            "{ shelf { ... on BookType { title } ... on MagazineType { title: issn } } }",
            "/shelf/1/issn/",
            id="interface-list-second-type",
        ),
        pytest.param("{ shelf: secretBook { ... on ShelfItem { title } } }", "/secretbook/", id="alias-shadows-field"),
    ],
)
def test_aliased_queries_are_authorized_on_field_names(graphql_client, authorization, query, expected_path):
    response_data = _post(graphql_client, query)

    assert (expected_path, "QUERY") in authorization.requested
    assert response_data["data"] is None
    assert response_data["errors"][0]["message"] == f"User is not authorized to query `{expected_path}`"


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("mutation { deleteBook { __typename } }", id="no-alias"),
        pytest.param("mutation { addBook: deleteBook { __typename } }", id="alias"),
        pytest.param("mutation { addBook: deleteBook { ... on BookType { title } } }", id="alias-with-fragment"),
        pytest.param(
            "mutation { ...M } fragment M on Mutation { addBook: deleteBook { __typename } }", id="alias-in-fragment"
        ),
    ],
)
def test_aliased_mutations_are_authorized_on_field_names(graphql_client, authorization, query):
    response_data = _post(graphql_client, query)

    assert authorization.requested == [("/deleteBook", "POST")]
    assert response_data["data"] is None
    assert response_data["errors"][0]["message"] == "User is not authorized to execute mutation `/deleteBook`"


@pytest.mark.parametrize(
    "service_name, query, expected_requested",
    [
        pytest.param("", "{ book { title } }", ["/book/", "/book/title/"], id="query"),
        pytest.param(
            "my-service", "{ book { title } }", ["/my-service/book/", "/my-service/book/title/"], id="service"
        ),
        pytest.param(
            "My-Service",
            "{ books { title } }",
            ["/my-service/books/", "/my-service/books/0/title/", "/my-service/books/1/title/"],
            id="lowercased-service",
        ),
        pytest.param("", "{ shelf { title } }", ["/shelf/", "/shelf/0/title/", "/shelf/1/title/"], id="interface-list"),
    ],
)
def test_paths_of_queries_without_aliases_are_unchanged(
    graphql_client, authorization, monkeypatch, service_name, query, expected_requested
):
    monkeypatch.setattr(oauth2lib_settings, "SERVICE_NAME", service_name)
    authorization.allow_all = True

    _post(graphql_client, query)

    assert [path for path, _ in authorization.requested] == expected_requested


@pytest.mark.parametrize(
    "service_name, expected_path",
    [
        pytest.param("", "/addBook", id="no-service"),
        pytest.param("my-service", "/my-service/addBook", id="service-keeps-case"),
    ],
)
def test_paths_of_mutations_without_aliases_are_unchanged(
    graphql_client, authorization, monkeypatch, service_name, expected_path
):
    monkeypatch.setattr(oauth2lib_settings, "SERVICE_NAME", service_name)
    authorization.allow_all = True

    _post(graphql_client, "mutation { addBook { __typename } }")

    assert authorization.requested == [(expected_path, "POST")]


def _repeated_spreads(depth: int, selection: str) -> str:
    """A query where every fragment spreads the next one twice: ``2 ** depth`` paths to the final fragment."""
    spreads = [f"fragment F{level} on Query {{ ...F{level + 1} ...F{level + 1} }}" for level in range(depth)]
    return " ".join(["{ ...F0 }", *spreads, f"fragment F{depth} on Query {{ {selection} }}"])


@pytest.mark.parametrize(
    "selection, expected_data, expected_denied_path",
    [
        pytest.param("book { title }", {"book": {"title": "public BookType title"}}, None, id="no-alias"),
        pytest.param(
            "myBook: book { myTitle: title }", {"myBook": {"myTitle": "public BookType title"}}, None, id="alias"
        ),
        pytest.param("book: secretBook { title }", None, "/secretbook/", id="denied-alias"),
        pytest.param("book { title: isbn }", None, "/book/isbn/", id="denied-nested-alias"),
    ],
)
def test_repeated_spreads_of_nested_fragments_are_resolved_without_exponential_work(
    graphql_client, authorization, selection, expected_data, expected_denied_path
):
    depth = 30  # 2 ** 30 expansions would not finish
    with mock.patch.object(
        field_path_authorization, "_field_nodes_for_key", wraps=field_path_authorization._field_nodes_for_key
    ) as field_nodes_for_key:
        response_data = _post(graphql_client, _repeated_spreads(depth, selection))

    # Each fragment is expanded once per path entry and authorized field, not once per way to reach it.
    assert field_nodes_for_key.call_count < 20 * (depth + 1)
    if expected_denied_path is None:
        assert "errors" not in response_data
        assert response_data["data"] == expected_data
    else:
        assert (expected_denied_path, "QUERY") in authorization.requested
        assert response_data["errors"][0]["message"] == f"User is not authorized to query `{expected_denied_path}`"
        assert response_data["data"] is None


# Patched path functions, independent of the installed oauth2-lib


@pytest.fixture
def patched_oauth2_lib(monkeypatch):
    """Make oauth2-lib behave as if it is < 3.2.1 and use the shim, whatever version is installed."""
    monkeypatch.setattr(field_path_authorization, "installed_oauth2_lib_version", lambda: Version("2.7.0"))
    monkeypatch.setattr(oauth2_strawberry, "get_query_path", lambda info: "original")
    monkeypatch.setattr(oauth2_strawberry, "get_mutation_path", lambda info: "original")


def test_unresolvable_query_path_is_denied_without_raising(
    graphql_client, authorization, patched_oauth2_lib, monkeypatch
):
    patch_oauth2_lib_field_paths()
    monkeypatch.setattr(oauth2lib_settings, "SERVICE_NAME", "svc")

    with (
        mock.patch.object(field_path_authorization, "get_field_path", side_effect=UnresolvablePathError("boom")),
        structlog.testing.capture_logs() as logs,
    ):
        response_data = _post(graphql_client, "{ book { title } }")

    assert authorization.requested == [(f"/svc/{UNRESOLVABLE_FIELD_PATH}/", "QUERY")]
    assert response_data["data"] is None
    assert response_data["errors"][0]["message"] == f"User is not authorized to query `/svc/{UNRESOLVABLE_FIELD_PATH}/`"
    assert [(log["log_level"], log["error"]) for log in logs if log["log_level"] == "warning"] == [("warning", "boom")]


SCHEMA = build_schema("type Query { x: String }")


def _raw_info(query: str, path: Path, field_name: str) -> Any:
    operation, *fragments = parse(query).definitions
    return SimpleNamespace(
        operation=operation,
        fragments={cast(FragmentDefinitionNode, fragment).name.value: fragment for fragment in fragments},
        schema=SCHEMA,
        path=path,
        field_name=field_name,
    )


@pytest.mark.parametrize(
    "query, path, field_name, message",
    [
        pytest.param("{ a: x }", Path(None, "a", None), "x", "has no parent type", id="no-parent-type"),
        pytest.param("{ a: x }", Path(None, "b", "Query"), "b", "resolves to fields []", id="key-not-in-operation"),
        pytest.param("{ a: x a: y }", Path(None, "a", "Query"), "x", "resolves to fields ['x', 'y']", id="two-fields"),
        pytest.param("{ a: x }", Path(None, "a", "Query"), "y", "does not end in field 'y'", id="other-field-name"),
        pytest.param("{ a: x }", Path(None, 0, None), "x", "does not end in field 'x'", id="index-only"),
    ],
)
def test_unresolvable_paths_raise(query, path, field_name, message):
    with pytest.raises(UnresolvablePathError, match=re.escape(message)):
        get_field_path(SimpleNamespace(_raw_info=_raw_info(query, path, field_name)))


@pytest.mark.parametrize(
    "query, path, field_name, expected",
    [
        pytest.param("{ a: x }", Path(None, "a", "Query"), "x", "x", id="alias"),
        pytest.param("{ x }", Path(None, "x", "Query"), "x", "x", id="no-alias"),
        pytest.param("{ ... { a: x } }", Path(None, "a", "Query"), "x", "x", id="inline-fragment-without-condition"),
        pytest.param(
            "{ a: x { b: y } }",
            Path(Path(None, "a", "Query"), "b", "T"),
            "y",
            "x/y",
            id="nested",
        ),
        pytest.param(
            "{ a: x { b: y } }",
            Path(Path(Path(None, "a", "Query"), 3, None), "b", "T"),
            "y",
            "x/3/y",
            id="list-index",
        ),
        pytest.param(
            "{ ...F ...F } fragment F on Query { a: x }", Path(None, "a", "Query"), "x", "x", id="fragment-spread-twice"
        ),
        pytest.param("{ ...Missing a: x }", Path(None, "a", "Query"), "x", "x", id="unknown-fragment-ignored"),
    ],
)
def test_field_path_resolves_aliases(query, path, field_name, expected):
    assert get_field_path(SimpleNamespace(_raw_info=_raw_info(query, path, field_name))) == expected


# Version check


@pytest.mark.parametrize(
    "installed, expected_patched",
    [
        pytest.param("2.6.1", True, id="2.6.1"),
        pytest.param("2.7.0", True, id="2.7.0"),
        pytest.param("3.0.0", True, id="3.0.0"),
        pytest.param("3.2.0", True, id="3.2.0"),
        pytest.param("3.2.1.dev0", True, id="3.2.1-dev"),
        pytest.param("3.2.1rc1", True, id="3.2.1-rc"),
        pytest.param("3.2.1", False, id="3.2.1"),
        pytest.param("3.2.2", False, id="3.2.2"),
        pytest.param("3.10.0", False, id="3.10.0"),
        pytest.param("4.0.0", False, id="4.0.0"),
    ],
)
def test_patch_is_applied_only_below_fixed_oauth2_lib_version(monkeypatch, installed, expected_patched):
    original_get_query_path, original_get_mutation_path = object(), object()
    monkeypatch.setattr(oauth2_strawberry, "get_query_path", original_get_query_path)
    monkeypatch.setattr(oauth2_strawberry, "get_mutation_path", original_get_mutation_path)
    version_lookup = mock.Mock(return_value=installed)
    monkeypatch.setattr(importlib.metadata, "version", version_lookup)

    patched = patch_oauth2_lib_field_paths()

    version_lookup.assert_called_once_with("oauth2-lib")
    assert patched is expected_patched
    assert (oauth2_strawberry.get_query_path is field_path_authorization.get_query_path) is expected_patched
    assert (oauth2_strawberry.get_mutation_path is field_path_authorization.get_mutation_path) is expected_patched
    assert (oauth2_strawberry.get_query_path is original_get_query_path) is not expected_patched
    assert (oauth2_strawberry.get_mutation_path is original_get_mutation_path) is not expected_patched


def test_patch_is_idempotent(patched_oauth2_lib):
    assert patch_oauth2_lib_field_paths() is True
    assert patch_oauth2_lib_field_paths() is True

    assert oauth2_strawberry.get_query_path is field_path_authorization.get_query_path
