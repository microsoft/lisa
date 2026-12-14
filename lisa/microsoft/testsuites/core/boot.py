# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import re
import shlex
from pathlib import Path

from assertpy.assertpy import assert_that

from lisa import (
    Logger,
    RemoteNode,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    simple_requirement,
)
from lisa.features import SerialConsole
from lisa.operating_system import CentOs, Redhat
from lisa.tools import Reboot, Uname
from lisa.util import (
    SkippedException,
    TcpConnectionException,
    constants,
    find_groups_in_lines,
)
from lisa.util.shell import wait_tcp_port_ready


@TestSuiteMetadata(
    area="core",
    category="functional",
    owner="RedHat",
    description="""
    This test suite is to test VM working well after updating on VM and rebooting.
    """,
)
class Boot(TestSuite):
    @TestCaseMetadata(
        description="""
        This test case will
        1. Skip testing if the distro is not redhat/centos type, RHEL added this test
           case, since they encounter an issue which is seeing call trace when boot
           with debug kernel.
        2. Skip if kernel-debug package is not available in repos (e.g. HPC images).
        3. Install kernel-debug and explicitly select a debug kernel boot entry.
        4. Reboot VM, check kernel version is debug type.
        """,
        priority=3,
        requirement=simple_requirement(
            supported_features=[SerialConsole],
            supported_os=[Redhat, CentOs],
        ),
    )
    def verify_boot_with_debug_kernel(
        self, log: Logger, node: RemoteNode, log_path: Path
    ) -> None:
        # Defense-in-depth: catches custom VHD/SIG images whose OS detection
        # may misclassify the node and bypass the supported_os gate.
        if not isinstance(node.os, Redhat) and not isinstance(node.os, CentOs):
            raise SkippedException(
                f"{node.os.name} not supported. "
                "This test case only supports redhat/centos distro."
            )

        # 2. Skip if kernel-debug package is not available (e.g. HPC images
        #    like AlmaLinux HPC intentionally omit debug kernels).
        if not node.os.is_package_in_repo("kernel-debug"):
            raise SkippedException(
                "kernel-debug package is not available in the repo. "
                "This is expected for HPC and minimal images that intentionally "
                "omit debug kernels."
            )

        # Mark the node as dirty as it modifies the boot entry to use a debug kernel.
        # This change may cause subsequent tests to run with the debug kernel,
        # which is not the intended behavior for a kernel validation.
        node.mark_dirty()

        # 3. Install kernel-debug package and set boot with this debug kernel.
        node.os.install_packages("kernel-debug")
        result = node.execute("grubby --info=ALL", sudo=True, expected_exit_code=0)
        debug_kernels = find_groups_in_lines(
            result.stdout,
            re.compile(r'^kernel=("?)(?P<kernel>/boot/vmlinuz-[^"\s]*debug[^"\s]*)\1$'),
        )
        assert_that(
            debug_kernels, "No installed debug kernel boot entry was found."
        ).is_not_empty()
        debug_kernel = debug_kernels[0]["kernel"]
        node.execute(
            f"grubby --set-default={shlex.quote(debug_kernel)}",
            sudo=True,
            expected_exit_code=0,
        )

        # 4. Reboot VM, check kernel version is debug type.
        reboot_tool = node.tools[Reboot]
        reboot_tool.reboot_and_check_panic(log_path)

        is_ready, tcp_error_code = wait_tcp_port_ready(
            node.connection_info[constants.ENVIRONMENTS_NODES_REMOTE_ADDRESS],
            node.connection_info[constants.ENVIRONMENTS_NODES_REMOTE_PORT],
            log=log,
        )
        if is_ready:
            uname = node.tools[Uname]
            kernel_version = uname.get_linux_information(
                force_run=True
            ).kernel_version_raw
            assert_that(
                kernel_version, "Kernel version is not debug type after reboot."
            ).contains("debug")
        else:
            raise TcpConnectionException(
                node.connection_info[constants.ENVIRONMENTS_NODES_REMOTE_ADDRESS],
                node.connection_info[constants.ENVIRONMENTS_NODES_REMOTE_PORT],
                tcp_error_code,
                "no panic found in serial log",
            )
