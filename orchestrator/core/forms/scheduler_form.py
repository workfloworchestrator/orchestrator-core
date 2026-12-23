# Copyright 2019-2026 SURF, GÉANT, ESnet.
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

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

import structlog
from apscheduler.triggers.cron import CronTrigger
from pydantic import AfterValidator, ConfigDict, model_validator
from sqlalchemy import select
from typing_extensions import TypedDict

from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.db import ProductTable, SubscriptionTable, db
from orchestrator.core.db.models import WorkflowTable
from orchestrator.core.forms.apscheduler_dow_fix import maybe_translate_dow
from orchestrator.core.forms.validators import Choice
from orchestrator.core.forms.validators.timestamp import to_timestamp_field
from orchestrator.core.services.subscriptions import (
    TARGET_DEFAULT_USABLE_MAP,
    WF_USABLE_MAP,
    WF_USABLE_WHILE_OUT_OF_SYNC,
)
from orchestrator.core.targets import Target
from orchestrator.core.utils.auth import AuthContext
from orchestrator.core.workflow import Workflow, default_user_inputs
from orchestrator.core.workflows import get_workflow
from pydantic_forms.types import FormGenerator, FormGeneratorAsync, State
from pydantic_forms.validators import callout
from pydantic_forms.validators.components.callout import CalloutMessageType
from pydantic_forms.validators.components.read_only import read_only_field

logger = structlog.get_logger(__name__)


class ScheduleTypeEnum(Choice):
    DATE = "Once"
    INTERVAL = "Interval"
    CRON = "Cron"


class Intervals(Choice):
    ONE_HOUR = "1 hour"
    TWO_HOURS = "2 hours"
    FOUR_HOURS = "4 hours"
    TWELVE_HOURS = "12 hours"
    TWENTY_FOUR_HOURS = "24 hours"
    ONE_WEEK = "1 week"
    TWO_WEEKS = "2 weeks"
    ONE_MONTH = "1 months"


class ButtonConfig(TypedDict, total=False):
    text: str


class Buttons(TypedDict):
    previous: ButtonConfig
    next: ButtonConfig


FasterIntervalCallout = callout(
    header="Need a finer interval?",
    message="The shortest option here is 1 hour. For anything shorter, down to seconds, "
    "switch to a Cron schedule instead.",
    message_type=CalloutMessageType.PRIMARY,
)


INTERVAL_MAPPING = {
    Intervals.ONE_HOUR: {"hours": 1},
    Intervals.TWO_HOURS: {"hours": 2},
    Intervals.FOUR_HOURS: {"hours": 4},
    Intervals.TWELVE_HOURS: {"hours": 12},
    Intervals.TWENTY_FOUR_HOURS: {"hours": 24},
    Intervals.ONE_WEEK: {"weeks": 1},
    Intervals.TWO_WEEKS: {"weeks": 2},
    Intervals.ONE_MONTH: {"weeks": 4},
}


def get_interval_kwargs(form_data: dict) -> dict:
    return {"start_date": form_data["start_date"]} | INTERVAL_MAPPING[form_data["interval"]]


def _cron_fields(cron: str) -> dict[str, str]:
    """Map cron field strings to their CronTrigger keyword names.

    A 5-field expression is minute..day_of_week; a 6-field one adds a leading second.
    """
    fields = cron.split()
    match len(fields):
        case 5:
            names = ["minute", "hour", "day", "month", "day_of_week"]
        case 6:
            names = ["second", "minute", "hour", "day", "month", "day_of_week"]
        case _:
            raise ValueError(
                "A cron schedule needs 5 fields (minute hour day month day_of_week) or 6 with a leading second"
            )
    return dict(zip(names, fields, strict=True))


def _cron_field_error(name: str, value: str) -> str | None:
    """Return a field-scoped error message if ``value`` is invalid for cron field ``name``, else None.

    ``value`` is the raw user-typed value; for day_of_week it is translated before passing to
    CronTrigger so that crontab integers (0-7 Sunday alias) are accepted. See
    [Issue #1930](https://github.com/workfloworchestrator/orchestrator-core/issues/1930)
    Error messages always show the original user-typed value returned error values are unambiguous.
    """
    try:
        translated = maybe_translate_dow(value) if name == "day_of_week" else value
        CronTrigger(**{name: translated})
        return None
    except ValueError as exc:
        return f"{name} {value!r}: {exc}"


def validate_cron(cron: str) -> str:
    """Reject invalid cron expressions at form time.

    Each field is validated on its own (minute 0-59, hour 0-23, day 1-31, month 1-12, day_of_week
    0-7; a leading second 0-59 with 6 fields) so the error names the offending field(s) and reports
    all of them at once, instead of failing silently later in the scheduler queue.
    """
    if errors := [msg for name, value in _cron_fields(cron).items() if (msg := _cron_field_error(name, value))]:
        raise ValueError("; ".join(errors))
    return cron


def get_cron_kwargs(form_data: dict) -> dict:
    fields = _cron_fields(form_data["cron"])
    fields["day_of_week"] = maybe_translate_dow(fields["day_of_week"])
    return {"start_date": form_data["start_date"]} | fields


def _get_workflow_products(workflow_name: str) -> list[ProductTable]:
    """Return {product_id: ProductTable} for products associated with a workflow.

    Should never return an empty list if database is correct, but raise a RuntimeError
    if that happens
    """
    products = db.session.scalars(
        select(ProductTable).where(ProductTable.workflows.any(WorkflowTable.name == workflow_name))
    ).all()
    if not products:
        raise RuntimeError(f"No products found associated to workflow {workflow_name!r}")
    return list(products)


def _subscription_choice_map(product_id: UUID, workflow_name: str, target: Target) -> dict[str, str]:
    """Return {subscription_id: description} for subscriptions eligible for a workflow.

    Drop down menu item labels are composed of:
    "<first 4 hex chars of sub.subscription_id> <sub.description>"

    Filters by:
    - product_id
    - status in usable statuses for the workflow/target
    - insync (unless workflow is in WF_USABLE_WHILE_OUT_OF_SYNC)
    """
    usable_statuses = WF_USABLE_MAP.get(workflow_name, TARGET_DEFAULT_USABLE_MAP[target])

    stmt = (
        select(SubscriptionTable)
        .where(SubscriptionTable.product_id == product_id)
        .where(SubscriptionTable.status.in_(usable_statuses))
    )
    if workflow_name not in WF_USABLE_WHILE_OUT_OF_SYNC:
        stmt = stmt.where(SubscriptionTable.insync.is_(True))
    stmt = stmt.order_by(SubscriptionTable.description)

    subscriptions = db.session.scalars(stmt).all()

    uuids = [str(s.subscription_id) for s in subscriptions]
    labels = [f"{str(s.subscription_id)[:4]} {s.description}" for s in subscriptions]

    return dict(zip(uuids, labels))


async def _check_authorize(workflow: Workflow, user_model: OIDCUserModel | None) -> bool:
    context = AuthContext(user=user_model, workflow=workflow, action="start_workflow")
    return await workflow.authorize_callback(context)


async def get_tasks(user_model: OIDCUserModel | None) -> dict[str, tuple[Workflow, UUID, str]]:
    tasks = db.session.scalars(select(WorkflowTable))
    return {
        task_row.name: (workflow, task_row.workflow_id, task_row.description)
        for task_row in tasks
        if (workflow := get_workflow(task_row.name)) and await _check_authorize(workflow, user_model)
    }


def has_initial_form(task: Workflow) -> bool:
    try:
        gen = task.initial_input_form({})
        form = next(gen)
        if form.model_fields:
            return True
    except StopIteration:
        return False
    except Exception as exc:
        logger.debug("Unexpected error when trying task.initial_input_form", task=task.name, error=exc)
        return True
    return False


def form_generator_send(form_generator: FormGenerator, data: dict | None) -> tuple[bool, dict]:
    try:
        return False, form_generator.send(data)  # type: ignore
    except StopIteration as e:
        return True, e.value


def _build_product_form(products: list[ProductTable], config: ConfigDict) -> type:
    """Return a SelectProductForm class for choosing among multiple products."""
    from orchestrator.core.forms import FormPage

    product_mapping = {str(product.product_id): (str(product.product_id), product.name) for product in products}
    ProductChoice = Choice.__call__("ProductChoice", product_mapping)

    class SelectProductForm(FormPage):
        model_config = config
        product_type: ProductChoice  # type: ignore[valid-type]

    return SelectProductForm


def _build_subscription_form(sub_map: dict[str, str], config: ConfigDict) -> type:
    """Return a SelectSubscriptionForm class for choosing among eligible subscriptions.

    Displays a separate, no-op form with a 'callout' banner in the case there
    are no valid subscriptions passed into the function (empty `sub_map`)
    """
    from orchestrator.core.forms import FormPage

    if not sub_map:
        NoSubsCallout = callout(
            header="No eligible subscriptions",
            message=(
                "There are no active, in-sync subscriptions available for this workflow. "
                "Create a subscription first, then come back to schedule it."
            ),
            message_type=CalloutMessageType.WARNING,
        )

        class NoEligibleSubscriptionsForm(FormPage):
            model_config = config
            no_eligible_subscriptions: NoSubsCallout  # type: ignore[valid-type]

            @model_validator(mode="before")
            @classmethod
            def check_eligible_subscriptions(cls, data: Any) -> Any:
                raise ValueError(
                    "No eligible subscriptions found for this workflow. "
                    "Ensure at least one active, in-sync subscription exists for this product."
                )

        return NoEligibleSubscriptionsForm

    SubscriptionChoice = Choice.__call__("SubscriptionChoice", {k: (k, v) for k, v in sub_map.items()})

    class SelectSubscriptionForm(FormPage):
        model_config = config
        subscription_id_info: SubscriptionChoice  # type: ignore[valid-type]

    return SelectSubscriptionForm


def _get_trigger_kwargs(schedule_type: ScheduleTypeEnum, schedule_type_data: dict) -> dict:
    """Return APScheduler trigger kwargs for the chosen schedule type."""
    match schedule_type:
        case ScheduleTypeEnum.INTERVAL:
            return get_interval_kwargs(schedule_type_data)
        case ScheduleTypeEnum.CRON:
            return get_cron_kwargs(schedule_type_data)
        case _:
            return {"run_date": schedule_type_data["start_date"]}


async def configure_schedule_form(state: State) -> FormGeneratorAsync:
    from orchestrator.core.forms import FormPage, SubmitFormPage

    _model_config = ConfigDict(title="Create new schedule")
    user_model = OIDCUserModel(**_user_model) if (_user_model := state.get("user_model")) else None
    tasks = await get_tasks(user_model)
    task_choices = {name: description for name, (_, _, description) in tasks.items()}

    class ScheduleTaskChoiceForm(FormPage):
        model_config = _model_config
        task: Choice("TaskChoices", task_choices)  # type: ignore

    schedule_task_form = yield ScheduleTaskChoiceForm

    task_name = schedule_task_form.task.name
    task, workflow_id, description = tasks[task_name]

    # Subscription selection for modify/reconcile workflows
    selected_subscription_id = None
    if task.target in (Target.MODIFY, Target.RECONCILE):
        products = _get_workflow_products(task_name)

        if len(products) > 1:
            product_form = yield _build_product_form(products, _model_config)
            # "name" is the UUID "label" from the form Choice field.
            selected_product_id = UUID(product_form.product_type.name)
        else:
            selected_product_id = products[0].product_id

        sub_map = _subscription_choice_map(selected_product_id, task_name, task.target)

        # Will display an error to the user if sub_map is empty
        sub_form = yield _build_subscription_form(sub_map, _model_config)
        selected_subscription_id = UUID(sub_form.subscription_id_info.name)

    user_inputs = []
    if has_initial_form(task):
        form_state = {"workflow_target": task.target.value, "workflow_name": task.name} | state
        loop = asyncio.get_running_loop()
        sync_gen = task.initial_input_form(form_state)
        done, result = await loop.run_in_executor(None, form_generator_send, sync_gen, None)
        if selected_subscription_id is not None and not done:
            # Auto-fill the first page (UUID input) for modify/reconcile workflows
            validated = result(subscription_id=selected_subscription_id)  # type: ignore[operator]
            user_inputs.append(validated)
            done, result = await loop.run_in_executor(None, form_generator_send, sync_gen, validated)
        while not done:
            data = yield result
            user_inputs.append(data)
            done, result = await loop.run_in_executor(None, form_generator_send, sync_gen, data)

    class ScheduleTypeForm(FormPage):
        model_config = _model_config
        task: read_only_field(schedule_task_form.task)  # type: ignore
        schedule_type: ScheduleTypeEnum

    schedule_type_form = yield ScheduleTypeForm

    current_date = datetime.now(UTC)
    default_timestamp = int((current_date + timedelta(hours=1)).timestamp())
    DateTimeField = to_timestamp_field(min_date=current_date)

    class ScheduleDateForm(SubmitFormPage):
        model_config = _model_config
        task: read_only_field(schedule_type_form.task)  # type: ignore
        schedule_type: read_only_field(schedule_type_form.schedule_type)  # type: ignore

        start_date: DateTimeField = default_timestamp  # type: ignore
        if schedule_type_form.schedule_type == ScheduleTypeEnum.INTERVAL:
            interval_callout: FasterIntervalCallout  # type: ignore[valid-type]
            interval: Intervals
        if schedule_type_form.schedule_type == ScheduleTypeEnum.CRON:
            cron: Annotated[str, AfterValidator(validate_cron)]

        buttons: Buttons = {"previous": {}, "next": {"text": "Create Schedule"}}

    schedule_date_form = yield ScheduleDateForm
    _schedule_type_data = schedule_date_form.model_dump()
    schedule_type_data = _schedule_type_data | {
        "start_date": datetime.fromtimestamp(_schedule_type_data["start_date"], UTC)
    }

    trigger_kwargs = _get_trigger_kwargs(schedule_date_form.schedule_type, schedule_type_data)

    yield {
        "workflow_id": workflow_id,
        "workflow_name": task_name,
        "trigger": schedule_type_data["schedule_type"].name.lower(),
        "trigger_kwargs": trigger_kwargs,
        "user_inputs": user_inputs or default_user_inputs(),
        "scheduled_type": "create",
        "name": description,
    }
