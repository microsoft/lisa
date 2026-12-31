# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import time
from typing import Any, Dict, Optional

from assertpy import assert_that
from azure.core.exceptions import ResourceExistsError
from azure.mgmt.compute.models import RunCommandInput
from azure.storage.blob import BlobType

from lisa import Node
from lisa.environment import Environment
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.common import (
    AZURE_SHARED_RG_NAME,
    AzureNodeSchema,
    generate_user_delegation_sas_token,
    get_compute_client,
    get_node_context,
    get_or_create_storage_container,
    get_storage_account_name,
    get_storage_client,
    get_storage_credential,
    wait_operation,
)
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.util import SkippedException, parse_version


def create_and_verify_vmaccess_extension_run(
    node: Node,
    settings: Optional[Dict[str, Any]] = None,
    protected_settings: Optional[Dict[str, Any]] = None,
) -> None:
    extension = node.features[AzureExtension]
    result = extension.create_or_update(
        name="VMAccess",
        publisher="Microsoft.OSTCExtensions",
        type_="VMAccessForLinux",
        type_handler_version="1.5",
        auto_upgrade_minor_version=True,
        settings=settings or {},
        protected_settings=protected_settings or {},
    )

    assert_that(result["provisioning_state"]).described_as(
        "Expected the extension to succeed"
    ).is_equal_to("Succeeded")


def execute_command(file_name: str, expected_exit_code: int, node: Node) -> None:
    extension = node.features[AzureExtension]
    platform = extension._platform  # type: ignore
    assert isinstance(platform, AzurePlatform)
    context = get_node_context(node)
    compute = get_compute_client(platform)
    deadline = time.monotonic() + 600
    while True:
        try:
            operation = compute.virtual_machines.begin_run_command(
                resource_group_name=context.resource_group_name,
                vm_name=context.vm_name,
                parameters=RunCommandInput(
                    command_id="RunShellScript",
                    script=[
                        f"if test -e '{file_name}'; then echo EXISTS; "
                        "else echo MISSING; fi"
                    ],
                ),
            )
            break
        except ResourceExistsError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(10)
    response = wait_operation(
        operation,
        time_out=600,
        failure_identity="Run Command guest validation",
    )
    output = "\n".join(
        str(status.get("message") or "")
        for status in (response or {}).get("value") or []
    )
    expected = "EXISTS" if expected_exit_code == 0 else "MISSING"
    expected_state = "present" if expected == "EXISTS" else "absent"
    assert_that(output).described_as(
        f"Expected {file_name!r} to be {expected_state}"
    ).contains(expected)


def check_waagent_version_supported(node: Node) -> None:
    extension = node.features[AzureExtension]
    platform = extension._platform  # type: ignore
    assert isinstance(platform, AzurePlatform)
    context = get_node_context(node)
    view = get_compute_client(platform).virtual_machines.instance_view(
        context.resource_group_name, context.vm_name
    )
    agent_version = str(view.vm_agent.vm_agent_version if view.vm_agent else "").strip()
    if agent_version and parse_version(agent_version).compare("2.4.0") < 0:
        raise SkippedException(
            f"Node reports Windows Azure Linux Agent version {agent_version}; "
            "versions lower than 2.4.0 do not support the multiconfig extension "
            "behavior required by this suite."
        )


def retrieve_storage_blob_url(
    node: Node,
    environment: Environment,
    container_name: str = "",
    blob_name: str = "",
    test_file: str = "",
    is_sas: bool = False,
    script: str = "",
    blob_type: BlobType = BlobType.BLOCKBLOB,
) -> Any:
    platform = environment.platform
    assert isinstance(platform, AzurePlatform)

    subscription_id = platform.subscription_id
    node_context = node.capability.get_extended_runbook(AzureNodeSchema, AZURE)
    location = node_context.location
    storage_account_name = get_storage_account_name(
        subscription_id=subscription_id, location=location
    )
    is_public_container = container_name.endswith("-public")
    blob_data = script or f"touch {test_file}"

    container_client = get_or_create_storage_container(
        credential=platform.credential,
        cloud=platform.cloud,
        account_name=storage_account_name,
        container_name=container_name,
        platform=platform,
    )

    blob = container_client.get_blob_client(blob_name)
    if is_public_container:
        try:
            container_client.set_container_access_policy(
                signed_identifiers={}, public_access="container"
            )
        except ResourceExistsError as ex:
            if (
                "public access is not permitted on this storage account"
                in str(ex).lower()
            ):
                raise SkippedException(
                    "Public access is not permitted on this storage account "
                    f"{storage_account_name}. {ex}"
                )
            raise
    if not blob.exists():
        # Upload blob to container if it doesn't exist.
        container_client.upload_blob(
            name=blob_name, data=blob_data, blob_type=blob_type
        )

    blob_url = blob.url

    if is_sas:
        sas_token = generate_user_delegation_sas_token(
            container_name=blob.container_name,
            blob_name=blob.blob_name,
            credential=platform.credential,
            cloud=platform.cloud,
            account_name=storage_account_name,
            platform=platform,
        )

        blob_url = blob_url + "?" + sas_token

    return blob_url


def retrieve_storage_account_name_and_key(
    node: Node,
    environment: Environment,
) -> Any:
    platform = environment.platform
    assert isinstance(platform, AzurePlatform)

    subscription_id = platform.subscription_id
    node_context = node.capability.get_extended_runbook(AzureNodeSchema, AZURE)
    location = node_context.location
    storage_account_name = get_storage_account_name(
        subscription_id=subscription_id, location=location
    )
    storage = get_storage_client(
        credential=platform.credential,
        subscription_id=subscription_id,
        cloud=platform.cloud,
    )
    properties = storage.storage_accounts.get_properties(
        AZURE_SHARED_RG_NAME, storage_account_name
    )
    if properties.allow_shared_key_access is False:
        raise SkippedException(
            f"Shared Key is disabled on {storage_account_name}; "
            "the test will not enable it."
        )

    return get_storage_credential(
        credential=platform.credential,
        subscription_id=subscription_id,
        cloud=platform.cloud,
        account_name=storage_account_name,
        resource_group_name=AZURE_SHARED_RG_NAME,
    )
