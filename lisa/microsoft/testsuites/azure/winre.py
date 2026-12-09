# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import base64
import json
import re
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    NoReturn,
    Optional,
    Tuple,
    TypeVar,
    cast,
)
from uuid import uuid4

from azure.core.exceptions import (
    AzureError,
    HttpResponseError,
    ResourceExistsError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)
from azure.mgmt.compute.models import (
    RunCommandInput,
    VirtualMachine,
    VirtualMachineInstanceView,
)
from azure.mgmt.resource.resources import ResourceManagementClient
from azure.mgmt.resource.resources.models import (
    Deployment,
    DeploymentProperties,
    GenericResource,
)
from azure.storage.blob import BlobSasPermissions, BlobServiceClient, generate_blob_sas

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
from lisa.operating_system import Windows
from lisa.secret import PATTERN_URL, add_secret
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.common import (
    check_or_create_storage_account,
    delete_storage_account,
    get_compute_client,
    get_node_context,
    get_resource_management_client,
    get_storage_credential,
    wait_operation,
)
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.util import LisaException, LisaTimeoutException, SkippedException
from lisa.util.parallel import check_cancelled

_VM_API_VERSION = "2025-11-01"
_EXTENSION_API_VERSION = "2022-11-01"
_RUN_COMMAND_API_VERSION = "2025-11-01"
_RECOVERY_OS = "windows preinstallation environment"
_TRANSIENT_OPERATION_ATTEMPTS = 6
_TRANSIENT_RETRY_DELAY = 60
_STATE_POLL_INTERVAL = 15
_CANCELLATION_POLL_INTERVAL = 1
_LOCAL_FILE_RETRY_DELAY = 5
_RELIABLE_STATE_OBSERVATIONS = 6
_TRANSIENT_HTTP_STATUS_CODES = frozenset((408, 409, 429, 500, 502, 503, 504))
_CUSTOM_REMEDIATION_PATH = (
    "C:\\Packages\\Plugins\\Microsoft.Azure.Extensions.Edp."
    "WindowsRecoveryExtensionTest\\CustomRemediations"
)
_BUGCHECKER_FILES = (
    "BugChecker.ps1",
    "BugChecker.cat",
    "BugChecker.inf",
    "BugChecker.sys",
)
_NON_CORRECTING_REMEDIATION = "HelloWorldRemediation.exe"
_CORRECTED_REMEDIATION = "CorrectedRemediation.exe"
_PREPARATION_RECEIPT_PREFIX = "WINRE_PREPARATION:"
_WINRE_CONFIGURATION_RECEIPT_PREFIX = "WINRE_CONFIGURATION:"
_REQUIRED_ARTIFACTS = _BUGCHECKER_FILES + (
    _NON_CORRECTING_REMEDIATION,
    _CORRECTED_REMEDIATION,
)
_ARTIFACT_ACCOUNT_URL = "https://winre.blob.core.windows.net"
_ARTIFACT_BLOBS = (
    "bugchecker/BugChecker.cat",
    "bugchecker/BugChecker.ps1",
    "bugchecker/BugChecker.inf",
    "bugchecker/BugChecker.sys",
    "remediations/HelloWorldRemediation.exe",
    "remediations/CorrectedRemediation.exe",
)

_T = TypeVar("_T")


def _log_event(log: Logger, event: str, **fields: Any) -> None:
    payload = {"event": event, **fields}
    log.info(f"WINRE_EVENT {json.dumps(payload, sort_keys=True, default=str)}")


def _is_transient_operation_error(error: Exception) -> bool:
    if isinstance(error, (ServiceRequestError, ServiceResponseError)):
        return True
    return isinstance(error, HttpResponseError) and (
        error.status_code in _TRANSIENT_HTTP_STATUS_CODES
    )


def _is_access_error(error: Exception) -> bool:
    return isinstance(error, HttpResponseError) and error.status_code in (401, 403)


def _sleep_with_cancellation(seconds: float) -> None:
    deadline = monotonic() + max(0, seconds)
    while True:
        check_cancelled()
        remaining = deadline - monotonic()
        if remaining <= 0:
            return
        sleep(min(_CANCELLATION_POLL_INTERVAL, remaining))


def _operation_reconciled(
    reconcile: Optional[Callable[[], bool]],
    label: str,
    log: Optional[Logger],
) -> bool:
    if not reconcile:
        return False
    try:
        reconciled = reconcile()
    except Exception as error:
        if not _is_transient_operation_error(error):
            if _is_access_error(error):
                status_code = cast(HttpResponseError, error).status_code
                raise SkippedException(
                    f"Inconclusive: {label} was denied with " f"status={status_code}."
                ) from error
            raise
        return False
    if reconciled and log:
        _log_event(log, "operation_reconciled", label=label)
        log.info(
            f"Reconciled WinRE operation after a transient response: "
            f"label='{label}'."
        )
    return reconciled


def _retry_exhaustion_message(
    label: str,
    attempt: int,
    deadline: Optional[float],
) -> str:
    if attempt == _TRANSIENT_OPERATION_ATTEMPTS:
        return (
            f"Inconclusive: {label} did not complete after "
            f"{attempt} transient attempts."
        )
    if deadline is not None and monotonic() + _TRANSIENT_RETRY_DELAY >= deadline:
        return f"Inconclusive: {label} could not retry within its operation timeout."
    return ""


def _remaining_timeout(deadline: float, maximum: int) -> int:
    return min(maximum, max(1, ceil(deadline - monotonic())))


def _retry_transient_operation(
    operation: Callable[[], _T],
    label: str,
    log: Optional[Logger],
    reconcile: Optional[Callable[[], bool]] = None,
    deadline: Optional[float] = None,
) -> _T:
    for attempt in range(1, _TRANSIENT_OPERATION_ATTEMPTS + 1):
        check_cancelled()
        try:
            return operation()
        except Exception as error:
            if not _is_transient_operation_error(error):
                if _is_access_error(error):
                    status_code = cast(HttpResponseError, error).status_code
                    raise SkippedException(
                        f"Inconclusive: {label} was denied with "
                        f"status={status_code}."
                    ) from error
                raise

            if _operation_reconciled(reconcile, label, log):
                return cast(_T, None)

            exhaustion_message = _retry_exhaustion_message(
                label,
                attempt,
                deadline,
            )
            if exhaustion_message:
                if log:
                    _log_event(
                        log,
                        "operation_retry_exhausted",
                        attempt=attempt,
                        error_type=type(error).__name__,
                        label=label,
                        max_attempts=_TRANSIENT_OPERATION_ATTEMPTS,
                    )
                    log.warning(
                        f"WinRE operation cannot continue transient retries: "
                        f"label='{label}', attempts={attempt}, "
                        f"errorType={type(error).__name__}."
                    )
                raise SkippedException(exhaustion_message) from error

            if log:
                _log_event(
                    log,
                    "operation_retry_scheduled",
                    attempt=attempt,
                    delay_seconds=_TRANSIENT_RETRY_DELAY,
                    error_type=type(error).__name__,
                    label=label,
                    max_attempts=_TRANSIENT_OPERATION_ATTEMPTS,
                )
                log.warning(
                    f"WinRE operation encountered a transient failure: "
                    f"label='{label}', attempt={attempt}/"
                    f"{_TRANSIENT_OPERATION_ATTEMPTS}, "
                    f"errorType={type(error).__name__}; retrying in "
                    f"{_TRANSIENT_RETRY_DELAY}s."
                )
            _sleep_with_cancellation(_TRANSIENT_RETRY_DELAY)

    raise AssertionError(f"Retry loop exited unexpectedly for {label}.")


def _read_blob(blob: Any) -> bytes:
    return cast(bytes, blob.download_blob().readall())


def _upload_artifact(blob: Any, artifact: Path) -> None:
    with artifact.open("rb") as source:
        blob.upload_blob(source, overwrite=True)


def _publish_artifact_directory(
    source: Path,
    destination: Path,
    log: Optional[Logger],
) -> None:
    for attempt in range(1, _TRANSIENT_OPERATION_ATTEMPTS + 1):
        check_cancelled()
        try:
            source.rename(destination)
            if log:
                _log_event(
                    log,
                    "artifact_directory_published",
                    attempt=attempt,
                )
            return
        except PermissionError as error:
            if log:
                _log_event(
                    log,
                    "artifact_directory_publish_retry",
                    attempt=attempt,
                    delay_seconds=_LOCAL_FILE_RETRY_DELAY,
                    error_type=type(error).__name__,
                )
            if attempt == _TRANSIENT_OPERATION_ATTEMPTS:
                raise
            _sleep_with_cancellation(_LOCAL_FILE_RETRY_DELAY)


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
        wait_operation(
            client.deployments.begin_create_or_update(
                group,
                deployment_name,
                deployment,
            ),
            time_out=remaining,
            failure_identity=f"WinRE deployment '{deployment_name}'",
        )

    def deployment_succeeded() -> bool:
        try:
            existing = client.deployments.get(group, deployment_name)
        except ResourceNotFoundError:
            return False
        state = str(
            getattr(existing.properties, "provisioning_state", "") or ""
        ).casefold()
        return state == "succeeded"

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
            log.warning(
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
        log.warning(
            "WinRE Azure operation could not be observed because of a transport "
            f"failure: type={type(error).__name__}."
        )
        raise SkippedException(
            "Inconclusive: Azure operation could not be observed because of a "
            "transport failure."
        ) from error
    raise error


def _load_artifacts(path: str, log: Logger) -> Dict[str, Path]:
    root = Path(path).expanduser().resolve()
    if not path or not root.is_dir():
        raise SkippedException("Prepared WinRE artifact directory is missing.")

    artifacts: Dict[str, Path] = {}
    for name in _REQUIRED_ARTIFACTS:
        artifact = (root / name).resolve()
        if root not in artifact.parents or not artifact.is_file():
            raise SkippedException(f"Missing required WinRE artifact: {name}.")
        log.info(f"Using downloaded WinRE artifact {name}.")
        _log_event(
            log,
            "artifact_loaded",
            name=name,
            size_bytes=artifact.stat().st_size,
        )
        artifacts[name] = artifact
    return artifacts


def _prepare_artifact_files(
    service: BlobServiceClient,
    destination: Path,
    log: Optional[Logger] = None,
) -> None:
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Choose a new artifact directory: {destination}")

    with TemporaryDirectory(dir=destination.parent) as tmp:
        downloaded = Path(tmp) / "downloaded"
        downloaded.mkdir(mode=0o700)
        for path in _ARTIFACT_BLOBS:
            if log:
                _log_event(
                    log,
                    "artifact_download_start",
                    blob_path=path,
                )
            container, name = path.split("/")
            blob = service.get_blob_client(container=container, blob=name)
            try:
                data = _retry_transient_operation(
                    partial(_read_blob, blob),
                    f"download WinRE artifact {path}",
                    log,
                )
            except HttpResponseError as error:
                raise RuntimeError(
                    f"Cannot read {_ARTIFACT_ACCOUNT_URL}/{path}: "
                    f"{error.status_code or type(error).__name__}"
                ) from error
            (downloaded / name).write_bytes(data)
            if log:
                _log_event(
                    log,
                    "artifact_download_complete",
                    blob_path=path,
                    size_bytes=len(data),
                )
        _publish_artifact_directory(downloaded, destination, log)


@contextmanager
def _prepared_artifacts(
    credential: Any,
    log: Optional[Logger] = None,
) -> Iterator[Path]:
    with TemporaryDirectory(prefix="lisa-winre-") as tmp:
        destination = Path(tmp) / "artifacts"
        with BlobServiceClient(
            _ARTIFACT_ACCOUNT_URL,
            credential=credential,
            permit_redirects=False,
        ) as service:
            _prepare_artifact_files(service, destination, log)
        yield destination


@contextmanager
def _download_artifacts(credential: Any, log: Logger) -> Iterator[Dict[str, Path]]:
    stack = ExitStack()
    _log_event(
        log,
        "artifact_phase_start",
        account_url=_ARTIFACT_ACCOUNT_URL,
        artifact_count=len(_ARTIFACT_BLOBS),
    )
    try:
        root = stack.enter_context(_prepared_artifacts(credential, log))
        artifacts = _load_artifacts(str(root), log)
        _log_event(
            log,
            "artifact_phase_complete",
            artifact_count=len(artifacts),
        )
    except SkippedException as error:
        stack.close()
        _log_event(
            log,
            "artifact_phase_inconclusive",
            error_type=type(error.__cause__ or error).__name__,
        )
        raise
    except (AzureError, OSError, RuntimeError, ValueError) as error:
        stack.close()
        _log_event(
            log,
            "artifact_phase_failed",
            error_type=type(error).__name__,
        )
        log.warning(
            "WinRE artifact preparation failed before guest modification: "
            f"type={type(error).__name__}."
        )
        raise SkippedException(
            "Inconclusive: the LISA runner could not download the WinRE artifacts."
        ) from error

    try:
        yield artifacts
    finally:
        stack.close()
        _log_event(log, "artifact_local_cleanup_complete")


@contextmanager
def _stage_artifacts(
    platform: AzurePlatform,
    group: str,
    location: str,
    artifacts: Dict[str, Path],
    log: Logger,
) -> Iterator[Dict[str, str]]:
    account_name = f"lisawinre{uuid4().hex[:15]}"
    container_name = "winre-artifacts"
    _log_event(
        log,
        "artifact_staging_start",
        account=account_name,
        artifact_count=len(artifacts),
        container=container_name,
        location=location,
        resource_group=group,
    )
    log.info(
        f"Creating temporary WinRE artifact storage: resourceGroup={group}, "
        f"location={location}, account={account_name}, container={container_name}."
    )

    service: Optional[BlobServiceClient] = None
    try:

        def create_storage_account() -> None:
            check_or_create_storage_account(
                credential=platform.credential,
                subscription_id=platform.subscription_id,
                cloud=platform.cloud,
                account_name=account_name,
                resource_group_name=group,
                location=location,
                log=log,
                allow_shared_key_access=True,
            )

        _retry_transient_operation(
            create_storage_account,
            "create temporary WinRE storage account",
            log,
        )

        def read_storage_credential() -> Dict[str, Any]:
            return cast(
                Dict[str, Any],
                get_storage_credential(
                    platform.credential,
                    platform.subscription_id,
                    platform.cloud,
                    account_name,
                    group,
                ),
            )

        storage_credential = _retry_transient_operation(
            read_storage_credential,
            "read temporary WinRE storage credentials",
            log,
        )
        account_key = storage_credential["account_key"]
        add_secret(account_key)
        endpoint_suffix = platform.cloud.suffixes.storage_endpoint
        service = BlobServiceClient(
            account_url=f"https://{account_name}.blob.{endpoint_suffix}",
            credential=account_key,
        )
        container = service.get_container_client(container_name)

        def create_container() -> None:
            try:
                container.create_container()
            except ResourceExistsError:
                return

        _retry_transient_operation(
            create_container,
            "create temporary WinRE artifact container",
            log,
        )

        start = datetime.now(timezone.utc) - timedelta(minutes=5)
        expiry = start + timedelta(hours=8)
        urls: Dict[str, str] = {}
        for name, artifact in artifacts.items():
            log.info(
                f"Uploading WinRE artifact: name={name}, "
                f"size={artifact.stat().st_size} bytes, account={account_name}."
            )
            blob = container.get_blob_client(name)
            _retry_transient_operation(
                partial(_upload_artifact, blob, artifact),
                f"upload WinRE artifact {name}",
                log,
            )
            sas = generate_blob_sas(
                account_name=account_name,
                container_name=container_name,
                blob_name=name,
                account_key=account_key,
                permission=BlobSasPermissions(read=True),
                start=start,
                expiry=expiry,
            )
            url = f"{blob.url}?{sas}"
            add_secret(url, PATTERN_URL)
            urls[name] = url
            log.info(f"Uploaded WinRE artifact and created read SAS: name={name}.")
            _log_event(
                log,
                "artifact_staging_item_complete",
                account=account_name,
                name=name,
                size_bytes=artifact.stat().st_size,
            )

        log.info(
            f"Staged {len(urls)} WinRE artifacts in job-owned storage account "
            f"{account_name}."
        )
        _log_event(
            log,
            "artifact_staging_complete",
            account=account_name,
            artifact_count=len(urls),
        )
        yield urls
    finally:
        _log_event(log, "artifact_staging_cleanup_start", account=account_name)
        if service:
            service.close()
        delete_storage_account(
            credential=platform.credential,
            subscription_id=platform.subscription_id,
            cloud=platform.cloud,
            account_name=account_name,
            resource_group_name=group,
            log=log,
        )
        log.info(
            f"Completed cleanup attempt for temporary WinRE artifact storage "
            f"account {account_name}."
        )
        _log_event(log, "artifact_staging_cleanup_complete", account=account_name)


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

    resource = _retry_transient_operation(
        read_resource,
        "read VM recovery profile",
        log,
    )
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
        raise SkippedException(
            "Inconclusive: the LISA VM does not have "
            "recoveryProfile.enableWindowsRecovery=true."
        )
    if secure_boot is True:
        raise SkippedException(
            "Inconclusive: BugChecker requires Windows test-signing, which cannot "
            "be enabled while Secure Boot is active."
        )
    log.info("Validated Windows OS type and recovery-enabled VM profile.")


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
                raise LisaException(
                    f"Failed to read {label}; status={error.status_code}."
                ) from error
            consecutive_successful_observations = 0
            consecutive_transient_failures += 1
            elapsed = int(monotonic() - started)
            log.warning(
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
    log.warning(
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
    if (
        fail_on_timeout
        and consecutive_successful_observations >= _RELIABLE_STATE_OBSERVATIONS
    ):
        _log_event(
            log,
            "state_wait_failed",
            label=label,
            reason="expected_state_not_reached",
        )
        raise LisaException(
            f"{label} did not reach the expected state within {timeout}s after "
            f"{consecutive_successful_observations} consecutive successful "
            "observations."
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
    _wait_for(
        compute,
        group,
        vm_name,
        "Windows Recovery Extension readiness",
        _extension_ready,
        timeout,
        log,
        fail_on_timeout=True,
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


def _test_signing_script(operation_id: str, enable_test_signing: bool) -> str:
    enable = ""
    if enable_test_signing:
        enable = r"""
$output = & bcdedit.exe /set testsigning on 2>&1
$exitCode = $LASTEXITCODE
$output | Write-Output
if ($exitCode -ne 0) {
    throw (
        "Enabling testsigning failed (exit $exitCode). " +
        "Check Secure Boot policy. $output"
    )
}
"""
    return (
        "$ErrorActionPreference = 'Stop'\n"
        "$os = Get-CimInstance -ClassName Win32_OperatingSystem\n"
        f"$operationId = '{operation_id}'\n"
        f"{enable}\n"
        "$bcd = & bcdedit.exe /enum '{current}' 2>&1\n"
        "$exitCode = $LASTEXITCODE\n"
        "$bcd | Write-Output\n"
        "if ($exitCode -ne 0) {\n"
        '    throw "Reading the current boot entry failed (exit $exitCode). $bcd"\n'
        "}\n"
        'if (($bcd -join "`n") -notmatch '
        "'(?im)^\\s*testsigning\\s+Yes\\s*$') {\n"
        '    throw "Testsigning is not enabled in the current boot entry. $bcd"\n'
        "}\n"
        "$receipt = @{\n"
        "    operationId = $operationId\n"
        "    bootTime = $os.LastBootUpTime.ToUniversalTime().ToString("
        "\"yyyy-MM-dd'T'HH:mm:ss.ffffffzzz\")\n"
        "    testSigningEnabled = $true\n"
        "}\n"
        f"Write-Output ('{_PREPARATION_RECEIPT_PREFIX}' + "
        "($receipt | ConvertTo-Json -Compress))"
    )


def _parse_preparation_receipt(output: str, operation_id: str) -> datetime:
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith(_PREPARATION_RECEIPT_PREFIX):
            continue
        try:
            receipt = json.loads(line[len(_PREPARATION_RECEIPT_PREFIX) :])
        except json.JSONDecodeError as error:
            raise SkippedException(
                "Inconclusive: BugChecker preparation returned invalid JSON."
            ) from error
        if (
            receipt.get("operationId") != operation_id
            or receipt.get("testSigningEnabled") is not True
        ):
            raise SkippedException(
                "Inconclusive: BugChecker preparation did not verify test-signing."
            )
        try:
            boot_time = datetime.fromisoformat(str(receipt["bootTime"]))
        except (KeyError, ValueError) as error:
            raise SkippedException(
                "Inconclusive: BugChecker preparation returned an invalid boot time."
            ) from error
        if boot_time.tzinfo is None:
            raise SkippedException(
                "Inconclusive: BugChecker preparation boot time has no timezone."
            )
        return boot_time.astimezone(timezone.utc)
    raise SkippedException(
        "Inconclusive: BugChecker preparation did not return a verification receipt."
    )


def _winre_configuration_script(operation_id: str) -> str:
    return (
        "$ErrorActionPreference = 'Stop'\n"
        f"$operationId = '{operation_id}'\n"
        "$output = & reagentc.exe /info 2>&1\n"
        "$exitCode = $LASTEXITCODE\n"
        "$output | ForEach-Object { Write-Output $_ }\n"
        "if ($exitCode -ne 0) {\n"
        '    throw "reagentc /info failed (exit $exitCode). $output"\n'
        "}\n"
        '$text = $output -join "`n"\n'
        "$statusMatch = [regex]::Match($text, "
        "'(?im)^\\s*Windows RE status:\\s*(.+?)\\s*$')\n"
        "$locationMatch = [regex]::Match($text, "
        "'(?im)^\\s*Windows RE location:\\s*(.+?)\\s*$')\n"
        "$status = if ($statusMatch.Success) { "
        "$statusMatch.Groups[1].Value.Trim() } else { '' }\n"
        "$location = if ($locationMatch.Success) { "
        "$locationMatch.Groups[1].Value.Trim() } else { '' }\n"
        "$receipt = @{\n"
        "    operationId = $operationId\n"
        "    status = $status\n"
        "    location = $location\n"
        "}\n"
        f"Write-Output ('{_WINRE_CONFIGURATION_RECEIPT_PREFIX}' + "
        "($receipt | ConvertTo-Json -Compress))"
    )


def _parse_winre_configuration_receipt(
    output: str,
    operation_id: str,
) -> Tuple[str, str]:
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith(_WINRE_CONFIGURATION_RECEIPT_PREFIX):
            continue
        try:
            receipt = json.loads(line[len(_WINRE_CONFIGURATION_RECEIPT_PREFIX) :])
        except json.JSONDecodeError as error:
            raise SkippedException(
                "Inconclusive: reagentc returned invalid configuration JSON."
            ) from error
        if receipt.get("operationId") != operation_id:
            raise SkippedException(
                "Inconclusive: reagentc returned a mismatched operation receipt."
            )
        return (
            str(receipt.get("status") or "").strip(),
            str(receipt.get("location") or "").strip(),
        )
    raise SkippedException(
        "Inconclusive: reagentc did not return a configuration receipt."
    )


def _is_winre_location(location: str) -> bool:
    return bool(
        re.fullmatch(
            r"\\\\\?\\GLOBALROOT\\device\\harddisk\d+\\partition\d+\\.+",
            location,
            re.IGNORECASE,
        )
    )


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
    last_error_type = ""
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
        except LisaTimeoutException:
            raise
        except SkippedException:
            raise
        except LisaException as error:
            last_status = ""
            last_location = ""
            last_error_type = type(error).__name__
        else:
            try:
                last_status, last_location = _parse_winre_configuration_receipt(
                    output,
                    operation_id,
                )
                last_error_type = ""
            except SkippedException as error:
                last_status = ""
                last_location = ""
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
        )
        if status_enabled and location_valid:
            _log_event(
                log,
                "winre_configuration_validation_complete",
                attempts=attempt,
                location=last_location,
                status=last_status,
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
    )
    raise LisaException(
        "WinRE configuration was not ready after "
        f"{_TRANSIENT_OPERATION_ATTEMPTS} attempts: "
        f"status='{last_status or 'missing'}', "
        f"location='{last_location or 'missing'}'."
    )


def _run_test_signing_command(
    compute: Any,
    group: str,
    vm_name: str,
    enable_test_signing: bool,
    log: Logger,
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
        log.warning(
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
        current_boot = _run_test_signing_command(
            compute,
            group,
            vm_name,
            False,
            log,
        )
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


def _install_bugchecker(
    arm: ResourceManagementClient,
    group: str,
    vm_name: str,
    location: str,
    urls: Dict[str, str],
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


def _remediation_script(url: str, file_name: str) -> str:
    encoded_url = base64.b64encode(url.encode("utf-8")).decode("ascii")
    destination = f"{_CUSTOM_REMEDIATION_PATH}\\{file_name}"
    return (
        f"$uri = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String("
        f"'{encoded_url}')); "
        f"$directory = '{_CUSTOM_REMEDIATION_PATH}'; "
        "if (-not (Test-Path $directory)) { "
        "New-Item -ItemType Directory -Path $directory | Out-Null }; "
        f"Invoke-WebRequest -UseBasicParsing -Uri $uri -OutFile '{destination}' "
        "-ErrorAction Stop; "
        f"Write-Output 'Downloaded {file_name}'"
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
        if run_command_ready and completed and mentions_expected:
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
class WindowsRecovery(TestSuite):
    @TestCaseMetadata(
        description="Install BugChecker, enter WinRE, execute a non-correcting "
        "and corrective remediation, and verify return to Windows on the "
        "same VM.",
        priority=5,
        maturity="preview",
        timeout=21600,
    )
    def Runtime_WinRE_Support_Validation_Test(  # noqa: N802
        self,
        node: Node,
        environment: Environment,
        log: Logger,
    ) -> None:
        log.info("Starting Runtime_WinRE_Support_Validation_Test.")
        platform = cast(AzurePlatform, environment.platform)
        context = get_node_context(node)
        group = context.resource_group_name
        vm_name = context.vm_name
        if not group or not vm_name:
            raise SkippedException("Inconclusive: LISA VM identity is unavailable.")

        _log_event(
            log,
            "case_start",
            resource_group=group,
            subscription=platform.subscription_id,
            test_case="Runtime_WinRE_Support_Validation_Test",
            vm=vm_name,
        )
        log.info(
            f"WinRE target selected: subscription={platform.subscription_id}, "
            f"resourceGroup={group}, vm={vm_name}."
        )
        compute = get_compute_client(platform).virtual_machines

        def read_machine() -> VirtualMachine:
            return cast(VirtualMachine, compute.get(group, vm_name))

        machine = _retry_transient_operation(
            read_machine,
            "read target VM",
            log,
        )
        if not machine.location:
            raise SkippedException("Inconclusive: LISA VM location is unavailable.")
        image_reference = (
            machine.storage_profile and machine.storage_profile.image_reference
        )
        image_id = image_reference.id if image_reference else "marketplace-or-unknown"
        hardware = machine.hardware_profile
        log.info(
            f"Resolved LISA VM: id={machine.id}, location={machine.location}, "
            f"vmSize={hardware.vm_size if hardware else 'unknown'}, "
            f"imageId={image_id}."
        )
        _log_event(
            log,
            "target_resolved",
            image_id=image_id,
            location=machine.location,
            resource_group=group,
            vm=vm_name,
            vm_size=hardware.vm_size if hardware else "unknown",
        )
        _verify_recovery_profile(platform, group, vm_name, log)
        _log_event(log, "profile_validation_complete", resource_group=group, vm=vm_name)
        log.info(
            "Waiting for the Windows Recovery Extension before installing BugChecker."
        )
        _wait_for_extension_ready(compute, group, vm_name, log)
        log.info("Windows Recovery Extension and VM Agent are ready.")
        _log_event(log, "recovery_extension_ready", resource_group=group, vm=vm_name)
        winre_location = _validate_winre_configuration(
            compute,
            group,
            vm_name,
            log,
        )
        _log_event(
            log,
            "winre_configuration_ready",
            location=winre_location,
            resource_group=group,
            vm=vm_name,
        )
        with _download_artifacts(platform.credential, log) as artifacts:
            _log_event(log, "artifacts_ready", artifact_count=len(artifacts))
            node.mark_dirty()
            _log_event(
                log, "environment_marked_dirty", resource_group=group, vm=vm_name
            )
            arm = get_resource_management_client(
                platform.credential,
                platform.subscription_id,
                platform.cloud,
            )
            try:
                _prepare_bugchecker(compute, group, vm_name, log)
                _log_event(log, "test_signing_ready", resource_group=group, vm=vm_name)
                with _stage_artifacts(
                    platform,
                    group,
                    machine.location,
                    artifacts,
                    log,
                ) as urls:
                    _log_event(
                        log,
                        "staged_artifact_urls_ready",
                        artifact_count=len(urls),
                    )
                    log.info(
                        "WinRE artifacts are staged; beginning BugChecker "
                        "installation."
                    )
                    _install_bugchecker(
                        arm,
                        group,
                        vm_name,
                        machine.location,
                        urls,
                        log,
                    )
                    _log_event(
                        log, "bugchecker_installed", resource_group=group, vm=vm_name
                    )
                    log.info(
                        f"BugChecker installed on {group}/{vm_name}; requesting the "
                        "Cirrus VM-flow restart without waiting for its poller."
                    )
                    restart = _submit_restart(compute, group, vm_name, log)
                    _wait_for(
                        compute,
                        group,
                        vm_name,
                        "WinRE entry",
                        _in_recovery,
                        1800,
                        log,
                        fail_on_timeout=restart is not None,
                    )
                    _log_event(log, "winre_entered", resource_group=group, vm=vm_name)
                    log.info("VM entered WinRE; submitting non-correcting remediation.")

                    _submit_recovery_run_command(
                        arm,
                        group,
                        vm_name,
                        machine.location,
                        "winReNonCorrectingRemediation",
                        _remediation_script(
                            urls[_NON_CORRECTING_REMEDIATION],
                            _NON_CORRECTING_REMEDIATION,
                        ),
                        _NON_CORRECTING_REMEDIATION,
                        log,
                    )
                    _wait_for_non_correcting_remediation(
                        compute,
                        group,
                        vm_name,
                        _NON_CORRECTING_REMEDIATION,
                        log,
                    )
                    _log_event(
                        log,
                        "non_correcting_remediation_complete",
                        remediation=_NON_CORRECTING_REMEDIATION,
                    )
                    log.info(
                        "Non-correcting remediation executed and VM remained in "
                        "WinRE; submitting corrective remediation."
                    )

                    _submit_recovery_run_command(
                        arm,
                        group,
                        vm_name,
                        machine.location,
                        "winReCorrectedRemediation",
                        _remediation_script(
                            urls[_CORRECTED_REMEDIATION], _CORRECTED_REMEDIATION
                        ),
                        _CORRECTED_REMEDIATION,
                        log,
                    )
                    _wait_for_recovery(
                        compute,
                        group,
                        vm_name,
                        _CORRECTED_REMEDIATION,
                        log,
                    )
                    _log_event(
                        log,
                        "case_complete",
                        corrective_remediation=_CORRECTED_REMEDIATION,
                        result="passed",
                        test_case="Runtime_WinRE_Support_Validation_Test",
                    )
                    log.info(
                        "Runtime_WinRE_Support_Validation_Test completed: the VM "
                        "returned to Windows with the corrective remediation "
                        "confirmed."
                    )
            except (
                HttpResponseError,
                ServiceRequestError,
                ServiceResponseError,
                LisaTimeoutException,
            ) as error:
                _raise_azure_operation_failure(error, log)
