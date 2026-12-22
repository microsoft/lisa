# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
import json
import re
from functools import partial
from shlex import quote
from sys import exc_info
from typing import Any, Dict, List, Tuple, cast
from uuid import uuid4

from assertpy import assert_that
from microsoft.testsuites.network.common import initialize_nic_info
from microsoft.testsuites.xdp.common import get_dropped_count, get_xdpdump
from microsoft.testsuites.xdp.xdpdump import BuildType, XdpDump
from microsoft.testsuites.xdp.xdptools import XdpTool

from lisa import (
    Environment,
    LisaException,
    Logger,
    Node,
    RemoteNode,
    SkippedException,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    UnsupportedDistroException,
    simple_requirement,
)
from lisa.executable import ExecutableResult
from lisa.features import NetworkInterface, Sriov, Synthetic
from lisa.nic import NicInfo
from lisa.operating_system import BSD, Linux, Windows
from lisa.sut_orchestrator import BAREMETAL
from lisa.tools import Cat, Dmesg, Ethtool, Firewall, Ip, Kill, Ping, TcpDump
from lisa.tools.ping import INTERNET_PING_ADDRESS
from lisa.util import UnsupportedOperationException, check_till_timeout, get_matched_str
from lisa.util.constants import SIGINT


@TestSuiteMetadata(
    area="xdp",
    category="functional",
    description="""
    This test suite is to validate XDP functionality.
    """,
    requirement=simple_requirement(supported_os=[Linux]),
)
class XdpFunctional(TestSuite):
    XDP_INJECTED_FRAMES = 100  # Stable sample size for the percentage threshold.
    XDP_MINIMUM_TRANSMIT_PERCENT = 90  # Tolerate transient VM packet loss.
    XDP_FRAME_INTERVAL_SECONDS = 0.01  # Avoid saturating virtual NIC queues.
    XDP_PROCESS_STOP_TIMEOUT = 10  # Allow the XDP program to unload after SIGINT.
    _XDP_XMIT_TOTAL_COUNTER = "tx_xdp_xmit"
    _XDP_XMIT_QUEUE_COUNTER_PATTERN = re.compile(r"^tx_?\d+_xdp_xmit$")
    # sample output:
    # 2458.952901 IP 20.83.220.172:unloading xdp program...
    # unloading xdp program...
    _UNLOAD_XDP_STR_PATTERN = re.compile("unloading xdp program...")

    def before_case(self, log: Logger, **kwargs: Any) -> None:
        node: Node = kwargs["node"]
        environment: Environment = kwargs.pop("environment")
        # Defense-in-depth: catches custom VHD/SIG images whose OS detection
        # may misclassify the node and bypass the supported_os gate.
        if isinstance(node.os, BSD) or isinstance(node.os, Windows):
            raise SkippedException(f"XDP is not supported in {node.os.name} yet.")

        for node in environment.nodes.list():
            node.tools[Firewall].stop()

    @TestCaseMetadata(
        description="""
        It validates the basic functionality of XDP. It runs multiple times to
        test the load/unload. It includes below steps,

        1. Check current image supports XDP or not.
        2. Install and validate xdpdump.
        """,
        priority=1,
    )
    def verify_xdp_basic(self, node: Node) -> None:
        for _ in range(3):
            xdpdump = get_xdpdump(node)
            output = xdpdump.test_by_ping()

            self._verify_xdpdump_result(output)

    @TestCaseMetadata(
        description="""
        It validates the XDP works with Synthetic network when SRIOV is
        disabled.

        1. Test in SRIOV mode.
        2. Disable the SRIOV.
        3. Test in Synthetic mode.
        """,
        priority=2,
        requirement=simple_requirement(
            min_count=2,
            network_interface=Sriov(),
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_xdp_sriov_failsafe(self, environment: Environment) -> None:
        xdp_node = environment.nodes[0]
        xdpdump = get_xdpdump(xdp_node)

        remote_address = self._get_ping_address(environment)

        # test in SRIOV mode.
        output = xdpdump.test_by_ping(
            xdp_node.nics.default_nic, remote_address=remote_address
        )
        self._verify_xdpdump_result(output)

        try:
            # disable SRIOV
            network = xdp_node.features[NetworkInterface]
            assert_that(network.is_enabled_sriov()).described_as(
                "SRIOV must be enabled when start the test."
            ).is_true()
            network.switch_sriov(False)

            # test in synthetic mode
            output = xdpdump.test_by_ping(
                xdp_node.nics.default_nic, remote_address=remote_address
            )
            self._verify_xdpdump_result(output)
        finally:
            # enable SRIOV back to recover environment
            network.switch_sriov(True)

    @TestCaseMetadata(
        description="""
        It validates the XDP works with Synthetic network.

        The test step is the same as verify_xdp_basic, but it run once only.
        """,
        priority=2,
        requirement=simple_requirement(
            network_interface=Synthetic(),
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_xdp_synthetic(self, node: Node) -> None:
        xdpdump = get_xdpdump(node)
        output = xdpdump.test_by_ping()

        self._verify_xdpdump_result(output)

    @TestCaseMetadata(
        description="""
        It validates XDP with multiple nics.

        1. Check current image supports XDP or not.
        2. Install and validate xdpdump.
        """,
        priority=3,
        requirement=simple_requirement(min_nic_count=3),
    )
    def verify_xdp_multiple_nics(self, node: Node) -> None:
        xdpdump = get_xdpdump(node)
        for i in range(3):
            nic_info = node.nics.get_nic_by_index(i)
            output = xdpdump.test_by_ping(nic_name=nic_info.name)

            self._verify_xdpdump_result(output)

    @TestCaseMetadata(
        description="""
        This case verifies that an SR-IOV VF driver transmits frames redirected
        to it by an XDP program attached to a second SR-IOV VF.

        Steps,
        1. Get two SR-IOV VFs on the device under test and verify the target VF
           exposes XDP transmit counters.
        2. Verify a second VM can reach the device under test's secondary NIC.
        3. Attach an XDP program to the secondary VF that redirects every ICMP
           frame it receives to the primary VF.
        4. Record the primary VF's XDP transmit counters immediately before
           sending controlled traffic from the second VM.
        5. Verify the counters advance by at least 90 percent of the injected
           frames.
        6. Detach the XDP program.
        """,
        priority=2,
        maturity="preview",
        timeout=1800,  # Allow dependency installation and XDP source compilation.
        requirement=simple_requirement(
            min_nic_count=2,
            min_count=2,
            network_interface=Sriov(),
            unsupported_platform_type=[BAREMETAL],
        ),
        tags=["ai-generated"],
    )
    def verify_xdp_redirect_to_vf(self, environment: Environment, log: Logger) -> None:
        sender_node = cast(RemoteNode, environment.nodes[0])
        dut_node = cast(RemoteNode, environment.nodes[1])
        initialize_nic_info(environment, is_sriov=False)
        for node in (sender_node, dut_node):
            if len(node.nics.get_nic_names()) < 2:
                raise SkippedException(
                    f"{node.name} has fewer than two NICs. Provision both VMs "
                    "with two SR-IOV NICs before running this preview test."
                )

        sender_nic = sender_node.nics.get_secondary_nic()
        ingress_nic = dut_node.nics.get_secondary_nic()
        target_nic = dut_node.nics.get_primary_nic()
        for role, nic in (
            ("sender", sender_nic),
            ("XDP ingress", ingress_nic),
            ("XDP redirect target", target_nic),
        ):
            if (
                nic.is_infiniband
                or not nic.pci_device_name
                or (role != "XDP redirect target" and not nic.ip_addr)
            ):
                raise SkippedException(
                    f"The {role} NIC is missing an IPv4 address or paired SR-IOV VF. "
                    "Provision both VMs with two SR-IOV NICs before running this "
                    "preview test."
                )

        ethtool = dut_node.tools[Ethtool]
        target_vf = target_nic.pci_device_name
        try:
            available_counters = self._get_xdp_xmit_counters(ethtool, target_vf)
        except UnsupportedOperationException as identifier:
            raise SkippedException(identifier) from identifier
        if not available_counters:
            raise SkippedException(
                f"{target_vf} exposes no XDP transmit counter, so redirected "
                "frames cannot be observed. Verify that the VF driver accounts "
                "frames transmitted for XDP."
            )
        log.debug(f"{target_vf} XDP transmit counters: {sorted(available_counters)}")

        assert_that(
            sender_node.tools[Ping].ping(
                target=ingress_nic.ip_addr,
                nic_name=sender_nic.name,
                count=1,
            )
        ).described_as(
            f"{sender_nic.name} on {sender_node.name} must reach "
            f"{ingress_nic.name} on {dut_node.name} before XDP is attached."
        ).is_true()

        ifindex_path = dut_node.get_pure_path(f"/sys/class/net/{target_vf}/ifindex")
        target_ifindex = int(
            dut_node.tools[Cat]
            .read(dut_node.get_str_path(ifindex_path), force_run=True)
            .strip()
        )
        log.info(
            f"Redirecting ICMP frames received on {ingress_nic.pci_device_name} "
            f"to {target_vf}, interface index {target_ifindex}."
        )
        xdpdump = get_xdpdump(dut_node)
        target_gro_lro_settings = ethtool.get_device_gro_lro_settings(
            target_vf, force_run=True
        )
        try:
            dut_node.mark_dirty()
            if target_gro_lro_settings.lro_setting:
                # mlx5 disables XDP transmit while LRO packet merging is active.
                ethtool.change_device_gro_lro_settings(
                    target_vf,
                    gro_setting=target_gro_lro_settings.gro_setting,
                    lro_setting=False,
                )
            xdpdump.make_on_redirect_role(target_ifindex)
            xdpdump_process = xdpdump.start_async(
                nic_name=ingress_nic.pci_device_name,
                timeout=0,  # Keep XDP attached until bounded SIGINT cleanup.
            )
            try:
                baseline = self._get_xdp_xmit_counters(ethtool, target_vf)
                self._inject_xdp_frames(
                    sender_node, sender_nic.name, ingress_nic.ip_addr, log
                )
                self._verify_xdp_xmit_advanced(ethtool, target_vf, baseline, log)
            finally:
                try:
                    dut_node.tools[Kill].by_name(
                        "xdpdump", signum=SIGINT, ignore_not_exist=True
                    )
                finally:
                    xdpdump.wait_result(
                        nic_name=ingress_nic.pci_device_name,
                        process=xdpdump_process,
                        timeout=self.XDP_PROCESS_STOP_TIMEOUT,
                    )
        finally:
            current_gro_lro_settings = ethtool.get_device_gro_lro_settings(
                target_vf, force_run=True
            )
            if (
                current_gro_lro_settings.lro_setting
                != target_gro_lro_settings.lro_setting
            ):
                ethtool.change_device_gro_lro_settings(
                    target_vf,
                    gro_setting=target_gro_lro_settings.gro_setting,
                    lro_setting=target_gro_lro_settings.lro_setting,
                )

    @TestCaseMetadata(
        description="""
        It validates the XDP with action DROP.

        1. start tcpdump with icmp filter.
        2. start xdpdump.
        3. run ping 5 times.
        4. check tcpdump with 5 packets.
        """,
        priority=2,
        requirement=simple_requirement(
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_xdp_action_drop(
        self, environment: Environment, case_name: str, log: Logger
    ) -> None:
        # expect no response from the ping source side.
        captured_node = environment.nodes[0]
        default_nic = captured_node.nics.get_primary_nic()
        original_count = get_dropped_count(
            node=captured_node,
            nic=default_nic,
            previous_count=0,
            log=log,
        )
        self._test_with_build_type(
            environment=environment,
            captured_node=captured_node,
            case_name=case_name,
            build_type=BuildType.ACTION_DROP,
            expected_tcp_packet_count=5,
            failure_message="DROP mode must have and only have sent packets "
            "at the send side.",
            expected_ping_success=False,
        )
        drop_count = get_dropped_count(
            node=captured_node,
            nic=default_nic,
            previous_count=original_count,
            log=log,
        )
        assert_that(drop_count).described_as(
            "the source side should have 5 dropped packets."
        ).is_equal_to(5)

        # expect no packet from the ping target side
        captured_node = environment.nodes[1]
        default_nic = captured_node.nics.get_primary_nic()
        original_count = get_dropped_count(
            node=captured_node,
            nic=default_nic,
            previous_count=0,
            log=log,
        )
        self._test_with_build_type(
            environment=environment,
            captured_node=captured_node,
            case_name=case_name,
            build_type=BuildType.ACTION_DROP,
            expected_tcp_packet_count=0,
            failure_message="DROP mode must have no packet at target side.",
            expected_ping_success=False,
        )
        drop_count = get_dropped_count(
            node=captured_node,
            nic=default_nic,
            previous_count=original_count,
            log=log,
        )
        assert_that(drop_count).described_as(
            "the target side should have 5 dropped packets."
        ).is_equal_to(5)

    @TestCaseMetadata(
        description="""
        It validates the XDP with action TX.

        1. start tcpdump with icmp filter.
        2. start xdpdump.
        3. run ping 5 times.
        4. check tcpdump with 5 packets, because the icmp is replied in xdp
           level.
        """,
        priority=2,
        requirement=simple_requirement(
            min_count=2,
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_xdp_action_tx(self, environment: Environment, case_name: str) -> None:
        # tx has response packet from ping source side
        self._test_with_build_type(
            environment=environment,
            captured_node=environment.nodes[0],
            case_name=case_name,
            build_type=BuildType.ACTION_TX,
            expected_tcp_packet_count=10,
            failure_message="TX mode should receive response from ping source side.",
            expected_ping_success=True,
        )
        # tx has no packet from target side
        self._test_with_build_type(
            environment=environment,
            captured_node=environment.nodes[1],
            case_name=case_name,
            build_type=BuildType.ACTION_TX,
            expected_tcp_packet_count=0,
            failure_message="TX mode shouldn't capture any packets "
            "from the ping target node in tcp dump.",
            expected_ping_success=True,
        )

    @TestCaseMetadata(
        description="""
        It validates the XDP with action ABORT.

        1. start tcpdump with icmp filter.
        2. start xdpdump.
        3. run ping 5 times.
        4. check tcpdump with 5 packets.
        """,
        priority=3,
        requirement=simple_requirement(min_count=2),
    )
    def verify_xdp_action_aborted(
        self, environment: Environment, case_name: str
    ) -> None:
        # expect no response from the ping source side.
        self._test_with_build_type(
            environment=environment,
            captured_node=environment.nodes[0],
            case_name=case_name,
            build_type=BuildType.ACTION_ABORTED,
            expected_tcp_packet_count=5,
            failure_message="DROP mode must have and only have sent packets "
            "at the send side.",
            expected_ping_success=False,
        )
        # expect no packet from the ping target side
        self._test_with_build_type(
            environment=environment,
            captured_node=environment.nodes[1],
            case_name=case_name,
            build_type=BuildType.ACTION_ABORTED,
            expected_tcp_packet_count=0,
            failure_message="ABORT mode must have no packet at target side.",
            expected_ping_success=False,
        )

    @TestCaseMetadata(
        description=(
            "1. Verify connectivity between the secondary interfaces.\n"
            "2. Attach ACTION_ABORTED in native mode and observe a matching "
            "abort event during the probe window.\n"
            "3. Verify detachment and remove the private trace instance.\n"
            "This test is generated by the lisa_test_writer prompt."
        ),
        priority=3,
        maturity="preview",
        timeout=1800,
        use_new_environment=True,
        requirement=simple_requirement(
            min_count=2,
            min_nic_count=2,
            network_interface=Sriov(),
            supported_os=[Linux],
        ),
        tags=["ai-generated"],
    )
    def verify_xdp_sriov_action_aborted(self, environment: Environment) -> None:
        peer, receiver = environment.nodes[0], environment.nodes[1]
        secondary = []
        for node in (peer, receiver):
            node.nics.reload()
            if len(node.nics.get_nic_names()) < 2:
                raise SkippedException(f"{node.name} needs a secondary SR-IOV NIC.")
            nic = node.nics.get_secondary_nic()
            if nic.is_infiniband or not nic.pci_device_name or not nic.ip_addr:
                raise SkippedException(
                    f"{node.name} needs a secondary Ethernet NIC with a VF and IPv4."
                )
            secondary.append(nic)
        peer_nic, receiver_nic = secondary
        vf = receiver_nic.pci_device_name
        ip = receiver.tools[Ip]
        ifindex = self._abort_vf_ifindex(receiver, receiver_nic)
        run = partial(
            receiver.execute, shell=True, sudo=True, timeout=10, expected_exit_code=0
        )
        root = run(
            "for d in /sys/kernel/tracing /sys/kernel/debug/tracing; do "
            "[ -d $d/instances ] && [ -d $d/events/xdp/xdp_exception ] "
            "&& echo $d && break; done; true"
        ).stdout.strip()
        if not root:
            raise SkippedException(
                "No mounted tracefs with xdp_exception and instances."
            )

        ping = peer.tools[Ping]
        ping_args = (
            f"-4 -n -c 3 -i 0.2 -s 16 -w 5 -I {quote(peer_nic.name)} "
            f"{quote(receiver_nic.ip_addr)}"
        )
        ping.run(ping_args, sudo=True, force_run=True, timeout=8, expected_exit_code=0)

        xdpdump = get_xdpdump(receiver)
        xdpdump.make_by_build_type(build_type=BuildType.ACTION_ABORTED)
        ethtool = receiver.tools[Ethtool]
        offloads = ethtool.get_device_gro_lro_settings(vf, force_run=True)
        trace = receiver.get_pure_path(f"{root}/instances/lisa-xdp-{uuid4().hex}")
        trace_path = quote(str(trace))
        if any(self._abort_xdp_state(ip, vf)):
            raise SkippedException(f"{vf} acquired an XDP program before the probe.")
        receiver.mark_dirty()
        run(f"mkdir {trace_path}")
        try:
            run(f"echo 0 > {trace_path}/tracing_on")
            process = xdpdump.start_async(
                nic_name=vf,
                timeout=0,  # Keep XDP attached until bounded SIGINT cleanup.
            )
            try:
                check_till_timeout(
                    lambda: not process.is_running()
                    or any(self._abort_xdp_state(ip, vf)),
                    f"waiting for XdpDump to attach to {vf}",
                    timeout=8,
                )
                mode, program_id = self._abort_xdp_state(ip, vf)
                if mode != 1 or not program_id or not process.is_running():
                    raise LisaException(f"No live native XDP program on {vf}.")
                event = f"{trace_path}/events/xdp/xdp_exception"
                event_filter = (
                    f"ifindex == {ifindex} && prog_id == {program_id} && act == 0"
                )
                run(
                    f"echo {quote(event_filter)} > {event}/filter && "
                    f"echo 1 > {event}/enable && echo 1 > {trace_path}/tracing_on"
                )
                probe = ping.run(ping_args, sudo=True, force_run=True, timeout=8)
                post_probe_state = self._abort_xdp_state(ip, vf)
                loader_running = process.is_running()
                output = run(
                    f"echo 0 > {trace_path}/tracing_on && cat {trace_path}/trace"
                ).stdout
                diagnostic = (
                    f"ICMP probe exit {probe.exit_code}:\n"
                    f"{probe.stdout}\n{probe.stderr}\nFiltered trace:\n{output}"
                )
                assert_that(probe.is_timeout, diagnostic).is_false()
                probe.assert_exit_code(1, diagnostic)
                assert_that(
                    re.search(r"\b0 received\b", probe.stdout), diagnostic
                ).is_not_none()
                assert_that(
                    loader_running and post_probe_state == (1, program_id),
                    f"Native XDP program {program_id} was not live on {vf} "
                    f"after the probe: {post_probe_state}\n{diagnostic}",
                ).is_true()
                assert_that(output, diagnostic).contains("xdp_exception:")
            finally:
                try:
                    receiver.tools[Kill].by_name(
                        "xdpdump", signum=SIGINT, ignore_not_exist=True
                    )
                finally:
                    loader_result = xdpdump.wait_result(
                        nic_name=vf,
                        process=process,
                        timeout=self.XDP_PROCESS_STOP_TIMEOUT,
                    )
        finally:
            run(f"rmdir {trace_path}")
        assert_that(loader_result.is_timeout, "XdpDump cleanup timed out").is_false()
        loader_result.assert_exit_code(0, include_output=True)
        self._verify_xdpdump_result(loader_result.stdout)
        assert_that(
            self._abort_xdp_state(ip, vf), f"XDP is still attached to {vf}"
        ).is_equal_to((0, 0))
        restored = ethtool.get_device_gro_lro_settings(vf, force_run=True)
        assert_that(
            (restored.gro_setting, restored.lro_setting),
            f"XdpDump did not restore GRO/LRO on {vf}",
        ).is_equal_to((offloads.gro_setting, offloads.lro_setting))
        receiver.log.info("Observed a matching abort event during the probe window.")

    def _abort_vf_ifindex(self, receiver: Node, nic: NicInfo) -> int:
        vf = nic.pci_device_name
        primary = receiver.nics.get_primary_nic()
        protected = {receiver.nics.default_nic, primary.name, primary.pci_device_name}
        if {nic.name, vf} & protected:
            raise SkippedException(f"{vf} or {nic.name} is a management interface.")
        if receiver.tools[Ethtool].get_device_driver(vf).strip() != "mana":
            raise SkippedException(f"{vf} is not a MANA VF.")
        ip = receiver.tools[Ip]
        synthetic, lower = (
            json.loads(
                ip.run(
                    f"-details -json address show dev {quote(device)}",
                    force_run=True,
                    timeout=10,
                    expected_exit_code=0,
                ).stdout
            )[0]
            for device in (nic.name, vf)
        )
        if lower.get("master") != nic.name or "UP" not in lower["flags"]:
            raise SkippedException(f"{vf} must be up and paired with {nic.name}.")
        if isinstance(receiver, RemoteNode):
            ssh = receiver.execute(
                'printf "%s" "$SSH_CONNECTION"',
                shell=True,
                timeout=10,
                expected_exit_code=0,
            ).stdout.split()
            if len(ssh) != 4:
                raise SkippedException("Cannot identify the receiver's SSH path.")
            route = ip.run(
                f"-json route get {quote(ssh[0])} from {quote(ssh[2])}",
                force_run=True,
                timeout=10,
                expected_exit_code=0,
            )
            local_addresses = {
                address["local"]
                for link in (synthetic, lower)
                for address in link["addr_info"]
            }
            if ssh[2] in local_addresses or json.loads(route.stdout)[0]["dev"] in (
                nic.name,
                vf,
            ):
                raise SkippedException(f"{vf} or {nic.name} carries receiver SSH.")
        return int(lower["ifindex"])

    def _abort_xdp_state(self, ip: Ip, vf: str) -> Tuple[int, int]:
        link = ip.run(
            f"-json link show dev {quote(vf)}",
            force_run=True,
            timeout=10,
            expected_exit_code=0,
        )
        xdp = json.loads(link.stdout)[0].get("xdp", {})
        return int(xdp.get("mode", 0)), int(xdp.get("prog", {}).get("id", 0))

    @TestCaseMetadata(
        description="""
        It validates XDP with different MTU

        1. Check current image supports XDP or not.
        2. change MTU to 1500, 2000, 3506 to test XDP.
        """,
        priority=3,
        requirement=simple_requirement(min_count=2),
    )
    def verify_xdp_with_different_mtu(self, environment: Environment) -> None:
        xdp_node = environment.nodes[0]
        remote_node = environment.nodes[1]
        xdpdump = get_xdpdump(xdp_node)
        remote_address = self._get_ping_address(environment)
        tested_mtu: List[int] = [1500, 2000, 3506]

        xdp_node_nic_name = xdp_node.nics.default_nic
        remote_nic_name = remote_node.nics.default_nic

        xdp_node_ip = xdp_node.tools[Ip]
        remote_ip = remote_node.tools[Ip]

        original_xdp_node_mtu = xdp_node_ip.get_mtu(xdp_node_nic_name)
        original_remote_mtu = remote_ip.get_mtu(remote_nic_name)

        try:
            for mtu in tested_mtu:
                xdp_node_ip.set_mtu(xdp_node_nic_name, mtu)
                remote_ip.set_mtu(remote_nic_name, mtu)

                # tested mtu equals (ping mtu - IP headr (20) - ICMP header (8))
                xdpdump.test_by_ping(
                    xdp_node_nic_name,
                    remote_address=remote_address,
                    ping_package_size=mtu - 28,
                )
        finally:
            xdp_node_ip.set_mtu(xdp_node_nic_name, original_xdp_node_mtu)
            remote_ip.set_mtu(remote_nic_name, original_remote_mtu)

    @TestCaseMetadata(
        description=(
            "1. Reserve a secondary SR-IOV VF exclusively for this test.\n"
            "2. Verify native XDP attaches at MTU 1500, then detach it.\n"
            "3. Probe the VF's maximum MTU and verify an MTU-specific rejection.\n"
            "This test is generated by the lisa_test_writer prompt."
        ),
        priority=3,
        maturity="preview",
        timeout=1800,  # Allow XDP dependency installation and source compilation.
        use_new_environment=True,
        requirement=simple_requirement(
            min_nic_count=2, network_interface=Sriov(), supported_os=[Linux]
        ),
        tags=["ai-generated"],
    )
    def verify_xdp_sriov_mtu_rejection(self, node: Node) -> None:
        node.nics.reload()
        if len(node.nics.get_nic_names()) < 2:
            raise SkippedException("Two NICs are required for the XDP MTU probe.")
        nic = node.nics.get_secondary_nic()
        vf = nic.pci_device_name
        primary = node.nics.get_primary_nic()
        protected = {node.nics.default_nic, primary.name, primary.pci_device_name}
        if nic.is_infiniband or not vf or {nic.name, vf} & protected:
            raise SkippedException(
                "A non-management secondary Ethernet VF is required."
            )

        ip = node.tools[Ip]
        details = ip.run(f"-details -json link show dev {quote(vf)}", force_run=True)
        if details.is_timeout or details.exit_code != 0:
            raise SkippedException(
                f"Cannot query VF link details for {vf} "
                f"(exit {details.exit_code}, timed out: {details.is_timeout}): "
                f"{details.stdout}\n{details.stderr}"
            )
        link = json.loads(details.stdout)[0]
        if link.get("master") != nic.name or "UP" not in link["flags"]:
            raise SkippedException(f"{vf} must be up and paired with {nic.name}.")
        if isinstance(node, RemoteNode):
            ssh = node.execute(
                'printf "%s" "$SSH_CONNECTION"', shell=True, expected_exit_code=0
            ).stdout.split()
            if len(ssh) != 4:
                raise SkippedException("Cannot identify the guest's SSH return path.")
            route = ip.run(
                f"-json route get {quote(ssh[0])} from {quote(ssh[2])}",
                force_run=True,
                expected_exit_code=0,
            )
            addresses = ip.run(
                "-json address show", force_run=True, expected_exit_code=0
            )
            local_addresses = {
                address["local"]
                for device in json.loads(addresses.stdout)
                if device["ifname"] in (nic.name, vf)
                for address in device.get("addr_info", [])
            }
            if ssh[2] in local_addresses or json.loads(route.stdout)[0]["dev"] in (
                nic.name,
                vf,
            ):
                raise SkippedException(
                    f"{vf} or its synthetic NIC carries SSH traffic."
                )
        if self._vf_xdp_state(ip, vf).get("mode", 0):
            raise SkippedException(f"{vf} already has an XDP program.")
        max_mtu = link.get("max_mtu")
        if not isinstance(max_mtu, int) or max_mtu <= 1500:
            raise SkippedException(f"{vf} does not advertise an MTU above 1500.")

        ethtool = node.tools[Ethtool]
        driver = ethtool.get_device_driver(vf).strip()
        if driver not in ("mana", "mlx5_core"):
            raise SkippedException(f"No qualified XDP MTU diagnostic for {driver}.")
        if (
            driver == "mlx5_core"
            and "rx-gro-hw"
            in ethtool.get_device_enabled_features(vf, force_run=True).enabled_features
        ):
            raise SkippedException(f"{vf} requires HW-GRO disabled for native XDP.")
        original_mtu = ip.get_mtu(vf)
        offloads = ethtool.get_device_gro_lro_settings(vf, force_run=True)
        xdpdump = get_xdpdump(node)
        xdpdump.make_by_build_type()
        dmesg = node.tools[Dmesg]
        node.mark_dirty()

        try:
            ip.set_mtu(vf, 1500)
            attached, result = self._probe_native_xdp(xdpdump, ip, vf)
            assert_that(
                attached, f"Native XDP did not attach at MTU 1500: {result}"
            ).is_true()

            ip.set_mtu(vf, max_mtu)
            before = set(dmesg.get_output(force_run=True).splitlines())
            attached, result = self._probe_native_xdp(xdpdump, ip, vf)
            if attached:
                raise SkippedException(f"Native XDP works on {vf} at MTU {max_mtu}.")
            output = f"{result.stdout}\n{result.stderr}"
            assert_that(
                not result.is_timeout and result.exit_code not in (0, 124),
                f"Expected an attach failure, got exit {result.exit_code}: {output}",
            ).is_true()
            assert_that(output.splitlines()).contains("error setting fd onto xdp")

            vf_prefix = f" {vf}: "
            fresh = [
                line.split(vf_prefix, 1)[1]
                for line in dmesg.get_output(force_run=True).splitlines()
                if line not in before and vf_prefix in line
            ]

            mtu_limit = re.compile(
                rf"XDP: mtu:{max_mtu} too large, mtu_max:(\d+)\b"
                if driver == "mana"
                else rf"(?:XDP is not allowed with )?MTU\({max_mtu}\)\s*>\s*(\d+)\b"
            )
            assert_that(
                any(
                    (match := mtu_limit.match(line)) is not None
                    and int(match[1]) < max_mtu
                    for line in fresh
                ),
                f"No fresh {driver} MTU rejection for {vf}: {output}; {fresh}",
            ).is_true()
        finally:
            original_failure = exc_info()[1]
            try:
                try:
                    ip.set_mtu(vf, original_mtu)
                finally:
                    restored = ethtool.get_device_gro_lro_settings(vf, force_run=True)
                    assert_that(
                        (restored.gro_setting, restored.lro_setting),
                        f"XdpDump did not restore GRO/LRO on {vf}",
                    ).is_equal_to((offloads.gro_setting, offloads.lro_setting))
            except (LisaException, AssertionError):
                node.log.error(f"Could not verify restoration on {vf}", exc_info=True)
                if original_failure is None or isinstance(
                    original_failure, SkippedException
                ):
                    raise

    def _vf_xdp_state(self, ip: Ip, vf: str) -> Dict[str, Any]:
        link = ip.run(
            f"-json link show dev {quote(vf)}", force_run=True, expected_exit_code=0
        )
        return cast(Dict[str, Any], json.loads(link.stdout)[0].get("xdp", {}))

    def _probe_native_xdp(
        self, xdpdump: XdpDump, ip: Ip, vf: str
    ) -> Tuple[bool, ExecutableResult]:
        assert_that(self._vf_xdp_state(ip, vf).get("mode", 0)).is_zero()
        # The loader lives 15s: the 10s attach poll leaves time for the native
        # check while attached; the 20s wait covers GNU timeout plus unload.
        process = xdpdump.start_async(vf, timeout=15)
        try:
            check_till_timeout(
                lambda: not process.is_running()
                or bool(self._vf_xdp_state(ip, vf).get("mode", 0)),
                f"waiting for XDP attachment or loader exit on {vf}",
                timeout=10,
            )
            state = self._vf_xdp_state(ip, vf)
            attached = bool(state.get("mode", 0))
            if attached:
                assert_that(
                    process.is_running(), "XDP loader exited after attaching"
                ).is_true()
                assert_that(state["mode"]).is_equal_to(1)
        finally:
            original_failure = exc_info()[1]
            try:
                try:
                    result = xdpdump.wait_result(
                        nic_name=vf, process=process, timeout=20
                    )
                finally:
                    assert_that(
                        self._vf_xdp_state(ip, vf).get("mode", 0),
                        f"XdpDump left an XDP program attached on {vf}",
                    ).is_zero()
            except (LisaException, AssertionError):
                xdpdump.node.log.error(f"XdpDump cleanup failed on {vf}", exc_info=True)
                if original_failure is None:
                    raise
        assert_that(result.is_timeout, f"XdpDump did not stop on {vf}").is_false()
        if attached:
            # GNU timeout stops the running loader, which unlinks the program.
            result.assert_exit_code(124, include_output=True)
            self._verify_xdpdump_result(result.stdout)
        return attached, result

    @TestCaseMetadata(
        description="""
        It validates the XDP works with VF hot add/remove from API.

        1. Run xdp dump to drop and count packets.
        2. Remove VF from API.
        3. Run xdp dump to drop and count packets.
        5. Add VF back from API.
        6. Run xdp dump to drop and count packets.
        """,
        priority=3,
        requirement=simple_requirement(network_interface=Sriov()),
    )
    def verify_xdp_remove_add_vf(self, node: Node, log: Logger) -> None:
        xdpdump = get_xdpdump(node)

        nic_name = node.nics.default_nic
        nic_feature = node.features[NetworkInterface]
        default_nic = node.nics.get_primary_nic()

        try:
            # validate xdp works with VF
            original_count = get_dropped_count(
                node=node,
                nic=default_nic,
                previous_count=0,
                log=log,
            )
            output = xdpdump.test_by_ping(
                nic_name=nic_name,
                build_type=BuildType.ACTION_DROP,
                expected_ping_success=False,
                remote_address=INTERNET_PING_ADDRESS,
            )
            self._verify_xdpdump_result(output)
            drop_count = get_dropped_count(
                node=node,
                nic=default_nic,
                previous_count=original_count,
                log=log,
            )
            assert_that(drop_count).described_as(
                "the source side should have 5 dropped packets when VF is enabled."
            ).is_equal_to(5)

            # disable VF
            nic_feature.switch_sriov(False)

            default_nic = node.nics.get_primary_nic()
            # validate xdp works with synthetic
            original_count = get_dropped_count(
                node=node,
                nic=default_nic,
                previous_count=0,
                log=log,
            )
            output = xdpdump.test_by_ping(
                nic_name=nic_name,
                build_type=BuildType.ACTION_DROP,
                expected_ping_success=False,
                remote_address=INTERNET_PING_ADDRESS,
            )
            self._verify_xdpdump_result(output)
            drop_count = get_dropped_count(
                node=node,
                nic=default_nic,
                previous_count=original_count,
                log=log,
            )
            assert_that(drop_count).described_as(
                "There should be 5 dropped packets when VF is disabled."
            ).is_equal_to(5)

            # enable VF and validate xdp works with VF again
            nic_feature.switch_sriov(True)

            default_nic = node.nics.get_primary_nic()
            original_count = get_dropped_count(
                node=node,
                nic=default_nic,
                previous_count=0,
                log=log,
            )
            output = xdpdump.test_by_ping(
                nic_name=nic_name,
                build_type=BuildType.ACTION_DROP,
                expected_ping_success=False,
                remote_address=INTERNET_PING_ADDRESS,
            )
            self._verify_xdpdump_result(output)
            drop_count = get_dropped_count(
                node=node,
                nic=default_nic,
                previous_count=original_count,
                log=log,
            )
            assert_that(drop_count).described_as(
                "the source side should have 5 dropped packets when VF back again."
            ).is_equal_to(5)
        finally:
            # recover sriov to on, it prevents the test fails when the sriov is
            # off.
            nic_feature.switch_sriov(True)

    @TestCaseMetadata(
        description="""
        It runs all tests of xdp-tools. Check the official site for more
        details.

        https://github.com/xdp-project/xdp-tools
        """,
        priority=3,
    )
    def verify_xdp_community_test(self, node: Node) -> None:
        try:
            xdptool: XdpTool = node.tools[XdpTool]
        except UnsupportedDistroException as e:
            raise SkippedException(e)
        xdptool.run_full_test()

    def _get_xdp_xmit_counters(self, ethtool: Ethtool, vf_nic: str) -> Dict[str, int]:
        statistics = ethtool.get_device_statistics(vf_nic, force_run=True)

        if self._XDP_XMIT_TOTAL_COUNTER in statistics.counters:
            return {
                self._XDP_XMIT_TOTAL_COUNTER: statistics.counters[
                    self._XDP_XMIT_TOTAL_COUNTER
                ]
            }

        return {
            name: value
            for name, value in statistics.counters.items()
            if name and self._XDP_XMIT_QUEUE_COUNTER_PATTERN.fullmatch(name)
        }

    def _inject_xdp_frames(
        self, sender_node: Node, sender_nic: str, target_ip: str, log: Logger
    ) -> None:
        log.info(
            f"Sending {self.XDP_INJECTED_FRAMES} frames from {sender_nic} to "
            f"{target_ip}."
        )
        sender_node.tools[Ping].ping(
            target=target_ip,
            nic_name=sender_nic,
            count=self.XDP_INJECTED_FRAMES,
            interval=self.XDP_FRAME_INTERVAL_SECONDS,
            ignore_error=True,
            sudo=True,
        )

    def _verify_xdp_xmit_advanced(
        self, ethtool: Ethtool, vf_nic: str, baseline: Dict[str, int], log: Logger
    ) -> None:
        current = self._get_xdp_xmit_counters(ethtool, vf_nic)
        delta = sum(value - baseline.get(name, 0) for name, value in current.items())
        minimum_transmits = (
            self.XDP_INJECTED_FRAMES * self.XDP_MINIMUM_TRANSMIT_PERCENT // 100
        )
        log.debug(
            f"{vf_nic} XDP transmit counter delta: {delta}; required: "
            f"{minimum_transmits}"
        )

        assert_that(delta).described_as(
            f"{vf_nic} accounted {delta} XDP transmits after injecting "
            f"{self.XDP_INJECTED_FRAMES} frames; at least {minimum_transmits} "
            "must reach the VF transmit path. Check memory pressure and the "
            "VF driver's XDP_REDIRECT transmit errors."
        ).is_greater_than_or_equal_to(minimum_transmits)
        log.info(
            f"{vf_nic} accounted {delta} redirected XDP frames, meeting the "
            f"minimum of {minimum_transmits}."
        )

    def _test_with_build_type(
        self,
        environment: Environment,
        captured_node: Node,
        case_name: str,
        build_type: BuildType,
        expected_tcp_packet_count: int,
        failure_message: str,
        expected_ping_success: bool,
    ) -> None:
        ping_source_node = environment.nodes[0]

        xdpdump = get_xdpdump(captured_node)
        tcpdump = captured_node.tools[TcpDump]
        ping_address = self._get_ping_address(environment)

        pcap_filename = f"{case_name}.pcap"
        tcpdump.dump_async(
            ping_source_node.nics.default_nic,
            expression=f'"icmp and host {ping_address}"',
            packet_filename=pcap_filename,
        )
        xdpdump.test_by_ping(
            ping_source_node.nics.default_nic,
            remote_address=ping_address,
            build_type=build_type,
            expected_ping_success=expected_ping_success,
            ping_source_node=ping_source_node,
        )

        kill = captured_node.tools[Kill]
        kill.by_name("tcpdump", SIGINT)

        packets = tcpdump.parse(pcap_filename)
        ping_node = cast(RemoteNode, ping_source_node)
        packets = [
            x
            for x in packets
            if x.destination == ping_node.internal_address
            or x.source == ping_node.internal_address
        ]
        assert_that(packets).described_as(failure_message).is_length(
            expected_tcp_packet_count
        )

    def _get_ping_address(self, environment: Environment) -> str:
        ping_node = environment.nodes[1]
        assert isinstance(
            ping_node, RemoteNode
        ), "The pinged node must be remote node with connection information"

        return ping_node.internal_address

    def _verify_xdpdump_result(self, output: str) -> None:
        # xdpdump checks last line to see if it runs successfully.
        last_line = output.splitlines(keepends=False)[-1]

        if not get_matched_str(last_line, self._UNLOAD_XDP_STR_PATTERN):
            raise LisaException(
                "failed on matching xdpdump result, "
                "expected: unloading xdp program..."
            )
