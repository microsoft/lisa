# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import traceback
from contextlib import contextmanager
from typing import Iterator, Optional

from lisa.environment import Environment, EnvironmentStatus
from lisa.messages import TestStatus
from lisa.testsuite import TestResult


class _IsolatedTimeoutError(TimeoutError):
    pass


class AsrTestResult(TestResult):
    _defer_terminal_notifications = False

    def _send_result_message(self, stacktrace: Optional[str] = None) -> None:
        if not (self._defer_terminal_notifications and self.is_completed):
            super()._send_result_message(stacktrace)

    @contextmanager
    def case_scope(self) -> Iterator[None]:
        previous = self._defer_terminal_notifications
        self._defer_terminal_notifications = True
        try:
            yield
        finally:
            self._defer_terminal_notifications = previous
        if not previous and self.is_completed:
            self._send_result_message(self.stacktrace)

    def handle_timeout(self, timeout: int, environment: Optional[Environment]) -> None:
        if environment is not None:
            environment.status = EnvironmentStatus.Bad
        raise _IsolatedTimeoutError(f"time out in {timeout} seconds.")

    def handle_after_case_error(self, error: Exception) -> None:
        if isinstance(error, _IsolatedTimeoutError):
            timeout_traceback = traceback.format_exc()
            if self.stacktrace:
                timeout_traceback = f"{self.stacktrace}\n{timeout_traceback}"
            self.stacktrace = timeout_traceback
            self.set_status(TestStatus.FAILED, f"after_case failed. {error}")
