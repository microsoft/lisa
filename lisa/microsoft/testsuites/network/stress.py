# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
import re
import shlex
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TypeVar, cast
from uuid import uuid4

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
from paramiko import SSHException

from lisa import (
    Environment,
    LisaException,
    Logger,
    RemoteNode,
    TestCaseMetadata,
    TestResult,
    TestSuite,
    TestSuiteMetadata,
    features,
    node_requirement,
    schema,
    simple_requirement,
)
from lisa.features import StartStop
from lisa.nic import NicInfo
from lisa.operating_system import Posix
from lisa.search_space import IntRange
from lisa.sut_orchestrator import AZURE
from lisa.tools import Iperf3, Kill, Lsof, Timeout
from lisa.util import (
    SshSessionNotActiveException,
    SshSpawnTimeoutException,
    TcpConnectionException,
    check_till_timeout,
)
from lisa.util.process import ExecutableResult

T = TypeVar("T")


def _is_ssh_connection_error(error: Exception) -> bool:
    # SSH initialization wraps connection failures in a plain LisaException.
    return isinstance(
        error,
        (
            SSHException,
            OSError,
            EOFError,
            TcpConnectionException,
            SshSessionNotActiveException,
            SshSpawnTimeoutException,
        ),
    ) or str(error).startswith("failed to connect SSH port of the VM.")


def _try_ssh_command(node: RemoteNode, command: str) -> Optional[ExecutableResult]:
    try:
        result = node.execute_async(command, shell=True, sudo=True).wait_result(
            timeout=30, raise_on_timeout=False
        )
    except (SSHException, OSError, EOFError, LisaException) as error:
        if not _is_ssh_connection_error(error):
            raise
        node.log.info(f"SSH interrupted; reconnecting: {error}")
    else:
        if not result.is_timeout and result.exit_code not in (None, -1):
            result.assert_exit_code(0, include_output=True)
            return result
        node.log.info("SSH command timed out or lost its channel; reconnecting")
    node.close()
    return None


def _retry_ssh_operation(
    nodes: List[RemoteNode],
    operation: Callable[[], T],
    description: str,
    timeout: int = 600,
) -> T:
    results: List[T] = []

    def run() -> bool:
        try:
            results.append(operation())
        except (SSHException, OSError, EOFError, LisaException) as error:
            if not _is_ssh_connection_error(error):
                raise
            for node in nodes:
                node.log.info(
                    f"SSH interrupted during {description}; retrying: {error}"
                )
                node.close()
            return False
        return True

    check_till_timeout(
        run,
        timeout_message=f"complete {description} after SSH reconnection",
        timeout=timeout,
        interval=10,
    )
    return results[0]


def _run_ssh_with_retry(
    node: RemoteNode, command: str, timeout: int = 600
) -> ExecutableResult:
    result: Optional[ExecutableResult] = None

    def run() -> bool:
        nonlocal result
        result = _try_ssh_command(node, command)
        return result is not None

    check_till_timeout(
        run,
        timeout_message=f"reconnect to {node.name} and execute {command}",
        timeout=timeout,
        interval=10,
    )
    if result is None:
        raise LisaException(f"No command result from {node.name}: {command}")
    return result


def _start_iperf_in_tmux(
    node: RemoteNode, session: str, command: str, duration: int
) -> str:
    working_path = _retry_ssh_operation(
        [node], lambda: node.working_path, "iperf3 working-directory setup"
    )
    status = shlex.quote(str(working_path / f"{session}.status"))
    output = shlex.quote(str(working_path / f"{session}.log"))
    payload = (
        f"timeout -k 30 {duration + 300} {command} > {output} 2>&1; "
        f"printf '%s\\n' \"$?\" > {status}.tmp; mv {status}.tmp {status}"
    )
    # A lost launch acknowledgement must not start another traffic generator.
    _run_ssh_with_retry(
        node,
        f"if [ -f {status} ] || tmux -L {session} has-session -t iperf3 "
        f"2>/dev/null; then :; else tmux -L {session} new-session -d "
        f"-s iperf3 {shlex.quote(payload)}; fi",
    )
    node.log.info(f"Detached iperf3 output: {output}")
    return (
        f"if [ -f {status} ]; then cat {status}; "
        f"elif tmux -L {session} has-session -t iperf3 2>/dev/null; "
        "then printf running; else printf missing; fi"
    )


def _wait_iperf_in_tmux(
    server: RemoteNode, client: RemoteNode, status_command: str, duration: int
) -> None:
    status = ""

    def completed() -> bool:
        nonlocal status
        _try_ssh_command(server, "true")
        result = _try_ssh_command(client, status_command)
        if result is None:
            return False
        status = result.stdout.strip()
        return status != "running"

    check_till_timeout(
        completed,
        timeout_message=f"iperf3 completion on {client.name}",
        timeout=duration + 300,
        interval=30,
    )
    assert_that(status).described_as(
        f"iperf3 on {client.name} failed or lost its tmux session; see the VM log"
    ).is_equal_to("0")


def _check_devlink_health(node: RemoteNode) -> None:
    health = _run_ssh_with_retry(node, "devlink health show")
    in_eth0 = False
    states = 0
    for line in health.stdout.splitlines():
        if line and not line[0].isspace():
            in_eth0 = bool(re.fullmatch(r"auxiliary/[^/\s]*\.eth\.0/[^:\s]+:", line))
        elif in_eth0 and re.match(r"\s+state\b", line):
            counters = re.fullmatch(
                r"\s*state\s+\S+\s+error\s+([0-9]+)\s+recover\s+([0-9]+)(?:\s+.*)?",
                line,
            )
            assert_that(counters).described_as(
                f"Malformed eth.0 health state on {node.name}: {line}"
            ).is_not_none()
            if counters is not None:
                errors, recovered = counters.groups()
                assert_that(int(recovered)).described_as(
                    f"Unrecovered eth.0 errors on {node.name}: {line}"
                ).is_equal_to(int(errors))
            states += 1
    assert_that(states).described_as(
        f"No eth.0 health state counters on {node.name}:\n{health.stdout}"
    ).is_greater_than(0)


def _collect_iperf_log(node: RemoteNode, session: str, destination: Path) -> None:
    working_path = _retry_ssh_operation(
        [node], lambda: node.working_path, "iperf3 diagnostic log location"
    )
    output = shlex.quote(str(working_path / f"{session}.log"))
    snapshot_path = working_path / f"{session}.log.snapshot"
    snapshot = shlex.quote(str(snapshot_path))
    node.log.info(f"Collecting complete iperf3 output from {output}")
    # Copy a stable, readable snapshot without streaming the log over a command channel.
    _run_ssh_with_retry(
        node,
        f"cp -- {output} {snapshot} && chmod a+r -- {snapshot}",
        timeout=60,
    )
    _retry_ssh_operation(
        [node],
        lambda: node.shell.copy_back(snapshot_path, destination),
        "complete iperf3 log download",
    )


def _collect_dmesg_log(node: RemoteNode, session: str, destination: Path) -> None:
    working_path = _retry_ssh_operation(
        [node], lambda: node.working_path, "dmesg diagnostic log location"
    )
    snapshot = shlex.quote(str(working_path / f"{session}.dmesg"))
    node.log.info("Collecting last 16 KiB of dmesg output")
    result = _run_ssh_with_retry(
        node,
        f"dmesg > {snapshot} && tail -c 16384 -- {snapshot}",
        timeout=60,
    )
    result.save_stdout_to_file(destination)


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
         iperf3 with 8 parallel TCP streams for a configurable duration.

        Set the case-visible variable iperf3_duration_seconds to a positive integer
        number of seconds (default: 7200). Declare it with is_case_visible: true
        in the runbook to override it with -v iperf3_duration_seconds:86400.
        For longer runs, also increase the runbook testcase timeout to cover
        traffic, setup, reconnection and diagnostics (e.g. 90000 for 24 hours).

        Steps,
        Retry SSH interruptions during guest setup, readiness checks and cleanup.
        1. Start iperf3 in detached tmux sessions on both nodes.
        2. Run 8 parallel TCP streams for the duration, reconnecting SSH as needed.
        3. Reconnect and check both nodes' eth.0 devlink health reporters.
           Each reporter's recover count must equal its error count.
        4. Do VF connection test, retrying SSH interruptions for up to 10 minutes.
        Save complete iperf3 logs and the last 16 KiB of dmesg logs from both
        nodes before tmux cleanup, even on failure.
        """,
        priority=4,
        timeout=3 * 60 * 60,
        requirement=node_requirement(
            node=schema.NodeSpace(
                node_count=2,
                network_interface=features.Sriov(),
            )
        ),
    )
    def stress_sriov_iperf(
        self, environment: Environment, log_path: Path, variables: Dict[str, Any]
    ) -> None:
        duration = str(variables.get("iperf3_duration_seconds", 2 * 60 * 60))
        if not re.fullmatch(r"[0-9]+", duration):
            raise LisaException(
                "iperf3_duration_seconds must be a positive integer in seconds"
            )
        run_time_seconds = int(duration)
        assert_that(run_time_seconds).described_as(
            "iperf3_duration_seconds must be positive"
        ).is_greater_than(0)
        server_node = cast(RemoteNode, environment.nodes[0])
        client_node = cast(RemoteNode, environment.nodes[1])
        server_node.log.info(f"Running iperf3 for {run_time_seconds} seconds")
        vm_nics = _retry_ssh_operation(
            [server_node, client_node],
            lambda: initialize_nic_info(environment),
            "NIC initialization",
        )

        client_nic_info_list = [
            x
            for _, x in vm_nics[client_node.name].items()
            if x.ip_addr and x.ip_addr == client_node.internal_address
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
        session = f"lisa-iperf3-{uuid4().hex}"
        for node in [server_node, client_node]:
            _retry_ssh_operation(
                [node],
                partial(cast(Posix, node.os).install_packages, "tmux"),
                "tmux installation",
            )
            _retry_ssh_operation(
                [node], partial(node.tools.get, Iperf3), "iperf3 tool setup"
            )
            _retry_ssh_operation(
                [node], partial(node.tools.get, Timeout), "timeout tool setup"
            )
        try:
            _start_iperf_in_tmux(
                server_node,
                session,
                f"iperf3 -s -1 -B {shlex.quote(matched_server_nic_info.ip_addr)}",
                run_time_seconds,
            )
            _retry_ssh_operation(
                [server_node],
                lambda: check_till_timeout(
                    lambda: server_node.tools[Lsof].is_port_opened(port=5201),
                    timeout_message="iperf3 server to listen on port 5201",
                ),
                "iperf3 server readiness",
            )
            status_command = _start_iperf_in_tmux(
                client_node,
                session,
                f"iperf3 -c {shlex.quote(matched_server_nic_info.ip_addr)} "
                f"-B {shlex.quote(client_nic_info.ip_addr)} "
                f"-t {run_time_seconds} -P 8",
                run_time_seconds,
            )
            _wait_iperf_in_tmux(
                server_node, client_node, status_command, run_time_seconds
            )
        finally:
            failures: List[str] = []
            for role, node in [("server", server_node), ("client", client_node)]:
                try:
                    _check_devlink_health(node)
                except (LisaException, AssertionError) as error:
                    node.log.error(f"Final devlink health check failed: {error}")
                    failures.append(f"{node.name}: {error}")
                finally:
                    for diagnostic, collect, filename in [
                        ("iperf3", _collect_iperf_log, f"iperf3-{role}.log"),
                        ("dmesg", _collect_dmesg_log, f"dmesg-{role}-tail.log"),
                    ]:
                        try:
                            collect(
                                node,
                                session,
                                log_path / filename,
                            )
                        except (LisaException, AssertionError, OSError) as error:
                            node.log.error(
                                f"{diagnostic} diagnostic collection failed: {error}"
                            )
                            failures.append(
                                f"{node.name} {diagnostic} diagnostics: {error}"
                            )
                    try:
                        _run_ssh_with_retry(
                            node,
                            f"if tmux -L {session} has-session -t iperf3 "
                            f"2>/dev/null; then tmux -L {session} "
                            "kill-session -t iperf3; fi",
                            timeout=60,
                        )
                    except (LisaException, AssertionError) as error:
                        node.log.error(f"tmux cleanup failed: {error}")
                        failures.append(f"{node.name} cleanup: {error}")
            if failures:
                raise LisaException("\n".join(failures))

        _retry_ssh_operation(
            [server_node, client_node],
            lambda: sriov_vf_connection_test(environment, vm_nics),
            "VF connectivity check",
        )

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
        requirement=simple_requirement(
            network_interface=schema.NetworkInterfaceOptionSettings(
                nic_count=IntRange(min=2, choose_max_value=True),
                data_path=schema.NetworkDataPath.Sriov,
            )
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
        result = cast(TestResult, kwargs["result"])
        if result.runtime_data.name == "stress_sriov_iperf":

            def cleanup_node(node: RemoteNode) -> None:
                node.tools[Kill].by_name("iperf3")

            failures: List[str] = []
            for node in environment.nodes.list():
                try:
                    _retry_ssh_operation(
                        [cast(RemoteNode, node)],
                        partial(cleanup_node, cast(RemoteNode, node)),
                        "iperf3 process cleanup",
                        timeout=60,
                    )
                except (LisaException, AssertionError) as error:
                    log.error(f"iperf3 process cleanup failed on {node.name}: {error}")
                    failures.append(f"{node.name}: {error}")
            if failures:
                raise LisaException("\n".join(failures))
            return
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
        3. Reboot VM from guest.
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
                node.reboot()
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
        # Each of the 10 restart cycles can take several minutes on large VMs
        # (e.g. GB200-class SKUs), so the default 3600s timeout is insufficient.
        timeout=7200,
        requirement=simple_requirement(
            network_interface=schema.NetworkInterfaceOptionSettings(
                nic_count=IntRange(min=2, choose_max_value=True),
                data_path=schema.NetworkDataPath.Synthetic,
            ),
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
        # Each of the 10 stop/start cycles can take several minutes on large VMs
        # (e.g. GB200-class SKUs), so the default 3600s timeout is insufficient.
        timeout=7200,
        requirement=simple_requirement(
            network_interface=schema.NetworkInterfaceOptionSettings(
                nic_count=IntRange(min=2, choose_max_value=True),
                data_path=schema.NetworkDataPath.Synthetic,
            ),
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
