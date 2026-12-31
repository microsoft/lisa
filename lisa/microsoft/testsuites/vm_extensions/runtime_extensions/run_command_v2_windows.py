# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import uuid
from typing import Any, Dict, Optional

from azure.core.exceptions import HttpResponseError
from microsoft.testsuites.vm_extensions.runtime_extensions.windows_common import (
    assert_windows_file_content,
    create_windows_test_user,
    extension_status,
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
    description="Windows Managed Run Command (RunCommandHandlerWindows) E2E tests.",
    tags=["VM_Extension", "RunCommandHandlerWindows"],
    reuse_deployed_environment=True,
    requirement=simple_requirement(
        environment_status=EnvironmentStatus.Deployed,
        remote_connection_required=False,
        supported_features=[AzureExtension],
        supported_platform_type=[AZURE],
        supported_os=[Windows],
    ),
)
class RunCommandV2WindowsTests(VmExtensionTestBase):  # type: ignore[misc]
    PUBLISHER = "Microsoft.CPlat.Core"
    EXTENSION_TYPE = "RunCommandHandlerWindows"
    EXTENSION_KEY = "run_command_v2_windows"
    DEFAULT_VERSION = "2.0"
    SUPPORTS_DELETE = False
    ROOT = r"C:\ProgramData\LISA\RunCommandV2"
    USERNAME = "lisa-rcv2-user"

    def before_case(self, node: Node, **kwargs: Any) -> None:
        wait_for_windows_guest_agent(node)

    def after_case(self, node: Node, **kwargs: Any) -> None:
        pass

    def _inline(
        self,
        node: Node,
        variables: Dict[str, Any],
        script: str,
        **options: Any,
    ) -> None:
        settings: Dict[str, Any] = {
            "source": {
                "commandId": "RunPowerShellScript",
                "script": (
                    f"New-Item -ItemType Directory -Force -Path '{self.ROOT}' "
                    "| Out-Null; " + script
                ),
            },
            **options,
        }
        self._create_and_verify_extension_run(
            node=node, variables=variables, settings=settings
        )

    def _expect_failure(
        self,
        node: Node,
        variables: Dict[str, Any],
        settings: Dict[str, Any],
        protected_settings: Optional[Dict[str, Any]] = None,
        contains: str = "",
    ) -> None:
        try:
            self._install(
                node,
                variables,
                settings=settings,
                protected_settings=protected_settings,
            )
        except HttpResponseError as error:
            if contains:
                assert contains.casefold() in str(error).casefold()
            return
        state, status = extension_status(
            node.features[AzureExtension], self.extension_name
        )
        assert state.casefold() == "failed" or "/failed" in status.casefold(), status
        if contains:
            assert contains.casefold() in status.casefold(), status

    @TestCaseMetadata(
        description="Inline, built-in command, and public/protected parameter paths.",
        priority=2,
        maturity="preview",
    )
    def verify_inline_parameter_and_command_id_paths(
        self, node: Node, variables: Dict[str, Any]
    ) -> None:
        marker = rf"{self.ROOT}\inline.txt"
        self._inline(
            node,
            variables,
            f"Set-Content -LiteralPath '{marker}' -Value ([Environment]::UserName)",
        )
        run_windows_powershell(
            node,
            f"if (-not (Test-Path -LiteralPath '{marker}')) {{ "
            "throw 'Missing inline marker' }",
        )

        parameter_marker = rf"{self.ROOT}\parameter.txt"
        public_value = uuid.uuid4().hex
        protected_value = uuid.uuid4().hex
        settings = {
            "source": {
                "commandId": "RunPowerShellScript",
                "script": (
                    "param([string]$PublicValue, [string]$ProtectedValue)\n"
                    f"New-Item -ItemType Directory -Force -Path '{self.ROOT}' "
                    "| Out-Null\n"
                    f"Set-Content -LiteralPath '{parameter_marker}' "
                    "-Value ($PublicValue + ':' + $ProtectedValue)"
                ),
            },
            "parameters": [{"name": "PublicValue", "value": public_value}],
        }
        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            protected_settings={
                "protectedParameters": [
                    {"name": "ProtectedValue", "value": protected_value}
                ]
            },
        )
        assert_windows_file_content(
            node, parameter_marker, f"{public_value}:{protected_value}"
        )

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings={"source": {"commandId": "ipconfig"}},
        )

    @TestCaseMetadata(
        description="Synchronous, asynchronous, service, and timeout execution paths.",
        priority=2,
        maturity="preview",
    )
    def verify_execution_modes_and_timeout(
        self, node: Node, variables: Dict[str, Any]
    ) -> None:
        async_marker = rf"{self.ROOT}\async.txt"
        self._inline(
            node,
            variables,
            f"Start-Sleep -Seconds 2; Set-Content -LiteralPath '{async_marker}' async",
            asyncExecution=True,
        )
        run_windows_powershell(
            node,
            "$ErrorActionPreference = 'Stop'; for ($i=0; $i -lt 30; $i++) { "
            f"if (Test-Path -LiteralPath '{async_marker}') {{ exit 0 }}; "
            "Start-Sleep -Seconds 1 }; throw 'Async execution did not finish'",
            timeout=45,
        )

        service_marker = rf"{self.ROOT}\service.txt"
        self._inline(
            node,
            variables,
            f"Set-Content -LiteralPath '{service_marker}' service",
            installAsService=True,
            timeoutInSeconds=60,
        )
        assert_windows_file_content(node, service_marker, "service")

        timeout_marker = rf"{self.ROOT}\timeout.txt"
        self._inline(
            node,
            variables,
            f"Start-Sleep -Seconds 5; Set-Content -LiteralPath '{timeout_marker}' late",
            timeoutInSeconds=1,
        )
        run_windows_powershell(
            node,
            f"if (Test-Path -LiteralPath '{timeout_marker}') {{ "
            "throw 'Timed-out script completed' }",
        )

    @TestCaseMetadata(
        description="Nonzero output policies and recovery.",
        priority=3,
        maturity="preview",
    )
    def verify_failure_policy_and_recovery(
        self, node: Node, variables: Dict[str, Any]
    ) -> None:
        completed = rf"{self.ROOT}\nonfatal.txt"
        self._inline(
            node,
            variables,
            (
                f"Set-Content -LiteralPath '{completed}' complete; "
                "Write-Output 'rcv2-stdout'; "
                "[Console]::Error.WriteLine('rcv2-stderr'); "
                "exit 23"
            ),
            treatFailureAsDeploymentFailure=False,
        )
        assert_windows_file_content(node, completed, "complete")

        failing_settings = {
            "source": {
                "commandId": "RunPowerShellScript",
                "script": "Write-Error 'expected failure'; exit 23",
            },
            "treatFailureAsDeploymentFailure": True,
        }
        self._expect_failure(
            node, variables, failing_settings, contains="expected failure"
        )

        recovered = rf"{self.ROOT}\recovered.txt"
        self._inline(node, variables, f"Set-Content -LiteralPath '{recovered}' ok")
        assert_windows_file_content(node, recovered, "ok")

    @TestCaseMetadata(
        description="Run as a valid local account and reject invalid credentials.",
        priority=3,
        maturity="preview",
    )
    def verify_run_as_user(self, node: Node, variables: Dict[str, Any]) -> None:
        password = "A1!" + uuid.uuid4().hex
        create_windows_test_user(node, self.USERNAME, password)
        marker = rf"{self.ROOT}\run-as.txt"
        run_as_settings = {
            "source": {
                "commandId": "RunPowerShellScript",
                "script": (
                    f"New-Item -ItemType Directory -Force -Path '{self.ROOT}' "
                    "| Out-Null; Set-Content -LiteralPath "
                    f"'{marker}' -Value ([Environment]::UserName)"
                ),
            },
            "runAsUser": self.USERNAME,
        }
        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=run_as_settings,
            protected_settings={"runAsPassword": password},
        )
        assert_windows_file_content(node, marker, self.USERNAME)

        run_as_settings["runAsUser"] = self.USERNAME + "-invalid"
        self._expect_failure(
            node,
            variables,
            run_as_settings,
            protected_settings={"runAsPassword": password},
        )
