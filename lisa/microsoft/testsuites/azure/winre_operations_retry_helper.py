# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from math import ceil
from time import monotonic, sleep
from typing import Callable, Optional, TypeVar, cast

from azure.core.exceptions import (
    HttpResponseError,
    ServiceRequestError,
    ServiceResponseError,
)

from lisa import Logger
from lisa.microsoft.testsuites.azure.winre_operations_logging_helper import log_event
from lisa.util import SkippedException
from lisa.util.parallel import check_cancelled

TRANSIENT_OPERATION_ATTEMPTS = 6
TRANSIENT_RETRY_DELAY = 60
_CANCELLATION_POLL_INTERVAL = 1
_TRANSIENT_HTTP_STATUS_CODES = frozenset((408, 409, 429, 500, 502, 503, 504))

_T = TypeVar("_T")


def is_transient_operation_error(error: Exception) -> bool:
    if isinstance(error, (ServiceRequestError, ServiceResponseError)):
        return True
    return isinstance(error, HttpResponseError) and (
        error.status_code in _TRANSIENT_HTTP_STATUS_CODES
    )


def is_access_error(error: Exception) -> bool:
    return isinstance(error, HttpResponseError) and error.status_code in (401, 403)


def sleep_with_cancellation(seconds: float) -> None:
    deadline = monotonic() + max(0, seconds)
    while True:
        check_cancelled()
        remaining = deadline - monotonic()
        if remaining <= 0:
            return
        sleep(min(_CANCELLATION_POLL_INTERVAL, remaining))


def operation_reconciled(
    reconcile: Optional[Callable[[], bool]],
    label: str,
    log: Optional[Logger],
) -> bool:
    if not reconcile:
        return False
    try:
        reconciled = reconcile()
    except Exception as error:
        if not is_transient_operation_error(error):
            if is_access_error(error):
                status_code = cast(HttpResponseError, error).status_code
                raise SkippedException(
                    f"Inconclusive: {label} was denied with " f"status={status_code}."
                ) from error
            raise
        return False
    if reconciled and log:
        log_event(log, "operation_reconciled", label=label)
        log.info(
            f"Reconciled WinRE operation after a transient response: "
            f"label='{label}'."
        )
    return reconciled


def retry_exhaustion_message(
    label: str,
    attempt: int,
    deadline: Optional[float],
) -> str:
    if attempt == TRANSIENT_OPERATION_ATTEMPTS:
        return (
            f"Inconclusive: {label} did not complete after "
            f"{attempt} transient attempts."
        )
    if deadline is not None and monotonic() + TRANSIENT_RETRY_DELAY >= deadline:
        return f"Inconclusive: {label} could not retry within its operation timeout."
    return ""


def remaining_timeout(deadline: float, maximum: int) -> int:
    return min(maximum, max(1, ceil(deadline - monotonic())))


def retry_transient_operation(
    operation: Callable[[], _T],
    label: str,
    log: Optional[Logger],
    reconcile: Optional[Callable[[], bool]] = None,
    deadline: Optional[float] = None,
) -> _T:
    for attempt in range(1, TRANSIENT_OPERATION_ATTEMPTS + 1):
        check_cancelled()
        try:
            return operation()
        except Exception as error:
            if not is_transient_operation_error(error):
                if is_access_error(error):
                    status_code = cast(HttpResponseError, error).status_code
                    raise SkippedException(
                        f"Inconclusive: {label} was denied with "
                        f"status={status_code}."
                    ) from error
                raise

            if operation_reconciled(reconcile, label, log):
                return cast(_T, None)

            exhaustion_message = retry_exhaustion_message(
                label,
                attempt,
                deadline,
            )
            if exhaustion_message:
                if log:
                    log_event(
                        log,
                        "operation_retry_exhausted",
                        attempt=attempt,
                        error_type=type(error).__name__,
                        label=label,
                        max_attempts=TRANSIENT_OPERATION_ATTEMPTS,
                    )
                    log.warning(
                        f"WinRE operation cannot continue transient retries: "
                        f"label='{label}', attempts={attempt}, "
                        f"errorType={type(error).__name__}."
                    )
                raise SkippedException(exhaustion_message) from error

            if log:
                log_event(
                    log,
                    "operation_retry_scheduled",
                    attempt=attempt,
                    delay_seconds=TRANSIENT_RETRY_DELAY,
                    error_type=type(error).__name__,
                    label=label,
                    max_attempts=TRANSIENT_OPERATION_ATTEMPTS,
                )
                log.warning(
                    f"WinRE operation encountered a transient failure: "
                    f"label='{label}', attempt={attempt}/"
                    f"{TRANSIENT_OPERATION_ATTEMPTS}, "
                    f"errorType={type(error).__name__}; retrying in "
                    f"{TRANSIENT_RETRY_DELAY}s."
                )
            sleep_with_cancellation(TRANSIENT_RETRY_DELAY)

    raise AssertionError(f"Retry loop exited unexpectedly for {label}.")
