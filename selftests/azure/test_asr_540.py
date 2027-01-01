# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import copy
import json
import socket
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from unittest import TestCase
from unittest.mock import Mock, patch

import requests
from azure.core.credentials import AccessToken
from azure.core.exceptions import (
    HttpResponseError,
    ResourceNotFoundError,
    ServiceResponseError,
)
from azure.core.pipeline import PipelineContext, PipelineRequest
from azure.core.pipeline.policies import RetryPolicy, SansIOHTTPPolicy
from azure.core.pipeline.transport._requests_basic import RequestsTransportResponse
from azure.core.rest import HttpRequest
from azure.mgmt.compute import ComputeManagementClient
from func_timeout import FunctionTimedOut
from msrestazure.azure_cloud import AZURE_PUBLIC_CLOUD
from urllib3.exceptions import MaxRetryError, NewConnectionError

from lisa import schema
from lisa.environment import EnvironmentStatus
from lisa.microsoft.testsuites.azure.asr_540 import (
    Asr540,
    _Arm,
    _disk_inputs,
    _guest_identity,
    _RequestLoggingPolicy,
    _RunCommand,
    _RunCommandRetryPolicy,
    _Scenario,
    _Settings,
)
from lisa.microsoft.testsuites.azure.asr_540_platform import (
    AsrAzurePlatform as AzurePlatform,
)
from lisa.microsoft.testsuites.azure.asr_540_platform import (
    AsrAzurePlatformSchema as AzurePlatformSchema,
)
from lisa.microsoft.testsuites.azure.asr_540_platform import _IsolatedDeletePolicy
from lisa.microsoft.testsuites.azure.asr_540_result import AsrTestResult
from lisa.microsoft.testsuites.azure.asr_540_runner import AsrRootRunner as RootRunner
from lisa.sut_orchestrator.azure.common import (
    _generate_sas_token_for_vhd,
    get_deployable_storage_path,
    get_resource_management_client,
    get_storage_account_name,
    get_vhd_details,
)
from lisa.sut_orchestrator.azure.credential import AzureCredentialSchema
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform as CoreAzurePlatform
from lisa.sut_orchestrator.azure.transformers import _load_platform
from lisa.testselector import select_testcases
from lisa.testsuite import _call_with_timeout, get_cases_metadata
from lisa.util import LisaException, SkippedException
from lisa.variable import get_case_variables, load_variables, replace_variables
from selftests.azure.asr_540_test_data import runbook_data as _runbook_data

_VAULT = (
    "/subscriptions/sub/resourceGroups/vault-rg/providers/"
    "Microsoft.RecoveryServices/vaults/vault"
)
_PRIMARY = (
    _VAULT + "/replicationFabrics/primary/replicationProtectionContainers/primary"
)
_RECOVERY = (
    _VAULT + "/replicationFabrics/recovery/replicationProtectionContainers/recovery"
)


def _variables() -> Dict[str, Any]:
    return {"asr_540_enabled": True, "asr_recovery_location": "westus2"}


def _settings() -> _Settings:
    storage = (
        "/subscriptions/sub/resourceGroups/cache/providers/"
        "Microsoft.Storage/storageAccounts/"
    )
    network = (
        "/subscriptions/sub/resourceGroups/net/providers/"
        "Microsoft.Network/virtualNetworks/"
    )
    return _Settings(
        primary_container_id=_PRIMARY,
        recovery_container_id=_RECOVERY,
        policy_id=_VAULT + "/replicationPolicies/policy",
        primary_cache_id=storage + "primary",
        recovery_cache_id=storage + "recovery",
        recovery_network_id=network + "recovery",
        test_network_id=network + "test",
    )


def _response(
    status: int, body: Dict[str, Any], headers: Optional[Dict[str, str]] = None
) -> Mock:
    response = Mock(spec=requests.Response)
    response.status_code = status
    response.headers = headers or {}
    response.json.return_value = body
    response.text = str(body)
    return response


class Asr540SettingsTestCase(TestCase):
    @patch("lisa.sut_orchestrator.azure.platform_.SubscriptionClient")
    @patch("lisa.sut_orchestrator.azure.credential._RetryingAzureCliCredential")
    def test_cli_cache_separates_wildcard_tenant_policies(
        self, cli: Mock, subscriptions: Mock
    ) -> None:
        for first in (True, False):
            with self.subTest(first=first):
                platform = object.__new__(AzurePlatform)
                platform._approved_runner = True
                platform._log = Mock()
                platform._credentials = {}
                platform.subscription_id = "sub"
                platform.cloud = Mock()
                platform.cloud.endpoints.resource_manager = (
                    "https://management.azure.com"
                )
                expected = [Mock(), Mock()]
                cli.side_effect = expected
                for index, allow_all in enumerate((first, not first)):
                    platform._azure_runbook = AzurePlatformSchema(
                        subscription_id="sub",
                        credential=AzureCredentialSchema(
                            type="azcli" if allow_all else "asr_azcli",
                            tenant_id="11111111-2222-3333-4444-555555555555",
                            allow_all_tenants=allow_all,
                        ),
                    )
                    platform._initialize_credential()
                    self.assertIs(expected[index], platform.credential)
                    self.assertEqual(
                        ["*"] if allow_all else None,
                        cli.call_args.kwargs["additionally_allowed_tenants"],
                    )

    @patch("lisa.sut_orchestrator.azure.platform_.SubscriptionClient")
    @patch("lisa.sut_orchestrator.azure.platform_.DefaultAzureCredential")
    @patch("lisa.sut_orchestrator.azure.credential._RetryingAzureCliCredential")
    def test_pilot_rejects_missing_or_invalid_explicit_tenant(
        self, cli: Mock, ambient: Mock, subscriptions: Mock
    ) -> None:
        data = _runbook_data()
        with patch.dict(
            "os.environ", {"AZURE_TENANT_ID": "11111111-2222-3333-4444-555555555555"}
        ):
            for tenant in ("", "common", "organizations", "not-a-uuid", " ", "1" * 32):
                with self.subTest(tenant=tenant):
                    resolved = replace_variables(
                        copy.deepcopy(data),
                        load_variables(
                            data,
                            ["asr_540_enabled:true", f"asr_tenant_id:{tenant}"],
                        ),
                    )
                    platform = object.__new__(AzurePlatform)
                    platform._approved_runner = True
                    platform._azure_runbook = AzurePlatformSchema.from_dict(
                        resolved["platform"][0]["asr_azure"]
                    )
                    platform._log = Mock()
                    platform._credentials = {}
                    platform.subscription_id = "sub"
                    platform.cloud = Mock()
                    with self.assertRaisesRegex(LisaException, "explicit tenant UUID"):
                        platform._initialize_credential()
        cli.assert_not_called()
        ambient.assert_not_called()
        subscriptions.assert_not_called()

    @patch("lisa.sut_orchestrator.azure.platform_.SubscriptionClient")
    @patch("lisa.sut_orchestrator.azure.credential._RetryingAzureCliCredential")
    def test_ordinary_cli_runbooks_preserve_ambient_tenant_defaults(
        self, cli: Mock, subscriptions: Mock
    ) -> None:
        for tenant in ("", "11111111-2222-3333-4444-555555555555"):
            with self.subTest(tenant=tenant), patch.dict(
                "os.environ", {"AZURE_TENANT_ID": tenant}
            ):
                platform = object.__new__(AzurePlatform)
                platform._approved_runner = True
                platform._azure_runbook = AzurePlatformSchema(
                    subscription_id="sub",
                    credential=AzureCredentialSchema(type="azcli"),
                )
                platform._log = Mock()
                platform._credentials = {}
                platform.subscription_id = "sub"
                platform.cloud = Mock()
                platform.cloud.endpoints.resource_manager = (
                    "https://management.azure.com"
                )
                platform._initialize_credential()
                cli.assert_called_with(
                    logger=platform._log,
                    tenant_id=tenant,
                    additionally_allowed_tenants=["*"],
                )

    @patch("lisa.sut_orchestrator.azure.platform_.SubscriptionClient")
    @patch("lisa.sut_orchestrator.azure.platform_.DefaultAzureCredential")
    @patch("lisa.sut_orchestrator.azure.credential._RetryingAzureCliCredential")
    def test_runbook_uses_only_cli_credential_with_selected_tenant(
        self, cli: Mock, ambient: Mock, subscriptions: Mock
    ) -> None:
        data = _runbook_data()
        tenant = "11111111-2222-3333-4444-555555555555"
        resolved = replace_variables(
            data, load_variables(data, [f"asr_tenant_id:{tenant}"])
        )
        platform = object.__new__(AzurePlatform)
        platform._approved_runner = True
        platform._azure_runbook = AzurePlatformSchema.from_dict(
            resolved["platform"][0]["asr_azure"]
        )
        platform._log = Mock()
        platform._credentials = {}
        platform.subscription_id = "sub"
        platform.cloud = Mock()
        platform.cloud.endpoints.resource_manager = "https://management.azure.com"
        platform._initialize_credential()
        cli.assert_called_once_with(
            logger=platform._log,
            tenant_id=tenant,
            additionally_allowed_tenants=None,
        )
        ambient.assert_not_called()
        self.assertIs(cli.return_value, platform.credential)

    @patch("lisa.microsoft.testsuites.azure.asr_540._Scenario")
    def test_framework_entrypoint_uses_environment_platform(
        self, scenario: Mock
    ) -> None:
        environment = Mock()
        node = Mock()
        log = Mock()
        result = Mock(deadline=12345.0)
        Asr540.verify_asr_540(
            Mock(),
            environment=environment,
            node=node,
            log=log,
            variables=_variables(),
            result=result,
        )
        scenario.assert_called_once_with(
            environment.platform,
            environment,
            node,
            log,
            _Settings.from_variables(_variables()),
            case_deadline=result.deadline,
        )
        scenario.return_value.run.assert_called_once_with()

    @patch("lisa.microsoft.testsuites.azure.asr_540._Scenario")
    def test_setup_errors_retain_environment_but_opt_out_does_not(
        self, scenario: Mock
    ) -> None:
        for failure in ("settings", "deadline", "construction", "opt-out"):
            with self.subTest(failure=failure):
                environment = Mock(status=EnvironmentStatus.Deployed)
                variables = _variables()
                if failure == "settings":
                    variables["asr_policy_id"] = "retired-resource"
                elif failure == "opt-out":
                    variables["asr_540_enabled"] = False
                scenario.side_effect = (
                    LisaException("setup failed") if failure == "construction" else None
                )
                error = SkippedException if failure == "opt-out" else LisaException
                with self.assertRaises(error):
                    Asr540.verify_asr_540(
                        Mock(),
                        environment=environment,
                        node=Mock(),
                        log=Mock(),
                        variables=variables,
                        result=Mock(
                            deadline=None if failure == "deadline" else 12345.0
                        ),
                    )
                self.assertEqual(
                    EnvironmentStatus.Deployed
                    if failure == "opt-out"
                    else EnvironmentStatus.Bad,
                    environment.status,
                )

    def test_pilot_runbook_selects_the_preview_case(self) -> None:
        data = _runbook_data()
        metadata = get_cases_metadata()["Asr540.verify_asr_540"]
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                variables = load_variables(data, [f"asr_540_enabled:{enabled}"])
                resolved = replace_variables(copy.deepcopy(data), variables)
                root = object.__new__(RootRunner)
                root._log = Mock()
                root._runners = []
                root._runner_count = 0
                builder = Mock()
                builder.resolve.return_value = Mock(
                    testcase_raw=resolved["testcase"], transformer=[]
                )
                with patch("lisa.runner.Factory.create_by_type_name") as create:
                    runners = list(root._generate_runners(builder, variables))
                self.assertEqual(int(enabled), len(runners))
                if enabled:
                    self.assertTrue(create.call_args.kwargs["approved_root"])
                    selected = select_testcases(
                        filters=builder.resolve.return_value.testcase,
                        init_cases=[metadata],
                    )
                    self.assertEqual(
                        ["Asr540.verify_asr_540"],
                        [case.full_name for case in selected],
                    )
                else:
                    create.assert_not_called()
        self.assertEqual(
            EnvironmentStatus.Deployed, metadata.requirement.environment_status
        )
        self.assertFalse(metadata.requirement.remote_connection_required)
        self.assertFalse(data["platform"][0]["asr_azure"]["create_public_address"])
        overrides = _variables()
        overrides["asr_operation_timeout"] = 60
        case_variables = get_case_variables(
            load_variables(
                data, [f"{name}:{value}" for name, value in overrides.items()]
            )
        )
        self.assertEqual(
            _Settings.from_variables(overrides),
            _Settings.from_variables(case_variables),
        )

    def test_selects_scsi_disk_capability_without_a_disk_feature(self) -> None:
        requirement = get_cases_metadata()["Asr540.verify_asr_540"].requirement
        assert requirement.environment
        capability = schema.NodeSpace(
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.StandardSSDLRS,
                disk_controller_type=schema.DiskControllerType.SCSI,
                max_data_disk_count=1,
            )
        )
        result = requirement.environment.nodes[0].check(capability)
        self.assertTrue(result.result, result.reasons)
        capability.disk.max_data_disk_count = 0
        self.assertFalse(requirement.environment.nodes[0].check(capability).result)

    def test_requires_explicit_opt_in(self) -> None:
        with self.assertRaises(SkippedException):
            _Settings.from_variables({})

    def test_runtime_settings_need_no_existing_resources(self) -> None:
        settings = _Settings.from_variables(_variables())
        self.assertEqual("westus2", settings.recovery_location)
        self.assertEqual("", settings.primary_cache_id)

    def test_rejects_static_resource_overrides(self) -> None:
        variables = _variables()
        variables["asr_recovery_container_id"] = _RECOVERY
        with self.assertRaisesRegex(LisaException, "created at runtime"):
            _Settings.from_variables(variables)

    def test_retired_cli_overrides_remain_case_visible_and_rejected(self) -> None:
        data = _runbook_data()
        for name in (
            "primary_container_id",
            "recovery_container_id",
            "policy_id",
            "primary_cache_id",
            "recovery_cache_id",
            "recovery_network_id",
            "test_network_id",
            "recovery_subnet",
            "test_subnet",
        ):
            with self.subTest(name=name):
                variables = get_case_variables(
                    load_variables(
                        data, ["asr_540_enabled:true", f"asr_{name}:/legacy"]
                    )
                )
                with self.assertRaisesRegex(LisaException, "created at runtime"):
                    _Settings.from_variables(variables)

    def test_rejects_invalid_recovery_region(self) -> None:
        variables = _variables()
        variables["asr_recovery_location"] = "/subscriptions/other"
        with self.assertRaisesRegex(LisaException, "region name"):
            _Settings.from_variables(variables)

    def test_kernel_request_reaches_case_variables(self) -> None:
        data = _runbook_data()
        variables = get_case_variables(
            load_variables(
                data, ["asr_540_enabled:true", "asr_required_kernel:latest_6.8"]
            )
        )
        self.assertEqual(
            "latest_6.8", _Settings.from_variables(variables).required_kernel
        )

    def test_kernel_request_rejects_shell_and_package_patterns(self) -> None:
        for value in ("6.8.*", "latest", "6.8.0;reboot", "$(uname -r)", "-kernel"):
            with self.subTest(value=value), self.assertRaises(LisaException):
                _Settings.from_variables({**_variables(), "asr_required_kernel": value})

    def test_managed_disk_inputs_include_os_and_data_disks(self) -> None:
        vm = {
            "properties": {
                "storageProfile": {
                    "osDisk": {"managedDisk": {"id": "/os"}},
                    "dataDisks": [{"managedDisk": {"id": "/data"}}],
                }
            }
        }
        values = _disk_inputs(vm, "/cache", "/target")
        self.assertEqual(["/os", "/data"], [value["diskId"] for value in values])
        self.assertTrue(
            all(
                value["primaryStagingAzureStorageAccountId"] == "/cache"
                and value["recoveryResourceGroupId"] == "/target"
                for value in values
            )
        )

    def test_unmanaged_disk_is_rejected(self) -> None:
        vm = {"properties": {"storageProfile": {"osDisk": {"vhd": {"uri": "vhd"}}}}}
        with self.assertRaisesRegex(LisaException, "managed disks"):
            _disk_inputs(vm, "/cache", "/target")


class Asr540ArmTestCase(TestCase):
    @patch("lisa.microsoft.testsuites.azure.asr_540.check_cancelled")
    def test_cancellation_during_token_acquisition_never_submits(
        self, cancelled: Mock
    ) -> None:
        for cleanup in (False, True):
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                with self.subTest(cleanup=cleanup, method=method):
                    cancelled.side_effect = [None, LisaException("cancelled")]
                    self.arm.platform.credential.get_token.reset_mock()
                    with self.arm.cleanup_mode() if cleanup else nullcontext():
                        with self.assertRaisesRegex(LisaException, "cancelled"):
                            self.arm.request(method, "/test")
                    self.arm.platform.credential.get_token.assert_called_once()
                    self.arm.session.request.assert_not_called()

    def setUp(self) -> None:
        sleeper = patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        platform = Mock()
        platform.cloud.endpoints.resource_manager = "https://management.azure.com/"
        platform.credential.get_token.return_value.token = "not-a-real-token"
        self.arm = _Arm(platform, 60)
        self.arm.session = Mock()

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_request_ids_correlate_retries_without_logging_secrets(
        self, sleep: Mock
    ) -> None:
        self.arm.log = Mock()
        self.arm.session.request.side_effect = [
            requests.ReadTimeout("secret transport diagnostic"),
            _response(
                200,
                {"secret": "response body"},
                {
                    "X-MS-REQUEST-ID": "service-request",
                    "x-ms-correlation-request-id": "correlation",
                    "Authorization": "secret response header",
                },
            ),
        ]
        self.arm.get("/operation?api-version=test&sig=secret-signature")
        calls = self.arm.session.request.call_args_list
        client_id = calls[0].kwargs["headers"]["x-ms-client-request-id"]
        uuid.UUID(client_id)
        self.assertEqual(
            client_id, calls[1].kwargs["headers"]["x-ms-client-request-id"]
        )
        events = [
            json.loads(call.args[0].split("ASR HTTP: ", 1)[1])
            for call in self.arm.log.info.call_args_list
        ]
        self.assertEqual(
            ["request", "transport_error", "request", "response"],
            [event["event"] for event in events],
        )
        self.assertEqual("service-request", events[-1]["x-ms-request-id"])
        self.assertEqual("correlation", events[-1]["x-ms-correlation-request-id"])
        self.assertEqual(2, events[-1]["attempt"])
        self.assertEqual(200, events[-1]["status_code"])
        self.assertIn("elapsed_ms", events[-1])
        self.assertNotIn("secret", json.dumps(events))
        self.assertNotIn("not-a-real-token", json.dumps(events))

    def test_rejected_mutation_logs_response_ids_before_raising(self) -> None:
        self.arm.log = Mock()
        self.arm.session.request.return_value = _response(
            400, {}, {"x-ms-request-id": "failed-service-request"}
        )
        with self.assertRaises(LisaException):
            self.arm.operation("POST", "/test")
        self.assertIn("failed-service-request", self.arm.log.info.call_args.args[0])

    def test_rejects_polling_url_outside_arm(self) -> None:
        with self.assertRaisesRegex(LisaException, "outside ARM"):
            self.arm.get("https://example.invalid/operation")
        self.arm.session.request.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_waits_for_async_success(self, sleep: Mock) -> None:
        self.arm.session.request.side_effect = [
            _response(
                202, {}, {"Azure-AsyncOperation": "https://management.azure.com/op"}
            ),
            _response(200, {"status": "InProgress"}),
            _response(200, {"status": "Succeeded"}),
        ]
        self.arm.operation("POST", "/test")
        self.assertEqual(3, self.arm.session.request.call_count)
        self.assertEqual(2, sleep.call_count)

    def test_async_failure_is_not_reported_as_success(self) -> None:
        self.arm.session.request.side_effect = [
            _response(
                202, {}, {"Azure-AsyncOperation": "https://management.azure.com/op"}
            ),
            _response(200, {"status": "Failed", "error": {"code": "TestFailure"}}),
        ]
        with self.assertRaisesRegex(LisaException, "TestFailure"):
            self.arm.operation("POST", "/test")

    def test_missing_delete_poll_requires_confirmed_resource_absence(self) -> None:
        for header in ("Azure-AsyncOperation", "Location"):
            with self.subTest(header=header):
                self.arm.session.request.reset_mock()
                self.arm.session.request.side_effect = [
                    _response(202, {}, {header: "https://management.azure.com/op"}),
                    _response(404, {}),
                    _response(404, {}),
                ]
                self.arm.operation("DELETE", _VAULT, version="vault-version")
                calls = self.arm.session.request.call_args_list
                self.assertEqual(["DELETE", "GET", "GET"], [c.args[0] for c in calls])
                self.assertEqual(
                    f"https://management.azure.com{_VAULT}?api-version=vault-version",
                    calls[-1].args[1],
                )

    def test_delete_verification_retries_reads_with_delays_not_the_delete(self) -> None:
        clock = [0.0]
        self.arm.timeout = 300
        responses = iter(
            [
                _response(202, {}, {"Location": "https://management.azure.com/op"}),
                _response(404, {}),
                _response(200, {}, {"Retry-After": "0"}),
                _response(
                    200,
                    {"properties": {"provisioningState": "Deleting"}},
                    {"Retry-After": "30"},
                ),
                _response(404, {}),
            ]
        )
        sent_at = []

        def send(*args: Any, **kwargs: Any) -> Mock:
            sent_at.append(clock[0])
            return next(responses)

        self.arm.session.request.side_effect = send
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep",
            side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        ):
            self.arm.operation("DELETE", _VAULT)
        self.assertEqual([0, 15, 15, 30, 60], sent_at)
        self.assertEqual(
            ["DELETE", "GET", "GET", "GET", "GET"],
            [c.args[0] for c in self.arm.session.request.call_args_list],
        )

    def test_delete_verification_fails_after_three_delayed_retries(self) -> None:
        self.arm.timeout = 300
        self.arm.session.request.side_effect = [
            _response(202, {}, {"Location": "https://management.azure.com/op"}),
            _response(404, {}),
            *[_response(200, {}) for _ in range(4)],
        ]
        with patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep") as sleep:
            with self.assertRaisesRegex(LisaException, "still exists after 3 retries"):
                self.arm.operation("DELETE", _VAULT)
        self.assertEqual(6, self.arm.session.request.call_count)
        self.assertEqual([15, 15, 15, 15], [c.args[0] for c in sleep.call_args_list])

    def test_delete_verification_respects_the_shared_cleanup_deadline(self) -> None:
        clock = [0.0]
        self.arm.session.request.side_effect = [
            _response(202, {}, {"Location": "https://management.azure.com/op"}),
            _response(404, {}),
            _response(200, {}),
        ]
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep",
            side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        ):
            with self.arm.cleanup_mode():
                clock[0] = 40
                with self.assertRaisesRegex(LisaException, "remaining budget"):
                    self.arm.operation("DELETE", _VAULT)
        self.assertEqual(55, clock[0])
        self.assertEqual(3, self.arm.session.request.call_count)
        self.assertEqual(5, self.arm.session.request.call_args.kwargs["timeout"])

    def test_missing_status_does_not_mask_non_delete_or_rejected_delete(self) -> None:
        for method in ("POST", "PUT", "PATCH"):
            with self.subTest(method=method):
                self.arm.session.request.reset_mock()
                self.arm.session.request.side_effect = [
                    _response(202, {}, {"Location": "https://management.azure.com/op"}),
                    _response(404, {}),
                ]
                with self.assertRaisesRegex(LisaException, r"ARM GET.*404"):
                    self.arm.operation(method, _VAULT)
                self.assertEqual(2, self.arm.session.request.call_count)
        self.arm.session.request.reset_mock()
        self.arm.session.request.side_effect = [_response(404, {})]
        with self.assertRaisesRegex(LisaException, r"ARM DELETE.*404"):
            self.arm.operation("DELETE", _VAULT)
        self.arm.session.request.assert_called_once()

    def test_delete_verification_does_not_mask_permissions_or_failed_operations(
        self,
    ) -> None:
        for code in (401, 403):
            with self.subTest(code=code):
                self.arm.session.request.reset_mock()
                self.arm.session.request.side_effect = [
                    _response(202, {}, {"Location": "https://management.azure.com/op"}),
                    _response(404, {}),
                    _response(code, {}),
                ]
                with self.assertRaisesRegex(LisaException, f"ARM GET.*{code}"):
                    self.arm.operation("DELETE", _VAULT)
                self.assertEqual(3, self.arm.session.request.call_count)
        self.arm.session.request.reset_mock()
        self.arm.session.request.side_effect = [
            _response(202, {}, {"Location": "https://management.azure.com/op"}),
            _response(200, {"status": "Failed", "error": {"code": "DeleteFailed"}}),
        ]
        with self.assertRaisesRegex(LisaException, "DeleteFailed"):
            self.arm.operation("DELETE", _VAULT)
        self.assertEqual(2, self.arm.session.request.call_count)

    @patch("lisa.microsoft.testsuites.azure.asr_540.check_cancelled")
    def test_accepted_cleanup_delete_can_be_verified_after_cancellation(
        self, cancelled: Mock
    ) -> None:
        interrupted = [False]
        responses = iter(
            [
                _response(202, {}, {"Location": "https://management.azure.com/op"}),
                _response(404, {}),
                _response(404, {}),
            ]
        )

        def check() -> None:
            if interrupted[0]:
                raise LisaException("cancelled")

        def send(method: str, *args: Any, **kwargs: Any) -> Mock:
            if method == "DELETE":
                interrupted[0] = True
            return next(responses)

        cancelled.side_effect = check
        self.arm.session.request.side_effect = send
        with self.arm.cleanup_mode():
            self.arm.operation("DELETE", _VAULT)
        self.assertEqual(2, cancelled.call_count)
        self.assertEqual(
            ["DELETE", "GET", "GET"],
            [c.args[0] for c in self.arm.session.request.call_args_list],
        )

    def test_body_provisioning_polls_resource_with_original_api_version(self) -> None:
        self.arm.session.request.side_effect = [
            _response(201, {"properties": {"provisioningState": "Updating"}}),
            _response(200, {"properties": {"provisioningState": "Succeeded"}}),
        ]
        self.arm.operation("PUT", "/network", version="network-version")
        self.assertEqual(2, self.arm.session.request.call_count)
        poll = self.arm.session.request.call_args
        self.assertEqual("GET", poll.args[0])
        self.assertIn("/network?api-version=network-version", poll.args[1])

    def test_resource_poll_requires_explicit_provisioning_success(self) -> None:
        empty = _response(200, {})
        empty.content = b""
        self.arm.session.request.side_effect = [
            _response(201, {"properties": {"provisioningState": "Updating"}}),
            _response(204, {}),
            empty,
            _response(200, {}),
            _response(200, {"status": "Succeeded"}),
            _response(200, {"properties": {"provisioningState": "Succeeded"}}),
        ]
        self.arm.operation("PATCH", "/network")
        self.assertEqual(6, self.arm.session.request.call_count)

    def test_initial_provisioning_failure_without_poll_headers_is_rejected(
        self,
    ) -> None:
        for method in ("PUT", "PATCH"):
            for state in ("Failed", "Canceled"):
                with self.subTest(method=method, state=state):
                    self.arm.session.request.reset_mock()
                    self.arm.session.request.return_value = _response(
                        200, {"properties": {"provisioningState": state}}
                    )
                    with self.assertRaisesRegex(LisaException, "provisioning failed"):
                        self.arm.operation(method, "/network")
                    self.arm.session.request.assert_called_once()

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_async_poll_requires_explicit_succeeded(self, sleep: Mock) -> None:
        self.arm.session.request.side_effect = [
            _response(
                202, {}, {"Azure-AsyncOperation": "https://management.azure.com/op"}
            ),
            _response(204, {}),
            _response(200, {}),
            _response(200, {"status": "Succeeded"}),
        ]
        self.arm.operation("POST", "/test")
        self.assertEqual(4, self.arm.session.request.call_count)
        self.assertEqual(3, sleep.call_count)

    def test_async_poll_honors_acceptance_and_pending_retry_after(self) -> None:
        clock = [0.0]
        self.arm.timeout = 300
        responses = [
            _response(
                202,
                {},
                {
                    "Azure-AsyncOperation": "https://management.azure.com/op",
                    "Retry-After": "30",
                },
            ),
            _response(200, {"status": "InProgress"}, {"Retry-After": "45"}),
            _response(200, {"status": "Succeeded"}),
        ]
        sent_at = []
        self.arm.session.request.side_effect = lambda *args, **kwargs: (
            sent_at.append(clock[0]) or responses.pop(0)
        )
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep",
            side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        ):
            self.arm.operation("POST", "/test")
        self.assertEqual([0, 30, 75], sent_at)

    def test_long_retry_delay_remains_cancellable_without_early_resubmission(
        self,
    ) -> None:
        self.arm.timeout = 300
        self.arm.session.request.return_value = _response(
            429, {}, {"Retry-After": "120"}
        )
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.check_cancelled",
            side_effect=[None, None, None, LisaException("cancelled")],
        ), patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep") as sleep:
            with self.assertRaisesRegex(LisaException, "cancelled"):
                self.arm.get("/test")
        self.arm.session.request.assert_called_once()
        sleep.assert_called_once_with(15)

    def test_operation_retries_and_polls_share_submission_deadline(self) -> None:
        clock = [0.0]
        self.arm.timeout = 60
        self.arm.session.request.side_effect = [
            _response(
                202, {}, {"Azure-AsyncOperation": "https://management.azure.com/op"}
            ),
            _response(200, {"status": "InProgress"}),
            _response(503, {}, {"Retry-After": "120"}),
        ]
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep",
            side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay),
        ):
            with self.assertRaisesRegex(LisaException, "remaining budget"):
                self.arm.operation("POST", "/test")
        self.assertEqual(30, clock[0])
        self.assertLessEqual(self.arm.session.request.call_args.kwargs["timeout"], 30)

    def test_wait_rejects_late_success_and_bounds_nested_requests(self) -> None:
        clock = [0.0]

        def late() -> bool:
            clock[0] = 61
            return True

        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ):
            with self.assertRaisesRegex(LisaException, "Timed out"):
                self.arm.wait("late result", late, deadline=60)

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_retry_after_honors_long_delta_and_http_date(self, sleep: Mock) -> None:
        self.arm.timeout = 300
        for header in ("120", "Mon, 21 Dec 2026 12:02:00 GMT"):
            with self.subTest(header=header):
                self.arm.session.request.side_effect = [
                    _response(429, {}, {"Retry-After": header}),
                    _response(200, {}),
                ]
                with patch("lisa.microsoft.testsuites.azure.asr_540.datetime") as date:
                    date.now.return_value = datetime(
                        2026, 12, 21, 12, 0, tzinfo=timezone.utc
                    )
                    self.arm.get("/test")
                self.assertEqual(
                    120, sum(call.args[0] for call in sleep.call_args_list)
                )
                sleep.reset_mock()

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_location_polling_handles_empty_pending_and_success(
        self, sleep: Mock
    ) -> None:
        pending = _response(202, {})
        pending.content = b""
        succeeded = _response(200, {})
        succeeded.content = b""
        self.arm.session.request.side_effect = [
            _response(202, {}, {"Location": "https://management.azure.com/op"}),
            pending,
            succeeded,
        ]
        self.arm.operation("DELETE", "/owned-rg")
        self.assertEqual(2, sleep.call_count)
        pending.json.assert_not_called()
        succeeded.json.assert_not_called()

    def test_empty_async_status_does_not_count_as_success(self) -> None:
        invalid = _response(200, {})
        invalid.content = b""
        self.arm.session.request.side_effect = [
            _response(
                202, {}, {"Azure-AsyncOperation": "https://management.azure.com/op"}
            ),
            invalid,
        ]
        with self.assertRaisesRegex(LisaException, "empty response"):
            self.arm.operation("POST", "/test")

    def test_does_not_blindly_retry_failed_mutations(self) -> None:
        self.arm.session.request.return_value = _response(503, {})
        with self.assertRaises(LisaException):
            self.arm.operation("POST", "/test")
        self.arm.session.request.assert_called_once()

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_get_recovers_from_transient_transport_failure(self, sleep: Mock) -> None:
        for error in (
            requests.ReadTimeout("read timed out"),
            requests.ConnectionError(),
        ):
            with self.subTest(error=type(error).__name__):
                self.arm.session.request.side_effect = [
                    error,
                    _response(200, {"id": "/test"}),
                ]
                self.assertEqual({"id": "/test"}, self.arm.get("/test"))
        self.assertEqual(2, sleep.call_count)

    def test_ambiguous_mutation_transport_failure_is_never_replayed(self) -> None:
        for method in ("POST", "PATCH", "DELETE"):
            with self.subTest(method=method):
                self.arm.session.request.reset_mock()
                self.arm.session.request.side_effect = requests.ReadTimeout("timeout")
                with self.assertRaises(requests.ReadTimeout):
                    self.arm.operation(method, "/test")
                self.arm.session.request.assert_called_once()

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_get_transport_retries_are_limited(self, sleep: Mock) -> None:
        self.arm.session.request.side_effect = requests.ReadTimeout("timeout")
        with self.assertRaises(requests.ReadTimeout):
            self.arm.get("/test")
        self.assertEqual(4, self.arm.session.request.call_count)
        self.assertEqual(3, sleep.call_count)

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_dns_failure_before_mutation_submission_can_be_retried(
        self, sleep: Mock
    ) -> None:
        dns = socket.gaierror(11001, "getaddrinfo failed")
        reason = NewConnectionError(Mock(), "getaddrinfo failed")
        reason.__cause__ = dns
        error = requests.ConnectionError(
            MaxRetryError(Mock(), "/commit", reason=reason)
        )
        for method in ("GET", "POST", "DELETE"):
            with self.subTest(method=method):
                self.arm.session.request.reset_mock()
                self.arm.session.request.side_effect = [
                    error,
                    _response(200, {}),
                ]
                self.arm.request(method, "/commit")
                self.assertEqual(2, self.arm.session.request.call_count)
                calls = self.arm.session.request.call_args_list
                self.assertEqual(
                    calls[0].kwargs["headers"]["x-ms-client-request-id"],
                    calls[1].kwargs["headers"]["x-ms-client-request-id"],
                )

    def test_non_dns_connection_failure_does_not_replay_mutation(self) -> None:
        self.arm.session.request.side_effect = requests.ConnectionError(
            "connection reset after submission"
        )
        with self.assertRaises(requests.ConnectionError):
            self.arm.request("POST", "/commit")
        self.arm.session.request.assert_called_once()

    def test_mutation_read_timeout_is_not_replayed_despite_prior_dns_context(
        self,
    ) -> None:
        error = requests.ReadTimeout("response lost after submission")
        error.__cause__ = socket.gaierror(11001, "prior DNS error")
        self.arm.session.request.side_effect = error
        with self.assertRaises(requests.ReadTimeout):
            self.arm.request("POST", "/commit")
        self.arm.session.request.assert_called_once()

    def test_dns_retries_are_bounded_even_with_a_long_operation_timeout(self) -> None:
        self.arm.timeout = 7200
        self.arm.session.request.side_effect = requests.ConnectionError(
            socket.gaierror(11001, "getaddrinfo failed")
        )
        clock = [0.0]
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep",
            side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        ):
            with self.assertRaisesRegex(LisaException, "Timed out"):
                self.arm.request("POST", "/commit")
        self.assertLessEqual(clock[0], 300)

    def test_dns_retry_budget_is_rechecked_after_backoff_and_authentication(
        self,
    ) -> None:
        for backoff, auth_delay, succeeds in (
            (300, 0, False),
            (299, 1, False),
            (299, 0, True),
        ):
            with self.subTest(backoff=backoff, auth_delay=auth_delay):
                self._assert_dns_retry_budget(backoff, auth_delay, succeeds)

    def _assert_dns_retry_budget(
        self, backoff: int, auth_delay: int, succeeds: bool
    ) -> None:
        clock = [0.0]
        self.arm.timeout = 7200
        self.arm.session.request.reset_mock()
        self.arm.session.request.side_effect = [
            requests.ConnectionError(socket.gaierror(11001, "DNS failed")),
            _response(200, {}),
        ]

        def token(*args: Any, **kwargs: Any) -> AccessToken:
            if clock[0]:
                clock[0] += auth_delay
            return AccessToken("test-token", 2524608000)

        self.arm.platform.credential.get_token.side_effect = token
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep",
            side_effect=lambda _: clock.__setitem__(0, backoff),
        ):
            if succeeds:
                self.arm.request("POST", "/commit")
                self.assertEqual(
                    1, self.arm.session.request.call_args.kwargs["timeout"]
                )
            else:
                with self.assertRaisesRegex(LisaException, "Timed out"):
                    self.arm.request("POST", "/commit")
            self.assertEqual(2 if succeeds else 1, self.arm.session.request.call_count)

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_initial_vault_registration_error_is_retried_before_policy_creation(
        self, sleep: Mock
    ) -> None:
        policy = _VAULT + "/replicationPolicies/policy"
        self.arm.session.request.side_effect = [
            _response(
                400,
                {
                    "error": {
                        "code": "BadRequest",
                        "details": [{"code": "SubscriptionIdNotRegisteredWithSrs"}],
                    }
                },
            ),
            _response(404, {}),
        ]
        self.assertEqual({}, self.arm.get(policy, allow_missing=True))
        self.assertEqual(2, self.arm.session.request.call_count)
        sleep.assert_called_once()

    def test_registration_retry_does_not_hide_other_errors_or_replay_mutations(
        self,
    ) -> None:
        for method, resource, code in (
            ("GET", _VAULT + "/replicationPolicies/policy", "InvalidPolicy"),
            (
                "POST",
                _VAULT + "/replicationPolicies/policy",
                "SubscriptionIdNotRegisteredWithSrs",
            ),
            ("GET", "/other/resource", "SubscriptionIdNotRegisteredWithSrs"),
        ):
            with self.subTest(method=method, resource=resource, code=code):
                self.arm.session.request.reset_mock()
                self.arm.session.request.side_effect = None
                self.arm.session.request.return_value = _response(
                    400, {"error": {"code": code}}
                )
                with self.assertRaises(LisaException):
                    self.arm.request(method, resource)
                self.arm.session.request.assert_called_once()

    def test_vault_readiness_retry_respects_a_five_minute_budget(self) -> None:
        self.arm.timeout = 7200
        self.arm.session.request.return_value = _response(
            400, {"error": {"code": "SubscriptionIdNotRegisteredWithSrs"}}
        )
        clock = [0.0]
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep",
            side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        ):
            with self.assertRaisesRegex(LisaException, "SubscriptionIdNotRegistered"):
                self.arm.get(_VAULT + "/replicationPolicies/policy")
        self.assertLessEqual(clock[0], 300)

    def test_transport_retry_respects_shared_cleanup_deadline(self) -> None:
        self.arm.timeout = 1
        self.arm.session.request.side_effect = requests.ReadTimeout("timeout")
        clock = [0.0]

        def advance(seconds: float) -> None:
            clock[0] += seconds

        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep", side_effect=advance
        ):
            with self.arm.cleanup_mode():
                with self.assertRaisesRegex(LisaException, "Timed out"):
                    self.arm.get("/test")
        self.arm.session.request.assert_called_once()
        self.assertEqual(1, clock[0])

    def test_lists_all_pages(self) -> None:
        self.arm.session.request.side_effect = [
            _response(
                200,
                {
                    "value": [{"id": "one"}],
                    "nextLink": "https://management.azure.com/p2",
                },
            ),
            _response(200, {"value": [{"id": "two"}]}),
        ]
        self.assertEqual([{"id": "one"}, {"id": "two"}], self.arm.list("/items"))

    def test_accepted_without_polling_url_fails(self) -> None:
        self.arm.session.request.return_value = _response(202, {})
        with self.assertRaisesRegex(LisaException, "polling URL"):
            self.arm.operation("POST", "/test")

    @patch(
        "lisa.microsoft.testsuites.azure.asr_540.check_cancelled",
        side_effect=[None, None, LisaException("Tasks are cancelled")],
    )
    def test_normal_operation_polling_remains_cancellable(
        self, cancelled: Mock
    ) -> None:
        self.arm.session.request.return_value = _response(
            202, {}, {"Azure-AsyncOperation": "https://management.azure.com/op"}
        )
        with self.assertRaisesRegex(LisaException, "cancelled"):
            self.arm.operation("POST", "/test")
        self.arm.session.request.assert_called_once()
        self.assertEqual(3, cancelled.call_count)

    @patch(
        "lisa.microsoft.testsuites.azure.asr_540.check_cancelled",
    )
    def test_cleanup_polling_has_a_shared_deadline(self, cancelled: Mock) -> None:
        self.arm.timeout = 1
        self.arm.session.request.side_effect = [
            _response(202, {}, {"Location": "https://management.azure.com/op"}),
            _response(200, {"status": "InProgress"}),
        ]
        clock = [0.0]

        def advance(seconds: float) -> None:
            clock[0] += seconds

        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep", side_effect=advance
        ):
            with self.arm.cleanup_mode():
                with self.assertRaisesRegex(LisaException, "Timed out"):
                    self.arm.operation("DELETE", "/owned-rg")
                clock[0] = 1
                with self.assertRaisesRegex(LisaException, "Timed out"):
                    self.arm.get("/another-resource")
        self.assertEqual(1, self.arm.session.request.call_count)
        self.assertEqual(1, clock[0])
        self.assertEqual(2, cancelled.call_count)
        cancelled.side_effect = LisaException("Tasks are cancelled")
        with self.assertRaisesRegex(LisaException, "cancelled"):
            self.arm.get("/test")

    @patch(
        "lisa.microsoft.testsuites.azure.asr_540.check_cancelled",
        side_effect=LisaException("Tasks are cancelled"),
    )
    def test_cleanup_throttling_cannot_outlive_the_deadline(
        self, cancelled: Mock
    ) -> None:
        self.arm.timeout = 1
        self.arm.session.request.return_value = _response(
            429, {}, {"Retry-After": "120"}
        )
        clock = [0.0]

        def advance(seconds: float) -> None:
            clock[0] += seconds

        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep", side_effect=advance
        ):
            with self.arm.cleanup_mode():
                with self.assertRaisesRegex(LisaException, "Timed out"):
                    self.arm.get("/test")
        self.arm.session.request.assert_called_once()
        self.assertLessEqual(self.arm.session.request.call_args.kwargs["timeout"], 1)
        self.assertEqual(0, clock[0])
        cancelled.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_waits_for_resource_provisioning_not_just_http_success(
        self, sleep: Mock
    ) -> None:
        self.arm.session.request.side_effect = [
            _response(202, {}, {"Location": "https://management.azure.com/op"}),
            _response(200, {"properties": {"provisioningState": "Updating"}}),
            _response(200, {"properties": {"provisioningState": "Succeeded"}}),
        ]
        self.arm.operation("PUT", "/test")
        self.assertEqual(3, self.arm.session.request.call_count)
        self.assertEqual(2, sleep.call_count)


class Asr540RunCommandTestCase(TestCase):
    def test_real_sdk_rechecks_cancellation_and_deadline_after_auth(self) -> None:
        for failure in ("cancelled", "deadline", "remaining-budget"):
            with self.subTest(failure=failure):
                self._assert_sdk_auth_guard(failure)

    def _assert_sdk_auth_guard(self, failure: str) -> None:
        clock = [0.0]
        cancelled = [False]
        credential = Mock(spec=["get_token"])

        def token(*args: Any, **kwargs: Any) -> AccessToken:
            cancelled[0] = failure == "cancelled"
            clock[0] = 11 if failure == "deadline" else 9
            return AccessToken("test-token", 2524608000)

        def check() -> None:
            if cancelled[0]:
                raise LisaException("cancelled during authentication")

        def send(request: Any, **kwargs: Any) -> RequestsTransportResponse:
            for timeout in ("connection_timeout", "read_timeout"):
                self.assertLessEqual(kwargs[timeout], 1)
            response = requests.Response()
            response.status_code = 200
            response.headers["Content-Type"] = "application/json"
            response._content = json.dumps(
                self._result("ok\nLISA_RUN_COMMAND_test:0\n")
            ).encode()
            return RequestsTransportResponse(request, response)

        credential.get_token.side_effect = token
        platform = Mock(credential=credential, subscription_id="sub")
        platform.cloud.endpoints.resource_manager = "https://management.azure.com"
        guest = _RunCommand(platform, self.guest.arm)
        self.addCleanup(guest.compute.close)
        with patch.object(
            guest.compute._client._pipeline._transport, "send", side_effect=send
        ) as transport, patch(
            "lisa.microsoft.testsuites.azure.asr_540.check_cancelled",
            side_effect=check,
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ):
            if failure == "remaining-budget":
                self.assertEqual(
                    "ok", guest.run(self.vm_id, "fake-transport-only", deadline=10)
                )
                transport.assert_called_once()
            else:
                with self.assertRaisesRegex(LisaException, "cancelled|Timed out"):
                    guest.run(self.vm_id, "destructive-command", deadline=10)
                transport.assert_not_called()
        credential.get_token.assert_called_once()

    def setUp(self) -> None:
        patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep").start()
        self.guest = object.__new__(_RunCommand)
        self.guest.arm = Mock()
        self.guest.arm.get.return_value = {
            "statuses": [{"code": "PowerState/running"}],
            "vmAgent": {"statuses": [{"code": "ProvisioningState/succeeded"}]},
        }
        self.guest.compute = Mock()
        self.vm_id = (
            "/subscriptions/sub/resourceGroups/recovery/providers/"
            "Microsoft.Compute/virtualMachines/recovered"
        )
        self.uuid = patch("lisa.microsoft.testsuites.azure.asr_540.uuid.uuid4").start()
        self.uuid.return_value.hex = "test"
        self.addCleanup(patch.stopall)

    def _result(self, output: str) -> Dict[str, Any]:
        return {
            "value": [
                {"code": "ComponentStatus/StdOut/succeeded", "message": output},
                {"code": "ComponentStatus/StdErr/succeeded", "message": ""},
            ]
        }

    def test_real_sdk_propagates_logging_hooks_to_polling(self) -> None:
        log = Mock()
        platform = Mock()
        platform.cloud.endpoints.resource_manager = "https://management.azure.com"
        self.guest.arm._log_http.side_effect = _Arm(platform, 60, log)._log_http
        client = ComputeManagementClient(
            Mock(),
            "sub",
            polling_interval=0,
            authentication_policy=SansIOHTTPPolicy(),
            per_retry_policies=[_RequestLoggingPolicy(self.guest.arm)],
            retry_policy=_RunCommandRetryPolicy(),
        )
        self.addCleanup(client.close)
        self.guest.compute = client

        def send(request: Any, **kwargs: Any) -> RequestsTransportResponse:
            response = requests.Response()
            response.status_code = 202 if request.method == "POST" else 200
            response.headers["Content-Type"] = "application/json"
            response.headers["x-ms-request-id"] = "service-" + request.method
            if request.method == "POST":
                response.headers["Azure-AsyncOperation"] = (
                    "https://management.azure.com/operations/test"
                    "?api-version=test&sig=secret"
                )
            result = self._result("kernel\nLISA_RUN_COMMAND_test:0\n")
            result["status"] = "Succeeded"
            response._content = json.dumps(
                {} if request.method == "POST" else result
            ).encode()
            return RequestsTransportResponse(request, response)

        with patch.object(
            client._client._pipeline._transport, "send", side_effect=send
        ):
            self.assertEqual("kernel", self.guest.run(self.vm_id, "uname -r"))
        events = [
            json.loads(call.args[0].split("ASR HTTP: ", 1)[1])
            for call in log.info.call_args_list
        ]
        responses = [event for event in events if event["event"] == "response"]
        self.assertEqual("service-POST", responses[0]["x-ms-request-id"])
        self.assertTrue(
            any(event["resource"] == "/operations/test" for event in responses)
        )
        self.assertTrue(all(event["client_request_id"] for event in responses))
        self.assertNotIn("secret", json.dumps(events))

    def test_poll_dispatch_rechecks_deadline_and_cancellation_after_auth(self) -> None:
        for cancelled, clock in ((True, 9), (False, 11), (False, 9)):
            with self.subTest(cancelled=cancelled, clock=clock):
                request = PipelineRequest(
                    HttpRequest(
                        "GET",
                        "https://management.azure.com/operations/test",
                        headers={"x-ms-client-request-id": "test"},
                    ),
                    PipelineContext(None, connection_timeout=60, read_timeout=60),
                )
                request.context["asr_deadline"] = 10
                with patch(
                    "lisa.microsoft.testsuites.azure.asr_540.check_cancelled",
                    side_effect=LisaException("cancelled") if cancelled else None,
                ), patch(
                    "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
                    return_value=clock,
                ):
                    policy = _RequestLoggingPolicy(Mock())
                    if cancelled or clock > 10:
                        with self.assertRaisesRegex(
                            LisaException, "cancelled|Timed out"
                        ):
                            policy.on_request(request)
                    else:
                        policy.on_request(request)
                        self.assertEqual(1, request.context.options["read_timeout"])
                        self.assertEqual(
                            1, request.context.options["connection_timeout"]
                        )

    @patch("lisa.microsoft.testsuites.azure.asr_540.ComputeManagementClient")
    def test_run_command_installs_request_logging_policy(self, client: Mock) -> None:
        platform = Mock()
        platform.cloud.endpoints.resource_manager = "https://management.azure.com"
        _RunCommand(platform, self.guest.arm)
        policies = client.call_args.kwargs["per_retry_policies"]
        self.assertEqual(1, len(policies))
        self.assertIsInstance(policies[0], _RequestLoggingPolicy)
        self.assertIs(self.guest.arm, policies[0].arm)
        self.assertIsInstance(
            client.call_args.kwargs["retry_policy"], _RunCommandRetryPolicy
        )

    def test_real_sdk_never_replays_ambiguous_submission(self) -> None:
        client = ComputeManagementClient(
            Mock(),
            "sub",
            authentication_policy=SansIOHTTPPolicy(),
            retry_policy=_RunCommandRetryPolicy(),
        )
        self.addCleanup(client.close)
        self.guest.compute = client
        for status, code in (
            (status, code)
            for status in (500, 503, 504)
            for code in ("ServerError", "VMAgentStatusCommunicationError")
        ):
            with self.subTest(status=status, code=code):

                def send(
                    request: Any, status: int = status, code: str = code, **kwargs: Any
                ) -> RequestsTransportResponse:
                    response = requests.Response()
                    response.status_code = status
                    response.headers["Content-Type"] = "application/json"
                    response._content = json.dumps({"error": {"code": code}}).encode()
                    return RequestsTransportResponse(request, response)

                with patch.object(
                    client._client._pipeline._transport, "send", side_effect=send
                ) as transport:
                    with self.assertRaises(HttpResponseError):
                        self.guest.run(self.vm_id, "destructive-guest-command")
                self.assertEqual(1, transport.call_count)
                self.assertEqual("POST", transport.call_args.args[0].method)

    def test_real_sdk_still_retries_polling_gets(self) -> None:
        client = ComputeManagementClient(
            Mock(),
            "sub",
            polling_interval=0,
            authentication_policy=SansIOHTTPPolicy(),
            retry_policy=_RunCommandRetryPolicy(retry_backoff_factor=0),
        )
        self.addCleanup(client.close)
        self.guest.compute = client
        methods = []
        failed_get = False

        def send(request: Any, **kwargs: Any) -> RequestsTransportResponse:
            nonlocal failed_get
            methods.append(request.method)
            response = requests.Response()
            response.headers["Content-Type"] = "application/json"
            if request.method == "POST":
                response.status_code = 202
                response.headers[
                    "Azure-AsyncOperation"
                ] = "https://management.azure.com/operations/test?api-version=test"
                body = {}
            elif not failed_get:
                failed_get = True
                response.status_code = 503
                body = {"error": {"code": "ServerBusy"}}
            else:
                response.status_code = 200
                body = self._result("kernel\nLISA_RUN_COMMAND_test:0\n")
                body["status"] = "Succeeded"
            response._content = json.dumps(body).encode()
            return RequestsTransportResponse(request, response)

        with patch.object(
            client._client._pipeline._transport, "send", side_effect=send
        ):
            self.assertEqual("kernel", self.guest.run(self.vm_id, "uname -r"))
        self.assertEqual(1, methods.count("POST"))
        self.assertTrue(failed_get)
        self.assertGreaterEqual(methods.count("GET"), 2)

    def test_real_sdk_poll_honors_initial_and_pending_delays(self) -> None:
        self._assert_sdk_poll_budget(deadline=200, expected_times=[0, 30, 75])

    def test_real_sdk_poll_rejects_delay_exceeding_caller_budget(self) -> None:
        self._assert_sdk_poll_budget(deadline=10, expected_times=[0])

    def _assert_sdk_poll_budget(self, deadline: float, expected_times: Any) -> None:
        client = ComputeManagementClient(
            Mock(),
            "sub",
            authentication_policy=SansIOHTTPPolicy(),
            retry_policy=_RunCommandRetryPolicy(),
        )
        self.addCleanup(client.close)
        self.guest.compute = client
        clock = [0.0]
        sent_at = []

        def send(request: Any, **kwargs: Any) -> RequestsTransportResponse:
            sent_at.append(clock[0])
            response = requests.Response()
            response.headers["Content-Type"] = "application/json"
            if request.method == "POST":
                response.status_code = 202
                response.headers.update(
                    {
                        "Azure-AsyncOperation": (
                            "https://management.azure.com/operations/test"
                        ),
                        "Retry-After": "30",
                    }
                )
                body = {}
            elif len(sent_at) == 2:
                response.status_code = 200
                response.headers["Retry-After"] = "45"
                body = {"status": "InProgress"}
            else:
                response.status_code = 200
                body = self._result("kernel\nLISA_RUN_COMMAND_test:0\n")
                body["status"] = "Succeeded"
            response._content = json.dumps(body).encode()
            return RequestsTransportResponse(request, response)

        with patch.object(
            client._client._pipeline._transport, "send", side_effect=send
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep",
            side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        ):
            if deadline < 30:
                with self.assertRaisesRegex(LisaException, "remaining budget"):
                    self.guest.run(self.vm_id, "uname -r", deadline=deadline)
            else:
                self.assertEqual(
                    "kernel", self.guest.run(self.vm_id, "uname -r", deadline=deadline)
                )
        self.assertEqual(expected_times, sent_at)

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.monotonic", return_value=9)
    def test_sdk_poll_retry_cannot_sleep_past_shared_deadline(
        self, clock: Mock
    ) -> None:
        policy = _RunCommandRetryPolicy()
        settings = policy.configure_retries({"asr_deadline": 10})
        response = Mock()
        response.http_response.headers = {"Retry-After": "120"}
        transport = Mock()
        with self.assertRaisesRegex(LisaException, "Run Command retry"):
            policy.sleep(settings, transport, response)
        transport.sleep.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540.wait_operation")
    def test_checks_script_exit_code_not_just_successful_azure_operation(
        self, wait: Mock
    ) -> None:
        for output, error in (
            ("output\nLISA_RUN_COMMAND_test:3\n", "exited with 3"),
            ("Enable succeeded: Last script execution didn't finish", "exit code"),
            ("output\nLISA_RUN_COMMAND_other:0\n", "exit code"),
        ):
            with self.subTest(output=output):
                wait.return_value = self._result(output)
                self.guest.compute.reset_mock()
                with self.assertRaisesRegex(LisaException, error):
                    self.guest.run(self.vm_id, "uname -r")
                submit = self.guest.compute.virtual_machines.begin_run_command
                submit.assert_called_once()

    @patch("lisa.microsoft.testsuites.azure.asr_540.wait_operation")
    def test_runs_on_exact_recovered_vm_and_returns_only_stdout(
        self, wait: Mock
    ) -> None:
        wait.return_value = self._result("kernel\nLISA_RUN_COMMAND_test:0\n")
        self.assertEqual("kernel", self.guest.run(self.vm_id, "uname -r"))
        parameters = (
            self.guest.compute.virtual_machines.begin_run_command.call_args.kwargs
        )
        self.assertEqual("recovery", parameters["resource_group_name"])
        self.assertEqual("recovered", parameters["vm_name"])
        self.assertEqual("RunShellScript", parameters["parameters"].command_id)
        self.assertIn("/bin/bash -e -c 'uname -r'", parameters["parameters"].script[0])

    @patch("lisa.microsoft.testsuites.azure.asr_540.wait_operation")
    def test_handles_combined_linux_result_without_trusting_stderr(
        self, wait: Mock
    ) -> None:
        for exit_code, error in (
            (0, ""),
            (7, "exited with 7"),
            (None, "did not report"),
        ):
            with self.subTest(exit_code=exit_code):
                marker = (
                    f"\nLISA_RUN_COMMAND_test:{exit_code}\n"
                    if exit_code is not None
                    else ""
                )
                wait.return_value = {
                    "value": [
                        {
                            "code": "ProvisioningState/succeeded",
                            "message": (
                                f"Enable succeeded: \n[stdout]\nkernel{marker}\n"
                                "[stderr]\nLISA_RUN_COMMAND_test:0\nwarning\n"
                            ),
                        }
                    ]
                }
                if error:
                    with self.assertRaisesRegex(LisaException, error):
                        self.guest.run(self.vm_id, "uname -r")
                else:
                    self.assertEqual("kernel", self.guest.run(self.vm_id, "uname -r"))

    @patch("lisa.microsoft.testsuites.azure.asr_540.wait_operation")
    def test_guest_failure_preserves_diagnostics_without_ssh(self, wait: Mock) -> None:
        for code, output in (
            ("ComponentStatus/StdOut/succeeded", "LISA_RUN_COMMAND_test:3\n"),
            ("ComponentStatus/StdOut/failed", "agent error"),
            ("ComponentStatus/StdOut/succeeded", "no exit status"),
        ):
            with self.subTest(code=code, output=output):
                wait.return_value = {
                    "value": [
                        {"code": code, "message": output},
                        {
                            "code": "ComponentStatus/StdErr/succeeded",
                            "message": "mount: wrong fs type",
                        },
                    ]
                }
                with self.assertRaises(LisaException) as raised:
                    self.guest.run(self.vm_id, "mount /dev/disk /scratch")
                message = str(raised.exception)
                self.assertIn(self.vm_id, message)
                self.assertIn("mount /dev/disk /scratch", message)
                self.assertIn("mount: wrong fs type", message)
                self.assertIn(output.strip(), message.replace("\\n", "\n"))

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    @patch("lisa.microsoft.testsuites.azure.asr_540.wait_operation")
    def test_waits_for_guest_agent_after_failover(
        self, wait: Mock, sleep: Mock
    ) -> None:
        ready = self.guest.arm.get.return_value
        self.guest.arm.get.side_effect = [
            {"statuses": [{"code": "PowerState/running"}]},
            ready,
        ]
        wait.return_value = self._result("ok\nLISA_RUN_COMMAND_test:0\n")
        self.assertEqual("ok", self.guest.run(self.vm_id, "echo ok"))
        self.assertEqual(2, self.guest.arm.get.call_count)
        sleep.assert_called_once()

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    @patch("lisa.microsoft.testsuites.azure.asr_540.wait_operation")
    def test_retries_rejected_busy_submission_but_not_accepted_failure(
        self, wait: Mock, sleep: Mock
    ) -> None:
        response = Mock(status_code=409, headers={})
        busy = HttpResponseError(
            message="Run command execution is in progress", response=response
        )
        submit = self.guest.compute.virtual_machines.begin_run_command
        submit.side_effect = [busy, Mock()]
        wait.return_value = self._result("ok\nLISA_RUN_COMMAND_test:0\n")
        self.assertEqual("ok", self.guest.run(self.vm_id, "echo ok"))
        self.assertEqual(2, submit.call_count)
        self.assertEqual(60, sum(call.args[0] for call in sleep.call_args_list))
        submit.reset_mock(side_effect=True)
        wait.side_effect = LisaException("accepted operation timed out")
        with self.assertRaisesRegex(LisaException, "timed out"):
            self.guest.run(self.vm_id, "echo ok")
        submit.assert_called_once()

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    @patch("lisa.microsoft.testsuites.azure.asr_540.wait_operation")
    def test_busy_submission_honors_service_retry_after(
        self, wait: Mock, sleep: Mock
    ) -> None:
        response = Mock(status_code=409, headers={"Retry-After": "120"})
        busy = HttpResponseError(
            message="Run command execution is in progress", response=response
        )
        self.guest.compute.virtual_machines.begin_run_command.side_effect = [
            busy,
            Mock(),
        ]
        wait.return_value = self._result("ok\nLISA_RUN_COMMAND_test:0\n")
        self.assertEqual("ok", self.guest.run(self.vm_id, "echo ok"))
        self.assertEqual(120, sum(call.args[0] for call in sleep.call_args_list))

    @patch("lisa.microsoft.testsuites.azure.asr_540.wait_operation")
    def test_submission_caps_connect_and_read_after_readiness_consumes_budget(
        self, wait: Mock
    ) -> None:
        clock = [0.0]
        ready = self.guest.arm.get.return_value

        def finish_readiness(*args: Any, **kwargs: Any) -> Any:
            clock[0] = 0.75
            return ready

        self.guest.arm.get.side_effect = finish_readiness
        wait.return_value = self._result("ok\nLISA_RUN_COMMAND_test:0\n")
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ):
            self.guest.run(self.vm_id, "echo ok", deadline=1)
        submit = self.guest.compute.virtual_machines.begin_run_command.call_args.kwargs
        self.assertEqual(0.25, submit["connection_timeout"])
        self.assertEqual(0.25, submit["read_timeout"])
        self.assertEqual(1, submit["asr_deadline"])

    def test_does_not_retry_permission_errors(self) -> None:
        response = Mock(status_code=403, headers={})
        submit = self.guest.compute.virtual_machines.begin_run_command
        submit.side_effect = HttpResponseError(message="Forbidden", response=response)
        with self.assertRaises(HttpResponseError):
            self.guest.run(self.vm_id, "echo ok")
        submit.assert_called_once()


class Asr540ScenarioTestCase(TestCase):
    def test_report_error_does_not_replace_original_phase_failure(self) -> None:
        self.scenario.events = []
        self.scenario.source_id = "source"
        self.scenario.vault_id = "vault"
        self.scenario.bootstrap_rg = "bootstrap"
        self.scenario.infrastructure = []
        self.scenario.distro = "ubuntu"
        self.scenario.os_version = "20.04"
        self.scenario.image_kernel = "stock"
        self.scenario.kernel = "stock"
        self.scenario.source = Mock(local_log_path=Path("unused"))
        original = LisaException("original ASR failure")
        with patch.object(Path, "write_text", side_effect=OSError("disk full")):
            with self.assertRaises(LisaException) as raised:
                self.scenario._phase("failed-phase", Mock(side_effect=original))
            self.assertIs(original, raised.exception)
            self.scenario.log.exception.assert_called_once()
            with self.assertRaisesRegex(OSError, "disk full"):
                self.scenario._phase("successful-phase", Mock())

    def setUp(self) -> None:
        self.scenario = object.__new__(_Scenario)
        self.scenario.arm = Mock()
        self.scenario.arm.cleanup_mode.return_value = nullcontext()
        self.scenario.arm.wait.side_effect = lambda description, action: action()
        self.scenario.settings = _settings()
        self.scenario.case_deadline = float("inf")
        self.scenario._delete_vault = Mock()
        self.scenario.log = Mock()
        self.scenario.environment = Mock(status=EnvironmentStatus.Deployed)
        self.scenario.recovery_rg_created = False
        self.scenario.protection_started = False
        self.scenario.item_id = _PRIMARY + "/replicationProtectedItems/test"
        self.scenario.item_ids = [self.scenario.item_id]
        self.scenario.run_id = "run"
        self.scenario.name = "test"
        self.scenario.recovery_rg = "/recovery-rg"

    def test_scratch_disk_uses_guarded_operations_and_preserves_existing_disks(
        self,
    ) -> None:
        scenario = self.scenario
        scenario.source = Mock()
        scenario.source_rg = "/subscriptions/sub/resourceGroups/source"
        scenario.source_id = (
            scenario.source_rg + "/providers/Microsoft.Compute/virtualMachines/vm"
        )
        scenario.infrastructure = []
        scenario.mount = "/scratch"
        existing = [{"name": "existing", "lun": 0, "managedDisk": {"id": "/existing"}}]
        scenario._vm = Mock(
            return_value={
                "location": "centralus",
                "properties": {"storageProfile": {"dataDisks": existing}},
            }
        )
        scenario._command = Mock(return_value="sda\nsdb")
        scenario._write_data = Mock()
        platform = Mock()
        platform.cloud = AZURE_PUBLIC_CLOUD
        scenario.arm = _Arm(platform, 300)
        scenario.arm.session = Mock()

        def send(method: str, url: str, **kwargs: Any) -> Mock:
            if "/disks/" in url and url.endswith("?api-version=2023-10-02"):
                return _response(404 if method == "GET" else 201, {})
            if method == "PATCH" and url.endswith(
                "/virtualMachines/vm?api-version=2023-09-01"
            ):
                return _response(200, {})
            return _response(400, {"error": {"code": "NoRegisteredProviderFound"}})

        scenario.arm.session.request.side_effect = send
        scenario._prepare_disk()
        probe, create, attach = scenario.arm.session.request.call_args_list
        disk_id = scenario.source_rg + "/providers/Microsoft.Compute/disks/test-scratch"
        self.assertEqual(
            ["GET", "PUT", "PATCH"], [c.args[0] for c in (probe, create, attach)]
        )
        self.assertIn(disk_id, create.args[1])
        self.assertEqual(4, create.kwargs["json"]["properties"]["diskSizeGB"])
        self.assertIn(scenario.source_id, attach.args[1])
        disks = attach.kwargs["json"]["properties"]["storageProfile"]["dataDisks"]
        self.assertEqual(existing, disks[:-1])
        self.assertEqual(1, disks[-1]["lun"])
        self.assertEqual({"id": disk_id}, disks[-1]["managedDisk"])
        self.assertEqual(1, len(existing))
        scenario._write_data.assert_called_once_with(scenario.source, "source")

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    @patch("lisa.microsoft.testsuites.azure.asr_540.check_cancelled")
    def test_cancelled_disk_creation_never_dispatches_vm_attachment(
        self, cancelled: Mock, sleep: Mock
    ) -> None:
        for stage in ("before-create", "during-create", "after-create"):
            with self.subTest(stage=stage):
                self._assert_cancelled_disk_creation(stage, cancelled)

    def _assert_cancelled_disk_creation(self, stage: str, cancelled: Mock) -> None:
        scenario = self.scenario
        scenario.source = Mock()
        scenario.source_rg = "/subscriptions/sub/resourceGroups/source"
        scenario.source_id = (
            scenario.source_rg + "/providers/Microsoft.Compute/virtualMachines/vm"
        )
        scenario.infrastructure = []
        scenario.mount = "/scratch"
        scenario._vm = Mock(
            return_value={
                "location": "centralus",
                "properties": {"storageProfile": {"dataDisks": []}},
            }
        )
        scenario._command = Mock(return_value="sda")
        scenario._write_data = Mock()
        platform = Mock()
        platform.cloud = AZURE_PUBLIC_CLOUD
        scenario.arm = _Arm(platform, 300)
        scenario.arm.session = Mock()
        interrupted = stage == "before-create"

        def check() -> None:
            if interrupted:
                raise LisaException("cancelled")

        def send(method: str, url: str, **kwargs: Any) -> Mock:
            nonlocal interrupted
            if method == "PUT":
                interrupted = stage == "during-create"
                return _response(
                    202,
                    {},
                    {"Azure-AsyncOperation": "https://management.azure.com/op"},
                )
            if url.startswith("https://management.azure.com/op?"):
                interrupted = stage == "after-create"
                return _response(200, {"status": "Succeeded"})
            return _response(404, {})

        cancelled.side_effect = check
        scenario.arm.session.request.side_effect = send
        with self.assertRaisesRegex(LisaException, "cancelled"):
            scenario._prepare_disk()
        methods = [c.args[0] for c in scenario.arm.session.request.call_args_list]
        self.assertEqual(0 if stage == "before-create" else 1, methods.count("PUT"))
        self.assertNotIn("PATCH", methods)
        scenario._write_data.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.monotonic", return_value=100)
    def test_cleanup_reserves_full_budget_before_any_teardown(
        self, clock: Mock
    ) -> None:
        self.scenario._cleanup_resources = Mock()
        for deadline in (None, 100 + self.scenario.settings.operation_timeout + 30):
            self.scenario.case_deadline = deadline
            with self.assertRaisesRegex(LisaException, "full cleanup budget"):
                self.scenario._cleanup()
            self.scenario._cleanup_resources.assert_not_called()
            self.scenario.arm.cleanup_mode.assert_not_called()
        self.scenario.case_deadline = (
            100 + self.scenario.settings.operation_timeout + 31
        )
        self.scenario._cleanup()
        self.scenario._cleanup_resources.assert_called_once()

    @patch("lisa.microsoft.testsuites.azure.asr_540.get_environment_context")
    def test_provisions_all_asr_dependencies_with_owned_networks(
        self, context: Mock
    ) -> None:
        context.return_value.resource_group_is_specified = True
        self.scenario.platform = Mock(subscription_id="sub")
        self.scenario.platform.runbook.keep_environment = "failed"
        self.scenario.platform._azure_runbook.deploy = True
        self.scenario.platform._azure_runbook.isolated_shared_resources = True
        self.scenario.environment = Mock()
        self.scenario.source_id = (
            "/subscriptions/sub/resourceGroups/source/providers/"
            "Microsoft.Compute/virtualMachines/vm"
        )
        self.scenario.source_rg = "/subscriptions/sub/resourceGroups/source"
        self.scenario.recovery_rg = "/subscriptions/sub/resourceGroups/recovery"
        self.scenario.vault_id = (
            self.scenario.recovery_rg
            + "/providers/Microsoft.RecoveryServices/vaults/test"
        )
        self.scenario.infrastructure = []
        self.scenario.settings = _Settings()
        self.scenario.source = Mock()
        self.scenario.source.capability.disk.max_data_disk_count = 4
        self.scenario._vm = Mock(
            return_value={
                "location": "centralus",
                "properties": {"storageProfile": {"dataDisks": []}},
            }
        )
        network = (
            self.scenario.source_rg
            + "/providers/Microsoft.Network/virtualNetworks/source"
        )
        self.scenario._network = Mock(return_value=(network, "default"))
        self.scenario._check_bootstrap_ownership = Mock()
        self.scenario._check_guest = Mock()
        self.scenario.bootstrap_tag = "run"

        def check_egress() -> None:
            mutations = [
                call.args[1] for call in self.scenario.arm.operation.call_args_list
            ]
            self.assertTrue(any("/natGateways/" in value for value in mutations))
            self.assertNotIn(self.scenario.recovery_rg, mutations)

        self.scenario._check_guest.side_effect = check_egress
        self.scenario._network.return_value = ("/shared-network", "default")
        with self.assertRaisesRegex(LisaException, "LISA-owned source network"):
            self.scenario._provision()
        self.scenario.arm.operation.assert_not_called()
        self.scenario._network.return_value = (network, "default")

        def get_resource(resource: str, *args: Any, **kwargs: Any) -> Any:
            if resource.endswith("/subnets/default"):
                return {"properties": {"addressPrefix": "10.0.0.0/24"}}
            if resource == self.scenario.source_rg:
                return {"tags": {"lisa-isolated-run": "run"}}
            if (
                resource == self.scenario.recovery_rg
                and self.scenario.arm.operation.call_args
                and self.scenario.arm.operation.call_args.args[1] == resource
            ):
                return {"tags": {"lisa-asr-540-run": "run"}}
            return {}

        self.scenario.arm.get.side_effect = get_resource
        self.scenario._provision()
        calls = self.scenario.arm.operation.call_args_list
        resources = [call.args[1] for call in calls]
        self.assertIn(self.scenario.vault_id, resources)
        vault = next(
            call.args[2] for call in calls if call.args[1] == self.scenario.vault_id
        )
        self.assertEqual("Enabled", vault["properties"]["publicNetworkAccess"])
        policy = next(
            call.args[2]
            for call in calls
            if call.args[1] == self.scenario.settings.policy_id
        )
        self.assertEqual(
            "Disable",
            policy["properties"]["providerSpecificInput"]["multiVmSyncStatus"],
        )
        self.assertEqual(3, sum("/natGateways/" in value for value in resources))
        self.assertEqual(2, sum("/storageAccounts/" in value for value in resources))
        self.assertEqual(
            2, sum("/replicationNetworkMappings/" in value for value in resources)
        )
        self.assertEqual(
            2,
            sum(
                "/replicationProtectionContainerMappings/" in value
                for value in resources
            ),
        )
        self.assertNotEqual(
            self.scenario.settings.recovery_network_id,
            self.scenario.settings.test_network_id,
        )
        self.assertTrue(self.scenario.item_id.startswith(self.scenario.vault_id))
        self.assertEqual([self.scenario.item_id], self.scenario.item_ids)
        source_subnet = next(
            call.args[2] for call in calls if call.args[1].endswith("/subnets/default")
        )
        self.assertNotIn("defaultOutboundAccess", source_subnet["properties"])

    def test_recovery_group_collision_after_guest_check_is_not_overwritten(
        self,
    ) -> None:
        self.scenario.arm.get.return_value = {"tags": {"owner": "another-run"}}
        with self.assertRaisesRegex(LisaException, "Refusing to reuse"):
            self.scenario._create_recovery_group()
        self.scenario.arm.operation.assert_not_called()
        self.assertFalse(self.scenario.recovery_rg_created)

    def test_recovery_group_ownership_is_verified_after_creation(self) -> None:
        for group in ({}, {"tags": {"lisa-asr-540-run": "another-run"}}):
            with self.subTest(group=group):
                self.scenario.arm.get.side_effect = [{}, group]
                self.scenario.arm.operation.reset_mock()
                with self.assertRaisesRegex(LisaException, "unowned recovery group"):
                    self.scenario._create_recovery_group()
                self.scenario.arm.operation.assert_called_once()

    @patch("lisa.microsoft.testsuites.azure.asr_540.get_environment_context")
    def test_full_source_disk_capacity_fails_before_runtime_allocation(
        self, context: Mock
    ) -> None:
        context.return_value.resource_group_is_specified = True
        self.scenario.platform = Mock()
        self.scenario.platform.runbook.keep_environment = "failed"
        self.scenario.source = Mock()
        self.scenario.source.capability.disk.max_data_disk_count = 1
        self.scenario.source_id = "/source"
        self.scenario._vm = Mock(
            return_value={
                "location": "centralus",
                "properties": {"storageProfile": {"dataDisks": [{"lun": 0}]}},
            }
        )
        with self.assertRaisesRegex(LisaException, "free managed data-disk slot"):
            self.scenario._provision()
        self.scenario.arm.operation.assert_not_called()

    def test_runtime_creation_rejects_existing_resource(self) -> None:
        self.scenario.infrastructure = []
        self.scenario.arm.get.return_value = {"id": "/existing"}
        with self.assertRaisesRegex(LisaException, "Refusing to reuse"):
            self.scenario._create("/existing", {}, "test")
        self.scenario.arm.operation.assert_not_called()
        self.assertEqual([], self.scenario.infrastructure)

    def test_runtime_cleanup_removes_asr_dependencies_in_reverse_order(self) -> None:
        self.scenario.vault_id = _VAULT
        policy = _VAULT + "/replicationPolicies/policy"
        fabric = _VAULT + "/replicationFabrics/primary"
        mapping = _PRIMARY + "/replicationProtectionContainerMappings/forward"
        self.scenario.infrastructure = [
            ("/source-cache", "DELETE", ""),
            (policy, "DELETE", ""),
            (fabric, "POST", "/remove"),
            (mapping, "POST", "/remove"),
        ]
        self.scenario.arm.get.return_value = {"id": "exists"}
        _Scenario._delete_vault(self.scenario)
        self.scenario.arm.operation.assert_any_call(
            "POST",
            mapping + "/remove",
            {"properties": {"providerSpecificInput": {}}},
        )
        mutations = [
            call.args[:2] for call in self.scenario.arm.operation.call_args_list
        ]
        self.assertEqual(
            [
                ("POST", mapping + "/remove"),
                ("POST", fabric + "/remove"),
                ("DELETE", policy),
                ("DELETE", _VAULT),
            ],
            mutations,
        )

    def test_bootstrap_cleanup_rejects_unowned_group(self) -> None:
        self.scenario.bootstrap_rg = "/bootstrap"
        self.scenario.bootstrap_tag = "run"
        self.scenario.arm.get.return_value = {"tags": {"lisa-isolated-run": "other"}}
        with self.assertRaisesRegex(LisaException, "unowned bootstrap"):
            _Scenario._check_bootstrap_ownership(self.scenario)
        self.scenario.arm.operation.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540.get_environment_context")
    def test_preflight_rejects_reused_or_user_supplied_environment(
        self, context: Mock
    ) -> None:
        self.scenario.environment = Mock()
        self.scenario.platform = Mock()
        self.scenario._vm = Mock()
        for deploy, owned in ((False, True), (True, False)):
            with self.subTest(deploy=deploy, owned=owned):
                self.scenario.platform._azure_runbook.deploy = deploy
                context.return_value.resource_group_is_specified = owned
                with self.assertRaisesRegex(LisaException, "disposable"):
                    self.scenario._preflight()
        self.scenario._vm.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540.get_environment_context")
    def test_guest_os_gate_accepts_distro_families_without_using_ssh(
        self, context: Mock
    ) -> None:
        context.return_value.resource_group_is_specified = True
        self.scenario.platform = Mock(subscription_id="sub")
        self.scenario.environment = Mock()
        self.scenario.source_id = "/source"
        self.scenario.source = Mock()
        self.scenario._vm = Mock(
            return_value={
                "properties": {"storageProfile": {"diskControllerType": "NVME"}}
            }
        )
        self.scenario._command = Mock()
        for identity in ("freebsd\n14\nx86_64", "ubuntu\n24.04\naarch64", "invalid"):
            with self.subTest(identity=identity):
                self.scenario._command.return_value = identity
                with self.assertRaises(SkippedException):
                    self.scenario._check_guest()
        for distro, version in (
            ("ubuntu", "24.04"),
            ("debian", "12"),
            ("rhel", "9.6"),
            ("sles", "15.6"),
            ("sles_sap", "15.6"),
            ("ol", "9.6"),
            ("almalinux", "9.6"),
            ("rocky", "9.6"),
        ):
            with self.subTest(distro=distro):
                identity = f"{distro}\n{version}\nx86_64"
                self.assertEqual((distro, version), _guest_identity(identity))
                self.scenario._command.return_value = identity
                self.scenario._check_guest()
                with self.assertRaisesRegex(LisaException, "SCSI"):
                    self.scenario._preflight()
        self.scenario.source.execute.assert_not_called()
        self.scenario.arm.operation.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540.get_environment_context")
    def test_unsupported_guest_skips_before_runtime_resources(
        self, context: Mock
    ) -> None:
        context.return_value.resource_group_is_specified = True
        self.scenario.platform = Mock()
        self.scenario.platform.runbook.keep_environment = "failed"
        self.scenario.environment = Mock()
        self.scenario.source = Mock()
        self.scenario.source.capability.disk.max_data_disk_count = 4
        self.scenario.source_id = (
            "/source/providers/Microsoft.Compute/virtualMachines/vm"
        )
        self.scenario.source_rg = "/source"
        self.scenario.recovery_rg = "/recovery"
        self.scenario.bootstrap_tag = "run"
        self.scenario._check_bootstrap_ownership = Mock()
        self.scenario._vm = Mock(
            return_value={
                "location": "centralus",
                "properties": {"storageProfile": {"dataDisks": []}},
            }
        )
        self.scenario._network = Mock(
            return_value=("/source/providers/network", "default")
        )
        self.scenario.arm.get.side_effect = lambda resource, *args, **kwargs: (
            {"tags": {"lisa-isolated-run": "run"}} if resource == "/source" else {}
        )
        self.scenario._command = Mock(return_value="freebsd\n14\nx86_64")
        self.scenario._phase = Mock(side_effect=lambda name, action: action())
        self.scenario._runtime_network = Mock()
        with self.assertRaises(SkippedException):
            self.scenario.run()
        self.scenario._runtime_network.assert_called_once()
        self.scenario.arm.operation.assert_not_called()
        self.scenario.arm.session.close.assert_called_once()
        self.assertNotEqual(EnvironmentStatus.Bad, self.scenario.environment.status)

    def test_kernel_preparation_reboots_and_sets_new_baseline(self) -> None:
        self.scenario.source = Mock()
        self.scenario.source_id = "/source"
        self.scenario.protection_started = False
        self.scenario.distro = "ubuntu"
        self.scenario.image_kernel = "6.8.0-1070-azure"
        self.scenario.settings.required_kernel = "6.8.0-1073-azure"
        self.scenario._command = Mock(
            side_effect=[
                "LISA_ASR_KERNEL=6.8.0-1073-azure",
                "old-boot",
                "new-boot",
                "6.8.0-1073-azure",
            ]
        )
        self.scenario._prepare_kernel()
        self.assertEqual("6.8.0-1073-azure", self.scenario.kernel)
        self.scenario.arm.operation.assert_called_once_with(
            "POST", "/source/restart", version="2023-09-01"
        )
        self.scenario.source.mark_dirty.assert_called_once()

    def test_oracle_clock_preparation_is_scoped_and_reports_sync_separately(
        self,
    ) -> None:
        self.scenario.source = Mock()
        self.scenario.protection_started = False
        self.scenario._command = Mock(
            return_value="LISA_ASR_RTC=UTC\nLISA_ASR_CLOCK_SYNCHRONIZED=yes"
        )
        for distro in ("ubuntu", "debian", "rhel", "sles", "almalinux", "rocky"):
            self.scenario.distro = distro
            self.scenario._prepare_clock()
        self.scenario._command.assert_not_called()
        self.scenario.distro = "ol"
        self.scenario._prepare_clock()
        self.scenario._command.assert_called_once()
        self.scenario.source.mark_dirty.assert_called_once()
        self.scenario.log.warning.assert_not_called()
        self.scenario._command.return_value = "LISA_ASR_RTC=UTC"
        self.scenario._prepare_clock()
        self.scenario.log.warning.assert_called_once()

    def test_oracle_clock_preparation_rejects_protected_or_unverified_guest(
        self,
    ) -> None:
        self.scenario.distro = "ol"
        self.scenario.source = Mock()
        self.scenario._command = Mock(return_value="no verification")
        self.scenario.protection_started = True
        with self.assertRaisesRegex(LisaException, "protected VM"):
            self.scenario._prepare_clock()
        self.scenario._command.assert_not_called()
        self.scenario.protection_started = False
        with self.assertRaisesRegex(LisaException, "unverified"):
            self.scenario._prepare_clock()
        self.scenario._command.side_effect = LisaException("RTC conversion failed")
        with self.assertRaisesRegex(LisaException, "RTC conversion failed"):
            self.scenario._prepare_clock()

    def test_kernel_preparation_skips_reboot_for_current_release(self) -> None:
        self.scenario.source = Mock()
        self.scenario.protection_started = False
        self.scenario.distro = "rhel"
        self.scenario.image_kernel = "5.14.0-570.12.1.el9_6.x86_64"
        self.scenario.settings.required_kernel = self.scenario.image_kernel
        self.scenario._command = Mock(
            side_effect=[
                f"LISA_ASR_KERNEL={self.scenario.image_kernel}",
                self.scenario.image_kernel,
            ]
        )
        self.scenario._prepare_kernel()
        self.scenario.arm.operation.assert_not_called()
        self.assertEqual(self.scenario.image_kernel, self.scenario.kernel)

    def test_kernel_preparation_rejects_wrong_boot_or_missing_result(self) -> None:
        self.scenario.source = Mock()
        self.scenario.source_id = "/source"
        self.scenario.protection_started = False
        self.scenario.distro = "ubuntu"
        self.scenario.image_kernel = "6.8.0-1070-azure"
        self.scenario.settings.required_kernel = "6.8.0-1073-azure"
        for results, error in (
            (["no result"], "one exact release"),
            (
                [
                    "LISA_ASR_KERNEL=6.8.0-1073-azure",
                    "old-boot",
                    "new-boot",
                    "6.8.0-1070-azure",
                ],
                "expected 6.8.0-1073-azure",
            ),
        ):
            with self.subTest(results=results):
                self.scenario._command = Mock(side_effect=results)
                with self.assertRaisesRegex(LisaException, error):
                    self.scenario._prepare_kernel()

    def test_kernel_preparation_refuses_protected_vm(self) -> None:
        self.scenario.protection_started = True
        self.scenario._command = Mock()
        with self.assertRaisesRegex(LisaException, "protected VM"):
            self.scenario._prepare_kernel()
        self.scenario._command.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540.get_node_context")
    def test_guest_commands_use_node_arm_identity_not_ssh(self, context: Mock) -> None:
        context.return_value = Mock(resource_group_name="source", vm_name="original")
        self.scenario.platform = Mock(subscription_id="sub")
        self.scenario.guest = Mock()
        self.scenario.arm._request_deadline = 123.0
        node = Mock()
        self.scenario._command(node, "uname -r")
        self.scenario.guest.run.assert_called_once_with(
            "/subscriptions/sub/resourceGroups/source/providers/"
            "Microsoft.Compute/virtualMachines/original",
            "uname -r",
            deadline=123.0,
        )
        node.execute.assert_not_called()

    def test_failback_attaches_to_original_vm_resource(self) -> None:
        original_id = (
            "/subscriptions/sub/resourceGroups/source/providers/"
            "Microsoft.Compute/virtualMachines/original"
        )
        self.scenario._recovered_id = Mock(return_value=original_id.upper())
        node = Mock()
        self.scenario._attach = Mock(return_value=node)
        self.scenario._validate = Mock()
        self.scenario._vm = Mock()
        self.scenario._network = Mock(return_value=("/SOURCE-NETWORK", "SOURCE"))
        actual = self.scenario._failover(
            original_id, "/point", "/source-network", "source"
        )
        self.assertIs(node, actual)
        self.scenario._attach.assert_called_once_with(original_id.upper())
        self.scenario._validate.assert_called_once_with(node)
        self.assertEqual(
            self.scenario.item_id + "/failoverCommit",
            self.scenario.arm.operation.call_args_list[-1].args[1],
        )

    def test_wrong_failback_vm_is_rejected_before_connection_or_commit(self) -> None:
        self.scenario._recovered_id = Mock(return_value="/wrong")
        self.scenario._attach = Mock()
        with self.assertRaisesRegex(LisaException, "wrong VM"):
            self.scenario._failover("/original", "/point", "/network", "default")
        self.scenario._attach.assert_not_called()
        self.scenario.arm.operation.assert_called_once()

    def test_failover_rejects_wrong_primary_network_before_payload_or_commit(
        self,
    ) -> None:
        self.scenario._recovered_id = Mock(return_value="/expected")
        self.scenario._vm = Mock()
        self.scenario._network = Mock()
        self.scenario._attach = Mock()
        self.scenario._validate = Mock()
        for network, subnet in (("/recovery", "target"), ("/source", "original")):
            for actual in (("/wrong", subnet), (network, "wrong")):
                self.scenario.arm.operation.reset_mock()
                self.scenario._network.return_value = actual
                with self.assertRaisesRegex(LisaException, "primary NIC subnet"):
                    self.scenario._failover("/expected", "/point", network, subnet)
                self.scenario._attach.assert_not_called()
                self.scenario._validate.assert_not_called()
                self.scenario.arm.operation.assert_called_once()

    def test_reverse_replication_writes_are_validated(self) -> None:
        self.scenario.kernel = "kernel"
        self.scenario.mount = "/scratch"
        self.scenario.checksums = {"source": "first", "recovery": "second"}
        self.scenario._command = Mock(
            side_effect=[
                "kernel",
                "",
                "first /scratch/source.bin",
                "bad /scratch/recovery.bin",
            ]
        )
        with self.assertRaisesRegex(LisaException, "recovery"):
            node = Mock()
            self.scenario._validate(node)

    def test_validation_waits_for_data_disk_mount_via_run_command(self) -> None:
        self.scenario.kernel = "kernel"
        self.scenario.mount = "/scratch"
        self.scenario.checksums = {"source": "hash"}
        self.scenario._command = Mock(
            side_effect=["kernel", "", "hash /scratch/source.bin"]
        )
        node = Mock()
        self.scenario._validate(node)
        mount_script = self.scenario._command.call_args_list[1].args[1]
        self.assertIn("sleep 5", mount_script)
        self.assertTrue(mount_script.endswith("mountpoint -q /scratch"))
        node.execute.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540.Node.create")
    @patch("lisa.microsoft.testsuites.azure.asr_540.get_node_context")
    def test_attach_wraps_existing_vm_without_deploying_another(
        self, context: Mock, create: Mock
    ) -> None:
        self.scenario.platform = Mock(subscription_id="sub")
        self.scenario.source = Mock()
        self.scenario.nodes = []
        self.scenario._vm = Mock(
            return_value={
                "name": "original",
                "location": "primary",
            }
        )
        fresh_context = Mock()
        context.return_value = fresh_context
        attached = self.scenario._attach(
            "/subscriptions/sub/resourceGroups/source/providers/"
            "Microsoft.Compute/virtualMachines/original"
        )
        self.assertIs(create.return_value, attached)
        self.assertEqual("original", fresh_context.vm_name)
        self.assertEqual("source", fresh_context.resource_group_name)
        self.assertEqual("primary", fresh_context.location)
        attached.initialize.assert_not_called()
        attached.set_connection_info.assert_not_called()
        self.scenario.arm.operation.assert_not_called()
        self.assertIsNot(self.scenario.source, attached)

    def test_fresh_recovery_point_excludes_points_before_write(self) -> None:
        self.scenario.arm.list.return_value = [
            {
                "id": "/old",
                "properties": {"recoveryPointTime": "2026-01-01T00:00:00Z"},
            },
            {
                "id": "/new",
                "properties": {"recoveryPointTime": "2026-01-01T00:02:00Z"},
            },
        ]
        self.assertEqual(
            "/new",
            self.scenario._recovery_point(
                datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc)
            ),
        )

    def test_recovery_points_normalize_seven_digits_and_sort_parsed_time(self) -> None:
        self.scenario.arm.list.return_value = [
            {
                "id": "/offset-old",
                "properties": {
                    "recoveryPointTime": "2026-01-01T01:00:00.1234567+01:00"
                },
            },
            {
                "id": "/utc-new",
                "properties": {"recoveryPointTime": "2026-01-01T00:30:00.1234567Z"},
            },
        ]
        with patch("lisa.microsoft.testsuites.azure.asr_540.datetime") as date:
            date.fromisoformat.side_effect = datetime.fromisoformat
            self.assertEqual(
                "/utc-new",
                self.scenario._recovery_point(
                    datetime(2026, 1, 1, 0, 15, tzinfo=timezone.utc)
                ),
            )
        self.assertTrue(
            all(
                ".1234567" not in call.args[0]
                for call in date.fromisoformat.call_args_list
            )
        )
        self.scenario.arm.wait.assert_called_once()

    def test_health_requests_inherit_the_wait_deadline(self) -> None:
        self._assert_inherited_wait_deadline(health=True)

    def test_recovery_pagination_inherits_the_wait_deadline(self) -> None:
        self._assert_inherited_wait_deadline(health=False)

    def _assert_inherited_wait_deadline(self, health: bool) -> None:
        clock = [0.0]
        platform = Mock()
        platform.cloud.endpoints.resource_manager = "https://management.azure.com/"
        self.scenario.arm = _Arm(platform, 60)
        self.scenario.arm.session = Mock()
        calls = []

        def request(*args: Any, **kwargs: Any) -> Mock:
            calls.append(kwargs["timeout"])
            if len(calls) == 1:
                clock[0] = 44 if health else 59
                return _response(
                    200,
                    {}
                    if health
                    else {
                        "value": [],
                        "nextLink": "https://management.azure.com/next-page",
                    },
                )
            self.assertLessEqual(kwargs["timeout"], 1)
            return _response(503, {}, {"Retry-After": "2"})

        self.scenario.arm.session.request.side_effect = request
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.monotonic",
            side_effect=lambda: clock[0],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540.time.sleep",
            side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        ):
            with self.assertRaisesRegex(LisaException, "remaining budget"):
                if health:
                    self.scenario._ready()
                else:
                    self.scenario._recovery_point(datetime.now(timezone.utc))
        self.assertEqual(2, len(calls))
        self.assertEqual(59, clock[0])

    def test_test_failover_rejects_source_or_wrong_subnet_before_payload(self) -> None:
        self.scenario.source_id = "/source"
        self.scenario._recovery_point = Mock(return_value="/point")
        self.scenario._recovered_id = Mock()
        self.scenario._vm = Mock()
        self.scenario._network = Mock()
        self.scenario._attach = Mock()
        self.scenario._validate = Mock()
        self.scenario.arm.get.return_value = {"tags": {"lisa-asr-540-run": "run"}}
        for vm_id, network, subnet in (
            ("/source", self.scenario.settings.test_network_id, "default"),
            ("/test", "/wrong-network", "default"),
            ("/test", self.scenario.settings.test_network_id, "wrong-subnet"),
        ):
            self.scenario._recovered_id.return_value = vm_id
            self.scenario._network.return_value = (network, subnet)
            with self.assertRaises(LisaException):
                self.scenario._test_failover()
            self.scenario._validate.assert_not_called()
        self.scenario._recovered_id.return_value = "/test"
        self.scenario._network.return_value = (
            self.scenario.settings.test_network_id,
            "default",
        )
        self.scenario._test_failover()
        self.scenario._validate.assert_called_once()

    def test_normal_test_failover_cleanup_requires_current_ownership(self) -> None:
        for tags in (None, {}, {"lisa-asr-540-run": "other"}):
            self.scenario.arm.get.return_value = {"tags": tags}
            with self.assertRaisesRegex(LisaException, "unowned"):
                self.scenario._clean_test_failover()
        self.scenario.arm.operation.assert_not_called()
        self.scenario.arm.get.return_value = {"tags": {"lisa-asr-540-run": "run"}}
        self.scenario._clean_test_failover()
        self.scenario.arm.operation.assert_called_once()

    def test_source_reboot_requires_changed_boot_id_before_validation(self) -> None:
        self.scenario.source = Mock()
        self.scenario.source_id = "/source"
        self.scenario._command = Mock(side_effect=["old", "old", "new"])
        self.scenario._attach = Mock()
        self.scenario._validate = Mock()
        self.scenario._ready = Mock()

        def wait(description: str, action: Any) -> None:
            self.assertFalse(action())
            self.scenario._validate.assert_not_called()
            self.assertTrue(action())

        self.scenario.arm.wait.side_effect = wait
        self.scenario._reboot()
        self.scenario._validate.assert_called_once()

    def test_target_nic_uses_response_name_as_input_ipconfig_name(self) -> None:
        self.scenario._item = Mock(
            return_value={
                "properties": {
                    "providerSpecificDetails": {
                        "vmNics": [
                            {
                                "nicId": "nic",
                                "ipConfigs": [{"name": "primary", "isPrimary": True}],
                            }
                        ]
                    }
                }
            }
        )
        self.scenario._configure_target(
            "recovery", "/recovery-network", "recovery-subnet", test_failover=True
        )
        properties = self.scenario.arm.operation.call_args.args[2]["properties"]
        ipconfig = properties["vmNics"][0]["ipConfigs"][0]
        self.assertEqual("primary", ipconfig["ipConfigName"])
        self.assertEqual("recovery-subnet", ipconfig["recoverySubnetName"])
        self.assertEqual(
            self.scenario.settings.test_network_id,
            properties["selectedTfoAzureNetworkId"],
        )
        self.assertEqual(self.scenario.settings.test_subnet, ipconfig["tfoSubnetName"])

    def test_failback_does_not_reuse_recovery_region_test_network(self) -> None:
        self.scenario._item = Mock(
            return_value={
                "properties": {
                    "providerSpecificDetails": {
                        "vmNics": [
                            {
                                "nicId": "nic",
                                "ipConfigs": [{"name": "primary", "isPrimary": True}],
                            }
                        ]
                    }
                }
            }
        )
        self.scenario._configure_target("original", "/source-network", "source-subnet")
        properties = self.scenario.arm.operation.call_args.args[2]["properties"]
        self.assertEqual("original", properties["recoveryAzureVMName"])
        self.assertEqual(
            "/source-network", properties["selectedRecoveryAzureNetworkId"]
        )
        self.assertNotIn("selectedTfoAzureNetworkId", properties)
        self.assertNotIn("tfoSubnetName", properties["vmNics"][0]["ipConfigs"][0])

    def test_switch_uses_container_switchprotection_and_tracks_new_item(self) -> None:
        original_item = self.scenario.item_id
        self.scenario._vm = Mock(
            return_value={
                "properties": {
                    "storageProfile": {"osDisk": {"managedDisk": {"id": "/disk"}}}
                }
            }
        )
        self.scenario._ready = Mock(
            return_value={
                "properties": {"providerSpecificDetails": {"fabricObjectId": "/active"}}
            }
        )
        self.scenario._configure_target = Mock()
        self.scenario._switch(
            "/active",
            _RECOVERY,
            _PRIMARY,
            "/source-rg",
            "/recovery-cache",
            "original",
            "/source-network",
            "subnet",
        )
        args = self.scenario.arm.operation.call_args.args
        self.assertEqual(_PRIMARY + "/switchprotection", args[1])
        provider = args[2]["properties"]["providerSpecificDetails"]
        self.assertEqual(
            "/recovery-cache",
            provider["vmManagedDisks"][0]["primaryStagingAzureStorageAccountId"],
        )
        self.assertEqual(_PRIMARY, provider["recoveryContainerId"])
        self.assertEqual(original_item, self.scenario.item_ids[0])
        self.assertTrue(self.scenario.item_id.startswith(_RECOVERY))

    def test_cleanup_disables_before_deleting_runtime_infrastructure(self) -> None:
        self.scenario.nodes = []
        self.scenario.protection_started = True
        self.scenario.recovery_rg_created = True
        self.scenario.recovery_rg = "/owned-rg"
        self.scenario.arm.get.side_effect = [
            {"tags": {"lisa-asr-540-run": "run"}},
            {"properties": {"allowedOperations": []}},
            {},
            {"tags": {"lisa-asr-540-run": "run"}},
            {"tags": {"lisa-asr-540-run": "run"}},
        ]
        self.scenario._cleanup()
        calls = self.scenario.arm.operation.call_args_list
        self.assertEqual(self.scenario.item_id + "/remove", calls[0].args[1])
        self.assertEqual(("DELETE", "/owned-rg"), calls[1].args)

    @patch(
        "lisa.microsoft.testsuites.azure.asr_540.check_cancelled",
        side_effect=LisaException("Tasks are cancelled"),
    )
    def test_preexisting_cancellation_never_starts_cleanup(
        self, cancelled: Mock
    ) -> None:
        with self.assertRaisesRegex(LisaException, "cancelled"):
            self.scenario._cleanup()
        self.scenario.arm.cleanup_mode.assert_not_called()
        self.scenario.arm.operation.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_disable_waits_for_extension_updates_after_failed_enable(
        self, sleep: Mock
    ) -> None:
        platform = Mock()
        platform.cloud.endpoints.resource_manager = "https://management.azure.com/"
        self.scenario.arm = _Arm(platform, 60)
        self.scenario.arm.session = Mock()
        self.scenario.arm.session.request.side_effect = [
            _response(
                200,
                {
                    "properties": {
                        "providerSpecificDetails": {"fabricObjectId": "/source"},
                        "allowedOperations": ["DisableProtection"],
                    }
                },
            ),
            _response(200, {"properties": {"provisioningState": "Updating"}}),
            _response(200, {"properties": {"provisioningState": "Succeeded"}}),
            _response(200, {}),
            _response(404, {}),
        ]
        self.scenario._disable(self.scenario.item_id)
        requests = self.scenario.arm.session.request.call_args_list
        self.assertEqual(
            ["GET", "GET", "GET", "POST", "GET"], [call.args[0] for call in requests]
        )
        self.assertEqual(
            "https://management.azure.com/source",
            requests[2].args[1].split("?")[0],
        )
        self.assertTrue(requests[3].args[1].split("?")[0].endswith("/remove"))
        sleep.assert_called_once()

    @patch(
        "lisa.microsoft.testsuites.azure.asr_540.check_cancelled",
    )
    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_cancellation_finishes_accepted_cleanup_but_retains_other_resources(
        self, sleep: Mock, cancelled: Mock
    ) -> None:
        platform = Mock()
        platform.cloud.endpoints.resource_manager = "https://management.azure.com/"
        self.scenario.arm = _Arm(platform, 60)
        self.scenario.arm.session = Mock()
        self.scenario.nodes = []
        self.scenario.protection_started = True
        self.scenario.recovery_rg_created = True
        self.scenario.recovery_rg = "/owned-rg"
        interrupted = [False]

        def check() -> None:
            if interrupted[0]:
                raise LisaException("Tasks are cancelled")

        cancelled.side_effect = check
        accepted = _response(202, {}, {"Location": "https://management.azure.com/op"})
        running = _response(200, {"status": "InProgress"})
        succeeded = _response(200, {"status": "Succeeded"})
        responses = iter(
            [
                _response(200, {"tags": {"lisa-asr-540-run": "run"}}),
                _response(
                    200, {"properties": {"allowedOperations": ["TestFailoverCleanup"]}}
                ),
                _response(200, {"tags": {"lisa-asr-540-run": "run"}}),
                accepted,
                running,
                succeeded,
            ]
        )

        def send(method: str, *args: Any, **kwargs: Any) -> Mock:
            response = next(responses)
            if method == "POST":
                interrupted[0] = True
            return response

        self.scenario.arm.session.request.side_effect = send
        with self.assertRaisesRegex(LisaException, "resources retained.*cancelled"):
            self.scenario._cleanup()
        mutations = [
            (call.args[0], call.args[1].split("?")[0])
            for call in self.scenario.arm.session.request.call_args_list
            if call.args[0] != "GET"
        ]
        endpoint = "https://management.azure.com"
        self.assertEqual(
            [
                ("POST", endpoint + self.scenario.item_id + "/testFailoverCleanup"),
            ],
            mutations,
        )
        self.assertEqual(6, self.scenario.arm.session.request.call_count)
        self.assertEqual(2, sleep.call_count)
        with self.assertRaisesRegex(LisaException, "cancelled"):
            self.scenario.arm.get("/test")

    @patch("lisa.microsoft.testsuites.azure.asr_540.time.sleep")
    def test_terminal_vm_failure_does_not_exhaust_disable_cleanup(
        self, sleep: Mock
    ) -> None:
        platform = Mock()
        platform.cloud.endpoints.resource_manager = "https://management.azure.com/"
        self.scenario.arm = _Arm(platform, 60)
        self.scenario.arm.session = Mock()
        self.scenario.arm.session.request.side_effect = [
            _response(
                200,
                {
                    "properties": {
                        "providerSpecificDetails": {"fabricObjectId": "/source"},
                        "allowedOperations": ["DisableProtection"],
                    }
                },
            ),
            _response(200, {"properties": {"provisioningState": "Failed"}}),
            _response(200, {}),
            _response(404, {}),
        ]
        self.scenario._disable(self.scenario.item_id)
        mutations = [
            call
            for call in self.scenario.arm.session.request.call_args_list
            if call.args[0] != "GET"
        ]
        self.assertEqual(1, len(mutations))
        self.assertEqual("POST", mutations[0].args[0])
        self.assertTrue(mutations[0].args[1].split("?")[0].endswith("/remove"))
        sleep.assert_not_called()

    def test_cleanup_rejects_recovery_group_without_ownership_tag(self) -> None:
        self.scenario.nodes = []
        self.scenario.protection_started = True
        self.scenario.recovery_rg_created = True
        self.scenario.recovery_rg = "/other-rg"
        self.scenario._disable = Mock()
        for group in ({}, {"tags": {}}, {"tags": {"lisa-asr-540-run": "other"}}):
            self.scenario.arm.get.return_value = group
            with self.assertRaisesRegex(LisaException, "unowned"):
                self.scenario._cleanup()
        self.scenario._disable.assert_not_called()
        self.scenario.arm.operation.assert_not_called()

    def test_cleanup_rechecks_ownership_before_deleting_group(self) -> None:
        self.scenario.nodes = []
        self.scenario.protection_started = True
        self.scenario.recovery_rg_created = True
        self.scenario._disable = Mock()
        self.scenario.arm.get.side_effect = [
            {"tags": {"lisa-asr-540-run": "run"}},
            {"tags": {"lisa-asr-540-run": "other"}},
        ]
        with self.assertRaisesRegex(LisaException, "unowned"):
            self.scenario._cleanup()
        self.scenario._disable.assert_called_once()
        self.scenario.arm.operation.assert_not_called()

    def test_cleanup_rechecks_ownership_after_vault_teardown(self) -> None:
        self.scenario.nodes = []
        self.scenario.protection_started = True
        self.scenario.recovery_rg_created = True
        self.scenario._disable = Mock()
        self.scenario._delete_vault = Mock()
        owned = {"tags": {"lisa-asr-540-run": "run"}}
        self.scenario.arm.get.side_effect = [
            owned,
            owned,
            {"tags": {"lisa-asr-540-run": "other"}},
        ]
        with self.assertRaisesRegex(LisaException, "unowned"):
            self.scenario._cleanup()
        self.scenario._delete_vault.assert_called_once()
        self.scenario.arm.operation.assert_not_called()

    def test_cleanup_retains_recovery_resources_if_disable_fails(self) -> None:
        self.scenario.nodes = []
        self.scenario.protection_started = True
        self.scenario.recovery_rg_created = True
        self.scenario.recovery_rg = "/owned-rg"
        self.scenario.arm.get.return_value = {
            "tags": {"lisa-asr-540-run": "run"},
            "properties": {"allowedOperations": []},
        }
        self.scenario.arm.operation.side_effect = LisaException("disable failed")
        with self.assertRaisesRegex(LisaException, "retained"):
            self.scenario._cleanup()
        self.scenario.arm.operation.assert_called_once()

    def test_connection_close_failure_does_not_prevent_disable(self) -> None:
        node = Mock()
        node.close.side_effect = LisaException("SSH close failed")
        self.scenario.nodes = [node]
        self.scenario.protection_started = True
        self.scenario.recovery_rg_created = False
        self.scenario.arm.get.side_effect = [
            {"tags": {"lisa-asr-540-run": "run"}},
            {"properties": {"allowedOperations": []}},
            {},
        ]
        self.scenario._cleanup()
        self.assertEqual(
            self.scenario.item_id + "/remove",
            self.scenario.arm.operation.call_args.args[1],
        )

    def test_failed_flow_preserves_runtime_resources(self) -> None:
        self.scenario.source_id = "/source"
        self.scenario.source_rg = "/source-rg"
        self.scenario.recovery_rg = "/recovery-rg"
        self.scenario._phase = Mock(side_effect=lambda name, action: action())
        self.scenario._preflight = Mock()
        self.scenario._provision = Mock()
        self.scenario._prepare_disk = Mock()
        self.scenario._enable = Mock(side_effect=LisaException("enable failed"))
        self.scenario._cleanup = Mock()
        with self.assertRaisesRegex(LisaException, "enable failed"):
            self.scenario.run()
        self.scenario._cleanup.assert_not_called()
        self.assertEqual(EnvironmentStatus.Bad, self.scenario.environment.status)
        self.scenario.arm.session.close.assert_called_once()

    def test_skip_after_runtime_allocation_retains_environment(self) -> None:
        self.scenario.recovery_rg_created = True
        self.scenario._phase = Mock(side_effect=SkippedException("late skip"))
        with self.assertRaises(SkippedException):
            self.scenario.run()
        self.assertEqual(EnvironmentStatus.Bad, self.scenario.environment.status)

    @patch("lisa.microsoft.testsuites.azure.asr_540.get_node_context")
    def test_full_flow_returns_to_original_vm_and_switches_both_ways(
        self, context: Mock
    ) -> None:
        context.return_value.vm_name = "original"
        self.scenario.source = Mock()
        self.scenario.source_id = "/source-vm"
        self.scenario.source_rg = "/source-rg"
        self.scenario.source_network_id = "/source-network"
        self.scenario.source_subnet = "source-subnet"
        self.scenario.recovery_rg = "/recovery-rg"
        self.scenario._phase = Mock(side_effect=lambda name, action: action())
        for name in (
            "_provision",
            "_preflight",
            "_prepare_disk",
            "_enable",
            "_reboot",
            "_test_failover",
            "_switch",
            "_cleanup",
        ):
            setattr(self.scenario, name, Mock())
        self.scenario._recovery_point = Mock(return_value="/fresh-point")
        self.scenario._failover = Mock(return_value=Mock())
        self.scenario._write_data = Mock(return_value=datetime.now(timezone.utc))
        self.scenario.run()
        self.assertEqual(2, self.scenario._failover.call_count)
        self.assertEqual(
            (
                self.scenario.settings.recovery_network_id,
                self.scenario.settings.recovery_subnet,
            ),
            self.scenario._failover.call_args_list[0].args[2:],
        )
        self.assertEqual(
            ("/source-vm", "/fresh-point", "/source-network", "source-subnet"),
            self.scenario._failover.call_args_list[-1].args,
        )
        self.assertEqual(2, self.scenario._switch.call_count)
        self.assertEqual("/source-rg", self.scenario._switch.call_args_list[0].args[3])
        self.assertEqual("/source-vm", self.scenario._switch.call_args_list[1].args[0])
        self.scenario._cleanup.assert_called_once()

    def test_requested_kernel_precedes_disk_preparation_and_replication(self) -> None:
        self.scenario.settings.required_kernel = "latest_6.8"
        phases = []
        self.scenario._phase = Mock(
            side_effect=lambda name, action: phases.append(name)
        )
        self.scenario.recovery_rg = "/recovery"
        self.scenario.run()
        self.assertLess(phases.index("preflight"), phases.index("prepare_kernel"))
        self.assertLess(
            phases.index("prepare_kernel"), phases.index("prepare_scratch_data")
        )
        self.assertLess(
            phases.index("prepare_kernel"), phases.index("enable_replication")
        )


class Asr540IsolatedPlatformTestCase(TestCase):
    def test_disk_size_error_does_not_modify_or_redeploy_an_isolated_group(
        self,
    ) -> None:
        self.platform._bump_osdisk_size_in_parameters = Mock(return_value=True)
        self.platform._deploy = Mock()
        error = (
            "The specified disk size 30 GB is smaller than the size of the "
            "corresponding disk in the VM image: 64 GB."
        )
        self.assertFalse(
            self.platform._maybe_retry_with_bumped_osdisk_size(
                error, "eastus", {}, Mock(), Mock(), 1
            )
        )
        self.platform._bump_osdisk_size_in_parameters.assert_not_called()
        self.platform._deploy.assert_not_called()

    def test_isolated_sdk_deletes_retain_on_authentication_cancellation(self) -> None:
        for group in ("source", "bootstrap"):
            self._assert_isolated_sdk_delete(group, "authentication")

    def test_isolated_sdk_deletes_never_replay_ambiguous_submissions(self) -> None:
        for group in ("source", "bootstrap"):
            for phase in ("response", "connection"):
                with self.subTest(group=group, phase=phase):
                    self._assert_isolated_sdk_delete(group, phase)

    def _assert_isolated_sdk_delete(self, group: str, phase: str) -> None:
        cancelled = [False]
        credential = Mock(spec=["get_token"])

        def token(*args: Any, **kwargs: Any) -> AccessToken:
            if phase == "authentication":
                cancelled[0] = True
            return AccessToken("test-token", 2524608000)

        def check() -> None:
            if cancelled[0]:
                raise LisaException("cancelled")

        def send(request: Any, **kwargs: Any) -> RequestsTransportResponse:
            self.assertEqual("DELETE", request.method)
            self.assertNotIn("lisa_isolated_delete", kwargs)
            if phase == "connection":
                raise ServiceResponseError("response lost after submission")
            response = requests.Response()
            response.status_code = 503
            response.headers["Content-Type"] = "application/json"
            response._content = b'{"error":{"code":"ServerBusy"}}'
            return RequestsTransportResponse(request, response)

        credential.get_token.side_effect = token
        policy = RetryPolicy()
        client = get_resource_management_client(
            credential,
            "sub",
            AZURE_PUBLIC_CLOUD,
            retry_policy=policy,
            per_retry_policies=[
                _IsolatedDeletePolicy(self.platform._guard_isolated_delete)
            ],
        )
        self.addCleanup(client.close)
        self.platform._rm_client = client
        self.platform.runbook.keep_environment = "failed"
        self.platform._isolated_environment_groups = set()
        self.platform._isolated_delete_failures.clear()
        with patch.object(
            client._client._pipeline._transport, "send", side_effect=send
        ) as transport, patch.object(policy, "sleep") as sleep, patch.object(
            type(client.resource_groups),
            "get",
            return_value=Mock(tags={"lisa-isolated-run": "run"}),
        ) as ownership, patch.object(
            type(client.resource_groups), "check_existence", return_value=True
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540_platform.check_cancelled",
            side_effect=check,
        ):

            def delete() -> None:
                if group == "source":
                    self.platform._delete_isolated_source_group("source-one")
                else:
                    self.platform._cleanup()

            if phase == "authentication":
                delete()
            else:
                with self.assertRaises(
                    (LisaException, HttpResponseError, ServiceResponseError)
                ):
                    delete()
                ownership.return_value.tags = {"lisa-isolated-run": "another-run"}
                with self.assertRaises(LisaException):
                    delete()
                self.assertEqual(2, ownership.call_count)
            sleep.assert_not_called()
        self.assertEqual(0 if phase == "authentication" else 1, transport.call_count)
        if phase == "authentication":
            self.assertFalse(self.platform._isolated_delete_failures)
            self.assertEqual("always", self.platform.runbook.keep_environment)

    @patch("lisa.sut_orchestrator.azure.common.find_storage_account")
    @patch("lisa.sut_orchestrator.azure.common.get_vhd_details_by_resource_graph")
    @patch("lisa.microsoft.testsuites.azure.asr_540_platform.get_storage_client")
    def test_isolated_staged_vhd_resolves_without_graph_or_cached_inventory(
        self, storage: Mock, graph: Mock, cached: Mock
    ) -> None:
        self.platform.subscription_id = "sub"
        self.platform.cloud = Mock()
        self.platform.credential = Mock()
        self.platform._azure_runbook = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
            shared_resource_group_name="bootstrap",
        )
        storage.return_value.storage_accounts.get_properties.return_value = Mock(
            id="/subscriptions/sub/resourceGroups/bootstrap/providers/"
            "Microsoft.Storage/storageAccounts/staged",
            location="centralus",
        )
        details = get_vhd_details(
            self.platform, "https://staged.blob.core.windows.net/images/opaque.vhd"
        )
        self.assertEqual("bootstrap", details["resource_group_name"])
        self.assertEqual("staged", details["account_name"])
        self.assertEqual("opaque.vhd", details["blob_name"])
        storage.return_value.storage_accounts.get_properties.assert_called_once_with(
            "bootstrap", "staged"
        )
        graph.assert_not_called()
        cached.assert_not_called()

    @patch("lisa.sut_orchestrator.azure.common.copy_vhd_to_storage")
    @patch("lisa.sut_orchestrator.azure.common.check_or_create_storage_account")
    def test_staged_blob_name_never_persists_signed_url_material(
        self, create: Mock, copy_vhd: Mock
    ) -> None:
        self.platform.subscription_id = "sub"
        self.platform.cloud = Mock()
        self.platform.credential = Mock()
        self.platform._azure_runbook = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
            shared_resource_group_name="bootstrap",
        )
        signed = (
            "https://artifact.blob.core.windows.net/images/candidate.vhd"
            "?sv=2020-04-08&se=2030-01-01&sig=private-credential-material"
        )
        copy_vhd.return_value = "https://staged/blob.vhd"
        get_deployable_storage_path(self.platform, signed, "centralus", Mock())
        self.assertEqual(signed, copy_vhd.call_args.args[2])
        destination = copy_vhd.call_args.args[3]
        self.assertNotIn("private-credential-material", destination)
        self.assertNotIn("candidate", destination)
        self.assertNotIn("sig", destination)

    @patch("lisa.sut_orchestrator.azure.common.get_blob_service_client")
    @patch("lisa.sut_orchestrator.azure.common.generate_user_delegation_sas_token")
    def test_source_vhd_container_lookup_never_creates_artifact_resources(
        self, sas: Mock, blob_service: Mock
    ) -> None:
        self.platform._azure_runbook = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
        )
        self.platform.cloud = Mock()
        self.platform.credential = Mock()
        container = blob_service.return_value.get_container_client.return_value
        container.exists.return_value = False
        with self.assertRaisesRegex(LisaException, "does not exist"):
            _generate_sas_token_for_vhd(
                self.platform,
                {
                    "account_name": "artifact",
                    "container_name": "missing",
                    "blob_name": "os.vhd",
                },
            )
        container.create_container.assert_not_called()
        sas.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540_platform.wait_operation")
    def test_isolated_deletions_have_bounded_named_waits(self, wait: Mock) -> None:
        def timeout(operation: Any, time_out: int, failure_identity: str) -> None:
            self.assertEqual(1800, time_out)
            raise LisaException(f"{failure_identity} timed out")

        wait.side_effect = timeout
        self.groups.check_existence.return_value = True
        with self.assertRaisesRegex(LisaException, "source-one"):
            self.platform._delete_isolated_source_group("source-one")
        self.assertIn("source-one", self.platform._isolated_delete_failures)
        self.platform._isolated_delete_failures.clear()
        self.groups.check_existence.return_value = False
        with self.assertRaisesRegex(LisaException, "bootstrap"):
            self.platform._cleanup()
        self.assertEqual(2, wait.call_count)

    @patch("lisa.microsoft.testsuites.azure.asr_540_platform.check_cancelled")
    def test_cancellation_after_bootstrap_ownership_check_retains_group(
        self, cancelled: Mock
    ) -> None:
        cancelled.side_effect = LisaException("cancelled")
        self.platform._cleanup()
        self.groups.get.assert_called_once_with("bootstrap")
        self.groups.begin_delete.assert_not_called()
        self.assertFalse(self.platform._isolated_delete_failures)
        self.assertEqual("always", self.platform.runbook.keep_environment)

    @patch("lisa.microsoft.testsuites.azure.asr_540_platform.check_cancelled")
    def test_cancellation_during_group_checks_retains_without_delete_failure(
        self, cancelled: Mock
    ) -> None:
        self.groups.check_existence.return_value = True
        cancelled.side_effect = LisaException("cancelled")
        self.platform._delete_isolated_source_group("source-one")
        self.groups.begin_delete.assert_not_called()
        self.assertFalse(self.platform._isolated_delete_failures)
        self.assertEqual("always", self.platform.runbook.keep_environment)

    @patch(
        "lisa.microsoft.testsuites.azure.asr_540_platform."
        "get_resource_management_client"
    )
    @patch("lisa.sut_orchestrator.azure.platform_.check_or_create_resource_group")
    def test_bootstrap_ownership_rechecked_after_creation(
        self, create: Mock, client: Mock
    ) -> None:
        self.platform.runbook.get_extended_runbook.return_value = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
        )
        self.platform._initialize_credential = Mock()
        self.platform.credential = Mock()
        client.return_value.resource_groups.get.return_value.tags = {
            "lisa-isolated-run": "other"
        }
        with self.assertRaisesRegex(LisaException, "unowned isolated"):
            self.platform._initialize()
        self.assertTrue(self.platform._isolated_preparation_failures)

    @patch("lisa.sut_orchestrator.azure.platform_.check_or_create_resource_group")
    @patch("lisa.sut_orchestrator.azure.platform_.get_environment_context")
    def test_source_ownership_rechecked_before_vm_deployment(
        self, context: Mock, create: Mock
    ) -> None:
        self.platform._azure_runbook = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
        )
        self.platform.credential = Mock()
        self.platform.subscription_id = "sub"
        self.platform.cloud = Mock()
        self.platform.resource_group_managed_by = ""
        self.groups.get.side_effect = [
            ResourceNotFoundError("new group"),
            Mock(tags={"lisa-isolated-run": "other"}),
        ]
        self.platform._create_deployment_parameters = Mock(
            return_value=("centralus", {})
        )
        self.platform._deploy = Mock()
        with self.assertRaisesRegex(LisaException, "unowned isolated"):
            self.platform._deploy_environment(Mock(id=7), Mock())
        self.platform._deploy.assert_not_called()

    @patch("lisa.sut_orchestrator.azure.common.copy_vhd_to_storage")
    @patch("lisa.sut_orchestrator.azure.common.check_or_create_storage_account")
    @patch("lisa.sut_orchestrator.azure.common._generate_sas_token_for_vhd")
    @patch("lisa.sut_orchestrator.azure.common.get_vhd_details")
    def test_isolated_plain_blob_artifacts_use_bootstrap_staging(
        self, details: Mock, sas: Mock, create: Mock, copy_vhd: Mock
    ) -> None:
        for isolated, already_staged in ((True, False), (True, True), (False, False)):
            platform_type = AzurePlatform if isolated else CoreAzurePlatform
            platform = object.__new__(platform_type)
            platform.subscription_id = "sub"
            platform.cloud = Mock()
            platform.credential = Mock()
            platform._azure_runbook = AzurePlatformSchema(
                credential=AzureCredentialSchema(
                    type="asr_azcli",
                    tenant_id="11111111-2222-3333-4444-555555555555",
                    allow_all_tenants=False,
                ),
                subscription_id="sub",
                isolated_shared_resources=isolated,
                shared_resource_group_name="bootstrap",
            )
            account = platform.get_shared_storage_account_name("centralus", "t")
            details.return_value = {
                "subscription": "sub",
                "location": "centralus",
                "account_name": account if already_staged else "artifact",
            }
            sas.return_value = (
                "https://artifact.blob.core.windows.net/images/os.vhd"
                "?sv=2020-04-08&se=2030-01-01&sig=mock"
            )
            copy_vhd.return_value = "https://staged/blob.vhd"
            source = "https://artifact.blob.core.windows.net/images/os.vhd"
            result = get_deployable_storage_path(platform, source, "centralus", Mock())
            if isolated and not already_staged:
                self.assertEqual(copy_vhd.return_value, result)
                self.assertEqual(account, copy_vhd.call_args.args[1])
                self.assertEqual("bootstrap", create.call_args.args[4])
            else:
                self.assertEqual(source, result)
                create.assert_not_called()
                copy_vhd.assert_not_called()
            create.reset_mock()
            copy_vhd.reset_mock()

    def setUp(self) -> None:
        self.platform = object.__new__(AzurePlatform)
        self.platform._approved_runner = True
        self.platform._log = Mock()
        self.platform.runbook = Mock(keep_environment="failed")
        self.platform._rm_client = Mock()
        self.platform._isolated_shared_resource_group = "bootstrap"
        self.platform._isolated_run_id = "run"
        self.platform._isolated_environment_groups = {"source-one", "source-two"}
        self.platform._isolated_delete_failures = {}
        self.platform._isolated_preparation_failures = set()
        self.groups = self.platform._rm_client.resource_groups
        self.groups.check_existence.return_value = False
        self.groups.get.return_value.tags = {"lisa-isolated-run": "run"}

    @patch("lisa.sut_orchestrator.azure.platform_.check_or_create_resource_group")
    def test_retention_and_existing_network_rejected_before_initialization(
        self, create: Mock
    ) -> None:
        for keep, network in (("no", ""), ("always", ""), ("failed", "shared")):
            with self.subTest(keep=keep, network=network):
                self.platform.runbook.keep_environment = keep
                self.platform.runbook.get_extended_runbook.return_value = (
                    AzurePlatformSchema(virtual_network_resource_group=network)
                )
                with self.assertRaisesRegex(
                    LisaException, "keep_environment=failed|existing virtual network"
                ):
                    self.platform._initialize()
        create.assert_not_called()

    @patch("lisa.sut_orchestrator.azure.platform_.get_environment_context")
    def test_environment_is_tracked_before_deployment_can_fail(
        self, context: Mock
    ) -> None:
        self.platform._azure_runbook = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
        )
        self.platform.runbook = Mock(keep_environment="failed")
        self.platform._create_deployment_parameters = Mock(
            side_effect=LisaException("deployment preparation failed")
        )
        with self.assertRaisesRegex(LisaException, "deployment preparation failed"):
            self.platform._deploy_environment(Mock(id=3), Mock())
        self.assertIn(
            context.return_value.resource_group_name,
            self.platform._isolated_environment_groups,
        )
        self.platform._cleanup()
        self.groups.begin_delete.assert_not_called()
        self.platform._log.warning.assert_called_once()

    @patch(
        "lisa.sut_orchestrator.azure.platform_.check_or_create_resource_group",
        side_effect=HttpResponseError("group creation failed"),
    )
    @patch("lisa.sut_orchestrator.azure.platform_.get_environment_context")
    def test_staged_vhd_retained_when_source_group_creation_fails(
        self, context: Mock, create: Mock
    ) -> None:
        self.platform._azure_runbook = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
        )
        self.platform.credential = Mock()
        self.platform.subscription_id = "sub"
        self.platform.cloud = Mock()
        self.platform.resource_group_managed_by = ""
        self.platform._create_deployment_parameters = Mock(
            return_value=("centralus", {})
        )
        with self.assertRaisesRegex(HttpResponseError, "group creation failed"):
            self.platform._deploy_environment(Mock(id=7), Mock())
        self.assertIn(
            context.return_value.resource_group_name,
            self.platform._isolated_preparation_failures,
        )
        self.platform._cleanup()
        self.groups.begin_delete.assert_not_called()

    @patch(
        "lisa.microsoft.testsuites.azure.asr_540_platform."
        "get_resource_management_client"
    )
    @patch("lisa.sut_orchestrator.azure.platform_.check_or_create_resource_group")
    def test_ambiguous_bootstrap_creation_has_cleanup_client_and_is_retained(
        self, create: Mock, client: Mock
    ) -> None:
        self.platform.runbook.get_extended_runbook.return_value = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
        )
        self.platform._initialize_credential = Mock()
        self.platform.credential = Mock()
        client.return_value.resource_groups.get.side_effect = ResourceNotFoundError(
            "new group"
        )

        def accepted_then_lost(*args: Any) -> None:
            self.assertIs(client.return_value, self.platform._rm_client)
            self.assertTrue(self.platform._isolated_shared_resource_group)
            raise HttpResponseError("response lost after creation")

        create.side_effect = accepted_then_lost
        with self.assertRaisesRegex(HttpResponseError, "response lost"):
            self.platform._initialize()
        self.assertIsInstance(
            client.call_args.kwargs["per_retry_policies"][0], _IsolatedDeletePolicy
        )
        self.platform._cleanup()
        client.return_value.resource_groups.begin_delete.assert_not_called()

    def test_isolated_source_names_differ_for_same_run_id(self) -> None:
        names = []
        self.groups.get.side_effect = ResourceNotFoundError("new group")
        self.platform._azure_runbook = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
            dry_run=True,
        )
        for isolation_id in ("a" * 32, "b" * 32):
            self.platform._isolated_run_id = isolation_id
            with patch(
                "lisa.sut_orchestrator.azure.platform_.get_environment_context"
            ) as context:
                self.platform._deploy_environment(Mock(id=0), Mock())
                names.append(context.return_value.resource_group_name)
        self.assertNotEqual(names[0], names[1])
        self.assertIn("a" * 32, names[0])
        self.assertIn("b" * 32, names[1])

    def test_isolated_retry_tracks_distinct_groups_within_one_platform(self) -> None:
        self.groups.get.side_effect = ResourceNotFoundError("new group")
        self.platform._azure_runbook = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
            dry_run=True,
        )
        names = []
        for _ in range(2):
            with patch(
                "lisa.sut_orchestrator.azure.platform_.get_environment_context"
            ) as context:
                self.platform._deploy_environment(Mock(id=0), Mock())
                names.append(context.return_value.resource_group_name)
        self.assertNotEqual(names[0], names[1])
        self.assertTrue(set(names).issubset(self.platform._isolated_environment_groups))

    def test_source_ownership_checked_before_deployment_and_deletion(self) -> None:
        self.platform._azure_runbook = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
        )
        self.groups.get.return_value.tags = {"lisa-isolated-run": "other"}
        self.platform._create_deployment_parameters = Mock()
        with self.assertRaisesRegex(LisaException, "unowned isolated"):
            self.platform._deploy_environment(Mock(id=0), Mock())
        self.platform._create_deployment_parameters.assert_not_called()
        with patch(
            "lisa.sut_orchestrator.azure.platform_.get_environment_context"
        ) as context:
            context.return_value.resource_group_name = "source"
            context.return_value.resource_group_is_specified = True
            with self.assertRaisesRegex(LisaException, "deletion failed"):
                self.platform._delete_environment(Mock(), Mock())
        self.groups.begin_delete.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540_platform.wait_operation")
    def test_isolation_waits_for_source_deletion_without_wait_delete(
        self, wait: Mock
    ) -> None:
        self.platform._azure_runbook = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
            wait_delete=False,
        )
        self.groups.check_existence.side_effect = [True, False]
        with patch(
            "lisa.sut_orchestrator.azure.platform_.get_environment_context"
        ) as context:
            context.return_value.resource_group_name = "source"
            context.return_value.resource_group_is_specified = True
            self.platform._delete_environment(Mock(), Mock())
        self.groups.begin_delete.assert_called_once_with(
            "source", lisa_isolated_delete=True, retry_total=0
        )
        wait.assert_called_once()

    def test_isolated_source_delete_failure_is_reported_at_final_cleanup(self) -> None:
        self.groups.check_existence.return_value = True
        self.groups.begin_delete.side_effect = HttpResponseError("ResourceLocked")
        with self.assertRaisesRegex(LisaException, "source-one"):
            self.platform._delete_isolated_source_group("source-one")
        with self.assertRaisesRegex(LisaException, "incomplete.*source-one"):
            self.platform._cleanup()
        self.groups.begin_delete.assert_called_once_with(
            "source-one", lisa_isolated_delete=True, retry_total=0
        )

    def test_source_absent_at_ownership_lookup_is_never_deleted(self) -> None:
        self.groups.get.side_effect = ResourceNotFoundError("gone")
        self.groups.check_existence.return_value = True
        self.platform._delete_isolated_source_group("source-one")
        self.groups.check_existence.assert_not_called()
        self.groups.begin_delete.assert_not_called()

    def test_inflight_shutdown_retains_bootstrap_without_any_source_group(self) -> None:
        self.platform.runbook.keep_environment = "always"
        self.platform._isolated_environment_groups.clear()
        self.platform._cleanup()
        self.groups.begin_delete.assert_not_called()

    @patch("lisa.testsuite.func_timeout", side_effect=FunctionTimedOut())
    def test_case_timeout_marks_isolated_environment_bad_before_result_handling(
        self, timeout: Mock
    ) -> None:
        environment = Mock(status=EnvironmentStatus.Deployed)
        environment.platform._azure_runbook.isolated_shared_resources = True
        with self.assertRaises(TimeoutError):
            _call_with_timeout(
                Mock(),
                1,
                {"environment": environment, "result": object.__new__(AsrTestResult)},
            )
        self.assertEqual(EnvironmentStatus.Bad, environment.status)

    @patch("lisa.sut_orchestrator.azure.transformers.load_platform_from_builder")
    @patch("lisa.sut_orchestrator.azure.platform_.check_or_create_resource_group")
    def test_transformer_effective_settings_rejected_before_bootstrap(
        self, create: Mock, load: Mock
    ) -> None:
        load.return_value = self.platform
        self.platform._is_initialized = False
        for transformer in ("azure_deploy", "azure_delete"):
            azure = AzurePlatformSchema(
                credential=AzureCredentialSchema(
                    type="asr_azcli",
                    tenant_id="11111111-2222-3333-4444-555555555555",
                    allow_all_tenants=False,
                ),
                subscription_id="sub",
                isolated_shared_resources=True,
            )
            self.platform._approved_runner = False
            self.platform.runbook.get_extended_runbook.return_value = azure
            with self.assertRaisesRegex(LisaException, "ASR lifecycle runner"):
                _load_platform(Mock(), transformer)
            self.platform._is_initialized = False
        create.assert_not_called()

    @patch("lisa.testsuite.func_timeout")
    @patch("lisa.testsuite.monotonic", return_value=123)
    def test_records_actual_invocation_deadline_not_default_metadata_timeout(
        self, clock: Mock, timeout: Mock
    ) -> None:
        result = Mock()
        result.runtime_data.metadata.timeout = 86400
        _call_with_timeout(Mock(), 60, {"result": result})
        self.assertEqual(183, result.deadline)

    def test_deployment_rejects_mutated_isolation_settings(self) -> None:
        for deploy, group in ((False, ""), (True, "named")):
            self.platform._azure_runbook = AzurePlatformSchema(
                credential=AzureCredentialSchema(
                    type="asr_azcli",
                    tenant_id="11111111-2222-3333-4444-555555555555",
                    allow_all_tenants=False,
                ),
                subscription_id="sub",
                isolated_shared_resources=True,
                deploy=deploy,
                resource_group_name=group,
            )
            with self.assertRaisesRegex(LisaException, "generated source"):
                self.platform._deploy_environment(Mock(), Mock())
        self.groups.get.assert_not_called()

    @patch("lisa.sut_orchestrator.azure.platform_.check_or_create_resource_group")
    def test_isolation_rejects_reused_or_named_groups_before_creation(
        self, create: Mock
    ) -> None:
        for deploy, group_name in ((False, ""), (True, "existing")):
            self.platform.runbook = Mock(keep_environment="failed")
            self.platform.runbook.get_extended_runbook.return_value = (
                AzurePlatformSchema(
                    credential=AzureCredentialSchema(
                        type="asr_azcli",
                        tenant_id="11111111-2222-3333-4444-555555555555",
                        allow_all_tenants=False,
                    ),
                    subscription_id="sub",
                    isolated_shared_resources=True,
                    deploy=deploy,
                    resource_group_name=group_name,
                )
            )
            with self.assertRaisesRegex(LisaException, "generated source"):
                self.platform._initialize()
        create.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540_platform.wait_operation")
    def test_bootstrap_teardown_waits_for_all_environment_groups(
        self, wait: Mock
    ) -> None:
        self.groups.check_existence.side_effect = [False, True]
        self.platform._cleanup()
        self.groups.begin_delete.assert_not_called()
        self.groups.check_existence.side_effect = None
        self.platform._cleanup()
        self.groups.begin_delete.assert_called_once_with(
            "bootstrap", lisa_isolated_delete=True, retry_total=0
        )
        wait.assert_called_once()

    def test_bootstrap_retained_when_environment_query_fails(self) -> None:
        self.groups.check_existence.side_effect = HttpResponseError("unavailable")
        with self.assertRaises(HttpResponseError):
            self.platform._cleanup()
        self.groups.begin_delete.assert_not_called()

    def test_bootstrap_retained_without_matching_ownership(self) -> None:
        self.groups.get.return_value.tags = {"lisa-isolated-run": "other"}
        with self.assertRaisesRegex(LisaException, "unowned isolated"):
            self.platform._cleanup()
        self.groups.begin_delete.assert_not_called()

    @patch("lisa.microsoft.testsuites.azure.asr_540_platform.wait_operation")
    def test_bootstrap_cleanup_without_scenario_or_deployment(self, wait: Mock) -> None:
        self.platform._isolated_environment_groups.clear()
        self.platform._cleanup()
        self.groups.begin_delete.assert_called_once_with(
            "bootstrap", lisa_isolated_delete=True, retry_total=0
        )
        wait.assert_called_once()

    def test_shared_bootstrap_and_absent_isolated_group_are_not_deleted(self) -> None:
        self.platform._isolated_shared_resource_group = ""
        self.platform._cleanup()
        self.groups.get.assert_not_called()
        self.platform._isolated_shared_resource_group = "bootstrap"
        self.groups.get.side_effect = ResourceNotFoundError("already gone")
        self.platform._cleanup()
        self.groups.begin_delete.assert_not_called()

    def test_storage_names_isolate_runs_without_changing_shared_defaults(self) -> None:
        self.assertEqual(
            "lisascentralus12345678",
            get_storage_account_name("sub12345678", "centralus"),
        )
        self.platform._azure_runbook = AzurePlatformSchema(
            shared_resource_group_name="run-one"
        )
        first = self.platform.get_shared_storage_account_name("centralus")
        self.assertEqual(
            first, self.platform.get_shared_storage_account_name("centralus")
        )
        self.platform._azure_runbook.shared_resource_group_name = "run-two"
        self.assertNotEqual(
            first, self.platform.get_shared_storage_account_name("centralus")
        )
        self.assertLessEqual(len(first), 24)

    @patch(
        "lisa.microsoft.testsuites.azure.asr_540_platform."
        "get_resource_management_client"
    )
    @patch("lisa.sut_orchestrator.azure.platform_.check_or_create_resource_group")
    def test_isolated_platform_creates_unique_bootstrap_group(
        self, create: Mock, client: Mock
    ) -> None:
        platform = object.__new__(AzurePlatform)
        platform._approved_runner = True
        runbook = AzurePlatformSchema(
            credential=AzureCredentialSchema(
                type="asr_azcli",
                tenant_id="11111111-2222-3333-4444-555555555555",
                allow_all_tenants=False,
            ),
            subscription_id="sub",
            isolated_shared_resources=True,
        )
        platform.runbook = Mock(keep_environment="failed")
        platform.runbook.get_extended_runbook.return_value = runbook
        platform.credential = Mock()
        platform._log = Mock()
        platform._initialize_credential = Mock()
        client.return_value.resource_groups.get.side_effect = lambda name: Mock(
            tags={"lisa-isolated-run": name[len("lisa-isolated-") :]}
        )
        platform._initialize()
        self.assertTrue(runbook.shared_resource_group_name.startswith("lisa-isolated-"))
        self.assertIn("lisa-isolated-run", runbook.resource_group_tags)
        self.assertEqual(runbook.shared_resource_group_name, create.call_args.args[3])
