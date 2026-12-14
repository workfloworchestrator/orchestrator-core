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

from collections.abc import Iterable
from typing import Iterator, NamedTuple
from uuid import UUID

import structlog
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.core.db import (
    SubscriptionTable,
    WorkflowTable,
    db,
)
from orchestrator.core.schemas import StepSchema, WorkflowSchema
from orchestrator.core.services.executors.types import ExecutorFunction
from orchestrator.core.services.subscriptions import TARGET_DEFAULT_USABLE_MAP, WF_USABLE_MAP
from orchestrator.core.targets import Target
from orchestrator.core.workflows import get_workflow

logger = structlog.get_logger(__name__)


def _get_steps(workflow: WorkflowTable) -> list[StepSchema]:
    if registered_workflow := get_workflow(workflow.name):
        return [StepSchema(name=step.name) for step in registered_workflow.steps]
    raise AssertionError(f"Workflow {workflow.name} should be registered")


def _to_workflow_schema(workflow: WorkflowTable, include_steps: bool = False) -> WorkflowSchema:
    extra_kwargs = {"steps": _get_steps(workflow)} if include_steps else {}

    return WorkflowSchema(
        workflow_id=workflow.workflow_id,
        name=workflow.name,
        target=workflow.target,
        is_task=workflow.is_task,
        description=workflow.description,
        created_at=workflow.created_at,
        **extra_kwargs,
    )


def _add_filter(stmt: Select, filters: dict | None) -> Select:
    for k, v in (filters or {}).items():
        stmt = stmt.where(WorkflowTable.__dict__[k] == v)
    return stmt


def get_workflows(
    filters: dict | None = None, include_steps: bool = False, include_deleted: bool = False
) -> Iterable[WorkflowSchema]:
    stmt: Select = select(WorkflowTable) if include_deleted else WorkflowTable.select()
    workflows = db.session.scalars(_add_filter(stmt, filters)).all()

    return [_to_workflow_schema(wf, include_steps=include_steps) for wf in workflows]


async def get_workflows_async(
    session: AsyncSession,
    filters: dict | None = None,
    include_steps: bool = False,
    include_deleted: bool = False,
) -> list[WorkflowSchema]:
    stmt: Select = select(WorkflowTable) if include_deleted else WorkflowTable.select()
    workflows = await session.scalars(_add_filter(stmt, filters))

    return [_to_workflow_schema(wf, include_steps=include_steps) for wf in workflows]


def get_workflow_by_name(workflow_name: str) -> WorkflowTable | None:
    return db.session.scalar(select(WorkflowTable).where(WorkflowTable.name == workflow_name))


async def get_workflow_by_name_async(workflow_name: str, session: AsyncSession) -> WorkflowTable | None:
    """Async counterpart to `get_workflow_by_name` for use in async endpoints."""
    return await session.scalar(select(WorkflowTable).where(WorkflowTable.name == workflow_name))


def get_workflow_by_workflow_id(workflow_id: str) -> WorkflowTable | None:
    return db.session.scalar(select(WorkflowTable).where(WorkflowTable.workflow_id == workflow_id))


async def get_workflow_by_workflow_id_async(workflow_id: str, session: AsyncSession) -> WorkflowTable | None:
    """Async counterpart to `get_workflow_by_workflow_id` for use in async endpoints."""
    stmt = select(WorkflowTable).where(WorkflowTable.workflow_id == workflow_id)
    return await session.scalar(stmt)


def get_validation_product_workflows_for_subscription(
    subscription: SubscriptionTable,
) -> list:
    return [workflow.name for workflow in subscription.product.workflows if workflow.target == Target.VALIDATE]


class SubscriptionValidations(NamedTuple):
    """Object containing a subscription's validation workflows and some metadata."""

    subscription_id: UUID
    subscription_status: str
    product_type: str
    workflows: list[str]


def get_subscription_validations(subscriptions: list[SubscriptionTable]) -> list[SubscriptionValidations]:

    def generate() -> Iterator[SubscriptionValidations]:
        for subscription in subscriptions:
            validation_product_workflows = get_validation_product_workflows_for_subscription(subscription)
            if not validation_product_workflows:
                logger.warning(
                    "Subscription has no validation workflow",
                    subscription=subscription,
                    product=subscription.product.name,
                )
                continue
            yield SubscriptionValidations(
                subscription_id=subscription.subscription_id,
                subscription_status=subscription.status,
                product_type=subscription.product.product_type,
                workflows=validation_product_workflows,
            )

    return list(generate())


def start_subscription_validations(
    info: SubscriptionValidations,
    product_type_filter: str | None = None,
) -> list:
    """Start validation workflows for a subscription.

    Note: this function is designed to be used from within a workflow step function.
    """
    result = []

    for workflow_name in info.workflows:
        target_system = TARGET_DEFAULT_USABLE_MAP[Target.SYSTEM]
        system_usable_when = WF_USABLE_MAP.get(workflow_name, target_system)
        target_validate = TARGET_DEFAULT_USABLE_MAP[Target.VALIDATE]
        validate_usable_when = WF_USABLE_MAP.get(workflow_name, target_validate)

        usable_when = system_usable_when + validate_usable_when
        if info.subscription_status in usable_when and (
            product_type_filter is None or info.product_type == product_type_filter
        ):
            json = [{"subscription_id": str(info.subscription_id)}]

            # against circular import
            from orchestrator.core.services.processes import get_execution_context

            validate_func = get_execution_context()[ExecutorFunction.VALIDATE]

            # Allow the executor function to create the process
            db.session.enable_commit()
            try:
                validate_func(workflow_name, json=json)
            finally:
                # Disable committing again
                db.session.disable_commit()

            result.append(
                {
                    "workflow_name": workflow_name,
                    "subscription_id": (info.subscription_id),
                    "product_type": (info.product_type),
                }
            )

    return result
