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
from typing import Annotated
from uuid import UUID

import strawberry
from pydantic import BaseModel
from sqlalchemy import select
from strawberry import UNSET
from strawberry.federation.schema_directives import Key
from strawberry.federation.types import FieldSet

from oauth2_lib.strawberry import IsAuthenticatedForQuery, IsAuthorizedForQuery, authenticated_field
from orchestrator.core.db import FixedInputTable, ProcessSubscriptionTable, ProductTable, SubscriptionTable, db
from orchestrator.core.domain import SUBSCRIPTION_MODEL_REGISTRY
from orchestrator.core.graphql.loaders.subscriptions import SubsLoaderType
from orchestrator.core.graphql.pagination import EMPTY_PAGE, Connection
from orchestrator.core.graphql.resolvers.process import resolve_processes
from orchestrator.core.graphql.schemas.customer import CustomerType
from orchestrator.core.graphql.schemas.customer_description import CustomerDescription
from orchestrator.core.graphql.schemas.helpers import get_original_model
from orchestrator.core.graphql.schemas.process import ProcessType
from orchestrator.core.graphql.schemas.product import ProductModelGraphql
from orchestrator.core.graphql.search_inputs import DeprecatedFilterBy, DeprecatedSortBy, ResourceSearchInput
from orchestrator.core.graphql.types import GraphqlFilter, OrchestratorInfo
from orchestrator.core.graphql.utils.get_subscription_product_blocks import (
    ProductBlockInstance,
    get_subscription_product_blocks,
)
from orchestrator.core.services.fixed_inputs import get_fixed_inputs
from orchestrator.core.services.subscription_relations import get_recursive_relations
from orchestrator.core.services.subscriptions import (
    get_subscription_metadata,
)
from orchestrator.core.settings import app_settings
from orchestrator.core.types import SubscriptionLifecycle

federation_key_directives = [Key(fields=FieldSet("subscriptionId"), resolvable=UNSET)]

MetadataDict: dict[str, type[BaseModel] | None] = {"metadata": None}
static_metadata_schema = {"title": "SubscriptionMetadata", "type": "object", "properties": {}, "definitions": {}}


@strawberry.input(description="Filter recursion")
class SubscriptionRelationFilter:
    statuses: list[str] | None = strawberry.field(default=None, description="Search by statusses")
    recurse_depth_limit: int = strawberry.field(default=10, description="the limited depth to recurse through")
    recurse_product_types: list[str] | None = strawberry.field(
        default=None, description="List of product types to recurse into"
    )


async def _load_recursive_relations(
    subscription_id: UUID, relation_filter: SubscriptionRelationFilter | None, data_loader: SubsLoaderType
) -> list[SubscriptionTable]:
    sub_relation_filter = relation_filter or SubscriptionRelationFilter()

    async def get_subscriptions_from_loader(
        subscription_ids: list[UUID], filter_statuses: tuple[str, ...]
    ) -> list[list[SubscriptionTable]]:
        load_mapping = [(sub_id, filter_statuses) for sub_id in subscription_ids]
        return await data_loader.load_many(load_mapping)

    return await get_recursive_relations(
        [subscription_id],
        tuple(sub_relation_filter.statuses or ()),
        sub_relation_filter.recurse_product_types or [],
        sub_relation_filter.recurse_depth_limit,
        get_subscriptions_from_loader,
    )


@strawberry.federation.interface(description="Virtual base interface for subscriptions", keys=["subscriptionId"])
class SubscriptionInterface:
    subscription_id: UUID
    customer_id: str
    description: str
    start_date: datetime | None
    end_date: datetime | None
    status: SubscriptionLifecycle
    insync: bool
    note: str | None
    version: int

    @authenticated_field(
        description=(
            "Product information. Scalar fields only - query the `products` root field with this "
            "`productId` for product blocks, fixed inputs and workflows."
        )
    )  # type: ignore
    async def product(self) -> ProductModelGraphql:
        model = get_original_model(self, SubscriptionTable)

        return ProductModelGraphql.from_pydantic(model.product)

    @strawberry.field(
        name="_schema",
        description="Return all products block instances of a subscription as JSON Schema",
        permission_classes=[IsAuthenticatedForQuery, IsAuthorizedForQuery],
    )  # type: ignore
    async def schema(self) -> dict:
        product_type_stmt = (
            select(ProductTable.name)
            .join(SubscriptionTable)
            .where(SubscriptionTable.subscription_id == self.subscription_id)
        )
        product_name = db.session.execute(product_type_stmt).scalar_one_or_none()
        if not product_name:
            return {}
        subscription_model = SUBSCRIPTION_MODEL_REGISTRY[product_name]
        subscription_base_model = subscription_model.__base_type__
        return subscription_base_model.model_json_schema() if subscription_base_model else {}

    @authenticated_field(description="Return all products block instances of a subscription")  # type: ignore
    async def product_block_instances(
        self, info: OrchestratorInfo, tags: list[str] | None = None, resource_types: list[str] | None = None
    ) -> list[ProductBlockInstance]:
        return await get_subscription_product_blocks(info, self.subscription_id, tags, resource_types)

    @authenticated_field(description="Return fixed inputs")  # type: ignore
    async def fixed_inputs(self) -> list[dict]:
        model = get_original_model(self, SubscriptionTable)

        fixed_inputs = get_fixed_inputs(filters=[FixedInputTable.product_id == model.product.product_id])
        return [{"field": fi.name, "value": fi.value} for fi in fixed_inputs]

    @authenticated_field(description="Returns list of processes of the subscription")  # type: ignore
    async def processes(
        self,
        info: OrchestratorInfo,
        filter_by: DeprecatedFilterBy = None,
        sort_by: DeprecatedSortBy = None,
        first: int = 10,
        after: int = 0,
        search: ResourceSearchInput | None = None,
    ) -> Connection[ProcessType]:
        # Todo: remove deprecation later with #2074
        old_filters = filter_by or []
        if not search:
            old_filters = (filter_by or []) + [GraphqlFilter(field="subscriptionId", value=str(self.subscription_id))]

        stmt = select(ProcessSubscriptionTable.process_id).where(
            ProcessSubscriptionTable.subscription_id == self.subscription_id
        )
        process_search = search.within(list(db.session.scalars(stmt))) if search else None
        return await resolve_processes(info, old_filters, sort_by, first, after, search=process_search)

    @authenticated_field(description="Returns list of subscriptions that use this subscription")  # type: ignore
    async def in_use_by_subscriptions(
        self,
        info: OrchestratorInfo,
        filter_by: DeprecatedFilterBy = None,
        sort_by: DeprecatedSortBy = None,
        first: int = 10,
        after: int = 0,
        in_use_by_filter: SubscriptionRelationFilter | None = None,
        search: ResourceSearchInput | None = None,
    ) -> Connection[Annotated["SubscriptionInterface", strawberry.lazy(".subscription")]]:
        from orchestrator.core.graphql.resolvers.subscription import resolve_subscriptions

        subscriptions = await _load_recursive_relations(
            self.subscription_id, in_use_by_filter, info.context.core_in_use_by_subs_loader
        )
        subscription_ids = [subscription.subscription_id for subscription in subscriptions]
        if not subscription_ids:
            return EMPTY_PAGE

        # Todo: remove deprecation later with #2074
        old_filters = filter_by or []
        if not search:
            old_filters = (filter_by or []) + [
                GraphqlFilter(field="subscriptionId", value="|".join(map(str, subscription_ids)))
            ]

        subscription_search = search.within(subscription_ids) if search else None
        return await resolve_subscriptions(info, old_filters, sort_by, first, after, search=subscription_search)

    @authenticated_field(description="Returns list of subscriptions that this subscription depends on")  # type: ignore
    async def depends_on_subscriptions(
        self,
        info: OrchestratorInfo,
        filter_by: DeprecatedFilterBy = None,
        sort_by: DeprecatedSortBy = None,
        first: int = 10,
        after: int = 0,
        depends_on_filter: SubscriptionRelationFilter | None = None,
        search: ResourceSearchInput | None = None,
    ) -> Connection[Annotated["SubscriptionInterface", strawberry.lazy(".subscription")]]:
        from orchestrator.core.graphql.resolvers.subscription import resolve_subscriptions

        subscriptions = await _load_recursive_relations(
            self.subscription_id, depends_on_filter, info.context.core_depends_on_subs_loader
        )
        subscription_ids = [subscription.subscription_id for subscription in subscriptions]
        if not subscription_ids:
            return EMPTY_PAGE

        # Todo: remove deprecation later with #2074
        old_filters = filter_by or []
        if not search:
            old_filters = (filter_by or []) + [
                GraphqlFilter(field="subscriptionId", value="|".join(map(str, subscription_ids)))
            ]

        subscription_search = search.within(subscription_ids) if search else None
        return await resolve_subscriptions(info, old_filters, sort_by, first, after, search=subscription_search)

    @authenticated_field(description="Returns the date and time of the last validation workflow run for a subscription")  # type: ignore
    async def last_validated_at(self, info: OrchestratorInfo) -> datetime | None:
        return await info.context.core_last_validation_datetime_loader.load(self.subscription_id)

    @strawberry.field(description="Returns customer of a subscription")  # type: ignore
    def customer(self) -> CustomerType:
        return CustomerType(
            customer_id=app_settings.DEFAULT_CUSTOMER_IDENTIFIER,
            fullname=app_settings.DEFAULT_CUSTOMER_FULLNAME,
            shortcode=app_settings.DEFAULT_CUSTOMER_SHORTCODE,
        )

    @authenticated_field(description="Returns customer descriptions of a subscription")  # type: ignore
    def customer_descriptions(self) -> list[CustomerDescription]:
        db_model = self._original_model  # type: ignore
        if not isinstance(self._original_model, SubscriptionTable):  # type: ignore
            db_model = self._original_model._db_model  # type: ignore
        return [
            CustomerDescription.from_pydantic(customer_description)
            for customer_description in db_model.customer_descriptions
        ]

    @strawberry.field(name="_metadataSchema", description="Returns metadata schema of a subscription")  # type: ignore
    def metadata_schema(self) -> dict:
        metadata_class = MetadataDict["metadata"]
        return metadata_class.model_json_schema() if metadata_class else static_metadata_schema

    @authenticated_field(description="Returns metadata of a subscription")  # type: ignore
    def metadata(self) -> dict:
        return get_subscription_metadata(str(self.subscription_id)) or {}
