# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import re
from typing import List, Optional, Pattern

from semver import VersionInfo

from lisa.executable import Tool
from lisa.tools.journalctl import Journalctl
from lisa.util import LisaException, filter_ansi_escape
from lisa.util.process import ExecutableResult


class Dmesg(Tool):
    # meet any pattern will be considered as potential error line.
    __errors_patterns = [
        re.compile("Call Trace"),
        re.compile("rcu_sched self-detected stall on CPU"),
        re.compile("rcu_sched detected stalls on"),
        re.compile("BUG: soft lockup"),
        re.compile("Hibernate inconsistent memory map detected"),
        re.compile("check_flush_dependency"),
        # Error messages related to memory corruption from fault.c for x86_64
        # https://github.com/torvalds/linux/blob/0de63bb7d91975e73338300a57c54b93d3cc151c/arch/x86/mm/fault.c#L543
        re.compile("BUG: kernel NULL pointer dereference"),
        re.compile("kernel tried to execute NX-protected page"),
        re.compile("unable to execute userspace code"),
        re.compile("BUG: unable to handle page fault for address:"),
        # ex: PF: supervisor read access in kernel mode
        re.compile(
            r"PF: (supervisor|user) "
            r"(instruction fetch|read access|write access) "
            r"in (user|kernel) mode"
        ),
    ]

    # [   3.191822] hv_vmbus: Hyper-V Host Build:18362-10.0-3-0.3294; Vmbus version:3.0
    # [   3.191822] hv_vmbus: Vmbus version:3.0
    # [    0.862842] [    T1] hv_vmbus: Vmbus version:5.3
    # [    0.862842][    T1] hv_vmbus: Vmbus version:4.0
    __vmbus_version_pattern = re.compile(
        r"\[\s+\d+.\d+\](?:\s*\[\s*T\d+\])?\s+hv_vmbus:.*Vmbus version:(?P<major>\d+).(?P<minor>\d+)"  # noqa: E501
    )
    # journalctl -k prints the syslog prefix instead of the dmesg timestamp
    # Sep 20 01:22:59 node-0 kernel: hv_vmbus: Vmbus version:5.3
    __major_minor = r"(?P<major>\d+)\.(?P<minor>\d+)"
    __journal_vmbus_version_pattern = re.compile(
        r"kernel: hv_vmbus:.*Vmbus version:" + __major_minor
    )

    @property
    def command(self) -> str:
        return "dmesg"

    def _check_exists(self) -> bool:
        return True

    def get_output(
        self,
        force_run: bool = False,
        no_error_log: bool = True,
        no_info_log: bool = True,
        no_debug_log: bool = False,
        tail_lines: Optional[int] = None,
    ) -> str:
        command_output = self._run(
            force_run=force_run,
            no_error_log=no_error_log,
            no_info_log=no_info_log,
            no_debug_log=no_debug_log,
        )

        # Remove the color code from stdout stream
        stdout = filter_ansi_escape(command_output.stdout)
        if tail_lines is not None:
            stdout_lines = stdout.splitlines()
            stdout = "\n".join(stdout_lines[-tail_lines:])
        return stdout

    def check_kernel_errors(
        self,
        force_run: bool = False,
        throw_error: bool = True,
    ) -> str:
        command_output = self._run(force_run=force_run)
        command_output.assert_exit_code()
        matched_lines: List[str] = []
        for line in command_output.stdout.splitlines(keepends=False):
            for pattern in self.__errors_patterns:
                if pattern.search(line):
                    matched_lines.append(line)
                    # match one rule, so skip for other patterns
                    break
        result = "\n".join(matched_lines)
        if result:
            # log first line only, in case it's too long
            error_message = (
                f"dmesg error with {len(matched_lines)} lines, "
                f"first line: '{matched_lines[0]}'"
            )
            if throw_error:
                raise LisaException(error_message)
            else:
                self._log.debug(error_message)
        return result

    def get_vmbus_version(self) -> VersionInfo:
        result = self._run()
        result.assert_exit_code(
            message=f"exit code should be zero, but actually {result.exit_code}"
        )

        # Remove the color code from stdout stream
        stdout = filter_ansi_escape(result.stdout)
        version = self._find_vmbus_version(stdout, self.__vmbus_version_pattern)
        if version is None:
            # The ring buffer is finite. When a driver floods it, the boot time
            # message is overwritten, but the journal keeps the kernel messages
            # of the current boot.
            self._log.debug(
                "no vmbus version in dmesg, searching the kernel journal of the "
                "current boot."
            )
            version = self._find_vmbus_version(
                self._get_kernel_journal(), self.__journal_vmbus_version_pattern
            )
        if version is None:
            raise LisaException(
                "No find matched vmbus version in dmesg or in the kernel journal "
                "of the current boot"
            )
        self._log.info(f"vmbus version is {version.major}.{version.minor}")
        return version

    def _find_vmbus_version(
        self, output: str, pattern: Pattern[str]
    ) -> Optional[VersionInfo]:
        matched = pattern.search(output)
        if not matched:
            return None
        return VersionInfo(int(matched.group("major")), int(matched.group("minor")))

    def _get_kernel_journal(self) -> str:
        try:
            return filter_ansi_escape(self.node.tools[Journalctl].logs_for_kernel())
        except (AssertionError, LisaException) as e:
            self._log.debug(f"failed to read the kernel journal: {e}")
            return ""

    def _run(
        self,
        force_run: bool = False,
        no_error_log: bool = True,
        no_info_log: bool = True,
        no_debug_log: bool = False,
    ) -> ExecutableResult:
        # no_error_log is set to True for the first run because
        # it will fail for distros that require sudo to run dmesg.
        result = self.run(
            force_run=force_run,
            no_error_log=True,
            no_info_log=no_info_log,
            no_debug_log=no_debug_log,
        )
        if result.exit_code != 0:
            # may need sudo
            result = self.run(
                sudo=True,
                force_run=force_run,
                no_error_log=no_error_log,
                no_info_log=no_info_log,
                no_debug_log=no_debug_log,
            )
        self._cached_result = result
        return result
