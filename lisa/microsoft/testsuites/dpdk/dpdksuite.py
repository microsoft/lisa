# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import re
from functools import partial
from typing import Any, Dict, Tuple

from assertpy import assert_that, fail
from microsoft.testsuites.dpdk.common import (
    DPDK_PPS_THRESHOLD,
    DPDK_STABLE_GIT_REPO,
    DpdkGradeMetric,
    PackageManagerInstall,
    Pmd,
    force_dpdk_default_source,
)
from microsoft.testsuites.dpdk.dpdknffgo import DpdkNffGo
from microsoft.testsuites.dpdk.dpdkovs import DpdkOvs
from microsoft.testsuites.dpdk.dpdkutil import (
    UIO_HV_GENERIC_SYSFS_PATH,
    DpdkCleanupManager,
    UnsupportedPackageVersionException,
    check_send_receive_compatibility,
    enable_uio_hv_generic,
    generate_send_receive_run_info,
    init_nodes_concurrent,
    initialize_node_resources,
    run_dpdk_symmetric_mp,
    run_testpmd_hotplug,
    verify_dpdk_build,
    verify_dpdk_l3fwd_ntttcp_tcp,
    verify_dpdk_send_receive,
    verify_dpdk_send_receive_multi_txrx_queue,
)
from microsoft.testsuites.dpdk.dpdkvpp import DpdkVpp

from lisa import (
    Environment,
    Logger,
    Node,
    NotEnoughMemoryException,
    SkippedException,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    UnsupportedCpuArchitectureException,
    UnsupportedDistroException,
    UnsupportedOperationException,
    schema,
    search_space,
)
from lisa.features import Gpu, Infiniband, IsolatedResource, Sriov
from lisa.operating_system import BSD, CBLMariner, Ubuntu, Windows
from lisa.sut_orchestrator import BAREMETAL
from lisa.testsuite import TestResult, simple_requirement
from lisa.tools import Echo, Git, Hugepages, Ip, Kill, Lscpu, Lsmod, Make, Modprobe
from lisa.tools.hugepages import HugePageSize
from lisa.tools.lscpu import CpuArchitecture
from lisa.util.constants import SIGINT

VDEV_TYPE = "net_vdev_netvsc"
MAX_RING_PING_LIMIT_NS = 200000
DPDK_VF_REMOVAL_MAX_TEST_TIME = 60 * 10


@TestSuiteMetadata(
    area="dpdk",
    category="functional",
    description="""
    This test suite check DPDK functionality
    """,
    requirement=simple_requirement(unsupported_os=[BSD, Windows]),
)
class Dpdk(TestSuite):
    # regex for parsing ring ping output for the final line,
    # grabbing the max latency of 99.999% of data in nanoseconds.
    # ex: percentile 99.999 = 12302
    _ring_ping_percentile_regex = re.compile(r"percentile 99.990 = ([0-9]+)")

    def before_case(self, log: Logger, **kwargs: Any) -> None:
        self._dpdk_cleanup = DpdkCleanupManager()
        node: Node = kwargs["node"]
        if isinstance(node.os, BSD) or isinstance(node.os, Windows):
            raise SkippedException(f"{node.os} is not supported.")

    @TestCaseMetadata(
        description="""
            netvsc pmd version.
            This test case checks DPDK can be built and installed correctly.
            Prerequisites, accelerated networking must be enabled.
            The VM should have at least two network interfaces,
             with one interface for management.
            More details refer https://docs.microsoft.com/en-us/azure/virtual-network/setup-dpdk#prerequisites # noqa: E501
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_build_netvsc(
        self,
        node: Node,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        verify_dpdk_build(
            node,
            log,
            variables,
            Pmd.NETVSC,
            HugePageSize.HUGE_2MB,
            self._dpdk_cleanup,
            result=result,
        )

    @TestCaseMetadata(
        description="""
            mana pmd version.
            This test case checks DPDK can be built and installed correctly.
            Prerequisites, accelerated networking must be enabled.
            The VM should have at least two network interfaces,
             with one interface for management.
            Requires the MANA NIC.
            More details refer https://docs.microsoft.com/en-us/azure/virtual-network/setup-dpdk#prerequisites # noqa: E501
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_build_mana(
        self,
        node: Node,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        verify_dpdk_build(
            node,
            log,
            variables,
            Pmd.MANA,
            HugePageSize.HUGE_2MB,
            self._dpdk_cleanup,
            result=result,
        )

    @TestCaseMetadata(
        description="""
            netvsc pmd version.
            This test case checks DPDK can be built and installed correctly.
            Prerequisites, accelerated networking must be enabled.
            The VM should have at least two network interfaces,
             with one interface for management.
            More details refer https://docs.microsoft.com/en-us/azure/virtual-network/setup-dpdk#prerequisites # noqa: E501
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=3,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_symmetric_mp(
        self,
        node: Node,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        run_dpdk_symmetric_mp(node, log, variables, self._dpdk_cleanup)

    @TestCaseMetadata(
        description="""
            netvsc pmd version with 1GiB hugepages
            This test case checks DPDK can be built and installed correctly.
            Prerequisites, accelerated networking must be enabled.
            The VM should have at least two network interfaces,
             with one interface for management.
            More details refer https://docs.microsoft.com/en-us/azure/virtual-network/setup-dpdk#prerequisites # noqa: E501
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_build_gb_hugepages_netvsc(
        self,
        node: Node,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        verify_dpdk_build(
            node,
            log,
            variables,
            Pmd.NETVSC,
            HugePageSize.HUGE_1GB,
            self._dpdk_cleanup,
            result=result,
        )

    @TestCaseMetadata(
        description="""
            failsafe version with 1GiB hugepages.
            This test case checks DPDK can be built and installed correctly.
            Prerequisites, accelerated networking must be enabled.
            The VM should have at least two network interfaces,
            with one interface for management.
            More details: https://docs.microsoft.com/en-us/azure/virtual-network/setup-dpdk#prerequisites # noqa: E501
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_build_failsafe(
        self,
        node: Node,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        verify_dpdk_build(
            node,
            log,
            variables,
            Pmd.FAILSAFE,
            HugePageSize.HUGE_2MB,
            self._dpdk_cleanup,
            result=result,
        )

    @TestCaseMetadata(
        description="""
            failsafe version with 2MB hugepages
            This test case checks DPDK can be built and installed correctly.
            Prerequisites, accelerated networking must be enabled.
            The VM should have at least two network interfaces,
            with one interface for management.
            More details: https://docs.microsoft.com/en-us/azure/virtual-network/setup-dpdk#prerequisites # noqa: E501
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_build_gb_hugepages_failsafe(
        self,
        node: Node,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        verify_dpdk_build(
            node,
            log,
            variables,
            Pmd.FAILSAFE,
            HugePageSize.HUGE_1GB,
            self._dpdk_cleanup,
            result=result,
        )

    @TestCaseMetadata(
        description="""
           Install and run OVS+DPDK functional tests
        """,
        priority=4,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            disk=schema.DiskOptionSettings(
                data_disk_count=search_space.IntRange(min=1),
                data_disk_size=search_space.IntRange(min=64),
            ),
        ),
    )
    def verify_dpdk_ovs_netvsc(
        self, node: Node, log: Logger, variables: Dict[str, Any]
    ) -> None:
        # initialize DPDK first, OVS requires it built from source before
        # configuring.
        force_dpdk_default_source(variables)
        run_ovs_test(node, log, variables, Pmd.NETVSC, self._dpdk_cleanup)

    @TestCaseMetadata(
        description="""
           Install and run ci test for NFF-Go on ubuntu
        """,
        priority=4,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            supported_features=[IsolatedResource],
        ),
    )
    def verify_dpdk_nff_go(
        self, node: Node, log: Logger, variables: Dict[str, Any]
    ) -> None:
        try:
            nff_go: DpdkNffGo = node.tools[DpdkNffGo]
        except (
            UnsupportedDistroException,
            UnsupportedCpuArchitectureException,
        ) as err:
            raise SkippedException(err)

        # hugepages needed for dpdk tests
        hugepages = node.tools[Hugepages]
        try:
            hugepages.init_hugepages(HugePageSize.HUGE_2MB)
        except (
            NotEnoughMemoryException,
            UnsupportedOperationException,
        ) as err:
            raise SkippedException(err)

        # run the nff-go tests
        nff_go.run_test()

    @TestCaseMetadata(
        description="""
           Build and run DPDK multiprocess client/server sample application.
           Requires 3 nics since client/server needs two ports + 1 nic for LISA
        """,
        priority=4,
        maturity="preview",
        requirement=simple_requirement(
            min_nic_count=3,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            supported_features=[IsolatedResource],
        ),
    )
    def verify_dpdk_multiprocess(
        self, node: Node, log: Logger, variables: Dict[str, Any]
    ) -> None:
        # multiprocess test requires dpdk source.
        force_dpdk_default_source(variables)
        kill = node.tools[Kill]
        pmd = Pmd.FAILSAFE
        server_app_name = "multi_process/client_server_mp/mp_server"
        client_app_name = "multi_process/client_server_mp/mp_client"
        # initialize DPDK with sample applications selected for build
        try:
            test_kit = initialize_node_resources(
                node,
                log,
                variables,
                pmd,
                HugePageSize.HUGE_2MB,
                self._dpdk_cleanup,
                sample_apps=[
                    server_app_name,
                    client_app_name,
                ],
            )
        except (
            NotEnoughMemoryException,
            UnsupportedOperationException,
        ) as err:
            raise SkippedException(err)

        if test_kit.testpmd.is_connect_x3:
            raise SkippedException(
                "Unsupported Hardware: ConnectX3 does "
                "not support secondary process RX"
            )

        # setup and run mp_server application
        server_app_path = test_kit.testpmd.get_example_app_path(server_app_name)
        client_app_path = test_kit.testpmd.get_example_app_path(client_app_name)
        self._dpdk_cleanup.register(
            node,
            partial(
                kill.by_name,
                str(server_app_path.name),
                signum=SIGINT,
                ignore_not_exist=True,
            ),
        )

        # EAL -l: start server on cores 1-2,
        # EAL -n: use 4 memory channels
        # APP: -p : set port bitmask to port 0 and 1
        # APP: -n : allow one client to connect
        server_proc = node.execute_async(
            (
                f"{server_app_path} -l 1-2 -n 4 "
                f"-b {node.nics.get_primary_nic().pci_slot} -- -p 3 -n 1"
            ),
            sudo=True,
            shell=True,
        )

        # Wait for server to finish init
        server_proc.wait_output("APP: Finished Process Init.", timeout=5)

        # EAL -l: start client on core 3,
        # EAL --proc-type: client runs as secondary process.
        # APP: -n : client index is 0
        client_result = node.execute(
            (
                f"timeout -s INT 2 {client_app_path} "
                "--proc-type=secondary -l 3 -n 4"
                f" -b {node.nics.get_primary_nic().pci_slot} -- -n 0"
            ),
            sudo=True,
            shell=True,
        )

        # client blocks and returns, kill server once client is finished.
        kill.by_name(str(server_app_path.name), signum=SIGINT)
        server_result = server_proc.wait_result()

        # perform the checks from v2
        assert_that(client_result.stdout).described_as(
            "Secondary process did not finish initialization"
        ).contains("APP: Finished Process Init")

        assert_that(client_result.stdout).described_as(
            "Secondary process did not start accepting packets from server"
        ).contains("Client process 0 handling packets")

        # mp_client returns a nonstandard positive number when killed w signal.
        # one would expect either 0 or 130 (killed by signal w sigint).
        # check that the nonsense number is at least the expected one.
        assert_that(client_result.exit_code).described_as(
            "dpdk-mp client exit code was unexpected"
        ).is_equal_to(124)
        assert_that(server_result.exit_code).is_equal_to(0)

    @TestCaseMetadata(
        description="""
            test sriov failsafe during vf revoke (receive side)
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            supported_features=[IsolatedResource],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_testpmd_hotplug_receiver_failsafe_pmd(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
    ) -> None:
        self.run_testpmd_hotplug_recv_test(
            environment, log, variables, pmd=Pmd.FAILSAFE
        )

    @TestCaseMetadata(
        description="""
            test sriov failsafe during vf revoke (receive side)
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            supported_features=[IsolatedResource],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_testpmd_hotplug_receiver_netvsc_pmd(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
    ) -> None:
        self.run_testpmd_hotplug_recv_test(environment, log, variables, pmd=Pmd.NETVSC)

    @TestCaseMetadata(
        description="""
            testpmd with hotplug vf for failsafe pmd (send only version)
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            supported_features=[IsolatedResource],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_testpmd_hotplug_sender_failsafe_pmd(
        self, node: Node, log: Logger, variables: Dict[str, Any]
    ) -> None:
        self.run_testpmd_hotplug_send_test(node, log, variables, pmd=Pmd.FAILSAFE)

    @TestCaseMetadata(
        description="""
            testpmd with hotplug vf for netvsc pmd (send only version)
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            supported_features=[IsolatedResource],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_testpmd_hotplug_sender_netvsc_pmd(
        self, node: Node, log: Logger, variables: Dict[str, Any]
    ) -> None:
        self.run_testpmd_hotplug_send_test(node, log, variables, pmd=Pmd.NETVSC)

    # common testpmd hotplug functions, send only and receiver versions
    # support both netvsc and failsafe pmd
    def run_testpmd_hotplug_recv_test(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        pmd: Pmd = Pmd.FAILSAFE,
    ) -> None:
        test_kits = init_nodes_concurrent(
            environment,
            log,
            variables,
            pmd,
            HugePageSize.HUGE_2MB,
            self._dpdk_cleanup,
        )

        try:
            check_send_receive_compatibility(test_kits)
        except UnsupportedPackageVersionException as err:
            raise SkippedException(err)

        sender, receiver = test_kits

        # Want to only switch receiver sriov to avoid timing weirdness
        receiver.switch_sriov = True
        sender.switch_sriov = False

        kit_cmd_pairs = generate_send_receive_run_info(pmd, sender, receiver)

        run_testpmd_hotplug(
            kit_cmd_pairs=kit_cmd_pairs,
            sender=sender,
            receiver=receiver,
        )

        hotplug_pps_set = receiver.testpmd.get_mean_rx_pps_sriov_hotplug()
        self._check_rx_or_tx_pps_sriov_hotplug("RX", hotplug_pps_set)

    def run_testpmd_hotplug_send_test(
        self,
        node: Node,
        log: Logger,
        variables: Dict[str, Any],
        pmd: Pmd = Pmd.FAILSAFE,
    ) -> None:
        try:
            test_kit = initialize_node_resources(
                node,
                log,
                variables,
                pmd,
                HugePageSize.HUGE_2MB,
                self._dpdk_cleanup,
            )
        except (
            NotEnoughMemoryException,
            UnsupportedOperationException,
        ) as err:
            raise SkippedException(err)
        testpmd = test_kit.testpmd
        test_nic = node.nics.get_nic_by_subnet("10.0.1.0/24")
        testpmd_cmd = testpmd.generate_testpmd_command([test_nic], 0, "txonly", pmd=pmd)
        kit_cmd_pairs = {
            test_kit: testpmd_cmd,
        }

        run_testpmd_hotplug(kit_cmd_pairs=kit_cmd_pairs, sender=test_kit)

        hotplug_pps_set = testpmd.get_mean_tx_pps_sriov_hotplug()
        self._check_rx_or_tx_pps_sriov_hotplug("TX", hotplug_pps_set)

    def _check_rx_or_tx_pps_sriov_hotplug(
        self, tx_or_rx: str, pps: Tuple[int, int, int]
    ) -> None:
        before_hotplug, during_hotplug, after_reenable = pps
        self._check_rx_or_tx_pps(tx_or_rx, before_hotplug, sriov_enabled=True)
        self._check_rx_or_tx_pps(tx_or_rx, during_hotplug, sriov_enabled=False)
        self._check_rx_or_tx_pps(tx_or_rx, after_reenable, sriov_enabled=True)
        after_over_before = after_reenable / before_hotplug
        # note: we allow some slack here for the functional test.
        #       This is just to avoid random failures on small SKUs,
        #       while still flagging egregious regressions.
        #
        #        Regressions of <15% will show up in the perf tests.
        assert_that(after_over_before).described_as(
            "Error: pps of vf was very different before and "
            "after hotplug. "
            f"before: {before_hotplug} after: {after_reenable}"
        ).is_close_to(1, tolerance=0.15)

    def _check_rx_or_tx_pps(
        self, tx_or_rx: str, pps: int, sriov_enabled: bool = True
    ) -> None:
        if sriov_enabled:
            assert_that(pps).described_as(
                f"{tx_or_rx}-PPS ({pps}) should have been greater "
                "than 2^20 (~1m) PPS before sriov disable."
            ).is_greater_than(DPDK_PPS_THRESHOLD)
        # not checking if traffic is below some arbitrary
        # threshold because it's a moving target. New skus
        # will be faster. Let's just check for the hotplug
        # messages to verify we got the hotplug
        # from the lower level.

    @TestCaseMetadata(
        description="""
            verify vpp is able to detect azure network interfaces
            1. run fd.io vpp install scripts
            2. install vpp from their repositories
            3. start vpp service
            4. check that azure interfaces are detected by vpp
        """,
        priority=4,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            unsupported_os=[CBLMariner],
        ),
    )
    def verify_dpdk_vpp(
        self, node: Node, log: Logger, variables: Dict[str, Any]
    ) -> None:
        # Defense-in-depth: catches custom VHD/SIG images whose OS detection
        # may misclassify the node and bypass the unsupported_os gate.
        if isinstance(node.os, CBLMariner):
            raise SkippedException(
                UnsupportedDistroException(
                    node.os, "VPP test does not support Mariner installation."
                )
            )
        node_arch = node.tools[Lscpu].get_architecture()
        if node_arch != CpuArchitecture.X64:
            raise SkippedException(
                UnsupportedCpuArchitectureException(arch=str(node_arch.value))
            )
        try:
            initialize_node_resources(
                node,
                log,
                variables,
                Pmd.FAILSAFE,
                HugePageSize.HUGE_2MB,
                self._dpdk_cleanup,
            )
        except (
            NotEnoughMemoryException,
            UnsupportedOperationException,
        ) as err:
            raise SkippedException(err)
        vpp: DpdkVpp = node.tools[DpdkVpp]
        vpp.install()

        net = node.nics
        nics_dict = {key: value for key, value in net.nics.items() if key != "eth0"}
        pci_slots = []
        # set devices to down and restart vpp service
        ip = node.tools[Ip]
        start_up_conf = vpp.get_start_up_file_content()
        for key, value in nics_dict.items():
            ip.down(key)
            if value.pci_slot not in start_up_conf:
                pci_slots.append(f"dev {value.pci_slot}")
        replace_str = "\n".join(pci_slots)
        vpp.set_start_up_file(replace_str)

        vpp.start()
        vpp.run_test()

    @TestCaseMetadata(
        description="""
            This test runs the dpdk ring ping utility from:
            https://github.com/shemminger/dpdk-ring-ping
            to measure the maximum latency for 99.999 percent of packets during
            the test run. The maximum should be under 200000 nanoseconds
            (.2 milliseconds).
            Not dependent on any specific PMD.
        """,
        priority=4,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            supported_features=[IsolatedResource],
        ),
    )
    def verify_dpdk_ring_ping(
        self, node: Node, log: Logger, variables: Dict[str, Any]
    ) -> None:
        # ring ping requires dpdk source to run, since default is
        # package_manager
        # we special case here to use to dpdk-stable as the default.
        force_dpdk_default_source(variables)
        # setup and unwrap the resources for this test
        try:
            test_kit = initialize_node_resources(
                node,
                log,
                variables,
                Pmd.FAILSAFE,
                HugePageSize.HUGE_2MB,
                self._dpdk_cleanup,
            )
        except (
            NotEnoughMemoryException,
            UnsupportedOperationException,
        ) as err:
            raise SkippedException(err)
        testpmd = test_kit.testpmd
        if isinstance(testpmd.installer, PackageManagerInstall):
            # The Testpmd tool doesn't get re-initialized
            # even if you invoke it with new arguments.
            raise SkippedException(
                "DPDK ring_ping test is not implemented for "
                " package manager installation."
            )

        # grab a nic and run testpmd
        git = node.tools[Git]
        make = node.tools[Make]
        echo = node.tools[Echo]
        rping_build_env_vars = [
            "export RTE_TARGET=build",
            f"export RTE_SDK={str(testpmd.installer.asset_path)}",
        ]
        echo.write_to_file(
            ";".join(rping_build_env_vars),
            node.get_pure_path("~/.bashrc"),
            append=True,
        )
        git_path = git.clone(
            "https://github.com/shemminger/dpdk-ring-ping.git",
            cwd=node.working_path,
        )
        make.run(
            shell=True,
            cwd=git_path,
            expected_exit_code=0,
            expected_exit_code_failure_message=("make could not build rping project."),
        ).assert_exit_code()
        # run ringping for 30 seconds
        runcmd = "./build/rping -c 0x03 -n 2 --no-pci --no-huge -- -d 5 -t 10"
        result = node.execute(
            runcmd,
            shell=True,
            cwd=git_path,
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                "rping program failed to run correctly."
            ),
        )
        result.assert_exit_code()
        # get the max latency for 99.999 percent of enqueued 'packets'.
        result_regex = self._ring_ping_percentile_regex.search(result.stdout)
        if result_regex and len(result_regex.groups()) == 1:
            max_ping_measured = int(result_regex.group(1))
            assert_that(max_ping_measured).described_as(
                (
                    f"RingPing measured {max_ping_measured} "
                    "as maximum ping latency,"
                    f" maximum should be less than {MAX_RING_PING_LIMIT_NS}"
                )
            ).is_less_than(MAX_RING_PING_LIMIT_NS)
        else:
            fail(
                (
                    "Could not get latency data from rping result. "
                    "Search was for 'percentile 99.999 "
                    f"= ([0-9]+)'\n{result.stdout}\n"
                )
            )

    def _verify_dpdk_send_receive_with_queues(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        pmd: Pmd,
        queues: int,
        result: TestResult,
    ) -> None:
        try:
            verify_dpdk_send_receive_multi_txrx_queue(
                environment,
                log,
                variables,
                pmd,
                queues=queues,
                cleanup_manager=self._dpdk_cleanup,
                result=result,
            )
        except UnsupportedPackageVersionException as err:
            raise SkippedException(err)

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for default failsafe driver
            setup
            with 1 rx/tx queue, backed by 1 dedicated forwarding core.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=3,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_1_queue_failsafe(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        self._verify_dpdk_send_receive_with_queues(
            environment, log, variables, Pmd.FAILSAFE, queues=1, result=result
        )

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for default failsafe driver
            setup
            with 2 rx/tx queues, backed by 2 dedicated forwarding cores.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=4,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_2_queue_failsafe(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        self._verify_dpdk_send_receive_with_queues(
            environment, log, variables, Pmd.FAILSAFE, queues=2, result=result
        )

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for default failsafe driver
            setup
            with 4 rx/tx queues, backed by 4 dedicated forwarding cores.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=6,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_4_queue_failsafe(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        self._verify_dpdk_send_receive_with_queues(
            environment, log, variables, Pmd.FAILSAFE, queues=4, result=result
        )

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for default failsafe driver
            setup
            with 8 rx/tx queues, backed by 8 dedicated forwarding cores.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=10,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_8_queue_failsafe(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        self._verify_dpdk_send_receive_with_queues(
            environment, log, variables, Pmd.FAILSAFE, queues=8, result=result
        )

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for default failsafe driver
            setup
            with 16 rx/tx queues, backed by 16 dedicated forwarding cores.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=18,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_16_queue_failsafe(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        self._verify_dpdk_send_receive_with_queues(
            environment, log, variables, Pmd.FAILSAFE, queues=16, result=result
        )

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for dpdk netvsc pmd with jumbo
            frames, using 4 rx/tx queues backed by 4 dedicated forwarding
            cores.
            Default is set to request an mtu of 9k, test will skip if it's not
            possible.
            Sender sends the packets, receiver receives them.
            Test checks that traffic flowed, and annotates the Gbps throughput.
            """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=6,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_4_queue_max_mtu_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        # allow configuring 'max' for adhoc runs on different platforms
        mtu_size = variables.get("dpdk_mtu_size", 9000)
        try:
            verify_dpdk_send_receive_multi_txrx_queue(
                environment,
                log,
                variables,
                Pmd.NETVSC,
                queues=4,
                cleanup_manager=self._dpdk_cleanup,
                result=result,
                set_mtu=mtu_size,
                grading_metric=DpdkGradeMetric.BPS,
            )
        except UnsupportedPackageVersionException as err:
            raise SkippedException(err)

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for dpdk netvsc pmd with MTU of
            1500, using 4 rx/tx queues backed by 4 dedicated forwarding cores.
            Sender sends the packets, receiver receives them.
            Test will fail if MTU set fails and/or DPDK crashes.
            Test Gbps throughput is annotated into the test result.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=6,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_4_queue_1500_mtu_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        # allow configuring for different platforms
        mtu_size = 1500
        try:
            verify_dpdk_send_receive_multi_txrx_queue(
                environment,
                log,
                variables,
                Pmd.NETVSC,
                queues=4,
                cleanup_manager=self._dpdk_cleanup,
                result=result,
                set_mtu=mtu_size,
                grading_metric=DpdkGradeMetric.BPS,
            )
        except UnsupportedPackageVersionException as err:
            raise SkippedException(err)

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for dpdk netvsc pmd with MTU of
            4k, using 4 rx/tx queues backed by 4 dedicated forwarding cores.
            Sender sends the packets, receiver receives them.
            Test will fail if MTU set fails and/or DPDK crashes.
            Test Gbps throughput is annotated into the test result.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=6,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_4_queue_4k_mtu_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        # allow configuring for different platforms
        mtu_size = 4000
        try:
            verify_dpdk_send_receive_multi_txrx_queue(
                environment,
                log,
                variables,
                Pmd.NETVSC,
                queues=4,
                cleanup_manager=self._dpdk_cleanup,
                result=result,
                set_mtu=mtu_size,
                grading_metric=DpdkGradeMetric.BPS,
            )
        except UnsupportedPackageVersionException as err:
            raise SkippedException(err)

    @TestCaseMetadata(
        description="""
            Provision two VMs with their maximum supported NIC count and run
            netvsc testpmd on every NIC except NIC0, reserved for SSH.
            Use one queue and one forwarding core per data port, and verify
            that every sender port transmits and every receiver port receives.
            Requires testpmd support for --tx-ip=[port:]src,dst.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=3,
            min_count=2,
            network_interface=schema.NetworkInterfaceOptionSettings(
                data_path=schema.NetworkDataPath.Sriov,
                nic_count=search_space.IntRange(min=2, choose_max_value=True),
            ),
            unsupported_features=[Gpu, Infiniband],
        ),
    )
    def verify_dpdk_send_receive_max_ports_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        # multi-port txonly needs per-port --tx-ip, added in DPDK 26.11
        variables = {**variables}
        variables.setdefault("dpdk_branch", "v26.11")
        try:
            verify_dpdk_send_receive(
                environment,
                log,
                variables,
                Pmd.NETVSC,
                HugePageSize.HUGE_2MB,
                self._dpdk_cleanup,
                result=result,
                use_all_ports=True,
                grading_metric=DpdkGradeMetric.BPS,
            )
        except UnsupportedPackageVersionException as err:
            raise SkippedException(err)

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for dpdk netvsc pmd with MTU of
            8k, using 4 rx/tx queues backed by 4 dedicated forwarding cores.
            Sender sends the packets, receiver receives them.
            Test will fail if MTU set fails and/or DPDK crashes.
            Test Gbps throughput is annotated into the test result.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=6,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_4_queue_8k_mtu_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        # allow configuring for different platforms
        mtu_size = 8000
        try:
            verify_dpdk_send_receive_multi_txrx_queue(
                environment,
                log,
                variables,
                Pmd.NETVSC,
                queues=4,
                cleanup_manager=self._dpdk_cleanup,
                result=result,
                set_mtu=mtu_size,
                grading_metric=DpdkGradeMetric.BPS,
            )
        except UnsupportedPackageVersionException as err:
            raise SkippedException(err)

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for dpdk netvsc pmd with 1
            rx/tx queue, backed by 1 dedicated forwarding core.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected
            order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=3,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
        timeout=900,
    )
    def verify_dpdk_send_receive_1_queue_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        self._verify_dpdk_send_receive_with_queues(
            environment, log, variables, Pmd.NETVSC, queues=1, result=result
        )

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for dpdk netvsc pmd with 2
            rx/tx queues, backed by 2 dedicated forwarding cores.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected
            order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=4,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
        timeout=900,
    )
    def verify_dpdk_send_receive_2_queue_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        self._verify_dpdk_send_receive_with_queues(
            environment, log, variables, Pmd.NETVSC, queues=2, result=result
        )

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for dpdk netvsc pmd with 4
            rx/tx queues, backed by 4 dedicated forwarding cores.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected
            order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=6,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
        timeout=900,
    )
    def verify_dpdk_send_receive_4_queue_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        self._verify_dpdk_send_receive_with_queues(
            environment, log, variables, Pmd.NETVSC, queues=4, result=result
        )

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for dpdk netvsc pmd with 8
            rx/tx queues, backed by 8 dedicated forwarding cores.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected
            order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=10,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
        timeout=900,
    )
    def verify_dpdk_send_receive_8_queue_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        self._verify_dpdk_send_receive_with_queues(
            environment, log, variables, Pmd.NETVSC, queues=8, result=result
        )

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for dpdk netvsc pmd with 16
            rx/tx queues, backed by 16 dedicated forwarding cores.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected
            order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=18,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
        timeout=900,
    )
    def verify_dpdk_send_receive_16_queue_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        self._verify_dpdk_send_receive_with_queues(
            environment, log, variables, Pmd.NETVSC, queues=16, result=result
        )

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for default failsafe driver
            setup.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected
            order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_failsafe(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        try:
            verify_dpdk_send_receive(
                environment,
                log,
                variables,
                Pmd.FAILSAFE,
                HugePageSize.HUGE_2MB,
                self._dpdk_cleanup,
                result=result,
            )
        except UnsupportedPackageVersionException as err:
            raise SkippedException(err)

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for default failsafe driver
            setup.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected
            order-of-magnitude.
            Test uses 1GB hugepages.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            min_count=2,
            unsupported_features=[Gpu, Infiniband],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_gb_hugepages_failsafe(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        try:
            verify_dpdk_send_receive(
                environment,
                log,
                variables,
                Pmd.FAILSAFE,
                HugePageSize.HUGE_1GB,
                self._dpdk_cleanup,
                result=result,
            )
        except UnsupportedPackageVersionException as err:
            raise SkippedException(err)

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for direct netvsc pmd setup.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected
            order-of-magnitude.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        try:
            verify_dpdk_send_receive(
                environment,
                log,
                variables,
                Pmd.NETVSC,
                HugePageSize.HUGE_2MB,
                self._dpdk_cleanup,
                result=result,
            )
        except UnsupportedPackageVersionException as err:
            raise SkippedException(err)

    @TestCaseMetadata(
        description="""
            Tests a basic sender/receiver setup for direct netvsc pmd setup.
            Sender sends the packets, receiver receives them.
            We check both to make sure the received traffic is within the
            expected
            order-of-magnitude.
            Test uses 1GB hugepages.
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_core_count=8,
            min_nic_count=2,
            network_interface=Sriov(),
            min_count=2,
            unsupported_features=[Gpu, Infiniband],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_dpdk_send_receive_gb_hugepages_netvsc(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        try:
            verify_dpdk_send_receive(
                environment,
                log,
                variables,
                Pmd.NETVSC,
                HugePageSize.HUGE_1GB,
                self._dpdk_cleanup,
                result=result,
            )
        except UnsupportedPackageVersionException as err:
            raise SkippedException(err)

    @TestCaseMetadata(
        description=(
            """
                Run the L3 forwarding test for DPDK.
                This test creates a DPDK port forwarding setup between
                two NICs on the same VM. It forwards packets from a sender on
                subnet_a to a receiver on subnet_b. Without l3fwd,
                packets will not be able to jump the subnets.  This imitates
                a network virtual appliance setup, firewall, or other data
                plane
                tool for managing network traffic with DPDK.
        """
        ),
        priority=3,
        maturity="preview",
        requirement=simple_requirement(
            supported_os=[Ubuntu],
            min_core_count=8,
            min_count=3,
            min_nic_count=3,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
        ),
    )
    def verify_dpdk_l3fwd_ntttcp_tcp(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        force_dpdk_default_source(variables)
        pmd = Pmd.NETVSC
        verify_dpdk_l3fwd_ntttcp_tcp(
            environment,
            log,
            variables,
            HugePageSize.HUGE_2MB,
            self._dpdk_cleanup,
            pmd=pmd,
            result=result,
        )

    @TestCaseMetadata(
        description=(
            """
                Run the L3 forwarding test for DPDK.
                This test creates a DPDK port forwarding setup between
                two NICs on the same VM. It forwards packets from a sender on
                subnet_a to a receiver on subnet_b. Without l3fwd,
                packets will not be able to jump the subnets.  This imitates
                a network virtual appliance setup, firewall, or other data
                plane
                tool for managing network traffic with DPDK.
        """
        ),
        priority=3,
        maturity="preview",
        requirement=simple_requirement(
            supported_os=[Ubuntu],
            min_core_count=8,
            min_count=3,
            min_nic_count=3,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
        ),
    )
    def verify_dpdk_l3fwd_ntttcp_tcp_hotplug(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        force_dpdk_default_source(variables)
        pmd = Pmd.NETVSC
        verify_dpdk_l3fwd_ntttcp_tcp(
            environment,
            log,
            variables,
            HugePageSize.HUGE_2MB,
            self._dpdk_cleanup,
            pmd=pmd,
            result=result,
            hotplug_sriov=True,
        )

    @TestCaseMetadata(
        description="""
                Run the l3fwd test using GiB hugepages.
                This test creates a DPDK port forwarding setup between
                two NICs on the same VM. It forwards packets from a sender on
                subnet_a to a receiver on subnet_b. Without l3fwd,
                packets will not be able to jump the subnets. This imitates
                a network virtual appliance setup, firewall, or other data
                plane
                tool for managing network traffic with DPDK.
            """,
        priority=3,
        maturity="preview",
        requirement=simple_requirement(
            supported_os=[Ubuntu],
            min_core_count=8,
            min_count=3,
            min_nic_count=3,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
        ),
    )
    def verify_dpdk_l3fwd_ntttcp_tcp_gb_hugepages(
        self,
        environment: Environment,
        log: Logger,
        variables: Dict[str, Any],
        result: TestResult,
    ) -> None:
        force_dpdk_default_source(variables)
        pmd = Pmd.NETVSC
        verify_dpdk_l3fwd_ntttcp_tcp(
            environment,
            log,
            variables,
            hugepage_size=HugePageSize.HUGE_1GB,
            cleanup_manager=self._dpdk_cleanup,
            pmd=pmd,
            result=result,
        )

    @TestCaseMetadata(
        description="""
            UIO basic functionality test.
            - Bind interface to uio_hv_generic
            - check that sysfs entry is created
            - unbind
            - check that the driver is unloaded.
            - rebind to original driver
        """,
        priority=2,
        maturity="preview",
        requirement=simple_requirement(
            min_nic_count=2,
            network_interface=Sriov(),
            unsupported_features=[Gpu, Infiniband],
            supported_features=[IsolatedResource],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_uio_binding(
        self, node: Node, log: Logger, variables: Dict[str, Any]
    ) -> None:
        lsmod = node.tools[Lsmod]
        modprobe = node.tools[Modprobe]
        nic = node.nics.get_secondary_nic()
        node.nics.get_nic_driver(nic.name)
        if nic.module_name == "hv_netvsc":
            enable_uio_hv_generic(node)

        original_driver = nic.driver_sysfs_path
        node.nics.unbind(nic)
        node.nics.bind(nic, UIO_HV_GENERIC_SYSFS_PATH)

        node.execute(
            "test -e /dev/uio0",
            shell=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                "/dev/uio0 did not exist after driver bind"
            ),
        )
        assert_that(lsmod.module_exists("uio_hv_generic", force_run=True)).described_as(
            "uio_hv_generic was not found after bind"
        ).is_true()

        node.nics.unbind(nic)
        node.nics.bind(nic, str(original_driver))
        nic.module_name = node.nics.get_nic_driver(nic.name)

        assert_that(nic.module_name).described_as(
            (
                "Driver after unbind/rebind was unexpected. "
                f"Expected hv_netvsc, found {nic.module_name}"
            )
        ).is_equal_to("hv_netvsc")

        modprobe.remove(["uio_hv_generic"])
        node.execute(
            "test -e /dev/uio0",
            shell=True,
            expected_exit_code=1,
            expected_exit_code_failure_message=(
                "/dev/uio0 still exists after driver unload"
            ),
        )

    def _force_dpdk_default_source(self, variables: Dict[str, Any]) -> None:
        if not variables.get("dpdk_source", None):
            variables["dpdk_source"] = DPDK_STABLE_GIT_REPO

    def after_case(self, log: Logger, **kwargs: Any) -> None:
        environment: Environment = kwargs.pop("environment")
        self._dpdk_cleanup.cleanup(environment)


def run_ovs_test(
    node: Node,
    log: Logger,
    variables: Dict[str, Any],
    pmd: Pmd,
    cleanup_manager: DpdkCleanupManager,
) -> None:
    if node.tools[Lscpu].get_architecture() == CpuArchitecture.ARM64:
        raise SkippedException("OVS test not supported on ARM64")

    test_nics = [node.nics.get_nic_by_subnet("10.0.1.0/24")]
    try:
        test_kit = initialize_node_resources(
            node,
            log,
            variables,
            pmd,
            HugePageSize.HUGE_2MB,
            cleanup_manager,
            test_nics=test_nics,
        )
    except (
        NotEnoughMemoryException,
        UnsupportedOperationException,
        UnsupportedDistroException,
    ) as err:
        raise SkippedException(err)
    test_nics = test_kit.test_nics
    # checkout OpenVirtualSwitch
    ovs: DpdkOvs = node.tools.create(DpdkOvs)

    # check for runbook variable to skip dpdk version check
    use_latest_ovs = variables.get("use_latest_ovs", False)
    # provide ovs build with DPDK tool info and build
    ovs.build_with_dpdk(test_kit.testpmd, use_latest_ovs=use_latest_ovs)
    # enable hugepages needed for dpdk EAL
    hugepages = node.tools[Hugepages]
    try:
        hugepages.init_hugepages(HugePageSize.HUGE_2MB)
    except (NotEnoughMemoryException, UnsupportedOperationException) as err:
        raise SkippedException(err)

    # run OVS tests, providing OVS with the NIC info needed for DPDK init
    cleanup_manager.register(node, ovs.stop_ovs)
    ovs.setup_ovs(test_nics, test_kit.testpmd)

    # validate if OVS was able to initialize DPDK
    node.execute(
        "ovs-vsctl get Open_vSwitch . dpdk_initialized",
        sudo=True,
        expected_exit_code=0,
        expected_exit_code_failure_message=(
            "OVS reported that DPDK EAL failed to initialize."
        ),
    )
