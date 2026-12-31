# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import re
from typing import Any, Dict

from assertpy import assert_that
from azure.core.exceptions import HttpResponseError

from lisa import (
    Environment,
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
    get_compute_client,
    get_node_context,
    wait_operation,
)
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.util import SkippedException

_PUBLISHER = "Microsoft.CPlat.Core"
_EXTENSION_TYPE = "WindowsPatchExtension"
_TAG = "microsoft.cplat.core.windowspatchextension"
_UNSUPPORTED_IMAGE = "The selected VM image is not supported"


@TestSuiteMetadata(
    area="vm_extension",
    category="functional",
    description="Tests Microsoft.CPlat.Core.WindowsPatchExtension through Azure "
    "patch APIs.",
    tags=["VM_Extension"],
    requirement=simple_requirement(
        supported_features=[AzureExtension],
        supported_platform_type=[AZURE],
        supported_os=[Windows],
    ),
)
class WindowsPatchExtensionBVT(TestSuite):
    INSTALL_TIMEOUT = 9000  # Install allows up to two hours plus a reboot.

    @TestCaseMetadata(
        description="""
        Skips when the Windows Azure Guest Agent is not running. Checks for
        updates through the Azure assess-patches API, which makes Azure install
        Microsoft.CPlat.Core.WindowsPatchExtension. Verifies the assessment
        succeeds and the handler is installed under C:\\Packages\\Plugins.
        Azure does not list this handler as a VM extension resource.
        """,
        priority=1,
        timeout=900,
        tags=[_TAG],
    )
    def verify_windows_vm_assess_patches(
        self, node: Node, environment: Environment, log: Logger
    ) -> None:
        self._assess(node, environment, log)

    @TestCaseMetadata(
        description="""
        Skips when the Windows Azure Guest Agent is not running. Checks for
        updates, then installs Critical and Security updates through
        the Azure install-patches API, allowing Azure to restart the VM when an
        update requires it. Verifies the installation succeeds with no failed
        updates.
        """,
        priority=3,
        # INSTALL_TIMEOUT plus 30 minutes; a literal keeps docs generation working.
        timeout=10800,
    )
    def verify_windows_vm_install_patches(
        self, node: Node, environment: Environment, log: Logger
    ) -> None:
        self._assess(node, environment, log)
        node.mark_dirty()
        compute_client, resource_group_name, vm_name = _get_vm(node, environment)
        result = _run_patch_operation(
            lambda: compute_client.virtual_machines.begin_install_patches(
                resource_group_name=resource_group_name,
                vm_name=vm_name,
                install_patches_input={
                    "maximumDuration": "PT2H",
                    "rebootSetting": "IfRequired",
                    "windowsParameters": {
                        "classificationsToInclude": ["Critical", "Security"],
                    },
                },
            ),
            self.INSTALL_TIMEOUT,
            node,
        )
        log.debug(f"install_patches result: {result}")
        assert_that(result.get("status")).described_as(
            f"Expected install patches to succeed. Result: {result}"
        ).is_equal_to("Succeeded")
        assert_that(result.get("failed_patch_count", 0)).described_as(
            "Expected no updates to fail during installation"
        ).is_equal_to(0)

    def _assess(self, node: Node, environment: Environment, log: Logger) -> None:
        _verify_guest_agent_running(node)
        compute_client, resource_group_name, vm_name = _get_vm(node, environment)
        result = _run_patch_operation(
            lambda: compute_client.virtual_machines.begin_assess_patches(
                resource_group_name=resource_group_name, vm_name=vm_name
            ),
            600,
            node,
        )
        log.debug(f"assess_patches result: {result}")
        assert_that(result.get("status")).described_as(
            f"Expected assess patches to succeed. Result: {result}"
        ).is_equal_to("Succeeded")
        self._verify_handler_installed(node, log)

    def _verify_handler_installed(self, node: Node, log: Logger) -> None:
        # Azure installs this handler for patch operations without listing it
        # as a VM extension resource, so check the guest plugin directory.
        result = node.execute(
            "powershell.exe -NoProfile -NonInteractive -Command "
            f'"Get-ChildItem C:\\Packages\\Plugins\\{_PUBLISHER}.{_EXTENSION_TYPE} '
            "-Directory -ErrorAction SilentlyContinue "
            '| Select-Object -ExpandProperty Name"',
            timeout=60,
        )
        versions = [
            line.strip()
            for line in result.stdout.splitlines()
            if re.fullmatch(r"\d+(\.\d+)+", line.strip())
        ]
        assert_that(versions).described_as(
            f"Expected {_PUBLISHER}.{_EXTENSION_TYPE} to be installed under "
            "C:\\Packages\\Plugins after assess patches"
        ).is_not_empty()
        log.info(f"{_EXTENSION_TYPE} handler versions installed: {versions}")


def _verify_guest_agent_running(node: Node) -> None:
    status = node.execute(
        "powershell.exe -NoProfile -NonInteractive -Command "
        '"(Get-Service -Name WindowsAzureGuestAgent -ErrorAction '
        'SilentlyContinue).Status"',
        timeout=60,
        expected_exit_code=0,
        expected_exit_code_failure_message="Failed to query WindowsAzureGuestAgent",
    ).stdout.strip()
    if status != "Running":
        raise SkippedException(
            f"{_EXTENSION_TYPE} requires the Windows Azure Guest Agent, but the "
            f"WindowsAzureGuestAgent service status is '{status or 'not found'}'."
        )


def _get_vm(node: Node, environment: Environment) -> Any:
    platform = environment.platform
    assert isinstance(platform, AzurePlatform), "platform must be AzurePlatform"
    node_context = get_node_context(node)
    return (
        get_compute_client(platform),
        node_context.resource_group_name,
        node_context.vm_name,
    )


def _run_patch_operation(start: Any, timeout: int, node: Node) -> Dict[str, Any]:
    try:
        result = wait_operation(start(), timeout)
    except HttpResponseError as error:
        if _UNSUPPORTED_IMAGE in str(error):
            raise SkippedException(
                f"{_EXTENSION_TYPE} does not support this image: {node.os.name}"
            ) from error
        raise
    assert result, "Azure patch operation returned no result"
    return dict(result)
