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

"""The checks that come before starting a workflow, as HTTP errors.

Every route that starts a workflow, or hands out its input form, applies them so that all of them answer the same way.
"""

from http import HTTPStatus

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.api.error_handling import raise_status
from orchestrator.core.services.processes import authorize_start_workflow, check_run_predicate
from orchestrator.core.utils.errors import StartPredicateError, WorkflowNotAuthorizedError, WorkflowNotFoundError
from orchestrator.core.workflow import Workflow


async def authorize_start_or_raise(workflow_key: str, user_model: OIDCUserModel | None) -> Workflow:
    """Check that the user may start the workflow, answering the request with an HTTP error if not.

    Args:
        workflow_key: name of the workflow to start
        user_model: the user that wants to start the workflow

    Returns:
        The workflow the user is allowed to start.

    Raises:
        HTTPException: 404 if the workflow does not exist, 403 if its ``authorize_callback`` denies the user.
    """
    try:
        return await authorize_start_workflow(workflow_key, user_model)
    except WorkflowNotFoundError as e:
        raise_status(HTTPStatus.NOT_FOUND, str(e))
    except WorkflowNotAuthorizedError as e:
        raise_status(HTTPStatus.FORBIDDEN, str(e))


def check_run_predicate_or_raise(workflow: Workflow, workflow_key: str) -> None:
    """Check the workflow's ``run_predicate``, answering the request with an HTTP 412 if it fails.

    Args:
        workflow: the workflow that is about to be started
        workflow_key: name of the workflow

    Raises:
        HTTPException: 412 if the workflow's ``run_predicate`` fails.
    """
    try:
        check_run_predicate(workflow, workflow_key)
    except StartPredicateError as e:
        raise_status(HTTPStatus.PRECONDITION_FAILED, str(e))
