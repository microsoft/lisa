# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import json
from datetime import datetime
from time import monotonic
from typing import Any, Dict, List, NoReturn, Optional, cast
from uuid import uuid4

from azure.core.exceptions import (
    AzureError,
    HttpResponseError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)
from azure.mgmt.compute.models import RunCommandInput, VirtualMachineInstanceView
from azure.mgmt.resource.resources import ResourceManagementClient
from azure.mgmt.resource.resources.models import (
    Deployment,
    DeploymentProperties,
    GenericResource,
)

from lisa import Logger
from lisa.microsoft.testsuites.azure.winre_artifact_configuration import (
    BUGCHECKER_FILES as _BUGCHECKER_FILES,
)
from lisa.microsoft.testsuites.azure.winre_guest_scripts import (
    is_winre_location as _is_winre_location,
)
from lisa.microsoft.testsuites.azure.winre_guest_scripts import (
    parse_preparation_receipt as _parse_preparation_receipt,
)
from lisa.microsoft.testsuites.azure.winre_guest_scripts import (
    parse_winre_configuration_receipt as _parse_winre_configuration_receipt,
)
from lisa.microsoft.testsuites.azure.winre_guest_scripts import (
    test_signing_script as _test_signing_script,
)
from lisa.microsoft.testsuites.azure.winre_guest_scripts import (
    winre_configuration_script as _winre_configuration_script,
)
from lisa.microsoft.testsuites.azure.winre_operations_logging_helper import (
    log_event as _log_event,
)
from lisa.microsoft.testsuites.azure.winre_operations_retry_helper import (
    TRANSIENT_OPERATION_ATTEMPTS as _TRANSIENT_OPERATION_ATTEMPTS,
)
from lisa.microsoft.testsuites.azure.winre_operations_retry_helper import (
    TRANSIENT_RETRY_DELAY as _TRANSIENT_RETRY_DELAY,
)
from lisa.microsoft.testsuites.azure.winre_operations_retry_helper import (
    is_access_error as _is_access_error,
)
from lisa.microsoft.testsuites.azure.winre_operations_retry_helper import (
    is_transient_operation_error as _is_transient_operation_error,
)
from lisa.microsoft.testsuites.azure.winre_operations_retry_helper import (
    remaining_timeout as _remaining_timeout,
)
from lisa.microsoft.testsuites.azure.winre_operations_retry_helper import (
    retry_transient_operation as _retry_transient_operation,
)
from lisa.microsoft.testsuites.azure.winre_operations_retry_helper import (
    sleep_with_cancellation as _sleep_with_cancellation,
)
from lisa.sut_orchestrator.azure.common import (
    get_resource_management_client,
    wait_operation,
)
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.util import LisaException, LisaTimeoutException, SkippedException
from lisa.util.parallel import check_cancelled

_VM_API_VERSION = "2025-11-01"
_EXTENSION_API_VERSION = "2022-11-01"
_RUN_COMMAND_API_VERSION = "2025-11-01"
_RECOVERY_OS = "windows preinstallation environment"
_STATE_POLL_INTERVAL = 15
_RELIABLE_STATE_OBSERVATIONS = 6
_FAILED_DEPLOYMENT_STATES = frozenset(("canceled", "cancelled", "failed"))


class _ArmDeploymentTimeout(LisaTimeoutException):
    pass


def _attach_artifact_managed_identity(
    compute: Any,
    group: str,
    vm_name: str,
    identity_resource_id: str,
    log: Logger,
) -> None:
    vm = compute.get(group, vm_name)
    current_identity = getattr(vm, "identity", None)

    current_identity_type = getattr(current_identity, "type", "")
    current_identity_type = (
        getattr(current_identity_type, "value", current_identity_type) or ""
    )
    current_identity_types = {
        identity_type.strip()
        for identity_type in str(current_identity_type).split(",")
        if identity_type.strip()
    }

    current_user_assigned = (
        getattr(current_identity, "user_assigned_identities", None) or {}
    )
    identities: Dict[str, Any] = {
        identity_id: {} for identity_id in current_user_assigned
    }
    if not any(
        identity_id.casefold() == identity_resource_id.casefold()
        for identity_id in identities
    ):
        identities[identity_resource_id] = {}

    identity_type = "UserAssigned"
    if "SystemAssigned" in current_identity_types:
        identity_type = "SystemAssigned, UserAssigned"
    update = {
        "identity": {
            "type": identity_type,
            "userAssignedIdentities": identities,
        }
    }
    update_arguments: Dict[str, Any] = {}
    etag = getattr(vm, "etag", None)
    if etag:
        update_arguments["if_match"] = etag

    operation = compute.begin_update(
        group,
        vm_name,
        update,
        **update_arguments,
    )
    wait_operation(operation)
    log.debug(
        f"Managed identity {identity_resource_id} attached to WinRE VM {vm_name}."
    )


def _reconcile_arm_deployment(
    client: ResourceManagementClient,
    group: str,
    deployment_name: str,
    deadline: float,
    timeout: int,
    log: Logger,
) -> bool:
    observed = False
    active_state_logged = False
    while True:
        check_cancelled()
        try:
            existing = client.deployments.get(group, deployment_name)
        except ResourceNotFoundError:
            if not observed:
                return False
        except Exception as error:
            if _is_access_error(error):
                status_code = cast(HttpResponseError, error).status_code
                raise SkippedException(
                    "Inconclusive: ARM deployment reconciliation was denied "
                    f"with status={status_code}."
                ) from error
            if not _is_transient_operation_error(error):
                raise
        else:
            observed = True
            state = str(
                getattr(existing.properties, "provisioning_state", "") or ""
            ).casefold()
            if state == "succeeded":
                return True
            if state in _FAILED_DEPLOYMENT_STATES:
                raise LisaException(
                    f"ARM deployment '{deployment_name}' reached terminal "
                    f"state '{state}'."
                )
            if not active_state_logged:
                log.info(
                    f"ARM deployment '{deployment_name}' was accepted and is "
                    f"still active with state '{state or 'unknown'}'; waiting "
                    "for its terminal state instead of resubmitting it."
                )
                active_state_logged = True

        remaining = deadline - monotonic()
        if remaining <= 0:
            raise _ArmDeploymentTimeout(
                f"ARM deployment '{deployment_name}' did not reach a terminal "
                f"state within {timeout} seconds."
            )
        _sleep_with_cancellation(min(_STATE_POLL_INTERVAL, remaining))


def _arm_deploy(
    client: ResourceManagementClient,
    group: str,
    name: str,
    template: Dict[str, Any],
    parameters: Dict[str, Any],
    log: Logger,
    timeout: int = 1800,
) -> None:
    deployment_name = f"{name}-{uuid4().hex[:12]}"
    _log_event(
        log,
        "arm_deployment_start",
        deployment=deployment_name,
        resource_group=group,
        timeout_seconds=timeout,
    )
    deployment = Deployment(
        properties=DeploymentProperties(
            mode="Incremental",
            template=template,
            parameters=parameters,
        )
    )

    deadline = monotonic() + timeout

    def deploy() -> None:
        remaining = _remaining_timeout(deadline, timeout)
        try:
            wait_operation(
                client.deployments.begin_create_or_update(
                    group,
                    deployment_name,
                    deployment,
                ),
                time_out=remaining,
                failure_identity=f"WinRE deployment '{deployment_name}'",
            )
        except LisaTimeoutException as error:
            raise _ArmDeploymentTimeout(
                f"ARM deployment '{deployment_name}' polling timed out: {error}"
            ) from error

    def deployment_succeeded() -> bool:
        return _reconcile_arm_deployment(
            client,
            group,
            deployment_name,
            deadline,
            timeout,
            log,
        )

    _retry_transient_operation(
        deploy,
        f"ARM deployment {deployment_name}",
        log,
        reconcile=deployment_succeeded,
        deadline=deadline,
    )
    _log_event(
        log,
        "arm_deployment_complete",
        deployment=deployment_name,
        resource_group=group,
    )


def _azure_error_summary(error: HttpResponseError) -> str:
    values: List[str] = []

    def collect(item: Any) -> None:
        if not item:
            return
        code = str(getattr(item, "code", "") or "").strip()
        message = " ".join(str(getattr(item, "message", "") or "").split())
        value = ": ".join(part for part in (code, message) if part)
        if value and value not in values:
            values.append(value)
        for detail in getattr(item, "details", []) or []:
            collect(detail)
        inner_error = getattr(item, "innererror", None)
        if inner_error and not isinstance(inner_error, dict):
            collect(inner_error)

    collect(getattr(error, "error", None))
    if not values:
        fallback = " ".join(str(getattr(error, "message", "") or error).split())
        if fallback:
            values.append(fallback)
    return " | ".join(values) if values else type(error).__name__


def _raise_azure_operation_failure(error: Exception, log: Logger) -> NoReturn:
    if isinstance(error, HttpResponseError):
        details = _azure_error_summary(error)
        if _is_access_error(error):
            _log_event(
                log,
                "azure_operation_inconclusive",
                details=details,
                reason="access_denied",
                status_code=error.status_code,
            )
            log.info(
                f"WinRE Azure operation was denied: status={error.status_code}, "
                f"details={details}."
            )
            raise SkippedException(
                f"Inconclusive: Azure operation was denied with "
                f"status={error.status_code}: {details}."
            ) from error
        _log_event(
            log,
            "azure_operation_failed",
            details=details,
            status_code=error.status_code,
        )
        log.error(
            f"WinRE Azure operation failed: status={error.status_code}, "
            f"details={details}."
        )
        raise LisaException(f"WinRE Azure operation failed: {details}.") from error
    if isinstance(error, _ArmDeploymentTimeout):
        _log_event(
            log,
            "azure_operation_inconclusive",
            details=str(error),
            reason="arm_deployment_timeout",
        )
        log.info(f"WinRE ARM deployment polling timed out: {error}.")
        raise SkippedException(
            f"Inconclusive: WinRE ARM deployment polling timed out: {error}."
        ) from error
    if isinstance(error, LisaTimeoutException):
        _log_event(
            log,
            "azure_operation_failed",
            details=str(error),
            reason="timeout",
        )
        log.error(f"WinRE Azure operation timed out: {error}.")
        raise LisaException(f"WinRE Azure operation timed out: {error}.") from error
    if isinstance(error, (ServiceRequestError, ServiceResponseError)):
        _log_event(
            log,
            "azure_operation_inconclusive",
            error_type=type(error).__name__,
            reason="transport_failure",
        )
        log.info(
            "WinRE Azure operation could not be observed because of a transport "
            f"failure: type={type(error).__name__}."
        )
        raise SkippedException(
            "Inconclusive: Azure operation could not be observed because of a "
            "transport failure."
        ) from error
    raise error


def _verify_recovery_profile(
    platform: AzurePlatform,
    group: str,
    vm_name: str,
    log: Logger,
) -> None:
    resource_id = (
        f"/subscriptions/{platform.subscription_id}/resourceGroups/{group}"
        f"/providers/Microsoft.Compute/virtualMachines/{vm_name}"
    )
    resource_client = get_resource_management_client(
        platform.credential,
        platform.subscription_id,
        platform.cloud,
    )

    def read_resource() -> GenericResource:
        return cast(
            GenericResource,
            resource_client.resources.get_by_id(resource_id, _VM_API_VERSION),
        )

    try:
        resource = _retry_transient_operation(
            read_resource,
            "read VM recovery profile",
            log,
        )
    except (HttpResponseError, ServiceRequestError, ServiceResponseError) as error:
        raise SkippedException(
            "Inconclusive: Azure did not return the VM recovery profile."
        ) from error
    properties = cast(Dict[str, Any], resource.properties or {})
    os_type = properties.get("storageProfile", {}).get("osDisk", {}).get("osType", "")
    recovery_enabled = properties.get("recoveryProfile", {}).get(
        "enableWindowsRecovery"
    )
    security_profile = properties.get("securityProfile") or {}
    security_type = security_profile.get("securityType", "Standard")
    uefi_settings = security_profile.get("uefiSettings") or {}
    secure_boot = uefi_settings.get("secureBootEnabled")
    log.info(
        f"Read LISA VM deployment profile: resourceId={resource_id}, "
        f"osType={os_type}, enableWindowsRecovery={recovery_enabled}, "
        f"securityType={security_type or 'Standard'}, secureBoot={secure_boot}."
    )
    if str(os_type).casefold() != "windows":
        raise SkippedException(
            f"Inconclusive: Azure reports OS type '{os_type}', expected Windows."
        )
    if recovery_enabled is not True:
        raise LisaException(
            "The LISA VM does not have " "recoveryProfile.enableWindowsRecovery=true."
        )
    if secure_boot is True:
        raise SkippedException(
            "Inconclusive: BugChecker requires Windows test-signing, which cannot "
            "be enabled while Secure Boot is active."
        )
    log.info("Validated Windows OS type and recovery-enabled VM profile.")


def _wait_for_vm_provisioning(
    compute: Any,
    group: str,
    vm_name: str,
    log: Logger,
    timeout: int = 900,
) -> Any:
    started = monotonic()
    deadline = started + timeout
    attempt = 0
    successful_observations = 0
    consecutive_transient_failures = 0
    while monotonic() < deadline:
        check_cancelled()
        attempt += 1
        try:
            machine = compute.get(group, vm_name)
        except (HttpResponseError, ServiceRequestError, ServiceResponseError) as error:
            if not _is_transient_operation_error(error):
                raise SkippedException(
                    "Inconclusive: Azure did not return the VM provisioning state."
                ) from error
            consecutive_transient_failures += 1
            if consecutive_transient_failures == _TRANSIENT_OPERATION_ATTEMPTS:
                raise SkippedException(
                    "Inconclusive: Azure did not reliably return the VM "
                    "provisioning state."
                ) from error
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            _sleep_with_cancellation(min(_TRANSIENT_RETRY_DELAY, remaining))
            continue

        consecutive_transient_failures = 0
        successful_observations += 1
        state = str(machine.provisioning_state or "").casefold()
        _log_event(
            log,
            "vm_provisioning_observation",
            attempt=attempt,
            provisioning_state=state or "missing",
        )
        if state == "succeeded":
            return machine
        if state in ("failed", "canceled", "cancelled"):
            raise LisaException(
                f"The VM provisioning state is '{machine.provisioning_state}'."
            )
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        _sleep_with_cancellation(min(_STATE_POLL_INTERVAL, remaining))

    if successful_observations >= _RELIABLE_STATE_OBSERVATIONS:
        raise LisaException(
            f"The VM did not reach provisioning state 'Succeeded' within {timeout}s."
        )
    raise SkippedException(
        "Inconclusive: the VM provisioning state could not be observed reliably."
    )


def _provisioned(component: Any) -> bool:
    return any(
        (status.code or "").casefold() == "provisioningstate/succeeded"
        for status in (component.statuses or [])
    )


def _in_recovery(view: VirtualMachineInstanceView) -> bool:
    return _RECOVERY_OS in (view.os_name or "").casefold()


def _recovery_extension(view: VirtualMachineInstanceView) -> Any:
    return next(
        (
            extension
            for extension in (view.extensions or [])
            if "windowsrecovery" in (extension.name or "").casefold()
        ),
        None,
    )


def _status_summary(statuses: Any) -> str:
    values = []
    for status in statuses or []:
        values.append(
            f"{status.code or 'no-code'}/{status.display_status or 'no-display'}"
        )
    return ", ".join(values) if values else "none"


def _instance_view_summary(view: VirtualMachineInstanceView) -> str:
    agent = _status_summary(view.vm_agent.statuses if view.vm_agent else [])
    extensions: List[str] = []
    for extension in view.extensions or []:
        extensions.append(
            f"{extension.name or 'unnamed'}[statuses="
            f"{_status_summary(extension.statuses)},substatuses="
            f"{_status_summary(extension.substatuses)}]"
        )
    extension_summary = "; ".join(extensions) if extensions else "none"
    return (
        f"osName={view.os_name or 'unknown'}, vmAgent=[{agent}], "
        f"extensions=[{extension_summary}]"
    )


def _wait_for(
    compute: Any,
    group: str,
    vm_name: str,
    label: str,
    condition: Any,
    timeout: int,
    log: Logger,
    fail_on_timeout: bool = False,
) -> VirtualMachineInstanceView:
    started = monotonic()
    deadline = started + timeout
    attempt = 0
    successful_observations = 0
    consecutive_successful_observations = 0
    consecutive_transient_failures = 0
    log.info(
        f"Starting WinRE wait: label='{label}', resourceGroup={group}, "
        f"vm={vm_name}, timeout={timeout}s."
    )
    _log_event(
        log,
        "state_wait_start",
        label=label,
        resource_group=group,
        timeout_seconds=timeout,
        vm=vm_name,
    )
    while monotonic() < deadline:
        check_cancelled()
        attempt += 1
        try:
            view = compute.instance_view(group, vm_name)
        except (HttpResponseError, ServiceRequestError, ServiceResponseError) as error:
            if isinstance(error, HttpResponseError) and not (
                _is_transient_operation_error(error)
            ):
                if _is_access_error(error):
                    _log_event(
                        log,
                        "state_wait_access_denied",
                        label=label,
                        status_code=error.status_code,
                    )
                    raise SkippedException(
                        f"Inconclusive: could not read {label}; "
                        f"status={error.status_code}."
                    ) from error
                _log_event(
                    log,
                    "state_wait_permanent_error",
                    label=label,
                    status_code=error.status_code,
                )
                raise SkippedException(
                    f"Inconclusive: could not read {label}; "
                    f"status={error.status_code}."
                ) from error
            consecutive_successful_observations = 0
            consecutive_transient_failures += 1
            elapsed = int(monotonic() - started)
            log.info(
                f"WinRE poll could not read instance view: label='{label}', "
                f"attempt={attempt}, elapsed={elapsed}s, "
                f"errorType={type(error).__name__}, consecutiveFailures="
                f"{consecutive_transient_failures}/"
                f"{_TRANSIENT_OPERATION_ATTEMPTS}."
            )
            _log_event(
                log,
                "state_wait_transient_error",
                attempt=attempt,
                consecutive_failures=consecutive_transient_failures,
                elapsed_seconds=elapsed,
                error_type=type(error).__name__,
                label=label,
                max_attempts=_TRANSIENT_OPERATION_ATTEMPTS,
            )
            if consecutive_transient_failures == _TRANSIENT_OPERATION_ATTEMPTS:
                _log_event(
                    log,
                    "state_wait_inconclusive",
                    label=label,
                    reason="transient_read_exhaustion",
                )
                raise SkippedException(
                    "Inconclusive: could not reliably observe "
                    f"{label} after {_TRANSIENT_OPERATION_ATTEMPTS} "
                    "consecutive transient failures."
                ) from error
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            _sleep_with_cancellation(min(_TRANSIENT_RETRY_DELAY, remaining))
            continue
        consecutive_transient_failures = 0
        successful_observations += 1
        consecutive_successful_observations += 1
        elapsed = int(monotonic() - started)
        extension = _recovery_extension(view)
        _log_event(
            log,
            "state_wait_observation",
            attempt=attempt,
            elapsed_seconds=elapsed,
            extension_present=extension is not None,
            extension_provisioned=bool(extension and _provisioned(extension)),
            in_recovery=_in_recovery(view),
            label=label,
            os_name=view.os_name or "unknown",
            vm_agent_provisioned=bool(view.vm_agent and _provisioned(view.vm_agent)),
        )
        log.info(
            f"WinRE poll: label='{label}', attempt={attempt}, elapsed={elapsed}s, "
            f"{_instance_view_summary(view)}"
        )
        if condition(view):
            _log_event(
                log,
                "state_wait_complete",
                attempts=attempt,
                elapsed_seconds=elapsed,
                label=label,
            )
            log.info(
                f"Completed WinRE wait: label='{label}', attempts={attempt}, "
                f"elapsed={elapsed}s."
            )
            return view
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        _sleep_with_cancellation(min(_STATE_POLL_INTERVAL, remaining))
    log.info(
        f"Timed out waiting for WinRE state: label='{label}', "
        f"resourceGroup={group}, vm={vm_name}, timeout={timeout}s."
    )
    _log_event(
        log,
        "state_wait_timeout",
        consecutive_successful_observations=consecutive_successful_observations,
        label=label,
        successful_observations=successful_observations,
        timeout_seconds=timeout,
    )
    if fail_on_timeout and successful_observations >= _RELIABLE_STATE_OBSERVATIONS:
        _log_event(
            log,
            "state_wait_failed",
            label=label,
            reason="expected_state_not_reached",
        )
        raise LisaException(
            f"{label} did not reach the expected state within {timeout}s after "
            f"{successful_observations} successful observations."
        )
    _log_event(
        log,
        "state_wait_inconclusive",
        label=label,
        reason="insufficient_reliable_observations",
    )
    raise SkippedException(
        f"Inconclusive: did not reliably observe {label} within {timeout}s; "
        f"successfulObservations={successful_observations}, "
        f"consecutiveSuccessfulObservations="
        f"{consecutive_successful_observations}."
    )


def _extension_ready(view: VirtualMachineInstanceView) -> bool:
    extension = _recovery_extension(view)
    return bool(
        view.vm_agent
        and _provisioned(view.vm_agent)
        and extension
        and _provisioned(extension)
        and not _in_recovery(view)
    )


def _wait_for_extension_ready(
    compute: Any,
    group: str,
    vm_name: str,
    log: Logger,
    timeout: int = 1800,
) -> None:
    view = _wait_for(
        compute,
        group,
        vm_name,
        "Windows Recovery Extension readiness",
        _extension_ready,
        timeout,
        log,
        fail_on_timeout=True,
    )
    extension = _recovery_extension(view)
    log.info(
        f"Windows Recovery Extension: type={extension.type or 'unknown'}, "
        f"version={extension.type_handler_version or 'unknown'}."
    )


def _run_guest_powershell(
    compute: Any,
    group: str,
    vm_name: str,
    script: str,
    label: str,
    log: Logger,
    timeout: int = 900,
) -> str:
    log.info(
        f"Submitting WinRE guest command: label='{label}', resourceGroup={group}, "
        f"vm={vm_name}, timeout={timeout}s."
    )
    _log_event(
        log,
        "guest_command_start",
        label=label,
        resource_group=group,
        timeout_seconds=timeout,
        vm=vm_name,
    )
    deadline = monotonic() + timeout

    def run_command() -> Any:
        remaining = _remaining_timeout(deadline, timeout)
        return wait_operation(
            compute.begin_run_command(
                resource_group_name=group,
                vm_name=vm_name,
                parameters=RunCommandInput(
                    command_id="RunPowerShellScript",
                    script=[script],
                ),
            ),
            time_out=remaining,
            failure_identity=f"WinRE guest command '{label}'",
        )

    result = _retry_transient_operation(
        run_command,
        f"guest command {label}",
        log,
        deadline=deadline,
    )
    values = (result or {}).get("value", [])
    messages = [
        str(value.get("message", ""))
        for value in values
        if isinstance(value, dict) and value.get("message")
    ]
    failures = [
        str(value.get("message", "") or value.get("code", ""))
        for value in values
        if isinstance(value, dict)
        and (
            str(value.get("code", "")).casefold().endswith("/failed")
            or str(value.get("level", "")).casefold() == "error"
        )
    ]
    output = "\n".join(messages)
    for line in output.splitlines():
        log.info(f"WinRE guest command output: label='{label}', line={line}")
    if failures:
        _log_event(
            log,
            "guest_command_failed",
            failure_count=len(failures),
            label=label,
        )
        raise LisaException(
            f"WinRE guest command '{label}' reported failure: " + "\n".join(failures)
        )
    log.info(
        f"Completed WinRE guest command: label='{label}', "
        f"outputLines={len(output.splitlines())}."
    )
    _log_event(
        log,
        "guest_command_complete",
        label=label,
        output_lines=len(output.splitlines()),
    )
    return output


def _validate_winre_configuration(
    compute: Any,
    group: str,
    vm_name: str,
    log: Logger,
) -> str:
    _log_event(
        log,
        "winre_configuration_validation_start",
        attempts=_TRANSIENT_OPERATION_ATTEMPTS,
        resource_group=group,
        vm=vm_name,
    )
    last_status = ""
    last_location = ""
    last_wim_exists = False
    last_error_type = ""
    successful_observations = 0
    for attempt in range(1, _TRANSIENT_OPERATION_ATTEMPTS + 1):
        check_cancelled()
        operation_id = str(uuid4())
        try:
            output = _run_guest_powershell(
                compute,
                group,
                vm_name,
                _winre_configuration_script(operation_id),
                "read WinRE configuration",
                log,
            )
        except LisaTimeoutException as error:
            raise SkippedException(
                "Inconclusive: reagentc did not complete within its timeout."
            ) from error
        except SkippedException:
            raise
        except LisaException as error:
            last_status = ""
            last_location = ""
            last_wim_exists = False
            last_error_type = type(error).__name__
        else:
            try:
                (
                    last_status,
                    last_location,
                    last_wim_exists,
                ) = _parse_winre_configuration_receipt(output, operation_id)
                last_error_type = ""
                successful_observations += 1
            except SkippedException as error:
                last_status = ""
                last_location = ""
                last_wim_exists = False
                last_error_type = type(error).__name__

        status_enabled = last_status.casefold() == "enabled"
        location_valid = _is_winre_location(last_location)
        _log_event(
            log,
            "winre_configuration_observation",
            attempt=attempt,
            error_type=last_error_type or None,
            location=last_location or None,
            location_valid=location_valid,
            status=last_status or None,
            status_enabled=status_enabled,
            wim_exists=last_wim_exists,
        )
        if status_enabled and location_valid and last_wim_exists:
            _log_event(
                log,
                "winre_configuration_validation_complete",
                attempts=attempt,
                location=last_location,
                status=last_status,
                wim_exists=last_wim_exists,
            )
            return last_location

        if attempt < _TRANSIENT_OPERATION_ATTEMPTS:
            _sleep_with_cancellation(_TRANSIENT_RETRY_DELAY)

    _log_event(
        log,
        "winre_configuration_validation_failed",
        attempts=_TRANSIENT_OPERATION_ATTEMPTS,
        error_type=last_error_type or None,
        location=last_location or None,
        status=last_status or None,
        wim_exists=last_wim_exists,
    )
    if successful_observations == 0:
        raise SkippedException(
            "Inconclusive: reagentc did not return a valid WinRE configuration "
            f"after {_TRANSIENT_OPERATION_ATTEMPTS} attempts."
        )
    raise LisaException(
        "WinRE configuration was not ready after "
        f"{_TRANSIENT_OPERATION_ATTEMPTS} attempts: "
        f"status='{last_status or 'missing'}', "
        f"location='{last_location or 'missing'}', "
        f"wimExists={last_wim_exists}."
    )


def _run_test_signing_command(
    compute: Any,
    group: str,
    vm_name: str,
    enable_test_signing: bool,
    log: Logger,
    timeout: int = 900,
) -> datetime:
    operation_id = str(uuid4())
    action = "enable" if enable_test_signing else "verify"
    try:
        output = _run_guest_powershell(
            compute,
            group,
            vm_name,
            _test_signing_script(operation_id, enable_test_signing),
            f"{action} test-signing",
            log,
            timeout=timeout,
        )
    except LisaTimeoutException:
        raise
    except LisaException as error:
        raise SkippedException(
            f"Inconclusive: failed to {action} Windows test-signing: {error}"
        ) from error
    return _parse_preparation_receipt(output, operation_id)


def _submit_restart(
    compute: Any,
    group: str,
    vm_name: str,
    log: Logger,
) -> Optional[Any]:
    _log_event(
        log,
        "restart_submission_start",
        resource_group=group,
        vm=vm_name,
    )
    try:
        restart = compute.begin_restart(group, vm_name)
        _log_event(
            log,
            "restart_submission_accepted",
            resource_group=group,
            vm=vm_name,
        )
        return restart
    except (HttpResponseError, ServiceRequestError, ServiceResponseError) as error:
        if not _is_transient_operation_error(error):
            raise
        log.info(
            "WinRE restart submission returned a transient ambiguous response; "
            f"resourceGroup={group}, vm={vm_name}, "
            f"errorType={type(error).__name__}. The VM state will be observed "
            "instead of submitting a duplicate restart."
        )
        _log_event(
            log,
            "restart_submission_ambiguous",
            error_type=type(error).__name__,
            resource_group=group,
            vm=vm_name,
        )
        return None


def _wait_for_new_boot(
    compute: Any,
    group: str,
    vm_name: str,
    previous_boot: datetime,
    log: Logger,
    timeout: int = 900,
    fail_on_timeout: bool = True,
) -> datetime:
    started = monotonic()
    deadline = started + timeout
    attempt = 0
    _log_event(
        log,
        "boot_wait_start",
        fail_on_timeout=fail_on_timeout,
        previous_boot=previous_boot.isoformat(),
        timeout_seconds=timeout,
    )
    while monotonic() < deadline:
        check_cancelled()
        attempt += 1
        command_timeout = _remaining_timeout(deadline, timeout)
        try:
            current_boot = _run_test_signing_command(
                compute,
                group,
                vm_name,
                False,
                log,
                timeout=command_timeout,
            )
        except LisaTimeoutException:
            if monotonic() >= deadline:
                break
            raise
        if monotonic() >= deadline:
            _log_event(
                log,
                "boot_wait_observation_rejected",
                attempt=attempt,
                current_boot=current_boot.isoformat(),
                reason="deadline_exceeded",
            )
            log.info(
                "Rejected a Windows boot-time observation returned after the "
                f"shared {timeout}s deadline."
            )
            break
        elapsed = int(monotonic() - started)
        log.info(
            f"Observed Windows boot time after test-signing restart: "
            f"attempt={attempt}, elapsed={elapsed}s, "
            f"previousBoot={previous_boot.isoformat()}, "
            f"currentBoot={current_boot.isoformat()}."
        )
        _log_event(
            log,
            "boot_wait_observation",
            attempt=attempt,
            current_boot=current_boot.isoformat(),
            elapsed_seconds=elapsed,
            previous_boot=previous_boot.isoformat(),
        )
        if current_boot > previous_boot:
            _log_event(
                log,
                "boot_wait_complete",
                attempts=attempt,
                current_boot=current_boot.isoformat(),
                elapsed_seconds=elapsed,
            )
            return current_boot
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        _sleep_with_cancellation(min(_STATE_POLL_INTERVAL, remaining))

    message = (
        "the test-signing restart did not produce a newer Windows boot time "
        f"within {timeout}s"
    )
    if fail_on_timeout:
        _log_event(log, "boot_wait_failed", reason="new_boot_not_observed")
        raise LisaException(message)
    _log_event(log, "boot_wait_inconclusive", reason="new_boot_not_observed")
    raise SkippedException(f"Inconclusive: {message}.")


def _prepare_bugchecker(
    compute: Any,
    group: str,
    vm_name: str,
    log: Logger,
) -> None:
    log.info(
        f"Enabling Windows test-signing before BugChecker installation on "
        f"{group}/{vm_name}."
    )
    previous_boot = _run_test_signing_command(
        compute,
        group,
        vm_name,
        True,
        log,
    )
    log.info(f"Test-signing enabled on {group}/{vm_name}; restarting to apply it.")
    restart = _submit_restart(compute, group, vm_name, log)
    if restart:
        restart_deadline = monotonic() + 900

        def wait_for_restart() -> Any:
            remaining = _remaining_timeout(restart_deadline, 900)
            return wait_operation(
                restart,
                time_out=remaining,
                failure_identity="WinRE test-signing restart",
            )

        _retry_transient_operation(
            wait_for_restart,
            "wait for WinRE test-signing restart",
            log,
            deadline=restart_deadline,
        )
    if restart:
        log.info(
            f"Test-signing restart operation completed for {group}/{vm_name}; "
            "waiting for the Windows Recovery Extension and VM Agent."
        )
    else:
        log.info(
            f"Reconciling the ambiguous test-signing restart for "
            f"{group}/{vm_name} through extension readiness and boot time."
        )
    _wait_for_extension_ready(compute, group, vm_name, log)
    current_boot = _wait_for_new_boot(
        compute,
        group,
        vm_name,
        previous_boot,
        log,
        fail_on_timeout=restart is not None,
    )
    log.info(
        f"Verified test-signing after reboot on {group}/{vm_name}: "
        f"previousBoot={previous_boot.isoformat()}, "
        f"currentBoot={current_boot.isoformat()}."
    )


def _install_bugchecker_with_retry(
    compute: Any,
    arm: ResourceManagementClient,
    group: str,
    vm_name: str,
    location: str,
    urls: Dict[str, str],
    identity_id: str,
    client_id: str,
    log: Logger,
) -> None:
    def attached() -> bool:
        identity = compute.get(group, vm_name).identity
        assigned = identity and identity.user_assigned_identities
        return any(key.casefold() == identity_id.casefold() for key in assigned or {})

    def restore_if_missing() -> bool:
        try:
            if attached():
                return False
            log.info("Restoring missing WinRE artifact identity before BugChecker.")
            _attach_artifact_managed_identity(compute, group, vm_name, identity_id, log)
            if not attached():
                raise LisaException("WinRE artifact identity was not restored.")
            return True
        except AzureError as error:
            raise LisaException(f"WinRE identity check failed: {error}") from error

    restore_if_missing()
    try:
        _install_bugchecker(arm, group, vm_name, location, urls, client_id, log)
    except HttpResponseError as error:
        details = _azure_error_summary(error).casefold()
        if (
            "winrebugchecker" not in details
            or "error code: '72'" not in details
            or "unable to download the msi" not in details
        ):
            raise
        if not restore_if_missing():
            raise
        log.info("Retrying BugChecker once after restoring the artifact identity.")
        try:
            _install_bugchecker(arm, group, vm_name, location, urls, client_id, log)
        except (AzureError, LisaException) as retry_error:
            raise LisaException(
                f"BugChecker retry failed: {retry_error}"
            ) from retry_error


def _install_bugchecker(
    arm: ResourceManagementClient,
    group: str,
    vm_name: str,
    location: str,
    urls: Dict[str, str],
    managed_identity_client_id: str,
    log: Logger,
) -> None:
    log.info(
        f"Deploying BugChecker Custom Script Extension: resourceGroup={group}, "
        f"vm={vm_name}, location={location}, files={list(_BUGCHECKER_FILES)}."
    )
    template = {
        "$schema": (
            "https://schema.management.azure.com/schemas/"
            "2019-04-01/deploymentTemplate.json#"
        ),
        "contentVersion": "1.0.0.0",
        "parameters": {
            "protectedSettings": {"type": "secureObject"},
        },
        "resources": [
            {
                "type": "Microsoft.Compute/virtualMachines/extensions",
                "apiVersion": _EXTENSION_API_VERSION,
                "name": f"{vm_name}/WinREBugChecker",
                "location": location,
                "properties": {
                    "publisher": "Microsoft.Compute",
                    "type": "CustomScriptExtension",
                    "typeHandlerVersion": "1.10",
                    "autoUpgradeMinorVersion": True,
                    "forceUpdateTag": uuid4().hex,
                    "settings": {},
                    "protectedSettings": "[parameters('protectedSettings')]",
                },
            }
        ],
    }
    protected_settings = {
        "fileUris": [urls[name] for name in _BUGCHECKER_FILES],
        "managedIdentity": {"clientId": managed_identity_client_id},
        "commandToExecute": (
            "powershell.exe -ExecutionPolicy Bypass "
            '-File BugChecker.ps1 -DownloadFolder "%CD%"'
        ),
    }
    _arm_deploy(
        arm,
        group,
        "winre-install-bugchecker",
        template,
        {"protectedSettings": {"value": protected_settings}},
        log,
    )
    log.info(
        f"BugChecker Custom Script Extension completed successfully on "
        f"{group}/{vm_name}."
    )


def _submit_recovery_run_command(
    arm: ResourceManagementClient,
    group: str,
    vm_name: str,
    location: str,
    command_name: str,
    script: str,
    remediation_name: str,
    log: Logger,
) -> None:
    log.info(
        f"Submitting recovery run command: resourceGroup={group}, vm={vm_name}, "
        f"command={command_name}, remediation={remediation_name}."
    )
    template = {
        "$schema": (
            "https://schema.management.azure.com/schemas/"
            "2019-04-01/deploymentTemplate.json#"
        ),
        "contentVersion": "1.0.0.0",
        "parameters": {"script": {"type": "secureString"}},
        "resources": [
            {
                "type": "Microsoft.Compute/virtualMachines/runCommands",
                "apiVersion": _RUN_COMMAND_API_VERSION,
                "name": f"{vm_name}/{command_name}",
                "location": location,
                "properties": {
                    "isRecoveryRunCommand": True,
                    "source": {"script": "[parameters('script')]"},
                },
            }
        ],
    }
    _arm_deploy(
        arm,
        group,
        f"winre-{command_name}",
        template,
        {"script": {"value": script}},
        log,
        timeout=3600,
    )
    log.info(
        f"Recovery run command deployment completed: command={command_name}, "
        f"remediation={remediation_name}."
    )


def _recovery_plugin_status(view: VirtualMachineInstanceView) -> Dict[str, Any]:
    extension = _recovery_extension(view)
    if not extension:
        return {}
    for status in extension.substatuses or []:
        if (status.code or "").casefold() != (
            "componentstatus/recoverypluginstatus/succeeded"
        ).casefold():
            continue
        try:
            value = json.loads(status.message or "{}")
        except json.JSONDecodeError as error:
            raise SkippedException(
                "Inconclusive: recovery plugin status is not valid JSON."
            ) from error
        if isinstance(value, dict):
            return value
    return {}


def _non_correcting_remediation_complete(
    view: VirtualMachineInstanceView, expected: str, log: Logger
) -> bool:
    expected_name = expected.casefold()
    if view.os_name and not _in_recovery(view):
        raise LisaException(f"The VM exited WinRE before {expected} was confirmed.")
    status = _recovery_plugin_status(view)
    remediation = next(
        (
            item
            for item in status.get("remediations", [])
            if expected_name
            in str(item.get("fileName") or item.get("displayName") or "").casefold()
        ),
        None,
    )
    if not remediation:
        return False
    phase = status.get("phases", {}).get("RemediationExecution", {})
    source = str(remediation.get("source") or "").casefold()
    detect_exit = remediation.get("detect", {}).get("exitCode")
    remediate = remediation.get("remediate", {})
    outcome = str(remediate.get("outcome") or "").casefold()
    phase_status = str(phase.get("status") or "").casefold()
    phase_message = str(phase.get("message") or "").casefold()
    log.info(
        f"Non-correcting remediation status: remediation={expected}, "
        f"source={source or 'unknown'}, detectExitCode={detect_exit}, "
        f"remediateExitCode={remediate.get('exitCode')}, "
        f"outcome={outcome or 'unknown'}, "
        f"phaseStatus={phase_status or 'unknown'}, "
        f"inWinRE={_in_recovery(view)}."
    )
    _log_event(
        log,
        "non_correcting_remediation_observation",
        detect_exit_code=detect_exit,
        in_recovery=_in_recovery(view),
        outcome=outcome or "unknown",
        phase_status=phase_status or "unknown",
        remediate_exit_code=remediate.get("exitCode"),
        remediation=expected,
        source=source or "unknown",
    )
    if (
        source == "custom"
        and detect_exit == 0
        and remediate.get("exitCode") == 0
        and outcome == "succeeded"
        and phase_status == "success"
        and "attempted" in phase_message
        and _in_recovery(view)
    ):
        return True
    if phase_status in ("success", "failed"):
        raise LisaException(
            f"{expected} did not report the expected non-correcting result."
        )
    return False


def _wait_for_non_correcting_remediation(
    compute: Any,
    group: str,
    vm_name: str,
    expected: str,
    log: Logger,
) -> None:
    _wait_for(
        compute,
        group,
        vm_name,
        f"successful execution of non-correcting remediation {expected}",
        lambda view: _non_correcting_remediation_complete(view, expected, log),
        1800,
        log,
        fail_on_timeout=True,
    )


def _recovery_complete(
    view: VirtualMachineInstanceView, expected: str, log: Logger
) -> bool:
    if not view.os_name or _in_recovery(view):
        return False
    if not view.vm_agent or not _provisioned(view.vm_agent):
        return False
    extension = _recovery_extension(view)
    if not extension or not _provisioned(extension):
        return False
    run_command_ready = any(
        (
            "runcommandservice" in (item.name or "").casefold()
            or (item.name or "").casefold() == "runcommandwindows"
        )
        and _provisioned(item)
        for item in (view.extensions or [])
    )
    for status in extension.substatuses or []:
        code = status.code or ""
        if not (
            "WindowsRecovery_AppliedRemediation" in code
            or code == "ComponentStatus/WindowsRecoverySummary/succeeded"
        ):
            continue
        message = status.message or ""
        completed = "Recovery completed" in message
        mentions_expected = expected in message
        log.debug(
            f"Corrective recovery evidence: substatus={code}, "
            f"runCommandReady={run_command_ready}, recoveryCompleted={completed}, "
            f"mentionsExpectedRemediation={mentions_expected}, expected={expected}."
        )
        if completed and mentions_expected:
            log.info(
                "Observed completed corrective remediation: "
                f"remediation={expected}, "
                f"substatus={code}."
            )
            _log_event(
                log,
                "corrective_remediation_complete",
                recovery_completed=completed,
                remediation=expected,
                run_command_ready=run_command_ready,
                substatus=code,
            )
            return True
    return False


def _wait_for_recovery(
    compute: Any,
    group: str,
    vm_name: str,
    expected: str,
    log: Logger,
) -> None:
    _wait_for(
        compute,
        group,
        vm_name,
        f"recovery completion with {expected}",
        lambda view: _recovery_complete(view, expected, log),
        2100,
        log,
        fail_on_timeout=True,
    )
