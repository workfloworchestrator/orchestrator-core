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
"""Authorize GraphQL fields on schema field names instead of client aliases (GHSA-hcm8-vr94-fx3q).

oauth2-lib < 3.2.1 builds the policy path of ``IsAuthorizedForQuery`` and ``IsAuthorizedForMutation`` from
``info.path.key``, which is the response key, i.e. the alias chosen by the client. A user who may run one query or
mutation can therefore run any other one by aliasing it to the permitted name (``{ processes: settings { ... } }``).

oauth2-lib 3.2.1 fixes this. For older versions, `patch_oauth2_lib_field_paths` replaces ``get_query_path`` and
``get_mutation_path`` in ``oauth2_lib.strawberry`` by the versions below, which are vendored from oauth2-lib 3.2.1. The
permission classes look both functions up as module globals when a field is resolved, so replacing the module
attributes is enough, also for the fields of downstream orchestrators. The patch does nothing for oauth2-lib >= 3.2.1.

The path shapes of the replacements are identical to the ones of the installed oauth2-lib for non-aliased queries and
mutations, so existing policies keep matching.
"""

import importlib.metadata
from collections.abc import Callable, Iterator
from functools import partial, reduce
from itertools import chain
from typing import NamedTuple

import structlog
from graphql import (
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    GraphQLInterfaceType,
    GraphQLObjectType,
    GraphQLResolveInfo,
    GraphQLSchema,
    GraphQLUnionType,
    InlineFragmentNode,
    SelectionNode,
    SelectionSetNode,
    type_from_ast,
)
from graphql.pyutils import Path
from packaging.version import Version

from oauth2_lib import strawberry as oauth2_strawberry
from oauth2_lib.settings import oauth2lib_settings
from oauth2_lib.strawberry import OauthInfo

logger = structlog.get_logger(__name__)

FIXED_OAUTH2_LIB_VERSION = Version("3.2.1")

# Field names consist of letters, digits and underscores, so no policy can contain this path for a real field.
UNRESOLVABLE_FIELD_PATH = "<unresolvable>"


class UnresolvablePathError(Exception):
    """The field names along a resolver path could not be resolved from the operation."""


class _Resolved(NamedTuple):
    """The field names resolved so far and the selection sets that the next path entry is looked up in."""

    names: tuple[str | int, ...]
    selection_sets: tuple[SelectionSetNode, ...]


def _path_entries(path: Path | None) -> list[Path]:
    """Return the entries of a ``Path`` from the root to the leaf."""
    return [*_path_entries(path.prev), path] if path else []


def _fragment_applies(
    schema: GraphQLSchema, fragment: InlineFragmentNode | FragmentDefinitionNode, type_name: str
) -> bool:
    """Whether the selections of ``fragment`` are executed for an object of runtime type ``type_name``."""
    if not fragment.type_condition:
        return True
    conditional_type = type_from_ast(schema, fragment.type_condition)
    runtime_type = schema.get_type(type_name)
    if conditional_type is runtime_type:
        return True
    return (
        isinstance(conditional_type, GraphQLInterfaceType | GraphQLUnionType)
        and isinstance(runtime_type, GraphQLObjectType)
        and schema.is_sub_type(conditional_type, runtime_type)
    )


def _field_nodes_for_selection(
    raw_info: GraphQLResolveInfo,
    type_name: str,
    response_key: str,
    visited_fragments: set[str],
    selection: SelectionNode,
) -> Iterator[FieldNode]:
    """Yield the field nodes that ``selection`` (following fragments) contributes for ``response_key``."""
    match selection:
        case FieldNode() if (selection.alias or selection.name).value == response_key:
            yield selection
        case InlineFragmentNode() if _fragment_applies(raw_info.schema, selection, type_name):
            yield from _field_nodes_for_key(
                raw_info, selection.selection_set, type_name, response_key, visited_fragments
            )
        case FragmentSpreadNode() if selection.name.value not in visited_fragments:
            fragment = raw_info.fragments.get(selection.name.value)
            if fragment and _fragment_applies(raw_info.schema, fragment, type_name):
                visited_fragments.add(selection.name.value)
                yield from _field_nodes_for_key(
                    raw_info, fragment.selection_set, type_name, response_key, visited_fragments
                )


def _field_nodes_for_key(
    raw_info: GraphQLResolveInfo,
    selection_set: SelectionSetNode,
    type_name: str,
    response_key: str,
    visited_fragments: set[str],
) -> Iterator[FieldNode]:
    """Yield the field nodes in ``selection_set`` (including fragments) that produce ``response_key``.

    ``visited_fragments`` is shared by all calls that collect the nodes for one ``response_key`` and ``type_name``, as
    in graphql-core's ``collect_fields``. A fragment yields the same nodes wherever it is spread, so spreading it
    again is skipped. Without this, repeated spreads of nested fragments (``fragment A { ...B ...B }``,
    ``fragment B { ...C ...C }``, ...) would be expanded exponentially many times.
    """
    return chain.from_iterable(
        map(
            partial(_field_nodes_for_selection, raw_info, type_name, response_key, visited_fragments),
            selection_set.selections,
        )
    )


def _resolve_entry(raw_info: GraphQLResolveInfo, resolved: _Resolved, entry: Path) -> _Resolved:
    """Append the schema field name of the path ``entry`` to ``resolved``.

    Raises:
        UnresolvablePathError: when the entry cannot be matched to exactly one field in the operation.
    """
    if isinstance(entry.key, int):
        return resolved._replace(names=(*resolved.names, entry.key))
    if not entry.typename:
        raise UnresolvablePathError(f"Path entry {entry.key!r} has no parent type")

    visited_fragments: set[str] = set()
    nodes = list(
        chain.from_iterable(
            _field_nodes_for_key(raw_info, selection_set, entry.typename, entry.key, visited_fragments)
            for selection_set in resolved.selection_sets
        )
    )
    field_names = {node.name.value for node in nodes}
    if len(field_names) != 1:
        raise UnresolvablePathError(f"Path entry {entry.key!r} resolves to fields {sorted(field_names)}")
    return _Resolved(
        names=(*resolved.names, field_names.pop()),
        selection_sets=tuple(node.selection_set for node in nodes if node.selection_set),
    )


def _field_names(raw_info: GraphQLResolveInfo) -> tuple[str | int, ...]:
    """Resolve the resolver path to schema field names, ignoring client aliases.

    ``info.path`` holds response keys (aliases). Each string key is looked up in the parent's selection sets of the
    operation, taking fragments into account, to find the field it is an alias for. List indices are kept as-is.

    Raises:
        UnresolvablePathError: when a path entry cannot be matched to a field in the operation.
    """
    names = reduce(
        partial(_resolve_entry, raw_info),
        _path_entries(raw_info.path),
        _Resolved(names=(), selection_sets=(raw_info.operation.selection_set,)),
    ).names
    if not names or names[-1] != raw_info.field_name:
        raise UnresolvablePathError(f"Resolved path {list(names)} does not end in field {raw_info.field_name!r}")
    return names


def get_field_path(info: OauthInfo) -> str:
    """Return the resolver path as schema field names joined by ``/``, e.g. ``subscriptions/page/0/customerId``.

    Unlike the path built from ``info.path`` this is not influenced by aliases in the client's query.

    Raises:
        UnresolvablePathError: when the path cannot be resolved to schema field names.
    """
    # Resolvers wrapped outside strawberry's permission classes (the federation root fields) receive the bare
    # graphql-core info, which has no `_raw_info`.
    raw_info: GraphQLResolveInfo = info._raw_info if hasattr(info, "_raw_info") else info  # type: ignore[assignment]
    return "/".join(str(name) for name in _field_names(raw_info))


def _field_path_or_sentinel(info: OauthInfo) -> str:
    """Return the field path, or `UNRESOLVABLE_FIELD_PATH` (which no policy allows) when it cannot be resolved.

    oauth2-lib < 3.2.1 does not know `UnresolvablePathError`, so this must not raise; the query is denied by the
    authorization policy instead.
    """
    try:
        return get_field_path(info)
    except UnresolvablePathError as exc:
        logger.warning("Denying query: could not resolve the field path", error=str(exc))
        return UNRESOLVABLE_FIELD_PATH


def get_query_path(info: OauthInfo) -> str:
    """Return the lowercased policy path of a query field, prefixed with the oauth2-lib service name."""
    service_name = oauth2lib_settings.SERVICE_NAME
    service_name_path = f"/{service_name}" if service_name else ""
    return f"{service_name_path}/{_field_path_or_sentinel(info)}/".lower()


def get_mutation_path(info: OauthInfo) -> str:
    """Return the policy path of a mutation field, prefixed with the oauth2-lib service name."""
    service_name = oauth2lib_settings.SERVICE_NAME
    service_name_path = f"/{service_name}" if service_name else ""
    return f"{service_name_path}/{info.field_name}"


PATCHED_PATH_FUNCTIONS: dict[str, Callable[[OauthInfo], str]] = {
    "get_query_path": get_query_path,
    "get_mutation_path": get_mutation_path,
}


def installed_oauth2_lib_version() -> Version:
    """Return the version of the installed oauth2-lib distribution."""
    return Version(importlib.metadata.version("oauth2-lib"))


def patch_oauth2_lib_field_paths() -> bool:
    """Replace the alias-based path functions of oauth2-lib < 3.2.1 by field-name based ones.

    Returns:
        True when oauth2-lib was patched, False when the installed version already authorizes on field names.
    """
    installed_version = installed_oauth2_lib_version()
    if installed_version >= FIXED_OAUTH2_LIB_VERSION:
        return False

    vars(oauth2_strawberry).update(PATCHED_PATH_FUNCTIONS)
    logger.debug(
        "Patched oauth2-lib to authorize GraphQL fields on schema field names",
        installed_version=str(installed_version),
        fixed_version=str(FIXED_OAUTH2_LIB_VERSION),
    )
    return True


__all__ = ["patch_oauth2_lib_field_paths", "get_field_path", "UnresolvablePathError"]
