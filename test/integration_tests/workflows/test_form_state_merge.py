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

"""The later pages of a multi-page workflow form can't change what the first page validated."""

from http import HTTPStatus
from uuid import UUID

import pytest
from sqlalchemy import select

from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db import ProcessSubscriptionTable, db
from orchestrator.core.forms import FormPage
from orchestrator.core.forms.validators import DisplaySubscription
from orchestrator.core.targets import Target
from orchestrator.core.workflow import StepList, begin, inputstep, step, workflow
from orchestrator.core.workflows.utils import create_workflow, modify_workflow, terminate_workflow
from pydantic_forms.exceptions import FormValidationError
from pydantic_forms.types import FormGenerator, State, UUIDstr
from pydantic_forms.validators import read_only_field
from test.integration_tests.workflows import WorkflowInstanceForTests, extract_state, run_workflow


@step("Record target")
def record_target(subscription_id: UUIDstr) -> State:
    return {"recorded_target": subscription_id}


@step("Record product")
def record_product(product: UUIDstr) -> State:
    return {"recorded_product": str(product)}


def form_display_subscription(subscription_id: UUIDstr):
    """The page terminate_product.j2 generates: a frozen field with the subscription as default."""
    sid = subscription_id

    class Page2(FormPage):
        subscription_id: DisplaySubscription = sid  # type: ignore

    return Page2


def form_mutable_uuidstr(subscription_id: UUIDstr):
    sid = subscription_id

    class Page2(FormPage):
        subscription_id: UUIDstr = sid

    return Page2


def form_mutable_uuid_no_default(subscription_id: UUIDstr):
    class Page2(FormPage):
        subscription_id: UUID

    return Page2


def form_mutable_generator(subscription_id: UUIDstr):
    sid = subscription_id

    class Page2(FormPage):
        subscription_id: UUIDstr = sid

    user_input = yield Page2
    return user_input.model_dump()


def form_read_only_field(subscription_id: UUIDstr):
    # Bind a second name: a class body that annotates `subscription_id` makes it class-local, so reading the enclosing
    # function's `subscription_id` in that annotation only works on Python 3.12+.
    read_only_sid = UUID(subscription_id)

    class Page2(FormPage):
        subscription_id: read_only_field(read_only_sid)  # type: ignore

    return Page2


def form_mutable_product(product: UUIDstr):
    class Page2(FormPage):
        product: UUIDstr

    return Page2


def form_customer_id(customer_id: UUIDstr):
    cid = customer_id

    class Page2(FormPage):
        customer_id: str = cid

    return Page2


DECORATORS = [pytest.param(terminate_workflow, id="terminate"), pytest.param(modify_workflow, id="modify")]


def _related_subscriptions(process_id) -> set[str]:
    rows = db.session.scalars(
        select(ProcessSubscriptionTable.subscription_id).where(ProcessSubscriptionTable.process_id == process_id)
    ).all()
    return {str(row) for row in rows}


def _modify_wf(decorator, form):
    @decorator(initial_input_form=form)  # type: ignore[untyped-decorator]
    def form_merge_wf() -> StepList:
        return begin >> record_target

    return form_merge_wf


@pytest.mark.parametrize("decorator", DECORATORS)
@pytest.mark.parametrize(
    "form",
    [
        pytest.param(form_display_subscription, id="display-subscription"),
        pytest.param(form_mutable_uuidstr, id="mutable-uuidstr"),
        pytest.param(form_mutable_uuid_no_default, id="mutable-uuid-no-default"),
        pytest.param(form_mutable_generator, id="mutable-generator"),
        pytest.param(form_read_only_field, id="read-only-field"),
    ],
)
@pytest.mark.parametrize(
    "variant",
    [
        pytest.param(lambda sid: sid, id="same"),
        pytest.param(lambda sid: sid.upper(), id="same-uppercase"),
    ],
)
def test_modify_page2_repeating_subscription_id_is_accepted(
    decorator, form, variant, product_type_1_subscription_factory, generic_product_1
):
    sub = product_type_1_subscription_factory()

    with WorkflowInstanceForTests(_modify_wf(decorator, form), "form_merge_wf") as wf_table:
        generic_product_1.workflows.append(wf_table)
        db.session.commit()

        result, pstat, _ = run_workflow("form_merge_wf", [{"subscription_id": sub}, {"subscription_id": variant(sub)}])

        assert result.iscomplete()
        assert extract_state(result)["recorded_target"] == sub
        assert extract_state(result)["subscription_id"] == sub
        assert _related_subscriptions(pstat.process_id) == {sub}


@pytest.mark.parametrize("decorator", DECORATORS)
@pytest.mark.parametrize(
    "form",
    [
        pytest.param(form_mutable_uuidstr, id="mutable-uuidstr"),
        pytest.param(form_mutable_uuid_no_default, id="mutable-uuid-no-default"),
        pytest.param(form_mutable_generator, id="mutable-generator"),
        pytest.param(form_read_only_field, id="read-only-field"),
    ],
)
def test_modify_page2_changing_subscription_id_is_rejected(
    decorator, form, product_type_1_subscription_factory, generic_subscription_2, generic_product_1
):
    allowed, other = product_type_1_subscription_factory(), generic_subscription_2

    with WorkflowInstanceForTests(_modify_wf(decorator, form), "form_merge_wf") as wf_table:
        generic_product_1.workflows.append(wf_table)
        db.session.commit()

        with pytest.raises(FormValidationError) as error:
            run_workflow("form_merge_wf", [{"subscription_id": allowed}, {"subscription_id": other}])

        assert any("subscription_id" in e["msg"] or e["loc"][-1] == "subscription_id" for e in error.value.errors)


@pytest.mark.parametrize("decorator", DECORATORS)
def test_modify_page2_display_subscription_ignores_other_value(
    decorator, product_type_1_subscription_factory, generic_subscription_2, generic_product_1
):
    """Regression test for pydantic-forms: a frozen field takes its default, whatever is submitted."""
    allowed, other = product_type_1_subscription_factory(), generic_subscription_2

    with WorkflowInstanceForTests(_modify_wf(decorator, form_display_subscription), "form_merge_wf") as wf_table:
        generic_product_1.workflows.append(wf_table)
        db.session.commit()

        result, pstat, _ = run_workflow("form_merge_wf", [{"subscription_id": allowed}, {"subscription_id": other}])

        assert result.iscomplete()
        assert extract_state(result)["recorded_target"] == allowed
        assert extract_state(result)["subscription_id"] == allowed
        assert _related_subscriptions(pstat.process_id) == {allowed}


@pytest.mark.parametrize("decorator", DECORATORS)
def test_modify_page2_changing_product_is_rejected(
    decorator, product_type_1_subscription_factory, generic_product_1, generic_product_2
):
    sub = product_type_1_subscription_factory()

    with WorkflowInstanceForTests(_modify_wf(decorator, form_mutable_product), "form_merge_wf") as wf_table:
        generic_product_1.workflows.append(wf_table)
        db.session.commit()

        with pytest.raises(FormValidationError):
            run_workflow("form_merge_wf", [{"subscription_id": sub}, {"product": str(generic_product_2.product_id)}])


@pytest.mark.parametrize("decorator", DECORATORS)
def test_modify_page2_can_change_customer_id(decorator, product_type_1_subscription_factory, generic_product_1):
    sub = product_type_1_subscription_factory()

    with WorkflowInstanceForTests(_modify_wf(decorator, form_customer_id), "form_merge_wf") as wf_table:
        generic_product_1.workflows.append(wf_table)
        db.session.commit()

        result, _, _ = run_workflow("form_merge_wf", [{"subscription_id": sub}, {"customer_id": "another-customer"}])

        assert result.iscomplete()
        assert extract_state(result)["customer_id"] == "another-customer"
        assert extract_state(result)["recorded_target"] == sub


def test_modify_page2_changing_subscription_id_is_a_400_over_rest(
    test_client, product_type_1_subscription_factory, generic_subscription_2, generic_product_1
):
    allowed, other = product_type_1_subscription_factory(), generic_subscription_2

    with WorkflowInstanceForTests(_modify_wf(modify_workflow, form_mutable_uuidstr), "form_merge_wf") as wf_table:
        generic_product_1.workflows.append(wf_table)
        db.session.commit()

        response = test_client.post(
            "/api/processes/form_merge_wf", json=[{"subscription_id": allowed}, {"subscription_id": other}]
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
        assert (
            response.json()["validation_errors"][0]["msg"] == "subscription_id cannot be changed after the first page"
        )


def _create_wf(form):
    @create_workflow(initial_input_form=form)  # type: ignore[untyped-decorator]
    def form_merge_create_wf() -> StepList:
        return begin >> record_product

    return form_merge_create_wf


def create_form_mutable_product(product: UUIDstr):
    class Page2(FormPage):
        product: UUIDstr

    user_input = yield Page2
    return user_input.model_dump()


def create_form_mutable_product_name(product: UUIDstr):
    class Page2(FormPage):
        product_name: str

    return Page2


def create_form_extra_key(product: UUIDstr):
    class Page2(FormPage):
        note: str

    return Page2


@pytest.mark.parametrize(
    "form, page2, accepted",
    [
        pytest.param(
            create_form_mutable_product, lambda p1, p2: {"product": str(p1.product_id)}, True, id="same-product"
        ),
        pytest.param(
            create_form_mutable_product,
            lambda p1, p2: {"product": str(p1.product_id).upper()},
            True,
            id="same-product-uppercase",
        ),
        pytest.param(
            create_form_mutable_product, lambda p1, p2: {"product": str(p2.product_id)}, False, id="swapped-product"
        ),
        pytest.param(create_form_mutable_product_name, lambda p1, p2: {"product_name": p1.name}, True, id="same-name"),
        pytest.param(
            create_form_mutable_product_name, lambda p1, p2: {"product_name": "Other"}, False, id="other-name"
        ),
        pytest.param(create_form_extra_key, lambda p1, p2: {"note": "hello"}, True, id="unrelated-key"),
    ],
)
def test_create_page2_cannot_change_product(form, page2, accepted, generic_product_1, generic_product_2):
    with WorkflowInstanceForTests(_create_wf(form), "form_merge_create_wf") as wf_table:
        generic_product_1.workflows.append(wf_table)
        db.session.commit()
        first_page = {"product": str(generic_product_1.product_id)}
        inputs = [first_page, page2(generic_product_1, generic_product_2)]

        if not accepted:
            with pytest.raises(FormValidationError):
                run_workflow("form_merge_create_wf", inputs)
            return

        _, _, step_log = run_workflow("form_merge_create_wf", inputs)

        recorded = next(proc.unwrap() for name, proc in step_log if name.name == "Record product")
        assert recorded["recorded_product"] == first_page["product"]
        assert str(recorded["product"]) == first_page["product"]
        assert recorded["product_name"] == generic_product_1.name


def _plain_form(state_after_page_1):
    """A form of a plain workflow: page 1 asks for a subscription, the generator returns `state_after_page_1`."""

    def form_generator(state: State):
        class Page1(FormPage):
            subscription_id: UUIDstr

        user_input = yield Page1
        return state_after_page_1(user_input.subscription_id)

    return form_generator


@pytest.mark.parametrize(
    "state_after_page_1, expected_relation",
    [
        pytest.param(lambda first, other: {"subscription_id": first}, "first", id="state-repeats-first-page"),
        pytest.param(lambda first, other: {"subscription_id": other}, "other", id="validated-state-wins"),
        pytest.param(lambda first, other: {}, "first", id="no-subscription-id-in-state-uses-first-page"),
    ],
)
def test_process_subscription_relation_follows_validated_state(
    state_after_page_1, expected_relation, product_type_1_subscription_factory, generic_subscription_2
):
    subscriptions = {"first": product_type_1_subscription_factory(), "other": generic_subscription_2}

    @workflow(  # type: ignore[untyped-decorator]
        initial_input_form=_plain_form(lambda sid: state_after_page_1(sid, subscriptions["other"])),
        target=Target.MODIFY,
    )
    def plain_wf() -> StepList:
        return begin

    with WorkflowInstanceForTests(plain_wf, "form_merge_plain_wf"):
        _, pstat, _ = run_workflow("form_merge_plain_wf", [{"subscription_id": subscriptions["first"]}])

        assert _related_subscriptions(pstat.process_id) == {subscriptions[expected_relation]}


@inputstep("Confirm subscription", assignee=Assignee.CHANGES)
def confirm_subscription() -> FormGenerator:
    class ConfirmPage(FormPage):
        subscription_id: UUIDstr

    user_input = yield ConfirmPage
    return user_input.model_dump()


@inputstep("Confirm product", assignee=Assignee.CHANGES)
def confirm_product() -> FormGenerator:
    class ConfirmPage(FormPage):
        product: UUIDstr

    user_input = yield ConfirmPage
    return user_input.model_dump()


@inputstep("Confirm customer", assignee=Assignee.CHANGES)
def confirm_customer() -> FormGenerator:
    class ConfirmPage(FormPage):
        customer_id: str

    user_input = yield ConfirmPage
    return user_input.model_dump()


def _resume_wf(confirm_step):
    @modify_workflow()  # type: ignore[untyped-decorator]
    def form_merge_resume_wf() -> StepList:
        return begin >> confirm_step >> record_target

    return form_merge_resume_wf


def _suspended_process(test_client, sid) -> str:
    """Start `form_merge_resume_wf` and return the id of the process, which suspended on its confirm step."""
    response = test_client.post("/api/processes/form_merge_resume_wf", json=[{"subscription_id": sid}])
    assert response.status_code == HTTPStatus.CREATED, response.text
    process_id = response.json()["id"]
    assert test_client.get(f"/api/processes/{process_id}").json()["last_status"] == "suspended"
    return process_id


def _executed_step_names(test_client, process_id) -> list[str]:
    steps = test_client.get(f"/api/processes/{process_id}").json()["steps"]
    return [step["name"] for step in steps if step.get("executed")]


@pytest.mark.parametrize(
    "confirm_step, resume_input",
    [
        pytest.param(confirm_subscription, lambda sub, p2: {"subscription_id": sub}, id="same-subscription-id"),
        pytest.param(
            confirm_subscription, lambda sub, p2: {"subscription_id": sub.upper()}, id="same-subscription-id-uppercase"
        ),
        pytest.param(
            confirm_customer, lambda sub, p2: {"customer_id": "another-customer"}, id="customer-id-can-change"
        ),
    ],
)
def test_resume_accepts_repeated_validated_value_and_other_keys(
    confirm_step, resume_input, test_client, product_type_1_subscription_factory, generic_product_1, generic_product_2
):
    sub = product_type_1_subscription_factory()

    with WorkflowInstanceForTests(_resume_wf(confirm_step), "form_merge_resume_wf") as wf_table:
        generic_product_1.workflows.append(wf_table)
        db.session.commit()
        process_id = _suspended_process(test_client, sub)

        response = test_client.put(f"/api/processes/{process_id}/resume", json=[resume_input(sub, generic_product_2)])

        assert response.status_code == HTTPStatus.NO_CONTENT, response.text
        process = test_client.get(f"/api/processes/{process_id}").json()
        assert process["last_status"] == "completed"
        assert "Record target" in _executed_step_names(test_client, process_id)


@pytest.mark.parametrize(
    "confirm_step, resume_input, key",
    [
        pytest.param(
            confirm_subscription,
            lambda other, p2: {"subscription_id": other},
            "subscription_id",
            id="other-subscription-id",
        ),
        pytest.param(confirm_product, lambda other, p2: {"product": str(p2.product_id)}, "product", id="other-product"),
    ],
)
def test_resume_cannot_change_validated_value(
    confirm_step,
    resume_input,
    key,
    test_client,
    product_type_1_subscription_factory,
    generic_subscription_2,
    generic_product_1,
    generic_product_2,
):
    sub = product_type_1_subscription_factory()

    with WorkflowInstanceForTests(_resume_wf(confirm_step), "form_merge_resume_wf") as wf_table:
        generic_product_1.workflows.append(wf_table)
        db.session.commit()
        process_id = _suspended_process(test_client, sub)
        executed_before = _executed_step_names(test_client, process_id)

        response = test_client.put(
            f"/api/processes/{process_id}/resume", json=[resume_input(generic_subscription_2, generic_product_2)]
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
        assert response.json()["validation_errors"][0]["msg"] == f"{key} cannot be changed after the first page"
        process = test_client.get(f"/api/processes/{process_id}").json()
        assert process["last_status"] == "suspended"
        assert _executed_step_names(test_client, process_id) == executed_before
        assert _related_subscriptions(process_id) == {sub}
