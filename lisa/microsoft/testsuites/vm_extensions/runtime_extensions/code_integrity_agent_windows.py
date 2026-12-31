# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from typing import Any, Dict

from microsoft.testsuites.vm_extensions.vm_extension_base import VmExtensionTestBase

from lisa import (
    Environment,
    Logger,
    Node,
    TestCaseMetadata,
    TestSuiteMetadata,
    simple_requirement,
)
from lisa.operating_system import Windows
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform, AzurePlatformSchema
from lisa.util import SkippedException


@TestSuiteMetadata(
    area="vm_extension",
    category="functional",
    description="Boot validation for the Windows Code Integrity Agent VM extension.",
    tags=[
        "VM_Extension",
        "microsoft.azure.security.windowscodeintegrity.codeintegrityagent",
    ],
    requirement=simple_requirement(
        supported_features=[AzureExtension],
        supported_platform_type=[AZURE],
        supported_os=[Windows],
    ),
)
class CodeIntegrityAgentWindowsTests(VmExtensionTestBase):  # type: ignore[misc]
    PUBLISHER = "Microsoft.Azure.Security.WindowsCodeIntegrity"
    EXTENSION_TYPE = "CodeIntegrityAgent"
    EXTENSION_KEY = "code_integrity_agent_windows"

    @TestCaseMetadata(
        description="""
        Installs the requested Code Integrity Agent with empty settings.
        Verifies provisioning, the installed handler version for a full
        candidate, and VM reachability before removing the extension.

        Set 'extension_version' or 'code_integrity_agent_windows_version'
        (for example, '1.0'). Uses a new Windows VM without an existing
        matching handler. Does not test policy enforcement or automatic upgrades.
        """,
        priority=5,
        tags=["microsoft.azure.security.windowscodeintegrity.codeintegrityagent"],
        maturity="preview",
        use_new_environment=True,
    )
    def microsoft_azure_security_windowscodeintegrity_codeintegrityagent_boot_validation_test(  # noqa: E501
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
            raise SkippedException(
                "CodeIntegrityAgent requires a LISA-deployed test VM."
            )

        case_variables = {
            **variables,
            "extension_publisher": self.PUBLISHER,
            "extension_type": self.EXTENSION_TYPE,
        }
        self._get_version(case_variables, use_default=False)
        for existing in node.features[AzureExtension].list_all():
            if (existing.publisher or "").casefold() == self.PUBLISHER.casefold() and (
                existing.type_properties_type or ""
            ).casefold() == self.EXTENSION_TYPE.casefold():
                raise SkippedException(
                    f"CodeIntegrityAgent is already installed as '{existing.name}'."
                )

        self._boot_validation(
            node=node,
            log=log,
            variables=case_variables,
            settings={},
            mark_dirty_before_install=True,
        )
