# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import secrets
import uuid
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
from lisa.secret import add_secret
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform, AzurePlatformSchema
from lisa.util import SkippedException


@TestSuiteMetadata(
    area="vm_extension",
    category="functional",
    description="Boot validation for the Windows VMAccessAgent VM extension.",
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
        Installs the requested VMAccessAgent with a new random username and
        password, which the extension creates as a local administrator.
        Verifies provisioning, the installed handler version for a full
        candidate, and VM reachability before removing the extension.

        Set 'extension_version' or 'vmaccess_windows_version' (for example,
        '2.4'). Uses a new Windows VM without an existing matching handler.
        Does not test password reset, RDP connectivity, or domain controllers.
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
                    f"VMAccessAgent is already installed as '{existing.name}'."
                )

        password = f"Aa1!{secrets.token_hex(16)}"
        add_secret(password)
        self._boot_validation(
            node=node,
            log=log,
            variables=case_variables,
            settings={"username": f"lisava{uuid.uuid4().hex[:12]}"},
            protected_settings={"password": password},
            mark_dirty_before_install=True,
        )
