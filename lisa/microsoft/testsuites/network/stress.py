# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
from typing import Any, Optional, cast

from assertpy import assert_that
from microsoft.testsuites.network.common import (
    cleanup_iperf3,
    initialize_nic_info,
    skip_if_no_synthetic_nics,
    skip_if_pci_only_nics,
    sriov_basic_test,
    sriov_disable_enable,
    sriov_vf_connection_test,
)

from lisa import (
    Environment,
    Logger,
    RemoteNode,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    features,
    node_requirement,
    schema,
    simple_requirement,
)
from lisa.features import StartStop
from lisa.nic import NicInfo
from lisa.search_space import IntRange
from lisa.sut_orchestrator import AZURE, BAREMETAL
from lisa.tools import Cat, Ip, Iperf3


@TestSuiteMetadata(
    area="sriov",
    category="stress",
    description="""
    This test suite is used to verify accelerated network functionality under stress.
    """,
)
class Stress(TestSuite):
    @TestCaseMetadata(
        description="""
        This case is to check whether the network connectivity is lost after running
         iperf3 for 30 mins.

        Steps,
        1. Start iperf3 on server node.
        2. Start iperf3 for 30 minutes using the configured IP version.
        3. Do VF connection test.
        """,
        priority=4,
        timeout=3000,
        requirement=node_requirement(
            node=schema.NodeSpace(
                node_count=2,
                network_interface=features.Sriov(),
            )
        ),
    )
    def stress_sriov_iperf(self, environment: Environment) -> None:
        server_node = cast(RemoteNode, environment.nodes[0])
        client_node = cast(RemoteNode, environment.nodes[1])
        vm_nics = initialize_nic_info(environment)

        client_iperf3_log = "iperfResults.log"
        server_iperf3 = server_node.tools[Iperf3]
        # 1. Start iperf3 on server node.
        server_iperf3.run_as_server_async()

        # 2. Start iperf3 for 30 minutes on client node.
        client_internal_ipv4 = client_node.nics.get_internal_ipv4_address()
        client_nic_info_list = [
            x
            for _, x in vm_nics[client_node.name].items()
            if x.ip_addr and x.ip_addr == client_internal_ipv4
        ]
        assert_that(client_nic_info_list).described_as(
            "not found the primary network interface."
        ).is_not_empty()
        client_nic_info = client_nic_info_list[0]
        isinstance(client_nic_info, NicInfo)
        matched_server_nic_info: Optional[NicInfo] = None
        for _, server_nic_info in vm_nics[server_node.name].items():
            # Skip InfiniBand and NICs without IP addresses
            if not server_nic_info.ip_addr:
                continue
            if server_nic_info.is_infiniband:
                continue
            if (
                server_nic_info.ip_addr.rsplit(".", maxsplit=1)[0]
                == client_nic_info.ip_addr.rsplit(".", maxsplit=1)[0]
            ):
                matched_server_nic_info = server_nic_info
                break
        assert matched_server_nic_info, (
            "not found the server nic has the same subnet of"
            f" {client_nic_info.ip_addr}"
        )
        client_ip = client_nic_info.ip_addr
        server_ip = matched_server_nic_info.ip_addr
        ip_version = "4"
        is_ipv6_enabled = client_node.nics.is_internal_address_ipv6()
        if is_ipv6_enabled:
            client_ip = client_node.tools[Ip].get_global_ipv6_address(
                client_nic_info.name
            )
            server_ip = server_node.tools[Ip].get_global_ipv6_address(
                matched_server_nic_info.name
            )
            ip_version = "6"
        client_iperf3 = client_node.tools[Iperf3]
        client_iperf3.run_as_client(
            server_ip=server_ip,
            log_file=client_iperf3_log,
            run_time_seconds=1800,
            client_ip=client_ip,
            ip_version=ip_version,
        )
        client_cat = client_node.tools[Cat]
        iperf_log = client_cat.read(client_iperf3_log, sudo=True, force_run=True)
        assert_that(iperf_log).described_as(
            f"iperf client run failed on client node, {iperf_log}"
        ).does_not_contain("error")

        # 3. Do VF connection test.
        sriov_vf_connection_test(environment, vm_nics)

    @TestCaseMetadata(
        description="""
        This case verify VM works well after disable and enable accelerated network in
         network interface through sdk under stress.

        It is a regression test case to check the bug
         https://git.launchpad.net/~canonical-kernel/ubuntu/+source/linux-azure/+git/
         bionic/commit/id=16a3c750a78d8, which misses the second hunk of the upstream
         patch https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/
         commit/?id=877b911a5ba0. Details please check https://bugs.launchpad.net/
         ubuntu/+source/linux-azure/+bug/1965618

        Steps,
        1. Do the basic sriov check.
        2. Set enable_accelerated_networking as False to disable sriov.
        3. Set enable_accelerated_networking as True to enable sriov.
        4. Do the basic sriov check.
        5. Do step 2 ~ step 4 for 25 times.
        """,
        priority=3,
        timeout=4500,
        requirement=simple_requirement(
            min_core_count=4,
            network_interface=features.Sriov(),
            supported_platform_type=[AZURE],
        ),
    )
    def stress_sriov_disable_enable(self, environment: Environment) -> None:
        skip_if_pci_only_nics(environment)

        sriov_disable_enable(environment, times=50)

    @TestCaseMetadata(
        description="""
        This case verify VM works well when provisioning with max sriov nics.

        Steps,
        1. Provision VM with max network interfaces with enabling accelerated network.
        2. Do the basic sriov testing.
        3. Reboot VM from guest.
        4. Do the basic sriov testing.
        5. Repeat step 3 and 4 for 10 times.
        """,
        priority=2,
        requirement=simple_requirement(
            network_interface=schema.NetworkInterfaceOptionSettings(
                nic_count=IntRange(min=2, choose_max_value=True),
                data_path=schema.NetworkDataPath.Sriov,
            ),
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def stress_sriov_with_max_nics_reboot(self, environment: Environment) -> None:
        initialize_nic_info(environment)
        sriov_basic_test(environment)
        for _ in range(10):  # repeat reboot cycles to stress NIC stability
            for node in environment.nodes.list():
                node.reboot()
            initialize_nic_info(environment)
            sriov_basic_test(environment)

    @TestCaseMetadata(
        description="""
        This case verify VM works well when provisioning with max sriov nics.

        Steps,
        1. Provision VM with max network interfaces with enabling accelerated network.
        2. Do the basic sriov testing.
        3. Reboot VM from API.
        4. Do the basic sriov testing.
        5. Repeat step 3 and 4 for 10 times.
        """,
        priority=2,
        requirement=simple_requirement(
            network_interface=schema.NetworkInterfaceOptionSettings(
                nic_count=IntRange(min=2, choose_max_value=True),
                data_path=schema.NetworkDataPath.Sriov,
            ),
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def stress_sriov_with_max_nics_reboot_from_platform(
        self, environment: Environment
    ) -> None:
        initialize_nic_info(environment)
        sriov_basic_test(environment)
        for _ in range(10):  # repeat platform restart cycles to stress NIC stability
            for node in environment.nodes.list():
                start_stop = node.features[StartStop]
                start_stop.restart()
            initialize_nic_info(environment)
            sriov_basic_test(environment)

    @TestCaseMetadata(
        description="""
        This case verify VM works well when provisioning with max sriov nics.

        Steps,
        1. Provision VM with max network interfaces with enabling accelerated network.
        2. Do the basic sriov testing.
        3. Stop and Start VM from API.
        4. Do the basic sriov testing.
        5. Repeat step 3 and 4 for 10 times.
        """,
        priority=2,
        # Ten stop/start cycles with max NICs can exceed the default one-hour limit.
        timeout=7200,
        requirement=simple_requirement(
            network_interface=schema.NetworkInterfaceOptionSettings(
                nic_count=IntRange(min=2, choose_max_value=True),
                data_path=schema.NetworkDataPath.Sriov,
            ),
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def stress_sriov_with_max_nics_stop_start_from_platform(
        self, environment: Environment
    ) -> None:
        initialize_nic_info(environment)
        sriov_basic_test(environment)
        for _ in range(10):  # repeat platform stop/start cycles to stress NIC stability
            for node in environment.nodes.list():
                start_stop = node.features[StartStop]
                start_stop.stop()
                start_stop.start()
            initialize_nic_info(environment)
            sriov_basic_test(environment)

    def after_case(self, log: Logger, **kwargs: Any) -> None:
        environment: Environment = kwargs.pop("environment")
        cleanup_iperf3(environment)


@TestSuiteMetadata(
    area="synthetic",
    category="stress",
    description="""
    This test suite is used to verify synthetic network functionality under stress.
    """,
)
class StressSynthetic(TestSuite):
    @TestCaseMetadata(
        description="""
        This case verify VM works well when provisioning with max synthetic nics.

        Steps,
        1. Provision VM with max network interfaces with synthetic network.
        2. Check each nic has an ip address.
        3. Reboot VM from guest, allowing up to 600 seconds per reboot.
        4. Check each nic has an ip address.
        5. Repeat step 3 and 4 for 10 times.
        """,
        priority=2,
        # Each of the 10 reboot cycles can take several minutes on large VMs
        # (e.g. GB200-class SKUs), so the default 3600s timeout is insufficient.
        timeout=7200,
        requirement=simple_requirement(
            network_interface=schema.NetworkInterfaceOptionSettings(
                nic_count=IntRange(min=2, choose_max_value=True),
                data_path=schema.NetworkDataPath.Synthetic,
            ),
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def stress_synthetic_provision_with_max_nics_reboot(
        self, environment: Environment
    ) -> None:
        # Skip test if no synthetic NICs are available on any node
        for node in environment.nodes.list():
            skip_if_no_synthetic_nics(node)

        initialize_nic_info(environment, is_sriov=False)
        for _ in range(10):  # repeat reboot cycles to stress NIC stability
            for node in environment.nodes.list():
                node.reboot(time_out=600)
            initialize_nic_info(environment, is_sriov=False)

    @TestCaseMetadata(
        description="""
        This case verify VM works well when provisioning with max synthetic nics.

        Steps,
        1. Provision VM with max network interfaces with synthetic network.
        2. Check each nic has an ip address.
        3. Reboot VM from API.
        4. Check each nic has an ip address.
        5. Repeat step 3 and 4 for 10 times.
        """,
        priority=2,
        # Each of the 10 restart cycles can take close to 10 minutes on very large
        # VMs with many NICs, so allow up to 3 hours for all cycles to complete.
        timeout=10800,
        requirement=simple_requirement(
            network_interface=schema.NetworkInterfaceOptionSettings(
                nic_count=IntRange(min=2, choose_max_value=True),
                data_path=schema.NetworkDataPath.Synthetic,
            ),
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def stress_synthetic_with_max_nics_reboot_from_platform(
        self, environment: Environment
    ) -> None:
        # Skip test if no synthetic NICs are available on any node
        for node in environment.nodes.list():
            skip_if_no_synthetic_nics(node)

        initialize_nic_info(environment, is_sriov=False)
        for _ in range(10):  # repeat platform restart cycles to stress NIC stability
            for node in environment.nodes.list():
                start_stop = node.features[StartStop]
                start_stop.restart()
            initialize_nic_info(environment, is_sriov=False)

    @TestCaseMetadata(
        description="""
        This case verify VM works well when provisioning with max synthetic nics.

        Steps,
        1. Provision VM with max network interfaces with synthetic network.
        2. Check each nic has an ip address.
        3. Stop and Start VM from API.
        4. Check each nic has an ip address.
        5. Repeat step 3 and 4 for 10 times.
        """,
        priority=2,
        # Each of the 10 stop/start cycles can take more than 10 minutes on very
        # large VMs with many NICs, so allow up to 3 hours for all cycles.
        timeout=10800,
        requirement=simple_requirement(
            network_interface=schema.NetworkInterfaceOptionSettings(
                nic_count=IntRange(min=2, choose_max_value=True),
                data_path=schema.NetworkDataPath.Synthetic,
            ),
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def stress_synthetic_with_max_nics_stop_start_from_platform(
        self, environment: Environment
    ) -> None:
        # Skip test if no synthetic NICs are available on any node
        for node in environment.nodes.list():
            skip_if_no_synthetic_nics(node)

        initialize_nic_info(environment, is_sriov=False)
        for _ in range(10):  # repeat platform stop/start cycles to stress NIC stability
            for node in environment.nodes.list():
                start_stop = node.features[StartStop]
                start_stop.stop()
                start_stop.start()
            initialize_nic_info(environment, is_sriov=False)
