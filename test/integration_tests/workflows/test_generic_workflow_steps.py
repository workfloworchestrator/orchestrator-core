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

from unittest import mock

from sqlalchemy import select

from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db import InputStateTable
from orchestrator.core.testing import (
    WorkflowInstanceForTests,
    assert_complete,
    assert_failed,
    assert_suspended,
    extract_state,
    resume_workflow,
    run_workflow,
)
from orchestrator.core.utils.functional import orig
from orchestrator.core.workflow import begin, done, inputstep, step, workflow
from orchestrator.core.workflows.steps import unsync
from pydantic_forms.core import FormPage


def test_resume_workflow():
    @step("Test step 1")
    def fakestep1():
        return {"steden": ["Utrecht"], "stad": "Amsterdam"}

    @inputstep("Wait for me step 2", assignee=Assignee.SYSTEM)
    def waitforme(steden, stad):
        class WaitForm(FormPage):
            stad: str

        user_input = yield WaitForm
        meer = [*steden, stad]
        return {**user_input.model_dump(), "steden": meer}

    @step("Test step 3")
    def fakestep3(steden):
        meer = [*steden, "Leiden"]
        return {"steden": meer}

    @workflow(target="Target.CREATE")
    def testwf():
        return begin >> fakestep1 >> waitforme >> fakestep3 >> done

    with WorkflowInstanceForTests(testwf, "testwf"):
        # The process and step_log from run_workflow can be used to resume it with resume_workflow
        result, process, step_log = run_workflow("testwf", {})
        assert_suspended(result)
        result, step_log = resume_workflow(process, step_log, {"stad": "Maastricht"})
        assert_complete(result)


def test_resume_workflow_whose_first_step_failed_starts_from_the_initial_state():
    # A failed step stores only its error, so no step holds the state the process started with.
    reach_database = mock.Mock(side_effect=[ConnectionError("Database unreachable"), None])

    @step("Read the initial state")
    def read_initial_state(process_id, reporter):
        reach_database()
        return {"read_process_id": process_id, "read_reporter": reporter}

    @workflow(target="Target.CREATE")
    def testwf():
        return begin >> read_initial_state >> done

    with WorkflowInstanceForTests(testwf, "testwf"):
        result, process, step_log = run_workflow("testwf", {})
        assert_failed(result)

        result, step_log = resume_workflow(process, step_log, {})

        assert_complete(result)
        assert extract_state(result)["read_process_id"] == str(process.process_id)
        assert extract_state(result)["read_reporter"] == "john.doe"


def test_unsync(generic_subscription_1):
    result = orig(unsync)(generic_subscription_1)
    # Test is backup is available
    assert result["__old_subscriptions__"][generic_subscription_1]["description"] == "Generic Subscription One"
    assert result["__old_subscriptions__"][generic_subscription_1]["insync"] is True
    # Test if subscription will be set to insync = False:
    assert result["subscription"].insync is False


def test_resume_input_state(db_session):
    @step("Test step 1")
    def fakestep1():
        return {"steden": ["Utrecht"], "stad": "Amsterdam"}

    @inputstep("Wait for me step 2", assignee=Assignee.SYSTEM)
    def waitforme(steden, stad):
        class WaitForm(FormPage):
            stad: str

        user_input = yield WaitForm
        meer = [*steden, stad]
        return {**user_input.model_dump(), "steden": meer}

    @step("Test step 3")
    def fakestep3(steden):
        meer = [*steden, "Leiden"]
        return {"steden": meer}

    @workflow(target="Target.CREATE")
    def testwf():
        return begin >> fakestep1 >> waitforme >> fakestep3 >> done

    with WorkflowInstanceForTests(testwf, "testwf"):
        # The process and step_log from run_workflow can be used to resume it with resume_workflow
        result, process, step_log = run_workflow("testwf", {})
        assert_suspended(result)
        result, step_log = resume_workflow(process, step_log, {"stad": "Maastricht"})
        assert_complete(result)
        from orchestrator.core.db import db

        input_states = db.session.scalars(
            select(InputStateTable)
            .filter(InputStateTable.process_id == process.process_id)
            .order_by(InputStateTable.input_time.asc())
        ).all()
        assert len(input_states) == 2
        assert input_states[0].input_state == {
            "reporter": "john.doe",
            "process_id": f"{process.process_id}",
            "workflow_name": "testwf",
            "workflow_target": "Target.CREATE",
        }
        assert str(input_states[0].input_type) == "InputType.initial_state"
        assert str(input_states[1].input_type) == "InputType.user_input"
        assert input_states[1].input_state == {"stad": "Maastricht", "steden": ["Utrecht", "Amsterdam"]}
