# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import json
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
from functools import partial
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
    VirtualMachineAgentInstanceView,
    VirtualMachineExtensionInstanceView,
    VirtualMachineInstanceView,
)
from msrestazure.azure_cloud import AZURE_PUBLIC_CLOUD

from lisa import schema
from lisa.environment import Environment
from lisa.microsoft.testsuites.azure import (
    winre,
    winre_artifacts,
    winre_context,
    winre_retry,
    winre_scenario,
    winre_scripts,
    winre_vm,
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
            winre_vm,
            "get_resource_management_client",
            return_value=resource_client,
        ):
            with self.assertRaisesRegex(SkippedException, "Secure Boot"):
                winre_vm._verify_recovery_profile(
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
            winre_vm,
            "get_resource_management_client",
            return_value=resource_client,
        ):
            with self.assertRaisesRegex(LisaException, "enableWindowsRecovery=true"):
                winre_vm._verify_recovery_profile(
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
            winre_vm,
            "get_resource_management_client",
            return_value=resource_client,
        ):
            with self.assertRaisesRegex(
                SkippedException, "did not return the VM recovery profile"
            ):
                winre_vm._verify_recovery_profile(
                    platform,
                    "test-rg",
                    "test-vm",
                    Mock(),
                )


class WindowsRecoveryArtifactPreparationTestCase(TestCase):
    def test_prepared_artifacts_accepts_updated_content_and_cleans_up(self) -> None:
        payload = b"fixture"
        service = Mock()
        reader = service.get_blob_client.return_value.download_blob.return_value
        with TemporaryDirectory() as root, patch.object(
            winre_artifacts, "ARTIFACT_BLOBS", ("test/sample",)
        ), patch.object(
            winre_artifacts,
            "TemporaryDirectory",
            side_effect=partial(TemporaryDirectory, dir=root),
        ), patch.object(
            winre_artifacts, "BlobServiceClient", return_value=nullcontext(service)
        ):
            reader.readall.return_value = payload
            with winre_artifacts.prepared_artifacts(Mock()) as destination:
                self.assertEqual(payload, (destination / "sample").read_bytes())
            self.assertEqual([], list(Path(root).iterdir()))

            reader.readall.return_value = b"changed"
            with winre_artifacts.prepared_artifacts(Mock()) as destination:
                self.assertEqual(b"changed", (destination / "sample").read_bytes())
            self.assertEqual([], list(Path(root).iterdir()))

    def test_suite_bridge_loads_downloaded_artifacts_and_translates_failures(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in winre_artifacts.REQUIRED_ARTIFACTS:
                (root / name).write_bytes(name.encode())
            with patch.object(
                winre_artifacts, "prepared_artifacts", return_value=nullcontext(root)
            ):
                with winre_artifacts.download_artifacts(Mock(), Mock()) as artifacts:
                    self.assertEqual(
                        set(winre_artifacts.REQUIRED_ARTIFACTS), set(artifacts)
                    )

        with patch.object(
            winre_artifacts, "prepared_artifacts", side_effect=RuntimeError("denied")
        ):
            with self.assertRaisesRegex(
                SkippedException, "could not download the WinRE artifacts"
            ):
                with winre_artifacts.download_artifacts(Mock(), Mock()):
                    pass

    def test_artifact_failure_does_not_modify_the_candidate_vm(self) -> None:
        node = Mock()
        platform = SimpleNamespace(
            subscription_id="test-subscription",
            credential=Mock(),
            cloud=Mock(),
        )
        environment = SimpleNamespace(platform=platform)
        compute = Mock()
        compute.get.return_value = SimpleNamespace(
            id="/subscriptions/test/resourceGroups/test-rg/providers/"
            "Microsoft.Compute/virtualMachines/test-vm",
            location="westus3",
            storage_profile=SimpleNamespace(image_reference=None),
            hardware_profile=SimpleNamespace(vm_size="Standard_D4s_v5"),
        )
        case = winre.WindowsRecovery.__wrapped__.Runtime_WinRE_Support_Validation_Test
        case = case.__wrapped__

        with ExitStack() as patches:
            patches.enter_context(
                patch.object(
                    winre_scenario,
                    "get_node_context",
                    return_value=SimpleNamespace(
                        resource_group_name="test-rg", vm_name="test-vm"
                    ),
                )
            )
            patches.enter_context(
                patch.object(
                    winre_scenario,
                    "get_compute_client",
                    return_value=SimpleNamespace(virtual_machines=compute),
                )
            )
            patches.enter_context(
                patch.object(winre.WinREScenario, "resolve_and_validate_target")
            )
            patches.enter_context(
                patch.object(winre.WinREScenario, "validate_winre_configuration")
            )
            patches.enter_context(
                patch.object(
                    winre.WinREScenario,
                    "prepare_artifacts",
                    side_effect=SkippedException("artifact source unavailable"),
                )
            )
            prepare = patches.enter_context(
                patch.object(winre.WinREScenario, "install_bugchecker")
            )

            with self.assertRaisesRegex(SkippedException, "artifact source"):
                case(None, node, environment, Mock())

        node.mark_dirty.assert_not_called()
        prepare.assert_not_called()

    def test_publishes_downloaded_blobs_in_the_suite_directory_layout(self) -> None:
        service = Mock()

        def blob_client(container: str, blob: str) -> Mock:
            client = Mock()
            client.download_blob.return_value.readall.return_value = (
                f"{container}/{blob}".encode()
            )
            return client

        service.get_blob_client.side_effect = blob_client
        references = tuple(winre_artifacts.ARTIFACT_BLOBS)
        with TemporaryDirectory() as tmp, patch.object(
            winre_artifacts, "ARTIFACT_BLOBS", references
        ):
            destination = Path(tmp) / "artifacts"
            winre_artifacts.prepare_artifact_files(service, destination)
            artifacts = winre_artifacts.load_artifacts(str(destination), Mock())
            for path in references:
                self.assertEqual(artifacts[Path(path).name].read_bytes(), path.encode())

            with self.assertRaises(FileExistsError):
                winre_artifacts.prepare_artifact_files(service, destination)

    def test_download_failure_does_not_publish_a_partial_directory(self) -> None:
        service = Mock()
        reader = service.get_blob_client.return_value.download_blob.return_value
        reader.readall.side_effect = [b"good", OSError("download failed")]
        with TemporaryDirectory() as tmp, patch.object(
            winre_artifacts,
            "ARTIFACT_BLOBS",
            ("bugchecker/first", "remediations/second"),
        ):
            with self.assertRaisesRegex(OSError, "download failed"):
                winre_artifacts.prepare_artifact_files(service, Path(tmp) / "out")
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_denied_blob_names_source_and_leaves_no_files(self) -> None:
        service = Mock()
        error = HttpResponseError(message="Denied")
        error.status_code = 403
        service.get_blob_client.return_value.download_blob.side_effect = error
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(
                SkippedException,
                r"bugchecker/BugChecker\.cat.*status=403",
            ):
                winre_artifacts.prepare_artifact_files(service, Path(tmp) / "out")
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_artifact_download_retries_transient_failure(self) -> None:
        payload = b"verified"
        service = Mock()
        reader = service.get_blob_client.return_value.download_blob.return_value
        reader.readall.side_effect = [
            ServiceRequestError("temporarily unavailable"),
            payload,
        ]
        with TemporaryDirectory() as tmp, patch.object(
            winre_artifacts,
            "ARTIFACT_BLOBS",
            ("bugchecker/BugChecker.cat",),
        ), patch.object(winre_retry, "sleep_with_cancellation") as retry_sleep:
            destination = Path(tmp) / "out"
            winre_artifacts.prepare_artifact_files(service, destination, Mock())

        self.assertEqual(2, reader.readall.call_count)
        retry_sleep.assert_called_once_with(60)

    def test_artifact_directory_publish_retries_windows_file_lock(self) -> None:
        source = Mock(spec=Path)
        destination = Path("artifacts")
        source.rename.side_effect = [PermissionError("locked"), None]

        with patch.object(winre_artifacts, "sleep_with_cancellation") as retry_sleep:
            winre_artifacts.publish_artifact_directory(source, destination, Mock())

        self.assertEqual(
            [call(destination), call(destination)],
            source.rename.call_args_list,
        )
        retry_sleep.assert_called_once_with(5)


class WindowsRecoveryArtifactStagingTestCase(TestCase):
    def _stage_artifacts(self, upload_error: Optional[Exception] = None) -> None:
        platform = SimpleNamespace(
            credential=Mock(),
            subscription_id="test-subscription",
            cloud=SimpleNamespace(
                suffixes=SimpleNamespace(storage_endpoint="core.windows.net")
            ),
        )
        service = Mock()
        container = service.get_container_client.return_value
        blob = container.get_blob_client.return_value
        if upload_error:
            blob.upload_blob.side_effect = upload_error

        with TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "artifact.bin"
            artifact.write_bytes(b"artifact")
            with ExitStack() as patches:
                patches.enter_context(
                    patch.object(winre_artifacts, "check_or_create_storage_account")
                )
                patches.enter_context(
                    patch.object(
                        winre_artifacts,
                        "get_storage_credential",
                        return_value={"account_key": "account-key"},
                    )
                )
                patches.enter_context(
                    patch.object(
                        winre_artifacts, "BlobServiceClient", return_value=service
                    )
                )
                patches.enter_context(
                    patch.object(
                        winre_artifacts, "generate_blob_sas", return_value="sas"
                    )
                )
                delete_storage = patches.enter_context(
                    patch.object(winre_artifacts, "delete_storage_account")
                )

                context = winre_artifacts.stage_artifacts(
                    platform,
                    "test-rg",
                    "westus3",
                    {"artifact.bin": artifact},
                    Mock(),
                )
                if upload_error:
                    with self.assertRaisesRegex(type(upload_error), str(upload_error)):
                        with context:
                            pass
                else:
                    with context as urls:
                        self.assertIn("artifact.bin", urls)

        service.close.assert_called_once_with()
        delete_storage.assert_called_once()
        self.assertEqual(
            "test-rg", delete_storage.call_args.kwargs["resource_group_name"]
        )

    def test_staged_storage_is_deleted_after_success(self) -> None:
        self._stage_artifacts()

    def test_staged_storage_is_deleted_after_failure(self) -> None:
        self._stage_artifacts(ValueError("upload failed"))

    def test_staged_storage_cleanup_runs_when_account_setup_fails(self) -> None:
        platform = SimpleNamespace(
            credential=Mock(),
            subscription_id="test-subscription",
            cloud=SimpleNamespace(
                suffixes=SimpleNamespace(storage_endpoint="core.windows.net")
            ),
        )

        with patch.object(
            winre_artifacts,
            "check_or_create_storage_account",
            side_effect=ValueError("create failed"),
        ), patch.object(winre_artifacts, "delete_storage_account") as delete_storage:
            context = winre_artifacts.stage_artifacts(
                platform,
                "test-rg",
                "westus3",
                {},
                Mock(),
            )
            with self.assertRaisesRegex(ValueError, "create failed"):
                with context:
                    pass

        delete_storage.assert_called_once()


class WindowsRecoveryScenarioVerdictTestCase(TestCase):
    def test_bugchecker_cse_failure_is_inconclusive(self) -> None:
        scenario = object.__new__(winre_scenario.WinREScenario)
        scenario.machine = SimpleNamespace(location="westus3")
        scenario.arm = Mock()
        scenario.compute = Mock()
        scenario.group = "test-rg"
        scenario.vm_name = "test-vm"
        scenario.log = Mock()
        scenario.platform = Mock()
        scenario.artifacts = {}
        scenario.urls = {}
        scenario._stack = ExitStack()

        with patch.object(winre_scenario, "_prepare_bugchecker"), patch.object(
            winre_scenario,
            "stage_artifacts",
            return_value=nullcontext({"artifact": "https://example/artifact"}),
        ), patch.object(
            winre_scenario,
            "_install_bugchecker",
            side_effect=LisaTimeoutException("extension timed out"),
        ):
            with self.assertRaisesRegex(
                SkippedException, "BugChecker could not be installed"
            ):
                scenario.install_bugchecker()

        scenario._stack.close()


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
            winre_vm._non_correcting_remediation_complete(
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
                    winre_vm._recovery_complete(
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
                    winre_vm._recovery_complete(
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
                    winre_vm._recovery_complete(
                        view, "CorrectedRemediation.exe", Mock()
                    )
                )


class WindowsRecoveryLoggingTestCase(TestCase):
    def test_structured_event_log_is_valid_deterministic_json(self) -> None:
        log = Mock()

        winre_context.log_event(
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

        with patch.object(winre_retry, "sleep_with_cancellation") as retry_sleep:
            result = winre_retry.retry_transient_operation(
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

        with patch.object(winre_retry, "sleep_with_cancellation") as retry_sleep:
            with self.assertRaisesRegex(SkippedException, "status=403"):
                winre_retry.retry_transient_operation(
                    operation,
                    "test operation",
                    Mock(),
                )

        operation.assert_called_once_with()
        retry_sleep.assert_not_called()

    def test_long_running_timeout_is_not_retried(self) -> None:
        operation = Mock(side_effect=LisaTimeoutException("operation timed out"))

        with patch.object(winre_retry, "sleep_with_cancellation") as retry_sleep:
            with self.assertRaises(LisaTimeoutException):
                winre_retry.retry_transient_operation(
                    operation,
                    "long-running operation",
                    Mock(),
                )

        operation.assert_called_once_with()
        retry_sleep.assert_not_called()

    def test_transient_operation_exhaustion_is_inconclusive(self) -> None:
        operation = Mock(side_effect=ServiceRequestError("unavailable"))

        with patch.object(winre_retry, "sleep_with_cancellation") as retry_sleep:
            with self.assertRaisesRegex(
                SkippedException,
                "did not complete after 6 transient attempts",
            ):
                winre_retry.retry_transient_operation(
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
            winre_retry, "monotonic", side_effect=clock.monotonic
        ), patch.object(winre_retry, "sleep_with_cancellation") as retry_sleep:
            with self.assertRaisesRegex(
                SkippedException,
                "could not retry within its operation timeout",
            ):
                winre_retry.retry_transient_operation(
                    operation,
                    "test operation",
                    Mock(),
                    deadline=30,
                )

        operation.assert_called_once_with()
        retry_sleep.assert_not_called()

    def test_remaining_timeout_never_exceeds_configured_maximum(self) -> None:
        with patch.object(winre_retry, "monotonic", return_value=100.0):
            remaining = winre_retry.remaining_timeout(1000.0000000000001, 900)

        self.assertEqual(900, remaining)

    def test_vm_provisioning_succeeded_returns_machine(self) -> None:
        machine = SimpleNamespace(provisioning_state="Succeeded")
        compute = Mock()
        compute.get.return_value = machine

        result = winre_vm._wait_for_vm_provisioning(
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
            winre_vm._wait_for_vm_provisioning(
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
            winre_vm, "monotonic", side_effect=clock.monotonic
        ), patch.object(winre_vm, "_sleep_with_cancellation", side_effect=clock.sleep):
            with self.assertRaisesRegex(
                LisaException, "did not reach provisioning state 'Succeeded'"
            ):
                winre_vm._wait_for_vm_provisioning(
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

        with patch.object(winre_vm, "_sleep_with_cancellation"):
            with self.assertRaisesRegex(SkippedException, "did not reliably return"):
                winre_vm._wait_for_vm_provisioning(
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

        with patch.object(winre_vm, "_sleep_with_cancellation") as retry_sleep:
            winre_vm._arm_deploy(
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

        with patch.object(winre_vm, "wait_operation"):
            winre_vm._arm_deploy(
                client,
                "test-rg",
                "test-deployment",
                {},
                {},
                Mock(),
            )
            winre_vm._arm_deploy(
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
            winre_vm, "monotonic", side_effect=clock.monotonic
        ), patch.object(winre_vm, "_sleep_with_cancellation", side_effect=clock.sleep):
            with self.assertRaisesRegex(
                SkippedException,
                "6 consecutive transient failures",
            ):
                winre_vm._wait_for(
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
            winre_vm, "monotonic", side_effect=clock.monotonic
        ), patch.object(winre_vm, "_sleep_with_cancellation", side_effect=clock.sleep):
            result = winre_vm._wait_for(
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
            winre_vm, "monotonic", side_effect=clock.monotonic
        ), patch.object(winre_vm, "_sleep_with_cancellation", side_effect=clock.sleep):
            with self.assertRaisesRegex(
                LisaException,
                "WinRE entry.*6 successful observations",
            ):
                winre_vm._wait_for(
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
            winre_vm, "monotonic", side_effect=clock.monotonic
        ), patch.object(winre_vm, "_sleep_with_cancellation", side_effect=clock.sleep):
            with self.assertRaisesRegex(LisaException, "6 successful observations"):
                winre_vm._wait_for(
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

        with patch.object(winre_vm, "_sleep_with_cancellation") as retry_sleep:
            with self.assertRaisesRegex(SkippedException, "status=403"):
                winre_vm._wait_for(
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
            winre_retry, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_retry, "sleep", side_effect=clock.sleep
        ) as bounded_sleep, patch.object(
            winre_retry, "check_cancelled"
        ) as cancellation:
            winre_retry.sleep_with_cancellation(3.2)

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

        boot_time = winre_scripts.parse_preparation_receipt(output, "operation-1")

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
        ) = winre_scripts.parse_winre_configuration_receipt(output, "operation-1")

        self.assertEqual("Enabled", status)
        self.assertEqual(location, parsed_location)
        self.assertTrue(wim_exists)

    def test_winre_configuration_script_checks_for_wim(self) -> None:
        script = winre_scripts.winre_configuration_script("operation-1")

        self.assertIn("Winre.wim", script)
        self.assertIn("Test-Path -LiteralPath $wimPath -PathType Leaf", script)

    def test_winre_configuration_retries_until_location_is_ready(self) -> None:
        location = r"\\?\GLOBALROOT\device\harddisk0\partition4\Recovery\WindowsRE"

        with patch.object(
            winre_vm,
            "_run_guest_powershell",
            return_value="receipt",
        ) as guest_command, patch.object(
            winre_vm,
            "_parse_winre_configuration_receipt",
            side_effect=[("Disabled", "", False), ("Enabled", location, True)],
        ), patch.object(
            winre_vm, "_sleep_with_cancellation"
        ) as retry_sleep:
            result = winre_vm._validate_winre_configuration(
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
            winre_vm,
            "_run_guest_powershell",
            return_value="receipt",
        ) as guest_command, patch.object(
            winre_vm,
            "_parse_winre_configuration_receipt",
            return_value=("Disabled", "", False),
        ), patch.object(
            winre_vm, "_sleep_with_cancellation"
        ) as retry_sleep:
            with self.assertRaisesRegex(
                LisaException,
                "WinRE configuration was not ready after 6 attempts",
            ):
                winre_vm._validate_winre_configuration(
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
            winre_vm,
            "_run_guest_powershell",
            return_value="receipt",
        ), patch.object(
            winre_vm,
            "_parse_winre_configuration_receipt",
            return_value=("Enabled", location, False),
        ), patch.object(
            winre_vm, "_sleep_with_cancellation"
        ):
            with self.assertRaisesRegex(LisaException, "wimExists=False"):
                winre_vm._validate_winre_configuration(
                    Mock(),
                    "test-rg",
                    "test-vm",
                    Mock(),
                )

    def test_winre_configuration_unobservable_is_inconclusive(self) -> None:
        with patch.object(
            winre_vm,
            "_run_guest_powershell",
            side_effect=LisaException("run command unavailable"),
        ), patch.object(winre_vm, "_sleep_with_cancellation"):
            with self.assertRaisesRegex(
                SkippedException, "did not return a valid WinRE configuration"
            ):
                winre_vm._validate_winre_configuration(
                    Mock(),
                    "test-rg",
                    "test-vm",
                    Mock(),
                )

    def test_remediation_transient_exhaustion_is_failure(self) -> None:
        error = SkippedException("Inconclusive: transient retries exhausted")
        error.__cause__ = ServiceRequestError("unavailable")

        with patch.object(winre_vm, "_arm_deploy", side_effect=error):
            with self.assertRaisesRegex(
                LisaException, "could not be submitted after transient retries"
            ):
                winre_vm._submit_recovery_run_command(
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
                    winre_vm,
                    "_run_test_signing_command",
                    side_effect=[previous_boot, current_boot],
                )
            )
            wait_for_extension = patches.enter_context(
                patch.object(winre_vm, "_wait_for_extension_ready")
            )
            wait_for_restart = patches.enter_context(
                patch.object(winre_vm, "wait_operation")
            )

            winre_vm._prepare_bugchecker(compute, "test-rg", "test-vm", log)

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
                    winre_vm,
                    "_run_test_signing_command",
                    side_effect=[previous_boot, current_boot],
                )
            )
            wait_for_extension = patches.enter_context(
                patch.object(winre_vm, "_wait_for_extension_ready")
            )
            wait_for_restart = patches.enter_context(
                patch.object(winre_vm, "wait_operation")
            )

            winre_vm._prepare_bugchecker(compute, "test-rg", "test-vm", Mock())

        self.assertEqual(2, run_test_signing.call_count)
        wait_for_extension.assert_called_once()
        wait_for_restart.assert_not_called()

    def test_submit_restart_does_not_repeat_ambiguous_request(self) -> None:
        compute = Mock()
        compute.begin_restart.side_effect = ServiceRequestError("response unavailable")

        restart = winre_vm._submit_restart(compute, "test-rg", "test-vm", Mock())

        self.assertIsNone(restart)
        compute.begin_restart.assert_called_once_with("test-rg", "test-vm")

    def test_prepare_bugchecker_rejects_stale_boot_time(self) -> None:
        boot_time = datetime(2026, 11, 26, 8, 30, tzinfo=timezone.utc)
        clock = WindowsRecoveryRetryTestCase._Clock()

        with patch.object(
            winre_vm,
            "_run_test_signing_command",
            return_value=boot_time,
        ), patch.object(
            winre_vm, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_vm, "_sleep_with_cancellation", side_effect=clock.sleep
        ):
            with self.assertRaisesRegex(LisaException, "newer Windows boot time"):
                winre_vm._wait_for_new_boot(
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
            winre_vm,
            "_run_test_signing_command",
            side_effect=[previous_boot, current_boot],
        ) as read_boot, patch.object(
            winre_vm, "_sleep_with_cancellation"
        ) as retry_sleep:
            result = winre_vm._wait_for_new_boot(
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
            winre_vm,
            "_run_test_signing_command",
            return_value=boot_time,
        ), patch.object(
            winre_vm, "monotonic", side_effect=clock.monotonic
        ), patch.object(
            winre_vm, "_sleep_with_cancellation", side_effect=clock.sleep
        ):
            with self.assertRaisesRegex(SkippedException, "newer Windows boot time"):
                winre_vm._wait_for_new_boot(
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
            winre_vm._raise_azure_operation_failure(error, Mock())

    def test_azure_authorization_error_is_inconclusive(self) -> None:
        error = HttpResponseError(message="Forbidden")
        error.status_code = 403

        with self.assertRaisesRegex(SkippedException, "status=403"):
            winre_vm._raise_azure_operation_failure(error, Mock())

    def test_long_running_azure_timeout_is_failure(self) -> None:
        with self.assertRaisesRegex(LisaException, "timed out"):
            winre_vm._raise_azure_operation_failure(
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

        with patch.object(winre_vm, "wait_operation", return_value=result):
            with self.assertRaisesRegex(LisaException, "test-signing command failed"):
                winre_vm._run_guest_powershell(
                    compute,
                    "test-rg",
                    "test-vm",
                    "Write-Output test",
                    "prepare",
                    Mock(),
                )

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

        summary = winre_vm._azure_error_summary(error)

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
