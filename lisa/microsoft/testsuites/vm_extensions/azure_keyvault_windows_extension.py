# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import string
from typing import Any

from assertpy import assert_that
from azure.mgmt.keyvault.models import AccessPolicyEntry, Permissions
from azure.mgmt.keyvault.models import Sku as KeyVaultSku
from azure.mgmt.keyvault.models import VaultProperties

from lisa import (
    Logger,
    Node,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    simple_requirement,
)
from lisa.operating_system import Windows
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.common import (
    add_system_assign_identity,
    assign_access_policy,
    create_certificate,
    create_keyvault,
    delete_certificate,
    get_certificate_client,
    get_identity_id,
    get_node_context,
    get_tenant_id,
)
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform, AzurePlatformSchema
from lisa.testsuite import TestResult
from lisa.util import SkippedException, generate_random_chars

_PUBLISHER = "Microsoft.Azure.KeyVault"
_EXTENSION_TYPE = "KeyVaultForWindows"
_TAG = "microsoft.azure.keyvault.keyvaultforwindows"
# KeyVaultForWindows 4.0 supports Windows Server 2022 (build 20348) and later.
_MIN_WINDOWS_BUILD = 20348


@TestSuiteMetadata(
    area="vm_extension",
    category="functional",
    description=f"BVT for {_PUBLISHER}.{_EXTENSION_TYPE}",
    tags=["VM_Extension"],
    requirement=simple_requirement(
        supported_features=[AzureExtension],
        supported_platform_type=[AZURE],
        supported_os=[Windows],
    ),
)
class AzureKeyVaultWindowsExtensionBvt(TestSuite):
    def before_case(self, log: Logger, **kwargs: Any) -> None:
        node: Node = kwargs["node"]
        build = node.os.information.version.patch
        if build < _MIN_WINDOWS_BUILD:
            raise SkippedException(
                f"{_EXTENSION_TYPE} 4.0 requires Windows Server 2022 or later, "
                f"but the VM runs build {build}."
            )

    @TestCaseMetadata(
        description="""
        Validates the Azure Key Vault extension for Windows:
        * Creates a Key Vault and one self-signed certificate.
        * Assigns a system-assigned managed identity to the VM and grants it
          access to the vault.
        * Installs KeyVaultForWindows 4.0 observing the certificate in the
          LocalMachine\\My store and verifies provisioning succeeds.
        * Verifies the certificate is installed in Cert:\\LocalMachine\\My.
        * Removes the extension and deletes the certificate.
        """,
        priority=1,
        tags=[_TAG],
    )
    def verify_key_vault_extension_windows(
        self, log: Logger, node: Node, result: TestResult
    ) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"
        platform = environment.platform
        assert isinstance(platform, AzurePlatform)
        runbook = platform.runbook.get_extended_runbook(AzurePlatformSchema)
        resource_group_name = runbook.shared_resource_group_name
        node_context = get_node_context(node)

        # A vault's name must be between 3-24 alphanumeric characters.
        vault_name = (
            f"lisa-kv{platform.subscription_id[-6:]}{node_context.location[:11]}"
        )
        tenant_id = get_tenant_id(platform.credential)
        if tenant_id is None:
            raise ValueError("Environment variable 'tenant_id' is not set.")
        object_id = get_identity_id(
            platform=platform, application_id=runbook.service_principal_client_id
        )
        if object_id is None:
            raise ValueError("Environment variable 'object_id' is not set.")

        object_id_vm = add_system_assign_identity(
            platform=platform,
            resource_group_name=node_context.resource_group_name,
            vm_name=node_context.vm_name,
            location=node_context.location,
            log=log,
        )
        vault_properties = VaultProperties(
            tenant_id=tenant_id,
            sku=KeyVaultSku(name="standard"),
            access_policies=[
                AccessPolicyEntry(
                    tenant_id=tenant_id,
                    object_id=object_id,
                    permissions=Permissions(
                        keys=["all"], secrets=["all"], certificates=["all"]
                    ),
                ),
            ],
        )
        keyvault_result = create_keyvault(
            platform=platform,
            location=node_context.location,
            vault_name=vault_name,
            resource_group_name=resource_group_name,
            vault_properties=vault_properties,
        )
        assert keyvault_result, f"Failed to create KeyVault with name: {vault_name}"
        assign_access_policy(
            platform=platform,
            resource_group_name=resource_group_name,
            tenant_id=tenant_id,
            object_id=object_id_vm,
            vault_name=vault_name,
        )
        vault_url = keyvault_result.properties.vault_uri
        log.info(f"Created Key Vault {vault_url}")

        cert_name = generate_random_chars(string.ascii_lowercase + string.digits, 6)
        certificate_secret_id = create_certificate(
            platform=platform, vault_url=vault_url, log=log, cert_name=cert_name
        )
        extension = node.features[AzureExtension]
        try:
            thumbprint = (
                get_certificate_client(vault_url, platform)
                .get_certificate(cert_name)
                .properties.x509_thumbprint.hex()
                .upper()
            )
            log.info(f"Created certificate {certificate_secret_id} ({thumbprint})")

            extension_result = extension.create_or_update(
                name=_EXTENSION_TYPE,
                publisher=_PUBLISHER,
                type_=_EXTENSION_TYPE,
                type_handler_version="4.0",
                auto_upgrade_minor_version=True,
                enable_automatic_upgrade=True,
                settings={
                    "secretsManagementSettings": {
                        "observedCertificates": [
                            {
                                "url": certificate_secret_id,
                                "certificateStoreName": "MY",
                                "certificateStoreLocation": "LocalMachine",
                            }
                        ]
                    }
                },
            )
            assert_that(extension_result["provisioning_state"]).described_as(
                "Expected the extension to succeed"
            ).is_equal_to("Succeeded")

            installed = node.execute(
                "powershell.exe -NoProfile -NonInteractive -Command "
                f'"Test-Path Cert:\\LocalMachine\\My\\{thumbprint}"',
                timeout=60,
            ).stdout.strip()
            assert_that(installed).described_as(
                f"Expected certificate {thumbprint} in Cert:\\LocalMachine\\My"
            ).is_equal_to("True")
            log.info(f"Certificate {thumbprint} found in Cert:\\LocalMachine\\My")
        finally:
            if extension.check_exist(_EXTENSION_TYPE):
                extension.delete(_EXTENSION_TYPE)
            delete_certificate(
                platform=platform, vault_url=vault_url, cert_name=cert_name, log=log
            )

        assert_that(extension.check_exist(_EXTENSION_TYPE)).described_as(
            "Found the VM Extension still exists on the VM after deletion"
        ).is_false()
