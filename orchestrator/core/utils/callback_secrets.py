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

"""Redaction of workflow callback secrets from process state that is returned to API consumers.

A callback step stores a secret token in the process state (``__callback_token``) and hands the external system a route
that embeds it (``/api/processes/{id}/callback/{token}``). The persisted state must keep both, because the callback
endpoints verify the token against it. Everything that *returns* process state (REST, GraphQL, MCP, search results)
must pass it through these helpers first so that process readers cannot use the token to complete the callback.

All functions are pure: they return a redacted copy and never mutate their input.
"""

import re
from collections.abc import Iterable
from functools import reduce
from typing import Any

from orchestrator.core.workflow import CALLBACK_TOKEN_KEY

REDACTED = "[REDACTED]"

# Regular expressions for the callback route (``/api/processes/{uuid}/callback/{token}``). The same expressions are used
# in Python and, as a PostgreSQL ARE, in the search retriever, so keep them within the syntax both engines support.
CALLBACK_ROUTE_REGEX = r"(/api/processes/[0-9a-fA-F-]{36}/callback/)[^/\s?#\"']+"
CALLBACK_ROUTE_TOKEN_REPLACEMENT = rf"\1{REDACTED}"

_CALLBACK_ROUTE_TOKEN_RE = re.compile(CALLBACK_ROUTE_REGEX)


def collect_callback_tokens(states: Iterable[Any]) -> frozenset[str]:
    """Collect the callback tokens that are stored under ``__callback_token`` in the given states.

    Args:
        states: Process or step states. Anything that is not a dict is ignored.

    Returns:
        The non-empty callback tokens found.
    """

    def token_of(state: Any) -> Any:
        match state:
            case dict() if isinstance(token := state.get(CALLBACK_TOKEN_KEY), str) and token:
                return token
            case _:
                return None

    return frozenset(token for token in map(token_of, states) if token is not None)


def _redact_str(value: str, tokens: frozenset[str]) -> str:
    # Longest tokens first so a token that contains another one is replaced as a whole.
    route_redacted = _CALLBACK_ROUTE_TOKEN_RE.sub(CALLBACK_ROUTE_TOKEN_REPLACEMENT, value)
    return reduce(
        lambda acc, token: acc.replace(token, REDACTED), sorted(tokens, key=len, reverse=True), route_redacted
    )


def redact_callback_secrets(value: Any, tokens: frozenset[str] = frozenset()) -> Any:
    """Return a copy of ``value`` without callback secrets.

    - ``__callback_token`` entries are removed at any depth.
    - Callback routes (under any key, including a custom ``callback_route_key``) keep their shape but have the token
      replaced by ``[REDACTED]``.
    - Any string containing one of ``tokens`` has that token replaced by ``[REDACTED]``, so a token that was copied to
      another key is covered as well. Pass the tokens of the whole process (see ``collect_callback_tokens``), because
      the cleanup of a callback step removes the token key from later states while its route stays behind.

    Args:
        value: A state dict, or any JSON value nested in one. It is not modified.
        tokens: Extra token values to scrub from every string.

    Returns:
        The redacted copy. Values without secrets are returned as equal (not necessarily identical) values.
    """
    non_empty_tokens = frozenset(token for token in tokens if token)
    match value:
        case dict():
            return {
                key: redact_callback_secrets(item, non_empty_tokens)
                for key, item in value.items()
                if key != CALLBACK_TOKEN_KEY
            }
        case list():
            return [redact_callback_secrets(item, non_empty_tokens) for item in value]
        case str():
            return _redact_str(value, non_empty_tokens)
        case _:
            return value
