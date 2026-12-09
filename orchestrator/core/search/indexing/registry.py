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

from dataclasses import dataclass
from typing import Generic, TypeVar
from uuid import UUID

from sqlalchemy import case, cast, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import Select

from orchestrator.core.db import (
    ProcessTable,
    ProductBlockTable,
    ProductTable,
    ResourceTypeTable,
    SubscriptionTable,
    WorkflowTable,
)
from orchestrator.core.db.database import BaseModel
from orchestrator.core.db.models import WorkflowApschedulerJob
from orchestrator.core.search.core.types import EntityType, ExtractedField
from orchestrator.core.search.core.validators import is_uuid
from orchestrator.core.search.indexing.traverse import (
    BaseTraverser,
    ProcessTraverser,
    ProductBlockTraverser,
    ProductTraverser,
    ResourceTypeTraverser,
    ScheduleTraverser,
    SubscriptionTraverser,
    WorkflowTraverser,
)

ModelT = TypeVar("ModelT", bound=BaseModel)


@dataclass(frozen=True)
class EntityConfig(Generic[ModelT]):
    """A container for all configuration related to a specific entity type."""

    entity_kind: EntityType
    table: type[ModelT]

    traverser: "type[BaseTraverser]"
    pk_name: str
    root_name: str
    title_paths: list[str]  # List of field paths to check for title (with fallback)

    def get_all_query(self, entity_id: str | None = None) -> Select:
        query = select(self.table)
        if entity_id:
            pk_column = getattr(self.table, self.pk_name)
            query = query.where(pk_column == UUID(entity_id))
        return query

    def get_title_from_fields(self, fields: list[ExtractedField]) -> str:
        """Extract title from fields using configured paths."""
        for title_path in self.title_paths:
            for field in fields:
                if field.path == title_path and field.value:
                    return str(field.value)
        return "UNKNOWN"


@dataclass(frozen=True)
class ProcessConfig(EntityConfig[ProcessTable]):
    """Processes need to eager load workflow (for workflow_name/workflow_target) and linked subscriptions."""

    def get_all_query(self, entity_id: str | None = None) -> Select:
        from sqlalchemy.orm import selectinload

        from orchestrator.core.db import ProcessSubscriptionTable, SubscriptionTable

        # Loads workflow, subscriptions and product, and skips steps and product blocks
        # to keep the index lightweight.
        query = select(self.table).options(
            selectinload(self.table.workflow),
            selectinload(self.table.process_subscriptions)
            .selectinload(ProcessSubscriptionTable.subscription)
            .selectinload(SubscriptionTable.product),
        )
        if entity_id:
            pk_column = getattr(self.table, self.pk_name)
            query = query.where(pk_column == UUID(entity_id))
        return query


@dataclass(frozen=True)
class WorkflowConfig(EntityConfig[WorkflowTable]):
    """Workflows have a custom select() function that filters out deleted workflows."""

    def get_all_query(self, entity_id: str | None = None) -> Select:
        query = self.table.select()
        if entity_id:
            pk_column = getattr(self.table, self.pk_name)
            query = query.where(pk_column == UUID(entity_id))
        return query


# The UUID spellings PostgreSQL's uuid input accepts: 32 hex digits with an optional hyphen after any group
# of four, optionally wrapped in a matched pair of braces. Verified against PostgreSQL; a stored id outside
# this set would make the cast raise, and a valid spelling missing from it would go unmatched.
_UUID_BODY = r"[0-9A-Fa-f]{4}(?:-?[0-9A-Fa-f]{4}){7}"
PG_UUID_PATTERN = r"^(?:" + _UUID_BODY + r"|\{" + _UUID_BODY + r"\})$"


@dataclass(frozen=True)
class ScheduleConfig(EntityConfig[WorkflowApschedulerJob]):
    """Schedules are the rows of the workflow/APScheduler linker table, eager loaded with their workflow.

    The table holds the schedules made through the API or `load_schedules`, whose ids are UUIDs. The id column
    is a string, so a single-entity query compares it as a UUID rather than as a string.
    """

    def get_all_query(self, entity_id: str | None = None) -> Select:
        from sqlalchemy.orm import selectinload

        query = select(self.table).options(selectinload(self.table.workflow))
        if entity_id:
            # An exact string match misses a source row that stores the same UUID in another spelling (e.g.
            # uppercase), and a targeted reindex would then delete the index rows of a live schedule. Comparing
            # as UUIDs finds every spelling. Cast only the stored values PostgreSQL accepts as UUIDs: a linker
            # row whose id is not a UUID, written outside the API, would otherwise raise and fail the query for
            # every candidate, including valid schedules. Ids that are not UUIDs keep the exact match: they
            # can't be in the index, and casting them would make the database raise instead of matching nothing.
            if is_uuid(entity_id):
                stored_uuid = case(
                    (self.table.schedule_id.op("~")(PG_UUID_PATTERN), cast(self.table.schedule_id, postgresql.UUID))
                )
                query = query.where(stored_uuid == UUID(entity_id))
            else:
                query = query.where(self.table.schedule_id == entity_id)
        return query


@dataclass(frozen=True)
class ProductBlockConfig(EntityConfig[ProductBlockTable]):
    """Product blocks need to eager load resource_types and in_use_by product_blocks."""

    def get_all_query(self, entity_id: str | None = None) -> Select:
        from sqlalchemy.orm import selectinload

        from orchestrator.core.db.models import ProductBlockRelationTable

        query = select(self.table).options(
            selectinload(self.table.resource_types),
            selectinload(self.table.in_use_by_block_relations).selectinload(ProductBlockRelationTable.in_use_by),
            selectinload(self.table.depends_on_block_relations).selectinload(ProductBlockRelationTable.depends_on),
        )
        if entity_id:
            pk_column = getattr(self.table, self.pk_name)
            query = query.where(pk_column == UUID(entity_id))
        return query


@dataclass(frozen=True)
class ResourceTypeConfig(EntityConfig[ResourceTypeTable]):
    """Resource types need to eager load the product blocks that use them."""

    def get_all_query(self, entity_id: str | None = None) -> Select:
        from sqlalchemy.orm import selectinload

        # noload to prevent lazyloading of product_blocks relations
        query = select(self.table).options(selectinload(self.table.product_blocks).noload("*"))
        if entity_id:
            pk_column = getattr(self.table, self.pk_name)
            query = query.where(pk_column == UUID(entity_id))
        return query


ENTITY_CONFIG_REGISTRY: dict[EntityType, EntityConfig] = {
    EntityType.SUBSCRIPTION: EntityConfig(
        entity_kind=EntityType.SUBSCRIPTION,
        table=SubscriptionTable,
        traverser=SubscriptionTraverser,
        pk_name="subscription_id",
        root_name="subscription",
        title_paths=["subscription.description"],
    ),
    EntityType.PRODUCT: EntityConfig(
        entity_kind=EntityType.PRODUCT,
        table=ProductTable,
        traverser=ProductTraverser,
        pk_name="product_id",
        root_name="product",
        title_paths=["product.description", "product.name"],
    ),
    EntityType.PROCESS: ProcessConfig(
        entity_kind=EntityType.PROCESS,
        table=ProcessTable,
        traverser=ProcessTraverser,
        pk_name="process_id",
        root_name="process",
        title_paths=["process.workflow_name"],
    ),
    EntityType.WORKFLOW: WorkflowConfig(
        entity_kind=EntityType.WORKFLOW,
        table=WorkflowTable,
        traverser=WorkflowTraverser,
        pk_name="workflow_id",
        root_name="workflow",
        title_paths=["workflow.description", "workflow.name"],
    ),
    EntityType.PRODUCT_BLOCK: ProductBlockConfig(
        entity_kind=EntityType.PRODUCT_BLOCK,
        table=ProductBlockTable,
        traverser=ProductBlockTraverser,
        pk_name="product_block_id",
        root_name="product_block",
        title_paths=["product_block.description", "product_block.name"],
    ),
    EntityType.RESOURCE_TYPE: ResourceTypeConfig(
        entity_kind=EntityType.RESOURCE_TYPE,
        table=ResourceTypeTable,
        traverser=ResourceTypeTraverser,
        pk_name="resource_type_id",
        root_name="resource_type",
        title_paths=["resource_type.description", "resource_type.resource_type"],
    ),
    EntityType.SCHEDULE: ScheduleConfig(
        entity_kind=EntityType.SCHEDULE,
        table=WorkflowApschedulerJob,
        traverser=ScheduleTraverser,
        pk_name="schedule_id",
        root_name="schedule",
        title_paths=["schedule.name", "schedule.workflow_description", "schedule.workflow_name"],
    ),
}
