# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, Iterator, Optional, cast
from uuid import uuid4

from azure.core.exceptions import AzureError, HttpResponseError, ResourceExistsError
from azure.storage.blob import BlobSasPermissions, BlobServiceClient, generate_blob_sas

from lisa import Logger
from lisa.microsoft.testsuites.azure.winre_context import log_event
from lisa.microsoft.testsuites.azure.winre_retry import (
    TRANSIENT_OPERATION_ATTEMPTS,
    retry_transient_operation,
    sleep_with_cancellation,
)
from lisa.secret import PATTERN_URL, add_secret
from lisa.sut_orchestrator.azure.common import (
    check_or_create_storage_account,
    delete_storage_account,
    get_storage_credential,
)
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.util import SkippedException
from lisa.util.parallel import check_cancelled

LOCAL_FILE_RETRY_DELAY = 5
BUGCHECKER_FILES = (
    "BugChecker.ps1",
    "BugChecker.cat",
    "BugChecker.inf",
    "BugChecker.sys",
)
NON_CORRECTING_REMEDIATION = "HelloWorldRemediation.exe"
CORRECTED_REMEDIATION = "CorrectedRemediation.exe"
REQUIRED_ARTIFACTS = BUGCHECKER_FILES + (
    NON_CORRECTING_REMEDIATION,
    CORRECTED_REMEDIATION,
)
ARTIFACT_ACCOUNT_URL = "https://winre.blob.core.windows.net"
ARTIFACT_BLOBS = (
    "bugchecker/BugChecker.cat",
    "bugchecker/BugChecker.ps1",
    "bugchecker/BugChecker.inf",
    "bugchecker/BugChecker.sys",
    "remediations/HelloWorldRemediation.exe",
    "remediations/CorrectedRemediation.exe",
)


def read_blob(blob: Any) -> bytes:
    return cast(bytes, blob.download_blob().readall())


def upload_artifact(blob: Any, artifact: Path) -> None:
    with artifact.open("rb") as source:
        blob.upload_blob(source, overwrite=True)


def publish_artifact_directory(
    source: Path,
    destination: Path,
    log: Optional[Logger],
) -> None:
    for attempt in range(1, TRANSIENT_OPERATION_ATTEMPTS + 1):
        check_cancelled()
        try:
            source.rename(destination)
            if log:
                log_event(
                    log,
                    "artifact_directory_published",
                    attempt=attempt,
                )
            return
        except PermissionError as error:
            if log:
                log_event(
                    log,
                    "artifact_directory_publish_retry",
                    attempt=attempt,
                    delay_seconds=LOCAL_FILE_RETRY_DELAY,
                    error_type=type(error).__name__,
                )
            if attempt == TRANSIENT_OPERATION_ATTEMPTS:
                raise
            sleep_with_cancellation(LOCAL_FILE_RETRY_DELAY)


def load_artifacts(path: str, log: Logger) -> Dict[str, Path]:
    root = Path(path).expanduser().resolve()
    if not path or not root.is_dir():
        raise SkippedException("Prepared WinRE artifact directory is missing.")

    artifacts: Dict[str, Path] = {}
    for name in REQUIRED_ARTIFACTS:
        artifact = (root / name).resolve()
        if root not in artifact.parents or not artifact.is_file():
            raise SkippedException(f"Missing required WinRE artifact: {name}.")
        log.info(f"Using downloaded WinRE artifact {name}.")
        log_event(
            log,
            "artifact_loaded",
            name=name,
            size_bytes=artifact.stat().st_size,
        )
        artifacts[name] = artifact
    return artifacts


def prepare_artifact_files(
    service: BlobServiceClient,
    destination: Path,
    log: Optional[Logger] = None,
) -> None:
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Choose a new artifact directory: {destination}")

    with TemporaryDirectory(dir=destination.parent) as tmp:
        downloaded = Path(tmp) / "downloaded"
        downloaded.mkdir(mode=0o700)
        for path in ARTIFACT_BLOBS:
            if log:
                log_event(
                    log,
                    "artifact_download_start",
                    blob_path=path,
                )
            container, name = path.split("/")
            blob = service.get_blob_client(container=container, blob=name)
            try:
                data = retry_transient_operation(
                    partial(read_blob, blob),
                    f"download WinRE artifact {path}",
                    log,
                )
            except HttpResponseError as error:
                raise RuntimeError(
                    f"Cannot read {ARTIFACT_ACCOUNT_URL}/{path}: "
                    f"{error.status_code or type(error).__name__}"
                ) from error
            (downloaded / name).write_bytes(data)
            if log:
                log_event(
                    log,
                    "artifact_download_complete",
                    blob_path=path,
                    size_bytes=len(data),
                )
        publish_artifact_directory(downloaded, destination, log)


@contextmanager
def prepared_artifacts(
    credential: Any,
    log: Optional[Logger] = None,
) -> Iterator[Path]:
    with TemporaryDirectory(prefix="lisa-winre-") as tmp:
        destination = Path(tmp) / "artifacts"
        with BlobServiceClient(
            ARTIFACT_ACCOUNT_URL,
            credential=credential,
            permit_redirects=False,
        ) as service:
            prepare_artifact_files(service, destination, log)
        yield destination


@contextmanager
def download_artifacts(credential: Any, log: Logger) -> Iterator[Dict[str, Path]]:
    stack = ExitStack()
    log_event(
        log,
        "artifact_phase_start",
        account_url=ARTIFACT_ACCOUNT_URL,
        artifact_count=len(ARTIFACT_BLOBS),
    )
    try:
        root = stack.enter_context(prepared_artifacts(credential, log))
        artifacts = load_artifacts(str(root), log)
        log_event(
            log,
            "artifact_phase_complete",
            artifact_count=len(artifacts),
        )
    except SkippedException as error:
        stack.close()
        log_event(
            log,
            "artifact_phase_inconclusive",
            error_type=type(error.__cause__ or error).__name__,
        )
        raise
    except (AzureError, OSError, RuntimeError, ValueError) as error:
        stack.close()
        log_event(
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
        log_event(log, "artifact_local_cleanup_complete")


@contextmanager
def stage_artifacts(
    platform: AzurePlatform,
    group: str,
    location: str,
    artifacts: Dict[str, Path],
    log: Logger,
) -> Iterator[Dict[str, str]]:
    account_name = f"lisawinre{uuid4().hex[:15]}"
    container_name = "winre-artifacts"
    log_event(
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

        retry_transient_operation(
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

        storage_credential = retry_transient_operation(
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

        retry_transient_operation(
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
            retry_transient_operation(
                partial(upload_artifact, blob, artifact),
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
            log_event(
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
        log_event(
            log,
            "artifact_staging_complete",
            account=account_name,
            artifact_count=len(urls),
        )
        yield urls
    finally:
        log_event(log, "artifact_staging_cleanup_start", account=account_name)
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
        log_event(log, "artifact_staging_cleanup_complete", account=account_name)
