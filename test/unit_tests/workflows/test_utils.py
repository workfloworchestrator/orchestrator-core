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

"""Tests for workflow decorator utilities: reconcile_workflow step composition, deprecation warnings, obsolete_step, and ensure_provisioning_status."""

import warnings
from uuid import UUID

import pytest

from orchestrator.core.workflow import StepList, Workflow, begin, done, step, workflow
from orchestrator.core.workflows.utils import (
    CREATE_VALIDATED_KEYS,
    MODIFY_VALIDATED_KEYS,
    changed_validated_keys,
    create_workflow,
    ensure_provisioning_status,
    ensure_validated_keys_unchanged,
    form_state_locked_error,
    merge_form_state,
    modify_workflow,
    reconcile_workflow,
    task,
    terminate_workflow,
    validate_workflow,
)
from pydantic_forms.exceptions import FormValidationError


@step("Extra Step")
def extra_dummy_step():
    pass


def test_reconcile_workflow_basic():
    workflow_description = "Test Reconcile Workflow"

    @reconcile_workflow(workflow_description)  # type: ignore
    def test_workflow() -> StepList:
        return begin >> done

    workflow = test_workflow

    assert isinstance(workflow, Workflow)
    assert workflow.description == workflow_description
    assert workflow.target.name == "RECONCILE"
    step_names = [step.name for step in workflow.steps]

    expected_steps = [
        "Start",
        "Create Process Subscription relation",
        "Lock subscription",
        "Done",
        "Unlock subscription",
        "Refresh subscription search index",
        "Refresh process search index",
        "Done",
    ]
    assert step_names == expected_steps


def test_reconcile_workflow_additional_steps():
    workflow_description = "Test Reconcile Workflow with additional step"

    additional_step = StepList() >> extra_dummy_step

    @reconcile_workflow(workflow_description, additional_steps=additional_step)  # type: ignore
    def test_workflow() -> StepList:
        return begin >> done

    workflow = test_workflow

    assert isinstance(workflow, Workflow)
    assert workflow.description == workflow_description
    assert workflow.target.name == "RECONCILE"
    step_names = [step.name for step in workflow.steps]
    expected_steps = [
        "Start",
        "Create Process Subscription relation",
        "Lock subscription",
        "Done",
        "Extra Step",
        "Unlock subscription",
        "Refresh subscription search index",
        "Refresh process search index",
        "Done",
    ]
    assert step_names == expected_steps


def test_reconcile_workflow_empty_function_steps():
    workflow_description = "Test Reconcile Workflow empty steps"

    @reconcile_workflow(workflow_description)  # type: ignore
    def test_workflow() -> StepList:
        return StepList()

    workflow = test_workflow

    assert isinstance(workflow, Workflow)
    assert workflow.description == workflow_description
    assert workflow.target.name == "RECONCILE"

    step_names = [step.name for step in workflow.steps]
    expected_steps = [
        "Start",
        "Create Process Subscription relation",
        "Lock subscription",
        "Unlock subscription",
        "Refresh subscription search index",
        "Refresh process search index",
        "Done",
    ]
    assert step_names == expected_steps


def test_reconcile_workflow_decorated_function_raises():
    workflow_description = "Test Reconcile Workflow exception"

    def will_raise() -> StepList:
        raise RuntimeError("Something went wrong")

    with pytest.raises(RuntimeError, match="Something went wrong"):
        _ = reconcile_workflow(workflow_description)(will_raise)


def test_reconcile_workflow_non_callable():
    workflow_description = "Test Reconcile Workflow non-callable"

    with pytest.raises(TypeError):
        _ = reconcile_workflow(workflow_description)(None)


@pytest.mark.parametrize(
    "decorator_factory",
    [create_workflow, modify_workflow, terminate_workflow, validate_workflow, reconcile_workflow, workflow, task],
)
def test_deprecated_description_emits_warning(decorator_factory):
    description = "Deprecated description"

    with pytest.warns(DeprecationWarning):

        @decorator_factory(description)  # type: ignore[untyped-decorator]
        def test_workflow() -> StepList:
            return begin >> done

    assert test_workflow.description == description


@pytest.mark.parametrize(
    "decorator_factory",
    [create_workflow, modify_workflow, terminate_workflow, validate_workflow, reconcile_workflow, workflow, task],
)
def test_empty_description_does_not_emit_warning(decorator_factory):
    with warnings.catch_warnings(record=True) as warnings_record:
        warnings.simplefilter("always")

        @decorator_factory("")  # type: ignore[untyped-decorator]
        def test_workflow() -> StepList:
            return begin >> done

    description_warnings = [w for w in warnings_record if issubclass(w.category, DeprecationWarning)]
    assert description_warnings == []
    assert test_workflow.description == ""


def test_ensure_provisioning_status():
    @step("Dummy modify step")
    def dummy_modify():
        pass

    steplist = ensure_provisioning_status(dummy_modify)
    step_names = [s.name for s in steplist]
    assert step_names == ["Set subscription to 'provisioning'", "Dummy modify step", "Set subscription to 'active'"]


def test_task_with_initial_input_form():
    def my_input_form(state):
        return state

    my_task = task(initial_input_form=my_input_form)(lambda: begin >> done)

    assert isinstance(my_task, Workflow)
    assert my_task.initial_input_form is not None


SUB_ID = "a1b2c3d4-0000-4000-8000-000000000001"
OTHER_ID = "a1b2c3d4-0000-4000-8000-000000000002"
MODIFY_BEGIN_STATE = {"subscription_id": SUB_ID, "product": OTHER_ID, "customer_id": "customer", "version": 3}


@pytest.mark.parametrize(
    "begin_state, user_input, keys, expected",
    [
        pytest.param(MODIFY_BEGIN_STATE, {}, MODIFY_VALIDATED_KEYS, MODIFY_BEGIN_STATE, id="no-input"),
        pytest.param(
            MODIFY_BEGIN_STATE,
            {"subscription_id": SUB_ID, "extra": 1},
            MODIFY_VALIDATED_KEYS,
            MODIFY_BEGIN_STATE | {"extra": 1},
            id="same-string",
        ),
        pytest.param(
            MODIFY_BEGIN_STATE,
            {"subscription_id": UUID(SUB_ID), "product": UUID(OTHER_ID)},
            MODIFY_VALIDATED_KEYS,
            MODIFY_BEGIN_STATE,
            id="same-uuid-objects-keep-validated-value",
        ),
        pytest.param(
            MODIFY_BEGIN_STATE,
            {"subscription_id": SUB_ID.upper()},
            MODIFY_VALIDATED_KEYS,
            MODIFY_BEGIN_STATE,
            id="same-uppercase-keeps-validated-value",
        ),
        pytest.param(
            MODIFY_BEGIN_STATE,
            {"customer_id": "other-customer", "version": 4},
            MODIFY_VALIDATED_KEYS,
            MODIFY_BEGIN_STATE | {"customer_id": "other-customer", "version": 4},
            id="customer-id-can-change",
        ),
        pytest.param(
            {"product": UUID(SUB_ID), "product_name": "Name"},
            {"product": SUB_ID, "product_name": "Name", "note": "x"},
            CREATE_VALIDATED_KEYS,
            {"product": UUID(SUB_ID), "product_name": "Name", "note": "x"},
            id="create-same",
        ),
    ],
)
def test_merge_form_state(begin_state, user_input, keys, expected):
    assert merge_form_state(begin_state, user_input, keys) == expected


@pytest.mark.parametrize(
    "begin_state, user_input, keys, changed",
    [
        pytest.param(
            MODIFY_BEGIN_STATE,
            {"subscription_id": OTHER_ID},
            MODIFY_VALIDATED_KEYS,
            ["subscription_id"],
            id="modify-sid",
        ),
        pytest.param(MODIFY_BEGIN_STATE, {"product": SUB_ID}, MODIFY_VALIDATED_KEYS, ["product"], id="modify-product"),
        pytest.param(
            MODIFY_BEGIN_STATE,
            {"subscription_id": OTHER_ID, "product": SUB_ID},
            MODIFY_VALIDATED_KEYS,
            ["subscription_id", "product"],
            id="modify-both",
        ),
        pytest.param(
            MODIFY_BEGIN_STATE, {"subscription_id": None}, MODIFY_VALIDATED_KEYS, ["subscription_id"], id="none-value"
        ),
        pytest.param(
            {"product": UUID(SUB_ID), "product_name": "Name"},
            {"product_name": "Other"},
            CREATE_VALIDATED_KEYS,
            ["product_name"],
            id="create-product-name",
        ),
    ],
)
def test_merge_form_state_rejects_changed_validated_keys(begin_state, user_input, keys, changed):
    with pytest.raises(FormValidationError) as error:
        merge_form_state(begin_state, user_input, keys)

    assert [e["ctx"]["key"] for e in error.value.errors] == changed
    assert all(e["msg"].endswith("cannot be changed after the first page") for e in error.value.errors)


@pytest.mark.parametrize(
    "state, user_input, expected",
    [
        pytest.param(MODIFY_BEGIN_STATE, {}, [], id="no-input"),
        pytest.param(MODIFY_BEGIN_STATE, {"subscription_id": SUB_ID.upper()}, [], id="repeat-uppercase"),
        pytest.param(MODIFY_BEGIN_STATE, {"subscription_id": UUID(SUB_ID)}, [], id="repeat-uuid-object"),
        pytest.param(MODIFY_BEGIN_STATE, {"customer_id": "x"}, [], id="other-key"),
        pytest.param({"product": UUID(OTHER_ID)}, {"subscription_id": SUB_ID}, [], id="key-not-in-state"),
        pytest.param(MODIFY_BEGIN_STATE, {"subscription_id": OTHER_ID}, ["subscription_id"], id="changed-sid"),
        pytest.param(
            MODIFY_BEGIN_STATE,
            {"subscription_id": OTHER_ID, "product": SUB_ID},
            ["subscription_id", "product"],
            id="both",
        ),
        pytest.param(MODIFY_BEGIN_STATE, {"product": "not-a-uuid"}, ["product"], id="not-a-uuid"),
    ],
)
def test_changed_validated_keys(state, user_input, expected):
    assert changed_validated_keys(state, user_input, MODIFY_VALIDATED_KEYS) == expected


def test_form_state_locked_error():
    error = form_state_locked_error({"subscription_id": OTHER_ID, "product": SUB_ID}, ["subscription_id", "product"])

    assert isinstance(error, FormValidationError)
    assert [(e["type"], e["ctx"]["key"], e["input"]) for e in error.errors] == [
        ("form_state_locked", "subscription_id", OTHER_ID),
        ("form_state_locked", "product", SUB_ID),
    ]
    assert error.errors[0]["msg"] == "subscription_id cannot be changed after the first page"


@pytest.mark.parametrize(
    "user_input", [pytest.param({}, id="no-input"), pytest.param({"subscription_id": SUB_ID}, id="repeat")]
)
def test_ensure_validated_keys_unchanged_accepts(user_input):
    assert ensure_validated_keys_unchanged(MODIFY_BEGIN_STATE, user_input, MODIFY_VALIDATED_KEYS) is None


def test_ensure_validated_keys_unchanged_rejects():
    with pytest.raises(FormValidationError) as error:
        ensure_validated_keys_unchanged(MODIFY_BEGIN_STATE, {"product": SUB_ID}, MODIFY_VALIDATED_KEYS)

    assert [e["ctx"]["key"] for e in error.value.errors] == ["product"]
