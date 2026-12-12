# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
import re
from collections import Counter
from dataclasses import dataclass
from functools import partial
from typing import Dict, List, Optional, Tuple, cast

from assertpy import assert_that

from lisa import (
    Environment,
    Logger,
    Node,
    RemoteNode,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    simple_requirement,
)
from lisa.base_tools import Cat
from lisa.features import Nvme
from lisa.messages import MetricRelativity, send_unified_perf_message
from lisa.operating_system import BSD, Windows
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.common import AzureNodeSchema
from lisa.testsuite import TestResult
from lisa.tools import Chrony, Dmesg, Fio, Iperf3, Kill, Lagscope, Lscpu, StressNg
from lisa.util import LisaException, SkippedException, check_till_timeout
from lisa.util.parallel import run_in_parallel
from lisa.util.perf_timer import create_timer
from lisa.util.process import Process


@dataclass
class _CpuWindowResult:
    # slowest window / fastest window on this node
    min_to_peak_ratio: float
    # slowest window / BASELINE_OPS_PER_SEC, None if the size has no baseline
    baseline_ratio: Optional[float]
    p50_ops_per_sec: float
    min_ops_per_sec: float


@dataclass
class _IoTarget:
    # VM whose I/O is measured
    node: Node
    # second VM of the same kind, used as the network peer; None if there is none
    peer: Optional[Node]
    # raw local NVMe namespace, e.g. /dev/nvme1n1; empty if the size has none
    local_nvme_disk: str = ""


@dataclass
class _TimesyncResult:
    # chrony system clock offset of each sample, in seconds
    offsets: List[float]
    # 1-based numbers of the samples where chrony was not synchronized
    unsynchronized_samples: List[int]
    # clocksource messages the kernel logged during the load
    new_clock_errors: List[str]


@TestSuiteMetadata(
    area="cpu",
    category="stress",
    description="""
    Validates guest stability and CPU performance characteristics on VM sizes
    that use CPU oversubscription, including DTv7, DTav7, and Asv3.
    Oversubscription policy and expected performance behavior may vary by
    family. Also meaningful on regular sizes as a baseline for comparison.
    """,
)
class CpuOversubscription(TestSuite):
    # Sustained load duration. Long enough to likely overlap a host contention
    # window while keeping each test case around half an hour.
    DURATION_IN_SECONDS = 1800
    # Length of each throughput/steal/timesync sampling window. Must divide
    # DURATION_IN_SECONDS so all samples have equal length.
    WINDOW_IN_SECONDS = 60
    WINDOW_COUNT = DURATION_IN_SECONDS // WINDOW_IN_SECONDS
    # Experimental variability guardrails, NOT the contractual performance
    # floors. Below these, a warning is logged; they do not fail the test until
    # a baseline methodology against the base D-series size is agreed. Each is
    # set below its family's floor to allow for window-to-window jitter:
    # DTv7/DTav7 floor is 50%, Asv3/Adsv3 floor is 75%.
    DT_MIN_TO_PEAK_GUARDRAIL = 0.4
    A_SERIES_MIN_TO_PEAK_GUARDRAIL = 0.65
    # Used for sizes outside these families, e.g. base D-series baseline runs.
    DEFAULT_MIN_TO_PEAK_GUARDRAIL = DT_MIN_TO_PEAK_GUARDRAIL
    # Contractual floors from the OK2GoLive doc, as a fraction of baseline
    # throughput. Enforced only for sizes listed in BASELINE_OPS_PER_SEC.
    DT_PERFORMANCE_FLOOR = 0.5
    A_SERIES_PERFORMANCE_FLOOR = 0.75
    # Standard sizes should see no degradation; this provisional tolerance
    # allows for normal run-to-run variation between baseline and test runs.
    STANDARD_PERFORMANCE_FLOOR = 0.9
    # A full node slows every VM down. On an AMD Gen 10 TIP node packed to the
    # DT team's table, with 3x D16as_v7 in place of the oversubscribed VMs, the
    # standard VMs' median fell to 84% when those 3 went busy (runs 166849601
    # and 166863616). Standard VMs at or above this ratio are slowed no more by
    # oversubscribed neighbors than by standard ones. Re-measure for other node
    # types or packing tables.
    STANDARD_FULL_NODE_RATIO = 0.84
    # The same on an Intel Gen 11 TIP node full of busy D VMs (runs 167062203
    # and 167078352): D16s_v7 kept 95.9%, D8ds_v7 96.8%. Used for Intel D sizes.
    INTEL_STANDARD_FULL_NODE_RATIO = 0.96
    # Run-to-run variation allowed when comparing with the full-node ratios.
    STANDARD_FULL_NODE_TOLERANCE = 0.03
    # Normal throughput (p50 bogo ops/s, 60s windows) measured on unpacked TIP
    # nodes, Ubuntu 24.04. AMD Gen 10: pipeline runs 164823640 (DT2as,
    # DT32ads), 166768813 (DT4ads, DT8as) and 166878424 (DT4as, DT8ads,
    # DT16as). Intel Gen 11: run 167030021 (DT4s, DT8ds, DT16s). Keys are
    # lowercase sizes without the "Standard_" prefix. Sizes not listed only
    # collect data. Re-measure if the image, stress-ng version or window changes.
    BASELINE_OPS_PER_SEC: Dict[str, float] = {
        "dt2as_v7": 3288.0,
        "dt4as_v7": 7046.0,
        "dt4ads_v7": 7130.0,
        "dt8ads_v7": 13957.0,
        "dt8as_v7": 14128.0,
        "dt16as_v7": 26080.0,
        "dt32ads_v7": 51853.0,
        "dt4s_v7": 7423.0,
        "dt8ds_v7": 14833.0,
        "dt16s_v7": 29303.0,
    }
    # e.g. Standard_DT4s_v7, DT8ads_v7
    _dt_size_pattern = re.compile(r"^(Standard_)?DT\d+[a-z]*_v7$", re.IGNORECASE)
    # e.g. Standard_A4s_v3, A8ds_v3 (not legacy Av2 sizes)
    _a_series_size_pattern = re.compile(r"^(Standard_)?A\d+[a-z]*_v3$", re.IGNORECASE)
    # e.g. Standard_D16s_v7, D8ds_v7: no "a" (AMD) right after the vCPU count
    _intel_d_size_pattern = re.compile(
        r"^(Standard_)?D\d+(?![\da])[a-z]*_v\d+$", re.IGNORECASE
    )
    # DURATION plus room for stress-ng install, the per-window stress-ng
    # startup/teardown overhead, and multi-VM setup.
    TIMEOUT = 7200
    # Extra load time after the last timesync sample, so every sample is taken
    # while stress-ng is still running.
    TIMESYNC_LOAD_MARGIN_IN_SECONDS = 30
    # VMs loaded at once in the multi-VM test. Enough for several VMs to
    # plausibly share a host, while keeping the cost of one run bounded.
    MULTI_VM_COUNT = 4
    # Windows per phase in the mixed-size overpacking test. It runs three
    # phases, so 10 x 60s keeps the whole test near 30 minutes of load.
    MIXED_PHASE_WINDOW_COUNT = 10
    # Runtime of each iperf3 and fio measurement. Long enough for a stable
    # average, short enough to repeat with neighbors idle and busy.
    IO_MEASURE_SECONDS = 300
    # Runtime of each lagscope measurement. Gives a stable average and p99 at a
    # fraction of the throughput measurements' time.
    LATENCY_MEASURE_SECONDS = 60
    # Neighbor load time beyond the busy-phase measurement runtimes, for tool
    # startup and fio file creation in each round. The load is stopped as soon
    # as the measurements end.
    IO_LOAD_MARGIN_IN_SECONDS = 600
    # iperf3 parallel streams, so throughput reaches the VM's network limit.
    IPERF3_PARALLEL_STREAMS = 8
    # fio queue depth for the 4K random-read storage measurement.
    FIO_IODEPTH = 64
    # Published I/O metrics: name, unit, tool, whether higher is better, and
    # whether it is checked against the floor. p99 latency is published only,
    # because tail latency varies too much between runs for a pass/fail bound.
    _IO_METRICS: Tuple[Tuple[str, str, str, bool, bool], ...] = (
        ("storage_iops", "IOPS", "fio", True, True),
        ("local_nvme_iops", "IOPS", "fio", True, True),
        ("network_gbps", "Gbps", "iperf3", True, True),
        ("network_latency_avg_us", "microseconds", "lagscope", False, True),
        ("network_latency_p99_us", "microseconds", "lagscope", False, False),
    )
    # lagscope percentile line, e.g. "     99%         404"
    _latency_p99_pattern = re.compile(r"^\s*99%\s+(?P<latency_us>\d+)\s*$", re.M)
    # Provisional bound on chrony's system clock offset under load. Azure's
    # PTP-based sync normally keeps the offset well under 1 ms, so 100 ms
    # indicates a real clock disruption rather than normal jitter.
    PROVISIONAL_MAX_CLOCK_OFFSET_IN_SECONDS = 0.1
    # Kernel messages indicating the guest clocksource was disrupted.
    _clocksource_error_pattern = re.compile(
        r"clocksource.*unstable|Marking clocksource .* as unstable|"
        r"TSC.*(unstable|halts)|timekeeping watchdog",
        re.IGNORECASE,
    )

    @TestCaseMetadata(
        description="""
        Runs a 30-minute all-vCPU stress-ng cpu load on every VM in the
        environment at the same time, then verifies no VM's guest kernel logged
        new soft lockups, RCU stalls, or call traces. This confirms guest
        stability while all guest vCPUs are busy. A single VM does not itself
        create host-level contention; on a packed node with standard and
        oversubscribed VMs (for example a single-node TIP session), it checks
        every VM under full contention.
        """,
        priority=3,
        timeout=TIMEOUT,
        requirement=simple_requirement(unsupported_os=[BSD, Windows]),
    )
    def verify_no_soft_lockup_under_cpu_pressure(
        self, environment: Environment, log: Logger
    ) -> None:
        duration = self.DURATION_IN_SECONDS
        nodes = list(environment.nodes.list())
        errors_before = {
            node.name: self._get_kernel_error_lines(node.tools[Dmesg]) for node in nodes
        }
        log.info(
            f"starting {duration}s cpu oversubscription stress on all vCPUs of "
            f"{len(nodes)} VMs at once"
        )
        stress_processes = run_in_parallel(
            [partial(self._start_cpu_load, node, duration) for node in nodes], log
        )
        try:
            for node, process in zip(nodes, stress_processes):
                process.wait_result(
                    # extra time for stress-ng startup and teardown
                    timeout=duration + 120,
                    expected_exit_code=0,
                    expected_exit_code_failure_message=(
                        f"stress-ng cpu stressor failed on '{node.name}'"
                    ),
                )
        finally:
            for process in stress_processes:
                if process.is_running():
                    process.kill()
        self._assert_no_new_kernel_errors(nodes, errors_before)

    @TestCaseMetadata(
        description="""
        Runs 30 back-to-back 60-second stress-ng cpu windows on all vCPUs,
        recording per-window throughput (bogo ops/s) and steal time from
        /proc/stat, and publishes them as perf metrics. Steal time is telemetry
        only; Hyper-V may not expose host throttling as guest steal time, so
        zero steal does not prove there was no contention.

        For sizes with a measured baseline (BASELINE_OPS_PER_SEC), the test
        also reports throughput as a percentage of it, and fails if the slowest
        window is below the size family's floor: 50% for DTv7/DTav7, 75% for
        Asv3, and a provisional 90% for standard sizes. Other sizes only
        collect data.
        """,
        priority=3,
        timeout=TIMEOUT,
        requirement=simple_requirement(unsupported_os=[BSD, Windows]),
    )
    def perf_cpu_steal_time(
        self,
        node: Node,
        log: Logger,
        result: TestResult,
    ) -> None:
        baseline_ratio = self._run_cpu_windows_and_report(
            node=node,
            log=log,
            result=result,
            test_case_name="perf_cpu_steal_time",
            baseline_ops_per_sec=self._get_baseline_ops_per_sec(node),
        ).baseline_ratio
        if baseline_ratio is not None:
            floor = self._get_performance_floor(node)
            assert_that(baseline_ratio).described_as(
                f"slowest window on '{node.name}' ({self._get_vm_size(node)}) "
                f"reached {baseline_ratio:.1%} of the baseline, below the "
                f"{floor:.0%} floor for this size family. Confirm the baseline "
                f"came from an unpacked run of the same size, then review host "
                f"contention."
            ).is_greater_than_or_equal_to(floor)

    @TestCaseMetadata(
        description="""
        Approximates a densely packed host by running the same back-to-back
        60-second stress-ng cpu windows for 30 minutes concurrently on several
        VMs of the requested size,
        so they compete for host CPU if Azure places them on the same node.
        Publishes per-VM throughput and steal metrics plus the lowest
        min-to-peak ratio across all VMs, and fails if any VM logs new soft
        lockups, RCU stalls, or call traces.

        Limitations: LISA cannot choose the host, so the VMs may land on
        different nodes and see no contention. It cannot set the node overcommit
        level or mix DT and standard D sizes, because the pipeline deploys one
        size per run. It therefore does NOT validate the OK2GoLive packing
        scenarios or the standard-VM no-degradation requirement; those need a
        platform-packed node. Use it as supporting evidence alongside a run on
        the corresponding base D-series size.

        For sizes with a measured baseline (BASELINE_OPS_PER_SEC), the test
        also fails if any VM's slowest window is below its size family's floor,
        as in perf_cpu_steal_time.
        """,
        priority=3,
        timeout=TIMEOUT,
        requirement=simple_requirement(
            min_count=MULTI_VM_COUNT,
            unsupported_os=[BSD, Windows],
        ),
    )
    def perf_cpu_concurrent_load_multi_vm(
        self,
        environment: Environment,
        log: Logger,
        result: TestResult,
    ) -> None:
        # Nodes.list() returns a generator; materialize it for len() and reuse.
        nodes = list(environment.nodes.list())
        errors_before = {
            node.name: self._get_kernel_error_lines(node.tools[Dmesg]) for node in nodes
        }
        log.info(
            f"starting {self.DURATION_IN_SECONDS}s concurrent cpu load on "
            f"{len(nodes)} VMs ({self.WINDOW_COUNT} x {self.WINDOW_IN_SECONDS}s "
            f"windows each)"
        )
        node_results = run_in_parallel(
            [
                partial(
                    self._run_cpu_windows_and_report,
                    node=node,
                    log=log,
                    result=result,
                    test_case_name="perf_cpu_concurrent_load_multi_vm",
                    baseline_ops_per_sec=self._get_baseline_ops_per_sec(node),
                )
                for node in nodes
            ],
            log,
        )
        ratios = [node_result.min_to_peak_ratio for node_result in node_results]

        lowest_ratio = min(ratios)
        send_unified_perf_message(
            node=nodes[0],
            test_result=result,
            test_case_name="perf_cpu_concurrent_load_multi_vm",
            metric_name="cpu_throughput_min_to_peak_ratio_lowest_vm",
            metric_value=lowest_ratio,
            metric_relativity=MetricRelativity.HigherIsBetter,
            tool="stress-ng",
        )
        log.info(
            f"concurrent cpu load summary across {len(nodes)} VMs: per-VM "
            f"min-to-peak ratios "
            f"{[round(ratio, 3) for ratio in ratios]}, lowest {lowest_ratio:.3f}"
        )

        new_errors: Dict[str, List[str]] = {}
        for node in nodes:
            errors_after = self._get_kernel_error_lines(node.tools[Dmesg])
            node_new_errors = list(
                (Counter(errors_after) - Counter(errors_before[node.name])).elements()
            )
            if node_new_errors:
                new_errors[node.name] = node_new_errors
        assert_that(new_errors).described_as(
            "one or more VMs reported kernel stability errors during concurrent "
            "CPU load. Review host contention for those VMs and reproduce on "
            "the corresponding base VM size."
        ).is_empty()

        below_floor: Dict[str, str] = {}
        for node, node_result in zip(nodes, node_results):
            baseline_ratio = node_result.baseline_ratio
            floor = self._get_performance_floor(node)
            if baseline_ratio is not None and baseline_ratio < floor:
                below_floor[node.name] = (
                    f"{self._get_vm_size(node)}: {baseline_ratio:.1%} of "
                    f"baseline, floor {floor:.0%}"
                )
        assert_that(below_floor).described_as(
            "one or more VMs' slowest window fell below the floor for their "
            "size family. Confirm each baseline came from an unpacked run of "
            "the same size, then review host contention."
        ).is_empty()

    @TestCaseMetadata(
        description="""
        Covers the OK2GoLive overpacking scenarios for CPU on a node packed with
        a mix of oversubscribed (DTv7/DTav7/Asv3) and standard VMs. The
        environment must contain both kinds of VM, deployed onto the same
        packed node (for example a single-node TIP session); otherwise the test
        is skipped. LISA does not create the packing or control the overcommit
        level; those come from the deployment.

        Runs three 10-minute phases of 60-second stress-ng cpu windows:
        1. Standard VMs busy, oversubscribed VMs idle: standard-VM reference.
        2. Scenario 2 (packed but quiet): oversubscribed VMs busy, standard VMs
           idle. For sizes with a measured baseline, the slowest window must
           reach at least 90% of it (full speed).
        3. Scenario 1 (everyone busy): all VMs busy. Oversubscribed VMs must
           not slow standard VMs down more than standard neighbors do: each
           standard VM's median must reach the ratio measured on a full node
           of standard VMs only (84% on AMD Gen 10, 96% on Intel Gen 11) of
           its phase 1 median, less a 3-point tolerance. Each oversubscribed
           VM's slowest window must reach its family's floor (50% for DT, 75%
           for Asv3) of its baseline, or of its phase 2 median for sizes
           without a baseline.
        Also fails if any VM logs new soft lockups, RCU stalls or call traces.
        """,
        priority=3,
        timeout=TIMEOUT,
        requirement=simple_requirement(
            min_count=2,
            unsupported_os=[BSD, Windows],
        ),
    )
    def perf_cpu_overpacked_node_mixed_sizes(
        self,
        environment: Environment,
        log: Logger,
        result: TestResult,
    ) -> None:
        test_case_name = "perf_cpu_overpacked_node_mixed_sizes"
        nodes = list(environment.nodes.list())
        oversubscribed, standard = self._split_by_oversubscription(nodes)
        errors_before = {
            node.name: self._get_kernel_error_lines(node.tools[Dmesg]) for node in nodes
        }

        log.info(
            f"overpacking phase 1/3 on {len(standard)} standard VMs, "
            f"oversubscribed VMs idle"
        )
        standard_alone = self._run_cpu_phase(
            standard, log, result, test_case_name, "phase1_standard_alone_"
        )
        log.info(
            f"overpacking phase 2/3 (scenario 2) on {len(oversubscribed)} "
            f"oversubscribed VMs, standard VMs idle"
        )
        oversubscribed_quiet = self._run_cpu_phase(
            oversubscribed, log, result, test_case_name, "scenario2_quiet_"
        )
        log.info(f"overpacking phase 3/3 (scenario 1) on all {len(nodes)} VMs")
        all_busy = self._run_cpu_phase(
            nodes, log, result, test_case_name, "scenario1_all_busy_"
        )

        failures: Dict[str, str] = {}
        for node in oversubscribed:
            baseline = self._get_baseline_ops_per_sec(node)
            if baseline is not None:
                quiet_ratio = oversubscribed_quiet[node.name].min_ops_per_sec / baseline
                self._report_ratio(
                    node,
                    result,
                    test_case_name,
                    "scenario2_min_vs_baseline",
                    quiet_ratio,
                )
                if quiet_ratio < self.STANDARD_PERFORMANCE_FLOOR:
                    failures[f"{node.name} scenario 2"] = (
                        f"{self._get_vm_size(node)} reached {quiet_ratio:.1%} of "
                        f"baseline, expected full speed "
                        f"(>= {self.STANDARD_PERFORMANCE_FLOOR:.0%})"
                    )
            reference = baseline or oversubscribed_quiet[node.name].p50_ops_per_sec
            busy_ratio = all_busy[node.name].min_ops_per_sec / reference
            floor = self._get_performance_floor(node)
            self._report_ratio(
                node, result, test_case_name, "scenario1_min_vs_reference", busy_ratio
            )
            if busy_ratio < floor:
                reference_name = "baseline" if baseline else "scenario 2 median"
                failures[f"{node.name} scenario 1"] = (
                    f"{self._get_vm_size(node)} reached {busy_ratio:.1%} of its "
                    f"{reference_name}, floor {floor:.0%}"
                )
        for node in standard:
            full_node_ratio = self._get_full_node_ratio(node)
            full_node_limit = full_node_ratio - self.STANDARD_FULL_NODE_TOLERANCE
            alone = standard_alone[node.name].p50_ops_per_sec
            self._report_ratio(
                node,
                result,
                test_case_name,
                "scenario1_min_vs_alone",
                all_busy[node.name].min_ops_per_sec / alone,
            )
            median_ratio = all_busy[node.name].p50_ops_per_sec / alone
            self._report_ratio(
                node, result, test_case_name, "scenario1_p50_vs_alone", median_ratio
            )
            if median_ratio < full_node_limit:
                failures[f"{node.name} scenario 1"] = (
                    f"{self._get_vm_size(node)} median fell to {median_ratio:.1%} "
                    f"of its phase 1 speed with all VMs busy; with only standard "
                    f"neighbors it falls to {full_node_ratio:.0%} "
                    f"(limit {full_node_limit:.0%})"
                )

        self._assert_no_new_kernel_errors(nodes, errors_before)
        assert_that(failures).described_as(
            "overpacking scenario expectations were not met. Confirm all VMs "
            "were on the same packed node, then review host contention."
        ).is_empty()

    @TestCaseMetadata(
        description="""
        Covers the OK2GoLive requirement that busy neighbors on a packed node
        do not hurt I/O, for both standard and oversubscribed (DTv7/DTav7/Asv3)
        VMs. The environment must contain at least one standard VM plus at
        least one more VM to create load, all on the same packed node (for
        example a single-node TIP session); otherwise the test is skipped.
        Without oversubscribed VMs only the standard VM is measured, which
        gives the reference for a node packed with standard VMs only.

        The first standard VM and the first oversubscribed VM are measured. The
        second VM of each kind, if present, is its network peer. All other VMs
        are neighbors. Each measurement runs on the standard and the
        oversubscribed VM at the same time, first with the neighbors idle,
        then with them running stress-ng on all vCPUs:
        - storage: fio 4K random read IOPS on a file on the OS disk.
        - local NVMe: fio 4K random read IOPS on the raw local NVMe disk, for
          sizes that have one.
        - network throughput: iperf3 TCP to the peer.
        - network latency: lagscope TCP average and p99 latency to the peer.
        Fails if a busy value falls below the VM's size family floor of its
        idle value: 90% for standard sizes (no degradation), 50% for
        DTv7/DTav7 and 75% for Asv3. Average latency may rise to at most idle
        latency divided by the floor. p99 latency is published only.
        """,
        priority=3,
        timeout=TIMEOUT,
        requirement=simple_requirement(
            min_count=3,
            unsupported_os=[BSD, Windows],
        ),
    )
    def perf_io_overpacked_node_mixed_sizes(
        self,
        environment: Environment,
        log: Logger,
        result: TestResult,
    ) -> None:
        nodes = list(environment.nodes.list())
        oversubscribed = [node for node in nodes if self._is_oversubscribed(node)]
        standard = [node for node in nodes if not self._is_oversubscribed(node)]
        if not standard:
            raise SkippedException(
                f"needs at least one standard VM to measure, got sizes "
                f"{sorted({self._get_vm_size(node) for node in nodes})}. Deploy "
                f"standard VMs, with or without oversubscribed VMs, onto a "
                f"single packed node, e.g. a single-node TIP session."
            )
        targets = [
            _IoTarget(node=group[0], peer=group[1] if len(group) > 1 else None)
            for group in (standard, oversubscribed)
            if group
        ]
        measured_names = {target.node.name for target in targets} | {
            target.peer.name for target in targets if target.peer
        }
        neighbors = [node for node in nodes if node.name not in measured_names]
        if not neighbors:
            raise SkippedException(
                f"all {len(nodes)} VMs are measured or network peers, so no VM "
                f"is left to create neighbor load. Deploy at least one more VM "
                f"on the same packed node."
            )
        # iperf3 and lagscope servers are killed and the fio file is removed
        # after use, so, like LISA's network perf tests, the VMs are not marked
        # dirty. A large packed environment then stays for later test cases.
        for target in targets:
            # Nvme is not in the requirement, so sizes without a local disk
            # (e.g. Dxas_v7) still run. They have no raw local NVMe disk and
            # skip that measurement.
            local_disks = target.node.features[Nvme].get_raw_nvme_disks()
            target.local_nvme_disk = local_disks[0] if local_disks else ""
            log.info(
                f"I/O target '{target.node.name}' "
                f"({self._get_vm_size(target.node)}): network peer "
                f"'{target.peer.name if target.peer else 'none'}', local NVMe "
                f"disk '{target.local_nvme_disk or 'none'}'"
            )

        log.info(f"measuring I/O with {len(neighbors)} neighbor VMs idle")
        idle = self._measure_io(targets, log)

        log.info(f"measuring I/O with {len(neighbors)} neighbor VMs busy")
        # 3 throughput runs and 1 latency run, plus margin.
        load_seconds = (
            3 * self.IO_MEASURE_SECONDS
            + self.LATENCY_MEASURE_SECONDS
            + self.IO_LOAD_MARGIN_IN_SECONDS
        )
        stress_processes = run_in_parallel(
            [partial(self._start_cpu_load, node, load_seconds) for node in neighbors],
            log,
        )
        try:
            busy = self._measure_io(targets, log)
            load_ended_early = [
                node.name
                for node, process in zip(neighbors, stress_processes)
                if not process.is_running()
            ]
        finally:
            for process in stress_processes:
                if process.is_running():
                    process.kill()
        assert_that(load_ended_early).described_as(
            "stress-ng ended on these neighbor VMs before the busy measurements "
            "finished, so part of the busy phase ran without full load. Check "
            "stress-ng on those VMs, or raise IO_LOAD_MARGIN_IN_SECONDS if tool "
            "setup took longer."
        ).is_empty()

        failures = self._report_io_results(targets, idle, busy, log, result)
        assert_that(failures).described_as(
            "I/O fell below the size family's floor while neighbor VMs were "
            "busy. Confirm all VMs were on the same packed node, then review "
            "host network and storage contention."
        ).is_empty()

    def _split_by_oversubscription(
        self, nodes: List[Node]
    ) -> Tuple[List[Node], List[Node]]:
        oversubscribed = [node for node in nodes if self._is_oversubscribed(node)]
        standard = [node for node in nodes if not self._is_oversubscribed(node)]
        if not oversubscribed or not standard:
            sizes = sorted({self._get_vm_size(node) for node in nodes})
            raise SkippedException(
                f"needs at least one oversubscribed (DTv7/DTav7/Asv3) VM and one "
                f"standard VM in the same environment, got sizes {sizes}. Deploy "
                f"a mixed-size environment onto a single packed node, e.g. a "
                f"single-node TIP session."
            )
        return oversubscribed, standard

    def _is_oversubscribed(self, node: Node) -> bool:
        vm_size = self._get_vm_size(node)
        return bool(
            self._dt_size_pattern.match(vm_size)
            or self._a_series_size_pattern.match(vm_size)
        )

    def _run_cpu_phase(
        self,
        nodes: List[Node],
        log: Logger,
        result: TestResult,
        test_case_name: str,
        metric_prefix: str,
    ) -> Dict[str, _CpuWindowResult]:
        node_results = run_in_parallel(
            [
                partial(
                    self._run_cpu_windows_and_report,
                    node=node,
                    log=log,
                    result=result,
                    test_case_name=test_case_name,
                    baseline_ops_per_sec=None,
                    window_count=self.MIXED_PHASE_WINDOW_COUNT,
                    metric_prefix=metric_prefix,
                )
                for node in nodes
            ],
            log,
        )
        return {
            node.name: node_result for node, node_result in zip(nodes, node_results)
        }

    def _report_ratio(
        self,
        node: Node,
        result: TestResult,
        test_case_name: str,
        metric_name: str,
        ratio: float,
    ) -> None:
        send_unified_perf_message(
            node=node,
            test_result=result,
            test_case_name=test_case_name,
            metric_name=metric_name,
            metric_value=ratio,
            metric_relativity=MetricRelativity.HigherIsBetter,
            tool="stress-ng",
            other_fields=self._get_vm_size_fields(node),
        )

    def _assert_no_new_kernel_errors(
        self, nodes: List[Node], errors_before: Dict[str, List[str]]
    ) -> None:
        new_errors: Dict[str, List[str]] = {}
        for node in nodes:
            errors_after = self._get_kernel_error_lines(node.tools[Dmesg])
            node_new_errors = list(
                (Counter(errors_after) - Counter(errors_before[node.name])).elements()
            )
            if node_new_errors:
                new_errors[node.name] = node_new_errors
        assert_that(new_errors).described_as(
            "one or more VMs reported kernel stability errors during CPU load. "
            "Review host contention for those VMs and reproduce on the "
            "corresponding base VM size."
        ).is_empty()

    def _start_cpu_load(self, node: Node, timeout_in_seconds: int) -> Process:
        # Installs stress-ng if needed, so run it in parallel across VMs.
        return node.tools[StressNg].launch_cpu_async(
            num_cores=node.tools[Lscpu].get_thread_count(),
            timeout_in_seconds=timeout_in_seconds,
        )

    def _measure_io(
        self, targets: List[_IoTarget], log: Logger
    ) -> Dict[str, Dict[str, float]]:
        """
        Runs each kind of measurement on all targets at the same time, one kind
        after another. Returns {node name: {metric name: value}}.
        """
        values: Dict[str, Dict[str, float]] = {
            target.node.name: {} for target in targets
        }
        storage_iops = run_in_parallel(
            [partial(self._measure_storage_iops, target.node) for target in targets],
            log,
        )
        for target, iops in zip(targets, storage_iops):
            values[target.node.name]["storage_iops"] = iops

        nvme_targets = [target for target in targets if target.local_nvme_disk]
        if nvme_targets:
            nvme_iops = run_in_parallel(
                [
                    partial(
                        self._measure_local_nvme_iops,
                        target.node,
                        target.local_nvme_disk,
                    )
                    for target in nvme_targets
                ],
                log,
            )
            for target, iops in zip(nvme_targets, nvme_iops):
                values[target.node.name]["local_nvme_iops"] = iops

        pairs = [(target.node, target.peer) for target in targets if target.peer]
        if pairs:
            throughputs = run_in_parallel(
                [
                    partial(self._measure_network_gbps, client=client, server=server)
                    for client, server in pairs
                ],
                log,
            )
            latencies = run_in_parallel(
                [
                    partial(
                        self._measure_network_latency_us, client=client, server=server
                    )
                    for client, server in pairs
                ],
                log,
            )
            for (client, _), gbps, (average_us, p99_us) in zip(
                pairs, throughputs, latencies
            ):
                values[client.name]["network_gbps"] = gbps
                values[client.name]["network_latency_avg_us"] = average_us
                values[client.name]["network_latency_p99_us"] = p99_us
        log.debug(f"I/O measurements: {values}")
        return values

    def _report_io_results(
        self,
        targets: List[_IoTarget],
        idle: Dict[str, Dict[str, float]],
        busy: Dict[str, Dict[str, float]],
        log: Logger,
        result: TestResult,
    ) -> Dict[str, str]:
        """
        Publishes idle, busy and busy/idle values for each target and returns
        the checked metrics that fall outside the target's family floor.
        """
        failures: Dict[str, str] = {}
        for target in targets:
            node = target.node
            vm_size = self._get_vm_size(node)
            floor = self._get_performance_floor(node)
            for name, unit, tool, higher_is_better, checked in self._IO_METRICS:
                if name not in idle[node.name]:
                    continue
                idle_value = idle[node.name][name]
                busy_value = busy[node.name][name]
                ratio = busy_value / idle_value if idle_value else 0.0
                relativity = (
                    MetricRelativity.HigherIsBetter
                    if higher_is_better
                    else MetricRelativity.LowerIsBetter
                )
                for metric_name, value, metric_unit in (
                    (f"{name}_neighbors_idle", idle_value, unit),
                    (f"{name}_neighbors_busy", busy_value, unit),
                    (f"{name}_busy_vs_idle_ratio", ratio, ""),
                ):
                    send_unified_perf_message(
                        node=node,
                        test_result=result,
                        test_case_name="perf_io_overpacked_node_mixed_sizes",
                        metric_name=metric_name,
                        metric_value=value,
                        metric_unit=metric_unit,
                        metric_relativity=relativity,
                        tool=tool,
                        other_fields=self._get_vm_size_fields(node),
                    )
                log.info(
                    f"I/O {name} on '{node.name}' ({vm_size}): neighbors idle "
                    f"{idle_value:.2f} {unit}, busy {busy_value:.2f} {unit}, "
                    f"busy/idle {ratio:.3f}"
                )
                if not checked:
                    continue
                if higher_is_better and ratio < floor:
                    failures[f"{node.name} {name}"] = (
                        f"{vm_size}: busy value is {ratio:.1%} of idle, floor "
                        f"{floor:.0%}"
                    )
                elif not higher_is_better and ratio > 1 / floor:
                    failures[f"{node.name} {name}"] = (
                        f"{vm_size}: busy value is {ratio:.2f}x idle, limit "
                        f"{1 / floor:.2f}x"
                    )
        return failures

    def _measure_storage_iops(self, node: Node) -> float:
        filename = "cpu_oversub_fiodata"
        try:
            fio_result = node.tools[Fio].launch(
                name="cpu_oversub_storage",
                filename=filename,
                mode="randread",
                iodepth=self.FIO_IODEPTH,
                numjob=node.tools[Lscpu].get_thread_count(),
                time=self.IO_MEASURE_SECONDS,
                block_size="4K",
                # Fio passes size_gb as "--size=<n>M", so 1024 means a 1 GiB file.
                size_gb=1024,
                overwrite=True,
                time_based=True,
            )
        finally:
            data_path = node.get_pure_path(filename)
            if node.shell.exists(data_path):
                node.shell.remove(data_path)
        return float(fio_result.iops)

    def _measure_network_gbps(self, client: Node, server: Node) -> float:
        server.tools[Iperf3].run_as_server_async()
        try:
            client_result = client.tools[Iperf3].run_as_client(
                server_ip=cast(RemoteNode, server).internal_address,
                report_unit="g",
                run_time_seconds=self.IO_MEASURE_SECONDS,
                parallel_number=self.IPERF3_PARALLEL_STREAMS,
            )
        finally:
            server.tools[Kill].by_name("iperf3")
        return float(client.tools[Iperf3].get_sender_bandwidth(client_result.stdout))

    def _measure_local_nvme_iops(self, node: Node, disk: str) -> float:
        # Random reads only, so the raw disk's contents are left unchanged.
        fio_result = node.tools[Fio].launch(
            name="cpu_oversub_local_nvme",
            filename=disk,
            mode="randread",
            iodepth=self.FIO_IODEPTH,
            numjob=node.tools[Lscpu].get_thread_count(),
            time=self.IO_MEASURE_SECONDS,
            block_size="4K",
            time_based=True,
        )
        return float(fio_result.iops)

    def _measure_network_latency_us(
        self, client: Node, server: Node
    ) -> Tuple[float, float]:
        """Returns the lagscope TCP average and p99 latency, in microseconds."""
        client_lagscope = client.tools[Lagscope]
        server_lagscope = server.tools[Lagscope]
        # lagscope accepts IPv4 addresses only.
        server_ip = server.nics.get_internal_ipv4_address()
        try:
            server_lagscope.run_as_server_async(ip=server_ip)
            lagscope_result = client_lagscope.run_as_client(
                server_ip=server_ip,
                run_time_seconds=self.LATENCY_MEASURE_SECONDS,
                dump_csv=False,
            )
        finally:
            for lagscope in (client_lagscope, server_lagscope):
                lagscope.kill()
        average_us = float(client_lagscope.get_average(lagscope_result))
        p99_match = self._latency_p99_pattern.search(lagscope_result.stdout)
        if average_us < 0 or not p99_match:
            raise LisaException(
                f"failed to parse the lagscope average or p99 latency on "
                f"'{client.name}' from output '{lagscope_result.stdout}'. Check "
                f"that lagscope ran with percentile output (-P)."
            )
        return average_us, float(p99_match.group("latency_us"))

    def _run_cpu_windows_and_report(
        self,
        node: Node,
        log: Logger,
        result: TestResult,
        test_case_name: str,
        baseline_ops_per_sec: Optional[float],
        window_count: Optional[int] = None,
        metric_prefix: str = "",
    ) -> _CpuWindowResult:
        """
        Runs back-to-back cpu windows on all vCPUs of the node and publishes the
        metrics, prefixed with metric_prefix. Uses WINDOW_COUNT windows unless
        window_count is given.
        """
        window_count = window_count or self.WINDOW_COUNT
        window = self.WINDOW_IN_SECONDS
        thread_count = node.tools[Lscpu].get_thread_count()
        stress_ng = node.tools[StressNg]

        throughputs: List[float] = []
        steal_percents: List[float] = []
        for index in range(window_count):
            steal_before, total_before = self._read_cpu_stat(node)
            throughput = stress_ng.launch_cpu_with_metrics(
                num_workers=thread_count, timeout_in_seconds=window
            )
            steal_after, total_after = self._read_cpu_stat(node)
            total_delta = total_after - total_before
            steal_percent = (
                100.0 * (steal_after - steal_before) / total_delta
                if total_delta
                else 0.0
            )
            throughputs.append(throughput)
            steal_percents.append(steal_percent)
            log.info(
                f"cpu oversubscription {metric_prefix}window "
                f"{index + 1}/{window_count} on "
                f"'{node.name}': {throughput:.2f} bogo ops/s, "
                f"steal {steal_percent:.2f}%"
            )

        max_throughput = max(throughputs)
        min_to_peak_ratio = min(throughputs) / max_throughput if max_throughput else 0.0
        metrics = {
            "steal_percent_p50": (self._percentile(steal_percents, 50), "%"),
            "steal_percent_p90": (self._percentile(steal_percents, 90), "%"),
            "steal_percent_p99": (self._percentile(steal_percents, 99), "%"),
            "steal_percent_max": (max(steal_percents), "%"),
            "cpu_bogo_ops_per_sec_p50": (self._percentile(throughputs, 50), "ops/s"),
            "cpu_bogo_ops_per_sec_min": (min(throughputs), "ops/s"),
            "cpu_throughput_min_to_peak_ratio": (min_to_peak_ratio, ""),
        }
        baseline_ratio: Optional[float] = None
        if baseline_ops_per_sec is not None:
            baseline_ratio = min(throughputs) / baseline_ops_per_sec
            metrics["cpu_throughput_min_percent_of_baseline"] = (
                baseline_ratio * 100,
                "%",
            )
            metrics["cpu_throughput_p50_percent_of_baseline"] = (
                self._percentile(throughputs, 50) / baseline_ops_per_sec * 100,
                "%",
            )
        for name, (value, unit) in metrics.items():
            relativity = (
                MetricRelativity.LowerIsBetter
                if name.startswith("steal")
                else MetricRelativity.HigherIsBetter
            )
            send_unified_perf_message(
                node=node,
                test_result=result,
                test_case_name=test_case_name,
                metric_name=f"{metric_prefix}{name}",
                metric_value=value,
                metric_unit=unit,
                metric_relativity=relativity,
                tool="stress-ng",
                other_fields=self._get_vm_size_fields(node),
            )
        metric_summary = ", ".join(
            f"{name}={value:.3f}{unit}" for name, (value, unit) in metrics.items()
        )
        log.info(
            f"cpu oversubscription {metric_prefix}summary on '{node.name}' "
            f"({thread_count} vCPUs, "
            f"{window_count} x {window}s windows): {metric_summary}"
        )
        guardrail = self._get_min_to_peak_guardrail(node)
        if min_to_peak_ratio < guardrail:
            log.warning(
                f"cpu oversubscription min-to-peak throughput ratio "
                f"{min_to_peak_ratio:.2f} "
                f"on '{node.name}' is below provisional guardrail "
                f"{guardrail}. Compare with a run on the "
                f"corresponding base D-series size."
            )
        return _CpuWindowResult(
            min_to_peak_ratio=min_to_peak_ratio,
            baseline_ratio=baseline_ratio,
            p50_ops_per_sec=self._percentile(throughputs, 50),
            min_ops_per_sec=min(throughputs),
        )

    @TestCaseMetadata(
        description="""
        Verifies guest time sync stays accurate while all vCPUs are busy.
        Existing timesync tests run on an idle VM; CPU throttling or live
        migration on oversubscribed hosts can cause clock drift or jumps that
        only show under load.

        On every VM in the environment at the same time, runs one 30-minute
        stress-ng cpu load on all vCPUs and, while it runs, reads chrony's
        system clock offset and leap status every 60 seconds. Fails if any VM's
        offset exceeds a provisional 100 ms bound, chrony loses sync, or the
        kernel logs new clocksource instability messages. Publishes each VM's
        max and p99 offset as perf metrics.
        """,
        priority=3,
        timeout=TIMEOUT,
        requirement=simple_requirement(unsupported_os=[BSD, Windows]),
    )
    def verify_timesync_under_cpu_pressure(
        self,
        environment: Environment,
        log: Logger,
        result: TestResult,
    ) -> None:
        nodes = list(environment.nodes.list())
        chronies = run_in_parallel(
            [partial(self._get_synchronized_chrony, node) for node in nodes], log
        )
        log.info(
            f"starting {self.DURATION_IN_SECONDS}s timesync-under-load check on "
            f"all vCPUs of {len(nodes)} VMs at once, sampling every "
            f"{self.WINDOW_IN_SECONDS}s"
        )
        node_results = run_in_parallel(
            [
                partial(self._sample_timesync_under_load, node, chrony, log)
                for node, chrony in zip(nodes, chronies)
            ],
            log,
        )

        failures: Dict[str, str] = {}
        for node, node_result in zip(nodes, node_results):
            vm_size = self._get_vm_size(node)
            max_offset = max(node_result.offsets)
            p99_offset = self._percentile(node_result.offsets, 99)
            for name, value in {
                "clock_offset_ms_p99": p99_offset * 1000,
                "clock_offset_ms_max": max_offset * 1000,
            }.items():
                send_unified_perf_message(
                    node=node,
                    test_result=result,
                    test_case_name="verify_timesync_under_cpu_pressure",
                    metric_name=name,
                    metric_value=value,
                    metric_unit="ms",
                    metric_relativity=MetricRelativity.LowerIsBetter,
                    tool="chrony",
                    other_fields=self._get_vm_size_fields(node),
                )
            log.info(
                f"timesync under load summary on '{node.name}' ({vm_size}, "
                f"{self.WINDOW_COUNT} x {self.WINDOW_IN_SECONDS}s samples): "
                f"clock_offset_ms_p99={p99_offset * 1000:.3f}, "
                f"clock_offset_ms_max={max_offset * 1000:.3f}, "
                f"unsynchronized_samples={len(node_result.unsynchronized_samples)}"
            )
            if node_result.new_clock_errors:
                failures[f"{node.name} clocksource"] = (
                    f"{vm_size}: the kernel reported clocksource instability "
                    f"{node_result.new_clock_errors}"
                )
            if node_result.unsynchronized_samples:
                failures[f"{node.name} sync"] = (
                    f"{vm_size}: chrony leap status was not Normal at samples "
                    f"{node_result.unsynchronized_samples}. Check 'chronyc "
                    f"tracking' and the PTP clock source on this VM."
                )
            if max_offset > self.PROVISIONAL_MAX_CLOCK_OFFSET_IN_SECONDS:
                failures[f"{node.name} offset"] = (
                    f"{vm_size}: max clock offset {max_offset * 1000:.3f} ms, "
                    f"above the provisional "
                    f"{self.PROVISIONAL_MAX_CLOCK_OFFSET_IN_SECONDS * 1000:.0f} ms "
                    f"bound"
                )
        assert_that(failures).described_as(
            "guest time sync was disrupted during sustained CPU pressure. "
            "Compare with the corresponding base VM size to tell "
            "oversubscription effects from image issues."
        ).is_empty()

    def _get_synchronized_chrony(self, node: Node) -> Chrony:
        # Installing chrony changes the image, so later cases need a clean VM.
        if node.execute("command -v chronyc", shell=True).exit_code != 0:
            node.mark_dirty()
        chrony = node.tools[Chrony]
        try:
            chrony.check_tracking()
        except LisaException as error:
            raise SkippedException(
                f"chrony is not synchronized on '{node.name}' before the load, "
                f"so offsets under load cannot be judged. Run "
                f"verify_timesync_chrony to diagnose: {error}"
            ) from error
        return chrony

    def _sample_timesync_under_load(
        self, node: Node, chrony: Chrony, log: Logger
    ) -> _TimesyncResult:
        window = self.WINDOW_IN_SECONDS
        window_count = self.WINDOW_COUNT
        dmesg = node.tools[Dmesg]
        clock_errors_before = self._get_clocksource_error_lines(dmesg)
        offsets: List[float] = []
        unsynchronized_samples: List[int] = []
        stress_process = self._start_cpu_load(
            node, self.DURATION_IN_SECONDS + self.TIMESYNC_LOAD_MARGIN_IN_SECONDS
        )
        timer = create_timer()
        try:
            for index in range(window_count):
                next_sample_at = (index + 1) * window
                check_till_timeout(
                    lambda target=next_sample_at: timer.elapsed(False) >= target,
                    timeout_message=(
                        f"waiting for timesync sample {index + 1}/{window_count} "
                        f"on '{node.name}'"
                    ),
                    # bounded by the sample time plus a small scheduling margin
                    timeout=next_sample_at + 30,
                )
                assert_that(stress_process.is_running()).described_as(
                    f"stress-ng exited on '{node.name}' before the load duration "
                    f"ended, so later samples would not be under load. Check "
                    f"stress-ng output."
                ).is_true()
                offset, is_synchronized = chrony.get_tracking_status()
                offsets.append(offset)
                if not is_synchronized:
                    unsynchronized_samples.append(index + 1)
                log.info(
                    f"timesync under load sample {index + 1}/{window_count} on "
                    f"'{node.name}': offset {offset * 1000:.3f} ms, "
                    f"synchronized {is_synchronized}"
                )
            stress_process.wait_result(
                # remaining load margin plus time for stress-ng teardown
                timeout=self.TIMESYNC_LOAD_MARGIN_IN_SECONDS + 120,
                expected_exit_code=0,
                expected_exit_code_failure_message=(
                    f"stress-ng cpu stressor failed on '{node.name}'"
                ),
            )
        finally:
            if stress_process.is_running():
                stress_process.kill()
        clock_errors_after = self._get_clocksource_error_lines(dmesg)
        return _TimesyncResult(
            offsets=offsets,
            unsynchronized_samples=unsynchronized_samples,
            new_clock_errors=list(
                (Counter(clock_errors_after) - Counter(clock_errors_before)).elements()
            ),
        )

    def _get_vm_size(self, node: Node) -> str:
        try:
            return str(
                node.capability.get_extended_runbook(AzureNodeSchema, AZURE).vm_size
            )
        except LisaException:
            # Non-Azure node with another platform's schema; no size family.
            return ""

    def _get_vm_size_fields(self, node: Node) -> Dict[str, str]:
        # Perf messages otherwise carry the first node's size in mixed-size runs.
        return {"vmsize": self._get_vm_size(node)}

    def _get_min_to_peak_guardrail(self, node: Node) -> float:
        vm_size = self._get_vm_size(node)
        if self._a_series_size_pattern.match(vm_size):
            return self.A_SERIES_MIN_TO_PEAK_GUARDRAIL
        if self._dt_size_pattern.match(vm_size):
            return self.DT_MIN_TO_PEAK_GUARDRAIL
        return self.DEFAULT_MIN_TO_PEAK_GUARDRAIL

    def _get_performance_floor(self, node: Node) -> float:
        vm_size = self._get_vm_size(node)
        if self._a_series_size_pattern.match(vm_size):
            return self.A_SERIES_PERFORMANCE_FLOOR
        if self._dt_size_pattern.match(vm_size):
            return self.DT_PERFORMANCE_FLOOR
        return self.STANDARD_PERFORMANCE_FLOOR

    def _get_full_node_ratio(self, node: Node) -> float:
        if self._intel_d_size_pattern.match(self._get_vm_size(node)):
            return self.INTEL_STANDARD_FULL_NODE_RATIO
        return self.STANDARD_FULL_NODE_RATIO

    def _get_baseline_ops_per_sec(self, node: Node) -> Optional[float]:
        vm_size = self._get_vm_size(node).strip().lower()
        return self.BASELINE_OPS_PER_SEC.get(re.sub(r"^standard_", "", vm_size))

    def _get_clocksource_error_lines(self, dmesg: Dmesg) -> List[str]:
        output = dmesg.get_output(force_run=True)
        return [
            line
            for line in output.splitlines()
            if self._clocksource_error_pattern.search(line)
        ]

    def _get_kernel_error_lines(self, dmesg: Dmesg) -> List[str]:
        output = dmesg.check_kernel_errors(force_run=True, throw_error=False)
        return [line for line in output.splitlines() if line.strip()]

    def _read_cpu_stat(self, node: Node) -> Tuple[int, int]:
        # Aggregate line: "cpu user nice system idle iowait irq softirq steal ..."
        first_line = node.tools[Cat].read("/proc/stat", force_run=True).splitlines()[0]
        fields = [int(value) for value in first_line.split()[1:9]]
        # guest/guest_nice are already included in user/nice, so only the first
        # 8 fields make up total time; steal is the 8th.
        return fields[7], sum(fields)

    def _percentile(self, values: List[float], percent: int) -> float:
        ordered = sorted(values)
        index = min(len(ordered) - 1, int(round(percent / 100 * (len(ordered) - 1))))
        return ordered[index]
