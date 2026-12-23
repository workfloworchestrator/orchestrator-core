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

from collections.abc import Generator
from http import HTTPStatus

import pytest
from inline_snapshot import snapshot
from sqlalchemy import select

from orchestrator.core.db import db
from orchestrator.core.db.models import ProductTable, WorkflowTable
from orchestrator.core.schemas.schedules import APSchedulerJobCreate
from orchestrator.core.testing import WorkflowInstanceForTests
from orchestrator.core.workflow import StepList, done, init
from orchestrator.core.workflows.utils import reconcile_workflow


def test_forms_endpoint_scheduler_config_without_initial_form_input(test_client):
    user_input = [
        {"task": "Validate subscriptions"},
        {"task": "Validate subscriptions", "schedule_type": "Once"},
        {
            "task": "Validate subscriptions",
            "schedule_type": "Once",
        },
    ]
    response = test_client.post("/api/forms/configure_schedule", json=user_input)

    assert response.status_code == HTTPStatus.OK
    response_data = response.json()
    assert response_data == snapshot(
        {
            "scheduled_type": "create",
            "name": "Validate subscriptions",
            "workflow_id": response_data["workflow_id"],
            "workflow_name": "task_validate_subscriptions",
            "trigger": "date",
            "trigger_kwargs": {"run_date": response_data["trigger_kwargs"]["run_date"]},
            "user_inputs": [{}],
        }
    )
    assert APSchedulerJobCreate(**response_data)


def test_forms_endpoint_scheduler_config_with_initial_form_input(test_client, generic_subscription_1):
    user_input = [
        {"task": "Validate all subscriptions of Product Type"},
        {"product_type": "Generic"},
        {"task": "Validate all subscriptions of Product Type", "schedule_type": "Once"},
        {
            "task": "Validate all subscriptions of Product Type",
            "schedule_type": "Once",
        },
    ]
    response = test_client.post("/api/forms/configure_schedule", json=user_input)

    assert response.status_code == HTTPStatus.OK
    response_data = response.json()
    assert response_data == snapshot(
        {
            "workflow_id": response_data["workflow_id"],
            "workflow_name": "task_validate_product_type",
            "trigger": "date",
            "trigger_kwargs": {"run_date": response_data["trigger_kwargs"]["run_date"]},
            "user_inputs": [{"product_type": "Generic"}],
            "scheduled_type": "create",
            "name": "Validate all subscriptions of Product Type",
        }
    )
    assert APSchedulerJobCreate(**response_data)


def test_forms_endpoint_scheduler_config_interval_type(test_client):
    user_input = [
        {"task": "Validate subscriptions"},
        {"task": "Validate subscriptions", "schedule_type": "Interval"},
        {
            "task": "Validate subscriptions",
            "schedule_type": "Interval",
            "interval": "1 hour",
        },
    ]
    response = test_client.post("/api/forms/configure_schedule", json=user_input)

    assert response.status_code == HTTPStatus.OK
    response_data = response.json()
    assert response_data == snapshot(
        {
            "scheduled_type": "create",
            "name": "Validate subscriptions",
            "workflow_id": response_data["workflow_id"],
            "workflow_name": "task_validate_subscriptions",
            "trigger": "interval",
            "trigger_kwargs": {"start_date": response_data["trigger_kwargs"]["start_date"], "hours": 1},
            "user_inputs": [{}],
        }
    )
    assert APSchedulerJobCreate(**response_data)


def test_forms_endpoint_scheduler_config_cron_type(test_client):
    user_input = [
        {"task": "Validate subscriptions"},
        {"task": "Validate subscriptions", "schedule_type": "Cron"},
        {
            "task": "Validate subscriptions",
            "schedule_type": "Cron",
            "cron": "0 9 * * 1-5",
        },
    ]
    response = test_client.post("/api/forms/configure_schedule", json=user_input)

    assert response.status_code == HTTPStatus.OK
    response_data = response.json()
    assert response_data == snapshot(
        {
            "scheduled_type": "create",
            "name": "Validate subscriptions",
            "workflow_id": response_data["workflow_id"],
            "workflow_name": "task_validate_subscriptions",
            "trigger": "cron",
            "trigger_kwargs": {
                "start_date": response_data["trigger_kwargs"]["start_date"],
                "minute": "0",
                "hour": "9",
                "day": "*",
                "month": "*",
                "day_of_week": "0-4",
            },
            "user_inputs": [{}],
        }
    )
    assert APSchedulerJobCreate(**response_data)


@pytest.fixture
def test_reconcile_workflow_instance(generic_product_1) -> Generator[WorkflowTable, None, None]:
    """Register a reconcile workflow for generic_product_1 for the duration of the test."""

    @reconcile_workflow()
    def test_reconcile_generic() -> StepList:
        return init >> done

    with WorkflowInstanceForTests(test_reconcile_generic, "test_reconcile_generic") as wf_table:
        # Set a description so get_tasks can build a unique task Choice value for this workflow
        wf_table.description = "Test Reconcile Generic"
        # Link the workflow to generic_product_1 so subscriptions can be found for it
        generic_product_1.workflows.append(wf_table)
        db.session.add(generic_product_1)
        db.session.commit()
        yield wf_table


def test_scheduler_modify_workflow_single_product_subscription_choice(test_client, generic_subscription_1):
    """Modify workflow with one associated product: subscription dropdown appears (no product step).

    modify_note is associated with generic_product_1 only (generic_product_2 not requested here),
    so the product selection step is skipped and only the subscription dropdown is shown.
    """
    sub_id = generic_subscription_1

    user_input = [
        {"task": "Modify Note"},
        {"subscription_id_info": sub_id},  # SelectSubscriptionForm
        {"note": "scheduled note"},  # ModifyNoteForm (inner generator page 2)
        {"task": "Modify Note", "schedule_type": "Once"},  # ScheduleTypeForm
        {"task": "Modify Note", "schedule_type": "Once"},  # ScheduleDateForm
    ]
    response = test_client.post("/api/forms/configure_schedule", json=user_input)

    assert response.status_code == HTTPStatus.OK
    response_data = response.json()
    assert response_data["workflow_name"] == "modify_note"
    assert response_data["scheduled_type"] == "create"
    assert response_data["trigger"] == "date"
    # user_inputs should contain the auto-filled subscription page and the note page
    assert len(response_data["user_inputs"]) == 2
    assert response_data["user_inputs"][0]["subscription_id"] == sub_id
    assert response_data["user_inputs"][1]["note"] == "scheduled note"
    assert APSchedulerJobCreate(**response_data)


def test_scheduler_modify_workflow_multiple_products_subscription_choice(
    test_client, generic_subscription_1, generic_subscription_2
):
    """Modify workflow with two associated products: product dropdown appears first, then subscription dropdown.

    Both generic_product_1 and generic_product_2 are linked to modify_note, so a product
    selection step precedes the subscription selection step.
    """
    # generic_subscription_1 belongs to generic_product_1 (Product 1)
    # generic_subscription_2 belongs to generic_product_2 (Product 2)
    sub_id = generic_subscription_1

    # With both products present, _get_workflow_products returns 2 products → product page shown
    # We select Product 1 by its product_id
    product_1 = db.session.scalar(select(ProductTable).where(ProductTable.name == "Product 1"))
    assert product_1 is not None
    product_1_id = str(product_1.product_id)

    user_input = [
        {"task": "Modify Note"},
        {"product_type": product_1_id},  # SelectProductForm
        {"subscription_id_info": sub_id},  # SelectSubscriptionForm (filtered to Product 1)
        {"note": ""},  # ModifyNoteForm (inner generator page 2)
        {"task": "Modify Note", "schedule_type": "Once"},  # ScheduleTypeForm
        {"task": "Modify Note", "schedule_type": "Once"},  # ScheduleDateForm
    ]
    response = test_client.post("/api/forms/configure_schedule", json=user_input)

    assert response.status_code == HTTPStatus.OK
    response_data = response.json()
    assert response_data["workflow_name"] == "modify_note"
    assert response_data["scheduled_type"] == "create"
    assert len(response_data["user_inputs"]) == 2
    assert response_data["user_inputs"][0]["subscription_id"] == sub_id
    assert APSchedulerJobCreate(**response_data)


def test_scheduler_reconcile_workflow_subscription_choice(
    test_client, generic_subscription_1, test_reconcile_workflow_instance
):
    """Reconcile workflow: subscription dropdown appears (no extra form pages beyond UUID auto-fill).

    reconcile_workflow uses wrap_modify_initial_input_form(None), so the inner generator
    yields only ModifySubscriptionPage with no additional pages.
    """
    sub_id = generic_subscription_1
    # Description is set in the fixture so get_tasks has a unique Choice value
    wf_description = test_reconcile_workflow_instance.description

    user_input = [
        {"task": wf_description},
        {"subscription_id_info": sub_id},  # SelectSubscriptionForm
        # No additional workflow form pages (reconcile_workflow has no initial_input_form)
        {"task": wf_description, "schedule_type": "Once"},  # ScheduleTypeForm
        {"task": wf_description, "schedule_type": "Once"},  # ScheduleDateForm
    ]
    response = test_client.post("/api/forms/configure_schedule", json=user_input)

    assert response.status_code == HTTPStatus.OK
    response_data = response.json()
    assert response_data["workflow_name"] == "test_reconcile_generic"
    assert response_data["scheduled_type"] == "create"
    assert len(response_data["user_inputs"]) == 1
    assert response_data["user_inputs"][0]["subscription_id"] == sub_id
    assert APSchedulerJobCreate(**response_data)


def test_scheduler_modify_workflow_no_eligible_subscriptions(test_client, generic_product_1):
    """Test form when no subscriptions exist for workflow.

    When no subscriptions exist for a modify workflow, the form shows a callout banner
    and rejects submission with a validation error (400).

    Step 1 (task selection only) returns the NoEligibleSubscriptionsForm schema (200).
    Step 2 (submitting that form) triggers the model_validator which raises, returning 400.
    """
    # generic_product_1 exists but generic_subscription_1 is NOT created → no eligible subscriptions

    # Step 1: task selection → server returns the callout form schema (510 = "next page")
    response = test_client.post("/api/forms/configure_schedule", json=[{"task": "Modify Note"}])
    assert response.status_code == HTTPStatus.NOT_EXTENDED
    # The 510 response body contains the NoEligibleSubscriptionsForm schema
    assert "no_eligible_subscriptions" in str(response.json())

    # Step 2: submit the callout form → model_validator rejects it with 400
    response = test_client.post(
        "/api/forms/configure_schedule",
        json=[{"task": "Modify Note"}, {}],
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "no eligible subscriptions" in str(response.json()).lower()
