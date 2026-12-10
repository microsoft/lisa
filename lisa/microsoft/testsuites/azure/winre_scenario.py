# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from typing import Any, Dict, Optional, cast

from azure.core.exceptions import AzureError
from azure.mgmt.compute.models import VirtualMachine
from azure.mgmt.resource.resources import ResourceManagementClient

from lisa import Environment, Logger, Node
from lisa.microsoft.testsuites.azure.winre_artifacts import (
    CORRECTED_REMEDIATION,
    DEFAULT_ARTIFACT_CONFIGURATION,
    NON_CORRECTING_REMEDIATION,
    WinREArtifactConfiguration,
)
from lisa.microsoft.testsuites.azure.winre_context import log_event
from lisa.microsoft.testsuites.azure.winre_scripts import remediation_script
from lisa.microsoft.testsuites.azure.winre_vm import (
    _attach_artifact_managed_identity,
    _in_recovery,
    _install_bugchecker,
    _prepare_bugchecker,
    _raise_azure_operation_failure,
    _submit_recovery_run_command,
    _submit_restart,
    _validate_winre_configuration,
    _verify_recovery_profile,
    _wait_for,
    _wait_for_extension_ready,
    _wait_for_non_correcting_remediation,
    _wait_for_recovery,
    _wait_for_vm_provisioning,
)
from lisa.sut_orchestrator.azure.common import (
    get_compute_client,
    get_node_context,
    get_resource_management_client,
)
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.util import LisaException, SkippedException


class WinREScenario:
    def __init__(
        self,
        node: Node,
        environment: Environment,
        log: Logger,
        artifact_configuration: WinREArtifactConfiguration = (
            DEFAULT_ARTIFACT_CONFIGURATION
        ),
    ) -> None:
        self.node = node
        self.log = log
        self.artifact_configuration = artifact_configuration
        self.platform = cast(AzurePlatform, environment.platform)
        context = get_node_context(node)
        self.group = context.resource_group_name
        self.vm_name = context.vm_name
        if not self.group or not self.vm_name:
            raise SkippedException("Inconclusive: LISA VM identity is unavailable.")

        self.compute = get_compute_client(self.platform).virtual_machines
        self.machine: Optional[VirtualMachine] = None
        self.arm: Optional[ResourceManagementClient] = None
        self.urls: Dict[str, str] = {}

    def __enter__(self) -> "WinREScenario":
        return self

    def __exit__(self, *args: Any) -> None:
        pass

    def resolve_and_validate_target(self) -> None:
        log_event(
            self.log,
            "case_start",
            resource_group=self.group,
            subscription=self.platform.subscription_id,
            test_case="Runtime_WinRE_Support_Validation_Test",
            vm=self.vm_name,
        )
        self.log.info(
            f"WinRE target selected: subscription={self.platform.subscription_id}, "
            f"resourceGroup={self.group}, vm={self.vm_name}."
        )

        machine = cast(
            VirtualMachine,
            _wait_for_vm_provisioning(
                self.compute,
                self.group,
                self.vm_name,
                self.log,
            ),
        )
        if not machine.location:
            raise SkippedException("Inconclusive: LISA VM location is unavailable.")
        self.machine = machine

        image_reference = (
            machine.storage_profile and machine.storage_profile.image_reference
        )
        image_id = image_reference.id if image_reference else "marketplace-or-unknown"
        hardware = machine.hardware_profile
        self.log.info(
            f"Resolved LISA VM: id={machine.id}, location={machine.location}, "
            f"vmSize={hardware.vm_size if hardware else 'unknown'}, "
            f"imageId={image_id}."
        )
        log_event(
            self.log,
            "target_resolved",
            image_id=image_id,
            location=machine.location,
            resource_group=self.group,
            vm=self.vm_name,
            vm_size=hardware.vm_size if hardware else "unknown",
        )

    def validate_winre_configuration(self) -> None:
        _verify_recovery_profile(
            self.platform,
            self.group,
            self.vm_name,
            self.log,
        )
        log_event(
            self.log,
            "profile_validation_complete",
            resource_group=self.group,
            vm=self.vm_name,
        )
        self.log.info(
            "Waiting for the Windows Recovery Extension before installing BugChecker."
        )
        _wait_for_extension_ready(
            self.compute,
            self.group,
            self.vm_name,
            self.log,
        )
        self.log.info("Windows Recovery Extension and VM Agent are ready.")
        log_event(
            self.log,
            "recovery_extension_ready",
            resource_group=self.group,
            vm=self.vm_name,
        )
        winre_location = _validate_winre_configuration(
            self.compute,
            self.group,
            self.vm_name,
            self.log,
        )
        log_event(
            self.log,
            "winre_configuration_ready",
            location=winre_location,
            resource_group=self.group,
            vm=self.vm_name,
        )

    def prepare_artifacts(self) -> None:
        self.node.mark_dirty()
        log_event(
            self.log,
            "environment_marked_dirty",
            resource_group=self.group,
            vm=self.vm_name,
        )
        try:
            _attach_artifact_managed_identity(
                self.compute,
                self.group,
                self.vm_name,
                self.artifact_configuration.managed_identity_resource_id,
                self.log,
            )
        except (AzureError, LisaException, ValueError) as error:
            raise SkippedException(
                "Inconclusive: the WinRE artifact managed identity could not be "
                "attached to the VM."
            ) from error
        self.urls = self.artifact_configuration.get_urls()
        log_event(
            self.log,
            "artifact_managed_identity_ready",
            artifact_count=len(self.urls),
            managed_identity_client_id=(
                self.artifact_configuration.managed_identity_client_id
            ),
        )
        self.arm = get_resource_management_client(
            self.platform.credential,
            self.platform.subscription_id,
            self.platform.cloud,
        )

    def install_bugchecker(self) -> None:
        assert self.machine and self.machine.location and self.arm
        _prepare_bugchecker(
            self.compute,
            self.group,
            self.vm_name,
            self.log,
        )
        log_event(
            self.log,
            "test_signing_ready",
            resource_group=self.group,
            vm=self.vm_name,
        )
        log_event(
            self.log,
            "artifact_urls_ready",
            artifact_count=len(self.urls),
        )
        self.log.info(
            "WinRE artifact URLs are ready; beginning BugChecker installation."
        )
        try:
            _install_bugchecker(
                self.arm,
                self.group,
                self.vm_name,
                self.machine.location,
                self.urls,
                self.artifact_configuration.managed_identity_client_id,
                self.log,
            )
        except SkippedException:
            raise
        except (AzureError, LisaException, OSError, RuntimeError, ValueError) as error:
            raise SkippedException(
                "Inconclusive: BugChecker could not be installed by the Custom "
                "Script Extension."
            ) from error
        log_event(
            self.log,
            "bugchecker_installed",
            resource_group=self.group,
            vm=self.vm_name,
        )
        self.log.info(
            f"BugChecker installed on {self.group}/{self.vm_name}; requesting the "
            "Cirrus VM-flow restart without waiting for its poller."
        )

    def enter_winre(self) -> None:
        restart = _submit_restart(
            self.compute,
            self.group,
            self.vm_name,
            self.log,
        )
        _wait_for(
            self.compute,
            self.group,
            self.vm_name,
            "WinRE entry",
            _in_recovery,
            1800,
            self.log,
            fail_on_timeout=restart is not None,
        )
        log_event(
            self.log,
            "winre_entered",
            resource_group=self.group,
            vm=self.vm_name,
        )
        self.log.info("VM entered WinRE; submitting non-correcting remediation.")

    def run_non_correcting_remediation(self) -> None:
        assert self.machine and self.machine.location and self.arm
        _submit_recovery_run_command(
            self.arm,
            self.group,
            self.vm_name,
            self.machine.location,
            "winReNonCorrectingRemediation",
            remediation_script(
                self.urls[NON_CORRECTING_REMEDIATION],
                NON_CORRECTING_REMEDIATION,
                self.artifact_configuration.managed_identity_client_id,
            ),
            NON_CORRECTING_REMEDIATION,
            self.log,
        )
        _wait_for_non_correcting_remediation(
            self.compute,
            self.group,
            self.vm_name,
            NON_CORRECTING_REMEDIATION,
            self.log,
        )
        log_event(
            self.log,
            "non_correcting_remediation_complete",
            remediation=NON_CORRECTING_REMEDIATION,
        )
        self.log.info(
            "Non-correcting remediation executed and VM remained in WinRE; "
            "submitting corrective remediation."
        )

    def run_corrective_remediation_and_verify_return(self) -> None:
        assert self.machine and self.machine.location and self.arm
        _submit_recovery_run_command(
            self.arm,
            self.group,
            self.vm_name,
            self.machine.location,
            "winReCorrectedRemediation",
            remediation_script(
                self.urls[CORRECTED_REMEDIATION],
                CORRECTED_REMEDIATION,
                self.artifact_configuration.managed_identity_client_id,
            ),
            CORRECTED_REMEDIATION,
            self.log,
        )
        _wait_for_recovery(
            self.compute,
            self.group,
            self.vm_name,
            CORRECTED_REMEDIATION,
            self.log,
        )
        log_event(
            self.log,
            "case_complete",
            corrective_remediation=CORRECTED_REMEDIATION,
            result="passed",
            test_case="Runtime_WinRE_Support_Validation_Test",
        )
        self.log.info(
            "Runtime_WinRE_Support_Validation_Test completed: the VM returned "
            "to Windows with the corrective remediation confirmed."
        )

    def raise_azure_operation_failure(self, error: Exception) -> None:
        _raise_azure_operation_failure(error, self.log)
