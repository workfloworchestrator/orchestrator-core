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

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from pydantic import ConfigDict, Field

from orchestrator.core.db.models import DESCRIPTION_LENGTH
from orchestrator.core.schemas.base import OrchestratorBaseModel
from orchestrator.core.targets import Target


class WorkflowBaseSchema(OrchestratorBaseModel):
    name: str
    target: Target
    is_task: bool = False
    description: str | None = None
    created_at: datetime | None = None


class StepSchema(OrchestratorBaseModel):
    name: str


class WorkflowSchema(WorkflowBaseSchema):
    workflow_id: UUID
    created_at: datetime
    steps: list[StepSchema] | None = None

    model_config = ConfigDict(from_attributes=True)


class SubscriptionRelationSchema(OrchestratorBaseModel):
    subscription_id: UUID
    subscription_description: str


class WorkflowListItemSchema(OrchestratorBaseModel):
    name: str
    description: str | None = None
    reason: str | None = None
    usable_when: list[Any] | None = None
    status: str | None = None
    action: str | None = None
    locked_relations: list[UUID] | None = None
    locked_relations_detail: list[SubscriptionRelationSchema] | None = None
    unterminated_in_use_by_subscriptions: list[UUID] | None = Field(
        default=None,
        description="Previously also returned as unterminated_parents (now removed). Use this field instead.",
    )
    unterminated_in_use_by_subscriptions_detail: list[SubscriptionRelationSchema] | None = None


#: The lowercase target fields of :class:`SubscriptionWorkflowListsSchema`. They duplicate the
#: uppercase ``CREATE`` / ``MODIFY`` / ... keys and are deprecated since 5.8. Removed in 6.0.0,
#: see workfloworchestrator/orchestrator-core#1820.
DEPRECATED_TARGET_FIELDS: frozenset[str] = frozenset(
    {"create", "modify", "terminate", "system", "validate_", "reconcile"}
)


class SubscriptionWorkflowListsSchema(OrchestratorBaseModel):
    reason: str | None = None
    locked_relations: list[UUID] | None = None
    locked_relations_detail: list[SubscriptionRelationSchema] | None = None
    CREATE: list[WorkflowListItemSchema]
    MODIFY: list[WorkflowListItemSchema]
    TERMINATE: list[WorkflowListItemSchema]
    SYSTEM: list[WorkflowListItemSchema]
    RECONCILE: list[WorkflowListItemSchema]
    VALIDATE: list[WorkflowListItemSchema] = Field(default_factory=list)
    # Deprecated lowercase aliases of the uppercase fields above; removed in 6.0.0.
    create: list[WorkflowListItemSchema] = Field(json_schema_extra={"deprecated": True})
    modify: list[WorkflowListItemSchema] = Field(json_schema_extra={"deprecated": True})
    terminate: list[WorkflowListItemSchema] = Field(json_schema_extra={"deprecated": True})
    system: list[WorkflowListItemSchema] = Field(json_schema_extra={"deprecated": True})
    reconcile: list[WorkflowListItemSchema] = Field(json_schema_extra={"deprecated": True})
    validate_: list[WorkflowListItemSchema] = Field(
        default_factory=list, alias="validate", json_schema_extra={"deprecated": True}
    )


class WorkflowPatchSchema(OrchestratorBaseModel):
    description: Annotated[str, Field(max_length=DESCRIPTION_LENGTH)] | None = None
