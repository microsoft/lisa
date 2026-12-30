# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import base64
import secrets
import uuid
from typing import Any, Dict

from assertpy import assert_that
from microsoft.testsuites.vm_extensions.vm_extension_base import VmExtensionTestBase

from lisa import Logger, Node, TestCaseMetadata, TestSuiteMetadata, simple_requirement
from lisa.environment import Environment
from lisa.operating_system import Windows
from lisa.secret import add_secret
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform, AzurePlatformSchema
from lisa.util import LisaException, SkippedException

_ADMINISTRATORS_SID = "S-1-5-32-544"


def _run_powershell(node: Node, script: str, *passwords: str) -> str:
    script = f"$ErrorActionPreference = 'Stop'; {script}"
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    process = node.execute_async(
        f"powershell.exe -NoProfile -NonInteractive -EncodedCommand {encoded}"
    )
    if passwords:
        # Keep passwords out of the command line and process logs.
        process.input("\n".join(passwords) + "\n", is_log_input=False)
    return process.wait_result(timeout=60, expected_exit_code=0).stdout.strip()


def _check_local_admin(
    node: Node, username: str, password: str, previous_password: str = ""
) -> str:
    return _run_powershell(
        node,
        "$password = [Console]::ReadLine(); "
        "$previousPassword = [Console]::ReadLine(); "
        "if (-not $password -or $null -eq $previousPassword) "
        "{ throw 'Credential input was incomplete' }; "
        f"$user = Get-LocalUser -Name '{username}'; "
        f"$members = Get-LocalGroupMember -SID '{_ADMINISTRATORS_SID}'; "
        "if (-not $user.Enabled -or $user.SID -notin $members.SID) "
        "{ throw 'The test account is not an enabled local administrator' }; "
        "Add-Type -AssemblyName System.DirectoryServices.AccountManagement; "
        "$context = [System.DirectoryServices.AccountManagement.PrincipalContext]"
        "::new('Machine', $env:COMPUTERNAME); "
        "try { "
        "if (-not $context.ValidateCredentials($user.Name, $password)) "
        "{ throw 'The expected password was rejected' }; "
        "if ($previousPassword -and "
        "$context.ValidateCredentials($user.Name, $previousPassword)) "
        "{ throw 'The old password was accepted after reset' } "
        "} finally { $context.Dispose() }; "
        "$user.SID.Value",
        password,
        previous_password,
    )


@TestSuiteMetadata(
    area="vm_extension",
    category="functional",
    description="Validates the Microsoft.Compute.VMAccessAgent Windows VM extension.",
    tags=["VM_Extension", "microsoft.compute.vmaccessagent"],
    requirement=simple_requirement(
        supported_features=[AzureExtension],
        supported_platform_type=[AZURE],
        supported_os=[Windows],
    ),
)
class VMAccessWindowsTests(VmExtensionTestBase):  # type: ignore[misc]
    PUBLISHER = "Microsoft.Compute"
    EXTENSION_TYPE = "VMAccessAgent"
    EXTENSION_KEY = "vmaccess_windows"

    @TestCaseMetadata(
        description="""
        Reset the password of a temporary local administrator using the explicit
        VMAccessAgent candidate. Verify provisioning, the installed handler
        version for a full candidate, and VM reachability. Verify the same
        local administrator accepts the new password and rejects the old one.

        Requires 'extension_version' or 'vmaccess_windows_version'. Skips
        existing VMs, domain controllers, and existing VMAccessAgent handlers.
        Removes the extension and test account. The node is not reused because
        VMAccess can also change RDP settings; RDP connectivity is not tested.
        """,
        priority=5,
        tags=["microsoft.compute.vmaccessagent"],
        maturity="preview",
        use_new_environment=True,
    )
    def microsoft_compute_vmaccessagent_boot_validation_test(
        self,
        log: Logger,
        node: Node,
        environment: Environment,
        variables: Dict[str, Any],
    ) -> None:
        platform = environment.platform
        assert isinstance(platform, AzurePlatform)
        runbook = platform.runbook.get_extended_runbook(AzurePlatformSchema)
        if not runbook.deploy or runbook.dry_run:
            raise SkippedException("VMAccessAgent requires a LISA-deployed test VM.")
        if node.os.information.version.major < 10:
            raise SkippedException(
                "VMAccessAgent validation requires Windows Server 2016, "
                "Windows 10, or later."
            )

        case_variables = {
            **variables,
            "extension_publisher": self.PUBLISHER,
            "extension_type": self.EXTENSION_TYPE,
        }
        version = self._get_version(case_variables, use_default=False)
        extension = node.features[AzureExtension]
        try:
            extension.normalize_type_handler_version(version)
        except LisaException as error:
            raise SkippedException(str(error)) from error
        for existing in extension.list_all():
            if (existing.publisher or "").casefold() == self.PUBLISHER.casefold() and (
                existing.type_properties_type or ""
            ).casefold() == self.EXTENSION_TYPE.casefold():
                raise SkippedException(
                    f"VMAccessAgent is already installed as '{existing.name}'."
                )

        if _run_powershell(
            node, "(Get-CimInstance Win32_ComputerSystem).DomainRole"
        ) in ("4", "5"):
            raise SkippedException("VMAccessAgent does not support domain controllers.")

        username = f"lisava{uuid.uuid4().hex[:12]}"
        select_user = f"Get-LocalUser | Where-Object Name -eq '{username}'"
        if _run_powershell(node, f"{select_user} | Select-Object -ExpandProperty SID"):
            raise SkippedException(
                "The generated VMAccess test account already exists."
            )

        old_password, new_password = (f"Aa1!{secrets.token_hex(16)}" for _ in range(2))
        add_secret(old_password)
        add_secret(new_password)
        node.mark_dirty()
        try:
            _run_powershell(
                node,
                "$password = ConvertTo-SecureString ([Console]::ReadLine()) "
                "-AsPlainText -Force; "
                f"$user = New-LocalUser -Name '{username}' -Password $password; "
                f"Add-LocalGroupMember -SID '{_ADMINISTRATORS_SID}' -Member $user",
                old_password,
            )
            original_sid = _check_local_admin(node, username, old_password)
            assert_that(original_sid).starts_with("S-1-")

            def verify_reset(guest: Node) -> None:
                updated_sid = _check_local_admin(
                    guest, username, new_password, old_password
                )
                assert_that(updated_sid).described_as(
                    "VMAccessAgent must reset the existing account, not replace it"
                ).is_equal_to(original_sid)

            self._boot_validation(
                node=node,
                log=log,
                variables=case_variables,
                settings={"username": username},
                protected_settings={"password": new_password},
                post_provision=verify_reset,
            )
        finally:
            _run_powershell(node, f"{select_user} | Remove-LocalUser")
