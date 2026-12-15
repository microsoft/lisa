# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from typing import Any, Dict

from azure.core.exceptions import (
    HttpResponseError,
    ServiceRequestError,
    ServiceResponseError,
)

from lisa import (
    Environment,
    Logger,
    Node,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    search_space,
    simple_requirement,
)
from lisa.environment import EnvironmentStatus
from lisa.features.security_profile import SecurityProfileSettings, SecurityProfileType
from lisa.microsoft.testsuites.azure.winre_artifact_configuration import (
    WinREArtifactConfiguration,
)
from lisa.microsoft.testsuites.azure.winre_validation_scenario import (
    WinREValidationScenario,
)
from lisa.operating_system import Windows
from lisa.sut_orchestrator import AZURE
from lisa.util import LisaTimeoutException, SkippedException


def _required_runbook_variable(variables: Dict[str, Any], name: str) -> str:
    value = variables.get(name)
    if not isinstance(value, str) or not value.strip():
        raise SkippedException(
            f"Inconclusive: required runbook variable '{name}' is missing."
        )
    return value.strip()


@TestSuiteMetadata(
    area="recovery",
    category="functional",
    description="Validate Windows Recovery on the LISA-created candidate VM.",
    requirement=simple_requirement(
        supported_platform_type=[AZURE],
        supported_os=[Windows],
        supported_features=[
            SecurityProfileSettings(
                security_profile=search_space.SetSpace(
                    True,
                    [
                        SecurityProfileType.Standard,
                        SecurityProfileType.TrustedLaunchNoSecureBoot,
                    ],
                ),
                encrypt_disk=search_space.SetSpace(True, [False]),
            )
        ],
        environment_status=EnvironmentStatus.Deployed,
        remote_connection_required=False,
    ),
)
class WinREValidation(TestSuite):
    def before_case(self, log: Logger, **kwargs: Any) -> None:
        variables: Dict[str, Any] = kwargs["variables"]
        self._artifact_configuration = WinREArtifactConfiguration(
            account_url=_required_runbook_variable(
                variables,
                "storage_account_url",
            ),
            managed_identity_resource_id=_required_runbook_variable(
                variables,
                "managed_identity_resource_id",
            ),
            managed_identity_client_id=_required_runbook_variable(
                variables,
                "managed_identity_client_id",
            ),
        )
        log.info("Loaded WinRE artifact configuration from runbook variables.")

    @TestCaseMetadata(
        description="Install BugChecker, enter WinRE, execute a non-correcting "
        "and corrective remediation, and verify return to Windows on the "
        "same VM.",
        priority=5,
        maturity="preview",
        timeout=21600,
    )
    def verify_runtime_winre_support(
        self,
        node: Node,
        environment: Environment,
        log: Logger,
    ) -> None:
        log.info("Starting verify_runtime_winre_support.")
        with WinREValidationScenario(
            node,
            environment,
            log,
            artifact_configuration=self._artifact_configuration,
        ) as scenario:
            # Step 1: Resolve and validate the target VM.
            scenario.resolve_and_validate_target()

            # Step 2: Validate the Windows Recovery configuration.
            scenario.validate_winre_configuration()

            # Step 3: Download the required artifacts.
            scenario.prepare_artifacts()

            try:
                # Step 4: Prepare and install BugChecker.
                scenario.install_bugchecker()

                # Step 5: Restart the VM into WinRE.
                scenario.enter_winre()

                # Step 6: Run the non-correcting remediation.
                scenario.run_non_correcting_remediation()

                # Step 7: Run the corrective remediation and verify Windows.
                scenario.run_corrective_remediation_and_verify_return()
            except (
                HttpResponseError,
                ServiceRequestError,
                ServiceResponseError,
                LisaTimeoutException,
            ) as error:
                scenario.raise_azure_operation_failure(error)
