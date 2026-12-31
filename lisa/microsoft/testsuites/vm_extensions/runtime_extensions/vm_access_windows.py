# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from typing import Any, Dict

from azure.core.exceptions import HttpResponseError
from microsoft.testsuites.vm_extensions.runtime_extensions.windows_common import (
    remove_windows_test_user,
    run_windows_powershell,
    wait_for_windows_guest_agent,
)
from microsoft.testsuites.vm_extensions.vm_extension_base import VmExtensionTestBase

from lisa import Node, TestCaseMetadata, TestSuiteMetadata, simple_requirement
from lisa.environment import EnvironmentStatus
from lisa.operating_system import Windows
from lisa.secret import add_secret
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.util import generate_random_chars


@TestSuiteMetadata(
    area="vm_extension",
    category="functional",
    description="Windows VMAccess account, password, and RDP E2E tests.",
    tags=["VM_Extension", "VMAccessAgent"],
    reuse_deployed_environment=True,
    requirement=simple_requirement(
        environment_status=EnvironmentStatus.Deployed,
        remote_connection_required=False,
        supported_features=[AzureExtension],
        supported_platform_type=[AZURE],
        supported_os=[Windows],
    ),
)
class VMAccessWindowsTests(VmExtensionTestBase):  # type: ignore[misc]
    PUBLISHER = "Microsoft.Compute"
    EXTENSION_TYPE = "VMAccessAgent"
    EXTENSION_KEY = "vm_access_windows"
    DEFAULT_VERSION = "2.4"
    USERNAME = "lisa-vmaccess-user"

    def before_case(self, node: Node, **kwargs: Any) -> None:
        wait_for_windows_guest_agent(node)
        node.features[AzureExtension].delete(
            name=self.extension_name, ignore_not_found=True
        )

    def after_case(self, node: Node, **kwargs: Any) -> None:
        node.features[AzureExtension].delete(
            name=self.extension_name, ignore_not_found=True
        )

    @staticmethod
    def _password() -> str:
        password = "A1!" + generate_random_chars(length=24)
        add_secret(password)
        return password

    def _apply(
        self,
        node: Node,
        variables: Dict[str, Any],
        protected: Dict[str, Any],
    ) -> None:
        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings={"UserName": self.USERNAME},
            protected_settings=protected,
        )

    @TestCaseMetadata(
        description="Create/update an enabled administrator and enable RDP/firewall.",
        priority=2,
        maturity="preview",
    )
    def verify_account_and_rdp_configuration(
        self, node: Node, variables: Dict[str, Any]
    ) -> None:
        first_password = self._password()
        second_password = self._password()
        for password, expiring in ((first_password, False), (second_password, True)):
            self._apply(
                node,
                variables,
                {"Password": password, "ExpirePassword": expiring},
            )
            username = self.USERNAME
            run_windows_powershell(
                node,
                "$ErrorActionPreference = 'Stop'\n"
                f"$user = Get-LocalUser -Name '{username}'\n"
                "if (-not $user.Enabled) { throw 'VMAccess user is disabled' }\n"
                "if (-not (Get-LocalGroupMember -Group 'Administrators' | "
                f"Where-Object {{ $_.Name -like '*\\{username}' }})) {{ "
                "throw 'VMAccess user is not an administrator' }\n"
                f"$expectExpiration = ${str(expiring).lower()}\n"
                "$hasExpiration = $null -ne $user.PasswordExpires\n"
                "if ($hasExpiration -ne $expectExpiration) { "
                "throw 'Unexpected VMAccess password expiration policy' }\n"
                "$rdpKey = 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\"
                "Terminal Server'\n"
                "$rdp = (Get-ItemProperty $rdpKey).fDenyTSConnections\n"
                "if ($rdp -ne 0) { throw 'Remote Desktop was not enabled' }\n"
                "$rules = Get-NetFirewallRule -DisplayGroup 'Remote Desktop' "
                "-ErrorAction Stop\n"
                "if (-not ($rules | Where-Object Enabled -eq 'True')) { "
                "throw 'Remote Desktop firewall rules are disabled' }\n",
            )

    @TestCaseMetadata(
        description="Reject a named account without a protected password.",
        priority=3,
        maturity="preview",
    )
    def verify_missing_password_fails(
        self, node: Node, variables: Dict[str, Any]
    ) -> None:
        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings={"UserName": "lisa-vmaccess-missing"},
            protected_settings={},
            assert_exception=HttpResponseError,
        )
        remove_windows_test_user(node, "lisa-vmaccess-missing")
