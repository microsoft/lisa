# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import json
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Optional, Tuple
from unittest.case import TestCase
from unittest.mock import Mock, call, patch

from assertpy import assert_that
from azure.core.exceptions import (
    HttpResponseError,
    ODataV4Format,
    ServiceRequestError,
    ServiceResponseError,
)
from azure.mgmt.compute.models import (
    InstanceViewStatus,
    ResourceIdentityType,
    VirtualMachineAgentInstanceView,
    VirtualMachineExtensionInstanceView,
    VirtualMachineInstanceView,
)
from msrestazure.azure_cloud import AZURE_PUBLIC_CLOUD

from lisa import schema
from lisa.environment import Environment
from lisa.microsoft.testsuites.azure import (
    winre_artifact_configuration,
    winre_guest_scripts,
    winre_operations_logging_helper,
    winre_operations_retry_helper,
    winre_validation_scenario,
    winre_vm_operations,
)
from lisa.sut_orchestrator.azure import common, platform_
from lisa.sut_orchestrator.azure.common import (
    AzureNodeSchema,
    AzureVmMarketplaceSchema,
    CommunityGalleryImageSchema,
    SharedImageGallerySchema,
)
from lisa.util import (
    KernelPanicException,
    LisaException,
    LisaTimeoutException,
    RootFsMountFailedException,
    SkippedException,
)
from lisa.util.logger import get_logger


class AzureWindowsRecoveryTestCase(TestCase):
    def test_windows_recovery_is_serialized_for_windows(self) -> None:
        runbook = common.AzureNodeSchema(is_linux=False, enable_windows_recovery=True)

        parameters = common.AzureNodeArmParameter.from_node_runbook(runbook)

        self.assertTrue(parameters.enable_windows_recovery)

    def test_windows_recovery_rejects_linux(self) -> None:
        runbook = common.AzureNodeSchema(is_linux=True, enable_windows_recovery=True)

        with self.assertRaisesRegex(
            LisaException,
            "enable_windows_recovery.*is_linux.*false",
        ):
            common.AzureNodeArmParameter.from_node_runbook(runbook)

    def test_arm_template_emits_windows_recovery_profile(self) -> None:
        template_path = Path(common.__file__).parent / "autogen_arm_template.json"
        template = json.loads(template_path.read_text(encoding="utf-8"))

        vm_resource = template["resources"]["nodes_vms"]
        recovery_profile = vm_resource["properties"]["recoveryProfile"]

        self.assertEqual("2026-04-01", vm_resource["apiVersion"])
        self.assertIn("enable_windows_recovery", recovery_profile)
        self.assertIn("enableWindowsRecovery", recovery_profile)

    def test_windows_recovery_rejects_secure_boot(self) -> None:
        platform = Mock()
        resource_client = Mock()
        resource_client.resources.get_by_id.return_value = SimpleNamespace(
            properties={
                "storageProfile": {"osDisk": {"osType": "Windows"}},
                "recoveryProfile": {"enableWindowsRecovery": True},
                "securityProfile": {
                    "securityType": "TrustedLaunch",
                    "uefiSettings": {"secureBootEnabled": True},
                },
            }
        )

        with patch.object(
            winre_vm_operations,
            "get_resource_management_client",
            return_value=resource_client,
        ):
            with self.assertRaisesRegex(SkippedException, "Secure Boot"):
                winre_vm_operations._verify_recovery_profile(
                    platform,
                    "test-rg",
                    "test-vm",
                    Mock(),
                )

    def test_windows_recovery_disabled_is_failure(self) -> None:
        platform = Mock()
        resource_client = Mock()
        resource_client.resources.get_by_id.return_value = SimpleNamespace(
            properties={
                "storageProfile": {"osDisk": {"osType": "Windows"}},
                "recoveryProfile": {"enableWindowsRecovery": False},
                "securityProfile": {},
            }
        )

        with patch.object(
            winre_vm_operations,
            "get_resource_management_client",
            return_value=resource_client,
        ):
            with self.assertRaisesRegex(LisaException, "enableWindowsRecovery=true"):
                winre_vm_operations._verify_recovery_profile(
                    platform,
                    "test-rg",
                    "test-vm",
                    Mock(),
                )

    def test_windows_recovery_profile_read_failure_is_inconclusive(self) -> None:
        platform = Mock()
        resource_client = Mock()
        error = HttpResponseError(message="Not found")
        error.status_code = 404
        resource_client.resources.get_by_id.side_effect = error

        with patch.object(
            winre_vm_operations,
            "get_resource_management_client",
            return_value=resource_client,
        ):
            with self.assertRaisesRegex(
                SkippedException, "did not return the VM recovery profile"
            ):
                winre_vm_operations._verify_recovery_profile(
                    platform,
                    "test-rg",
                    "test-vm",
                    Mock(),
                )


class WindowsRecoveryManagedIdentityHelperTestCase(TestCase):
    def test_attach_identity_preserves_existing_identities(self) -> None:
        existing_identity_id = "/subscriptions/test/userAssignedIdentities/existing"
        requested_identity_id = "/subscriptions/test/userAssignedIdentities/requested"
        cases = [
            (
                "no existing identity",
                None,
                "UserAssigned",
                {requested_identity_id},
            ),
            (
                "system assigned identity",
                SimpleNamespace(
                    type=ResourceIdentityType.SYSTEM_ASSIGNED,
                    user_assigned_identities=None,
                ),
                "SystemAssigned, UserAssigned",
                {requested_identity_id},
            ),
            (
                "user assigned identity",
                SimpleNamespace(
                    type=ResourceIdentityType.USER_ASSIGNED,
                    user_assigned_identities={existing_identity_id: Mock()},
                ),
                "UserAssigned",
                {existing_identity_id, requested_identity_id},
            ),
            (
                "system and user assigned identities",
                SimpleNamespace(
                    type=ResourceIdentityType.SYSTEM_ASSIGNED_USER_ASSIGNED,
                    user_assigned_identities={existing_identity_id: Mock()},
                ),
                "SystemAssigned, UserAssigned",
                {existing_identity_id, requested_identity_id},
            ),
        ]

        for name, existing_identity, expected_type, expected_ids in cases:
            with self.subTest(name=name):
                compute = Mock()
                compute.virtual_machines.get.return_value = SimpleNamespace(
                    identity=existing_identity,
                    etag="test-etag",
                )
                operation = compute.virtual_machines.begin_update.return_value

                with patch.object(winre_vm_operations, "wait_operation") as wait:
                    winre_vm_operations._attach_artifact_managed_identity(
                        compute.virtual_machines,
                        "test-rg",
                        "test-vm",
                        requested_identity_id,
                        Mock(),
                    )

                update = compute.virtual_machines.begin_update.call_args.args[2]
                identity = update["identity"]
                self.assertEqual(expected_type, identity["type"])
                self.assertEqual(
                    expected_ids,
                    set(identity["userAssignedIdentities"]),
                )
                self.assertTrue(
                    all(
                        value == {}
                        for value in identity["userAssignedIdentities"].values()
                    )
                )
                self.assertEqual(
                    {"if_match": "test-etag"},
                    compute.virtual_machines.begin_update.call_args.kwargs,
                )
                wait.assert_called_once_with(operation)


class WindowsRecoveryManagedIdentityArtifactTestCase(TestCase):
    def _create_scenario(self) -> winre_validation_scenario.WinREValidationScenario:
        scenario = object.__new__(winre_validation_scenario.WinREValidationScenario)
        scenario.node = Mock()
        scenario.log = Mock()
        scenario.platform = Mock()
        scenario.group = "test-rg"
        scenario.vm_name = "test-vm"
        scenario.machine = SimpleNamespace(location="westus3")
        scenario.arm = Mock()
        scenario.compute = Mock()
        scenario.urls = {}
        scenario.artifact_configuration = (
            winre_artifact_configuration.DEFAULT_ARTIFACT_CONFIGURATION
        )
        return scenario

    def test_configuration_builds_exact_clean_blob_urls(self) -> None:
        configuration = winre_artifact_configuration.DEFAULT_ARTIFACT_CONFIGURATION

        urls = configuration.get_urls()

        self.assertEqual(
            set(winre_artifact_configuration.REQUIRED_ARTIFACTS), set(urls)
        )
        self.assertEqual(
            "https://runtimewinreartifacts.blob.core.windows.net/"
            "bugchecker/BugChecker.ps1",
            urls["BugChecker.ps1"],
        )
        self.assertEqual(
            "https://runtimewinreartifacts.blob.core.windows.net/"
            "remediations/CorrectedRemediation.exe",
            urls["CorrectedRemediation.exe"],
        )
        self.assertTrue(all("?" not in url for url in urls.values()))

    def test_prepare_artifacts_attaches_identity_to_vm(self) -> None:
        scenario = self._create_scenario()
        arm = Mock()

        with patch.object(
            winre_validation_scenario, "_attach_artifact_managed_identity"
        ) as attach_identity, patch.object(
            winre_validation_scenario,
            "get_resource_management_client",
            return_value=arm,
        ):
            scenario.prepare_artifacts()

        scenario.node.mark_dirty.assert_called_once_with()
        attach_identity.assert_called_once_with(
            scenario.compute,
            "test-rg",
            "test-vm",
            winre_artifact_configuration.MANAGED_IDENTITY_RESOURCE_ID,
            scenario.log,
        )
        self.assertIs(arm, scenario.arm)
        self.assertEqual(
            set(winre_artifact_configuration.REQUIRED_ARTIFACTS), set(scenario.urls)
        )

    def test_identity_attachment_failure_is_inconclusive(self) -> None:
        scenario = self._create_scenario()

        with patch.object(
            winre_validation_scenario,
            "_attach_artifact_managed_identity",
            side_effect=LisaException("assign failed"),
        ):
            with self.assertRaisesRegex(
                SkippedException, "managed identity could not be attached"
            ):
                scenario.prepare_artifacts()

    def test_bugchecker_cse_timeout_is_propagated(self) -> None:
        scenario = self._create_scenario()
        scenario.urls = scenario.artifact_configuration.get_urls()

        with patch.object(
            winre_validation_scenario, "_prepare_bugchecker"
        ), patch.object(
            winre_validation_scenario,
            "_install_bugchecker",
            side_effect=LisaTimeoutException("extension timed out"),
        ):
            with self.assertRaisesRegex(LisaTimeoutException, "extension timed out"):
                scenario.install_bugchecker()


class WindowsRecoveryEvidenceTestCase(TestCase):
    def test_non_correcting_remediation_completes_in_winre(self) -> None:
        plugin_status = {
            "phases": {
                "RemediationExecution": {
                    "status": "Success",
                    "message": "Attempted custom remediation",
                }
            },
            "remediations": [
                {
                    "fileName": "HelloWorldRemediation.exe",
                    "source": "custom",
                    "detect": {"exitCode": 0},
                    "remediate": {"exitCode": 0, "outcome": "succeeded"},
                }
            ],
        }
        view = SimpleNamespace(
            os_name="Windows PreInstallation Environment",
            extensions=[
                SimpleNamespace(
                    name="WindowsRecoveryExtensionTest",
                    statuses=[],
                    substatuses=[
                        SimpleNamespace(
                            code="ComponentStatus/RecoveryPluginStatus/succeeded",
                            message=json.dumps(plugin_status),
                            display_status="Succeeded",
                        )
                    ],
                )
            ],
        )

        self.assertTrue(
            winre_vm_operations._non_correcting_remediation_complete(
                view, "HelloWorldRemediation.exe", Mock()
            )
        )

    def _corrective_view(
        self,
        handler_name: Optional[str],
        *,
        handler_code: str = "ProvisioningState/succeeded",
        message: str = "Recovery completed using CorrectedRemediation.exe",
    ) -> VirtualMachineInstanceView:
        ready = InstanceViewStatus(code="ProvisioningState/succeeded")
        extensions = [
            VirtualMachineExtensionInstanceView(
                name="WindowsRecoveryExtension",
                statuses=[ready],
                substatuses=[
                    InstanceViewStatus(
                        code="ComponentStatus/WindowsRecoverySummary/succeeded",
                        message=message,
                    )
                ],
            )
        ]
        if handler_name is not None:
            extensions.append(
                VirtualMachineExtensionInstanceView(
                    name=handler_name, statuses=[InstanceViewStatus(code=handler_code)]
                )
            )
        return VirtualMachineInstanceView(
            os_name="Windows Server 2025 Datacenter Azure Edition",
            vm_agent=VirtualMachineAgentInstanceView(statuses=[ready]),
            extensions=extensions,
        )

    def test_corrective_remediation_completes_after_windows_returns(self) -> None:
        for handler in ("RunCommandService", "RunCommandWindows"):
            with self.subTest(handler=handler):
                view = self._corrective_view(handler)
                self.assertTrue(
                    winre_vm_operations._recovery_complete(
                        view, "CorrectedRemediation.exe", Mock()
                    )
                )

    def test_corrective_remediation_requires_ready_run_command(self) -> None:
        for handler, code in (
            (None, "ProvisioningState/succeeded"),
            ("RunCommandWindows", "ProvisioningState/transitioning"),
            ("RunCommandHandlerLinux", "ProvisioningState/succeeded"),
        ):
            with self.subTest(handler=handler, code=code):
                view = self._corrective_view(handler, handler_code=code)
                self.assertFalse(
                    winre_vm_operations._recovery_complete(
                        view, "CorrectedRemediation.exe", Mock()
                    )
                )

    def test_windows_run_command_alone_does_not_prove_named_recovery(self) -> None:
        for message in (
            "",
            "Recovery completed using HelloWorldRemediation.exe",
            "Downloaded CorrectedRemediation.exe",
        ):
            with self.subTest(message=message):
                view = self._corrective_view("RunCommandWindows", message=message)
                self.assertFalse(
                    winre_vm_operations._recovery_complete(
                        view, "CorrectedRemediation.exe", Mock()
                    )
                )


class WindowsRecoveryLoggingTestCase(TestCase):
    def test_structured_event_log_is_valid_deterministic_json(self) -> None:
        log = Mock()

        winre_operations_logging_helper.log_event(
            log,
            "phase_complete",
            phase="artifact_download",
            count=6,
        )

        message = log.info.call_args.args[0]
        self.assertTrue(message.startswith("WINRE_EVENT "))
        payload = json.loads(message.removeprefix("WINRE_EVENT "))
        self.assertEqual(
            {
                "count": 6,
                "event": "phase_complete",
                "phase": "artifact_download",
            },
            payload,
        )
        self.assertEqual(
            'WINRE_EVENT {"count": 6, "event": "phase_complete", '
            '"phase": "artifact_download"}',
            message,
        )


class WindowsRecoveryRetryTestCase(TestCase):
    class _Clock:
        def __init__(self) -> None:
            self.now = 0.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    def test_transient_operation_retries_with_one_minute_delay(self) -> None:
        operation = Mock(
            side_effect=[
                ServiceRequestError("request failed"),
                ServiceResponseError("response failed"),
                "completed",
            ]
        )

        with patch.object(
            winre_operations_retry_helper, "sleep_with_cancellation"
        ) as retry_sleep:
            result = winre_operations_retry_helper.retry_transient_operation(
                operation,
                "test operation",
                Mock(),
            )

        self.assertEqual("completed", result)
        self.assertEqual(3, operation.call_count)
        self.assertEqual([call(60), call(60)], retry_sleep.call_args_list)

    def test_transient_operation_does_not_retry_permanent_http_error(self) -> None:
        error = HttpResponseError(message="Forbidden")
        error.status_code = 403
        operation = Mock(side_effect=error)

        with patch.object(
            winre_operations_retry_helper, "sleep_with_cancellation"
        ) as retry_sleep:
            with self.assertRaisesRegex(SkippedException, "status=403"):
                winre_operations_retry_helper.retry_transient_operation(
                    operation,
                    "test operation",
                    Mock(),
                )

        operation.assert_called_once_with()
        retry_sleep.assert_not_called()

    def test_long_running_timeout_is_not_retried(self) -> None:
        operation = Mock(side_effect=LisaTimeoutException("operation timed out"))

        with patch.object(
            winre_operations_retry_helper, "sleep_with_cancellation"
        ) as retry_sleep:
            with self.assertRaises(LisaTimeoutException):
                winre_operations_retry_helper.retry_transient_operation(
                    operation,
                    "long-running operation",
                    Mock(),
                )

        operation.assert_called_once_with()
        retry_sleep.assert_not_called()

    def test_transient_operation_exhaustion_is_inconclusive(self) -> None:
        operation = Mock(side_effect=ServiceRequestError("unavailable"))

        with patch.object(
            winre_operations_retry_helper, "sleep_with_cancellation"
        ) as retry_sleep:
            with self.assertRaisesRegex(
                SkippedException,
                "did not complete after 6 transient attempts",
            ):
                winre_operations_retry_helper.retry_transient_operation(
                    operation,
                    "test operation",
                    Mock(),
                )

        self.assertEqual(6, operation.call_count)
        self.assertEqual([call(60)] * 5, retry_sleep.call_args_list)

    def test_transient_operation_does_not_extend_shared_deadline(self) -> None:
        operation = Mock(side_effect=ServiceRequestError("unavailable"))
        clock = self._Clock()

        with patch.object(
            winre_operations_retry_helper, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_operations_retry_helper, "sleep_with_cancellation"
        ) as retry_sleep:
            with self.assertRaisesRegex(
                SkippedException,
                "could not retry within its operation timeout",
            ):
                winre_operations_retry_helper.retry_transient_operation(
                    operation,
                    "test operation",
                    Mock(),
                    deadline=30,
                )

        operation.assert_called_once_with()
        retry_sleep.assert_not_called()

    def test_remaining_timeout_never_exceeds_configured_maximum(self) -> None:
        with patch.object(
            winre_operations_retry_helper, "monotonic", return_value=100.0
        ):
            remaining = winre_operations_retry_helper.remaining_timeout(
                1000.0000000000001, 900
            )

        self.assertEqual(900, remaining)

    def test_vm_provisioning_succeeded_returns_machine(self) -> None:
        machine = SimpleNamespace(provisioning_state="Succeeded")
        compute = Mock()
        compute.get.return_value = machine

        result = winre_vm_operations._wait_for_vm_provisioning(
            compute,
            "test-rg",
            "test-vm",
            Mock(),
        )

        self.assertIs(machine, result)

    def test_vm_provisioning_failed_is_failure(self) -> None:
        compute = Mock()
        compute.get.return_value = SimpleNamespace(provisioning_state="Failed")

        with self.assertRaisesRegex(LisaException, "state is 'Failed'"):
            winre_vm_operations._wait_for_vm_provisioning(
                compute,
                "test-rg",
                "test-vm",
                Mock(),
            )

    def test_vm_provisioning_reliable_timeout_is_failure(self) -> None:
        compute = Mock()
        compute.get.return_value = SimpleNamespace(provisioning_state="Updating")
        clock = self._Clock()

        with patch.object(
            winre_vm_operations, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_vm_operations, "_sleep_with_cancellation", side_effect=clock.sleep
        ):
            with self.assertRaisesRegex(
                LisaException, "did not reach provisioning state 'Succeeded'"
            ):
                winre_vm_operations._wait_for_vm_provisioning(
                    compute,
                    "test-rg",
                    "test-vm",
                    Mock(),
                    timeout=90,
                )

        self.assertEqual(6, compute.get.call_count)

    def test_vm_provisioning_read_exhaustion_is_inconclusive(self) -> None:
        compute = Mock()
        compute.get.side_effect = ServiceRequestError("unavailable")

        with patch.object(winre_vm_operations, "_sleep_with_cancellation"):
            with self.assertRaisesRegex(SkippedException, "did not reliably return"):
                winre_vm_operations._wait_for_vm_provisioning(
                    compute,
                    "test-rg",
                    "test-vm",
                    Mock(),
                )

        self.assertEqual(6, compute.get.call_count)

    def test_arm_deployment_reconciles_before_resubmitting(self) -> None:
        client = Mock()
        client.deployments.begin_create_or_update.side_effect = ServiceRequestError(
            "response unavailable"
        )
        client.deployments.get.return_value = SimpleNamespace(
            properties=SimpleNamespace(provisioning_state="Succeeded")
        )

        with patch.object(
            winre_vm_operations, "_sleep_with_cancellation"
        ) as retry_sleep:
            winre_vm_operations._arm_deploy(
                client,
                "test-rg",
                "test-deployment",
                {},
                {},
                Mock(),
            )

        client.deployments.begin_create_or_update.assert_called_once()
        deployment_name = client.deployments.begin_create_or_update.call_args.args[1]
        self.assertRegex(deployment_name, r"^test-deployment-[0-9a-f]{12}$")
        client.deployments.get.assert_called_once_with("test-rg", deployment_name)
        retry_sleep.assert_not_called()

    def test_arm_deployment_uses_unique_name_for_each_invocation(self) -> None:
        client = Mock()

        with patch.object(winre_vm_operations, "wait_operation"):
            winre_vm_operations._arm_deploy(
                client,
                "test-rg",
                "test-deployment",
                {},
                {},
                Mock(),
            )
            winre_vm_operations._arm_deploy(
                client,
                "test-rg",
                "test-deployment",
                {},
                {},
                Mock(),
            )

        names = [
            item.args[1]
            for item in client.deployments.begin_create_or_update.call_args_list
        ]
        self.assertEqual(2, len(set(names)))

    def test_wait_for_transient_read_exhaustion_is_inconclusive(self) -> None:
        compute = Mock()
        compute.instance_view.side_effect = ServiceRequestError("unavailable")
        clock = self._Clock()

        with patch.object(
            winre_vm_operations, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_vm_operations, "_sleep_with_cancellation", side_effect=clock.sleep
        ):
            with self.assertRaisesRegex(
                SkippedException,
                "6 consecutive transient failures",
            ):
                winre_vm_operations._wait_for(
                    compute,
                    "test-rg",
                    "test-vm",
                    "WinRE entry",
                    lambda _: False,
                    1800,
                    Mock(),
                    fail_on_timeout=True,
                )

        self.assertEqual(6, compute.instance_view.call_count)
        self.assertEqual(300, clock.now)

    def test_wait_for_success_resets_transient_failure_count(self) -> None:
        compute = Mock()
        pending = SimpleNamespace(os_name="Windows", vm_agent=None, extensions=[])
        ready = SimpleNamespace(os_name="WinRE", vm_agent=None, extensions=[])
        transient = ServiceRequestError("unavailable")
        compute.instance_view.side_effect = [
            transient,
            transient,
            transient,
            pending,
            transient,
            transient,
            transient,
            transient,
            transient,
            ready,
        ]
        clock = self._Clock()

        with patch.object(
            winre_vm_operations, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_vm_operations, "_sleep_with_cancellation", side_effect=clock.sleep
        ):
            result = winre_vm_operations._wait_for(
                compute,
                "test-rg",
                "test-vm",
                "WinRE entry",
                lambda view: view is ready,
                1800,
                Mock(),
                fail_on_timeout=True,
            )

        self.assertIs(ready, result)
        self.assertEqual(10, compute.instance_view.call_count)

    def test_wait_for_reliable_timeout_is_failure(self) -> None:
        compute = Mock()
        compute.instance_view.return_value = SimpleNamespace(
            os_name="Windows Server 2025",
            vm_agent=None,
            extensions=[],
        )
        clock = self._Clock()

        with patch.object(
            winre_vm_operations, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_vm_operations, "_sleep_with_cancellation", side_effect=clock.sleep
        ):
            with self.assertRaisesRegex(
                LisaException,
                "WinRE entry.*6 successful observations",
            ):
                winre_vm_operations._wait_for(
                    compute,
                    "test-rg",
                    "test-vm",
                    "WinRE entry",
                    lambda _: False,
                    90,
                    Mock(),
                    fail_on_timeout=True,
                )

        self.assertEqual(6, compute.instance_view.call_count)

    def test_wait_for_reliable_observations_fail_despite_later_read_error(self) -> None:
        compute = Mock()
        pending = SimpleNamespace(
            os_name="Windows Server 2025",
            vm_agent=None,
            extensions=[],
        )
        compute.instance_view.side_effect = [
            pending,
            pending,
            pending,
            pending,
            pending,
            pending,
            ServiceRequestError("unavailable"),
        ]
        clock = self._Clock()

        with patch.object(
            winre_vm_operations, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_vm_operations, "_sleep_with_cancellation", side_effect=clock.sleep
        ):
            with self.assertRaisesRegex(LisaException, "6 successful observations"):
                winre_vm_operations._wait_for(
                    compute,
                    "test-rg",
                    "test-vm",
                    "WinRE entry",
                    lambda _: False,
                    150,
                    Mock(),
                    fail_on_timeout=True,
                )

    def test_wait_for_permanent_http_error_is_immediately_inconclusive(self) -> None:
        compute = Mock()
        error = HttpResponseError(message="Forbidden")
        error.status_code = 403
        compute.instance_view.side_effect = error

        with patch.object(
            winre_vm_operations, "_sleep_with_cancellation"
        ) as retry_sleep:
            with self.assertRaisesRegex(SkippedException, "status=403"):
                winre_vm_operations._wait_for(
                    compute,
                    "test-rg",
                    "test-vm",
                    "WinRE entry",
                    lambda _: False,
                    1800,
                    Mock(),
                    fail_on_timeout=True,
                )

        compute.instance_view.assert_called_once_with("test-rg", "test-vm")
        retry_sleep.assert_not_called()

    def test_cancellation_aware_sleep_checks_each_second(self) -> None:
        clock = self._Clock()

        with patch.object(
            winre_operations_retry_helper, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_operations_retry_helper, "sleep", side_effect=clock.sleep
        ) as bounded_sleep, patch.object(
            winre_operations_retry_helper, "check_cancelled"
        ) as cancellation:
            winre_operations_retry_helper.sleep_with_cancellation(3.2)

        self.assertAlmostEqual(3.2, clock.now)
        self.assertTrue(all(item.args[0] <= 1 for item in bounded_sleep.call_args_list))
        self.assertGreaterEqual(cancellation.call_count, 4)


class WindowsRecoveryPreparationTestCase(TestCase):
    def test_preparation_receipt_returns_utc_boot_time(self) -> None:
        output = "\n".join(
            [
                "command output",
                'WINRE_PREPARATION:{"operationId":"operation-1",'
                '"bootTime":"2026-11-26T08:30:00.000000+00:00",'
                '"testSigningEnabled":true}',
            ]
        )

        boot_time = winre_guest_scripts.parse_preparation_receipt(output, "operation-1")

        self.assertEqual(
            datetime(2026, 11, 26, 8, 30, tzinfo=timezone.utc),
            boot_time,
        )

    def test_winre_configuration_receipt_returns_enabled_location(self) -> None:
        location = r"\\?\GLOBALROOT\device\harddisk0\partition4\Recovery\WindowsRE"
        receipt = json.dumps(
            {
                "operationId": "operation-1",
                "status": "Enabled",
                "location": location,
                "wimExists": True,
            }
        )
        output = f"Windows RE status: Enabled\nWINRE_CONFIGURATION:{receipt}"

        (
            status,
            parsed_location,
            wim_exists,
        ) = winre_guest_scripts.parse_winre_configuration_receipt(output, "operation-1")

        self.assertEqual("Enabled", status)
        self.assertEqual(location, parsed_location)
        self.assertTrue(wim_exists)

    def test_winre_configuration_script_checks_for_wim(self) -> None:
        script = winre_guest_scripts.winre_configuration_script("operation-1")

        self.assertIn("Winre.wim", script)
        self.assertIn("Test-Path -LiteralPath $wimPath -PathType Leaf", script)

    def test_winre_configuration_retries_until_location_is_ready(self) -> None:
        location = r"\\?\GLOBALROOT\device\harddisk0\partition4\Recovery\WindowsRE"

        with patch.object(
            winre_vm_operations,
            "_run_guest_powershell",
            return_value="receipt",
        ) as guest_command, patch.object(
            winre_vm_operations,
            "_parse_winre_configuration_receipt",
            side_effect=[("Disabled", "", False), ("Enabled", location, True)],
        ), patch.object(
            winre_vm_operations, "_sleep_with_cancellation"
        ) as retry_sleep:
            result = winre_vm_operations._validate_winre_configuration(
                Mock(),
                "test-rg",
                "test-vm",
                Mock(),
            )

        self.assertEqual(location, result)
        self.assertEqual(2, guest_command.call_count)
        retry_sleep.assert_called_once_with(60)

    def test_winre_configuration_exhaustion_is_failure(self) -> None:
        with patch.object(
            winre_vm_operations,
            "_run_guest_powershell",
            return_value="receipt",
        ) as guest_command, patch.object(
            winre_vm_operations,
            "_parse_winre_configuration_receipt",
            return_value=("Disabled", "", False),
        ), patch.object(
            winre_vm_operations, "_sleep_with_cancellation"
        ) as retry_sleep:
            with self.assertRaisesRegex(
                LisaException,
                "WinRE configuration was not ready after 6 attempts",
            ):
                winre_vm_operations._validate_winre_configuration(
                    Mock(),
                    "test-rg",
                    "test-vm",
                    Mock(),
                )

        self.assertEqual(6, guest_command.call_count)
        self.assertEqual([call(60)] * 5, retry_sleep.call_args_list)

    def test_winre_configuration_missing_wim_is_failure(self) -> None:
        location = r"\\?\GLOBALROOT\device\harddisk0\partition4\Recovery\WindowsRE"
        with patch.object(
            winre_vm_operations,
            "_run_guest_powershell",
            return_value="receipt",
        ), patch.object(
            winre_vm_operations,
            "_parse_winre_configuration_receipt",
            return_value=("Enabled", location, False),
        ), patch.object(
            winre_vm_operations, "_sleep_with_cancellation"
        ):
            with self.assertRaisesRegex(LisaException, "wimExists=False"):
                winre_vm_operations._validate_winre_configuration(
                    Mock(),
                    "test-rg",
                    "test-vm",
                    Mock(),
                )

    def test_winre_configuration_unobservable_is_inconclusive(self) -> None:
        with patch.object(
            winre_vm_operations,
            "_run_guest_powershell",
            side_effect=LisaException("run command unavailable"),
        ), patch.object(winre_vm_operations, "_sleep_with_cancellation"):
            with self.assertRaisesRegex(
                SkippedException, "did not return a valid WinRE configuration"
            ):
                winre_vm_operations._validate_winre_configuration(
                    Mock(),
                    "test-rg",
                    "test-vm",
                    Mock(),
                )

    def test_remediation_transient_exhaustion_is_failure(self) -> None:
        error = SkippedException("Inconclusive: transient retries exhausted")
        error.__cause__ = ServiceRequestError("unavailable")

        with patch.object(winre_vm_operations, "_arm_deploy", side_effect=error):
            with self.assertRaisesRegex(
                LisaException, "could not be submitted after transient retries"
            ):
                winre_vm_operations._submit_recovery_run_command(
                    Mock(),
                    "test-rg",
                    "test-vm",
                    "westus3",
                    "test-command",
                    "Write-Output test",
                    "CorrectedRemediation.exe",
                    Mock(),
                )

    def test_prepare_bugchecker_restarts_before_post_boot_verification(self) -> None:
        compute = Mock()
        restart = Mock()
        compute.begin_restart.return_value = restart
        log = Mock()
        previous_boot = datetime(2026, 11, 26, 8, 30, tzinfo=timezone.utc)
        current_boot = previous_boot + timedelta(minutes=2)

        with ExitStack() as patches:
            run_test_signing = patches.enter_context(
                patch.object(
                    winre_vm_operations,
                    "_run_test_signing_command",
                    side_effect=[previous_boot, current_boot],
                )
            )
            wait_for_extension = patches.enter_context(
                patch.object(winre_vm_operations, "_wait_for_extension_ready")
            )
            wait_for_restart = patches.enter_context(
                patch.object(winre_vm_operations, "wait_operation")
            )

            winre_vm_operations._prepare_bugchecker(compute, "test-rg", "test-vm", log)

        self.assertEqual(
            [
                call(compute, "test-rg", "test-vm", True, log),
                call(compute, "test-rg", "test-vm", False, log),
            ],
            run_test_signing.call_args_list,
        )
        wait_for_restart.assert_called_once_with(
            restart,
            time_out=900,
            failure_identity="WinRE test-signing restart",
        )
        wait_for_extension.assert_called_once_with(compute, "test-rg", "test-vm", log)

    def test_prepare_bugchecker_reconciles_ambiguous_restart_submission(self) -> None:
        compute = Mock()
        compute.begin_restart.side_effect = ServiceRequestError("response unavailable")
        previous_boot = datetime(2026, 11, 26, 8, 30, tzinfo=timezone.utc)
        current_boot = previous_boot + timedelta(minutes=2)

        with ExitStack() as patches:
            run_test_signing = patches.enter_context(
                patch.object(
                    winre_vm_operations,
                    "_run_test_signing_command",
                    side_effect=[previous_boot, current_boot],
                )
            )
            wait_for_extension = patches.enter_context(
                patch.object(winre_vm_operations, "_wait_for_extension_ready")
            )
            wait_for_restart = patches.enter_context(
                patch.object(winre_vm_operations, "wait_operation")
            )

            winre_vm_operations._prepare_bugchecker(
                compute, "test-rg", "test-vm", Mock()
            )

        self.assertEqual(2, run_test_signing.call_count)
        wait_for_extension.assert_called_once()
        wait_for_restart.assert_not_called()

    def test_submit_restart_does_not_repeat_ambiguous_request(self) -> None:
        compute = Mock()
        compute.begin_restart.side_effect = ServiceRequestError("response unavailable")

        restart = winre_vm_operations._submit_restart(
            compute, "test-rg", "test-vm", Mock()
        )

        self.assertIsNone(restart)
        compute.begin_restart.assert_called_once_with("test-rg", "test-vm")

    def test_prepare_bugchecker_rejects_stale_boot_time(self) -> None:
        boot_time = datetime(2026, 11, 26, 8, 30, tzinfo=timezone.utc)
        clock = WindowsRecoveryRetryTestCase._Clock()

        with patch.object(
            winre_vm_operations,
            "_run_test_signing_command",
            return_value=boot_time,
        ), patch.object(
            winre_vm_operations, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_vm_operations, "_sleep_with_cancellation", side_effect=clock.sleep
        ):
            with self.assertRaisesRegex(LisaException, "newer Windows boot time"):
                winre_vm_operations._wait_for_new_boot(
                    Mock(),
                    "test-rg",
                    "test-vm",
                    boot_time,
                    Mock(),
                    timeout=30,
                    fail_on_timeout=True,
                )

    def test_wait_for_new_boot_polls_until_boot_time_advances(self) -> None:
        previous_boot = datetime(2026, 11, 26, 8, 30, tzinfo=timezone.utc)
        current_boot = previous_boot + timedelta(minutes=2)

        with patch.object(
            winre_vm_operations,
            "_run_test_signing_command",
            side_effect=[previous_boot, current_boot],
        ) as read_boot, patch.object(
            winre_vm_operations, "_sleep_with_cancellation"
        ) as retry_sleep:
            result = winre_vm_operations._wait_for_new_boot(
                Mock(),
                "test-rg",
                "test-vm",
                previous_boot,
                Mock(),
                timeout=60,
                fail_on_timeout=True,
            )

        self.assertEqual(current_boot, result)
        self.assertEqual(2, read_boot.call_count)
        retry_sleep.assert_called_once_with(15)

    def test_ambiguous_restart_boot_timeout_is_inconclusive(self) -> None:
        boot_time = datetime(2026, 11, 26, 8, 30, tzinfo=timezone.utc)
        clock = WindowsRecoveryRetryTestCase._Clock()

        with patch.object(
            winre_vm_operations,
            "_run_test_signing_command",
            return_value=boot_time,
        ), patch.object(
            winre_vm_operations, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_vm_operations, "_sleep_with_cancellation", side_effect=clock.sleep
        ):
            with self.assertRaisesRegex(SkippedException, "newer Windows boot time"):
                winre_vm_operations._wait_for_new_boot(
                    Mock(),
                    "test-rg",
                    "test-vm",
                    boot_time,
                    Mock(),
                    timeout=30,
                    fail_on_timeout=False,
                )

    def test_terminal_azure_operation_error_is_failure(self) -> None:
        error = HttpResponseError(message="DeploymentFailed")
        error.error = ODataV4Format(
            {
                "code": "DeploymentFailed",
                "message": "At least one resource failed.",
                "details": [
                    {
                        "code": "VMExtensionProvisioningError",
                        "message": "BugChecker installation failed.",
                    }
                ],
            }
        )

        with self.assertRaisesRegex(
            LisaException,
            "VMExtensionProvisioningError",
        ):
            winre_vm_operations._raise_azure_operation_failure(error, Mock())

    def test_azure_authorization_error_is_inconclusive(self) -> None:
        error = HttpResponseError(message="Forbidden")
        error.status_code = 403

        with self.assertRaisesRegex(SkippedException, "status=403"):
            winre_vm_operations._raise_azure_operation_failure(error, Mock())

    def test_long_running_azure_timeout_is_failure(self) -> None:
        with self.assertRaisesRegex(LisaException, "timed out"):
            winre_vm_operations._raise_azure_operation_failure(
                LisaTimeoutException("operation timed out"),
                Mock(),
            )

    def test_guest_command_surfaces_reported_failure(self) -> None:
        compute = Mock()
        result = {
            "value": [
                {
                    "code": "ComponentStatus/StdErr/failed",
                    "level": "Error",
                    "message": "test-signing command failed",
                }
            ]
        }

        with patch.object(winre_vm_operations, "wait_operation", return_value=result):
            with self.assertRaisesRegex(LisaException, "test-signing command failed"):
                winre_vm_operations._run_guest_powershell(
                    compute,
                    "test-rg",
                    "test-vm",
                    "Write-Output test",
                    "prepare",
                    Mock(),
                )

    def test_bugchecker_cse_uses_managed_identity(self) -> None:
        urls = winre_artifact_configuration.DEFAULT_ARTIFACT_CONFIGURATION.get_urls()

        with patch.object(winre_vm_operations, "_arm_deploy") as deploy:
            winre_vm_operations._install_bugchecker(
                Mock(),
                "test-rg",
                "test-vm",
                "westus3",
                urls,
                winre_artifact_configuration.MANAGED_IDENTITY_CLIENT_ID,
                Mock(),
            )

        protected_settings = deploy.call_args.args[4]["protectedSettings"]["value"]
        self.assertEqual(
            {"clientId": winre_artifact_configuration.MANAGED_IDENTITY_CLIENT_ID},
            protected_settings["managedIdentity"],
        )
        self.assertEqual(
            [urls[name] for name in winre_artifact_configuration.BUGCHECKER_FILES],
            protected_settings["fileUris"],
        )
        self.assertTrue(all("?" not in url for url in protected_settings["fileUris"]))

    def test_remediation_script_uses_managed_identity_oauth(self) -> None:
        script = winre_guest_scripts.remediation_script(
            "https://runtimewinreartifacts.blob.core.windows.net/"
            "remediations/CorrectedRemediation.exe",
            "CorrectedRemediation.exe",
            winre_artifact_configuration.MANAGED_IDENTITY_CLIENT_ID,
        )

        self.assertIn("metadata/identity/oauth2/token", script)
        self.assertIn("https://storage.azure.com/", script)
        self.assertIn("x-ms-version", script)
        self.assertIn("Authorization", script)
        self.assertNotIn("sig=", script)

    def test_nested_azure_error_summary_includes_extension_failure(self) -> None:
        error = HttpResponseError(message="DeploymentFailed")
        error.error = ODataV4Format(
            {
                "code": "DeploymentFailed",
                "message": "At least one resource failed.",
                "details": [
                    {
                        "code": "VMExtensionProvisioningError",
                        "message": "BugChecker driver installation failed.",
                    }
                ],
            }
        )

        summary = winre_vm_operations._azure_error_summary(error)

        self.assertIn("DeploymentFailed", summary)
        self.assertIn("VMExtensionProvisioningError", summary)
        self.assertIn("BugChecker driver installation failed", summary)


class AzureSerialConsoleTestCase(TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self._environment = Mock(spec=Environment)
        self._environment.log_path = Path(directory.name)
        self._saved_log = (
            self._environment.log_path
            / "test_serial_log"
            / "test-vm_serial_console.log"
        )
        self._platform = platform_.AzurePlatform(schema.Platform())
        self._log = get_logger("test", "azure_serial_console")
        self._compute_client = Mock()
        self._compute_client.virtual_machines.list.return_value = [
            SimpleNamespace(name="test-vm")
        ]
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(
            patch.object(
                platform_, "get_compute_client", return_value=self._compute_client
            )
        )
        patches.enter_context(
            patch.object(platform_, "get_datetime_path", return_value="test")
        )
        self._save_console_log = patches.enter_context(
            patch.object(platform_, "save_console_log")
        )

    def test_serial_checks_receive_readable_text(self) -> None:
        cases = [
            (b"boot complete\n", "boot complete\n"),
            ("boot \u2713\n".encode("utf-8"), "boot \u2713\n"),
            (b"before\xe2after\xff\n", "before\ufffdafter\ufffd\n"),
            (b"truncated\xe2\x82", "truncated\ufffd"),
            (b"", ""),
        ]
        for content, expected in cases:
            with self.subTest(content=content):
                with patch.object(platform_, "check_panic") as check_panic:
                    with patch.object(
                        platform_, "check_rootfs_failure"
                    ) as check_rootfs:
                        self._capture_console(content)
                check_panic.assert_called_once_with(expected, "provision", self._log)
                check_rootfs.assert_called_once_with(expected, self._log)
                self.assertEqual(content, self._saved_log.read_bytes())

    def test_serial_collection_without_checks_preserves_invalid_bytes(self) -> None:
        content = b"unreadable\xff\xe2\x82"
        with patch.object(platform_, "check_panic") as check_panic:
            with patch.object(platform_, "check_rootfs_failure") as check_rootfs:
                self._capture_console(content, check_serial_console=False)
        check_panic.assert_not_called()
        check_rootfs.assert_not_called()
        self.assertEqual(content, self._saved_log.read_bytes())

    def test_invalid_utf8_does_not_hide_kernel_panic(self) -> None:
        content = b"\xff\nKernel panic - not syncing: test panic\n\xe2"
        with self.assertRaises(KernelPanicException):
            self._capture_console(content)
        self.assertEqual(content, self._saved_log.read_bytes())

    def test_invalid_utf8_does_not_hide_rootfs_failure(self) -> None:
        content = b"\xff\nALERT! UUID=test does not exist. Dropping to a shell!\n\xe2"
        with self.assertRaises(RootFsMountFailedException):
            self._capture_console(content)
        self.assertEqual(content, self._saved_log.read_bytes())

    def test_each_vm_has_its_own_serial_console(self) -> None:
        self._compute_client.virtual_machines.list.return_value = [
            SimpleNamespace(name="test-vm"),
            SimpleNamespace(name="second-vm"),
        ]
        self._save_console_log.side_effect = [b"first\xff", b"second\xfe"]
        with patch.object(platform_, "check_panic") as check_panic:
            with patch.object(platform_, "check_rootfs_failure") as check_rootfs:
                self._platform._save_console_log_and_check_panic(
                    "test-rg", self._environment, self._log, True
                )
        self.assertEqual(
            [
                call("first\ufffd", "provision", self._log),
                call("second\ufffd", "provision", self._log),
            ],
            check_panic.call_args_list,
        )
        self.assertEqual(
            [call("first\ufffd", self._log), call("second\ufffd", self._log)],
            check_rootfs.call_args_list,
        )
        self.assertEqual(b"first\xff", self._saved_log.read_bytes())
        self.assertEqual(
            b"second\xfe",
            (self._saved_log.parent / "second-vm_serial_console.log").read_bytes(),
        )

    def test_provisioning_timeout_is_not_masked_by_invalid_utf8(self) -> None:
        content = b"booting\xe2invalid\xff\n"
        with self.assertRaises(LisaException) as raised:
            self._deploy_with_console(content)
        self.assertEqual(
            "OSProvisioningTimedOut: OS Provisioning for VM 'test-vm' "
            "did not finish in the allotted time.",
            str(raised.exception),
        )
        self.assertIsInstance(raised.exception.__context__, HttpResponseError)
        self.assertEqual(content, self._saved_log.read_bytes())

    def test_provisioning_timeout_retains_detected_boot_failure(self) -> None:
        cases = [
            (
                b"\xff\nKernel panic - not syncing: test panic\n",
                "KernelPanicException",
            ),
            (
                b"\xff\nALERT! UUID=test does not exist. Dropping to a shell!\n",
                "RootFsMountFailedException",
            ),
        ]
        for content, exception_name in cases:
            with self.subTest(exception=exception_name):
                with self.assertRaisesRegex(
                    LisaException, f"OSProvisioningTimedOut: {exception_name}:"
                ):
                    self._deploy_with_console(content)
                self.assertEqual(content, self._saved_log.read_bytes())

    def _capture_console(
        self, content: bytes, check_serial_console: bool = True
    ) -> None:
        self._save_console_log.return_value = content
        self._platform._save_console_log_and_check_panic(
            "test-rg", self._environment, self._log, check_serial_console
        )

    def _deploy_with_console(self, content: bytes) -> None:
        self._save_console_log.return_value = content
        self._platform._azure_runbook = platform_.AzurePlatformSchema()
        self._platform.subscription_id = "00000000-0000-0000-0000-000000000000"
        self._platform.credential = Mock()
        self._platform.cloud = AZURE_PUBLIC_CLOUD
        deployment_error = HttpResponseError(message="DeploymentFailed")
        deployment_error.error = ODataV4Format(
            {
                "code": "OSProvisioningTimedOut",
                "message": (
                    "OS Provisioning for VM 'test-vm' did not finish "
                    "in the allotted time."
                ),
            }
        )
        with ExitStack() as patches:
            patches.enter_context(
                patch.object(self._platform, "_rm_client", create=True)
            )
            patches.enter_context(
                patch.object(
                    platform_.plugin_manager.hook, "azure_deploy_failed", create=True
                )
            )
            patches.enter_context(
                patch.object(platform_, "check_or_create_storage_account")
            )
            patches.enter_context(
                patch.object(platform_, "wait_operation", side_effect=deployment_error)
            )
            self._platform._deploy(
                "westus3",
                {platform_.AZURE_RG_NAME_KEY: "test-rg"},
                self._log,
                self._environment,
            )


class AzureImageOSTypeTestCase(TestCase):
    def setUp(self) -> None:
        self._platform = platform_.AzurePlatform(schema.Platform())
        self._platform._azure_runbook = platform_.AzurePlatformSchema(deploy=False)
        self._log = get_logger("test", "azure_image_os_type")

    def test_gallery_image_os_type(self) -> None:
        gallery_types = (SharedImageGallerySchema, CommunityGalleryImageSchema)
        cases = [
            ("Linux", True),
            ("linux", True),
            ("Windows", False),
            (None, None),
            ("Unknown", None),
        ]

        for gallery_type in gallery_types:
            for os_type, expected in cases:
                with self.subTest(gallery_type=gallery_type.__name__, os_type=os_type):
                    image = gallery_type()
                    with patch.object(
                        image,
                        "query_platform",
                        return_value=SimpleNamespace(os_type=os_type),
                    ):
                        result = self._platform._resolve_gallery_image_is_linux(
                            None, image
                        )
                    self.assertIs(expected, result)

    def test_gallery_image_os_type_explicit_override_skips_query(self) -> None:
        gallery_types = (SharedImageGallerySchema, CommunityGalleryImageSchema)

        for gallery_type in gallery_types:
            for is_linux in (True, False):
                with self.subTest(
                    gallery_type=gallery_type.__name__, is_linux=is_linux
                ):
                    image = gallery_type()
                    with patch.object(image, "query_platform") as query_platform:
                        result = self._platform._resolve_gallery_image_is_linux(
                            is_linux, image
                        )
                    self.assertIs(is_linux, result)
                    query_platform.assert_not_called()

    def test_gallery_image_unknown_os_type_defaults_to_linux(self) -> None:
        for image_attr, image in (
            ("shared_gallery", SharedImageGallerySchema()),
            (
                "community_gallery_image",
                CommunityGalleryImageSchema(),
            ),
        ):
            with self.subTest(image_attr=image_attr):
                node_space, runbook = self._create_node_space()
                setattr(runbook, image_attr, image)
                with patch.object(image, "resolve_version"), patch.object(
                    image,
                    "query_platform",
                    return_value=SimpleNamespace(os_type=None),
                ):
                    result = self._platform._create_node_runbook(
                        0, node_space, self._log, "test"
                    )
                self.assertTrue(result.is_linux)

    def test_marketplace_explicit_override_still_resolves_version(self) -> None:
        for is_linux in (True, False):
            with self.subTest(is_linux=is_linux):
                image = AzureVmMarketplaceSchema(version="Latest")
                with patch.object(
                    self._platform,
                    "_resolve_marketplace_image",
                    return_value=SimpleNamespace(version="2026.11.30"),
                ), patch.object(self._platform, "get_image_info") as get_image_info:
                    result = self._platform._resolve_marketplace_image_is_linux(
                        is_linux, "westus3", image
                    )

                self.assertIs(is_linux, result)
                self.assertEqual("2026.11.30", image.version)
                get_image_info.assert_not_called()

    def test_marketplace_os_type_and_default(self) -> None:
        for os_type, expected in (("Windows", False), (None, True)):
            with self.subTest(os_type=os_type):
                node_space, runbook = self._create_node_space()
                runbook.marketplace = AzureVmMarketplaceSchema(version="Latest")
                with patch.object(
                    self._platform,
                    "_resolve_marketplace_image",
                    return_value=SimpleNamespace(version="2026.11.30"),
                ), patch.object(
                    self._platform,
                    "get_image_info",
                    return_value=SimpleNamespace(
                        os_disk_image=SimpleNamespace(operating_system=os_type)
                    ),
                ):
                    result = self._platform._create_node_runbook(
                        0, node_space, self._log, "test"
                    )
                self.assertIs(expected, result.is_linux)
                marketplace = result.marketplace
                assert_that(marketplace).is_not_none()
                if marketplace is None:
                    self.fail("marketplace image was not configured")
                self.assertEqual("2026.11.30", marketplace.version)

    def _create_node_space(self) -> Tuple[schema.NodeSpace, AzureNodeSchema]:
        node_space = schema.NodeSpace()
        runbook = AzureNodeSchema(vm_size="Standard_D2s_v5", location="westus3")
        node_space.set_extended_runbook(runbook, platform_.AZURE)
        return node_space, runbook
