# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import uuid
from typing import Any, Dict, Optional

from assertpy import assert_that
from azure.core.exceptions import HttpResponseError
from microsoft.testsuites.vm_extensions.runtime_extensions.common import (
    retrieve_storage_account_name_and_key,
    retrieve_storage_blob_url,
)
from microsoft.testsuites.vm_extensions.runtime_extensions.windows_common import (
    assert_windows_file_content,
    run_windows_powershell,
    wait_for_windows_guest_agent,
)
from microsoft.testsuites.vm_extensions.vm_extension_base import VmExtensionTestBase

from lisa import Logger, Node, TestCaseMetadata, TestSuiteMetadata, simple_requirement
from lisa.environment import Environment, EnvironmentStatus
from lisa.operating_system import Windows
from lisa.secret import add_secret
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.common import (
    get_node_context,
    get_storage_account_name,
    get_storage_client,
)
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform, AzurePlatformSchema
from lisa.util import LisaException, SkippedException


@TestSuiteMetadata(
    area="vm_extension",
    category="functional",
    description=(
        "Windows Custom Script command, download, credential, and update tests."
    ),
    tags=["VM_Extension", "CustomScriptExtension"],
    reuse_deployed_environment=True,
    requirement=simple_requirement(
        environment_status=EnvironmentStatus.Deployed,
        remote_connection_required=False,
        supported_features=[AzureExtension],
        supported_platform_type=[AZURE],
        supported_os=[Windows],
    ),
)
class CustomScriptWindowsTests(VmExtensionTestBase):  # type: ignore[misc]
    PUBLISHER = "Microsoft.Compute"
    EXTENSION_TYPE = "CustomScriptExtension"
    EXTENSION_KEY = "custom_script_windows"
    DEFAULT_VERSION = "1.10"
    ROOT = r"C:\ProgramData\LISA\CustomScript"

    def before_case(self, node: Node, **kwargs: Any) -> None:
        wait_for_windows_guest_agent(node)
        node.features[AzureExtension].delete(
            name=self.extension_name, ignore_not_found=True
        )

    def after_case(self, node: Node, **kwargs: Any) -> None:
        node.features[AzureExtension].delete(
            name=self.extension_name, ignore_not_found=True
        )

    def _apply(
        self,
        node: Node,
        variables: Dict[str, Any],
        settings: Optional[Dict[str, Any]] = None,
        protected: Optional[Dict[str, Any]] = None,
        force_update_tag: Optional[str] = None,
    ) -> Dict[str, Any]:
        result = node.features[AzureExtension].create_or_update(
            name=self.extension_name,
            publisher=self._resolve_publisher(variables),
            type_=self._resolve_type(variables),
            type_handler_version=self._get_version(variables),
            auto_upgrade_minor_version=True,
            force_update_tag=force_update_tag,
            settings=settings or {},
            protected_settings=protected or {},
        )
        self._assert_provisioned(result, variables)
        return result

    def _powershell(self, content: str) -> str:
        prepared = (
            f"New-Item -ItemType Directory -Force -Path '{self.ROOT}' | Out-Null; "
            + content
        )
        return (
            "powershell.exe -NoLogo -NoProfile -NonInteractive "
            f'-ExecutionPolicy Bypass -Command "{prepared}"'
        )

    @TestCaseMetadata(
        description="""
        Install the explicitly requested Windows Custom Script candidate with an
        inline PowerShell command, verify its execution and installed version,
        and remove it. The candidate version is read from 'extension_version'
        or 'custom_script_windows_version'; boot validation does not use the
        DEFAULT_VERSION fallback.
        """,
        priority=5,
        tags=["microsoft.compute.customscriptextension"],
        maturity="preview",
    )
    def microsoft_compute_customscriptextension_boot_validation_test(
        self, log: Logger, node: Node, variables: Dict[str, Any]
    ) -> None:
        requested_version = self._get_version(variables, use_default=False)
        try:
            install_version, is_patch_version = (
                AzureExtension.normalize_type_handler_version(requested_version)
            )
        except LisaException as error:
            raise SkippedException(
                f"Version '{requested_version}' is not a valid extension version."
            ) from error

        marker = rf"{self.ROOT}\boot.txt"
        result = self._install(
            node,
            variables,
            version=install_version,
            settings={
                "commandToExecute": self._powershell(
                    f"Set-Content -LiteralPath '{marker}' -Value boot"
                )
            },
        )
        try:
            self._assert_provisioned(result, variables)
            installed_version = node.features[
                AzureExtension
            ].get_installed_type_handler_version(self.extension_name)
            if is_patch_version:
                assert_that(
                    AzureExtension.are_type_handler_versions_equal(
                        requested_version, installed_version
                    )
                ).described_as(
                    f"Expected Windows CSE {requested_version}, "
                    f"but Azure installed {installed_version}"
                ).is_true()
            log.info(f"Installed Windows CSE version: {installed_version}")
            assert_windows_file_content(node, marker, "boot")
        finally:
            self._uninstall(node)

    @TestCaseMetadata(
        description=(
            "Public and protected inline commands execute and recover from failure."
        ),
        priority=2,
        maturity="preview",
    )
    def verify_inline_commands_and_recovery(
        self, node: Node, variables: Dict[str, Any]
    ) -> None:
        public_marker = rf"{self.ROOT}\public.txt"
        protected_marker = rf"{self.ROOT}\protected.txt"
        self._apply(
            node,
            variables,
            {
                "commandToExecute": self._powershell(
                    f"Set-Content -LiteralPath '{public_marker}' -Value public"
                )
            },
        )
        assert_windows_file_content(node, public_marker, "public")
        self._apply(
            node,
            variables,
            protected={
                "commandToExecute": self._powershell(
                    f"Set-Content -LiteralPath '{protected_marker}' -Value protected"
                )
            },
        )
        assert_windows_file_content(node, protected_marker, "protected")

        try:
            self._apply(
                node,
                variables,
                {
                    "commandToExecute": self._powershell(
                        "Write-Output failure-stdout; "
                        "[Console]::Error.WriteLine('failure-stderr'); exit 23"
                    )
                },
            )
            raise AssertionError("CSE failure did not fail provisioning")
        except HttpResponseError as error:
            assert "VMExtensionProvisioningError" in str(error)

        recovered = rf"{self.ROOT}\recovered.txt"
        self._apply(
            node,
            variables,
            {"commandToExecute": self._powershell(f"Set-Content '{recovered}' ok")},
        )
        assert_windows_file_content(node, recovered, "ok")

    @TestCaseMetadata(
        description="Download and execute a SAS-protected PowerShell file.",
        priority=5,
        maturity="preview",
    )
    def verify_file_downloads(
        self, node: Node, environment: Environment, variables: Dict[str, Any]
    ) -> None:
        marker = rf"{self.ROOT}\download.txt"
        blob_name = "cse-windows-marker.ps1"
        script = (
            "$ErrorActionPreference = 'Stop'\n"
            f"Set-Content -LiteralPath '{marker}' -Value downloaded\n"
        )
        sas_url = retrieve_storage_blob_url(
            node=node,
            environment=environment,
            container_name="cse-windows",
            blob_name=blob_name,
            script=script,
            is_sas=True,
        )
        self._apply(
            node,
            variables,
            protected={
                "fileUris": [sas_url],
                "commandToExecute": self._powershell(f".\\{blob_name}"),
            },
        )
        assert_windows_file_content(node, marker, "downloaded")

    @TestCaseMetadata(
        description="Use protected storage credentials and reject anonymous access.",
        priority=5,
        maturity="preview",
    )
    def verify_private_download_credentials(
        self, node: Node, environment: Environment, variables: Dict[str, Any]
    ) -> None:
        platform = environment.platform
        assert isinstance(platform, AzurePlatform)
        account = str(
            variables.get("custom_script_storage_account")
            or get_storage_account_name(
                platform.subscription_id, get_node_context(node).location
            )
        )
        group = str(
            variables.get("custom_script_storage_resource_group")
            or platform.runbook.get_extended_runbook(
                AzurePlatformSchema
            ).shared_resource_group_name
        )
        storage = get_storage_client(
            platform.credential,
            platform.subscription_id,
            platform.cloud,
        )
        properties = storage.storage_accounts.get_properties(group, account)
        if properties.allow_shared_key_access is False:
            raise SkippedException(
                f"Shared Key is disabled on {account}; the test will not enable it."
            )
        marker = rf"{self.ROOT}\key.txt"
        blob_name = "cse-windows-key.ps1"
        blob_url = retrieve_storage_blob_url(
            node=node,
            environment=environment,
            container_name="cse-windows-key",
            blob_name=blob_name,
            script=f"Set-Content -LiteralPath '{marker}' -Value key",
        )
        credentials = retrieve_storage_account_name_and_key(node, environment)
        key = str(credentials["account_key"])
        add_secret(key)
        self._apply(
            node,
            variables,
            protected={
                "fileUris": [blob_url],
                "commandToExecute": self._powershell(f".\\{blob_name}"),
                "storageAccountName": account,
                "storageAccountKey": key,
            },
        )
        assert_windows_file_content(node, marker, "key")

        anonymous_marker = rf"{self.ROOT}\anonymous.txt"
        try:
            self._apply(
                node,
                variables,
                {
                    "fileUris": [blob_url],
                    "commandToExecute": self._powershell(
                        f"Set-Content '{anonymous_marker}' anonymous"
                    ),
                },
            )
            raise AssertionError("Anonymous private blob download unexpectedly passed")
        except HttpResponseError:
            pass
        run_windows_powershell(
            node,
            f"if (Test-Path -LiteralPath '{anonymous_marker}') {{ "
            "throw 'Anonymous download executed' }",
        )

    @TestCaseMetadata(
        description=(
            "Changed settings and forceUpdateTag rerun CSE; unchanged settings do not."
        ),
        priority=3,
        maturity="preview",
    )
    def verify_in_place_updates(self, node: Node, variables: Dict[str, Any]) -> None:
        marker = rf"{self.ROOT}\counter.txt"
        command = self._powershell(
            f"$p='{marker}'; $n=if(Test-Path $p){{[int](Get-Content $p)+1}}else{{1}}; "
            "Set-Content $p $n"
        )
        settings: Dict[str, Any] = {"commandToExecute": command, "timestamp": 1}
        self._apply(node, variables, settings, force_update_tag="")
        self._apply(node, variables, settings, force_update_tag="")
        assert_windows_file_content(node, marker, "1")
        settings["timestamp"] = 2
        self._apply(node, variables, settings, force_update_tag="")
        assert_windows_file_content(node, marker, "2")
        self._apply(node, variables, settings, force_update_tag=uuid.uuid4().hex)
        assert_windows_file_content(node, marker, "3")
