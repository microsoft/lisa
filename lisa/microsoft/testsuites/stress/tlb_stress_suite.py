# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from typing import Any, Dict, cast

from lisa import (
    Environment,
    Logger,
    RemoteNode,
    TestCaseMetadata,
    TestResult,
    TestSuite,
    TestSuiteMetadata,
    simple_requirement,
)
from lisa.features import SerialConsole
from lisa.tools import Lscpu, StressNg
from lisa.util import LisaException, SkippedException, UnsupportedDistroException

from .tlb_stress import TlbStress


@TestSuiteMetadata(
    area="mshv",
    category="stress",
    description="""
    TLB (Translation Lookaside Buffer) stress testing suite.

    This test suite focuses on creating intensive TLB pressure to reveal
    performance degradation under heavy virtual memory operations.
    TLB stress testing is crucial for:

    - Validating TLB performance under memory pressure scenarios
    - Detecting performance regressions in virtual memory subsystems
    - Stress testing VM environments with intensive memory operations
    - Benchmarking TLB efficiency across different CPU architectures

    The suite combines custom TLB flush programs with stress-ng stressors
    to create comprehensive TLB pressure through frequent memory
    unmapping/remapping operations.
    """,
)
class TlbStressTestSuite(TestSuite):
    # Test timeout: Expected ~9 minutes, allowing 3x buffer for CI variability
    TIME_OUT = 3600

    # TLB stress test parameters
    TLB_TEST_PAGES = 1000  # Number of pages for TLB stress operations
    TLB_TEST_DURATION_SECONDS = 300  # Duration of TLB stress test (5 minutes)

    def _calculate_optimal_thread_count(self, node: RemoteNode) -> int:
        """Calculate optimal TLB stress thread count: min(2×vCPUs, 64) for Azure VMs"""
        cpu_count = node.tools[Lscpu].get_core_count()
        optimal_threads = min(cpu_count * 2, 64)
        return optimal_threads

    def _calculate_stress_workers(self, node: RemoteNode, base_workers: int = 2) -> int:
        """Scale stress-ng workers based on CPU count for different SKU sizes"""
        cpu_count = node.tools[Lscpu].get_core_count()
        # Scale workers: base + (cpus/4), capped at reasonable maximum
        scaled_workers = min(base_workers + max(1, cpu_count // 4), 16)
        return scaled_workers

    @TestCaseMetadata(
        description="""
        Execute basic TLB stress test with custom memory pressure.

        This test creates intensive TLB pressure through rapid memory
        mapping/unmapping operations combined with stress-ng VM stressors.
        Validates system stability under heavy TLB activity.
        """,
        priority=5,
        requirement=simple_requirement(min_core_count=2, min_memory_mb=1024),
        timeout=TIME_OUT,
    )
    def stress_tlb_basic(
        self,
        log: Logger,
        environment: Environment,
        result: TestResult,
    ) -> None:
        """Execute basic TLB stress test."""
        nodes = [cast(RemoteNode, node) for node in environment.nodes.list()]

        # Test configuration - scale for Azure VMs
        test_duration = 300
        tlb_threads = self._calculate_optimal_thread_count(nodes[0])
        tlb_pages = 1000

        try:
            # Deploy and run TLB stress
            tlb_tool: TlbStress = nodes[0].tools[TlbStress]
            stress_ng = nodes[0].tools[StressNg]
            tlb_tool.install()
        except UnsupportedDistroException as e:
            raise SkippedException(e)

        try:
            stress_ng.run(
                "--matrix 1 --matrix-size 128 --timeout 30 --metrics-brief",
                force_run=True,
                timeout=40,
            ).assert_exit_code(message="stress-ng warm-up failed")

            # Run stress test
            tlb_tool.run_stress_with_monitoring(
                duration=test_duration,
                tlb_threads=tlb_threads,
                tlb_pages=tlb_pages,
            )
        finally:
            for node in nodes:
                # check_panic automatically logs, attaches to result, and raises
                node.features[SerialConsole].check_panic(
                    saved_path=None, force_run=True, test_result=result
                )

    @TestCaseMetadata(
        description="""
        Comprehensive TLB stress test with performance monitoring.

        This test combines custom TLB flush operations with stress-ng stressors
        to create maximum TLB pressure while monitoring performance degradation.
        Features baseline/stress comparison with configurable thresholds to detect
        performance regressions in virtual memory subsystems.
        If perf is unavailable, the workloads and kernel checks still run;
        the performance-comparison subtest is reported as skipped.
        """,
        priority=3,
        requirement=simple_requirement(min_core_count=4, min_memory_mb=2048),
        timeout=TIME_OUT,
    )
    def stress_tlb_stressng(
        self,
        log: Logger,
        environment: Environment,
        result: TestResult,
    ) -> None:
        """Execute comprehensive TLB stress test with performance monitoring."""
        nodes = [cast(RemoteNode, node) for node in environment.nodes.list()]

        try:
            stress_ng = nodes[0].tools[StressNg]
            tlb_tool: TlbStress = nodes[0].tools[TlbStress]
            tlb_tool.install()
        except UnsupportedDistroException as e:
            raise SkippedException(e)

        try:
            # Limit the kernel health scan to messages logged by this test, so
            # boot-time traces are not reported as stress failures.
            start_time = (
                nodes[0]
                .execute(
                    "date +%s",
                    expected_exit_code=0,
                    expected_exit_code_failure_message="Failed to get node time.",
                )
                .stdout.strip()
            )
            if not start_time.isdigit():
                raise LisaException(f"Unexpected node time output: '{start_time}'")

            stress_ng.run(
                "--matrix 1 --matrix-size 128 --timeout 30 --metrics-brief",
                force_run=True,
                timeout=40,
            ).assert_exit_code(message="stress-ng warm-up failed")

            # Phase 1: Capture baseline performance metrics
            baseline_metrics = tlb_tool.capture_performance_baseline()

            # Phase 2: Run combined TLB + stress-ng test with monitoring

            # Sequential VM memory stressors first (warm-up phase)
            # Scale worker counts based on CPU count
            vm_workers = self._calculate_stress_workers(nodes[0], base_workers=4)
            mmap_workers = self._calculate_stress_workers(nodes[0], base_workers=2)

            # Basic VM stressor (scaled workers, 128MB each, 60s)
            stress_ng.run(
                f"--vm {vm_workers} --vm-bytes 128M --timeout 60 --metrics-brief",
                force_run=True,
                timeout=70,
            ).assert_exit_code(message="stress-ng VM warm-up failed")

            # Memory mapping stressor (scaled workers, 256MB, 60s)
            stress_ng.run(
                f"--mmap {mmap_workers} --mmap-bytes 256M --mmap-file "
                f"--timeout 60 --metrics-brief",
                force_run=True,
                timeout=70,
            ).assert_exit_code(message="stress-ng mmap warm-up failed")

            # Parallel TLB-intensive stressors with performance monitoring

            optimal_threads = self._calculate_optimal_thread_count(nodes[0])

            # Combined stress-ng stressors running in parallel (300s)
            # Scale workers for larger SKUs
            parallel_vm_workers = self._calculate_stress_workers(
                nodes[0], base_workers=2
            )
            parallel_mmap_workers = self._calculate_stress_workers(
                nodes[0], base_workers=2
            )
            parallel_mremap_workers = self._calculate_stress_workers(
                nodes[0], base_workers=2
            )

            combined_stress_cmd = (
                f"--vm {parallel_vm_workers} --vm-bytes 64M --vm-populate "
                f"--mmap {parallel_mmap_workers} --mmap-bytes 128M "
                f"--mmap-file --mmap-async "
                f"--mremap {parallel_mremap_workers} --mremap-bytes 128M "
                "--madvise 1 "
                "--timeout 300 --metrics-brief"
            )
            stress_metrics = tlb_tool.run_stress_with_monitoring(
                duration=self.TLB_TEST_DURATION_SECONDS,
                tlb_threads=optimal_threads,
                tlb_pages=self.TLB_TEST_PAGES,
                use_numa=False,
                use_hugepages=False,
                stress_ng_parameters=combined_stress_cmd,
            )

            analysis_result = tlb_tool.analyze_performance_degradation(
                baseline_metrics,
                stress_metrics,
                test_result=result,
                start_time=start_time,
            )

            # Report comprehensive results
            self._report_performance_results(analysis_result, result, log)
        finally:
            for node in nodes:
                # check_panic automatically logs, attaches to result, and raises
                node.features[SerialConsole].check_panic(
                    saved_path=None, force_run=True, test_result=result
                )

    # === Private Helper Methods ===

    def _report_performance_results(
        self,
        analysis: Dict[str, Any],
        result: TestResult,
        log: Logger,
    ) -> None:
        """Report performance test results."""
        # Create summary message
        summary_lines = ["=== TLB Stress Performance Analysis ==="]

        # Add metrics
        if "metrics" in analysis:
            summary_lines.append("Performance Metrics:")
            for key, value in analysis["metrics"].items():
                summary_lines.append(f"  {key}: {value:.2f}")

        # Add warnings
        if analysis["warnings"]:
            summary_lines.append("Warnings:")
            for warning in analysis["warnings"]:
                summary_lines.append(f"  ⚠ {warning}")

        # Add failures
        if analysis["failures"]:
            summary_lines.append("Failures:")
            for failure in analysis["failures"]:
                summary_lines.append(f"  ❌ {failure}")

        summary_lines.append(
            f"Overall Result: {'PASS' if analysis['pass'] else 'FAIL'}"
        )

        summary_message = "\n".join(summary_lines)
        log.info(summary_message)

        # Set test result status
        if not analysis["pass"]:
            raise AssertionError(
                f"Performance degradation detected: {'; '.join(analysis['failures'])}"
            )
