# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import time
from datetime import datetime, timedelta
from pathlib import Path
from time import sleep
from typing import Any, List, Optional, Type, cast

from func_timeout import FunctionTimedOut, func_set_timeout

from lisa.executable import Tool
from lisa.features import SerialConsole
from lisa.tools.powershell import PowerShell
from lisa.util import (
    BadEnvironmentStateException,
    LisaException,
    TcpConnectionException,
    constants,
)
from lisa.util.perf_timer import create_timer
from lisa.util.process import ExecutableResult
from lisa.util.shell import wait_tcp_port_ready

from .date import Date
from .uptime import Uptime
from .who import Who


# this method is easy to stuck on reboot, so use timeout to recycle it faster.
@func_set_timeout(30)  # type: ignore
def _who_last(who: Who) -> datetime:
    return who.last_boot()


class Reboot(Tool):
    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        # timeout to wait
        self._command = "/sbin/reboot"

    @property
    def command(self) -> str:
        return self._command

    @classmethod
    def _windows_tool(cls) -> Optional[Type[Tool]]:
        return WindowsReboot

    def _check_exists(self) -> bool:
        return True

    # who -b doesn't return correct content in Ubuntu 14.04 and 25.10,
    # but uptime works.
    # uptime has no -s parameter in some distros, so not use is as default.
    def _get_last_boot_time(self) -> datetime:
        try:
            last_boot_time = cast(datetime, _who_last(self.node.tools[Who]))
        except Exception:
            last_boot_time = self.node.tools[Uptime].since_time()
        return last_boot_time

    def _wait_ssh_session_stable(self, time_out: int) -> None:
        from lisa.node import RemoteNode

        timer = create_timer()
        consecutive_successes = 0
        last_error = ""
        remote_node = cast(RemoteNode, self.node)
        while timer.elapsed(False) < time_out:
            try:
                self.node.close()
                self.node.execute(
                    "echo lisa reboot ready",
                    shell=True,
                    timeout=10,
                    no_info_log=True,
                ).assert_exit_code()
                consecutive_successes += 1
                if consecutive_successes >= 2:
                    return
            except Exception as e:
                consecutive_successes = 0
                last_error = str(e)
                self._log.debug(f"waiting for stable ssh session after reboot: {e}")
            remaining = max(0, int(time_out - timer.elapsed(False)))
            if remaining > 0:
                wait_tcp_port_ready(
                    address=remote_node.connection_info[
                        constants.ENVIRONMENTS_NODES_REMOTE_ADDRESS
                    ],
                    port=remote_node.connection_info[
                        constants.ENVIRONMENTS_NODES_REMOTE_PORT
                    ],
                    log=self._log,
                    timeout=min(2, remaining),
                )
        raise LisaException(
            f"cannot get stable ssh session after reboot in {time_out} seconds. "
            f"Last error: {last_error}"
        )

    def _run_reboot_command(
        self, time_out: Optional[float] = None
    ) -> Optional[ExecutableResult]:
        timer = create_timer()
        discovery_timeout = 600 if time_out is None else min(600, int(time_out))
        if discovery_timeout <= 0:
            return None
        command_result = self.node.execute(
            "command -v reboot",
            shell=True,
            sudo=True,
            no_info_log=True,
            timeout=discovery_timeout,
        )
        if command_result.exit_code == 0:
            self._command = command_result.stdout.strip()
        command_timeout = (
            10 if time_out is None else min(10, int(time_out - timer.elapsed(False)))
        )
        if command_timeout <= 0:
            return None
        return self.run(force_run=True, sudo=True, timeout=command_timeout)

    def _request_reboot(
        self, time_out: float, last_failure: List[str]
    ) -> Optional[str]:
        timer = create_timer()
        systemctl_result = self.node.execute(
            "command -v systemctl", shell=True, sudo=True, no_info_log=True
        )
        retry = False
        failure = ""
        while True:
            # Execution timeouts are whole seconds; never round the budget up.
            command_timeout = (
                10 if not retry else min(10, int(time_out - timer.elapsed(False)))
            )
            if command_timeout <= 0:
                break
            failures: List[str] = []
            if systemctl_result.exit_code == 0:
                result = self.node.execute(
                    "systemctl reboot -i",
                    shell=True,
                    sudo=True,
                    timeout=command_timeout,
                )
                # SSH can close before a successful reboot returns an exit status.
                if (
                    result.exit_code is None
                    or result.exit_code <= 0
                    or result.is_timeout
                ):
                    return None
                failures.append(
                    f"systemctl reboot failed with exit code {result.exit_code}; "
                    f"stdout: {result.stdout}; stderr: {result.stderr}"
                )
                self._log.debug(f"{failures[-1]}; falling back to reboot.")

            reboot_result = self._run_reboot_command(
                time_out - timer.elapsed(False) if retry else None
            )
            if reboot_result is None:
                failure = "; ".join([failure, *failures])
                break
            result = reboot_result
            if result.exit_code is None or result.exit_code <= 0 or result.is_timeout:
                return None
            failures.append(
                f"{self.command} failed with exit code {result.exit_code}; "
                f"stdout: {result.stdout}; stderr: {result.stderr}"
            )
            failure = "; ".join(failures)
            # Keep the last refusal available if a subsequent request raises.
            last_failure[:] = [failure]
            output = f"{result.stdout}\n{result.stderr}".lower()
            if not any(
                message in output
                for message in (
                    "operation inhibited",
                    "please retry operation after closing inhibitors",
                )
            ):
                return f"Reboot request failed: {failure}"

            remaining = time_out - timer.elapsed(False)
            if remaining > 0:
                delay = min(5, remaining)
                self._log.info(
                    f"Reboot inhibited; retrying in {delay:.1f} seconds. {failure}"
                )
                sleep(delay)
                retry = True
                continue
            break
        return f"Timed out waiting for reboot inhibitors to clear: {failure}"

    def reboot_and_check_panic(self, log_path: Path) -> None:
        try:
            self.reboot()
        except Exception as e:
            if self.node.features.is_supported(SerialConsole):
                # if there is any panic, fail before partial pass
                serial_console = self.node.features[SerialConsole]
                serial_console.check_panic(
                    saved_path=log_path,
                    stage="reboot",
                )
            # if node cannot be connected after reboot, it should be failed.
            if isinstance(e, TcpConnectionException):
                raise BadEnvironmentStateException(f"after reboot, {e}")
            raise e

    def _wait_before_reboot(self, last_boot_time: datetime) -> None:
        # who -b returns time without seconds.
        # so if the node rebooted in one minute, the who -b is not changed.
        # The reboot will wait forever.
        # in this case, verify the time is wait enough to prevent this problem.
        date = self.node.tools[Date]
        # boot time has no tzinfo, so remove from date result to avoid below error.
        # TypeError: can't subtract offset-naive and offset-aware datetimes
        current_delta = date.current().replace(tzinfo=None) - last_boot_time
        self._log.debug(f"delta time since last boot: {current_delta}")
        while current_delta < timedelta(minutes=1):
            if current_delta < timedelta(0):
                # The boot time is in the future, likely because it was recorded
                # before the guest clock was synchronized. Waiting cannot help.
                self._log.debug(
                    "last boot time is later than current time, "
                    "skip waiting before rebooting"
                )
                break
            # wait until one minute
            wait_seconds = 60 - int(current_delta.total_seconds()) + 1
            self._log.debug(f"waiting {wait_seconds} seconds before rebooting")
            sleep(wait_seconds)
            # Reconnect because the SSH session may become inactive during the wait.
            self.node.close()
            current_delta = date.current().replace(tzinfo=None) - last_boot_time

    def _trigger_reboot(self, time_out: float) -> Optional[str]:
        reboot_failure: Optional[str] = None
        last_failure: List[str] = []
        try:
            # Reboot is not reliable, and sometime stuck,
            # like SUSE sles-15-sp1-sapcal gen1 2020.10.23.
            # In this case, use timeout to prevent hanging.
            reboot_failure = self._request_reboot(time_out, last_failure)
        except Exception as e:
            # it doesn't matter to exceptions here. The system may reboot fast
            self._log.debug(f"ignorable exception on rebooting: {e}")
            return "; ".join([*last_failure, str(e)])

        if reboot_failure is not None:
            raise LisaException(reboot_failure)
        return None

    def _wait_for_reboot(
        self, last_boot_time: datetime, time_out: int, timer: Any
    ) -> None:
        connected: bool = False
        current_boot_time = last_boot_time
        tried_times: int = 0
        while (timer.elapsed(False) < time_out) or tried_times < 1:
            tried_times += 1
            try:
                self.node.close()
                current_boot_time = self._get_last_boot_time()
                connected = True
            except FunctionTimedOut as e:
                # The FunctionTimedOut must be caught separated, or the process
                # will exit.
                self._log.debug(f"ignorable timeout exception: {e}")
            except Exception as e:
                # error is ignorable, as ssh may be closed suddenly.
                self._log.debug(f"ignorable ssh exception: {e}")
            self._log.debug(f"reconnected with uptime: {current_boot_time}")
            if last_boot_time < current_boot_time:
                remaining_stability_wait = max(0, time_out - int(timer.elapsed(False)))
                if remaining_stability_wait > 0:
                    self._wait_ssh_session_stable(remaining_stability_wait)
                break
        if last_boot_time == current_boot_time:
            if connected:
                raise LisaException(
                    "timeout to wait reboot, the node may not perform reboot."
                )
            else:
                raise LisaException(
                    "timeout to wait reboot, the node may stuck on reboot command."
                )

    def reboot(self, time_out: int = 300) -> None:
        timer = create_timer()
        last_boot_time = self._get_last_boot_time()

        self._wait_before_reboot(last_boot_time)
        self._log.debug(f"rebooting with boot time: {last_boot_time}")
        request_error = self._trigger_reboot(time_out - timer.elapsed(False))
        try:
            self._wait_for_reboot(last_boot_time, time_out, timer)
        except LisaException as e:
            if request_error:
                raise LisaException(
                    f"{e} Last reboot request error: {request_error}"
                ) from e
            raise


class WindowsReboot(Reboot):
    @property
    def command(self) -> str:
        return "powershell"

    def _check_exists(self) -> bool:
        return True

    def reboot(self, time_out: int = 600) -> None:
        last_boot_time = self.node.tools[Uptime].since_time()
        self.node.tools[PowerShell].run_cmdlet(
            "Restart-Computer -Force", force_run=True
        )

        # wait for nested vm ssh connection to be ready
        from lisa.node import RemoteNode

        remote_node = cast(RemoteNode, self.node)

        timeout_start = time.time()
        is_ready = False
        self._log.debug("Waiting for VM to reboot")
        while time.time() - timeout_start < time_out:
            try:
                # check that vm has accessible ssh port
                connected, _ = wait_tcp_port_ready(
                    address=remote_node.connection_info[
                        constants.ENVIRONMENTS_NODES_REMOTE_ADDRESS
                    ],
                    port=remote_node.connection_info[
                        constants.ENVIRONMENTS_NODES_REMOTE_PORT
                    ],
                    log=self._log,
                    timeout=20,
                )

                if not connected:
                    node_ssh_port = remote_node.connection_info[
                        constants.ENVIRONMENTS_NODES_REMOTE_PORT
                    ]
                    raise LisaException(
                        f"failed to connect to {remote_node.name} on port"
                        f" {node_ssh_port} after reboot"
                    )

                self.node.close()

                # check that vm has changed last uptime
                current_boot_time = self.node.tools[Uptime].since_time(timeout=20)
                if last_boot_time < current_boot_time:
                    self._log.debug("VM has rebooted")
                    is_ready = True
                    break

            except Exception as e:
                self._log.debug(f"Waiting for VM to reboot: {e}")
                sleep(2)

        if not is_ready:
            raise LisaException(
                "timeout to wait reboot, the node may not perform reboot."
            )
