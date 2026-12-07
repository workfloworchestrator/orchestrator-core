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

from functools import singledispatch
from http import HTTPStatus
from typing import Any, cast

import structlog

from nwastdlib.ex import show_ex
from orchestrator.core.types import ErrorDict
from pydantic_forms.types import JSON

logger = structlog.get_logger(__name__)


class ApiException(Exception):  # noqa: N818
    """Api Exception Class.

    This is a copy of what is generated in api_clients. We use this to have consistent error handling for nso to.
    This should conform to what is used in the api clients.
    """

    status: HTTPStatus | None
    reason: str | None
    body: str | None
    headers: dict[str, str] | None

    def __init__(self, status: HTTPStatus | None = None, reason: str | None = None, http_resp: object | None = None):
        super().__init__(status, reason, http_resp)
        if http_resp:
            self.status = http_resp.status  # type:ignore
            self.reason = http_resp.reason  # type:ignore
            self.body = http_resp.data  # type:ignore
            self.headers = http_resp.getheaders()  # type:ignore
        else:
            self.status = status
            self.reason = reason
            self.body = None
            self.headers = {}

    def __str__(self) -> str:
        """Create custom error messages for exception."""
        error_message = "({})\nReason: {}\n".format(self.status, self.reason)
        if self.headers:
            error_message += f"HTTP response headers: {self.headers}\n"

        if self.body:
            error_message += f"HTTP response body: {self.body}\n"

        return error_message


class ProcessFailureError(Exception):
    message: str
    details: JSON

    def __init__(self, message: str, details: JSON = None) -> None:
        super().__init__(message, details)
        self.message = message
        self.details = details


class InconsistentDataError(ProcessFailureError):
    pass


class StaleDataError(ValueError):
    """The version of the update payload does not match the version in the database."""

    def __init__(self, current_version: int, new_version: int | None = None) -> None:
        message = f"Stale data: given version ({new_version}) does not match the current version ({current_version})"
        super().__init__(message)


class StartPredicateError(Exception):
    """Raised when a workflow's start predicate returns False, preventing the workflow from starting."""

    def __init__(self, workflow_key: str, message: str) -> None:
        self.workflow_key = workflow_key
        self.message = message
        super().__init__(self.message)


class WorkflowNotFoundError(Exception):
    """Raised when a workflow key does not match a registered workflow."""

    def __init__(self, workflow_key: str) -> None:
        self.workflow_key = workflow_key
        super().__init__("Workflow does not exist")


class WorkflowNotAuthorizedError(Exception):
    """Raised when the workflow's ``authorize_callback`` denies the user the requested action."""

    def __init__(self, workflow_key: str) -> None:
        self.workflow_key = workflow_key
        super().__init__(f"User is not authorized to start '{workflow_key}' workflow")


class DBInternalError(Exception):
    """A database operation failed for infrastructure reasons: lost connection, exhausted pool, session misuse."""


def is_api_exception(ex: Exception) -> bool:
    """Test for swagger-codegen / openapi-generator ApiException.

    Generated clients create a new ApiException class per API, and newer generators produce typed
    subclasses (BadRequestException, NotFoundException, etc.) that all inherit from a class named
    ApiException. Walking the MRO catches both the base class and all subclasses without requiring
    a shared import.

    Args:
        ex: the Exception to be tested.

    Returns:
        True if any class in the exception's MRO is named ApiException.

    """
    return any(c.__name__ == "ApiException" for c in type(ex).__mro__)


@singledispatch
def error_state_to_dict(err: Any) -> ErrorDict:
    """Return an ErrorDict based on the passed error object.

    Args:
        err: An error object like an Exception, Error or ErrorDict
    Returns:
        An ErrorDict containing the error message a status_code and a traceback if available

    """
    raise NotImplementedError(f"Unsupported error state type: {type(err)}")


@error_state_to_dict.register(dict)
def _(err: ErrorDict) -> ErrorDict:
    return err


@error_state_to_dict.register
def _(err: ProcessFailureError) -> ErrorDict:
    return {"class": type(err).__name__, "error": err.message, "traceback": show_ex(err), "details": err.details}


@error_state_to_dict.register
def _(err: Exception) -> ErrorDict:
    # We can't dispatch on ApiException, see is_api_exception docstring
    if is_api_exception(err):
        err = cast(ApiException, err)
        headers = err.headers or {}
        return {
            "class": type(err).__name__,
            "error": err.reason,
            "status_code": err.status,
            "body": err.body,
            "headers": "\n".join(f"{k}: {v}" for k, v in headers.items()),
            "traceback": show_ex(err),
        }
    return {"class": type(err).__name__, "error": str(err), "traceback": show_ex(err)}
