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

from http import HTTPStatus
from ipaddress import IPv4Address
from unittest import mock
from uuid import uuid4

import pytest

from nwastdlib.url import URL
from orchestrator.core.api.helpers import product_block_paths
from orchestrator.core.db import (
    FixedInputTable,
    ProcessSubscriptionTable,
    ProcessTable,
    ProductBlockTable,
    ProductTable,
    ResourceTypeTable,
    SubscriptionInstanceTable,
    SubscriptionInstanceValueTable,
    SubscriptionTable,
    db,
)
from orchestrator.core.db.models import NOTE_LENGTH, SubscriptionInstanceRelationTable, WorkflowTable
from orchestrator.core.domain.base import SubscriptionModel
from orchestrator.core.search.core.types import EntityType
from orchestrator.core.services.settings import get_engine_settings_table
from orchestrator.core.services.subscriptions import (
    RELATION_RESOURCE_TYPES,
    _generate_etag,
    build_extended_domain_model,
    get_subscription,
    unsync,
)
from orchestrator.core.targets import Target
from orchestrator.core.testing import WorkflowInstanceForTests
from orchestrator.core.utils.auth import AuthContext
from orchestrator.core.utils.errors import DBInternalError
from orchestrator.core.workflow import ProcessStatus, done, init, workflow
from test.helpers import extend_list_context
from test.integration_tests.config import (
    IMS_CIRCUIT_ID,
    INTERNETPINNEN_PREFIX_SUBSCRIPTION_ID,
    IPAM_PREFIX_ID,
    PARENT_IP_PREFIX_SUBSCRIPTION_ID,
    PEER_GROUP_SUBSCRIPTION_ID,
    PORT_SUBSCRIPTION_ID,
)
from test.integration_tests.conftest import do_refresh_subscriptions_search_view

SERVICE_SUBSCRIPTION_ID = str(uuid4())
PORT_A_SUBSCRIPTION_ID = str(uuid4())
PORT_A_SUBSCRIPTION_BLOCK_ID = str(uuid4())
PROVISIONING_PORT_A_SUBSCRIPTION_ID = str(uuid4())
SSP_SUBSCRIPTION_ID = str(uuid4())
SSP_SUBSCRIPTION_BLOCK_ID = str(uuid4())
IP_PREFIX_SUBSCRIPTION_ID = str(uuid4())
INVALID_SUBSCRIPTION_ID = str(uuid4())
INVALID_PORT_SUBSCRIPTION_ID = str(uuid4())

PORT_A_PRODUCT_ID = str(uuid4())
PORT_B_PRODUCT_ID = str(uuid4())
CUSTOMER_ID = str(uuid4())


@pytest.fixture
def seed():
    # These resource types are special
    resources = [
        ResourceTypeTable(resource_type=IMS_CIRCUIT_ID, description="Desc"),
        ResourceTypeTable(resource_type=PORT_SUBSCRIPTION_ID, description="Desc"),
    ]
    product_blocks = [
        ProductBlockTable(name="ProductBlockA", description="description a", status="active", resource_types=resources)
    ]
    fixed_inputs = [FixedInputTable(name="product_type", value="MSP100G")]
    # Wf needs to exist in code and needs to be a legacy wf with mapping

    lp_product = ProductTable(
        name="LightpathProduct",
        description="Service product that lives on ports",
        product_type="LightPath",
        tag="LightPath",  # This is special since in_use_by/depends_on subscription code handles specific tags
        status="active",
        product_blocks=product_blocks,
        fixed_inputs=fixed_inputs,
    )
    port_a_product = ProductTable(
        product_id=PORT_A_PRODUCT_ID,
        name="PortAProduct",
        description="Port A description",
        product_type="Port",
        tag="SP",  # This is special since in_use_by/depends_on subscription code handles specific tags
        status="active",
        product_blocks=product_blocks,
        fixed_inputs=fixed_inputs,
    )
    port_b_product = ProductTable(
        product_id=PORT_B_PRODUCT_ID,
        name="PortBProduct",
        description="Port B description",
        product_type="Port",
        tag="PORTB",
        status="active",
        product_blocks=product_blocks,
        fixed_inputs=fixed_inputs,
    )

    # Special resource type handled by get subscription by ipam prefix endpoint
    ip_prefix_resources = [ResourceTypeTable(resource_type=IPAM_PREFIX_ID, description="Prefix id")]
    ip_prefix_product_blocks = [
        ProductBlockTable(
            name="ProductBlockB", description="description b", status="active", resource_types=ip_prefix_resources
        )
    ]
    ip_prefix_product = ProductTable(
        name="IPPrefixProduct",
        description="ProductTable that is used by service product",
        product_type="IP_PREFIX",
        tag="IP_PREFIX",
        status="active",
        product_blocks=ip_prefix_product_blocks,
    )
    ip_prefix_subscription = SubscriptionTable(
        subscription_id=IP_PREFIX_SUBSCRIPTION_ID,
        description="desc",
        status="active",
        insync=True,
        product=ip_prefix_product,
        customer_id=CUSTOMER_ID,
        instances=[
            SubscriptionInstanceTable(
                product_block=ip_prefix_product_blocks[0],
                values=[SubscriptionInstanceValueTable(resource_type=ip_prefix_resources[0], value="26")],
            )
        ],
    )

    port_a_subscription = SubscriptionTable(
        subscription_id=PORT_A_SUBSCRIPTION_ID,
        description="desc",
        status="initial",
        insync=True,
        product=port_a_product,
        customer_id=CUSTOMER_ID,
        instances=[
            SubscriptionInstanceTable(
                product_block=product_blocks[0],
                values=[SubscriptionInstanceValueTable(resource_type=resources[0], value="54321")],
            )
        ],
    )

    provisioning_port_a_subscription = SubscriptionTable(
        subscription_id=PROVISIONING_PORT_A_SUBSCRIPTION_ID,
        description="desc",
        status="provisioning",
        insync=False,
        product=port_a_product,
        customer_id=CUSTOMER_ID,
        instances=[
            SubscriptionInstanceTable(
                product_block=product_blocks[0],
                values=[SubscriptionInstanceValueTable(resource_type=resources[0], value="12345")],
            )
        ],
    )

    ssp_subscription = SubscriptionTable(
        subscription_id=SSP_SUBSCRIPTION_ID,
        description="desc",
        status="active",
        insync=True,
        product=port_b_product,
        customer_id=CUSTOMER_ID,
        instances=[
            SubscriptionInstanceTable(
                product_block=product_blocks[0],
                values=[SubscriptionInstanceValueTable(resource_type=resources[0], value="54321")],
            )
        ],
    )

    lp_subscription_instance_values_ssp = [
        SubscriptionInstanceValueTable(resource_type=resources[0], value="54321"),
        SubscriptionInstanceValueTable(resource_type=resources[1], value=str(PORT_A_SUBSCRIPTION_ID)),
    ]
    lp_subscription_instance_ssp = SubscriptionInstanceTable(
        product_block=product_blocks[0], values=lp_subscription_instance_values_ssp
    )
    lp_subscription_instance_values_msp = [
        SubscriptionInstanceValueTable(resource_type=resources[0], value="54321"),
        SubscriptionInstanceValueTable(resource_type=resources[1], value=str(SSP_SUBSCRIPTION_ID)),
    ]
    lp_subscription_instance_msp = SubscriptionInstanceTable(
        product_block=product_blocks[0], values=lp_subscription_instance_values_msp
    )
    lp_subscription = SubscriptionTable(
        subscription_id=SERVICE_SUBSCRIPTION_ID,
        description="desc",
        status="active",
        insync=True,
        product=lp_product,
        customer_id=CUSTOMER_ID,
        instances=[lp_subscription_instance_ssp, lp_subscription_instance_msp],
    )

    invalid_subscription = SubscriptionTable(
        subscription_id=INVALID_SUBSCRIPTION_ID,
        description="desc",
        status="active",
        insync=True,
        product=port_a_product,
        customer_id=CUSTOMER_ID,
        instances=[],
    )

    invalid_tagged_product = ProductTable(
        product_id=str(uuid4()),
        name="INVALID_PRODUCT",
        description="invalid descr",
        product_type="Port",
        tag="NEWMSP",
        status="active",
        product_blocks=product_blocks,
        fixed_inputs=fixed_inputs,
    )

    invalid_tagged_subscription = SubscriptionTable(
        subscription_id=INVALID_PORT_SUBSCRIPTION_ID,
        description="desc",
        status="active",
        insync=False,
        product=invalid_tagged_product,
        customer_id=CUSTOMER_ID,
        instances=[
            SubscriptionInstanceTable(
                product_block=product_blocks[0],
                values=[SubscriptionInstanceValueTable(resource_type=resources[0], value="54321")],
            )
        ],
    )
    db.session.add(port_a_product)
    db.session.add(ip_prefix_product)
    db.session.add(ip_prefix_subscription)
    db.session.add(invalid_tagged_product)
    db.session.add(port_b_product)
    db.session.add(lp_product)
    db.session.add(port_a_subscription)
    db.session.add(provisioning_port_a_subscription)
    db.session.add(ssp_subscription)
    db.session.add(lp_subscription)
    db.session.add(invalid_subscription)
    db.session.add(invalid_tagged_subscription)
    db.session.commit()

    relation_resource_type_ids = [
        PORT_SUBSCRIPTION_ID,
        IP_PREFIX_SUBSCRIPTION_ID,
        INTERNETPINNEN_PREFIX_SUBSCRIPTION_ID,
        PARENT_IP_PREFIX_SUBSCRIPTION_ID,
        PEER_GROUP_SUBSCRIPTION_ID,
    ]

    with extend_list_context(RELATION_RESOURCE_TYPES, relation_resource_type_ids):
        yield ip_prefix_product


# seeder to test direct relations using SubscriptionInstanceRelationTable instead of resource type.
@pytest.fixture
def seed_with_direct_relations():
    # These resource types are special
    resources = [
        ResourceTypeTable(resource_type=IMS_CIRCUIT_ID, description="Desc"),
    ]
    product_blocks = [
        ProductBlockTable(name="ProductBlockA", description="description a", status="active", resource_types=resources)
    ]
    fixed_inputs = [FixedInputTable(name="product_type", value="MSP100G")]
    # Wf needs to exist in code and needs to be a legacy wf with mapping

    lp_product = ProductTable(
        name="LightpathProduct",
        description="Service product that lives on ports",
        product_type="LightPath",
        tag="LightPath",  # This is special since in_use_by/depends_on subscription code handles specific tags
        status="active",
        product_blocks=product_blocks,
        fixed_inputs=fixed_inputs,
    )
    port_a_product = ProductTable(
        product_id=PORT_A_PRODUCT_ID,
        name="PortAProduct",
        description="Port A description",
        product_type="Port",
        tag="SP",  # This is special since in_use_by/depends_on subscription code handles specific tags
        status="active",
        product_blocks=product_blocks,
        fixed_inputs=fixed_inputs,
    )
    port_b_product = ProductTable(
        name="PortBProduct",
        description="Port B description",
        product_type="Port",
        tag="PORTB",
        status="active",
        product_blocks=product_blocks,
        fixed_inputs=fixed_inputs,
    )

    # Special resource type handled by get subscription by ipam prefix endpoint
    ip_prefix_resources = [ResourceTypeTable(resource_type=IPAM_PREFIX_ID, description="Prefix id")]
    ip_prefix_product_blocks = [
        ProductBlockTable(
            name="ProductBlockB", description="description b", status="active", resource_types=ip_prefix_resources
        )
    ]
    ip_prefix_product = ProductTable(
        name="IPPrefixProduct",
        description="ProductTable that is used by service product",
        product_type="IP_PREFIX",
        tag="IP_PREFIX",
        status="active",
        product_blocks=ip_prefix_product_blocks,
    )
    ip_prefix_subscription = SubscriptionTable(
        subscription_id=IP_PREFIX_SUBSCRIPTION_ID,
        description="desc",
        status="active",
        insync=True,
        product=ip_prefix_product,
        customer_id=CUSTOMER_ID,
        instances=[
            SubscriptionInstanceTable(
                product_block=ip_prefix_product_blocks[0],
                values=[SubscriptionInstanceValueTable(resource_type=ip_prefix_resources[0], value="26")],
            )
        ],
    )

    port_a_subscription = SubscriptionTable(
        subscription_id=PORT_A_SUBSCRIPTION_ID,
        description="desc",
        status="initial",
        insync=True,
        product=port_a_product,
        customer_id=CUSTOMER_ID,
        instances=[
            SubscriptionInstanceTable(
                subscription_instance_id=PORT_A_SUBSCRIPTION_BLOCK_ID,
                product_block=product_blocks[0],
                values=[SubscriptionInstanceValueTable(resource_type=resources[0], value="54321")],
            )
        ],
    )

    provisioning_port_a_subscription = SubscriptionTable(
        subscription_id=PROVISIONING_PORT_A_SUBSCRIPTION_ID,
        description="desc",
        status="provisioning",
        insync=False,
        product=port_a_product,
        customer_id=CUSTOMER_ID,
        instances=[
            SubscriptionInstanceTable(
                product_block=product_blocks[0],
                values=[SubscriptionInstanceValueTable(resource_type=resources[0], value="12345")],
            )
        ],
    )

    ssp_subscription = SubscriptionTable(
        subscription_id=SSP_SUBSCRIPTION_ID,
        description="desc",
        status="active",
        insync=True,
        product=port_b_product,
        customer_id=CUSTOMER_ID,
        instances=[
            SubscriptionInstanceTable(
                subscription_instance_id=SSP_SUBSCRIPTION_BLOCK_ID,
                product_block=product_blocks[0],
                values=[SubscriptionInstanceValueTable(resource_type=resources[0], value="54321")],
            )
        ],
    )

    lp_subscription_instance_ssp_id = str(uuid4())
    lp_subscription_instance_values_ssp = [
        SubscriptionInstanceValueTable(resource_type=resources[0], value="54321"),
    ]
    lp_subscription_instance_ssp = SubscriptionInstanceTable(
        subscription_instance_id=lp_subscription_instance_ssp_id,
        product_block=product_blocks[0],
        values=lp_subscription_instance_values_ssp,
    )
    lp_subscription_instance_ssp_depends_on = SubscriptionInstanceRelationTable(
        in_use_by_id=lp_subscription_instance_ssp_id,
        depends_on_id=PORT_A_SUBSCRIPTION_BLOCK_ID,
        order_id=0,
        domain_model_attr="service_port",
    )

    lp_subscription_instance_msp_id = str(uuid4())
    lp_subscription_instance_values_msp = [
        SubscriptionInstanceValueTable(resource_type=resources[0], value="54321"),
    ]
    lp_subscription_instance_msp = SubscriptionInstanceTable(
        subscription_instance_id=lp_subscription_instance_msp_id,
        product_block=product_blocks[0],
        values=lp_subscription_instance_values_msp,
    )
    lp_subscription_instance_msp_depends_on = SubscriptionInstanceRelationTable(
        in_use_by_id=lp_subscription_instance_msp_id,
        depends_on_id=SSP_SUBSCRIPTION_BLOCK_ID,
        order_id=0,
        domain_model_attr="service_port",
    )
    lp_subscription = SubscriptionTable(
        subscription_id=SERVICE_SUBSCRIPTION_ID,
        description="desc",
        status="active",
        insync=True,
        product=lp_product,
        customer_id=CUSTOMER_ID,
        instances=[lp_subscription_instance_ssp, lp_subscription_instance_msp],
    )

    invalid_subscription = SubscriptionTable(
        subscription_id=INVALID_SUBSCRIPTION_ID,
        description="desc",
        status="active",
        insync=True,
        product=port_a_product,
        customer_id=CUSTOMER_ID,
        instances=[],
    )

    invalid_tagged_product = ProductTable(
        product_id=str(uuid4()),
        name="INVALID_PRODUCT",
        description="invalid descr",
        product_type="Port",
        tag="NEWMSP",
        status="active",
        product_blocks=product_blocks,
        fixed_inputs=fixed_inputs,
    )

    invalid_tagged_subscription = SubscriptionTable(
        subscription_id=INVALID_PORT_SUBSCRIPTION_ID,
        description="desc",
        status="active",
        insync=False,
        product=invalid_tagged_product,
        customer_id=CUSTOMER_ID,
        instances=[
            SubscriptionInstanceTable(
                product_block=product_blocks[0],
                values=[SubscriptionInstanceValueTable(resource_type=resources[0], value="54321")],
            )
        ],
    )

    db.session.add(port_a_product)
    db.session.add(ip_prefix_product)
    db.session.add(ip_prefix_subscription)
    db.session.add(invalid_tagged_product)
    db.session.add(port_b_product)
    db.session.add(lp_product)
    db.session.add(port_a_subscription)
    db.session.add(provisioning_port_a_subscription)
    db.session.add(ssp_subscription)
    db.session.add(lp_subscription)
    db.session.add(invalid_subscription)
    db.session.add(invalid_tagged_subscription)
    db.session.commit()
    db.session.add(lp_subscription_instance_ssp_depends_on)
    db.session.add(lp_subscription_instance_msp_depends_on)
    db.session.commit()

    relation_resource_type_ids = [
        PORT_SUBSCRIPTION_ID,
        IP_PREFIX_SUBSCRIPTION_ID,
        INTERNETPINNEN_PREFIX_SUBSCRIPTION_ID,
        PARENT_IP_PREFIX_SUBSCRIPTION_ID,
        PEER_GROUP_SUBSCRIPTION_ID,
    ]

    with extend_list_context(RELATION_RESOURCE_TYPES, relation_resource_type_ids):
        yield ip_prefix_product


def test_insync_404(seed, test_client):
    response = test_client.get(f"/api/subscriptions/workflows/{str(uuid4())}")
    assert response.status_code == HTTPStatus.NOT_FOUND


def test_insync_invalid_tagged(seed, test_client):
    response = test_client.get(f"/api/subscriptions/workflows/{INVALID_PORT_SUBSCRIPTION_ID}")
    assert response.status_code == HTTPStatus.OK
    assert response.json() == {
        "reason": "subscription.not_in_sync",
        "CREATE": [],
        "MODIFY": [],
        "TERMINATE": [],
        "SYSTEM": [],
        "VALIDATE": [],
        "RECONCILE": [],
        # Deprecated lowercase aliases of the uppercase keys above; removed in 6.0.0.
        "create": [],
        "modify": [],
        "terminate": [],
        "system": [],
        "validate": [],
        "reconcile": [],
    }


@pytest.mark.parametrize("target", list(Target), ids=lambda target: target.value)
def test_subscription_workflows_lowercase_aliases_uppercase(seed, test_client, target):
    """Every deprecated lowercase target key holds the same list as its uppercase counterpart."""

    @workflow(target=target)
    def parity_workflow():
        return init >> done

    with WorkflowInstanceForTests(parity_workflow, "parity_workflow") as wf:
        product = db.session.get(ProductTable, PORT_A_PRODUCT_ID)
        product.workflows.append(wf)
        db.session.commit()

        response = test_client.get(f"/api/subscriptions/workflows/{PORT_A_SUBSCRIPTION_ID}")
        assert response.status_code == HTTPStatus.OK

        body = response.json()
        assert [w["name"] for w in body[target.value]] == ["parity_workflow"]
        assert body[target.value.lower()] == body[target.value]


def test_in_use_by_subscriptions_not_insync(seed, test_client):
    # ensure that the used subscription of the MSP is out of sync
    service = get_subscription(SERVICE_SUBSCRIPTION_ID)
    service.insync = False
    db.session.commit()

    # test the api endpoint
    response = test_client.get(f"/api/subscriptions/workflows/{PORT_A_SUBSCRIPTION_ID}")
    assert response.status_code == HTTPStatus.OK
    insync_info = response.json()
    assert "reason" in insync_info
    assert len(insync_info["locked_relations"]) == 1
    assert insync_info["locked_relations"][0] == SERVICE_SUBSCRIPTION_ID
    assert insync_info["locked_relations_detail"][0] == {
        "subscription_id": SERVICE_SUBSCRIPTION_ID,
        "subscription_description": "desc",
    }


def test_in_use_by_subscriptions_insync(seed, test_client):
    response = test_client.get(f"/api/subscriptions/workflows/{PORT_A_SUBSCRIPTION_ID}")
    assert response.status_code == HTTPStatus.OK

    insync_info = response.json()
    assert "reason" not in insync_info
    assert "locked_relations" not in insync_info


def test_depends_on_subscriptions_not_insync(seed, test_client):
    # ensure that the depends on subscription of the LP is out of sync
    msp = db.session.get(SubscriptionTable, PORT_A_SUBSCRIPTION_ID, with_for_update=True)
    msp.insync = False
    db.session.commit()

    # test the api endpoint
    response = test_client.get(f"/api/subscriptions/workflows/{SERVICE_SUBSCRIPTION_ID}")
    assert response.status_code == HTTPStatus.OK
    insync_info = response.json()
    assert "reason" in insync_info
    assert len(insync_info["locked_relations"]) == 1
    assert insync_info["locked_relations"][0] == PORT_A_SUBSCRIPTION_ID
    assert insync_info["locked_relations_detail"][0] == {
        "subscription_id": PORT_A_SUBSCRIPTION_ID,
        "subscription_description": "desc",
    }


def test_depends_on_subscriptions_insync(seed, test_client):
    response = test_client.get(f"/api/subscriptions/workflows/{SERVICE_SUBSCRIPTION_ID}")
    assert response.status_code == HTTPStatus.OK

    insync_info = response.json()
    assert "reason" not in insync_info
    assert "locked_relations" not in insync_info


def test_in_use_by_subscriptions_not_insync_direct_relations(seed_with_direct_relations, test_client):
    # ensure that the used subscription of the MSP is out of sync
    service = get_subscription(SERVICE_SUBSCRIPTION_ID)
    service.insync = False
    db.session.commit()

    # test the api endpoint
    response = test_client.get(f"/api/subscriptions/workflows/{PORT_A_SUBSCRIPTION_ID}")
    assert response.status_code == HTTPStatus.OK
    insync_info = response.json()
    assert "reason" in insync_info
    assert len(insync_info["locked_relations"]) == 1
    assert insync_info["locked_relations"][0] == SERVICE_SUBSCRIPTION_ID
    assert insync_info["locked_relations_detail"][0] == {
        "subscription_id": SERVICE_SUBSCRIPTION_ID,
        "subscription_description": "desc",
    }


def test_depends_on_subscriptions_not_insync_direct_relations(seed_with_direct_relations, test_client):
    # ensure that the depends on subscription of the LP is out of sync
    msp = get_subscription(PORT_A_SUBSCRIPTION_ID, for_update=True)
    msp.insync = False
    db.session.commit()

    # test the api endpoint
    response = test_client.get(f"/api/subscriptions/workflows/{SERVICE_SUBSCRIPTION_ID}")
    assert response.status_code == HTTPStatus.OK
    insync_info = response.json()
    assert "reason" in insync_info
    assert len(insync_info["locked_relations"]) == 1
    assert insync_info["locked_relations"][0] == PORT_A_SUBSCRIPTION_ID
    assert insync_info["locked_relations_detail"][0] == {
        "subscription_id": PORT_A_SUBSCRIPTION_ID,
        "subscription_description": "desc",
    }


def test_depends_on_subscriptions_insync_direct_relations(seed_with_direct_relations, test_client):
    response = test_client.get(f"/api/subscriptions/workflows/{SERVICE_SUBSCRIPTION_ID}")
    assert response.status_code == HTTPStatus.OK

    insync_info = response.json()
    assert "reason" not in insync_info
    assert "locked_relations" not in insync_info


def test_delete_subscription_404(responses, seed, test_client):
    sub_id = uuid4()

    response = test_client.delete(f"/api/subscriptions/{sub_id}")
    assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.fixture
def reindex():
    """Stand in for the indexer: its own database scope would tear down the per-test transaction."""
    with mock.patch("orchestrator.core.search.indexing.hooks.run_indexing_for_entity") as run:
        yield run


def test_set_in_sync(seed, test_client, reindex):
    subscription_id = IP_PREFIX_SUBSCRIPTION_ID
    unsync(subscription_id)
    db.session.commit()

    response = test_client.put(f"/api/subscriptions/{subscription_id}/set_in_sync")
    assert response.status_code == HTTPStatus.OK

    subscription = get_subscription(subscription_id)
    assert subscription.insync


@pytest.mark.parametrize(
    "insync, failed_process, expected_status, expected_reindexed",
    [
        pytest.param(False, False, HTTPStatus.OK, True, id="unsynced-reindexes"),
        pytest.param(True, False, HTTPStatus.OK, False, id="already-in-sync-not-reindexed"),
        pytest.param(False, True, HTTPStatus.UNPROCESSABLE_ENTITY, False, id="failed-process-not-reindexed"),
    ],
)
def test_set_in_sync_reindexes_subscription(
    seed, test_client, reindex, insync, failed_process, expected_status, expected_reindexed
):
    subscription_id = IP_PREFIX_SUBSCRIPTION_ID
    if not insync:
        unsync(subscription_id)
    if failed_process:
        _create_failed_process(subscription_id)
    db.session.commit()

    response = test_client.put(f"/api/subscriptions/{subscription_id}/set_in_sync")

    assert response.status_code == expected_status
    assert reindex.call_args_list == (
        [mock.call(EntityType.SUBSCRIPTION, subscription_id)] if expected_reindexed else []
    )


@pytest.mark.parametrize("strict", [pytest.param(False, id="lenient-swallows"), pytest.param(True, id="strict-raises")])
def test_set_in_sync_indexing_failure(seed, test_client, reindex, strict):
    unsync(IP_PREFIX_SUBSCRIPTION_ID)
    db.session.commit()
    reindex.side_effect = RuntimeError("boom")

    with mock.patch("orchestrator.core.search.indexing.hooks.llm_settings.SEARCH_INDEXING_STRICT", strict):
        if strict:
            with pytest.raises(RuntimeError):
                test_client.put(f"/api/subscriptions/{IP_PREFIX_SUBSCRIPTION_ID}/set_in_sync")
        else:
            response = test_client.put(f"/api/subscriptions/{IP_PREFIX_SUBSCRIPTION_ID}/set_in_sync")
            assert response.status_code == HTTPStatus.OK


def _create_failed_process(subscription_id):
    wf = WorkflowTable(
        workflow_id=uuid4(), name="validate_ip_prefix", description="validate_ip_prefix", target=Target.SYSTEM
    )
    process_id = uuid4()
    process = ProcessTable(
        process_id=process_id,
        workflow_id=wf.workflow_id,
        last_status=ProcessStatus.FAILED,
        last_step="Verify references in NSO",
        assignee="NOC",
        is_task=False,
    )
    process_subscription = ProcessSubscriptionTable(process_id=process_id, subscription_id=subscription_id)
    db.session.add(wf)
    db.session.add(process)
    db.session.add(process_subscription)

    db.session.commit()


def test_try_set_failed_task_in_sync(seed, test_client):
    subscription_id = IP_PREFIX_SUBSCRIPTION_ID
    unsync(IP_PREFIX_SUBSCRIPTION_ID)
    db.session.commit()

    _create_failed_process(subscription_id)

    response = test_client.put(f"/api/subscriptions/{subscription_id}/set_in_sync")
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    subscription = get_subscription(subscription_id)
    assert not subscription.insync


def test_product_block_paths(generic_subscription_1, generic_subscription_2):
    subscription_1 = SubscriptionModel.from_subscription(generic_subscription_1)
    subscription_2 = SubscriptionModel.from_subscription(generic_subscription_2)
    assert product_block_paths(subscription_1) == ["product", "pb_1", "pb_2"]
    assert product_block_paths(subscription_2) == ["product", "pb_3"]


@pytest.mark.parametrize(
    "query, num_matches",
    [
        ("id", 7),
        ("tag:(POR* | LP)", 1),
        ("tag:SP", 3),
        ("tag:(POR* | LP) | tag:SP", 4),
        ("tag:(POR* | LP) | tag:SP -status:initial", 3),
    ],
)
def test_subscriptions_search(query, num_matches, seed, test_client, refresh_subscriptions_search_view):
    response = test_client.get(f"/api/subscriptions/search?query={query}")
    result = response.json()
    assert len(result) == num_matches


@pytest.fixture
def make_port_subscription():

    def make(subscription_id=None, customer_id=None, product_id=None):
        product_id = str(product_id or uuid4())
        subscription_id = str(subscription_id or uuid4())
        customer_id = str(customer_id or uuid4())
        product = ProductTable(
            product_id=product_id,
            name="ProductTable",
            description="description",
            product_type="Port",
            tag="Port",
            status="active",
        )
        subscription = SubscriptionTable(
            subscription_id=subscription_id,
            description="desc",
            status="active",
            insync=True,
            product=product,
            customer_id=customer_id,
        )

        db.session.add(product)
        db.session.add(subscription)
        db.session.commit()
        do_refresh_subscriptions_search_view()
        return subscription_id, customer_id, product_id

    return make


@pytest.mark.parametrize(
    "subscription_id",
    [
        "144cd85c-77a9-43bf-a78c-3ef2647c6ff1",
        "67bb12ae-8dfc-4ddb-9fd2-979392a9f2ad",
        "85ab4e94-c045-46f3-85c7-a8fbc7411aca",
        "27e84752-c700-491e-b126-454b5fa06dc0",
        "191b9852-e689-4dd2-8699-fc9c11c2bcdd",
        "998e7c12-e4d2-4321-a075-04b13a76ab39",
        "cfc64927-8f52-4325-87ac-daa1e16794e8",
        "5846383e-6387-411b-8e6e-bca022e2a86d",
    ],
)
def test_subscriptions_search_uuids2(
    subscription_id, make_port_subscription, test_client, refresh_subscriptions_search_view
):
    make_port_subscription(subscription_id=subscription_id)

    search_queries = {"full": subscription_id} | {
        f"group{n}": part for n, part in enumerate(subscription_id.split("-"))
    }

    def search(keyword):
        response = test_client.get(f"/api/subscriptions/search?query={keyword}")
        return len(response.json()) == 1

    results = {testcase: search(keyword) for testcase, keyword in search_queries.items()}

    succeeded = [search_queries[testcase] for testcase in results if results[testcase]]
    failed = [search_queries[testcase] for testcase in results if not results[testcase]]

    assert not failed, f"Could not find '{subscription_id}' by all keywords; {succeeded=} {failed=}"


def test_subscription_detail_with_domain_model(test_client, generic_subscription_1, benchmark, monitor_sqlalchemy):
    # test with a subscription that has domain model and without
    with monitor_sqlalchemy():

        @benchmark
        def response():
            return test_client.get(URL("api/subscriptions/domain-model") / generic_subscription_1)

    assert response.status_code == HTTPStatus.OK
    # Check hierarchy
    assert response.json()["pb_1"]["rt_1"] == "Value1"


def test_subscription_detail_with_domain_model_does_not_exist(test_client, generic_subscription_1, benchmark):
    # test with a subscription that has domain model and without
    @benchmark
    def response():
        return test_client.get(URL("api/subscriptions/domain-model") / uuid4())

    assert response.status_code == HTTPStatus.NOT_FOUND


def test_subscription_detail_with_domain_model_etag(test_client, generic_subscription_1):
    # test with a subscription that has domain model and without
    response = test_client.get(URL("api/subscriptions/domain-model") / generic_subscription_1)
    assert response.status_code == HTTPStatus.OK
    subscription = SubscriptionModel.from_subscription(generic_subscription_1)
    extended_model = build_extended_domain_model(subscription)
    etag = _generate_etag(extended_model)
    assert etag == response.headers["ETag"]
    # Check hierarchy
    assert response.json()["pb_1"]["rt_1"] == "Value1"


def test_subscription_detail_with_domain_model_if_none_match(test_client, generic_subscription_1):
    # test with a subscription that has domain model and without
    subscription = SubscriptionModel.from_subscription(generic_subscription_1)
    extended_model = build_extended_domain_model(subscription)
    etag = _generate_etag(extended_model)
    response = test_client.get(
        URL("api/subscriptions/domain-model") / generic_subscription_1, headers={"If-None-Match": etag}
    )
    assert response.status_code == HTTPStatus.NOT_MODIFIED


def test_subscription_detail_with_in_use_by_ids_filtered_self(test_client, product_one_subscription_1):
    response = test_client.get(URL("api/subscriptions/domain-model") / product_one_subscription_1)
    assert response.status_code == HTTPStatus.OK
    assert not response.json()["block"]["sub_block"]["in_use_by_ids"]


@mock.patch("orchestrator.core.api.api_v1.endpoints.subscriptions.get_subscription_dict")
def test_subscription_detail_special_fields(mock_from_redis, test_client):
    """Test that a subscription with special field types is correctly serialized by Pydantic.

    https://github.com/pydantic/pydantic/issues/6669
    """
    standard_fields = {
        "subscription_id": "fabd6359-cb37-4a1c-bfc4-5c15aea7c888",
        "description": "desc",
        "status": "active",
        "customer_id": "f711c6fe-6de3-40bd-a4e7-9ac9d183a788",
        "insync": True,
        "version": 1,
        "product": {
            "name": "fake name",
            "description": "fake description",
            "product_type": "fake type",
            "status": "active",
            "tag": "fake tag",
        },
    }
    # Make the from_redis function return an IPv4Address - this wouldn't happen normally but it's easier
    # to mock than SubscriptionModel.from_subscription, and tests the special field formatting all the same
    special_fields = {"ip_address": IPv4Address("127.0.0.1")}
    mock_from_redis.return_value = (standard_fields | special_fields, "etag ofzo")

    response = test_client.get(URL("api/subscriptions/domain-model") / "fabd6359-cb37-4a1c-bfc4-5c15aea7c888")
    assert response.json() == {
        "subscription_id": "fabd6359-cb37-4a1c-bfc4-5c15aea7c888",
        "start_date": None,
        "description": "desc",
        "status": "active",
        "product_id": None,
        "customer_id": "f711c6fe-6de3-40bd-a4e7-9ac9d183a788",
        "insync": True,
        "note": None,
        "name": None,
        "end_date": None,
        "product": {
            "product_id": None,
            "name": "fake name",
            "description": "fake description",
            "product_type": "fake type",
            "status": "active",
            "tag": "fake tag",
            "created_at": None,
            "end_date": None,
        },
        "customer_descriptions": [],
        "tag": None,
        "version": 1,
        "ip_address": "127.0.0.1",
    }


def test_subscription_detail_with_in_use_by_ids_not_filtered_self(test_client, product_one_subscription_1):
    response = test_client.get(
        URL("api/subscriptions/domain-model") / product_one_subscription_1 / "?filter_owner_relations=false"
    )
    assert response.status_code == HTTPStatus.OK
    assert response.json()["block"]["sub_block"]["in_use_by_ids"]


@pytest.mark.parametrize(
    "product_id, subscription_id, allowed, expected_reason",
    [
        (PORT_A_PRODUCT_ID, PORT_A_SUBSCRIPTION_ID, False, "subscription.no_modify_invalid_status"),
        (PORT_B_PRODUCT_ID, SSP_SUBSCRIPTION_ID, False, "subscription.insufficient_workflow_permissions"),
        (PORT_B_PRODUCT_ID, SSP_SUBSCRIPTION_ID, True, None),
    ],
    # Explicit ids: the id constants are generated per process, so value-derived ids differ between xdist workers
    ids=["invalid_status", "forbidden", "allowed"],
)
def test_subscription_detail_with_forbidden_workflow_without_override(
    seed, test_client, product_id, subscription_id, allowed, expected_reason
):
    async def authorize(_: AuthContext) -> bool:
        return allowed

    @workflow(target=Target.MODIFY, authorize_callback=authorize)
    def unauthorized_workflow():
        return init >> done

    with WorkflowInstanceForTests(unauthorized_workflow, "unauthorized_workflow") as wf:
        product = db.session.get(ProductTable, product_id)
        product.workflows.append(wf)
        db.session.commit()

        response = test_client.get(f"/api/subscriptions/workflows/{subscription_id}")
        assert response.status_code == HTTPStatus.OK

        subscription_workflows = response.json()
        assert len(subscription_workflows["modify"]) == 1
        workflow_response = subscription_workflows["modify"][0]
        if expected_reason is None:
            # response_model_exclude_none drops the key when the workflow may be started
            assert "reason" not in workflow_response
        else:
            assert workflow_response["reason"] == expected_reason


def test_subscription_set_in_sync_not_found(test_client):
    random_id = uuid4()
    response = test_client.put(f"/api/subscriptions/{random_id}/set_in_sync")
    assert response.status_code == HTTPStatus.NOT_FOUND


def test_subscription_set_in_sync_already_in_sync(seed, test_client):
    # IP_PREFIX_SUBSCRIPTION_ID is created with insync=True in the seed fixture
    response = test_client.put(f"/api/subscriptions/{IP_PREFIX_SUBSCRIPTION_ID}/set_in_sync")
    assert response.status_code == HTTPStatus.OK


@mock.patch("orchestrator.core.api.api_v1.endpoints.subscriptions.get_subscription_async")
def test_subscription_set_in_sync_db_error(mock_get_subscription_async, seed, test_client):
    mock_get_subscription_async.side_effect = DBInternalError("Database error while looking up subscription abc-123")

    response = test_client.put(f"/api/subscriptions/{IP_PREFIX_SUBSCRIPTION_ID}/set_in_sync")
    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert "abc-123" not in response.text


BULK_START = "orchestrator.core.api.api_v1.endpoints.subscriptions.start_process"


def _bulk(test_client, action, subscription_ids, **extra):
    return test_client.post(
        "/api/subscriptions/bulk",
        json={"action": action, "subscription_ids": [str(sid) for sid in subscription_ids], **extra},
    )


def _product_id(subscription_id):
    return db.session.get(SubscriptionTable, subscription_id).product_id


@pytest.fixture
def bulk_workflows(seed):
    """Give the product of the IP prefix subscription two validate and one reconcile workflow."""

    @workflow(target=Target.VALIDATE)
    def bulk_validate_a():
        return init >> done

    @workflow(target=Target.VALIDATE)
    def bulk_validate_b():
        return init >> done

    @workflow(target=Target.RECONCILE)
    def bulk_reconcile():
        return init >> done

    with (
        WorkflowInstanceForTests(bulk_validate_a, "bulk_validate_a") as validate_a,
        WorkflowInstanceForTests(bulk_validate_b, "bulk_validate_b") as validate_b,
        WorkflowInstanceForTests(bulk_reconcile, "bulk_reconcile") as reconcile,
    ):
        product = db.session.get(ProductTable, _product_id(IP_PREFIX_SUBSCRIPTION_ID))
        product.workflows.extend([validate_a, validate_b, reconcile])
        db.session.commit()
        yield


@pytest.fixture
def bulk_note_workflow(seed, setup_base_workflows):
    """Give the product of the IP prefix subscription the modify_note workflow."""
    db.session.get(ProductTable, _product_id(IP_PREFIX_SUBSCRIPTION_ID)).workflows.append(setup_base_workflows)
    db.session.commit()


@pytest.mark.parametrize("note, expected", [("bulk note", "bulk note"), (None, "")])
def test_bulk_note_starts_modify_note(bulk_note_workflow, test_client, note, expected):
    process_id = uuid4()
    with mock.patch(BULK_START, return_value=process_id) as start:
        response = _bulk(test_client, "note", [IP_PREFIX_SUBSCRIPTION_ID], note=note)

    body = response.json()
    assert response.status_code == HTTPStatus.OK
    assert body["count"] == 1
    assert body["results"][0]["process_ids"] == [str(process_id)]
    start.assert_called_once()
    assert start.call_args.args == (
        "modify_note",
        [{"subscription_id": IP_PREFIX_SUBSCRIPTION_ID}, {"note": expected}],
    )


def test_bulk_note_reports_missing_modify_note(bulk_note_workflow, test_client):
    with mock.patch(BULK_START, return_value=uuid4()):
        response = _bulk(test_client, "note", [PORT_A_SUBSCRIPTION_ID, IP_PREFIX_SUBSCRIPTION_ID], note="x")

    body = response.json()
    assert body["count"] == 1
    missing, started = body["results"]
    assert not missing["success"]
    assert "No modify_note workflow for product 'PortAProduct'" in missing["error"]
    assert started["success"]


def test_bulk_note_runs_modify_note(bulk_note_workflow, test_client):
    """Run the real workflow once, so the form pages passed by the endpoint are validated."""
    db.session.get(SubscriptionTable, IP_PREFIX_SUBSCRIPTION_ID).note = "old"
    db.session.commit()

    response = _bulk(test_client, "note", [IP_PREFIX_SUBSCRIPTION_ID], note="new")

    assert response.json()["results"][0]["success"], response.json()
    assert get_subscription(IP_PREFIX_SUBSCRIPTION_ID).note == "new"


def test_bulk_set_in_sync(seed, test_client, reindex):
    unsynced, already_in_sync, failed = IP_PREFIX_SUBSCRIPTION_ID, PORT_A_SUBSCRIPTION_ID, SSP_SUBSCRIPTION_ID
    unsync(unsynced)
    unsync(failed)
    _create_failed_process(failed)
    db.session.commit()

    response = _bulk(test_client, "set_in_sync", [unsynced, already_in_sync, failed])

    body = response.json()
    assert response.status_code == HTTPStatus.OK
    assert body["count"] == 2
    assert [(r["subscription_id"], r["success"]) for r in body["results"]] == [
        (unsynced, True),
        (already_in_sync, True),
        (failed, False),
    ]
    assert "failed processes" in body["results"][2]["error"]
    assert [get_subscription(sid).insync for sid in (unsynced, already_in_sync, failed)] == [True, True, False]
    assert [call.args[1] for call in reindex.call_args_list] == [unsynced]


@pytest.mark.parametrize("action, count", [("validate", 2), ("reconcile", 1)])
def test_bulk_start_workflows(bulk_workflows, test_client, action, count):
    process_ids = [uuid4() for _ in range(count)]
    with mock.patch(BULK_START, side_effect=process_ids) as start:
        response = _bulk(test_client, action, [IP_PREFIX_SUBSCRIPTION_ID])

    body = response.json()
    assert response.status_code == HTTPStatus.OK
    assert body["count"] == 1
    assert body["results"][0]["process_ids"] == [str(pid) for pid in process_ids]
    assert {call.args[0] for call in start.call_args_list} == (
        {"bulk_validate_a", "bulk_validate_b"} if action == "validate" else {"bulk_reconcile"}
    )
    assert all(call.args[1] == [{"subscription_id": IP_PREFIX_SUBSCRIPTION_ID}] for call in start.call_args_list)


def test_bulk_set_in_sync_check_disabled(seed, test_client, reindex):
    unsync(IP_PREFIX_SUBSCRIPTION_ID)
    _create_failed_process(IP_PREFIX_SUBSCRIPTION_ID)
    db.session.commit()

    with mock.patch("orchestrator.core.api.api_v1.endpoints.subscriptions.app_settings.DISABLE_INSYNC_CHECK", True):
        response = _bulk(test_client, "set_in_sync", [IP_PREFIX_SUBSCRIPTION_ID])

    assert response.json()["count"] == 1
    assert get_subscription(IP_PREFIX_SUBSCRIPTION_ID).insync


def test_bulk_start_ignores_unregistered_workflow(seed, test_client):
    unregistered = WorkflowTable(
        workflow_id=uuid4(), name="bulk_unregistered", description="not in code", target=Target.VALIDATE
    )
    db.session.get(ProductTable, _product_id(IP_PREFIX_SUBSCRIPTION_ID)).workflows.append(unregistered)
    db.session.commit()

    with mock.patch(BULK_START) as start:
        response = _bulk(test_client, "validate", [IP_PREFIX_SUBSCRIPTION_ID])

    result = response.json()["results"][0]
    assert not result["success"]
    assert "No validate workflow" in result["error"]
    start.assert_not_called()


def test_bulk_validate_reports_missing_workflow(bulk_workflows, test_client):
    with mock.patch(BULK_START, side_effect=[uuid4(), uuid4()]):
        response = _bulk(test_client, "validate", [PORT_A_SUBSCRIPTION_ID, IP_PREFIX_SUBSCRIPTION_ID])

    body = response.json()
    assert response.status_code == HTTPStatus.OK
    assert body["count"] == 1
    missing, started = body["results"]
    assert (missing["success"], missing["process_ids"]) == (False, [])
    assert "No validate workflow for product 'PortAProduct'" in missing["error"]
    assert started["success"] and len(started["process_ids"]) == 2


@pytest.mark.parametrize("failing_index", [0, 1])
def test_bulk_start_failure_is_reported_per_item(bulk_workflows, test_client, failing_index):
    started = uuid4()
    outcomes = [started]
    outcomes.insert(failing_index, RuntimeError("boom"))
    with mock.patch(BULK_START, side_effect=outcomes):
        response = _bulk(test_client, "validate", [IP_PREFIX_SUBSCRIPTION_ID])

    result = response.json()["results"][0]
    assert response.status_code == HTTPStatus.OK
    assert (result["success"], result["error"], result["process_ids"]) == (False, "boom", [str(started)])


def test_bulk_start_unauthorized(seed, test_client):
    async def deny(_: AuthContext) -> bool:
        return False

    @workflow(target=Target.VALIDATE, authorize_callback=deny)
    def bulk_forbidden():
        return init >> done

    with WorkflowInstanceForTests(bulk_forbidden, "bulk_forbidden") as wf:
        db.session.get(ProductTable, _product_id(IP_PREFIX_SUBSCRIPTION_ID)).workflows.append(wf)
        db.session.commit()
        with mock.patch(BULK_START) as start:
            response = _bulk(test_client, "validate", [IP_PREFIX_SUBSCRIPTION_ID])

    result = response.json()["results"][0]
    assert not result["success"]
    assert "not authorized to start 'bulk_forbidden'" in result["error"]
    start.assert_not_called()


def test_bulk_start_engine_locked(bulk_workflows, test_client):
    get_engine_settings_table().global_lock = True
    db.session.flush()

    with mock.patch(BULK_START) as start:
        response = _bulk(test_client, "validate", [IP_PREFIX_SUBSCRIPTION_ID])

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    start.assert_not_called()


def test_bulk_unknown_subscription(bulk_note_workflow, test_client):
    unknown = uuid4()

    with mock.patch(BULK_START) as start:
        response = _bulk(test_client, "note", [IP_PREFIX_SUBSCRIPTION_ID, unknown], note="x")

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert str(unknown) in response.json()["detail"]
    start.assert_not_called()


def test_bulk_ignores_duplicates(bulk_note_workflow, test_client):
    with mock.patch(BULK_START, return_value=uuid4()) as start:
        response = _bulk(test_client, "note", [IP_PREFIX_SUBSCRIPTION_ID] * 3, note="x")

    start.assert_called_once()

    assert response.json()["count"] == 1
    assert len(response.json()["results"]) == 1


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"action": "note", "subscription_ids": [str(uuid4())]}, id="note-missing"),
        pytest.param(
            {"action": "note", "subscription_ids": [str(uuid4())], "note": "x" * (NOTE_LENGTH + 1)}, id="note-too-long"
        ),
        pytest.param({"action": "validate", "subscription_ids": []}, id="no-subscriptions"),
        pytest.param(
            {"action": "validate", "subscription_ids": [str(uuid4()) for _ in range(1001)]}, id="too-many-subscriptions"
        ),
        pytest.param({"action": "terminate", "subscription_ids": [str(uuid4())]}, id="unknown-action"),
    ],
)
def test_bulk_invalid_body(test_client, body):
    response = test_client.post("/api/subscriptions/bulk", json=body)
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
