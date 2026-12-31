# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from typing import Any, Dict

from microsoft.testsuites.vm_extensions.runtime_extensions.windows_common import (
    run_windows_powershell,
    wait_for_windows_guest_agent,
)
from microsoft.testsuites.vm_extensions.vm_extension_base import VmExtensionTestBase

from lisa import Node, TestCaseMetadata, TestSuiteMetadata, simple_requirement
from lisa.environment import EnvironmentStatus
from lisa.operating_system import Windows
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.features import AzureExtension


@TestSuiteMetadata(
    area="vm_extension",
    category="functional",
    description="Windows BgInfo registry and lifecycle E2E tests.",
    tags=["VM_Extension", "BgInfo"],
    reuse_deployed_environment=True,
    requirement=simple_requirement(
        environment_status=EnvironmentStatus.Deployed,
        remote_connection_required=False,
        supported_features=[AzureExtension],
        supported_platform_type=[AZURE],
        supported_os=[Windows],
    ),
)
class BgInfoTests(VmExtensionTestBase):  # type: ignore[misc]
    PUBLISHER = "Microsoft.Compute"
    EXTENSION_TYPE = "BgInfo"
    EXTENSION_KEY = "bginfo"
    DEFAULT_VERSION = "2.2"

    def before_case(self, node: Node, **kwargs: Any) -> None:
        wait_for_windows_guest_agent(node)
        node.features[AzureExtension].delete(
            name=self.extension_name, ignore_not_found=True
        )

    def after_case(self, node: Node, **kwargs: Any) -> None:
        node.features[AzureExtension].delete(
            name=self.extension_name, ignore_not_found=True
        )

    def _assert_enabled(self, node: Node) -> None:
        run_windows_powershell(
            node,
            "$ErrorActionPreference = 'Stop'\n"
            "$key = 'HKLM:\\Software\\Microsoft\\Windows Azure\\BgInfo'\n"
            "$run = 'HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run'\n"
            "$values = Get-ItemProperty -LiteralPath $key\n"
            "foreach ($name in 'DeploymentId','InternalIp','PublicIp','OsVersion') { "
            "if ([string]::IsNullOrWhiteSpace([string]$values.$name)) { "
            'throw "BgInfo registry value $name is empty" } }\n'
            "$command = (Get-ItemProperty -LiteralPath $run).BGInfo\n"
            "if ([string]::IsNullOrWhiteSpace([string]$command) -or "
            "$command -notlike '*BGInfo.exe*config.bgi*') { "
            'throw "BgInfo enable command is invalid: $command" }\n'
            "if ($command -like '*emptyConfig.bgi*') { "
            "throw 'BgInfo is configured with the disabled profile' }\n",
        )

    def _assert_disabled(self, node: Node) -> None:
        run_windows_powershell(
            node,
            "$ErrorActionPreference = 'Stop'\n"
            "$command = (Get-ItemProperty -LiteralPath "
            "'HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run').BGInfo\n"
            "if ($command -notlike '*BGInfo.exe*emptyConfig.bgi*') { "
            'throw "BgInfo disable command is invalid: $command" }\n',
        )

    @TestCaseMetadata(
        description="Enable, idempotently update, and disable BgInfo.",
        priority=3,
        maturity="preview",
    )
    def verify_enable_update_and_disable(
        self, node: Node, variables: Dict[str, Any]
    ) -> None:
        self._create_and_verify_extension_run(
            node=node, variables=variables, settings={}, protected_settings={}
        )
        self._assert_enabled(node)
        self._create_and_verify_extension_run(
            node=node, variables=variables, settings={}, protected_settings={}
        )
        self._assert_enabled(node)
        self._uninstall(node)
        self._assert_disabled(node)
