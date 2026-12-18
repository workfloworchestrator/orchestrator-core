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

import re
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import String, and_, bindparam, cast
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import UserDefinedType
from sqlalchemy_utils.types.ltree import Ltree

from orchestrator.core.search.core.types import LTREE_SEPARATOR, FilterOp, SQLAColumn


class _LQuery(UserDefinedType):
    """PostgreSQL lquery type; ensures bindparams are cast to lquery, not varchar."""

    cache_ok = True

    def get_col_spec(self, **_kw: Any) -> str:
        return "lquery"

    def bind_expression(self, bindvalue: Any) -> Any:
        return cast(bindvalue, self)


class LtreeFilter(BaseModel):
    """Filter for ltree path operations."""

    op: Literal[
        FilterOp.MATCHES_LQUERY,
        FilterOp.IS_ANCESTOR,
        FilterOp.IS_DESCENDANT,
        FilterOp.PATH_MATCH,
        FilterOp.HAS_COMPONENT,
        FilterOp.NOT_HAS_COMPONENT,
        FilterOp.ENDS_WITH,
    ]
    value: str = Field(description="The ltree path or lquery pattern to compare against.")

    def to_expression(self, column: SQLAColumn, path: str) -> ColumnElement[bool]:
        """Converts the filter condition into a SQLAlchemy expression."""
        match self.op:
            case FilterOp.IS_DESCENDANT:
                ltree_value = Ltree(self.value)
                return column.op("<@")(ltree_value)
            case FilterOp.IS_ANCESTOR:
                ltree_value = Ltree(self.value)
                return column.op("@>")(ltree_value)
            case FilterOp.MATCHES_LQUERY:
                param = bindparam(None, self.value, type_=_LQuery())
                return column.op("~")(param)
            case FilterOp.PATH_MATCH:
                ltree_value = Ltree(path)
                return column == ltree_value
            case FilterOp.HAS_COMPONENT | FilterOp.NOT_HAS_COMPONENT:
                return column.op("~")(
                    bindparam(None, f"*{LTREE_SEPARATOR}{self.value}{LTREE_SEPARATOR}*", type_=_LQuery())
                )
            case FilterOp.ENDS_WITH:
                return column.op("~")(bindparam(None, f"*{LTREE_SEPARATOR}{self.value}", type_=_LQuery()))


LIST_INDEX_WILDCARD = "*"


def _segments(path: str) -> list[str]:
    return path.split(LTREE_SEPARATOR)


def wildcard_list_indexes(path: str) -> str:
    """Replace the numeric list-index segments of a path with the list-index wildcard.

    `subscription.port.0.node.name` and `subscription.port.1.node.name` both become
    `subscription.port.*.node.name`, so the paths response lists one location per field instead of one per list
    element; `path_expression` matches such a path against every list element.
    """
    return LTREE_SEPARATOR.join(LIST_INDEX_WILDCARD if seg.isdigit() else seg for seg in _segments(path))


def has_list_index_wildcard(path: str) -> bool:
    """Whether `path` has a list-index wildcard segment, as produced by `wildcard_list_indexes`."""
    return LIST_INDEX_WILDCARD in _segments(path)


def path_expression(column: SQLAColumn, path: str) -> ColumnElement[bool]:
    """Match the stored ltree paths in `column` against a full field path.

    A path without a list-index wildcard must match exactly. A wildcard segment matches any numeric list index at
    that position. The lquery `*{1}` (any single label) can use the ltree index but also matches a non-numeric
    label, so `subscription.port.*.node.name` would match `subscription.port.port.node.name` too; the anchored regex
    on the path text restricts the wildcard to digits.
    """
    if not has_list_index_wildcard(path):
        return column == Ltree(path)

    segments = _segments(path)
    lquery = LTREE_SEPARATOR.join("*{1}" if seg == LIST_INDEX_WILDCARD else seg for seg in segments)
    regex = r"\.".join("[0-9]+" if seg == LIST_INDEX_WILDCARD else re.escape(seg) for seg in segments)
    return and_(
        column.op("~")(bindparam(None, lquery, type_=_LQuery())),
        cast(column, String).op("~")(f"^{regex}$"),
    )
