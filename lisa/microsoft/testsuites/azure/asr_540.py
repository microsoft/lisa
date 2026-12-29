# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import copy
import json
import re
import shlex
import socket
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, TypeVar, cast
from urllib.parse import urlparse

import requests
from azure.core.exceptions import HttpResponseError
from azure.core.pipeline.policies import RetryPolicy, SansIOHTTPPolicy
from azure.mgmt.compute import ComputeManagementClient
from azure.mgmt.compute.models import RunCommandInput
from azure.mgmt.core.polling.arm_polling import ARMPolling

from lisa import (
    Environment,
    Logger,
    Node,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    schema,
    search_space,
    simple_requirement,
)
from lisa.environment import EnvironmentStatus
from lisa.microsoft.testsuites.azure.asr_540_kernel import (
    SUPPORTED_DISTROS,
    kernel_install_script,
    validate_kernel_request,
)
from lisa.microsoft.testsuites.azure.asr_540_platform import ASR_AZURE
from lisa.microsoft.testsuites.azure.asr_540_runner import register_asr_runner
from lisa.operating_system import Debian, Redhat, Suse
from lisa.sut_orchestrator.azure.common import (
    get_environment_context,
    get_node_context,
    wait_operation,
)
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.testsuite import TestResult
from lisa.util import LisaException, SkippedException
from lisa.util.parallel import check_cancelled

_ASR_VERSION = "2025-02-01"
_COMPUTE_VERSION = "2023-09-01"
_DISK_VERSION = "2023-10-02"
_NETWORK_VERSION = "2023-09-01"
_STORAGE_VERSION = "2023-05-01"
_RESOURCE_VERSION = "2021-04-01"
_VAULT_VERSION = "2025-02-01"
_T = TypeVar("_T")

register_asr_runner()

_ORACLE_RTC_SCRIPT = (
    Path(__file__).with_name("scripts") / "asr_540_configure_rtc_utc.sh"
).read_text(encoding="utf-8")


def _is_dns_failure(error: BaseException) -> bool:
    if isinstance(error, requests.Timeout):
        return False
    pending = [error]
    visited = set()
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, socket.gaierror):
            return True
        pending.extend(
            value
            for value in (
                current.__cause__,
                getattr(current, "reason", None),
                *current.args,
            )
            if isinstance(value, BaseException)
        )
    return False


def _retryable_response(
    method: str, resource: str, response: requests.Response
) -> bool:
    if response.status_code == 429:
        return True
    if method != "GET":
        return False
    if response.status_code in (500, 502, 503, 504):
        return True
    if (
        response.status_code != 400
        or "/microsoft.recoveryservices/vaults/" not in resource.lower()
    ):
        return False
    try:
        error = response.json().get("error", {})
    except ValueError:
        return False
    return any(
        detail.get("code") == "SubscriptionIdNotRegisteredWithSrs"
        for detail in [error, *error.get("details", [])]
    )


def _retry_after(headers: Any, default: float = 15) -> float:
    value = headers.get("Retry-After", "")
    try:
        if not value.isdigit():
            raise ValueError()
        return float(int(value))
    except (ValueError, OverflowError):
        try:
            retry_date = parsedate_to_datetime(value)
            return float(
                max(0, (retry_date - datetime.now(timezone.utc)).total_seconds())
            )
        except (TypeError, ValueError, OverflowError):
            return default


def _sleep(delay: float, deadline: float, *, cancellable: bool = True) -> None:
    if delay >= deadline - time.monotonic():
        raise LisaException("Timed out: polling/retry delay exceeds remaining budget")
    while delay > 0:
        if cancellable:
            check_cancelled()
        interval = min(15, delay, max(0, deadline - time.monotonic()))
        if interval <= 0:
            raise LisaException("Timed out waiting for polling/retry delay")
        time.sleep(interval)
        delay -= interval


def _wait(
    description: str,
    action: Callable[[], _T],
    timeout: int,
    interval: int = 15,
    *,
    cancellable: bool = True,
    deadline: Optional[float] = None,
) -> _T:
    deadline = min(
        time.monotonic() + timeout,
        deadline if deadline is not None else float("inf"),
    )
    while True:
        if cancellable:
            check_cancelled()
        if time.monotonic() >= deadline:
            raise LisaException(f"Timed out waiting for {description}")
        value = action()
        if time.monotonic() >= deadline:
            raise LisaException(f"Timed out waiting for {description}")
        if value:
            return value
        if interval:
            time.sleep(min(interval, max(0, deadline - time.monotonic())))


class _Arm:
    def __init__(
        self, platform: AzurePlatform, timeout: int, log: Optional[Logger] = None
    ) -> None:
        self.platform = platform
        self.timeout = timeout
        self.log = log
        self.endpoint = platform.cloud.endpoints.resource_manager.rstrip("/")
        self.session = requests.Session()
        self._cleanup_deadline: Optional[float] = None
        self._request_deadline: Optional[float] = None

    def _log_http(
        self,
        event: str,
        method: str,
        url: str,
        client_request_id: str,
        headers: Optional[Dict[str, str]] = None,
        **details: Any,
    ) -> None:
        if self.log is None:
            return
        record = {
            "event": event,
            "method": method,
            "resource": urlparse(url).path,
            "client_request_id": client_request_id,
            **details,
        }
        returned = {key.lower(): value for key, value in (headers or {}).items()}
        for header in (
            "x-ms-request-id",
            "x-ms-correlation-request-id",
            "x-ms-client-request-id",
            "x-ms-routing-request-id",
        ):
            if header in returned:
                record[header] = returned[header]
        self.log.info(f"ASR HTTP: {json.dumps(record)}")

    @contextmanager
    def cleanup_mode(self) -> Iterator[None]:
        previous = self._cleanup_deadline
        self._cleanup_deadline = min(
            time.monotonic() + self.timeout,
            previous if previous is not None else float("inf"),
        )
        try:
            yield
        finally:
            self._cleanup_deadline = previous

    def wait(
        self,
        description: str,
        action: Callable[[], _T],
        *,
        deadline: Optional[float] = None,
        interval: int = 15,
    ) -> _T:
        previous = self._request_deadline
        self._request_deadline = self._deadline(deadline)
        try:
            return _wait(
                description,
                action,
                self.timeout,
                interval=interval,
                cancellable=self._cleanup_deadline is None,
                deadline=self._request_deadline,
            )
        finally:
            self._request_deadline = previous

    def _deadline(self, deadline: Optional[float] = None) -> float:
        return min(
            [
                time.monotonic() + self.timeout,
                *(
                    value
                    for value in (
                        deadline,
                        self._request_deadline,
                        self._cleanup_deadline,
                    )
                    if value is not None
                ),
            ]
        )

    def _sleep(self, delay: float, deadline: float) -> None:
        _sleep(
            delay,
            self._deadline(deadline),
            cancellable=self._cleanup_deadline is None,
        )

    def _check_cancelled(self, method: str = "GET") -> None:
        # Finish polling accepted cleanup operations, but never start new mutations.
        if self._cleanup_deadline is None or method not in ("GET", "HEAD"):
            check_cancelled()

    def request(
        self,
        method: str,
        resource: str,
        body: Optional[Dict[str, Any]] = None,
        version: str = _ASR_VERSION,
        allow_missing: bool = False,
        *,
        deadline: Optional[float] = None,
    ) -> requests.Response:
        url = resource if resource.startswith("https://") else self.endpoint + resource
        if urlparse(url).netloc != urlparse(self.endpoint).netloc:
            raise LisaException("Refusing to send Azure credentials outside ARM")
        if "api-version=" not in url:
            url += ("&" if "?" in url else "?") + f"api-version={version}"
        deadline = self._deadline(deadline)
        readiness_deadline = min(deadline, time.monotonic() + 300)
        transport_failures = 0
        client_request_id = str(uuid.uuid4())
        attempt = 0
        while True:
            self._check_cancelled(method)
            if time.monotonic() >= deadline:
                raise LisaException("Timed out waiting for ARM request")
            token = self.platform.credential.get_token(f"{self.endpoint}/.default")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LisaException("Timed out waiting for ARM request")
            attempt += 1
            started = time.monotonic()
            self._log_http("request", method, url, client_request_id, attempt=attempt)
            try:
                self._check_cancelled(method)
                response = self.session.request(
                    method,
                    url,
                    json=body,
                    headers={
                        "Authorization": f"Bearer {token.token}",
                        "x-ms-client-request-id": client_request_id,
                        "x-ms-return-client-request-id": "true",
                    },
                    timeout=min(60, remaining),
                    allow_redirects=False,
                )
            except (requests.Timeout, requests.ConnectionError) as error:
                self._log_http(
                    "transport_error",
                    method,
                    url,
                    client_request_id,
                    attempt=attempt,
                    elapsed_ms=round((time.monotonic() - started) * 1000),
                    error_type=type(error).__name__,
                )
                dns_failure = _is_dns_failure(error)
                if dns_failure:
                    deadline = min(deadline, readiness_deadline)
                # DNS fails before submission; other lost mutations are ambiguous.
                if (dns_failure and time.monotonic() >= readiness_deadline) or (
                    not dns_failure and (method != "GET" or transport_failures >= 3)
                ):
                    raise
                transport_failures += 1
                time.sleep(
                    min(
                        15 * transport_failures,
                        30,
                        max(
                            0,
                            (readiness_deadline if dns_failure else deadline)
                            - time.monotonic(),
                        ),
                    )
                )
                continue
            self._log_http(
                "response",
                method,
                url,
                client_request_id,
                response.headers,
                attempt=attempt,
                status_code=response.status_code,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            retryable = _retryable_response(method, resource, response)
            retry_deadline = (
                readiness_deadline if response.status_code == 400 else deadline
            )
            if not retryable or time.monotonic() >= retry_deadline:
                break
            delay = _retry_after(response.headers)
            if delay >= retry_deadline - time.monotonic():
                raise LisaException(
                    "Timed out: ARM Retry-After exceeds remaining budget: "
                    + response.text
                )
            self._sleep(delay, retry_deadline)
        if time.monotonic() >= deadline:
            raise LisaException("Timed out waiting for ARM request")
        if allow_missing and response.status_code == 404:
            return response
        if not 200 <= response.status_code < 300:
            raise LisaException(
                f"ARM {method} {resource.split('?')[0]} failed "
                f"({response.status_code}): {response.text}"
            )
        return response

    def get(
        self,
        resource: str,
        version: str = _ASR_VERSION,
        allow_missing: bool = False,
        *,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        response = self.request(
            "GET",
            resource,
            version=version,
            allow_missing=allow_missing,
            deadline=deadline,
        )
        return (
            {} if response.status_code == 404 else cast(Dict[str, Any], response.json())
        )

    def list(self, resource: str) -> List[Dict[str, Any]]:
        values: List[Dict[str, Any]] = []
        while resource:
            page = self.get(resource)
            values.extend(page.get("value", []))
            resource = page.get("nextLink", "")
        return values

    def _wait_deleted(self, resource: str, version: str, deadline: float) -> None:
        for attempt in range(4):
            response = self.request(
                "GET",
                resource,
                version=version,
                allow_missing=True,
                deadline=deadline,
            )
            if response.status_code == 404:
                return
            if attempt < 3:
                self._sleep(max(15, _retry_after(response.headers)), deadline)
        raise LisaException(
            "ARM DELETE polling endpoint disappeared but resource still exists "
            f"after 3 retries: {resource.split('?')[0]}"
        )

    def operation(
        self,
        method: str,
        resource: str,
        body: Optional[Dict[str, Any]] = None,
        version: str = _ASR_VERSION,
    ) -> None:
        deadline = time.monotonic() + self.timeout
        response = self.request(method, resource, body, version, deadline=deadline)
        async_operation_url = response.headers.get("Azure-AsyncOperation")
        polling_url = async_operation_url or response.headers.get("Location")
        resource_poll = False
        if method in ("PUT", "PATCH") and response.content:
            result = response.json()
            state = result.get("properties", {}).get("provisioningState")
            if state in ("Failed", "Canceled", "Cancelled", "SucceededWithErrors"):
                raise LisaException(f"ARM provisioning failed: {json.dumps(result)}")
            if not polling_url and state and state != "Succeeded":
                polling_url = resource
                resource_poll = True
        if polling_url:

            def complete() -> bool:
                nonlocal response
                self._sleep(_retry_after(response.headers), deadline)
                response = self.request(
                    "GET",
                    polling_url,
                    version=version,
                    allow_missing=method == "DELETE",
                    deadline=deadline,
                )
                if response.status_code == 404:
                    # Deleting a vault can remove its own operation-status endpoint.
                    self._wait_deleted(resource, version, deadline)
                    return True
                if response.status_code == 204:
                    return not async_operation_url and not resource_poll
                if not response.content:
                    if resource_poll:
                        return False
                    if not async_operation_url and response.status_code in (200, 202):
                        return bool(response.status_code == 200)
                    raise LisaException(
                        "ARM polling returned an empty response "
                        f"({response.status_code})"
                    )
                result = response.json()
                properties = result.get("properties", {})
                state = (
                    properties.get("provisioningState")
                    if resource_poll
                    else result.get("status")
                    or properties.get("state")
                    or properties.get("provisioningState")
                )
                if state in ("Failed", "Canceled", "Cancelled", "SucceededWithErrors"):
                    raise LisaException(f"ASR operation failed: {json.dumps(result)}")
                return state == "Succeeded" or (
                    not async_operation_url
                    and not resource_poll
                    and not state
                    and response.status_code == 200
                )

            self.wait(resource, complete, deadline=deadline, interval=0)
        elif response.status_code == 202:
            raise LisaException(f"ARM accepted {resource} without a polling URL")


class _RequestLoggingPolicy(SansIOHTTPPolicy):  # type: ignore[misc]
    def __init__(self, arm: _Arm) -> None:
        self.arm = arm

    def on_request(self, request: Any) -> None:
        request.context["asr_http_started"] = time.monotonic()
        http = request.http_request
        if http.method in ("GET", "POST"):
            check_cancelled()
            deadline = request.context.get("asr_deadline")
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LisaException("Timed out dispatching Azure Run Command")
                options = request.context.options
                for timeout in ("connection_timeout", "read_timeout"):
                    options[timeout] = min(options.get(timeout, 60), 60, remaining)
        self.arm._log_http(
            "request", http.method, http.url, http.headers["x-ms-client-request-id"]
        )

    def on_response(self, request: Any, response: Any) -> None:
        http = response.http_response
        self.arm._log_http(
            "response",
            request.http_request.method,
            request.http_request.url,
            request.http_request.headers["x-ms-client-request-id"],
            http.headers,
            status_code=http.status_code,
            elapsed_ms=round(
                (time.monotonic() - request.context["asr_http_started"]) * 1000
            ),
        )

    def on_exception(self, request: Any) -> None:
        http = request.http_request
        self.arm._log_http(
            "transport_error",
            http.method,
            http.url,
            http.headers["x-ms-client-request-id"],
        )


class _RunCommandRetryPolicy(RetryPolicy):  # type: ignore[misc]
    def configure_retries(self, options: Any) -> Any:
        deadline = options.pop("asr_deadline", None)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LisaException("Timed out waiting for Azure Run Command")
            options["timeout"] = min(options.get("timeout", self.timeout), remaining)
        settings = super().configure_retries(options)
        settings["asr_deadline"] = deadline
        return settings

    def sleep(self, settings: Any, transport: Any, response: Any = None) -> None:
        deadline = settings.get("asr_deadline")
        if deadline is not None:
            delay = self.get_retry_after(response) if response else None
            if delay is None:
                delay = self.get_backoff_time(settings)
            if delay >= deadline - time.monotonic():
                raise LisaException("Timed out waiting for Azure Run Command retry")
            _sleep(delay, deadline)
            return
        super().sleep(settings, transport, response)

    def send(self, request: Any) -> Any:
        deadline = request.context.options.get("asr_deadline")
        request.context["asr_deadline"] = deadline
        if request.http_request.method != "POST":
            result = super().send(request)
            if deadline is not None and time.monotonic() >= deadline:
                raise LisaException("Timed out waiting for Azure Run Command poll")
            return result
        options = request.context.options
        previous = options.get("retry_total")
        options["retry_total"] = 0
        try:
            return super().send(request)
        finally:
            if previous is None:
                options.pop("retry_total", None)
            else:
                options["retry_total"] = previous


class _RunCommandPolling(ARMPolling):  # type: ignore[misc]
    def __init__(self, deadline: float) -> None:
        super().__init__(timeout=15, asr_deadline=deadline)
        self.deadline = deadline

    def run(self) -> None:
        if not self.finished():
            self._delay()
        super().run()

    def _delay(self) -> None:
        _sleep(
            _retry_after(self._pipeline_response.http_response.headers),
            self.deadline,
        )

    def request_status(self, status_link: str) -> Any:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise LisaException("Timed out waiting for Azure Run Command poll")
        self._operation_config.update(
            connection_timeout=min(60, remaining),
            read_timeout=min(60, remaining),
        )
        response = super().request_status(status_link)
        if time.monotonic() >= self.deadline:
            raise LisaException("Timed out waiting for Azure Run Command poll")
        return response


class _RunCommand:
    def __init__(self, platform: AzurePlatform, arm: _Arm) -> None:
        self.arm = arm
        self.compute = ComputeManagementClient(
            credential=platform.credential,
            subscription_id=platform.subscription_id,
            api_version=None,
            base_url=platform.cloud.endpoints.resource_manager,
            credential_scopes=[platform.cloud.endpoints.resource_manager + "/.default"],
            per_retry_policies=[_RequestLoggingPolicy(arm)],
            retry_policy=_RunCommandRetryPolicy(),
        )

    def run(self, vm_id: str, command: str, *, deadline: Optional[float] = None) -> str:
        deadline = min(
            time.monotonic() + 900,
            deadline if deadline is not None else float("inf"),
        )

        def ready() -> bool:
            view = self.arm.get(
                vm_id + "/instanceView", _COMPUTE_VERSION, deadline=deadline
            )
            return any(
                status.get("code") == "PowerState/running"
                for status in view.get("statuses", [])
            ) and any(
                status.get("code") == "ProvisioningState/succeeded"
                for status in view.get("vmAgent", {}).get("statuses", [])
            )

        _wait("the VM and Azure VM Agent", ready, 900, deadline=deadline)
        marker = f"LISA_RUN_COMMAND_{uuid.uuid4().hex}"
        script = (
            "#!/bin/bash\n"
            f"/bin/bash -e -c {shlex.quote(command)}\n"
            "result=$?\n"
            f"printf '\\n{marker}:%s\\n' \"$result\"\n"
            'exit "$result"\n'
        )
        for attempt in range(4):
            check_cancelled()
            client_request_id = str(uuid.uuid4())
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LisaException("Timed out submitting Azure Run Command")
            try:
                operation = self.compute.virtual_machines.begin_run_command(
                    resource_group_name=vm_id.split("/")[4],
                    vm_name=vm_id.rsplit("/", 1)[1],
                    parameters=RunCommandInput(
                        command_id="RunShellScript", script=[script]
                    ),
                    headers={
                        "x-ms-client-request-id": client_request_id,
                        "x-ms-return-client-request-id": "true",
                    },
                    asr_deadline=deadline,
                    connection_timeout=min(60, remaining),
                    read_timeout=min(60, remaining),
                    polling=_RunCommandPolling(deadline),
                )
                break
            except HttpResponseError as error:
                # Only retry a rejected submission, never replay a script after
                # an ambiguous timeout or an accepted operation's failure.
                busy = error.status_code == 409 and re.search(
                    r"(?i)run command.*(progress|execut)|"
                    r"(operation|extension).*(progress|conflict)",
                    str(error),
                )
                if attempt == 3 or not busy:
                    raise
                _sleep(
                    _retry_after(getattr(error.response, "headers", {}) or {}, 60),
                    deadline,
                )
        result = wait_operation(
            operation,
            time_out=max(1, int(deadline - time.monotonic())),
            failure_identity="ASR guest Run Command",
        )
        if time.monotonic() >= deadline:
            raise LisaException("Timed out waiting for Azure Run Command")
        values = (result or {}).get("value", [])
        diagnostics = (
            f"VM: {vm_id}; command: {command}; " f"guest result: {json.dumps(values)}"
        )
        if any(value.get("code", "").lower().endswith("/failed") for value in values):
            raise LisaException(
                f"Azure Run Command reported guest execution failure. {diagnostics}"
            )
        messages = [
            value.get("message", "")
            for value in values
            if "/stdout/" in value.get("code", "").lower()
        ]
        if not messages:
            for value in values:
                if value.get("code", "").lower() == "provisioningstate/succeeded":
                    combined = re.search(
                        r"(?:^|\n)\[stdout\]\r?\n(.*)\r?\n\[stderr\](?:\r?\n|$)",
                        value.get("message", ""),
                        flags=re.DOTALL,
                    )
                    if combined:
                        messages.append(combined[1])
        output = "\n".join(messages)
        match = re.search(rf"(?:^|\n){marker}:(\d+)\s*\Z", output)
        if not match:
            raise LisaException(
                f"Azure Run Command did not report a script exit code. {diagnostics}"
            )
        if match[1] != "0":
            raise LisaException(
                f"Azure Run Command script exited with {match[1]}. {diagnostics}"
            )
        return output[: match.start()].strip()


@dataclass
class _Settings:
    primary_container_id: str = ""
    recovery_container_id: str = ""
    policy_id: str = ""
    primary_cache_id: str = ""
    recovery_cache_id: str = ""
    recovery_network_id: str = ""
    test_network_id: str = ""
    recovery_subnet: str = "default"
    test_subnet: str = "default"
    recovery_location: str = "westus2"
    operation_timeout: int = 7200
    required_kernel: str = ""

    @classmethod
    def from_variables(cls, variables: Dict[str, Any]) -> "_Settings":
        if str(variables.get("asr_540_enabled", "")).lower() != "true":
            raise SkippedException(
                "Set asr_540_enabled=true to opt into destructive ASR"
            )
        location = str(variables.get("asr_recovery_location", "westus2")).strip()
        if not re.fullmatch(r"[a-z][a-z0-9]+", location):
            raise LisaException("asr_recovery_location must be an Azure region name")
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
            value = str(variables.get(f"asr_{name}", "")).strip().rstrip("/")
            if value:
                raise LisaException(
                    f"asr_{name} is no longer accepted; "
                    "resources are created at runtime"
                )
        timeout = int(variables.get("asr_operation_timeout", 7200))
        if not 60 <= timeout <= 7200:
            raise LisaException("asr_operation_timeout must be between 60 and 7200")
        required_kernel = validate_kernel_request(
            str(variables.get("asr_required_kernel", ""))
        )
        return cls(
            recovery_location=location,
            operation_timeout=timeout,
            required_kernel=required_kernel,
        )


def _guest_identity(identity: str) -> Tuple[str, str]:
    fields = identity.splitlines()
    if len(fields) != 3 or fields[0] not in SUPPORTED_DISTROS or not fields[1]:
        raise SkippedException(
            "ASR 540 supports Ubuntu, Debian, RHEL, SLES, Oracle Linux, "
            "AlmaLinux and Rocky Linux images"
        )
    if fields[2] != "x86_64":
        raise SkippedException("ASR 540 currently requires an x86_64 image")
    return fields[0], fields[1]


def _disk_inputs(
    vm: Dict[str, Any], cache_id: str, target_rg: str
) -> List[Dict[str, str]]:
    profile = vm["properties"]["storageProfile"]
    disks = [profile["osDisk"]] + profile.get("dataDisks", [])
    result = []
    for disk in disks:
        managed = disk.get("managedDisk", {})
        if not managed.get("id"):
            raise LisaException("ASR 540 currently supports managed disks only")
        result.append(
            {
                "diskId": managed["id"],
                "primaryStagingAzureStorageAccountId": cache_id,
                "recoveryResourceGroupId": target_rg,
                "recoveryReplicaDiskAccountType": "Standard_LRS",
                "recoveryTargetDiskAccountType": "Standard_LRS",
            }
        )
    return result


class _Scenario:
    def __init__(
        self,
        platform: AzurePlatform,
        environment: Environment,
        node: Node,
        log: Logger,
        settings: _Settings,
        case_deadline: Optional[float] = None,
    ) -> None:
        self.platform = platform
        self.environment = environment
        self.source = node
        self.log = log
        self.settings = settings
        self.case_deadline = case_deadline
        self.arm = _Arm(platform, settings.operation_timeout, log)
        self.guest = _RunCommand(platform, self.arm)
        self.run_id = uuid.uuid4().hex[:12]
        self.name = f"lisa540-{self.run_id}"
        context = get_node_context(node)
        self.source_id = (
            f"/subscriptions/{platform.subscription_id}/resourceGroups/"
            f"{context.resource_group_name}/providers/Microsoft.Compute/"
            f"virtualMachines/{context.vm_name}"
        )
        self.source_rg = self.source_id.split("/providers/", maxsplit=1)[0]
        self.recovery_rg = (
            f"/subscriptions/{platform.subscription_id}/resourceGroups/{self.name}"
        )
        self.item_id = ""
        self.item_ids: List[str] = []
        self.vault_id = (
            self.recovery_rg
            + "/providers/Microsoft.RecoveryServices/vaults/"
            + self.name
        )
        runbook = platform._azure_runbook
        self.bootstrap_rg = (
            f"/subscriptions/{platform.subscription_id}/resourceGroups/"
            + runbook.shared_resource_group_name
        )
        self.bootstrap_tag = (runbook.resource_group_tags or {}).get(
            "lisa-isolated-run", ""
        )
        self.infrastructure: List[Tuple[str, str, str]] = []
        self.nodes: List[Node] = []
        self.events: List[Dict[str, Any]] = []
        self.recovery_rg_created = False
        self.protection_started = False
        self.mount = f"/var/tmp/{self.name}"
        self.checksums: Dict[str, str] = {}
        self.kernel = ""
        self.image_kernel = ""
        self.distro = ""
        self.os_version = ""

    def _phase(self, name: str, action: Callable[[], _T]) -> _T:
        self.log.info(f"ASR 540: {name}")
        event = {"phase": name, "started": datetime.now(timezone.utc).isoformat()}
        self.events.append(event)
        try:
            result = action()
        except Exception as error:
            event["status"] = "failed"
            event["error"] = str(error)
            raise
        else:
            event["status"] = "passed"
            return result
        finally:
            event["finished"] = datetime.now(timezone.utc).isoformat()
            report = {
                "source_vm_id": self.source_id,
                "recovery_resource_group_id": self.recovery_rg,
                "protected_item_ids": self.item_ids,
                "vault_id": self.vault_id,
                "bootstrap_resource_group_id": self.bootstrap_rg,
                "runtime_resource_ids": [
                    resource for resource, _, _ in self.infrastructure
                ],
                "distro": self.distro,
                "os_version": self.os_version,
                "image_kernel": self.image_kernel,
                "requested_kernel": self.settings.required_kernel,
                "tested_kernel": self.kernel,
                "phases": self.events,
            }
            try:
                (self.source.local_log_path / "asr_540.json").write_text(
                    json.dumps(report, indent=2), encoding="utf-8"
                )
            except OSError:
                if event.get("status") == "passed":
                    raise
                self.log.exception(
                    "ASR report write failed; preserving the original phase failure"
                )

    def _vm(self, vm_id: str) -> Dict[str, Any]:
        return self.arm.get(vm_id, _COMPUTE_VERSION)

    def _item(self) -> Dict[str, Any]:
        return self.arm.get(self.item_id)

    def _ready(self) -> Dict[str, Any]:
        def healthy() -> Dict[str, Any]:
            item = self.arm.get(self.item_id, allow_missing=True)
            properties = item.get("properties", {})
            if (
                properties.get("protectionState") == "Protected"
                and properties.get("replicationHealth") == "Normal"
                and "UnplannedFailover" in properties.get("allowedOperations", [])
            ):
                return item
            self.log.debug(
                f"ASR state: {properties.get('protectionState')}, "
                f"health: {properties.get('replicationHealth')}"
            )
            return {}

        return self.arm.wait("healthy ASR replication", healthy)

    def _preflight(self) -> None:
        # Azure sets this flag for auto-generated, LISA-owned resource groups.
        if (
            not self.platform._azure_runbook.deploy
            or not get_environment_context(self.environment).resource_group_is_specified
        ):
            raise LisaException("ASR 540 requires a newly deployed, disposable LISA VM")
        subscription = f"/subscriptions/{self.platform.subscription_id}/".lower()
        for value in vars(self.settings).values():
            if isinstance(value, str) and value.startswith("/"):
                if not value.lower().startswith(subscription):
                    raise LisaException("ASR 540 currently requires one subscription")
        source_vm = self._vm(self.source_id)
        if (
            source_vm["properties"]["storageProfile"].get("diskControllerType", "SCSI")
            != "SCSI"
        ):
            raise LisaException("The initial ASR 540 pilot requires SCSI disks")
        _disk_inputs(source_vm, self.settings.primary_cache_id, self.recovery_rg)
        self.recovery_network = self.arm.get(
            self.settings.recovery_network_id, _NETWORK_VERSION
        )
        test_network = self.arm.get(self.settings.test_network_id, _NETWORK_VERSION)
        if source_vm["location"] == self.recovery_network["location"]:
            raise LisaException("Source and recovery VMs must be in different regions")
        if test_network["location"] != self.recovery_network["location"]:
            raise LisaException("Test failover network must be in the recovery region")
        for network, subnet in (
            (self.recovery_network, self.settings.recovery_subnet),
            (test_network, self.settings.test_subnet),
        ):
            if subnet not in {
                value["name"] for value in network["properties"].get("subnets", [])
            }:
                raise LisaException(f"Subnet {subnet} is missing from {network['id']}")
        for container, target in (
            (self.settings.primary_container_id, self.settings.recovery_container_id),
            (self.settings.recovery_container_id, self.settings.primary_container_id),
        ):
            mappings = self.arm.list(
                container + "/replicationProtectionContainerMappings"
            )
            if not any(
                mapping["properties"].get("targetProtectionContainerId", "").lower()
                == target.lower()
                and mapping["properties"].get("policyId", "").lower()
                == self.settings.policy_id.lower()
                and mapping["properties"].get("state") == "Paired"
                for mapping in mappings
            ):
                raise LisaException(
                    "Preconfigure paired ASR container mappings both ways"
                )
        for cache_id, location in (
            (self.settings.primary_cache_id, source_vm["location"]),
            (self.settings.recovery_cache_id, self.recovery_network["location"]),
        ):
            cache = self.arm.get(cache_id, _STORAGE_VERSION)
            if cache["location"] != location:
                raise LisaException("Each cache account must be in its source region")
        self.source_network_id, self.source_subnet = self._network(source_vm)
        self._prepare_clock()

    def _check_guest(self) -> None:
        identity = self._command(
            self.source,
            '. /etc/os-release; printf "%s\\n%s\\n" "$ID" "$VERSION_ID"; uname -m',
        )
        self.distro, self.os_version = _guest_identity(identity)
        self._command(
            self.source,
            "for tool in lsblk blkid wipefs readlink mkfs.ext4 mount mountpoint "
            "sha256sum dd awk sort grep seq tr sync mkdir cat; do "
            'command -v "$tool" >/dev/null || '
            '{ echo "Missing required guest tool: $tool"; exit 1; }; done',
        )
        self.kernel = self._command(self.source, "uname -r")
        self.image_kernel = self.kernel
        self.log.info(f"ASR 540 source kernel: {self.kernel}")

    def _prepare_clock(self) -> None:
        if self.distro != "ol":
            return
        if self.protection_started:
            raise LisaException("Refusing to configure a protected VM's clock")
        self.source.mark_dirty()
        output = self._command(self.source, _ORACLE_RTC_SCRIPT)
        if "LISA_ASR_RTC=UTC" not in output.splitlines():
            raise LisaException("Oracle hardware clock UTC configuration unverified")
        self.log.info(f"ASR 540 Oracle clock configuration:\n{output}")
        if "LISA_ASR_CLOCK_SYNCHRONIZED=yes" not in output.splitlines():
            self.log.warning(
                "Oracle RTC uses UTC, but system clock synchronization is unverified"
            )

    def _prepare_kernel(self) -> None:
        if self.protection_started:
            raise LisaException("Refusing to change a protected VM's kernel")
        self.source.mark_dirty()
        output = self._command(
            self.source,
            kernel_install_script(self.distro, self.settings.required_kernel),
        )
        matches = re.findall(r"^LISA_ASR_KERNEL=(\S+)$", output, re.MULTILINE)
        if len(matches) != 1:
            raise LisaException("Kernel preparation did not return one exact release")
        target = matches[0]
        if target != self.image_kernel:
            boot_id = self._command(self.source, "cat /proc/sys/kernel/random/boot_id")
            self.source.close()
            self.arm.operation(
                "POST", self.source_id + "/restart", version=_COMPUTE_VERSION
            )
            self.arm.wait(
                "the kernel preparation reboot",
                lambda: self._command(
                    self.source, "cat /proc/sys/kernel/random/boot_id"
                )
                != boot_id,
            )
        actual = self._command(self.source, "uname -r")
        if actual != target:
            raise LisaException(
                f"Kernel preparation booted {actual}, expected {target}"
            )
        self.kernel = actual
        self.log.info(
            f"ASR 540 kernel preparation: {self.image_kernel} -> {self.kernel}"
        )

    def _create(
        self,
        resource: str,
        body: Dict[str, Any],
        version: str,
        remove_method: str = "DELETE",
        remove_suffix: str = "",
    ) -> None:
        if self.arm.get(resource, version, allow_missing=True):
            raise LisaException(f"Refusing to reuse an existing resource: {resource}")
        self.infrastructure.append((resource, remove_method, remove_suffix))
        self.arm.operation("PUT", resource, body, version)

    def _runtime_network(
        self,
        group: str,
        location: str,
        name: str,
        prefix: str,
        network_id: str = "",
        subnet: str = "default",
    ) -> str:
        root = group + "/providers/Microsoft.Network/"
        public_ip = root + "publicIPAddresses/" + name
        nat = root + "natGateways/" + name
        self._create(
            public_ip,
            {
                "location": location,
                "sku": {"name": "Standard"},
                "properties": {"publicIPAllocationMethod": "Static"},
            },
            _NETWORK_VERSION,
        )
        self._create(
            nat,
            {
                "location": location,
                "sku": {"name": "Standard"},
                "properties": {
                    "publicIpAddresses": [{"id": public_ip}],
                    "idleTimeoutInMinutes": 10,
                },
            },
            _NETWORK_VERSION,
        )
        if network_id:
            subnet_id = network_id + "/subnets/" + subnet
            properties = self.arm.get(subnet_id, _NETWORK_VERSION)["properties"]
            if properties.get("natGateway"):
                raise LisaException(
                    "Refusing to replace an existing source NAT gateway"
                )
            properties = {
                key: value
                for key, value in properties.items()
                if key
                not in (
                    "provisioningState",
                    "ipConfigurations",
                    "defaultOutboundAccess",
                )
            }
            properties.update({"natGateway": {"id": nat}})
            self.arm.operation(
                "PUT", subnet_id, {"properties": properties}, _NETWORK_VERSION
            )
            return network_id
        network_id = root + "virtualNetworks/" + name
        self._create(
            network_id,
            {
                "location": location,
                "properties": {
                    "addressSpace": {"addressPrefixes": [prefix + ".0.0/16"]},
                    "subnets": [
                        {
                            "name": "default",
                            "properties": {
                                "addressPrefix": prefix + ".0.0/24",
                                "defaultOutboundAccess": False,
                                "natGateway": {"id": nat},
                            },
                        }
                    ],
                },
            },
            _NETWORK_VERSION,
        )
        return network_id

    def _create_recovery_group(self) -> None:
        # Resource-group PUT has no documented create-only precondition.
        if self.arm.get(self.recovery_rg, _RESOURCE_VERSION, allow_missing=True):
            raise LisaException("Refusing to reuse an existing recovery resource group")
        self.recovery_rg_created = True
        self.arm.operation(
            "PUT",
            self.recovery_rg,
            {
                "location": self.settings.recovery_location,
                "tags": {"lisa-asr-540-run": self.run_id},
            },
            _RESOURCE_VERSION,
        )
        self._check_recovery_ownership()

    def _provision(self) -> None:
        runbook = self.platform._azure_runbook
        if (
            not runbook.deploy
            or not get_environment_context(self.environment).resource_group_is_specified
            or not getattr(runbook, "isolated_shared_resources", False)
            or self.platform.runbook.keep_environment != "failed"
        ):
            raise LisaException(
                "Runtime ASR requires a disposable LISA VM, "
                "isolated_shared_resources=true and keep_environment=failed"
            )
        source_vm = self._vm(self.source_id)
        location = source_vm["location"]
        if location == self.settings.recovery_location:
            raise LisaException("Source and recovery regions must differ")
        disk = self.source.capability.disk
        attached = source_vm["properties"]["storageProfile"].get("dataDisks", [])
        if (
            not disk
            or not isinstance(disk.max_data_disk_count, int)
            or len(attached) >= disk.max_data_disk_count
        ):
            raise LisaException("ASR requires a free managed data-disk slot")
        self.source_network_id, self.source_subnet = self._network(source_vm)
        if not self.source_network_id.lower().startswith(
            self.source_rg.lower() + "/providers/"
        ):
            raise LisaException("Runtime ASR requires a LISA-owned source network")
        self._check_bootstrap_ownership()
        source_group = self.arm.get(self.source_rg, _RESOURCE_VERSION)
        if source_group.get("tags", {}).get("lisa-isolated-run") != self.bootstrap_tag:
            raise LisaException("Refusing to modify an unowned source group")
        if self.arm.get(self.recovery_rg, _RESOURCE_VERSION, allow_missing=True):
            raise LisaException("Refusing to reuse an existing recovery resource group")
        self._runtime_network(
            self.source_rg,
            location,
            self.name,
            "",
            self.source_network_id,
            self.source_subnet,
        )
        self._check_guest()
        self._create_recovery_group()
        self.settings.recovery_network_id = self._runtime_network(
            self.recovery_rg, self.settings.recovery_location, "recovery", "10.214"
        )
        self.settings.test_network_id = self._runtime_network(
            self.recovery_rg, self.settings.recovery_location, "test-failover", "10.215"
        )
        for field, group, region, suffix in (
            ("primary_cache_id", self.source_rg, location, "p"),
            (
                "recovery_cache_id",
                self.recovery_rg,
                self.settings.recovery_location,
                "r",
            ),
        ):
            account = (
                group
                + "/providers/Microsoft.Storage/storageAccounts/asr"
                + self.run_id
                + suffix
            )
            self._create(
                account,
                {
                    "location": region,
                    "sku": {"name": "Standard_LRS"},
                    "kind": "StorageV2",
                    "properties": {
                        "minimumTlsVersion": "TLS1_2",
                        "supportsHttpsTrafficOnly": True,
                        "allowBlobPublicAccess": False,
                        "allowSharedKeyAccess": True,
                    },
                },
                _STORAGE_VERSION,
            )
            setattr(self.settings, field, account)
        self._create(
            self.vault_id,
            {
                "location": self.settings.recovery_location,
                "sku": {"name": "Standard"},
                "properties": {"publicNetworkAccess": "Enabled"},
            },
            _VAULT_VERSION,
        )
        self._provision_asr(location)

    def _provision_asr(self, location: str) -> None:
        settings = self.settings
        settings.policy_id = self.vault_id + "/replicationPolicies/policy"
        self._create(
            settings.policy_id,
            {
                "properties": {
                    "providerSpecificInput": {
                        "instanceType": "A2A",
                        "recoveryPointHistory": 1440,
                        "crashConsistentFrequencyInMinutes": 5,
                        "appConsistentFrequencyInMinutes": 0,
                        "multiVmSyncStatus": "Disable",
                    }
                }
            },
            _ASR_VERSION,
        )
        for name, region, field in (
            ("primary", location, "primary_container_id"),
            ("recovery", settings.recovery_location, "recovery_container_id"),
        ):
            fabric = self.vault_id + "/replicationFabrics/" + name
            self._create(
                fabric,
                {
                    "properties": {
                        "customDetails": {"instanceType": "Azure", "location": region}
                    }
                },
                _ASR_VERSION,
                "POST",
                "/remove",
            )
            container = fabric + "/replicationProtectionContainers/" + name
            self._create(
                container,
                {"properties": {"providerSpecificInput": [{"instanceType": "A2A"}]}},
                _ASR_VERSION,
                "POST",
                "/remove",
            )
            setattr(settings, field, container)
        for container, target, network, target_network, name in (
            (
                settings.primary_container_id,
                settings.recovery_container_id,
                self.source_network_id,
                settings.recovery_network_id,
                "forward",
            ),
            (
                settings.recovery_container_id,
                settings.primary_container_id,
                settings.recovery_network_id,
                self.source_network_id,
                "reverse",
            ),
        ):
            self._create(
                container + "/replicationProtectionContainerMappings/" + name,
                {
                    "properties": {
                        "targetProtectionContainerId": target,
                        "policyId": settings.policy_id,
                        "providerSpecificInput": {
                            "instanceType": "A2A",
                            "agentAutoUpdateStatus": "Disabled",
                        },
                    }
                },
                _ASR_VERSION,
                "POST",
                "/remove",
            )
            fabric = container.split("/replicationProtectionContainers/")[0]
            target_fabric = target.split("/replicationProtectionContainers/")[0]
            self._create(
                fabric
                + "/replicationNetworks/azureNetwork/replicationNetworkMappings/"
                + name,
                {
                    "properties": {
                        "recoveryFabricName": target_fabric.rsplit("/", 1)[1],
                        "recoveryNetworkId": target_network,
                        "fabricSpecificDetails": {
                            "instanceType": "AzureToAzure",
                            "primaryNetworkId": network,
                        },
                    }
                },
                _ASR_VERSION,
            )
        self.item_id = (
            settings.primary_container_id + "/replicationProtectedItems/" + self.name
        )
        self.item_ids = [self.item_id]

    def _check_bootstrap_ownership(self) -> None:
        group = self.arm.get(self.bootstrap_rg, _RESOURCE_VERSION)
        if (
            not self.bootstrap_tag
            or group.get("tags", {}).get("lisa-isolated-run") != self.bootstrap_tag
        ):
            raise LisaException("Refusing to use or delete an unowned bootstrap group")

    def _network(self, vm: Dict[str, Any]) -> Tuple[str, str]:
        nics = vm["properties"]["networkProfile"]["networkInterfaces"]
        nic = next(
            (value for value in nics if value.get("properties", {}).get("primary")),
            nics[0],
        )
        network = self.arm.get(nic["id"], _NETWORK_VERSION)
        configs = network["properties"]["ipConfigurations"]
        config = next(
            (value for value in configs if value["properties"].get("primary")),
            configs[0],
        )
        subnet_id = config["properties"]["subnet"]["id"]
        network_id, subnet = subnet_id.rsplit("/subnets/", 1)
        return network_id, subnet

    def _command(self, node: Node, command: str) -> str:
        context = get_node_context(node)
        vm_id = (
            f"/subscriptions/{self.platform.subscription_id}/resourceGroups/"
            f"{context.resource_group_name}/providers/Microsoft.Compute/"
            f"virtualMachines/{context.vm_name}"
        )
        return self.guest.run(vm_id, command, deadline=self.arm._request_deadline)

    def _prepare_disk(self) -> None:
        self.source.mark_dirty()
        existing_disks = self._command(self.source, "lsblk -dn -o NAME")
        vm = self._vm(self.source_id)
        used = {
            disk["lun"]
            for disk in vm["properties"]["storageProfile"].get("dataDisks", [])
        }
        lun = next(value for value in range(64) if value not in used)
        disk_name = self.name + "-scratch"
        disk_id = self.source_rg + "/providers/Microsoft.Compute/disks/" + disk_name
        self._create(
            disk_id,
            {
                "location": vm["location"],
                "sku": {"name": "StandardSSD_LRS"},
                "properties": {
                    "creationData": {"createOption": "Empty"},
                    "diskSizeGB": 4,
                },
            },
            _DISK_VERSION,
        )
        data_disks = copy.deepcopy(
            vm["properties"]["storageProfile"].get("dataDisks", [])
        )
        data_disks.append(
            {
                "name": disk_name,
                "lun": lun,
                "createOption": "Attach",
                "managedDisk": {"id": disk_id},
                "caching": "None",
            }
        )
        self.arm.operation(
            "PATCH",
            self.source_id,
            {"properties": {"storageProfile": {"dataDisks": data_disks}}},
            version=_COMPUTE_VERSION,
        )

        self._command(
            self.source,
            f"existing={shlex.quote(existing_disks)}\n"
            "path=\n"
            "for attempt in $(seq 1 60); do\n"
            f"  if test -L /dev/disk/azure/scsi1/lun{lun}; then\n"
            f"    path=$(readlink -f /dev/disk/azure/scsi1/lun{lun}) || exit 1\n"
            '    if test -b "$path"; then break; fi\n'
            "  fi\n"
            "  path=\n"
            "  sleep 5\n"
            "done\n"
            'test -n "$path" || { echo "Azure data-disk link unavailable"; exit 1; }\n'
            'test -b "$path" || exit 1\n'
            'device_type=$(lsblk -dn -o TYPE "$path") || exit 1\n'
            'test "$device_type" = disk || exit 1\n'
            "name=${path##*/}\n"
            'if printf \'%s\\n\' "$existing" | grep -Fxq "$name"; then\n'
            '  echo "Azure scratch disk resolves to an existing disk"; exit 1\n'
            "fi\n"
            'mounts=$(lsblk -nr -o MOUNTPOINT "$path") || exit 1\n'
            'test -z "${mounts//[[:space:]]/}" || exit 1\n'
            'signatures=$(wipefs --no-act "$path") || exit 1\n'
            'test -z "$signatures" || exit 1\n'
            f'mkfs.ext4 -L {self.run_id} "$path" && mkdir -p {self.mount} && '
            f'mount "$path" {self.mount} || exit 1\n'
            'disk_uuid=$(blkid -s UUID -o value "$path") || exit 1\n'
            'test -n "$disk_uuid" || exit 1\n'
            f"printf 'UUID=%s {self.mount} ext4 defaults,nofail 0 2\\n' "
            '"$disk_uuid" >> /etc/fstab && sync',
        )
        self._write_data(self.source, "source")

    def _write_data(self, node: Node, name: str) -> datetime:
        self._command(node, f"mountpoint -q {self.mount}")
        self._command(
            node,
            f"dd if=/dev/urandom of={self.mount}/{name}.bin bs=1M count=16 "
            "conv=fsync status=none && sync",
        )
        self.checksums[name] = self._command(
            node, f"sha256sum {self.mount}/{name}.bin"
        ).split()[0]
        return datetime.now(timezone.utc)

    def _validate(self, node: Node) -> None:
        if self._command(node, "uname -r") != self.kernel:
            raise LisaException("The prepared source kernel changed during ASR 540")

        self._command(
            node,
            f"for attempt in $(seq 1 60); do "
            f"mountpoint -q {self.mount} && break; sleep 5; done\n"
            f"mountpoint -q {self.mount}",
        )
        for name, checksum in self.checksums.items():
            actual = self._command(node, f"sha256sum {self.mount}/{name}.bin").split()[
                0
            ]
            if actual != checksum:
                raise LisaException(f"ASR data integrity check failed for {name}")

    def _attach(self, vm_id: str) -> Node:
        vm = self._vm(vm_id)
        node = Node.create(
            index=len(self.nodes) + 1,
            runbook=schema.RemoteNode(
                name=vm["name"], capability=copy.deepcopy(self.source.capability)
            ),
            parent_logger=self.log,
        )
        self.nodes.append(node)
        context = get_node_context(node)
        context.vm_name = vm["name"]
        context.resource_group_name = vm_id.split("/")[4]
        context.subscription_id = self.platform.subscription_id
        context.location = vm["location"]
        return node

    def _configure_target(
        self,
        vm_name: str,
        network_id: str,
        subnet: str,
        test_failover: bool = False,
    ) -> None:
        item = self._item()
        nics = item["properties"]["providerSpecificDetails"].get("vmNics", [])
        nic_inputs = []
        for nic in nics:
            nic_inputs.append(
                {
                    "nicId": nic["nicId"],
                    "selectionType": "SelectedByUser",
                    "ipConfigs": [
                        {
                            "ipConfigName": config["name"],
                            "isPrimary": config.get("isPrimary", False),
                            "isSeletedForFailover": True,
                            "recoverySubnetName": subnet,
                            **(
                                {"tfoSubnetName": self.settings.test_subnet}
                                if test_failover
                                else {}
                            ),
                        }
                        for config in nic.get("ipConfigs", [])
                    ],
                }
            )
        properties: Dict[str, Any] = {
            "recoveryAzureVMName": vm_name,
            "selectedRecoveryAzureNetworkId": network_id,
            "vmNics": nic_inputs,
            "providerSpecificDetails": {"instanceType": "A2A"},
        }
        if test_failover:
            properties["selectedTfoAzureNetworkId"] = self.settings.test_network_id
        self.arm.operation("PATCH", self.item_id, {"properties": properties})

    def _enable(self) -> None:
        self.protection_started = True
        self.arm.operation(
            "PUT",
            self.item_id,
            {
                "properties": {
                    "policyId": self.settings.policy_id,
                    "providerSpecificDetails": {
                        "instanceType": "A2A",
                        "fabricObjectId": self.source_id,
                        "recoveryContainerId": self.settings.recovery_container_id,
                        "recoveryResourceGroupId": self.recovery_rg,
                        "recoveryAzureNetworkId": self.settings.recovery_network_id,
                        "recoverySubnetName": self.settings.recovery_subnet,
                        "vmManagedDisks": _disk_inputs(
                            self._vm(self.source_id),
                            self.settings.primary_cache_id,
                            self.recovery_rg,
                        ),
                    },
                }
            },
        )
        self._ready()
        self._configure_target(
            self.name,
            self.settings.recovery_network_id,
            self.settings.recovery_subnet,
            test_failover=True,
        )

    def _recovery_point(self, after: datetime) -> str:
        def available() -> str:
            points = self.arm.list(self.item_id + "/recoveryPoints")
            candidates = [
                (
                    datetime.fromisoformat(
                        re.sub(
                            r"(\.\d{6})\d+",
                            r"\1",
                            point["properties"]["recoveryPointTime"],
                        ).replace("Z", "+00:00")
                    ),
                    str(point["id"]),
                )
                for point in points
            ]
            return max(
                (point for point in candidates if point[0] > after), default=(after, "")
            )[1]

        return self.arm.wait("a fresh recovery point", available)

    def _reboot(self) -> None:
        boot_id = self._command(self.source, "cat /proc/sys/kernel/random/boot_id")
        if not boot_id:
            raise LisaException("Unable to read the source boot ID before reboot")
        self.source.close()
        self.arm.operation(
            "POST", self.source_id + "/restart", version=_COMPUTE_VERSION
        )

        def rebooted() -> bool:
            current = self._command(self.source, "cat /proc/sys/kernel/random/boot_id")
            return bool(current and current != boot_id)

        self.arm.wait("a changed source boot ID", rebooted)
        self._validate(self._attach(self.source_id))
        self._ready()

    def _recovered_id(self, test: bool = False) -> str:
        details = self._item()["properties"]["providerSpecificDetails"]
        key = "testFailoverRecoveryFabricObjectId" if test else "recoveryFabricObjectId"
        vm_id = details.get(key, "")
        if not vm_id:
            raise LisaException(f"ASR did not return {key}; refusing to guess the VM")
        return cast(str, vm_id)

    def _test_failover(self) -> None:
        self.arm.operation(
            "POST",
            self.item_id + "/testFailover",
            {
                "properties": {
                    "failoverDirection": "PrimaryToRecovery",
                    "networkType": "VmNetworkAsInput",
                    "networkId": self.settings.test_network_id,
                    "providerSpecificDetails": {
                        "instanceType": "A2A",
                        "recoveryPointId": self._recovery_point(
                            datetime.now(timezone.utc)
                        ),
                    },
                }
            },
        )
        vm_id = self._recovered_id(test=True)
        if vm_id.lower() == self.source_id.lower():
            raise LisaException("Test failover returned the original source VM")
        network_id, subnet = self._network(self._vm(vm_id))
        if (
            network_id.lower() != self.settings.test_network_id.lower()
            or subnet.lower() != self.settings.test_subnet.lower()
        ):
            raise LisaException("Test failover VM is not on the isolated test subnet")
        self._validate(self._attach(vm_id))
        self._clean_test_failover()

    def _clean_test_failover(self) -> None:
        self._check_recovery_ownership()
        self.arm.operation(
            "POST",
            self.item_id + "/testFailoverCleanup",
            {"properties": {"comments": f"LISA ASR 540 {self.run_id}"}},
        )

    def _failover(
        self, expected_vm_id: str, point: str, network: str, subnet: str
    ) -> Node:
        self.arm.operation(
            "POST",
            self.item_id + "/unplannedFailover",
            {
                "properties": {
                    "failoverDirection": "PrimaryToRecovery",
                    "sourceSiteOperations": "Required",
                    "providerSpecificDetails": {
                        "instanceType": "A2A",
                        "recoveryPointId": point,
                    },
                }
            },
        )
        vm_id = self._recovered_id()
        if vm_id.lower() != expected_vm_id.lower():
            raise LisaException(
                f"ASR recovered the wrong VM: {vm_id}; expected {expected_vm_id}"
            )
        actual_network, actual_subnet = self._network(self._vm(vm_id))
        if (
            actual_network.lower() != network.lower()
            or actual_subnet.lower() != subnet.lower()
        ):
            raise LisaException(
                "Recovered VM is not on the expected primary NIC subnet"
            )
        node = self._attach(vm_id)
        self._validate(node)
        self.arm.operation("POST", self.item_id + "/failoverCommit")
        return node

    def _switch(
        self,
        active_vm_id: str,
        active_container: str,
        target_container: str,
        target_rg: str,
        cache: str,
        target_vm_name: str,
        target_network: str,
        target_subnet: str,
    ) -> None:
        name = self.name
        next_id = f"{active_container}/replicationProtectedItems/{name}"
        self.item_ids.append(next_id)
        self.arm.operation(
            "POST",
            self.item_id.rsplit("/replicationProtectedItems/", 1)[0]
            + "/switchprotection",
            {
                "properties": {
                    "replicationProtectedItemName": name,
                    "providerSpecificDetails": {
                        "instanceType": "A2A",
                        "policyId": self.settings.policy_id,
                        "recoveryContainerId": target_container,
                        "recoveryResourceGroupId": target_rg,
                        "vmManagedDisks": _disk_inputs(
                            self._vm(active_vm_id), cache, target_rg
                        ),
                    },
                }
            },
        )
        self.item_id = next_id
        item = self._ready()
        if (
            item["properties"]["providerSpecificDetails"]["fabricObjectId"].lower()
            != active_vm_id.lower()
        ):
            raise LisaException("Switch protection did not move to the active VM")
        self._configure_target(target_vm_name, target_network, target_subnet)

    def _disable(self, item_id: str) -> None:
        item = self.arm.get(item_id, allow_missing=True)
        if not item:
            return
        self.item_id = item_id
        if "TestFailoverCleanup" in item["properties"].get("allowedOperations", []):
            self._clean_test_failover()
        vm_id = (
            item["properties"].get("providerSpecificDetails", {}).get("fabricObjectId")
        )
        if vm_id:
            # Extension updates can outlive a failed enable-protection job.
            self.arm.wait(
                "stable VM provisioning before disabling replication",
                lambda: str(
                    self.arm.get(vm_id, _COMPUTE_VERSION)
                    .get("properties", {})
                    .get("provisioningState")
                ).lower()
                not in ("creating", "updating", "deleting"),
            )
        self.arm.operation(
            "POST",
            item_id + "/remove",
            {"properties": {"disableProtectionReason": "NotSpecified"}},
        )
        self.arm.wait(
            "disable replication",
            lambda: not self.arm.get(item_id, allow_missing=True),
        )

    def _cleanup(self) -> None:
        check_cancelled()
        if self.case_deadline is None or (
            self.case_deadline - time.monotonic()
            <= self.settings.operation_timeout + 30
        ):
            raise LisaException(
                "Insufficient testcase deadline for the full cleanup budget; "
                "infrastructure retained"
            )
        with self.arm.cleanup_mode():
            self._cleanup_resources()

    def _delete_vault(self) -> None:
        for resource, method, suffix in reversed(self.infrastructure):
            if resource.startswith(self.vault_id + "/"):
                if self.arm.get(resource, allow_missing=True):
                    body: Optional[Dict[str, Any]] = (
                        {"properties": {"providerSpecificInput": {}}}
                        if "/replicationProtectionContainerMappings/" in resource
                        else None
                    )
                    self.arm.operation(method, resource + suffix, body)
        self.arm.operation("DELETE", self.vault_id, version=_VAULT_VERSION)

    def _check_recovery_ownership(self) -> None:
        group = self.arm.get(self.recovery_rg, _RESOURCE_VERSION, allow_missing=True)
        if (
            not group
            or (group.get("tags") or {}).get("lisa-asr-540-run") != self.run_id
        ):
            raise LisaException("Refusing to clean up an unowned recovery group")

    def _cleanup_resources(self) -> None:
        if self.recovery_rg_created or self.protection_started:
            self._check_recovery_ownership()
        errors = []
        for node in self.nodes:
            try:
                node.close()
            except Exception:
                self.log.exception("Failed to close recovered node; continuing cleanup")
        if self.protection_started:
            for item_id in dict.fromkeys(reversed(self.item_ids)):
                try:
                    self._disable(item_id)
                except Exception as error:
                    errors.append(str(error))
        if self.recovery_rg_created and not errors:
            group = self.arm.get(
                self.recovery_rg, _RESOURCE_VERSION, allow_missing=True
            )
            if group:
                if group.get("tags", {}).get("lisa-asr-540-run") != self.run_id:
                    raise LisaException("Refusing to delete an unowned recovery group")
                self._delete_vault()
                self._check_recovery_ownership()
                self.arm.operation(
                    "DELETE", self.recovery_rg, version=_RESOURCE_VERSION
                )
        if errors:
            raise LisaException(
                "ASR cleanup incomplete; recovery resources retained: "
                + "; ".join(errors)
            )

    def run(self) -> None:
        try:
            self._phase("provision_runtime_infrastructure", self._provision)
            self._phase("preflight", self._preflight)
            if self.settings.required_kernel:
                self._phase("prepare_kernel", self._prepare_kernel)
            self._phase("prepare_scratch_data", self._prepare_disk)
            self._phase("enable_replication", self._enable)
            self._phase("source_reboot", self._reboot)
            self._phase("test_failover_and_cleanup", self._test_failover)
            recovery_id = (
                self.recovery_rg
                + "/providers/Microsoft.Compute/virtualMachines/"
                + self.name
            )
            recovery_node = self._phase(
                "failover_and_commit",
                lambda: self._failover(
                    recovery_id,
                    self._recovery_point(datetime.now(timezone.utc)),
                    self.settings.recovery_network_id,
                    self.settings.recovery_subnet,
                ),
            )
            self._phase(
                "reprotect_to_primary",
                lambda: self._switch(
                    recovery_id,
                    self.settings.recovery_container_id,
                    self.settings.primary_container_id,
                    self.source_rg,
                    self.settings.recovery_cache_id,
                    get_node_context(self.source).vm_name,
                    self.source_network_id,
                    self.source_subnet,
                ),
            )
            written = self._phase(
                "write_reverse_replication_data",
                lambda: self._write_data(recovery_node, "recovery"),
            )
            self._phase(
                "failback_to_original_vm_and_commit",
                lambda: self._failover(
                    self.source_id,
                    self._recovery_point(written),
                    self.source_network_id,
                    self.source_subnet,
                ),
            )
            self._phase(
                "reprotect_to_recovery",
                lambda: self._switch(
                    self.source_id,
                    self.settings.primary_container_id,
                    self.settings.recovery_container_id,
                    self.recovery_rg,
                    self.settings.primary_cache_id,
                    self.name,
                    self.settings.recovery_network_id,
                    self.settings.recovery_subnet,
                ),
            )
            self._phase("disable_replication_and_cleanup", self._cleanup)
        except SkippedException:
            if self.recovery_rg_created or self.protection_started:
                self.environment.status = EnvironmentStatus.Bad
            raise
        except Exception:
            self.environment.status = EnvironmentStatus.Bad
            self.log.exception(
                "ASR run failed; run-owned source, vault and infrastructure retained "
                "for investigation. Use asr_540.json and request IDs for cleanup."
            )
            raise
        finally:
            self.arm.session.close()


@TestSuiteMetadata(
    area="azure_site_recovery",
    category="functional",
    description=(
        "Opt-in Azure-to-Azure 540 lifecycle on a disposable candidate-image VM."
    ),
)
class Asr540(TestSuite):
    @TestCaseMetadata(
        description="""
        Validate enable replication, source reboot, test failover and cleanup,
        failover and commit, switch protection, failback to the original VM,
        reverse switch protection, and disable replication. Optionally install
        a requested kernel before replication. Verify the prepared source
        kernel and SHA-256 data on a newly created managed data disk after each
        boot. Creates the vault, mappings, caches and networks at runtime.
        Guest checks use Run Command without SSH. Successful runs delete owned
        infrastructure; failures preserve it for investigation.
        """,
        priority=5,
        maturity="preview",
        tags=["ASR_540"],
        timeout=86400,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_platform_type=[ASR_AZURE],
            supported_os=[Debian, Redhat, Suse],
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.StandardSSDLRS,
                disk_controller_type=schema.DiskControllerType.SCSI,
                max_data_disk_count=search_space.IntRange(min=1),
            ),
            environment_status=EnvironmentStatus.Deployed,
            remote_connection_required=False,
        ),
    )
    def verify_asr_540(
        self,
        environment: Environment,
        node: Node,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        try:
            settings = _Settings.from_variables(variables)
            if result.deadline is None:
                raise LisaException("ASR requires the actual testcase deadline")
            _Scenario(
                cast(AzurePlatform, environment.platform),
                environment,
                node,
                log,
                settings,
                case_deadline=result.deadline,
            ).run()
        except SkippedException:
            raise
        except Exception:
            environment.status = EnvironmentStatus.Bad
            raise
