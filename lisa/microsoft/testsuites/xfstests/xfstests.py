# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
"""
Xfstests Tool Module
====================

This module provides the Xfstests tool wrapper and parallel execution infrastructure
for LISA (Linux Integration Services Automation) framework.

Key Components:
---------------
1. Xfstests (Tool class): Wraps the xfstests filesystem testing suite
2. XfstestsParallelRunner (dataclass): Manages parallel test execution across workers
3. XfstestsResult / XfstestsRunResult (dataclasses): Result containers

Parallel Execution Architecture (January 2026 Enhancement):
-----------------------------------------------------------
The parallel execution feature was added to significantly reduce test runtime for
Azure File Share (CIFS) testing. The key design decisions:

**Problem Statement:**
- Single-threaded xfstests execution of 91 tests took ~45+ minutes
- Azure File Share tests are I/O bound, not CPU bound
- Network latency dominates test time; parallelization is effective

**Solution:**
- Multiple isolated xfstests directory copies (workers)
- Each worker has its own Azure File Share pair (test + scratch)
- Workers execute in parallel using LISA's run_in_parallel()
- Results are aggregated after all workers complete

**Why Worker Directory Copies?**
xfstests uses several files in its working directory that cause race conditions:
- results/check.log: Test results log (all workers would overwrite)
- check.time: Timing information
- results/{section}/: Test output files per section
- exclude.txt: Exclusion list (must be worker-specific for logging)

Creating full directory copies at /tmp/xfs_worker_{N} ensures isolation.

**SSH Contention Fix (Critical):**
During parallel execution, SSH calls can block when multiple threads compete
for connections. The original code had:
    if self.node.shell.exists(exclude_file_path):  # SSH call - BLOCKS!
        ...

This caused Worker 1 to hang indefinitely while Workers 2 & 3 completed their
8-11 minute test runs. The fix: always include `-E exclude.txt` in the check
command. xfstests handles missing/empty exclude files gracefully, eliminating
the SSH call entirely.

Performance Results:
- Before parallelization: ~45+ minutes (sequential)
- After (3 workers): ~24 minutes (limited by slowest worker)
- Expected with 4 workers: ~18-20 minutes (with better load balancing)

Load Balancing Note:
--------------------
Current implementation uses round-robin test distribution by count, not by
estimated runtime. This can cause imbalance when tests have varying durations
(e.g., 0s to 285s). Future enhancement: implement runtime-aware distribution.

Usage Example:
--------------
    runner = XfstestsParallelRunner(
        xfstests=xfstests,
        log=log,
        worker_count=3,
    )
    runner.create_workers()
    try:
        batches = runner.split_tests(all_tests)
        results = runner.run_parallel(
            test_batches=batches,
            log_path=log_path,
            result=result,
            test_section="cifs",
            timeout=3600,
        )
        runner.aggregate_results(results)  # Raises if any failures
    finally:
        runner.cleanup_workers()
"""
import os
import re
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePath, PurePosixPath
from typing import Any, Callable, Dict, List, Optional, Type, cast

from assertpy import assert_that

from lisa import Logger, Node
from lisa.executable import Tool
from lisa.messages import TestStatus, send_sub_test_result_message
from lisa.operating_system import (
    CBLMariner,
    Debian,
    Oracle,
    Posix,
    Redhat,
    Suse,
    Ubuntu,
)
from lisa.testsuite import TestResult
from lisa.tools import Cat, Chmod, Diff, Echo, Git, Make, Pgrep, Rm, Sed
from lisa.util import LisaException, UnsupportedDistroException, find_patterns_in_lines
from lisa.util.parallel import run_in_parallel

# =============================================================================
# Constants for Parallel Execution
# =============================================================================

# Default base directory for worker xfstests copies
DEFAULT_WORKER_BASE_DIR = "/tmp"

# Worker directory naming pattern: {base_dir}/xfs_worker_{id}
WORKER_DIR_PREFIX = "xfs_worker_"

# Timeout buffer (seconds) subtracted from total before dividing among workers
PARALLEL_TIMEOUT_BUFFER = 60

# Extra timeout (seconds) added to each worker's share
PARALLEL_TIMEOUT_PADDING = 30


# =============================================================================
# Data Classes
# =============================================================================


@dataclass
class XfstestsResult:
    """Individual test case result from xfstests output parsing."""

    name: str = ""
    status: TestStatus = TestStatus.QUEUED
    message: str = ""


@dataclass
class XfstestsRunResult:
    """
    Result object returned by run_test() to support parallel execution.
    Instead of raising immediately on failure, this allows callers to
    aggregate results from multiple parallel runs before deciding how to fail.
    """

    success: bool = True
    fail_count: int = 0
    total_count: int = 0
    skipped_count: int = 0
    expunged_count: int = 0
    fail_cases: List[str] = field(default_factory=list)
    fail_info: str = ""
    run_id: str = ""
    test_section: str = ""

    def get_failure_message(self) -> str:
        """Generate a formatted failure message for this run."""
        if self.success:
            return ""
        return (
            f"[{self.run_id}] Fail {self.fail_count} of {self.total_count} cases, "
            f"\n\nfail cases: {self.fail_cases}, "
            f"\n\ndetails: \n\n{self.fail_info}"
        )


# =============================================================================
# Parallel Execution Runner
# =============================================================================


@dataclass
class XfstestsParallelRunner:
    """
    Manages parallel execution of xfstests across multiple workers.

    This class encapsulates all parallel execution logic for running xfstests
    across multiple isolated worker directories. It is primarily designed for
    Azure File Share (CIFS) testing where parallelization significantly reduces
    test runtime.

    Architecture Overview:
    ----------------------
    Each worker gets:
    - Its own xfstests directory copy at {base_dir}/xfs_worker_{id}
    - Separate configuration (local.config, exclude.txt)
    - Independent test/scratch mount points (configured externally)

    This isolation prevents race conditions on shared files like:
    - results/check.log (test output)
    - check.time (timing data)
    - results/{section}/ (per-test outputs)

    Workflow:
    ---------
    1. create_workers() - Copy xfstests to worker directories
    2. (External) Configure each worker's local.config and mounts
    3. split_tests() - Distribute tests across workers
    4. run_parallel() - Execute all workers simultaneously
    5. aggregate_results() - Combine results, optionally raise on failure
    6. cleanup_workers() - Remove worker directories

    Example:
        runner = XfstestsParallelRunner(xfstests=xfstests, log=log, worker_count=3)
        runner.create_workers()
        try:
            batches = runner.split_tests(test_list)
            results = runner.run_parallel(batches, log_path, result, "cifs", 3600)
            runner.aggregate_results(results)
        finally:
            runner.cleanup_workers()
    """

    xfstests: "Xfstests"
    log: Logger
    worker_count: int = 1
    base_dir: str = DEFAULT_WORKER_BASE_DIR

    # State tracking - populated by create_workers()
    worker_paths: List[PurePath] = field(default_factory=list)

    def worker_ids(self) -> range:
        """
        Return range of worker IDs (1-based).

        Use this helper to iterate over workers consistently:
            for worker_id in runner.worker_ids():
                # worker_id is 1, 2, 3, ... worker_count
        """
        return range(1, self.worker_count + 1)

    def split_tests(self, test_list: List[str]) -> List[List[str]]:
        """
        Split tests into batches using simple round-robin distribution.

        Note: This distributes by count, not by estimated runtime. Tests with
        varying durations (0s to 285s) may cause worker imbalance. Future
        enhancement: implement runtime-aware distribution.

        Args:
            test_list: List of test case names (e.g., ["generic/001", "generic/007"])

        Returns:
            List of test lists, one per worker (indexed 0 to worker_count-1)
        """
        batches: List[List[str]] = [[] for _ in range(self.worker_count)]

        for i, test in enumerate(test_list):
            batches[i % self.worker_count].append(test)

        self.log.debug(
            f"Split {len(test_list)} tests into {self.worker_count} batches: "
            f"{[len(b) for b in batches]} tests each"
        )
        return batches

    def create_workers(self) -> List[PurePath]:
        """
        Create isolated xfstests directory copies for all workers in parallel.

        Each worker directory is a full copy of the xfstests installation,
        allowing independent configuration and execution without conflicts.

        The directory copies are created in parallel to reduce setup time.
        With sequential creation, each copy takes ~5 seconds, so 4 workers
        would take ~20 seconds. Parallel creation reduces this to ~5 seconds.

        Returns:
            List of paths to worker xfstests directories (indexed 0 to worker_count-1)
        """
        self.log.info(
            f"Creating {self.worker_count} worker xfstests directory copies "
            f"in parallel..."
        )

        def create_single_worker(worker_id: int) -> PurePath:
            """Create a single worker directory copy."""
            self.log.debug(f"Worker {worker_id}: Creating xfstests directory copy")
            worker_path = self.xfstests.create_worker_copy(
                worker_id=worker_id,
                base_dir=self.base_dir,
            )
            self.log.debug(
                f"Worker {worker_id}: xfstests copy created at {worker_path}"
            )
            return worker_path

        # Create all worker directories in parallel
        # run_in_parallel returns results in the same order as input tasks
        def make_create_task(wid: int) -> Callable[[], PurePath]:
            """Create a task function for the given worker ID."""
            return lambda: create_single_worker(wid)

        tasks = [make_create_task(wid) for wid in self.worker_ids()]
        self.worker_paths = list(run_in_parallel(tasks, log=self.log))

        self.log.info(f"Created {len(self.worker_paths)} worker directories")
        return self.worker_paths

    def cleanup_workers(self) -> None:
        """
        Remove all worker xfstests directory copies in parallel.

        Safe to call even if workers were not created - cleanup failures
        are logged at DEBUG level and do not raise exceptions.
        """
        self.log.debug("Cleaning up worker xfstests directories in parallel...")

        def cleanup_single_worker(worker_id: int) -> None:
            """Clean up a single worker directory."""
            try:
                self.xfstests.cleanup_worker_copy(
                    worker_id=worker_id,
                    base_dir=self.base_dir,
                )
            except Exception as e:
                self.log.debug(
                    f"Worker {worker_id} cleanup failed (may not exist): {e}"
                )

        # Clean up all worker directories in parallel
        def make_cleanup_task(wid: int) -> Callable[[], None]:
            """Create a cleanup task function for the given worker ID."""
            return lambda: cleanup_single_worker(wid)

        tasks = [make_cleanup_task(wid) for wid in self.worker_ids()]
        run_in_parallel(tasks, log=self.log)
        self.worker_paths = []

    def run_parallel(
        self,
        test_batches: List[List[str]],
        log_path: Path,
        result: TestResult,
        test_section: str,
        timeout: int,
        test_group: str = "",
        run_id_prefix: str = "worker",
    ) -> List["XfstestsRunResult"]:
        """
        Execute xfstests in parallel across all workers.

        Args:
            test_batches: List of test lists, one per worker (from split_tests())
            log_path: Path where xfstests logs will be saved
            result: LISA TestResult object for subtest reporting
            test_section: Test section name (e.g., "cifs", "ext4")
            timeout: Total timeout in seconds (will be divided among workers)
            test_group: Test group (e.g., "generic/quick"), empty for explicit tests
            run_id_prefix: Prefix for worker run IDs (default: "worker")

        Returns:
            List of XfstestsRunResult objects, one per worker
        """
        if not self.worker_paths:
            raise LisaException(
                "No worker paths available. Call create_workers() first."
            )

        if len(test_batches) != self.worker_count:
            raise LisaException(
                f"Batch count ({len(test_batches)}) != "
                f"worker count ({self.worker_count})"
            )

        # Calculate per-worker timeout:
        # (total - buffer) / workers + padding per worker
        # Example: (14400 - 60) / 4 + 30 = 3615 seconds per worker
        worker_timeout = (
            timeout - PARALLEL_TIMEOUT_BUFFER
        ) // self.worker_count + PARALLEL_TIMEOUT_PADDING

        def run_worker(
            worker_id: int,
            tests: List[str],
            worker_path: PurePath,
        ) -> "XfstestsRunResult":
            """Execute xfstests for a single worker (execution only)."""
            run_id = f"{run_id_prefix}_{worker_id}"
            self.log.info(
                f"Worker {worker_id}: Starting {len(tests)} tests from {worker_path}"
            )
            test_cases_str = " ".join(tests)

            # Build the check command the same way run_test() does,
            # but call _execute_test() directly - no result collection.
            # Result collection happens in Phase 2 (sequential).
            cmd = ""
            if test_group:
                cmd += f" -g {test_group}"
            if test_section:
                cmd += f" -s {test_section}"
            cmd += " -E exclude.txt"
            if test_cases_str:
                cmd += f" {test_cases_str}"
            console_log_name = f"xfstest_{run_id}.log"
            cmd += f" > {console_log_name} 2>&1"
            check_cmd = f"{worker_path}/check{cmd}"

            worker_result = self.xfstests._execute_test(
                check_cmd=check_cmd,
                working_path=worker_path,
                run_id=run_id,
                test_section=test_section,
                timeout=worker_timeout,
            )
            self.log.info(f"Worker {worker_id}: Execution completed")
            return worker_result

        # Create task list for parallel execution
        tasks: List[Callable[[], "XfstestsRunResult"]] = []
        # Track the worker path for each queued task so Phase 2 can map results
        # back to the right worker directory. Empty batches are skipped here, so
        # a positional index into worker_paths would misalign; keep the paths
        # alongside the tasks and zip them with the results instead.
        queued_paths: List[PurePath] = []
        for worker_id, batch in enumerate(test_batches, start=1):
            if batch:
                worker_path = self.worker_paths[worker_id - 1]
                tasks.append(partial(run_worker, worker_id, batch, worker_path))
                queued_paths.append(worker_path)
                self.log.debug(
                    f"Worker {worker_id}: Queued {len(batch)} tests: "
                    f"{batch[:3]}{'...' if len(batch) > 3 else ''}"
                )

        # Phase 1: Execute all workers in parallel (no SSH-heavy result collection)
        self.log.info(f"Starting {len(tasks)} parallel xfstests workers...")
        execution_results = list(run_in_parallel(tasks, log=self.log))
        self.log.info(
            "All parallel workers completed execution. "
            "Collecting results sequentially..."
        )

        # Phase 2: Collect results sequentially to avoid SSH channel deadlock.
        # check_test_results() makes many SSH calls (shell.exists, Cat.run,
        # shell.copy_back) that deadlock when multiple threads compete for
        # SSH channels. Running them one at a time is safe.
        # run_in_parallel preserves input order, so queued_paths[i] matches
        # execution_results[i]; zip them so each result maps to its own worker
        # directory even when some batches were empty.
        final_results: List["XfstestsRunResult"] = []
        for worker_path, exec_result in zip(queued_paths, execution_results):
            if not exec_result.success:
                # Execution error occurred - skip result collection.
                # The failure is escalated later by aggregate_results(), so log
                # at info here rather than warning.
                self.log.info(
                    f"[{exec_result.run_id}] Skipping result collection "
                    f"due to execution error: {exec_result.fail_info}"
                )
                final_results.append(exec_result)
                continue

            # Log names are derived from the run_id; worker_path comes from the
            # queued_paths list paired with this result above.
            console_log_name = f"xfstest_{exec_result.run_id}.log"
            check_log_name = f"check_{exec_result.run_id}.log"

            # Collect results sequentially for this worker
            try:
                self.log.debug(
                    f"[{exec_result.run_id}] Collecting results from {worker_path}"
                )
                final_result = self.xfstests.check_test_results(
                    log_path=log_path,
                    test_section=test_section or "generic",
                    result=result,
                    console_log_name=console_log_name,
                    check_log_name=check_log_name,
                    run_id=exec_result.run_id,
                    xfstests_path=worker_path,
                )
                final_results.append(final_result)
            except Exception as e:
                self.log.error(f"[{exec_result.run_id}] Result collection failed: {e}")
                exec_result.success = False
                exec_result.fail_info = f"Result collection error: {e}"
                final_results.append(exec_result)

        self.log.info(f"Result collection complete for {len(final_results)} workers")
        return final_results

    def aggregate_results(
        self,
        worker_results: List["XfstestsRunResult"],
        raise_on_failure: bool = True,
    ) -> tuple[int, int, bool]:
        """
        Aggregate and log results from all workers.

        Args:
            worker_results: List of results from run_parallel()
            raise_on_failure: If True, raises LisaException when any tests fail

        Returns:
            Tuple of (total_passed, total_failed, any_failures)

        Raises:
            LisaException: If raise_on_failure=True and any worker failed
        """
        total_passed = 0
        total_failed = 0
        total_skipped = 0
        total_expunged = 0
        any_failures = False

        for worker_result in worker_results:
            skipped = worker_result.skipped_count + worker_result.expunged_count
            total_skipped += worker_result.skipped_count
            total_expunged += worker_result.expunged_count
            if worker_result.success:
                self.log.info(
                    f"Worker {worker_result.run_id}: PASSED "
                    f"({worker_result.total_count} tests, "
                    f"{skipped} skipped "
                    f"({worker_result.expunged_count} expunged))"
                )
                total_passed += worker_result.total_count
            else:
                self.log.error(
                    f"Worker {worker_result.run_id}: FAILED "
                    f"({worker_result.fail_count}/{worker_result.total_count} "
                    f"tests failed, {skipped} skipped "
                    f"({worker_result.expunged_count} expunged))"
                )
                total_passed += worker_result.total_count - worker_result.fail_count
                total_failed += worker_result.fail_count
                any_failures = True

        total_skipped_all = total_skipped + total_expunged
        self.log.info(
            f"Parallel xfstests summary: {total_passed} passed, "
            f"{total_failed} failed, {total_skipped_all} skipped "
            f"({total_expunged} expunged) across {len(worker_results)} workers"
        )

        # Raise if any worker failed and raise_on_failure is True
        if any_failures and raise_on_failure:
            failed_results = [r for r in worker_results if not r.success]
            total_tests = sum(r.total_count for r in worker_results)
            all_fail_cases: List[str] = []
            for r in failed_results:
                all_fail_cases.extend(r.fail_cases)
            combined_fail_info = "\n\n".join(
                r.get_failure_message() for r in failed_results
            )
            raise LisaException(
                f"Parallel xfstests failed: {total_failed} of {total_tests} "
                f"tests failed across {len(failed_results)} workers.\n\n"
                f"Failed test cases: {all_fail_cases}\n\n"
                f"Details:\n{combined_fail_info}"
            )

        return total_passed, total_failed, any_failures


class Xfstests(Tool):
    """
    Xfstests - Filesystem testing tool.
    installed (default) from https://git.kernel.org/pub/scm/fs/xfs/xfstests-dev.git
    Mirrored daily from kernel.org repository.
    For details, refer to https://github.com/kdave/xfstests/blob/master/README
    """

    # xfstests captures MOUNT_PROG while loading common/config. A worker-local
    # executable named "mount", first on PATH, makes later remounts go through
    # the configured Azure mount helper.
    MOUNT_WRAPPER_NAME = "mount"
    MOUNT_WRAPPER_PATH = Path(__file__).parent / "scripts" / "mount_wrapper.sh"

    # This is the default repo and branch for xfstests.
    # Override per node via node.tools.get(Xfstests, repo=..., branch=...).
    repo = "https://git.kernel.org/pub/scm/fs/xfs/xfstests-dev.git"
    branch = ""  # empty = not specified; resolved in _install()
    # This hash table contains recommended tags for different OS versions
    # that require specific xfstests versions due to build or compatibility issues.
    # NOTE: Most distros should work with master branch after the autoreconf fix.
    # Only add entries here for distros that have confirmed issues with master.
    # The format for key is either "<vendor>_<release>" or "<vendor>_<major>
    # NOTE: The vendor field is case sensitive.
    # This information is derived from node.os.information
    # Logic : the method "get_os_id_version" will return a string
    # in the format "<vendor>_<release>"
    # Example: "SLES_15.5"
    # Alternatively, a partial lookup for SLES_15.5 can be done against a key
    # such as "SLES_15" which is used to encompass all SLES 15.x releases.
    # If you have a specific version of OS with known major and minor version,
    # please ensure it's added to the top of the hash table above partial match keys
    # This string is used to lookup the recommended key-value pair from
    # the hash table. If a match is found, the value is used as the
    # recommended tag for the OS version.
    # If the OS Version is not detected, the method "get_os_id_version" will return
    # "unknown" and a corresponding value will be used from the hash table.
    # If the OS Version is not found in the hash table, the "master" branch
    # will be used. A user-specified branch (runbook variable xfstests_branch)
    # always takes precedence over this table.
    # NOTE: This table is retained for fallback purposes. Add distros here only
    # if they fail to build with master branch even after running autoreconf.
    os_recommended_tags: Dict[str, str] = {
        # Older RHEL/CentOS 7.x may have toolchain issues with master
        "Red Hat_7": "v2024.02.09",
        "CentOS_7": "v2024.02.09",
        # SLES versions with kernel header incompatibilities (rw_hint.c issue)
        "SLES_15.5": "v2025.04.27",
        "SLES_12.5": "v2024.12.22",
        "unknown": "v2024.02.09",  # Default tag for distros that cannot be identified
    }
    # for all other distros not part of the above hash table,
    # the "master" branch will be used (see _install)
    # these are dependencies for xfstests. Update on regular basis.
    common_dep = [
        "acl",
        "attr",
        "automake",
        "bc",
        "cifs-utils",
        "dos2unix",
        "dump",
        "e2fsprogs",
        "e2fsprogs-devel",
        "gawk",
        "gcc",
        "libtool",
        "lvm2",
        "make",
        "parted",
        "quota",
        "quota-devel",
        "sed",
        "xfsdump",
        "xfsprogs",
        "indent",
        "python",
        "fio",
        "dbench",
        "autoconf",
        "pkg-config",  # Required for autoreconf to expand PKG_CHECK_MODULES macros
    ]
    debian_dep = [
        "exfatprogs",
        "f2fs-tools",
        "ocfs2-tools",
        "udftools",
        "xfsdump",
        "xfslibs-dev",
        "dbench",
        "libacl1-dev",
        "libaio-dev",
        "libcap-dev",
        "libgcrypt20-dev",
        "libgdbm-dev",
        "libtool-bin",
        "liburing-dev",
        "libuuid1",
        "psmisc",
        "python3",
        "uuid-dev",
        "uuid-runtime",
        "linux-headers-generic",
        "sqlite3",
        "libgdbm-compat-dev",
    ]
    fedora_dep = [
        "btrfs-progs",
        "byacc",
        "exfatprogs",
        "f2fs-tools",
        "gcc-c++",
        "gdbm-devel",
        "kernel-devel",
        "libacl-devel",
        "libaio-devel",
        "libcap-devel",
        "libtool",
        "liburing-devel",
        "libuuid-devel",
        "ocfs2-tools",
        "pkgconfig",  # pkg-config for RHEL/Fedora (alternative: pkgconf-pkg-config)
        "psmisc",
        "python3",
        "sqlite",
        "udftools",
        "xfsprogs-devel",
    ]
    suse_dep = [
        "btrfsprogs",
        "duperemove",
        "libacl-devel",
        "libaio-devel",
        "libattr-devel",
        "libbtrfs-devel",
        "libcap",
        "libcap2",
        "libcap-devel",
        "libtool",
        "liburing-devel",
        "libuuid-devel",
        "sqlite3",
        "xfsprogs-devel",
    ]
    mariner_dep = [
        "python-iniparse",
        "libacl-devel",
        "libaio-devel",
        "libattr-devel",
        "sqlite",
        "xfsprogs-devel",
        "zlib-devel",
        "trfs-progs-devel",
        "diffutils",
        "btrfs-progs",
        "btrfs-progs-devel",
        "gcc",
        "binutils",
        "kernel-headers",
        "util-linux-devel",
        "psmisc",
        "perl-CPAN",
    ]
    # CBL Mariner >= 4.0.0 Dependencies
    mariner_4_dep = [
        "libattr-devel",
        "binutils",
        "kernel-headers",
        "perl-CPAN",
        "diffutils",
        "btrfs-progs-devel",
        "zlib-ng-compat-devel",
        "libblkid-devel",
        "libmount-devel",
        "pkgconf-pkg-config",
    ]
    # Regular expression for parsing xfstests output
    # Example:
    # Passed all 35 tests
    __all_pass_pattern = re.compile(
        r"([\w\W]*?)Passed all (?P<pass_count>\d+) tests", re.MULTILINE
    )
    # Example:
    # Failed 22 of 514 tests
    __fail_pattern = re.compile(
        r"([\w\W]*?)Failed (?P<fail_count>\d+) of (?P<total_count>\d+) tests",
        re.MULTILINE,
    )
    # Example:
    # Failures: generic/079 generic/193 generic/230 generic/256 generic/314 generic/317 generic/318 generic/355 generic/382 generic/523 generic/536 generic/553 generic/554 generic/565 generic/566 generic/587 generic/594 generic/597 generic/598 generic/600 generic/603 generic/646 # noqa: E501
    __fail_cases_pattern = re.compile(
        r"([\w\W]*?)Failures: (?P<fail_cases>.*)",
        re.MULTILINE,
    )
    # Example:
    # Ran: generic/001 generic/002 generic/003 ...
    __all_cases_pattern = re.compile(
        r"([\w\W]*?)Ran: (?P<all_cases>.*)",
        re.MULTILINE,
    )
    # Example:
    # Not run: generic/110 generic/111 generic/115 ...
    __not_run_cases_pattern = re.compile(
        r"([\w\W]*?)Not run: (?P<not_run_cases>.*)",
        re.MULTILINE,
    )
    # Example:
    # generic/001	[expunged]
    __expunged_case_pattern = re.compile(r"(?P<case>[\w/]+)\s+\[expunged\]")

    @property
    def command(self) -> str:
        # The command is not used
        # _check_exists is overwritten to check tool existence
        return (
            f"{str(self.get_tool_path(use_global=True))}/"
            f"{self.get_xfstests_repo_name()}/check"
        )

    @property
    def can_install(self) -> bool:
        return True

    @property
    def dependencies(self) -> List[Type[Tool]]:
        return [Git, Make]

    def run_test(
        self,
        log_path: Path,
        result: "TestResult",
        test_section: str = "",
        test_group: str = "generic/quick",
        data_disk: str = "",
        test_cases: str = "",
        timeout: int = 14400,
    ) -> None:
        """About: This method runs XFSTest on a given node with the specified
        test group and test cases
        Parameters:
        log_path (Path): (Mandatory)The path where the xfstests logs will be saved
        result (TestResult): (Mandatory The LISA test result object to which the
            subtest results will be sent
        test_section (Str): (Optional)The test section name to be used for testing.
            Defaults to empty string. If not specified, xfstests will use environment
            variables and any first entries in local.config to run tests
            note: if specified, test_section must exist in local.config. There is no
            local checks in code
        test_group (str): The test group to be used for testing. Defaults to
            generic/quick. test_group signifies the basic mandatory tests to run.
            Normally this is <Filesystem>/quick but can be any one of the values from
            groups.list in tests/<filesystem> directory.
            If passed as "", it will be ignored and xfstests will run all tests.
        data_disk(st): The data disk device ID used for testing as scratch and mount
            space
        test_cases(str): Intended to be used in conjunction with test_group.
            This is a space separated list of test cases to be run. If passed as "",
            it will be ignored. test_cases signifies additional cases to be run apart
            from the group tests and exclusion list from exclude.txt previously
            generated and put in the tool path. Its usefull for mixing and matching
            test cases from different file systems, example xfs tests and generic tests.
        timeout(int): The time in seconds after which the test run will be timed out.
            Defaults to 4 hours.
        Example:
        xfstest.run_test(
            log_path=Path("/tmp/xfstests"),
            result=test_result,
            test_section="ext4"
            test_group="generic/quick",
            data_disk="/dev/sdd",
            test_cases="generic/001 generic/002",
            timeout=14400,
        )
        """
        # Note : the sequence is important here.
        # Do not rearrange !!!!!
        # Refer to xfstests-dev guide on https://github.com/kdave/xfstests

        # Test if exclude.txt exists
        xfstests_path = self.get_xfstests_path()
        exclude_file_path = xfstests_path.joinpath("exclude.txt")
        if self.node.shell.exists(exclude_file_path):
            exclude_file = True
        else:
            exclude_file = False
        cmd = ""
        if test_group:
            cmd += f" -g {test_group}"
        if test_section:
            cmd += f" -s {test_section}"
        if exclude_file:
            cmd += " -E exclude.txt"
        if test_cases:
            cmd += f" {test_cases}"
        # Finally
        cmd += " > xfstest.log 2>&1"

        # run ./check command
        process = self.run_async(
            cmd,
            sudo=True,
            shell=True,
            force_run=True,
            cwd=self.get_xfstests_path(),
        )

        pgrep = self.node.tools[Pgrep]
        # this is the actual process name, when xfstests runs.
        # monitor till process completes or timesout
        try:
            pgrep.wait_processes("check", timeout=timeout)
        finally:
            # On timeout wait_processes() only raises; the check process keeps
            # running and holds the test/scratch mounts, wedging after_case
            # cleanup. Kill the async handle so the mounts are free before we
            # collect results.
            if process.is_running():
                process.kill()
            run_result = self.check_test_results(
                log_path=log_path,
                test_section=test_section if test_section else "generic",
                result=result,
                data_disk=data_disk,
            )
        if not run_result.success:
            raise LisaException(
                f"Fail {run_result.fail_count} cases of total "
                f"{run_result.total_count}, "
                f"\n\nfail cases: {run_result.fail_cases}, "
                f"\n\ndetails: \n\n{run_result.fail_info}, \n\nplease investigate."
            )

    def _execute_test(
        self,
        check_cmd: str,
        working_path: PurePath,
        run_id: str,
        test_section: str,
        timeout: int,
    ) -> XfstestsRunResult:
        """Execute the xfstests check command and return a basic result.

        This is the execution-only portion: it runs the command and captures
        whether execution itself succeeded. It does NOT collect/parse results
        (that's check_test_results()). This separation allows run_parallel()
        to execute all workers in parallel, then collect results sequentially
        to avoid SSH channel deadlock.
        """
        run_result = XfstestsRunResult(run_id=run_id, test_section=test_section)
        try:
            self._log.debug(
                f"[{run_id}] Executing xfstests: {check_cmd[:100]}..."
                if len(check_cmd) > 100
                else f"[{run_id}] Executing xfstests: {check_cmd}"
            )
            self.node.execute(
                check_cmd,
                sudo=True,
                shell=True,
                cwd=working_path,
                timeout=timeout,
                update_envs={"PATH": f"{working_path}:$PATH"},
            )
            self._log.debug(f"[{run_id}] xfstests execution completed")
        except Exception as e:
            self._log.error(f"[{run_id}] xfstests execution failed: {e}")
            run_result.success = False
            run_result.fail_info = f"Execution error: {e}"
        return run_result

    def __init__(
        self, node: Node, *args: Any, repo: str = "", branch: str = "", **kwargs: Any
    ) -> None:
        super().__init__(node, *args, **kwargs)
        # Instance attributes, so concurrent cases never share them via the class.
        if repo:
            self.repo = repo
        if branch:
            self.branch = branch

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._code_path = (
            self.get_tool_path(use_global=True) / self.get_xfstests_repo_name()
        )

    def _install_dep(self) -> None:
        """
        About: This method will install dependencies based on OS.
        Dependencies are fetched from the common arrays such as
        common_dep, debian_dep, fedora_dep, suse_dep, mariner_dep.
        If the OS is not supported, a LisaException is raised.
        """
        posix_os: Posix = cast(Posix, self.node.os)
        # install dependency packages
        package_list = []
        package_list.extend(self.common_dep)
        if isinstance(self.node.os, Redhat):
            package_list.extend(self.fedora_dep)
        elif isinstance(self.node.os, Debian):
            if (
                isinstance(self.node.os, Ubuntu)
                and self.node.os.information.version < "18.4.0"
            ):
                raise UnsupportedDistroException(self.node.os)
            package_list.extend(self.debian_dep)
        elif isinstance(self.node.os, Suse):
            package_list.extend(self.suse_dep)
        elif isinstance(self.node.os, CBLMariner):
            if self.node.os.information.version >= "4.0.0":
                package_list.extend(self.fedora_dep)
                package_list.extend(self.mariner_4_dep)
            else:
                package_list.extend(self.mariner_dep)
        else:
            raise LisaException(
                f"Current distro {self.node.os.name} doesn't support xfstests."
            )

        # Filter packages to only those available in the repo, then batch install.
        # This is significantly faster than installing one-by-one as it reduces
        # SSH command overhead from ~100 commands to ~52 for 50 packages.
        available_packages = [
            pkg for pkg in package_list if posix_os.is_package_in_repo(pkg)
        ]
        if available_packages:
            posix_os.install_packages(available_packages)
        # fix compile issue on RHEL/CentOS 7.x
        if (
            isinstance(self.node.os, Redhat)
            and self.node.os.information.version < "8.0.0"
        ):
            if isinstance(self.node.os, Oracle):
                posix_os.install_packages("oracle-softwarecollection-release-el7")
            else:
                arch = self.node.os.get_kernel_information().hardware_platform
                if arch == "x86_64":
                    xfsprogs_version = posix_os.get_package_information("xfsprogs")
                    # 4.5.0-20.el7.x86_64
                    version_string = ".".join(map(str, xfsprogs_version[:3])) + str(
                        xfsprogs_version[4]
                    )
                    # try to install the compatible version of xfsprogs-devel with
                    # xfsprogs package
                    posix_os.install_packages(f"xfsprogs-devel-{version_string}")
                    # check if xfsprogs-devel is installed successfully
                    assert_that(posix_os.package_exists("xfsprogs-devel")).described_as(
                        "xfsprogs-devel is not installed successfully, please check "
                        "whether it is available in the repo, and the available "
                        "versions are compatible with xfsprogs package."
                    ).is_true()

                posix_os.install_packages(packages="centos-release-scl")
            posix_os.install_packages(
                packages="devtoolset-7-gcc*", extra_args=["--skip-broken"]
            )
            # Only redirect /bin/gcc to the SCL toolchain if devtoolset-7 actually
            # installed and the arch-specific binary is present. CentOS 7 SCL
            # mirrors are EOL (mirrorlist.centos.org no longer resolves) so
            # devtoolset-7 install can silently fail with --skip-broken; in that
            # case we must keep the base gcc rather than replace it with a
            # dangling symlink. Also pick the right arch (aarch64 vs x86_64).
            if posix_os.package_exists("devtoolset-7-gcc"):
                arch = self.node.os.get_kernel_information().hardware_platform
                scl_gcc = f"/usr/bin/{arch}-redhat-linux-gcc"
                if self.node.shell.exists(PurePosixPath(scl_gcc)):
                    self.node.execute("rm -f /bin/gcc", sudo=True, shell=True)
                    self.node.execute(
                        f"ln -s {scl_gcc} /bin/gcc",
                        sudo=True,
                        shell=True,
                    )
        # fix compile issue on SLES12SP5
        if (
            isinstance(self.node.os, Suse)
            and self.node.os.information.version < "15.0.0"
        ):
            posix_os.install_packages(packages="gcc5")
            self.node.execute("rm -rf /usr/bin/gcc", sudo=True, shell=True)
            self.node.execute(
                "ln -s /usr/bin/gcc-5 /usr/bin/gcc",
                sudo=True,
                shell=True,
            )

    def _add_test_users(self) -> None:
        # prerequisite for xfstesting
        # these users are used in the test code
        # refer https://github.com/kdave/xfstests
        self.node.execute("useradd -m fsgqa", sudo=True)
        self.node.execute("groupadd fsgqa", sudo=True)
        self.node.execute("useradd 123456-fsgqa", sudo=True)
        self.node.execute("useradd fsgqa2", sudo=True)

    def _install(
        self,
        branch: str = "",
        repo: str = "",
    ) -> bool:
        """
        About:This method will download and install XFSTest on a given node.
        Supported OS are Redhat, Debian, Suse, Ubuntu and CBLMariner3.
        Dependencies are installed based on the OS type from _install_dep method.
        The test users are added to the node using _add_test_users method.
        This method allows you to specify custom repo and branch for xfstest.
        Branch resolution order: branch argument -> self.branch (user-specified)
        -> os_recommended_tags (exact, then prefix match) -> "master".
        Repo defaults to self.repo.
        Example:
        xfstest._install(
                         branch="master",
                         repo="https://git.kernel.org/pub/scm/fs/xfs/xfstests-dev.git"
        )
        """
        # explicit argument -> user-specified self.branch -> OS recommended tag
        branch = branch or self.branch
        if not branch:
            os_id_version = self.get_os_id_version()
            # First try full match
            if os_id_version in self.os_recommended_tags:
                branch = self.os_recommended_tags[os_id_version]
            else:
                # Try partial match - check if any key is a prefix of os_id_version
                # example: "Ubuntu_20.04" match with "Ubuntu_20" from hash table.
                branch = "master"  # default fallback
                for key in self.os_recommended_tags:
                    if os_id_version.startswith(key):
                        branch = self.os_recommended_tags[key]
                        # match found, break loop and exit conditional block
                        break
        repo = repo or self.repo
        self._install_dep()
        self._add_test_users()
        tool_path = self.get_tool_path(use_global=True)
        git = self.node.tools[Git]
        git.clone(url=repo, cwd=tool_path, ref=branch)
        make = self.node.tools[Make]
        code_path = tool_path.joinpath(self.get_xfstests_repo_name())

        # Remove source files that have kernel header compatibility issues.
        # splice2pipe.c and rw_hint.c use kernel macros that may not exist
        # in older kernel headers (e.g., RWH_WRITE_LIFE_NOT_SET on SLES 15 SP5).
        # fs-monitor.c uses fanotify FID APIs (FAN_REPORT_FID,
        # fanotify_event_info_fid, fanotify_event_info_header) added in Linux
        # 5.1 / glibc 2.31, missing on RHEL/Rocky/CentOS 8 (glibc 2.28).
        files_to_remove = ["splice2pipe", "rw_hint", "fs-monitor"]
        for file_name in files_to_remove:
            self.node.tools[Rm].remove_file(str(code_path / "src" / f"{file_name}.c"))
            self.node.tools[Sed].substitute(
                regexp=file_name,
                replacement="",
                file=str(code_path / "src" / "Makefile"),
            )

        # Regenerate configure script to fix PKG_CHECK_MODULES macro expansion issue.
        # The pre-generated configure script in xfstests-dev git repo may have
        # unexpanded PKG_CHECK_MODULES macros if it was generated without pkg-config.
        # Running autoreconf ensures the macros are properly expanded.
        self.node.execute(
            "autoreconf -fi",
            cwd=code_path,
            sudo=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                "autoreconf failed. Ensure autoconf, automake, libtool, "
                "and pkg-config are installed."
            ),
        )

        # Copy xfstests' custom install-sh script to the root directory.
        # The xfstests project uses its own install-sh (different from autotools)
        # located in include/install-sh. This script is referenced by Makefiles
        # in subdirectories and must be in the root for 'make install' to work.
        # See xfstests Makefile 'configure' target:
        # https://github.com/kdave/xfstests/blob/main/Makefile#L72
        self.node.execute(
            "cp include/install-sh .",
            cwd=code_path,
            sudo=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                "Failed to copy include/install-sh to root directory."
            ),
        )

        # Copy config.sub and config.guess from automake to the xfstests root.
        # Some distros (like SLES) don't have autoreconf copy these files
        # automatically. The configure script needs these files to determine
        # the build system type. We find and copy them from automake's share dir.
        # Note: Using shell=True for glob expansion to handle different automake
        # version directories (e.g., automake-1.15.1, automake-1.16.5).
        self.node.execute(
            "cp /usr/share/automake-*/config.sub "
            "/usr/share/automake-*/config.guess .",
            cwd=code_path,
            sudo=True,
            shell=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                "Failed to copy config.sub/config.guess from automake. "
                "Ensure automake is installed."
            ),
        )

        make.make_install(code_path)
        return True

    def get_xfstests_path(self) -> PurePath:
        return self._code_path

    def create_worker_copy(
        self,
        worker_id: int,
        base_dir: str = "/tmp",
    ) -> PurePath:
        """
        Create an isolated copy of the xfstests directory for a worker.

        When running multiple xfstests instances in parallel, each instance needs
        its own directory copy to avoid shared state conflicts. The xfstests tool
        uses several files in its working directory that cause race conditions:
        - results/check.log: Test results log
        - check.time: Timing information
        - results/{section}/: Test output files

        This method creates a full copy of the xfstests installation at
        {base_dir}/xfs_worker_{worker_id} for isolated parallel execution.

        Args:
            worker_id: Unique identifier for this worker (1-based)
            base_dir: Base directory for worker copies (default: /tmp)

        Returns:
            PurePath: Path to the worker's xfstests directory copy
        """
        # Use PurePosixPath since the remote machine is Linux
        # PurePath would use backslashes on Windows host, breaking Linux paths
        worker_path = PurePosixPath(f"{base_dir}/xfs_worker_{worker_id}")
        source_path = self.get_xfstests_path()

        self._log.debug(f"Creating worker {worker_id} xfstests copy at {worker_path}")

        # Combine all setup commands into a single SSH session to minimize
        # concurrent SSH channel usage. When create_workers() runs all workers
        # in parallel via run_in_parallel(), each separate node.execute() call
        # opens a new SSH channel. With 8 workers × 4 commands = 32 simultaneous
        # channels, this exceeds the SSH server's MaxSessions limit (default 10),
        # causing ChannelException(2, 'Connect failed').
        # By combining into one command, each worker uses only 1 channel.
        combined_cmd = (
            f"rm -rf {worker_path} && "
            f"mkdir -p {base_dir} && "
            f"cp -a {source_path} {worker_path} && "
            f"chmod -R a+rwx {worker_path}"
        )
        result = self.node.execute(
            combined_cmd,
            sudo=True,
            shell=True,
            timeout=300,  # Copy can take time for large directories
        )
        if result.exit_code != 0:
            raise LisaException(
                f"Failed to create worker {worker_id} copy: {result.stderr}"
            )

        self._log.debug(f"Worker {worker_id} xfstests copy created at {worker_path}")
        return worker_path

    def cleanup_worker_copy(
        self,
        worker_id: int,
        base_dir: str = "/tmp",
    ) -> None:
        """
        Remove a worker's xfstests directory copy.

        Args:
            worker_id: Unique identifier for the worker
            base_dir: Base directory containing worker copies (default: /tmp)
        """
        worker_path = f"{base_dir}/xfs_worker_{worker_id}"
        self._log.debug(f"Cleaning up worker {worker_id} directory: {worker_path}")
        self.node.execute(f"rm -rf {worker_path}", sudo=True)

    def get_xfstests_repo_name(self) -> str:
        repo = self.repo
        return os.path.basename(repo.rstrip("/")).removesuffix(".git")

    def set_local_config(
        self,
        file_system: str,
        scratch_dev: str,
        scratch_mnt: str,
        test_dev: str,
        test_folder: str,
        test_section: str = "",
        mount_opts: str = "",
        testfs_mount_opts: str = "",
        additional_parameters: Optional[Dict[str, str]] = None,
        overwrite_config: bool = False,
        xfstests_path: Optional[PurePath] = None,
    ) -> None:
        """
        About: This method will create // append a local.config file in the install dir
        local.config is used by XFStest to set global as well as testgroup options
        Note:You can call this method multiple times to create multiple sections.
        The code does not checks for duplicate section names, so that is the users
        responsibility.
        Also take note of how options are carried between sectoins, that include the
        sections which are not going to be run.
        Recommend going through link:
        https://github.com/kdave/xfstests/blob/master/README.config-sections
        for more details on how to use local.config
        Parameters:
            scratch_dev (str)   : (M)The scratch device to be used for testing
            scratch_mnt (str)   : (M)The scratch mount point to be used for testing
            test_dev (str)      : (M)The test device to be used for testing
            test_folder (str)   : (M)The test folder to be used for testing
            file_system (str)   : (M)The filesystem type to be tested
            test_section (str)  : (O)The test group name to be used for testing.
                Defaults to the file_system
            mount_opts (str)    : (O)The mount options to be used for testing.
                Empty signifies disk target
            testfs_mount_opts (str): (O)The test filesystem mount options to be used for
                testing.Defaults to mount_opts
            additional_parameters (dict): (O)Additional parameters (dict) to be used for
                testing
            overwrite_config (bool): (O)If True, the existing local.config file will be
                overwritten
        Example:
        xfstest.set_local_config(
            scratch_dev="/dev/sdb",
            scratch_mnt="/mnt/scratch",
            test_dev="/dev/sdc",
            test_folder="/mnt/test",
            file_system="xfs",
            test_section="xfs-custom",
            mount_opts="noatime",
            testfs_mount_opts="noatime",
            additional_parameters={"TEST_DEV2": "/dev/sdd"},
            overwrite_config=True
            )
            Note: This method will by default enforce dmesg logging.
            Note2: Its imperitive that disk labels are set correctly for the tests
            to run.
            We highly advise to fetch the labels at runtime and not hardcode them.
            _prepare_data_disk() method in xfstesting.py is a good example of this.
            Note3: The test folder should be created before running the tests.
            All tests will have a corresponding dmesg log file in output folder.
            xfstests_path (PurePath): (O)Custom xfstests directory path for worker
                execution. If not provided, uses the default path from
                get_xfstests_path().
        """
        # Use custom path if provided, otherwise use default installation path
        working_path = xfstests_path if xfstests_path else self.get_xfstests_path()
        config_path = working_path / "local.config"
        # If overwrite is specified, remove the existing config file and start afresh
        if overwrite_config and self.node.shell.exists(config_path):
            self.node.shell.remove(config_path)
        # If groupname is not provided, use Filesystem name.
        # Warning !!!: if you create multiple sections,
        # you must specify unique group names for each
        if not test_section:
            test_section = file_system
        echo = self.node.tools[Echo]
        # create the core config section
        content = "\n".join(
            [
                f"[{test_section}]",
                f"FSTYP={file_system}",
                f"SCRATCH_DEV={scratch_dev}",
                f"SCRATCH_MNT={scratch_mnt}",
                f"TEST_DEV={test_dev}",
                f"TEST_DIR={test_folder}",
            ]
        )

        # if Mount options are provided, append to the end of 'content'
        if mount_opts:
            content += f"\nMOUNT_OPTIONS='{mount_opts}'"
        if testfs_mount_opts:
            content += f"\nTEST_FS_MOUNT_OPTS='{testfs_mount_opts}'"
        # if additional parameters are provided, append to the end of 'content'
        if additional_parameters is not None:
            for key, value in additional_parameters.items():
                content += f"\n{key}={value}"
        # Finally enable DMESG
        content += "\nKEEP_DMESG=yes"
        # Append to the file if exists, else create a new file if none
        echo.write_to_file(content, config_path, append=True)

    def set_excluded_tests(
        self,
        exclude_tests: str,
        xfstests_path: Optional[PurePath] = None,
    ) -> None:
        """
        About:This method will create an exclude.txt file with the provided test cases.
        The exclude.txt file is used by XFStest to exclude specific test cases from
        running.
        The method takes in the following parameters:
        exclude_tests: The test cases to be excluded from testing
        Parameters:
        exclude_tests (str): The test cases to be excluded from testing
        xfstests_path (PurePath): (O)Custom xfstests directory path for worker
            execution. If not provided, uses the default path from get_xfstests_path().
        Empty/whitespace exclude_tests removes any existing exclude.txt.
        Example Usage:
        xfstest.set_excluded_tests(exclude_tests="generic/001 generic/002")
        """
        # Use custom path if provided, otherwise use default installation path
        working_path = xfstests_path if xfstests_path else self.get_xfstests_path()
        exclude_file_path = working_path / "exclude.txt"
        # Always drop a stale exclude.txt (worker copies inherit it via cp -a);
        # check ignores a missing -E file, so an empty list excludes nothing.
        if self.node.shell.exists(exclude_file_path):
            self.node.shell.remove(exclude_file_path)

        exclude_list = exclude_tests.split()
        if exclude_list:
            # Write all exclusions in a single command for efficiency.
            # Previous implementation used one echo per test case, causing
            # 50+ SSH roundtrips for typical exclusion lists.
            # Now we join all tests with newlines and write once.
            content = "\n".join(exclude_list)
            echo = self.node.tools[Echo]
            echo.write_to_file(content, exclude_file_path, append=False)

    def _parse_xfstests_cases(
        self, raw_message: str, test_section: str
    ) -> Optional[tuple[List[str], List[str], List[str], List[str]]]:
        """Parse the Ran/Not run/Failures lines from xfstests output.

        Returns a (pass_cases, not_run_cases, fail_cases, expunged_cases)
        tuple, or None if no recognizable test output was produced (setup
        failure), in which case the caller should skip subtest notifications.
        """
        all_cases_match = self.__all_cases_pattern.match(raw_message)
        if not all_cases_match:
            # No "Ran:" line in the output. Either all selected tests were
            # expunged/skipped (not a failure), or xfstests failed during
            # setup (e.g., scratch device busy, mkfs failed).
            all_pass_match = self.__all_pass_pattern.match(raw_message)
            if all_pass_match and all_pass_match.group("pass_count") == "0":
                # All selected tests were expunged (or none were selected to
                # run). Report them as EXPUNGED rather than failing the run.
                expunged_cases = self.__expunged_case_pattern.findall(raw_message)
                if not expunged_cases:
                    self._log.info("No cases were selected to run")
                return [], [], [], expunged_cases

            self._log.info(
                f"No test cases found in xfstests output for '{test_section}'. "
                f"This may indicate a setup failure (e.g., scratch device busy). "
                f"Skipping subtest notifications."
            )
            return None

        all_cases = (all_cases_match.group("all_cases")).split()
        not_run_cases: List[str] = []
        not_run_match = self.__not_run_cases_pattern.match(raw_message)
        if not_run_match:
            not_run_cases = (not_run_match.group("not_run_cases")).split()
        fail_cases: List[str] = []
        fail_match = self.__fail_cases_pattern.match(raw_message)
        if fail_match:
            fail_cases = (fail_match.group("fail_cases")).split()
        not_run_cases_set = set(not_run_cases)
        fail_cases_set = set(fail_cases)
        pass_cases = [
            x
            for x in all_cases
            if x not in not_run_cases_set and x not in fail_cases_set
            # expunged cases aren't part of all_cases, so no need to filter
        ]
        return pass_cases, not_run_cases, fail_cases, []

    def _send_case_result_message(
        self,
        test_result: "TestResult",
        result: XfstestsResult,
        test_section: str,
        data_disk: str,
        raw_message: str,
        xfstests_path: Optional[PurePath],
    ) -> None:
        info: Dict[str, Any] = {"information": {}}
        if test_section:
            info["information"]["test_section"] = test_section
        if data_disk:
            info["information"]["data_disk"] = data_disk
        info["information"]["test_details"] = str(
            self.create_xfstest_stack_info(
                result.name,
                test_section,
                str(result.status.name),
                xfstests_path=xfstests_path,
            )
        )
        # Only PASSED tests prefix their message with a duration (e.g. "39s");
        # FAILED/SKIPPED messages carry no duration, so default to 0.0.
        subtest_duration: float = 0.0
        duration_match = re.match(r"^(\d+)s", result.message)
        if duration_match:
            subtest_duration = float(duration_match.group(1))

        send_sub_test_result_message(
            test_result=test_result,
            test_case_name=result.name,
            test_status=result.status,
            test_message=result.message,
            other_fields=info,
            subtest_duration=subtest_duration,
        )

    def create_send_subtest_msg(
        self,
        test_result: "TestResult",
        raw_message: str,
        test_section: str,
        data_disk: str,
        xfstests_path: Optional[PurePath] = None,
        run_result: Optional["XfstestsRunResult"] = None,
    ) -> None:
        """
        About:This method is internal to LISA and is not intended for direct calls.
        This method will create and send subtest results to the test result object.
        Parameters:
        test_result: The test result object to which the subtest results will be sent
        raw_message: The raw message from the xfstests output
        test_section: The test group name used for testing
        data_disk: The data disk used for testing. ( method is partially implemented )
        xfstests_path: Optional custom xfstests directory path. Used for parallel
            worker execution. If not provided, uses get_xfstests_path().
        run_result: Optional XfstestsRunResult to populate skipped/expunged counts.
        """
        parsed_cases = self._parse_xfstests_cases(raw_message, test_section)
        if parsed_cases is None:
            return
        pass_cases, not_run_cases, fail_cases, expunged_cases = parsed_cases

        # Populate skipped/expunged counts on run_result if provided
        if run_result is not None:
            run_result.skipped_count = len(not_run_cases)
            run_result.expunged_count = len(expunged_cases)

        # Order matters: fail -> pass -> not_run -> expunged is the emission
        # sequence consumers expect.
        cases_by_status = [
            (fail_cases, TestStatus.FAILED),
            (pass_cases, TestStatus.PASSED),
            (not_run_cases, TestStatus.SKIPPED),
            (expunged_cases, TestStatus.EXPUNGED),
        ]
        for cases, status in cases_by_status:
            for case in cases:
                result = XfstestsResult(
                    name=case,
                    status=status,
                    message=self.extract_case_content(case, raw_message),
                )
                self._send_case_result_message(
                    test_result,
                    result,
                    test_section,
                    data_disk,
                    raw_message,
                    xfstests_path,
                )

    def _file_exists_with_timeout(self, path: PurePath, timeout: int = 60) -> bool:
        """
        Check if a file exists on the remote node with a timeout.

        Uses node.execute() with 'test -e' instead of shell.exists() to avoid
        indefinite blocking when multiple parallel workers access the same node.
        The shell.exists() method uses SFTP operations that can deadlock when
        the SSH connection pool is contended by concurrent threads.

        Args:
            path: Path to check on the remote node
            timeout: Maximum seconds to wait (default 60)

        Returns:
            True if file exists, False otherwise
        """
        result = self.node.execute(
            f"test -e {path}",
            shell=True,
            timeout=timeout,
            expected_exit_code=None,  # Don't fail on non-zero exit
        )
        return result.exit_code == 0

    def check_test_results(
        self,
        log_path: Path,
        test_section: str,
        result: "TestResult",
        data_disk: str = "",
        console_log_name: str = "xfstest.log",
        check_log_name: str = "check.log",
        run_id: str = "",
        xfstests_path: Optional[PurePath] = None,
    ) -> XfstestsRunResult:
        """
        About: This method is intended to be called by run_test method only.
        This method will check the xfstests output and send subtest results
        to the test result object.
        This method depends on create_send_subtest_msg method to send
        subtest results.
        Parameters:
        log_path: The path where the xfstests logs will be saved
        test_section: The test group name used for testing
        result: The test result object to which the subtest results will be sent
        data_disk: The data disk used for testing ( Method partially implemented )
        console_log_name: The name of the console log file (default: xfstest.log)
            Used to support multiple concurrent xfstests instances with unique
            log files.
        check_log_name: The name of the check log file (default: check.log)
            Used to support multiple concurrent xfstests instances with unique
            check log files.
        run_id: Unique identifier for this test run (used in result object)
        xfstests_path: Optional custom xfstests directory path for worker execution.
            If not provided, uses the default path from get_xfstests_path().
        Returns:
            XfstestsRunResult: Object containing success status and failure details.
        """
        # Use custom path if provided, otherwise use default installation path
        working_path = xfstests_path if xfstests_path else self.get_xfstests_path()
        console_log_results_path = working_path / console_log_name
        results_path = working_path / "results/check.log"
        fail_cases_list: List[str] = []
        run_result = XfstestsRunResult(
            run_id=run_id or test_section,
            test_section=test_section,
        )
        try:
            # Use _file_exists_with_timeout instead of shell.exists() to avoid
            # indefinite blocking in parallel execution scenarios
            if not self._file_exists_with_timeout(console_log_results_path):
                raise LisaException(
                    f"Console log path {console_log_results_path} doesn't exist, "
                    "please check testing runs well or not."
                )
            else:
                # Add explicit timeout to prevent blocking in parallel execution
                log_result = self.node.tools[Cat].run(
                    str(console_log_results_path),
                    force_run=True,
                    sudo=True,
                    timeout=120,
                )
                log_result.assert_exit_code()
                ansi_escape = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
                raw_message = ansi_escape.sub("", log_result.stdout)
                self.create_send_subtest_msg(
                    test_result=result,
                    raw_message=raw_message,
                    test_section=test_section,
                    data_disk=data_disk,
                    xfstests_path=working_path,
                    run_result=run_result,
                )

            # Use _file_exists_with_timeout instead of shell.exists() to avoid
            # indefinite blocking in parallel execution scenarios
            if not self._file_exists_with_timeout(results_path):
                raise LisaException(
                    f"Result path {results_path} doesn't exist, please check testing"
                    " runs well or not."
                )
            else:
                # Add explicit timeout to prevent blocking in parallel execution
                results = self.node.tools[Cat].run(
                    str(results_path),
                    force_run=True,
                    sudo=True,
                    timeout=120,
                )
                results.assert_exit_code()
                pass_match = self.__all_pass_pattern.match(results.stdout)
                if pass_match:
                    pass_count = pass_match.group("pass_count")
                    self._log.debug(
                        f"All pass in xfstests, total pass case count is {pass_count}."
                    )
                    run_result.success = True
                    run_result.total_count = int(pass_count)
                fail_match = self.__fail_pattern.match(results.stdout)
                if fail_match:
                    fail_count = fail_match.group("fail_count")
                    total_count = fail_match.group("total_count")
                    fail_cases_match = self.__fail_cases_pattern.match(results.stdout)
                    assert fail_cases_match
                    fail_info = ""
                    fail_cases = fail_cases_match.group("fail_cases")
                    for fail_case in fail_cases.split():
                        fail_info += find_patterns_in_lines(
                            raw_message, [re.compile(f".*{fail_case}.*$", re.MULTILINE)]
                        )[0][0]
                    fail_cases_list = fail_cases.split()
                    # Populate the result object instead of raising
                    run_result.success = False
                    run_result.fail_count = int(fail_count)
                    run_result.total_count = int(total_count)
                    run_result.fail_cases = fail_cases_list
                    run_result.fail_info = fail_info
                else:
                    # Mark the fail count as zero, else code will fail since we never
                    # fetch fail_count from regex.This variable is used in Finally block
                    fail_count = 0
                    run_result.success = True
                    self._log.debug("No failed cases found in xfstests.")
        finally:
            self.save_xfstests_log(
                fail_cases_list,
                log_path,
                test_section,
                console_log_name,
                check_log_name,
                xfstests_path=working_path,
            )
            results_folder = working_path / "results/"
            self.node.execute(f"rm -rf {results_folder}", sudo=True)
            self.node.execute(f"rm -f {console_log_results_path}", sudo=True)
        return run_result

    def save_xfstests_log(
        self,
        fail_cases_list: List[str],
        log_path: Path,
        test_section: str,
        console_log_name: str = "xfstest.log",
        check_log_name: str = "check.log",
        xfstests_path: Optional[PurePath] = None,
    ) -> None:
        """
        About:This method is intended to be called by check_test_results method only.
        This method will copy the output of XFSTest results to the Log folder of host
        calling LISA. Files copied are xfsresult.log, check.log and all failed cases
        files if they exist.
        Parameters:
        fail_cases_list: List of failed test case names
        log_path: The path where the xfstests logs will be saved on the host
        test_section: The test section name used for testing
        console_log_name: The name of the console log file (default: xfstest.log)
            Used to support multiple concurrent xfstests instances with unique
            log files.
        check_log_name: The name of the check log file (default: check.log)
            Used to support multiple concurrent xfstests instances with unique
            check log files.
        xfstests_path: Optional custom xfstests directory path for worker execution.
            If not provided, uses the default path from get_xfstests_path().
        """
        # Use custom path if provided, otherwise use default installation path
        working_path = xfstests_path if xfstests_path else self.get_xfstests_path()
        self.node.tools[Chmod].update_folder(str(working_path), "a+rwx", sudo=True)
        # Use _file_exists_with_timeout instead of shell.exists() to avoid
        # indefinite blocking in parallel execution scenarios
        if self._file_exists_with_timeout(working_path / "results/check.log"):
            self.node.shell.copy_back(
                working_path / "results/check.log",
                log_path / f"xfstests/{check_log_name}",
            )
        console_log_path = working_path / console_log_name
        if self._file_exists_with_timeout(console_log_path):
            self.node.shell.copy_back(
                console_log_path,
                log_path / f"xfstests/{console_log_name}",
            )

        for fail_case in fail_cases_list:
            file_name = f"results/{test_section}/{fail_case}.out.bad"
            result_path = working_path / file_name
            # Use _file_exists_with_timeout instead of shell.exists() to avoid
            # indefinite blocking in parallel execution scenarios
            if self._file_exists_with_timeout(result_path):
                self.node.shell.copy_back(result_path, log_path / file_name)
            else:
                self._log.debug(f"{file_name} doesn't exist.")
            file_name = f"results/{test_section}/{fail_case}.full"
            result_path = working_path / file_name
            if self._file_exists_with_timeout(result_path):
                self.node.shell.copy_back(result_path, log_path / file_name)
            else:
                self._log.debug(f"{file_name} doesn't exist.")
            file_name = f"results/{test_section}/{fail_case}.dmesg"
            result_path = working_path / file_name
            if self._file_exists_with_timeout(result_path):
                self.node.shell.copy_back(result_path, log_path / file_name)
            else:
                self._log.debug(f"{file_name} doesn't exist.")

    def extract_case_content(self, case: str, raw_message: str) -> str:
        """
        About:Support method to extract the content of a specific test case
        from the xfstests output. Its intended for LISA use only.
        The method takes in the following parameters:
        case: The test case name for which the content is needed
        raw_message: The raw message from the xfstests output
        The method returns the content of the specific test case
        Example:
        xfstest.extract_case_content(case="generic/001", raw_message=raw_message)
        """
        # Define the pattern to match the specific case and capture all
        # content until the next <string>/<number> line
        pattern = re.compile(
            rf"({case}.*?)(?="
            r"\n[a-zA-Z]+/\d+|\nRan: |\nNot run: |\nFailures: |\nSECTION|\Z)",
            re.DOTALL,
        )
        # Search for the pattern in the raw_message
        result = pattern.search(raw_message)

        # Extract the matched content and remove the {case} from the start
        if result:
            extracted_content = result.group(1)
            cleaned_content = re.sub(rf"^{case}\s*", "", extracted_content)
            # Remove any string in [ ] at the start of the cleaned_content
            cleaned_content = re.sub(r"^\[.*?\]\s*", "", cleaned_content)
            return cleaned_content.strip()
        else:
            return ""

    def extract_file_content(self, file_path: str) -> str:
        """
        About: Support method to use the Cat command to extract file content.
        This method is called by the create_xfstest_stack_info method.
        Its purpose is to read the ASCII content of the file for further
        tasks such as diff in case of failed cases.
        Parameters:
        file_path: The file path for which the content is needed
        The method returns the content of the specific file
        Example:
        xfstest.extract_file_content(file_path="/path/to/file")
        """
        # Use the cat tool to read the file content
        if not Path(file_path).exists():
            self._log.debug(f"{file_path} doesn't exist.")
            return ""
        cat_tool = self.node.tools[Cat]
        file_content = cat_tool.run(file_path, force_run=True)
        return str(file_content.stdout)

    def create_xfstest_stack_info(
        self,
        case: str,
        test_section: str,
        test_status: str,
        xfstests_path: Optional[PurePath] = None,
    ) -> str:
        """
        About:This method is used to look up the xfstests results directory and extract
        dmesg and full/fail diff output for the given test case.

        Parameters:
        case: The test case name for which the stack info is needed
        test_section: The test group name used for testing
        test_status: The test status for the given test case
        xfstests_path: Optional custom xfstests directory path. Used for parallel
            worker execution where results are in worker-specific directories.
            If not provided, uses get_xfstests_path() (default installation path).
        Returns:
        The method returns the stack info message for the given test case
        Example:
        xfstest.create_xfstest_stack_info(
            case="generic/001",
            test_section="xfs",
            test_status="FAILED"
        )
        Note: When running LISA in debug mode, expect verbose messages from 'ls' tool.
        This is because the method checks for file existence per case in the results
        dir.
        This is normal behavior and can be ignored. We are working on reducing verbosity
        of 'ls' calls to improve performance.
        """

        # Get XFSTest current path. we are looking at results/{test_type} directory here
        # Use provided path for worker execution, or default installation path
        working_path = xfstests_path if xfstests_path else self.get_xfstests_path()
        test_class = case.split("/")[0]
        test_id = case.split("/")[1]
        result_path = working_path / f"results/{test_section}/{test_class}"
        cat_tool = self.node.tools[Cat]
        result = ""
        # note: ls tool is not used here due to performance issues.
        if not self.node.shell.exists(result_path):
            self._log.debug(f"No files found in path {result_path}")
            # Note: This is a non terminating error.
            # Do not force an exception for this definition in the future !!!
            # Reason : XFStest in certain conditions will not generate any output
            # for specific tests. these output include *.full, *.out and *.out.fail
            # This also holds true for optional output files such as *.dmesg
            # and *.notrun
            # This however does not means that the subtest has failed. We can and
            # still use xfstests.log output to parse subtest count and extract
            # failed test status and messages in regular case.
            # Conditions for failure :
            # 1. XFStests.log is not found
            # 2. XFStests.log is empty
            # 3. XFStests.log EOF does not contains test summary ( implies proc fail )
            # 4. Loss of SSH connection that cannot be re-established
            # Conditions not for test failure :
            # 1. No files found in results directory
            # 2. No files found for specific test case status, i.e notrun or dmesg
            # 3. No files found for specific test case status, i.e full or out.bad
            # 4. Any other file output when xfstests.log states test status with message
            # 5. Any other file output when xfstests.log states test status without
            # 6. XFStests.log footer contains test summary ( implies proc success )
            result = f"No files found in path {result_path}"
        else:
            # Prepare file paths
            # dmesg is always generated.
            dmesg_file = result_path / f"{test_id}.dmesg"
            # ideally this file is also generated on each run. but under specific cases
            # it may not if the test even failed to execute
            full_file = result_path / f"{test_id}.full"
            # this file is generated only when the test fails, but not necessarily
            # always
            fail_file = result_path / f"{test_id}.out.bad"
            # this file is generated only when the test fails, but not necessarily
            # always
            hint_file = result_path / f"{test_id}.hints"
            # this file is generated only when the test is skipped
            notrun_file = result_path / f"{test_id}.notrun"

            # Process based on test status
            if test_status == "PASSED":
                dmesg_output = ""
                if self.node.shell.exists(dmesg_file):
                    dmesg_output = cat_tool.run(
                        str(dmesg_file), force_run=True, sudo=True
                    ).stdout
                    result = f"DMESG: {dmesg_output}"
                else:
                    result = "No diagnostic information available for passed test"
            elif test_status == "FAILED":
                # Collect dmesg info if available
                dmesg_output = ""
                if self.node.shell.exists(dmesg_file):
                    dmesg_output = cat_tool.run(
                        str(dmesg_file), force_run=True, sudo=True
                    ).stdout

                # Collect diff or file content
                diff_output = ""
                full_exists = self.node.shell.exists(full_file)
                fail_exists = self.node.shell.exists(fail_file)
                hint_exists = self.node.shell.exists(hint_file)
                if full_exists and fail_exists:
                    # Both files exist - get diff
                    diff_output = self.node.tools[Diff].comparefiles(
                        src=full_file, dest=fail_file
                    )
                elif fail_exists:
                    # Only failure output exists
                    diff_output = cat_tool.run(
                        str(fail_file), force_run=True, sudo=True
                    ).stdout
                elif full_exists:
                    # Only full log exists
                    diff_output = cat_tool.run(
                        str(full_file), force_run=True, sudo=True
                    ).stdout
                else:
                    diff_output = "No diff or failure output available"

                hint_output = ""
                if hint_exists:
                    hint_output = cat_tool.run(
                        str(hint_file), force_run=True, sudo=True
                    ).stdout

                # Construct return message with available information
                parts = []
                if diff_output:
                    parts.append(f"DIFF: {diff_output}")
                if dmesg_output:
                    parts.append(f"DMESG: {dmesg_output}")
                if hint_output:
                    parts.append(f"HINT: {hint_output}")

                result = (
                    "\n\n".join(parts)
                    if parts
                    else "No diagnostic information available"
                )

            elif test_status == "SKIPPED":
                if self.node.shell.exists(notrun_file):
                    notrun_output = cat_tool.run(
                        str(notrun_file), force_run=True, sudo=True
                    ).stdout
                    result = f"NOTRUN: {notrun_output}"
                else:
                    result = "No notrun information available"
            else:
                # If we get here, no relevant files were found for the given test status
                result = (
                    f"No relevant output files found for test case {case} "
                    f"with status {test_status}"
                )
        return result

    def get_os_id_version(self) -> str:
        """
        Extracts OS information from node.os.information.
        Returns a string in the format "<vendor>_<release>".
        If OS information is not available, returns "unknown".
        """
        try:
            os_info = self.node.os.information
            vendor = getattr(os_info, "vendor", "")
            release = getattr(os_info, "release", "")

            if not vendor or not release:
                return "unknown"

            return f"{vendor}_{release}"
        except Exception:
            return "unknown"

    def create_mount_wrapper(self, xfstests_path: PurePath) -> PurePath:
        """Create the worker-local mount wrapper used by Azure mount helpers."""
        wrapper_path = xfstests_path / self.MOUNT_WRAPPER_NAME
        # Copy the mount wrapper script to the xfstests worker directory.
        self.node.shell.copy(self.MOUNT_WRAPPER_PATH, wrapper_path)
        self.node.tools[Chmod].chmod(str(wrapper_path), "0755", sudo=True)
        return wrapper_path

    def verify_mount_wrapper(
        self,
        xfstests_path: PurePath,
        helper_fstype: str,
        base_fstype: str,
        test_dev: str,
        scratch_dev: str,
        az_test_dev: str,
        az_scratch_dev: str,
        scratch_mnt: str,
        mount_opts: str,
    ) -> None:
        """Verify that xfstests resolves and remounts through the wrapper.

        A resolution or source-substitution failure can otherwise leave tests
        running against the wrong endpoint.
        """
        expected_wrapper = f"./{self.MOUNT_WRAPPER_NAME}"
        resolved_mount = self.node.execute(
            "bash -c 'PATH=.:$PATH; type -P mount'",
            cwd=xfstests_path,
        )
        if resolved_mount.stdout.strip() != expected_wrapper:
            raise LisaException(
                f"xfstests would resolve mount to "
                f"[{resolved_mount.stdout.strip() or 'nothing'}] rather than "
                f"[{expected_wrapper}] in {xfstests_path}, so its remounts "
                "would bypass "
                f"the {helper_fstype} helper. Check that create_mount_wrapper() "
                "left an executable file of that name in the worker directory."
            )

        # Reproduce xfstests' startup remount on the disposable scratch share to
        # verify that the helper accepts the rewritten command.
        mount_environment = " ".join(
            [
                f"FSTYP='{base_fstype}'",
                f"AZ_HELPER_FSTYPE='{helper_fstype}'",
                f"TEST_DEV='{test_dev}'",
                f"SCRATCH_DEV='{scratch_dev}'",
                f"AZ_TEST_DEV='{az_test_dev}'",
                f"AZ_SCRATCH_DEV='{az_scratch_dev}'",
            ]
        )
        self.node.execute(f"umount {scratch_mnt}", sudo=True)
        remount_result = self.node.execute(
            f"env {mount_environment} {expected_wrapper} "
            f"-t '{base_fstype}' {mount_opts} "
            f"'{scratch_dev}' '{scratch_mnt}'",
            sudo=True,
            cwd=xfstests_path,
        )
        if remount_result.exit_code != 0:
            raise LisaException(
                f"Remounting {scratch_mnt} through the mount wrapper failed "
                f"({remount_result.exit_code}): {remount_result.stdout}. "
                f"xfstests issues this "
                f"exact mount at startup, so the run would abort in "
                f"_try_scratch_mount. Check that the {helper_fstype} helper is "
                f"installed and that {az_scratch_dev} is reachable."
            )

        # local.config records the helper's loopback source. Use the last row
        # because findmnt lists stacked mounts oldest first.
        findmnt_result = self.node.execute(
            f"findmnt --noheadings --output SOURCE --mountpoint {scratch_mnt}",
            sudo=True,
        )
        mount_sources = findmnt_result.stdout.split()
        mounted_source = mount_sources[-1] if mount_sources else ""
        if mounted_source != scratch_dev:
            raise LisaException(
                f"After remounting through the wrapper, {scratch_mnt} reports "
                f"source [{mounted_source or 'nothing'}] but local.config declares "
                f"SCRATCH_DEV={scratch_dev}. Every later mount check in the "
                "suite compares against that value and would misjudge it. "
                f"Confirm the {helper_fstype} helper still reports the same "
                "local endpoint it did at setup."
            )
        self._log.debug(
            f"Mount wrapper verified at {xfstests_path}: {scratch_mnt} "
            f"remounted via -t {helper_fstype} and still reports {mounted_source}."
        )

    def setup_mount_wrapper(
        self,
        xfstests_path: PurePath,
        helper_fstype: str,
        base_fstype: str,
        test_dev: str,
        scratch_dev: str,
        az_test_dev: str,
        az_scratch_dev: str,
        scratch_mnt: str,
        mount_opts: str,
    ) -> Dict[str, str]:
        """Install and verify the wrapper, then return its local.config values."""
        self.create_mount_wrapper(xfstests_path)
        self.verify_mount_wrapper(
            xfstests_path=xfstests_path,
            helper_fstype=helper_fstype,
            base_fstype=base_fstype,
            test_dev=test_dev,
            scratch_dev=scratch_dev,
            az_test_dev=az_test_dev,
            az_scratch_dev=az_scratch_dev,
            scratch_mnt=scratch_mnt,
            mount_opts=mount_opts,
        )
        return {
            "AZ_HELPER_FSTYPE": helper_fstype,
            "AZ_TEST_DEV": az_test_dev,
            "AZ_SCRATCH_DEV": az_scratch_dev,
        }
