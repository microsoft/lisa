# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import uuid
from typing import Any, Dict

from assertpy import assert_that
from azure.core.exceptions import HttpResponseError
from microsoft.testsuites.vm_extensions.runtime_extensions.windows_common import (
    assert_windows_file_content,
    wait_for_windows_guest_agent,
)
from microsoft.testsuites.vm_extensions.vm_extension_base import VmExtensionTestBase

from lisa import Logger, Node, TestCaseMetadata, TestSuiteMetadata, simple_requirement
from lisa.environment import EnvironmentStatus
from lisa.operating_system import Windows
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.util import LisaException, SkippedException


@TestSuiteMetadata(
    area="vm_extension",
    category="functional",
    description="Windows action Run Command (Microsoft.CPlat.Core.RunCommandWindows).",
    tags=["VM_Extension", "RunCommandWindows"],
    reuse_deployed_environment=True,
    requirement=simple_requirement(
        environment_status=EnvironmentStatus.Deployed,
        remote_connection_required=False,
        supported_features=[AzureExtension],
        supported_platform_type=[AZURE],
        supported_os=[Windows],
    ),
)
class RunCommandWindowsTests(VmExtensionTestBase):  # type: ignore[misc]
    PUBLISHER = "Microsoft.CPlat.Core"
    EXTENSION_TYPE = "RunCommandWindows"
    EXTENSION_KEY = "run_command_windows"
    DEFAULT_VERSION = "1.1"
    ROOT = r"C:\ProgramData\LISA\RunCommandV1"

    def before_case(self, node: Node, **kwargs: Any) -> None:
        wait_for_windows_guest_agent(node)
        node.features[AzureExtension].delete(
            name=self.extension_name, ignore_not_found=True
        )

    def after_case(self, node: Node, **kwargs: Any) -> None:
        node.features[AzureExtension].delete(
            name=self.extension_name, ignore_not_found=True
        )

    def _prepare_root(self) -> str:
        return f"New-Item -ItemType Directory -Force -Path '{self.ROOT}' " "| Out-Null"

    @TestCaseMetadata(
        description="""
        Install the explicitly requested Windows action Run Command candidate,
        verify its execution and installed version, and remove it. The candidate
        version is read from 'extension_version' or
        'run_command_windows_version'; boot validation does not use
        DEFAULT_VERSION.
        """,
        priority=5,
        tags=["microsoft.cplat.core.runcommandwindows"],
        maturity="preview",
    )
    def microsoft_cplat_core_runcommandwindows_boot_validation_test(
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
                "script": [
                    self._prepare_root(),
                    f"Set-Content -LiteralPath '{marker}' -Value boot",
                ]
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
                    f"Expected RunCommandWindows {requested_version}, "
                    f"but Azure installed {installed_version}"
                ).is_true()
            log.info(f"Installed RunCommandWindows version: {installed_version}")
            assert_windows_file_content(node, marker, "boot")
        finally:
            self._uninstall(node)

    @TestCaseMetadata(
        description="Public/protected scripts and protected parameters execute.",
        priority=2,
        maturity="preview",
    )
    def verify_public_and_protected_scripts(
        self, node: Node, variables: Dict[str, Any]
    ) -> None:
        cases = (
            (
                {
                    "script": [
                        "$ErrorActionPreference = 'Stop'",
                        self._prepare_root(),
                        f"Set-Content -LiteralPath '{self.ROOT}\\public.txt' "
                        "-Value 'public'",
                    ]
                },
                {},
                rf"{self.ROOT}\public.txt",
                "public",
            ),
            (
                {},
                {
                    "script": [
                        "$ErrorActionPreference = 'Stop'",
                        self._prepare_root(),
                        f"Set-Content -LiteralPath '{self.ROOT}\\protected.txt' "
                        "-Value 'protected'",
                    ]
                },
                rf"{self.ROOT}\protected.txt",
                "protected",
            ),
            (
                {},
                {
                    "script": [
                        "param([string]$Value)",
                        self._prepare_root(),
                        f"Set-Content -LiteralPath '{self.ROOT}\\parameter.txt' "
                        "-Value $Value",
                    ],
                    "parameters": [{"name": "Value", "value": uuid.uuid4().hex}],
                },
                rf"{self.ROOT}\parameter.txt",
                "parameter",
            ),
        )
        for settings, protected, path, label in cases:
            self._create_and_verify_extension_run(
                node=node,
                variables=variables,
                settings=settings,
                protected_settings=protected,
            )
            expected = (
                protected["parameters"][0]["value"] if label == "parameter" else label
            )
            assert_windows_file_content(node, path, expected)

    @TestCaseMetadata(
        description="Repeat updates and reject a script in both settings objects.",
        priority=3,
        maturity="preview",
    )
    def verify_update_and_configuration_failure(
        self, node: Node, variables: Dict[str, Any]
    ) -> None:
        marker = rf"{self.ROOT}\counter.txt"
        script = [
            "$ErrorActionPreference = 'Stop'",
            self._prepare_root(),
            f"$p = '{marker}'",
            "$n = if (Test-Path $p) { [int](Get-Content $p) + 1 } else { 1 }",
            "Set-Content -LiteralPath $p -Value $n",
        ]
        for expected in ("1", "2"):
            self._create_and_verify_extension_run(
                node=node,
                variables=variables,
                settings={"script": script + [f"# {expected}"]},
            )
            assert_windows_file_content(node, marker, expected)

        both = {"script": ["Write-Output 'must fail'"]}
        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=both,
            protected_settings=both,
            assert_exception=HttpResponseError,
        )
