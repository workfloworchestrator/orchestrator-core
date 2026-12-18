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

from __future__ import annotations

import enum
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from uuid import UUID

import sqlalchemy
import structlog
from deprecated import deprecated
from more_itertools import first_true
from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    TEXT,
    TIMESTAMP,
    Boolean,
    Column,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    PrimaryKeyConstraint,
    Select,
    String,
    Table,
    TypeDecorator,
    UniqueConstraint,
    select,
    text,
)
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.engine import Dialect
from sqlalchemy.exc import DontWrapMixin
from sqlalchemy.ext.associationproxy import association_proxy
from sqlalchemy.ext.orderinglist import ordering_list
from sqlalchemy.orm import Mapped, deferred, mapped_column, object_session, relationship, undefer, with_parent
from sqlalchemy.sql.functions import GenericFunction
from sqlalchemy_utils import LtreeType, TSVectorType, UUIDType

from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db.database import BaseModel, SearchQuery
from orchestrator.core.search.core.types import FieldType
from orchestrator.core.settings import llm_settings
from orchestrator.core.targets import Target
from orchestrator.core.utils.datetime import nowtz
from orchestrator.core.version import GIT_COMMIT_HASH

if TYPE_CHECKING:
    from orchestrator.core.search.query.state import QueryState

logger = structlog.get_logger(__name__)

TAG_LENGTH = 20
STATUS_LENGTH = 255

# Field length limits chosen based on expected usage patterns
# These values are intended to be reasonable, but give lots of wiggle room
# If these values are updated, they also need to be updated in a migration, as in migration d69e10434a04
NOTE_LENGTH = 5000
DESCRIPTION_LENGTH = 2000
FAILED_REASON_LENGTH = 10000
TRACEBACK_LENGTH = 50000
RESOURCE_VALUE_LENGTH = 10000
DOMAIN_MODEL_ATTR_LENGTH = 255


class StringThatAutoConvertsToNullWhenEmpty(TypeDecorator):
    """A String type that converts empty strings to NULL on save."""

    impl = String
    cache_ok = True
    python_type = str

    def __init__(self, length: int | None = None):
        super().__init__(length)

    def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
        """Called when saving to DB - convert empty/whitespace to NULL."""
        if value is not None and value.strip() == "":
            return None
        return value

    def process_result_value(self, value: str | None, dialect: Dialect) -> str | None:
        """Called when loading from DB - return as-is."""
        return value


class UtcTimestampError(Exception, DontWrapMixin):
    pass


class UtcTimestamp(TypeDecorator):
    """Timestamps in UTC.

    This column type always returns timestamps with the UTC timezone, regardless of the database/connection time zone
    configuration. It also guards against accidentally trying to store Python naive timestamps (those without a time
    zone).
    """

    impl = sqlalchemy.types.TIMESTAMP(timezone=True)
    cache_ok = False
    python_type = datetime

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is not None:
            if value.tzinfo is None:
                raise UtcTimestampError(f"Expected timestamp with tzinfo. Got naive timestamp {value!r} instead")
        return value

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value.astimezone(timezone.utc) if value else value


class InputStateTable(BaseModel):
    __tablename__ = "input_states"

    class InputType(enum.Enum):
        user_input = "user_input"
        initial_state = "initial_state"

    input_state_id = mapped_column(UUIDType, primary_key=True, server_default=text("uuid_generate_v4()"), index=True)
    process_id = mapped_column("pid", UUIDType, ForeignKey("processes.pid", ondelete="CASCADE"), nullable=False)
    input_state = mapped_column(pg.JSONB(), nullable=False)
    input_time = mapped_column(UtcTimestamp, server_default=text("current_timestamp()"), nullable=False)
    input_type = mapped_column(Enum(InputType), nullable=False)


class ProcessTable(BaseModel):
    __tablename__ = "processes"

    process_id = mapped_column("pid", UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True, index=True)
    workflow_id = mapped_column("workflow_id", UUIDType, ForeignKey("workflows.workflow_id"), nullable=False)
    assignee = mapped_column(String(50), server_default=Assignee.SYSTEM, nullable=False)
    last_status = mapped_column(String(50), nullable=False)
    last_step = mapped_column(String(255), nullable=True)
    started_at = mapped_column(UtcTimestamp, server_default=text("current_timestamp()"), nullable=False)
    last_modified_at = mapped_column(
        UtcTimestamp, server_default=text("current_timestamp()"), onupdate=nowtz, nullable=False
    )
    failed_reason = mapped_column(String(FAILED_REASON_LENGTH))
    traceback = mapped_column(String(TRACEBACK_LENGTH))
    created_by = mapped_column(String(255), nullable=True)
    is_task = mapped_column(Boolean, nullable=False, server_default=text("false"), index=True)
    note = mapped_column(StringThatAutoConvertsToNullWhenEmpty(NOTE_LENGTH))

    steps = relationship(
        "ProcessStepTable", cascade="delete", passive_deletes=True, order_by="asc(ProcessStepTable.completed_at)"
    )
    input_states = relationship("InputStateTable", cascade="delete", order_by="desc(InputStateTable.input_time)")
    process_subscriptions = relationship("ProcessSubscriptionTable", back_populates="process", passive_deletes=True)
    workflow = relationship("WorkflowTable", back_populates="processes")

    subscriptions = association_proxy("process_subscriptions", "subscription")

    @property
    def workflow_name(self) -> Column:
        return self.workflow.name

    @property
    def workflow_target(self) -> Column:
        return self.workflow.target


class ProcessStepTable(BaseModel):
    __tablename__ = "process_steps"
    # A fork step has both columns, an ordinary step has neither; `create_fork_step` inserts them together.
    __table_args__ = (
        sqlalchemy.CheckConstraint(
            "(branch_kind IS NULL) = (branch_count IS NULL)", name="ck_process_steps_branch_kind_count_set_together"
        ),
    )

    step_id = mapped_column("stepid", UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    process_id = mapped_column(
        "pid", UUIDType, ForeignKey("processes.pid", ondelete="CASCADE"), nullable=False, index=True
    )
    name = mapped_column(String(), nullable=False)
    importance = mapped_column(String(20), nullable=False, server_default="default")
    status = mapped_column(String(50), nullable=False)
    state = mapped_column(pg.JSONB(), nullable=False)
    created_by = mapped_column(String(255), nullable=True)
    completed_at = mapped_column(UtcTimestamp, server_default=text("statement_timestamp()"), nullable=False)
    started_at = mapped_column(UtcTimestamp, server_default=text("statement_timestamp()"), nullable=False)
    commit_hash = mapped_column(String(40), nullable=True, default=GIT_COMMIT_HASH)

    # Fork/branch tracking (fork steps are those with a branch_kind)
    branch_count = mapped_column(Integer(), nullable=True)  # Number of branches the fork step fans out into
    branch_kind = mapped_column(String(50), nullable=True)  # BranchKind value; NULL for ordinary steps
    branches_completed = mapped_column(Integer(), nullable=False, server_default=text("0"))  # Finished branches so far

    # Relationships for branch steps
    child_step_relations: Mapped[list["ProcessStepRelationTable"]] = relationship(
        "ProcessStepRelationTable",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="parent_step",
        foreign_keys="[ProcessStepRelationTable.parent_step_id]",
        order_by="ProcessStepRelationTable.order_id",
        lazy="raise",
    )
    parent_step_relations: Mapped[list["ProcessStepRelationTable"]] = relationship(
        "ProcessStepRelationTable",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="child_step",
        foreign_keys="[ProcessStepRelationTable.child_step_id]",
        lazy="raise",
    )

    child_steps = association_proxy("child_step_relations", "child_step")


BRANCH_POSITION_CONSTRAINT_NAME = "uq_process_step_relations_branch_position"


class ProcessStepRelationTable(BaseModel):
    __tablename__ = "process_step_relations"
    # One row per position in a branch: two workers that run the same branch cannot both write the row after it.
    __table_args__ = (
        UniqueConstraint("parent_step_id", "branch_index", "order_id", name=BRANCH_POSITION_CONSTRAINT_NAME),
    )

    parent_step_id = mapped_column(
        UUIDType,
        ForeignKey("process_steps.stepid", ondelete="CASCADE"),
        primary_key=True,
    )
    child_step_id = mapped_column(
        UUIDType,
        ForeignKey("process_steps.stepid", ondelete="CASCADE"),
        primary_key=True,
    )
    order_id = mapped_column(Integer(), primary_key=True)
    branch_index = mapped_column(Integer(), nullable=False)
    seed_state = mapped_column(pg.JSONB(none_as_null=True), nullable=True)

    parent_step: Mapped["ProcessStepTable"] = relationship(
        "ProcessStepTable",
        back_populates="child_step_relations",
        foreign_keys=[parent_step_id],
    )
    child_step: Mapped["ProcessStepTable"] = relationship(
        "ProcessStepTable",
        back_populates="parent_step_relations",
        foreign_keys=[child_step_id],
        lazy="raise",
    )


class ProcessSubscriptionTable(BaseModel):
    __tablename__ = "processes_subscriptions"

    id = mapped_column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    process_id = mapped_column(
        "pid", UUIDType, ForeignKey("processes.pid", ondelete="CASCADE"), index=True, nullable=False
    )
    subscription_id = mapped_column(UUIDType, ForeignKey("subscriptions.subscription_id"), nullable=False, index=True)
    created_at = mapped_column(UtcTimestamp, server_default=text("current_timestamp()"), nullable=False)

    # FIXME: workflow_target is already stored in the workflow table, this column should get removed in a later release.
    workflow_target = mapped_column(String(255), nullable=True)

    process = relationship("ProcessTable", back_populates="process_subscriptions")
    subscription = relationship("SubscriptionTable", back_populates="processes")


processes_subscriptions_ix = Index(
    "processes_subscriptions_ix", ProcessSubscriptionTable.process_id, ProcessSubscriptionTable.subscription_id
)

product_product_block_association = Table(
    "product_product_blocks",
    BaseModel.metadata,
    Column("product_id", UUIDType, ForeignKey("products.product_id", ondelete="CASCADE"), primary_key=True),
    Column(
        "product_block_id",
        UUIDType,
        ForeignKey("product_blocks.product_block_id", ondelete="CASCADE"),
        primary_key=True,
    ),
)

product_block_resource_type_association = Table(
    "product_block_resource_types",
    BaseModel.metadata,
    Column(
        "product_block_id",
        UUIDType,
        ForeignKey("product_blocks.product_block_id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "resource_type_id",
        UUIDType,
        ForeignKey("resource_types.resource_type_id", ondelete="CASCADE"),
        primary_key=True,
    ),
)

product_workflows_association = Table(
    "products_workflows",
    BaseModel.metadata,
    Column("product_id", UUIDType, ForeignKey("products.product_id", ondelete="CASCADE"), primary_key=True),
    Column("workflow_id", UUIDType, ForeignKey("workflows.workflow_id", ondelete="CASCADE"), primary_key=True),
)


class ProductTable(BaseModel):
    __tablename__ = "products"
    __table_args__ = {"extend_existing": True}

    __allow_unmapped__ = True

    product_id = mapped_column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    name = mapped_column(String(), nullable=False, unique=True)
    description = mapped_column(String(DESCRIPTION_LENGTH), nullable=False)
    product_type = mapped_column(String(255), nullable=False)
    tag = mapped_column(String(TAG_LENGTH), nullable=False, index=True)
    status = mapped_column(String(STATUS_LENGTH), nullable=False)
    created_at = mapped_column(UtcTimestamp, nullable=False, server_default=text("current_timestamp()"))
    end_date = mapped_column(UtcTimestamp)

    product_blocks = relationship(
        "ProductBlockTable",
        secondary=product_product_block_association,
        back_populates="products",
        passive_deletes=True,
    )
    workflows = relationship(
        "WorkflowTable",
        secondary=product_workflows_association,
        secondaryjoin="and_(products_workflows.c.workflow_id == WorkflowTable.workflow_id, "
        "WorkflowTable.deleted_at == None)",
        back_populates="products",
        passive_deletes=True,
    )
    fixed_inputs = relationship(
        "FixedInputTable", cascade="all, delete-orphan", back_populates="product", passive_deletes=True
    )

    def find_block_by_name(self, name: str) -> ProductBlockTable:
        if session := object_session(self):
            return session.scalars(
                select(ProductBlockTable).where(
                    with_parent(self, ProductTable.product_blocks), ProductBlockTable.name == name
                )
            ).one()
        raise AssertionError("Session should not be None")

    def fixed_input_value(self, name: str) -> str:
        if session := object_session(self):
            return session.scalars(
                select(FixedInputTable.value).where(
                    with_parent(self, ProductTable.fixed_inputs), FixedInputTable.name == name
                )
            ).one()
        raise AssertionError("Session should not be None")

    def _subscription_workflow_key(self, target: Target) -> str | None:
        wfs = list(filter(lambda w: w.target == target, self.workflows))
        return wfs[0].name if len(wfs) > 0 else None

    def create_subscription_workflow_key(self) -> str | None:
        return self._subscription_workflow_key(Target.CREATE)

    def terminate_subscription_workflow_key(self) -> str | None:
        return self._subscription_workflow_key(Target.TERMINATE)

    def modify_subscription_workflow_key(self, name: str) -> str | None:
        wfs = list(filter(lambda w: w.target == Target.MODIFY and w.name == name, self.workflows))
        return wfs[0].name if len(wfs) > 0 else None

    def workflow_by_key(self, name: str) -> WorkflowTable | None:
        return first_true(self.workflows, None, lambda wf: wf.name == name)


class FixedInputTable(BaseModel):
    __tablename__ = "fixed_inputs"
    __table_args__ = (UniqueConstraint("name", "product_id"), {"extend_existing": True})

    fixed_input_id = mapped_column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    name = mapped_column(String(), nullable=False)
    value = mapped_column(String(), nullable=False)
    created_at = mapped_column(TIMESTAMP(timezone=True), nullable=False, server_default=text("current_timestamp()"))
    product_id = mapped_column(UUIDType, ForeignKey("products.product_id", ondelete="CASCADE"), nullable=False)

    product = relationship("ProductTable", back_populates="fixed_inputs")


class ProductBlockTable(BaseModel):
    __tablename__ = "product_blocks"

    __allow_unmapped__ = True

    product_block_id = mapped_column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    name = mapped_column(String(), nullable=False, unique=True)
    description = mapped_column(String(DESCRIPTION_LENGTH), nullable=False)
    tag = mapped_column(String(TAG_LENGTH))
    status = mapped_column(String(STATUS_LENGTH))
    created_at = mapped_column(UtcTimestamp, nullable=False, server_default=text("current_timestamp()"))
    end_date = mapped_column(UtcTimestamp)

    products = relationship(
        "ProductTable", secondary=product_product_block_association, back_populates="product_blocks"
    )
    resource_types = relationship(
        "ResourceTypeTable",
        secondary=product_block_resource_type_association,
        back_populates="product_blocks",
        passive_deletes=True,
    )
    in_use_by_block_relations: Mapped[list[ProductBlockRelationTable]] = relationship(
        "ProductBlockRelationTable",
        lazy="subquery",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="depends_on",
        foreign_keys="[ProductBlockRelationTable.depends_on_id]",
    )
    depends_on_block_relations: Mapped[list[ProductBlockRelationTable]] = relationship(
        "ProductBlockRelationTable",
        lazy="subquery",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="in_use_by",
        foreign_keys="[ProductBlockRelationTable.in_use_by_id]",
    )

    in_use_by = association_proxy(
        "in_use_by_block_relations",
        "in_use_by",
        creator=lambda in_use_by: ProductBlockRelationTable(in_use_by=in_use_by),
    )
    depends_on = association_proxy(
        "depends_on_block_relations",
        "depends_on",
        creator=lambda depends_on: ProductBlockRelationTable(depends_on=depends_on),
    )

    @staticmethod
    def find_by_name(name: str) -> ProductBlockTable:
        from orchestrator.core.db import db

        return db.session.scalars(select(ProductBlockTable).where(ProductBlockTable.name == name)).one()

    @staticmethod
    def find_by_tag(tag: str) -> ProductBlockTable:
        from orchestrator.core.db import db

        return db.session.scalars(select(ProductBlockTable).where(ProductBlockTable.tag == tag)).one()

    def find_resource_type_by_name(self, name: str) -> ResourceTypeTable:
        if session := object_session(self):
            return session.scalars(
                select(ResourceTypeTable).where(
                    with_parent(self, ProductBlockTable.resource_types), ResourceTypeTable.resource_type == name
                )
            ).one()
        raise AssertionError("Session should not be None")


ProductBlockTable.parent_relations = ProductBlockTable.in_use_by_block_relations
ProductBlockTable.children_relations = ProductBlockTable.depends_on_block_relations


class ProductBlockRelationTable(BaseModel):
    __tablename__ = "product_block_relations"

    in_use_by_id = mapped_column(
        UUIDType, ForeignKey("product_blocks.product_block_id", ondelete="CASCADE"), primary_key=True
    )
    depends_on_id = mapped_column(
        UUIDType, ForeignKey("product_blocks.product_block_id", ondelete="CASCADE"), primary_key=True
    )
    min = mapped_column(Integer())
    max = mapped_column(Integer())

    depends_on: Mapped[ProductBlockTable] = relationship(
        "ProductBlockTable", back_populates="in_use_by_block_relations", foreign_keys=[depends_on_id]
    )
    in_use_by: Mapped[ProductBlockTable] = relationship(
        "ProductBlockTable", back_populates="depends_on_block_relations", foreign_keys=[in_use_by_id]
    )


ProductBlockRelationTable.parent_id = ProductBlockRelationTable.in_use_by_id
ProductBlockRelationTable.child_id = ProductBlockRelationTable.depends_on_id

product_block_relation_index = Index(
    "product_block_relation_i_d_ix",
    ProductBlockRelationTable.in_use_by_id,
    ProductBlockRelationTable.depends_on_id,
    unique=True,
)


class ResourceTypeTable(BaseModel):
    __tablename__ = "resource_types"

    resource_type_id = mapped_column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    resource_type = mapped_column(String(510), nullable=False, unique=True)
    description = mapped_column(String(DESCRIPTION_LENGTH))

    product_blocks = relationship(
        "ProductBlockTable", secondary=product_block_resource_type_association, back_populates="resource_types"
    )


class WorkflowTable(BaseModel):
    __tablename__ = "workflows"

    workflow_id = mapped_column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    name = mapped_column(String(), nullable=False, unique=True)
    target = mapped_column(String(), nullable=False)
    description = mapped_column(String(DESCRIPTION_LENGTH), nullable=False)
    created_at = mapped_column(UtcTimestamp, nullable=False, server_default=text("current_timestamp()"))
    deleted_at = mapped_column(UtcTimestamp, deferred=True)

    products = relationship(
        "ProductTable",
        secondary=product_workflows_association,
        passive_deletes=True,
        back_populates="workflows",
    )
    processes = relationship("ProcessTable", cascade="all, delete-orphan", back_populates="workflow")

    is_task = mapped_column(Boolean, nullable=False, server_default=text("false"))

    @staticmethod
    def select() -> Select[WorkflowTable]:
        return (
            select(WorkflowTable).options(undefer(WorkflowTable.deleted_at)).filter(WorkflowTable.deleted_at.is_(None))
        )

    def delete(self) -> WorkflowTable:
        self.deleted_at = nowtz()
        return self


class SubscriptionInstanceRelationTable(BaseModel):
    __tablename__ = "subscription_instance_relations"

    in_use_by_id = mapped_column(
        UUIDType, ForeignKey("subscription_instances.subscription_instance_id", ondelete="CASCADE"), primary_key=True
    )
    depends_on_id = mapped_column(
        UUIDType, ForeignKey("subscription_instances.subscription_instance_id", ondelete="CASCADE"), primary_key=True
    )
    order_id = mapped_column(Integer(), primary_key=True)

    # Needed to make sure subscription instance is populated in the right domain model attribute, if more than one
    # attribute uses the same product block model.
    domain_model_attr = Column(String(DOMAIN_MODEL_ATTR_LENGTH))

    in_use_by: Mapped[SubscriptionInstanceTable] = relationship(
        "SubscriptionInstanceTable", back_populates="depends_on_block_relations", foreign_keys=[in_use_by_id]
    )
    depends_on: Mapped[SubscriptionInstanceTable] = relationship(
        "SubscriptionInstanceTable", back_populates="in_use_by_block_relations", foreign_keys=[depends_on_id]
    )


SubscriptionInstanceRelationTable.parent_id = SubscriptionInstanceRelationTable.in_use_by_id
SubscriptionInstanceRelationTable.child_id = SubscriptionInstanceRelationTable.depends_on_id

subscription_relation_index = Index(
    "subscription_relation_i_d_o_ix",
    SubscriptionInstanceRelationTable.in_use_by_id,
    SubscriptionInstanceRelationTable.depends_on_id,
    SubscriptionInstanceRelationTable.order_id,
    unique=True,
)


class SubscriptionInstanceTable(BaseModel):
    __tablename__ = "subscription_instances"

    __allow_unmapped__ = True

    subscription_instance_id = mapped_column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    subscription_id = mapped_column(
        UUIDType, ForeignKey("subscriptions.subscription_id", ondelete="CASCADE"), nullable=False, index=True
    )
    product_block_id = mapped_column(
        UUIDType, ForeignKey("product_blocks.product_block_id"), nullable=False, index=True
    )
    label = mapped_column(String(255))

    subscription = relationship("SubscriptionTable", back_populates="instances", foreign_keys=[subscription_id])
    product_block = relationship("ProductBlockTable", lazy="subquery")
    values = relationship(
        "SubscriptionInstanceValueTable",
        lazy="subquery",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="asc(SubscriptionInstanceValueTable.value)",
        back_populates="subscription_instance",
    )
    in_use_by_block_relations: Mapped[list[SubscriptionInstanceRelationTable]] = relationship(
        "SubscriptionInstanceRelationTable",
        lazy="subquery",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="depends_on",
        foreign_keys="[SubscriptionInstanceRelationTable.depends_on_id]",
    )
    depends_on_block_relations: Mapped[list[SubscriptionInstanceRelationTable]] = relationship(
        "SubscriptionInstanceRelationTable",
        lazy="subquery",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by=SubscriptionInstanceRelationTable.order_id,
        collection_class=ordering_list("order_id"),
        back_populates="in_use_by",
        foreign_keys="[SubscriptionInstanceRelationTable.in_use_by_id]",
    )

    in_use_by = association_proxy(
        "in_use_by_block_relations",
        "in_use_by",
        creator=lambda in_use_by: SubscriptionInstanceRelationTable(in_use_by=in_use_by),
    )

    depends_on = association_proxy(
        "depends_on_block_relations",
        "depends_on",
        creator=lambda depends_on: SubscriptionInstanceRelationTable(depends_on=depends_on),
    )

    def value_for_resource_type(self, name: str | None) -> SubscriptionInstanceValueTable | None:
        return first_true(self.values, None, lambda x: x.resource_type.resource_type == name)


SubscriptionInstanceTable.parent_relations = SubscriptionInstanceTable.in_use_by_block_relations
SubscriptionInstanceTable.children_relations = SubscriptionInstanceTable.depends_on_block_relations

subscription_instance_s_pb_ix = Index(
    "subscription_instance_s_pb_ix",
    SubscriptionInstanceTable.subscription_instance_id,
    SubscriptionInstanceTable.subscription_id,
    SubscriptionInstanceTable.product_block_id,
)


class SubscriptionInstanceValueTable(BaseModel):
    __tablename__ = "subscription_instance_values"

    subscription_instance_value_id = mapped_column(
        UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True
    )
    subscription_instance_id = mapped_column(
        UUIDType,
        ForeignKey("subscription_instances.subscription_instance_id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    resource_type_id = mapped_column(
        UUIDType, ForeignKey("resource_types.resource_type_id"), nullable=False, index=True
    )
    value = mapped_column(String(RESOURCE_VALUE_LENGTH), nullable=False)

    resource_type = relationship("ResourceTypeTable", lazy="subquery")
    subscription_instance = relationship("SubscriptionInstanceTable", back_populates="values")


siv_si_rt_ix = Index(
    "siv_si_rt_ix",
    SubscriptionInstanceValueTable.subscription_instance_value_id,
    SubscriptionInstanceValueTable.subscription_instance_id,
    SubscriptionInstanceValueTable.resource_type_id,
)


class SubscriptionCustomerDescriptionTable(BaseModel):
    __tablename__ = "subscription_customer_descriptions"
    __table_args__ = (
        UniqueConstraint("customer_id", "subscription_id", name="uniq_customer_subscription_description"),
    )

    id = mapped_column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    subscription_id = mapped_column(
        UUIDType,
        ForeignKey("subscriptions.subscription_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    customer_id = mapped_column(String, nullable=False, index=True)
    description = mapped_column(String(DESCRIPTION_LENGTH), nullable=False)
    created_at = mapped_column(UtcTimestamp, nullable=False, server_default=text("current_timestamp()"))
    version = mapped_column(Integer, nullable=False, server_default="1")

    subscription = relationship("SubscriptionTable", back_populates="customer_descriptions")


class SubscriptionTable(BaseModel):
    __tablename__ = "subscriptions"

    subscription_id = mapped_column(
        UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True, nullable=False
    )
    description = mapped_column(String(DESCRIPTION_LENGTH), nullable=False)
    status = mapped_column(String(STATUS_LENGTH), nullable=False, index=True)
    product_id = mapped_column(UUIDType, ForeignKey("products.product_id"), nullable=False, index=True)
    customer_id = mapped_column(String, index=True, nullable=False)
    insync = mapped_column(Boolean(), nullable=False)
    start_date = mapped_column(UtcTimestamp, nullable=True)
    end_date = mapped_column(UtcTimestamp)
    note = mapped_column(StringThatAutoConvertsToNullWhenEmpty(NOTE_LENGTH))
    version = mapped_column(Integer, nullable=False, server_default="1")

    product = relationship("ProductTable", foreign_keys=[product_id])
    instances = relationship(
        "SubscriptionInstanceTable",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="asc(SubscriptionInstanceTable.subscription_instance_id)",
        back_populates="subscription",
        foreign_keys="[SubscriptionInstanceTable.subscription_id]",
    )
    customer_descriptions = relationship(
        "SubscriptionCustomerDescriptionTable",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="subscription",
    )
    processes = relationship("ProcessSubscriptionTable", back_populates="subscription")

    @staticmethod
    @deprecated(
        reason=(
            "SubscriptionTable.find_by_product_tag returns a legacy SQLAlchemy Query and will be removed in 6.0.0; "
            "use SubscriptionTable.select_by_product_tag which returns a Select. "
            "See https://workfloworchestrator.org/orchestrator-core/guides/upgrading/5.5/"
        )
    )
    def find_by_product_tag(tag: str) -> SearchQuery:
        return SubscriptionTable.query.join(ProductTable).filter(ProductTable.tag == tag)

    @staticmethod
    def select_by_product_tag(tag: str) -> Select[SubscriptionTable]:
        return select(SubscriptionTable).join(ProductTable).where(ProductTable.tag == tag)

    def find_instance_by_block_name(self, name: str) -> list[SubscriptionInstanceTable]:
        return [instance for instance in self.instances if instance.product_block.name == name]

    def find_values_for_resource_type(self, name: str | None) -> list[SubscriptionInstanceValueTable]:
        return list(filter(None, (instance.value_for_resource_type(name) for instance in self.instances)))

    def product_blocks_with_values(self) -> list[dict[str, list[dict[str, str]]]]:
        return [
            {instance.product_block.name: [{v.resource_type.resource_type: v.value} for v in instance.values]}
            for instance in sorted(self.instances, key=lambda si: si.subscription_instance_id)
        ]


subscription_product_ix = Index(
    "subscription_product_ix", SubscriptionTable.subscription_id, SubscriptionTable.product_id
)
subscription_customer_ix = Index(
    "subscription_customer_ix", SubscriptionTable.subscription_id, SubscriptionTable.customer_id
)


class SubscriptionMetadataTable(BaseModel):
    __tablename__ = "subscription_metadata"
    subscription_id = mapped_column(
        UUIDType,
        ForeignKey("subscriptions.subscription_id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    metadata_ = mapped_column("metadata", pg.JSONB(), nullable=False)

    @classmethod
    def find_by_subscription_id(cls, subscription_id: str) -> SubscriptionMetadataTable | None:
        from orchestrator.core.db import db

        return db.session.get(cls, subscription_id)


class SubscriptionSearchView(BaseModel):
    __tablename__ = "subscriptions_search"
    __table_args__ = {"info": {"materialized_view": True}}

    subscription_id = mapped_column(
        UUIDType, ForeignKey("subscriptions.subscription_id"), nullable=False, index=True, primary_key=True
    )

    tsv = deferred(mapped_column(TSVectorType))

    subscription = relationship("SubscriptionTable", foreign_keys=[subscription_id])


class AgentRunTable(BaseModel):
    """Agent conversation/session tracking.

    Each run represents a single turn in a conversation thread.
    Multiple runs can belong to the same thread_id for multi-turn conversations.
    """

    __tablename__ = "agent_runs"

    run_id = mapped_column("run_id", UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    thread_id = mapped_column(String(255), nullable=False, index=True)  # Conversation thread ID
    agent_type = mapped_column(String(50), nullable=False)
    created_at = mapped_column(UtcTimestamp, server_default=text("current_timestamp()"), nullable=False)

    queries = relationship("SearchQueryTable", back_populates="run", cascade="delete", passive_deletes=True)
    snapshots = relationship("GraphSnapshotTable", back_populates="run", cascade="delete", passive_deletes=True)

    __table_args__ = (
        Index("ix_agent_runs_created_at", "created_at"),
        Index("ix_agent_runs_thread_id", "thread_id"),
    )


class SearchQueryTable(BaseModel):
    """Search query execution - used by both agent runs and regular API searches.

    When run_id is NULL: standalone API search query
    When run_id is NOT NULL: query belongs to an agent conversation run
    """

    __tablename__ = "search_queries"

    query_id = mapped_column("query_id", UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    run_id = mapped_column(
        "run_id", UUIDType, ForeignKey("agent_runs.run_id", ondelete="CASCADE"), nullable=True, index=True
    )
    query_number = mapped_column(Integer, nullable=False)

    # Search parameters as JSONB (maps to BaseQuery subclasses)
    parameters = mapped_column(pg.JSONB, nullable=False)

    # Query embedding for semantic search (pgvector)
    query_embedding = mapped_column(Vector(llm_settings.EMBEDDING_DIMENSION), nullable=True)

    executed_at = mapped_column(UtcTimestamp, server_default=text("current_timestamp()"), nullable=False)

    run = relationship("AgentRunTable", back_populates="queries")

    __table_args__ = (
        Index("ix_search_queries_run_id", "run_id"),
        Index("ix_search_queries_executed_at", "executed_at"),
        Index("ix_search_queries_query_id", "query_id"),
    )

    @classmethod
    def from_state(
        cls,
        state: "QueryState",
        run_id: "UUID | None" = None,
        query_number: int = 1,
    ) -> "SearchQueryTable":
        """Create a SearchQueryTable instance from a QueryState.

        Args:
            state: QueryState wrapping the query and embedding
            run_id: Optional agent run ID (NULL for regular API searches)
            query_number: Query number within the run (default=1)

        Returns:
            SearchQueryTable instance ready to be added to the database.
        """
        return cls(
            run_id=run_id,
            query_number=query_number,
            parameters=state.query.model_dump(),
            query_embedding=state.query_embedding,
        )


class GraphSnapshotTable(BaseModel):
    """Pydantic-graph state snapshots for resumable agent conversations."""

    __tablename__ = "graph_snapshots"

    snapshot_id = mapped_column("snapshot_id", UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True)
    run_id = mapped_column(
        "run_id", UUIDType, ForeignKey("agent_runs.run_id", ondelete="CASCADE"), nullable=False, index=True
    )
    sequence_number = mapped_column(Integer, nullable=False)
    snapshot_data = mapped_column(pg.JSONB, nullable=False)
    created_at = mapped_column(UtcTimestamp, server_default=text("current_timestamp()"), nullable=False)

    run = relationship("AgentRunTable", back_populates="snapshots")

    __table_args__ = (
        Index("ix_graph_snapshots_run_id_sequence", "run_id", "sequence_number"),
        UniqueConstraint("run_id", "sequence_number", name="uq_graph_snapshots_run_sequence"),
    )


class EngineSettingsTable(BaseModel):
    __tablename__ = "engine_settings"
    global_lock = mapped_column(Boolean(), default=False, nullable=False, primary_key=True)


class SubscriptionInstanceAsJsonFunction(GenericFunction):
    # Added in migration 42b3d076a85b
    name = "subscription_instance_as_json"

    type = pg.JSONB()
    inherit_cache = True

    def __init__(self, sub_inst_id: UUID):
        super().__init__(sub_inst_id)


class AiSearchIndex(BaseModel):
    __tablename__ = "ai_search_index"

    entity_type = mapped_column(
        TEXT,
        nullable=False,
        index=True,
    )
    entity_id = mapped_column(
        UUIDType,
        nullable=False,
    )
    entity_title = mapped_column(TEXT, nullable=True)

    # Ltree path for hierarchical data
    path = mapped_column(LtreeType, nullable=False, index=True)
    value = mapped_column(TEXT, nullable=False)

    value_type = mapped_column(
        Enum(FieldType, name="field_type", values_callable=lambda obj: [e.value for e in obj]), nullable=False
    )

    # SHA-256
    content_hash = mapped_column(String(64), nullable=False, index=True)

    # No foreign key to ai_search_embeddings: rows keep their hash when embedding failed, and the retry finds
    # them by the missing embeddings row.
    embedding_hash = mapped_column(String(64), nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("entity_id", "path", name="pk_ai_search_index"),
        Index("ix_ai_search_index_entity_type_embedding_hash", "entity_type", "embedding_hash"),
    )


class AiSearchEmbedding(BaseModel):
    """One vector per distinct (entity type, model, lowercased text), shared by all index rows with that text."""

    __tablename__ = "ai_search_embeddings"

    entity_type = mapped_column(TEXT, nullable=False)
    embedding_hash = mapped_column(String(64), nullable=False)
    embedding = mapped_column(Vector(llm_settings.EMBEDDING_DIMENSION), nullable=False)

    __table_args__ = (PrimaryKeyConstraint("entity_type", "embedding_hash", name="pk_ai_search_embeddings"),)


class AiSearchPaths(BaseModel):
    __tablename__ = "ai_search_paths"

    entity_type = mapped_column(TEXT, nullable=False)
    path = mapped_column(LtreeType, nullable=False)
    value_type = mapped_column(
        Enum(FieldType, name="field_type", values_callable=lambda obj: [e.value for e in obj]), nullable=False
    )
    refcount = mapped_column(Integer, nullable=False)

    __table_args__ = (PrimaryKeyConstraint("entity_type", "path", "value_type", name="pk_ai_search_paths"),)


class APSchedulerJobStoreModel(BaseModel):
    __tablename__ = "apscheduler_jobs"

    id = mapped_column(String(191), primary_key=True)
    next_run_time = mapped_column(Float, nullable=True)
    job_state = mapped_column(LargeBinary, nullable=False)


class WorkflowApschedulerJob(BaseModel):
    __tablename__ = "workflows_apscheduler_jobs"

    workflow_id = mapped_column(
        UUIDType, ForeignKey("workflows.workflow_id", ondelete="CASCADE"), primary_key=True, nullable=False, index=True
    )

    # Notice the VARCHAR(512) for schedule_id to accommodate longer IDs so
    # that if APScheduler changes its ID format in the future, we are covered.
    schedule_id = mapped_column(
        String(512), ForeignKey("apscheduler_jobs.id", ondelete="CASCADE"), primary_key=True, nullable=False, index=True
    )

    workflow = relationship("WorkflowTable")

    __table_args__ = (UniqueConstraint("workflow_id", "schedule_id", name="uq_workflow_schedule"),)
