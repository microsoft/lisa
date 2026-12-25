# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
"""
Xfstesting test suite: validates filesystems with the xfstests benchmark on
data disks, NVMe disks, and Azure Files (SMB/CIFS and NFSv4.1).

The Azure Files tests (verify_azure_file_share, verify_azure_file_share_nfsv4)
run in parallel across `xfstests_workers` workers (default 4), each with its own
xfstests copy and test/scratch share pair. Data-disk and NVMe tests remain
sequential via _execute_xfstests() and are unaffected by the worker count.
Tests are distributed round-robin (by count, not runtime), so slow cases can
imbalance workers; runtime-aware distribution is future work.

`smb_excluded_tests`: unset/null keeps the built-in SMB exclude list; "" (or
whitespace) excludes nothing; any other value replaces the default list.
Declare it in the runbook with `is_case_visible: true` and `value: null`: an
empty or missing `value` means every run that doesn't override it excludes
nothing. Exclude nothing for one run with `-v smb_excluded_tests:` (needs that
declaration) or an empty `CV_LISA_smb_excluded_tests` environment variable.

Runbook overrides are resolved per case in before_case() and stored on the
suite instance (one per case), so concurrent cases (runbook concurrency > 1)
never share them. User-provided `file_share_urls` are real Azure shares that
each case wipes and mounts: every concurrently running case needs its own share
list (e.g. a distinct value per combinator iteration), otherwise they corrupt
each other's results.
"""

import string
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Dict, List, Optional, Tuple, cast

from microsoft.testsuites.xfstests.xfstests import (
    DEFAULT_WORKER_BASE_DIR,
    Xfstests,
    XfstestsParallelRunner,
)

from lisa import (
    Logger,
    Node,
    RemoteNode,
    SkippedException,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    UnsupportedDistroException,
    schema,
    search_space,
    simple_requirement,
)
from lisa.environment import Environment
from lisa.features import Disk, Nvme
from lisa.operating_system import BSD, CBLMariner, Oracle, Redhat, Windows
from lisa.sut_orchestrator import AZURE, HYPERV
from lisa.sut_orchestrator.azure.features import AzureFileShare, FileShareProtocol
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.testsuite import TestResult
from lisa.tools import (
    AzNfs,
    Chmod,
    Echo,
    FileSystem,
    Find,
    KernelConfig,
    Mkfs,
    Mount,
    NFSClient,
    Parted,
    Rm,
    Ssh,
    Whoami,
)
from lisa.util import (
    BadEnvironmentStateException,
    LisaException,
    check_till_timeout,
    constants,
    generate_random_chars,
)

# =============================================================================
# Global Configuration Variables
# =============================================================================

# Section : NFS options.
# NFS mount options for Azure Files NFSv4.1
# Two forms needed:
# - _default_nfs_mount_opts: Raw options for LISA's NFSClient tool (adds -o internally)
# - _default_nfs_mount: Full option string for xfstests local.config MOUNT_OPTIONS
#   xfstests constructs: mount -t nfs $MOUNT_OPTIONS <device> <mountpoint>
#   So MOUNT_OPTIONS must include "-o" prefix for options to be parsed correctly.
_default_nfs_mount_opts = "vers=4,minorversion=1,sec=sys"
_default_nfs_mount = f"-o {_default_nfs_mount_opts}"

# aznfs tunnels NFSv4.1 through a local stunnel so traffic is encrypted in
# transit; plain nfs is not. Not every distro publishes an aznfs package.
_default_nfs_mount_helper: str = "aznfs"

# Excluded tests for Azure Files NFS:
# Reference: https://learn.microsoft.com/azure/storage/files/
#            files-nfs-protocol#limitations
#
# Azure Files NFS does NOT support:
# - Hard links (link() syscall fails)
# - Symbolic links with certain operations
# - mknod/mkfifo (no device nodes, FIFOs, or sockets)
# - Some POSIX features (sparse files, hole punching)
# - fallocate() syscall
#
_default_nfs_excluded_tests: str = (
    # =========================================================================
    # Section 1: Features unsupported by Azure Files NFS
    # =========================================================================
    # Hard links not supported:
    "generic/013 "
    # Sparse files / hole punching not supported:
    "generic/014 generic/129 generic/130 generic/239 generic/240 "
    "generic/469 generic/567 "
    # mknod/mkfifo not supported:
    "generic/184 generic/306 "
    # mkfs_sized not applicable (cloud filesystem):
    "generic/211 "
    # =========================================================================
    # Section 2: fallocate() not supported on Azure Files NFS
    # These tests require fallocate() or fallocate -k (keep size) which
    # Azure Files NFS does not implement. Tests auto-skip at runtime but
    # excluding explicitly saves scheduling overhead.
    # =========================================================================
    "generic/071 generic/086 generic/214 generic/228 generic/286 "
    "generic/315 generic/391 generic/422 generic/568 generic/590 "
    # =========================================================================
    # Section 3: NFS protocol limitations
    # These tests require features not available on NFS filesystems
    # =========================================================================
    # renameat2 RENAME_EXCHANGE/RENAME_NOREPLACE not supported:
    "generic/024 "
    # User extended attributes (xattr namespace 'user') not supported on NFS:
    "generic/117 "
    # Test explicitly excludes NFS filesystem type:
    "generic/465 "
    # Inode creation time (btime/birth time) not supported:
    "generic/528 "
    # Filesystem shutdown not applicable to NFS (network filesystem):
    "generic/599 generic/635 "
    # =========================================================================
    # Section 4: Tests that may have issues on Azure Files NFS
    # =========================================================================
    # Extended attributes stress tests - may timeout on cloud filesystems:
    "generic/070 "
    # File locking tests - NFSv4.1 has locking but Azure Files behavior varies:
    "generic/504 "
)

# Test cases for Azure Files NFS validation.
# These tests validate NFS functionality that Azure Files supports.
# Using the same generic tests as SMB where applicable.
#
# Total: 74 tests (29 tests excluded due to Azure Files NFS limitations)
# See _default_nfs_excluded_tests for full exclusion list with reasons.
_default_nfs_testcases: str = (
    "generic/001 generic/005 generic/006 generic/007 generic/010 generic/011 "
    "generic/028 generic/029 generic/030 generic/036 "
    "generic/069 generic/074 generic/080 generic/084 "
    "generic/091 generic/095 generic/098 generic/100 generic/109 "
    "generic/113 generic/124 generic/132 generic/133 generic/135 "
    "generic/141 generic/169 generic/198 generic/207 generic/208 generic/210 "
    "generic/212 generic/215 generic/221 generic/241 "
    "generic/246 generic/247 generic/248 generic/249 generic/257 generic/258 "
    "generic/308 generic/310 generic/313 generic/339 "
    "generic/340 generic/344 generic/345 generic/354 generic/360 "
    "generic/393 generic/394 generic/406 generic/412 generic/428 "
    "generic/432 generic/433 generic/437 generic/443 generic/450 generic/451 "
    "generic/452 generic/460 generic/464 generic/538 "
    "generic/565 generic/591 generic/604 "
    "generic/609 generic/615 generic/632 generic/634 generic/637 "
    "generic/638 generic/639"
)

# Section : SMB options.
_default_smb_mount = (
    "vers=3.11,dir_mode=0755,file_mode=0755,serverino,nosharesock"
    ",mfsymlinks,max_channels=4,actimeo=30"
)
# Excluded tests for Azure Files SMB:
# Reference: https://learn.microsoft.com/azure/storage/files/
#            files-smb-protocol#limitations
#
# Azure Files SMB does NOT support:
# - Sparse files (FSCTL_SET_SPARSE not implemented)
# - Hard links (link() syscall fails)
# - Symbolic links (native; mfsymlinks mount option provides emulation)
# - mknod/mkfifo (no device nodes, FIFOs, or sockets)
# - Hole punching / fallocate (FALLOC_FL_PUNCH_HOLE not supported)
# - POSIX chmod (mode set via mount options only)
# - File cloning / reflink (CoW not supported)
# - Extended attributes (native; mfsymlinks provides partial support)
#
_default_smb_excluded_tests: str = (
    # =========================================================================
    # Section 1: Original exclusions - features unsupported by Azure Files SMB
    # These tests require filesystem features not available on SMB/CIFS
    # =========================================================================
    "generic/015 generic/019 generic/027 generic/034 generic/039 generic/040 "
    "generic/041 generic/050 generic/056 generic/057 generic/059 generic/065 "
    "generic/066 generic/067 generic/073 generic/076 generic/081 generic/083 "
    "generic/090 generic/096 generic/101 generic/102 generic/104 generic/106 "
    "generic/107 generic/108 generic/114 generic/204 generic/218 generic/223 "
    "generic/224 generic/226 generic/250 generic/252 generic/269 generic/273 "
    "generic/274 generic/275 generic/299 generic/300 generic/311 generic/312 "
    "generic/320 generic/321 generic/322 generic/325 generic/335 generic/336 "
    "generic/338 generic/341 generic/342 generic/343 generic/347 generic/348 "
    "generic/361 generic/371 generic/376 generic/388 generic/405 generic/409 "
    "generic/410 generic/411 generic/416 generic/418 generic/427 generic/441 "
    "generic/442 generic/455 generic/456 generic/459 generic/466 generic/470 "
    "generic/475 generic/481 generic/482 generic/483 generic/484 generic/487 "
    "generic/488 generic/489 generic/500 generic/510 generic/512 generic/520 "
    "generic/534 generic/535 generic/536 generic/547 generic/552 generic/557 "
    "generic/558 generic/559 generic/560 generic/561 generic/562 generic/570 "
    "generic/586 generic/589 generic/619 generic/620 generic/640 "
    # =========================================================================
    # Section 2: cifs-specific test exclusions
    # =========================================================================
    # cifs/001: Tests file cloning (reflink/CoW) - not supported on Azure Files
    #           Error: "clone failed: Operation not supported"
    "cifs/001 "
    # =========================================================================
    # Section 3: Auto-skipped tests moved to explicit exclusion
    # These tests auto-skip at runtime but excluding explicitly saves time
    # =========================================================================
    # Sparse files not supported (FSCTL_SET_SPARSE not implemented):
    "generic/014 generic/129 generic/130 generic/239 generic/240 "
    # POSIX chmod not supported on cifs (mode set via mount options):
    "generic/125 generic/598 "
    # mknod/mkfifo not supported (no device nodes, FIFOs, sockets):
    "generic/184 generic/306 "
    # mkfs_sized not applicable (cloud filesystem, cannot run mkfs):
    "generic/211 "
    # Hole punching (fallocate PUNCH_HOLE) not supported:
    "generic/469 generic/567 "
    # =========================================================================
    # Section 4: Known failures on Azure Files SMB
    # =========================================================================
    # generic/013: fsstress with link=10 - uses hard links not supported by SMB
    #              Phase 3 runs: -f link=10 which calls link() syscall
    #              Azure Files does not support hard links, causing test failure
    "generic/013 "
    # generic/346: mmap concurrent writes produce data corruption over SMB
    #              Memory-mapped file coherency across threads not guaranteed
    #              Error: thread offset mismatch due to SMB caching semantics
    "generic/346 "
    # generic/524: XFS-specific writeback race condition test
    #              Tests XFS delalloc block accounting, not applicable to SMB
    #              Runtime varies wildly (6s to 330s) based on network conditions
    "generic/524"
)
# Test cases for Azure Files SMB validation.
# These tests validate SMB functionality that Azure Files supports.
# generic/070: Extended attribute stress test (attr_set, attr_remove)
#              - Works with mfsymlinks mount option providing xattr-like support
_default_smb_testcases: str = (
    "generic/001 generic/005 generic/006 generic/007 generic/010 generic/011 "
    "generic/024 generic/028 generic/029 generic/030 generic/036 "
    "generic/069 generic/070 generic/071 generic/074 generic/080 generic/084 "
    "generic/086 generic/091 generic/095 generic/098 generic/100 generic/109 "
    "generic/113 generic/117 generic/124 generic/132 generic/133 generic/135 "
    "generic/141 generic/169 generic/198 generic/207 generic/208 generic/210 "
    "generic/212 generic/214 generic/215 generic/221 generic/228 generic/241 "
    "generic/246 generic/247 generic/248 generic/249 generic/257 generic/258 "
    "generic/286 generic/308 generic/310 generic/313 generic/315 generic/339 "
    "generic/340 generic/344 generic/345 generic/354 generic/360 generic/391 "
    "generic/393 generic/394 generic/406 generic/412 generic/422 generic/428 "
    "generic/432 generic/433 generic/437 generic/443 generic/450 generic/451 "
    "generic/452 generic/460 generic/464 generic/465 generic/528 generic/538 "
    "generic/565 generic/568 generic/590 generic/591 generic/599 generic/604 "
    "generic/609 generic/615 generic/632 generic/634 generic/635 generic/637 "
    "generic/638 generic/639"
)

# Standard xfstests mount points (used by all tests)
_scratch_folder = "/mnt/scratch"
_test_folder = "/mnt/test"

# Defaults below are read-only; per-case overrides live on the suite instance
# (see Xfstesting.before_case).

# Azure File Share configuration
_default_storage_account_name: str = ""

# Parallel workers for the Azure Files tests only (data-disk/NVMe are sequential).
# 3 workers ~24 min, 4 workers ~18-20 min. Each worker adds an xfstests copy,
# a test+scratch share pair, and two mount points.
# Tests are distributed across workers round-robin by count, not runtime.
_default_worker_count = 4


@dataclass
class AzureFileShareContext:
    """
    State for a parallel Azure Files run (SMB or NFS); makes cleanup
    deterministic. Works for any worker_count.

    Attributes:
        runner: XfstestsParallelRunner managing worker lifecycle
        protocol: "cifs" for SMB or "nfs" for NFS
        share_names: worker share keys -> Azure share names
        all_share_names: flat list of all shares for bulk deletion
        fs_url_dict: share name -> device path (SMB URL or NFS server:/export)
        mount_opts: mount options (SMB includes credentials; NFS raw, no -o)
        xfstests_mount_opts: options for local.config (NFS includes -o prefix)
        nfs_server: NFS server host (NFS only, e.g. account.file.core.windows.net)
        test_failed: whether the test failed (affects cleanup)
        user_provided_file_share_urls: True when shares come from user-provided
            URLs
    """

    runner: XfstestsParallelRunner
    protocol: str = "cifs"  # "cifs" or "nfs"
    share_names: Dict[str, str] = field(default_factory=dict)
    all_share_names: List[str] = field(default_factory=list)
    fs_url_dict: Dict[str, str] = field(default_factory=dict)
    mount_opts: str = ""
    xfstests_mount_opts: str = ""  # Used by NFS, same as mount_opts for SMB
    nfs_server: str = ""  # NFS only
    test_failed: bool = False
    user_provided_file_share_urls: bool = False  # True when using provided URLs


def _prepare_data_disk(
    node: Node,
    disk_name: str,
    disk_mount: Dict[str, str],
    file_system: FileSystem = FileSystem.xfs,
) -> None:
    mount = node.tools[Mount]
    parted = node.tools[Parted]
    mkfs = node.tools[Mkfs]

    for disk, mount_point in disk_mount.items():
        mount.umount(disk, mount_point)

    parted.make_label(disk_name)
    # Percentage boundaries give parted room to honor the disk's optimal alignment.
    parted.make_partition(disk_name, "primary", "0%", "50%")
    node.execute("sync")
    parted.make_partition(disk_name, "secondary", "50%", "100%")
    node.execute("sync")

    for number in (1, 2):
        parted.check_optimal_alignment(disk_name, number)

    for disk, mount_point in disk_mount.items():
        mkfs.format_disk(disk, file_system)
        node.execute(f"mkdir {mount_point}", sudo=True)


# Updates as of December 2025.
# Default to Provisioned v2 (PV2) billing model for file share creation.
# PV2 allows independent provisioning of storage, IOPS, and throughput.
# PV2 supports smaller minimum quota (32 GiB vs 100 GiB for PV1).
# PV1 fallback is available via use_pv1_model=True for regions without PV2.
# SMB multi channel is enabled by default with premium SKUs.
def _deploy_azure_file_share(
    node: Node,
    environment: Environment,
    names: Dict[str, str],
    azure_file_share: AzureFileShare,
    protocol: FileShareProtocol = FileShareProtocol.SMB,
    allow_shared_key_access: bool = True,
    enable_private_endpoint: bool = True,
    storage_account_sku: str = "PremiumV2_LRS",
    storage_account_kind: str = "FileStorage",
    file_share_quota_in_gb: int = 32,
    provisioned_iops: Optional[int] = None,
    provisioned_bandwidth_mibps: Optional[int] = None,
    use_pv1_model: bool = False,
    skip_mount: bool = False,
    enable_https_traffic_only: bool = True,
) -> Dict[str, str]:
    """
    About: This method will provision azure file shares on a new or existing
    storage account using the Provisioned v2 (PV2) billing model by default.

    PV2 Billing Model (default):
        - SKU: PremiumV2_LRS (SSD) or StandardV2_LRS (HDD)
        - Minimum quota: 32 GiB
        - Independent IOPS/throughput provisioning
        - More cost-effective for testing workloads

    PV1 Billing Model (legacy, use_pv1_model=True):
        - SKU: Premium_LRS (SSD)
        - Minimum quota: 100 GiB
        - IOPS/throughput computed from storage size
        - Use for regions where PV2 is not available

    Args:
        protocol: FileShareProtocol.SMB (default) or FileShareProtocol.NFS
        provisioned_iops: Optional IOPS for PV2 (None = use Azure defaults)
        provisioned_bandwidth_mibps: Optional throughput for PV2 (None = defaults)
        use_pv1_model: Set True to use legacy PV1 billing model
        skip_mount: If True, skip creating CIFS mount entries in fstab.
            Use this for NFS shares which are mounted separately.

    Returns: Dict[str, str] - A dictionary containing the file share names
    and their respective URLs.
    """
    # Handle PV1 fallback - override SKU and quota for compatibility
    if use_pv1_model:
        storage_account_sku = "Premium_LRS"
        file_share_quota_in_gb = max(file_share_quota_in_gb, 100)  # PV1 minimum
        provisioned_iops = None  # PV1 doesn't support explicit IOPS
        provisioned_bandwidth_mibps = None  # PV1 doesn't support explicit throughput

    # Create file shares using AzureFileShare
    # Protocol (SMB/NFS) is passed as parameter:
    # - SMB: Uses create_file_share + create_fileshare_folders for CIFS mounts
    # - NFS: Uses create_file_share only (skip_mount=True), mounts via NFSClient
    fs_url_dict: Dict[str, str] = azure_file_share.create_file_share(
        file_share_names=list(names.values()),
        environment=environment,
        protocol=protocol,
        sku=storage_account_sku,
        kind=storage_account_kind,
        allow_shared_key_access=allow_shared_key_access,
        enable_private_endpoint=enable_private_endpoint,
        enable_https_traffic_only=enable_https_traffic_only,
        quota_in_gb=file_share_quota_in_gb,
        provisioned_iops=provisioned_iops,
        provisioned_bandwidth_mibps=provisioned_bandwidth_mibps,
    )

    # Only create CIFS mount entries for SMB shares
    # NFS shares are mounted separately using NFSClient (caller sets skip_mount=True)
    if not skip_mount:
        test_folders_share_dict: Dict[str, str] = {}
        for key, value in names.items():
            test_folders_share_dict[key] = fs_url_dict[value]
        # xfstests requires explicit mount control - disable auto-mount to prevent
        # systemd from auto-mounting shares when fstab is modified during tests
        azure_file_share.create_fileshare_folders(
            test_folders_share_dict, protocol, disable_auto_mount=True
        )

    return fs_url_dict


@TestSuiteMetadata(
    area="storage",
    category="community",
    description="""
    This test suite is to validate different types of data disk and network file system
    on Linux VM using xfstests.
    """,
)
class Xfstesting(TestSuite):
    # Use xfstests benchmark to test the different types of data disk,
    #  it will run many cases, so the runtime is longer than usual case.
    TIME_OUT = 14400  # 4 hours
    # TODO: will include btrfs/244 once the kernel contains below fix.
    # exclude btrfs/244 temporarily for below commit not picked up by distro vendor.
    # https://git.kernel.org/pub/scm/linux/kernel/git/next/linux-next.git/commit/fs/btrfs/volumes.c?id=e4571b8c5e9ffa1e85c0c671995bd4dcc5c75091 # noqa: E501
    # TODO: will include ext4/054 once the kernel contains below fix.
    # This is a regression test for three kernel commit:
    # 1. 0f2f87d51aebc (ext4: prevent partial update of the extent blocks)
    # 2. 9c6e071913792 (ext4: check for inconsistent extents between index
    #    and leaf block)
    # 3. 8dd27fecede55 (ext4: check for out-of-order index extents in
    #    ext4_valid_extent_entries())
    # TODO: will include ext4/058 once the kernel contains below fix.
    # Regression test for commit a08f789d2ab5 ext4: fix bug_on ext4_mb_use_inode_pa
    # TODO: will include ext4/059 once the kernel contains below fix.
    # A regression test for b55c3cd102a6 ("ext4: add reserved GDT blocks check")
    # xfs/081 case will hung for long time
    # a1de97fe296c ("xfs: Fix the free logic of state in xfs_attr_node_hasname")
    # ext4/056 will trigger OOPS, reboot the VM, miss below kernel patch
    # commit b1489186cc8391e0c1e342f9fbc3eedf6b944c61
    # ext4: add check to prevent attempting to resize an fs with sparse_super2
    # VM will hung during running case xfs/520
    # commit d0c7feaf8767 ("xfs: add agf freeblocks verify in xfs_agf_verify")
    # generic/738 case might cause hang more than 4 hours on old kernel
    # TODO: will figure out the detailed reason of every excluded case.
    # exclude generic/680 for security reason.
    excluded_tests = (
        "generic/211 generic/430 generic/431 generic/434 generic/738 xfs/438 xfs/490"
        + " btrfs/007 btrfs/178 btrfs/244 btrfs/262"
        + " xfs/030 xfs/032 xfs/050 xfs/052 xfs/106 xfs/107 xfs/122 xfs/132 xfs/138"
        + " xfs/144 xfs/148 xfs/175 xfs/191-input-validation xfs/289 xfs/293 xfs/424"
        + " xfs/432 xfs/500 xfs/508 xfs/512 xfs/514 xfs/515 xfs/516 xfs/518 xfs/521"
        + " xfs/528 xfs/544 ext4/054 ext4/056 ext4/058 ext4/059 xfs/081 xfs/520"
        + " generic/680"
    )

    # Per-case settings; before_case() overrides them on the instance. Class
    # values are read-only fallbacks (e.g. for after_case if before_case fails).
    _smb_mount: str = _default_smb_mount
    _smb_excluded_tests: str = _default_smb_excluded_tests
    _smb_testcases: str = _default_smb_testcases
    _storage_account_name: str = _default_storage_account_name
    # User-provided test/scratch share URL pairs; when set, reused instead of
    # provisioning new shares.
    _file_share_urls: Tuple[str, ...] = ()
    _worker_count: int = _default_worker_count
    _xfstests_repo: str = ""
    _xfstests_branch: str = ""

    def before_case(self, log: Logger, **kwargs: Any) -> None:
        node = kwargs["node"]
        if isinstance(node.os, Oracle) and (node.os.information.version <= "9.0.0"):
            self.excluded_tests = self.excluded_tests + " btrfs/299"
        # check for user provided SMB mount options, excluded and included test cases
        # for azure file share
        variables: Dict[str, Any] = kwargs["variables"]
        # check for overrides. pass variables with property case_visible: True
        # in runbook
        self._smb_mount = variables.get("smb_mount_opts") or _default_smb_mount
        # Unlike the other overrides, an explicit "" is meaningful here: it
        # disables exclusions. Only unset/None falls back to the default list.
        smb_excluded_tests = variables.get("smb_excluded_tests")
        if smb_excluded_tests is None:
            smb_excluded_tests = _default_smb_excluded_tests
        elif not str(smb_excluded_tests).strip():
            log.info("smb_excluded_tests is empty: SMB test exclusions disabled")
        self._smb_excluded_tests = str(smb_excluded_tests)
        self._smb_testcases = variables.get("smb_testcases") or _default_smb_testcases

        addition_mount_opts = variables.get("addition_mount_opts", "")
        if addition_mount_opts:
            self._smb_mount = f"{self._smb_mount},{addition_mount_opts}"

        # check if the file endpoints are already provided
        self._storage_account_name = variables.get(
            "storage_account_name", _default_storage_account_name
        )

        # checking if user has specified a custom xfstests repo
        self._xfstests_repo = variables.get("xfstests_repo", "")
        self._xfstests_branch = variables.get("xfstests_branch", "")

        # allowing the user to set number of worker threads
        worker_count = variables.get("xfstests_workers")
        if worker_count is not None and str(worker_count).strip():
            self._worker_count = int(worker_count)

        # User-provided share URLs (test/scratch pairs per worker). When set,
        # the worker count is derived from them, overriding xfstests_workers.
        # Concurrent cases must not share the same URLs (see module docstring).
        file_share_urls = variables.get("file_share_urls", "")
        if file_share_urls:
            self._file_share_urls = tuple(file_share_urls.split())
            self._worker_count = len(self._file_share_urls) // 2

    @TestCaseMetadata(
        description="""
        This test case will run generic xfstests testing against
         standard data disk with xfs type system.
        """,
        requirement=simple_requirement(
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.StandardHDDLRS,
                os_disk_type=schema.DiskType.StandardHDDLRS,
                data_disk_iops=500,
                data_disk_count=search_space.IntRange(min=1),
            ),
            unsupported_os=[BSD, Windows],
        ),
        timeout=TIME_OUT,
        use_new_environment=True,
        priority=3,
    )
    def verify_generic_standard_datadisk(
        self, log_path: Path, result: TestResult
    ) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"
        node = cast(RemoteNode, environment.nodes[0])
        xfstests = self._install_xfstests(node)
        disk = node.features[Disk]
        data_disks = disk.get_raw_data_disks()
        suffix = self._get_partition_suffix(data_disks[0])
        self._execute_xfstests(
            log_path,
            xfstests,
            result,
            data_disks[0],
            f"{data_disks[0]}{suffix}1",
            f"{data_disks[0]}{suffix}2",
            excluded_tests=self.excluded_tests,
        )

    @TestCaseMetadata(
        description="""
        This test case will run generic xfstests testing against
         standard data disk with ext4 type system.
        """,
        requirement=simple_requirement(
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.StandardHDDLRS,
                os_disk_type=schema.DiskType.StandardHDDLRS,
                data_disk_iops=500,
                data_disk_count=search_space.IntRange(min=1),
            ),
            unsupported_os=[BSD, Windows],
        ),
        timeout=TIME_OUT,
        use_new_environment=True,
        priority=3,
    )
    def verify_generic_ext4_standard_datadisk(
        self, log_path: Path, result: TestResult
    ) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"
        node = cast(RemoteNode, environment.nodes[0])
        xfstests = self._install_xfstests(node)
        disk = node.features[Disk]
        data_disks = disk.get_raw_data_disks()
        suffix = self._get_partition_suffix(data_disks[0])
        self._execute_xfstests(
            log_path,
            xfstests,
            result,
            data_disks[0],
            f"{data_disks[0]}{suffix}1",
            f"{data_disks[0]}{suffix}2",
            file_system=FileSystem.ext4,
            excluded_tests=self.excluded_tests,
        )

    @TestCaseMetadata(
        description="""
        This test case will run xfs xfstests testing against
         standard data disk with xfs type system.
        """,
        requirement=simple_requirement(
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.StandardHDDLRS,
                os_disk_type=schema.DiskType.StandardHDDLRS,
                data_disk_iops=500,
                data_disk_count=search_space.IntRange(min=1),
            ),
            unsupported_os=[BSD, Windows],
        ),
        timeout=TIME_OUT,
        use_new_environment=True,
        priority=3,
    )
    def verify_xfs_standard_datadisk(self, log_path: Path, result: TestResult) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"
        node = cast(RemoteNode, environment.nodes[0])
        xfstests = self._install_xfstests(node)
        disk = node.features[Disk]
        data_disks = disk.get_raw_data_disks()
        suffix = self._get_partition_suffix(data_disks[0])
        self._execute_xfstests(
            log_path,
            xfstests,
            result,
            data_disks[0],
            f"{data_disks[0]}{suffix}1",
            f"{data_disks[0]}{suffix}2",
            test_type=f"{FileSystem.xfs.name}/quick",
            excluded_tests=self.excluded_tests,
        )

    @TestCaseMetadata(
        description="""
        This test case will run ext4 xfstests testing against
        standard data disk with ext4 type system.
        """,
        requirement=simple_requirement(
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.StandardHDDLRS,
                os_disk_type=schema.DiskType.StandardHDDLRS,
                data_disk_iops=500,
                data_disk_count=search_space.IntRange(min=1),
            ),
            unsupported_os=[BSD, Windows],
        ),
        timeout=TIME_OUT,
        use_new_environment=True,
        priority=3,
    )
    def verify_ext4_standard_datadisk(self, log_path: Path, result: TestResult) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"
        node = cast(RemoteNode, environment.nodes[0])
        xfstests = self._install_xfstests(node)
        disk = node.features[Disk]
        data_disks = disk.get_raw_data_disks()
        suffix = self._get_partition_suffix(data_disks[0])
        self._execute_xfstests(
            log_path,
            xfstests,
            result,
            data_disks[0],
            f"{data_disks[0]}{suffix}1",
            f"{data_disks[0]}{suffix}2",
            file_system=FileSystem.ext4,
            test_type=f"{FileSystem.ext4.name}/quick",
            excluded_tests=self.excluded_tests,
        )

    @TestCaseMetadata(
        description="""
        This test case will run btrfs xfstests testing against
         standard data disk with btrfs type system.
        """,
        requirement=simple_requirement(
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.StandardHDDLRS,
                os_disk_type=schema.DiskType.StandardHDDLRS,
                data_disk_iops=500,
                data_disk_count=search_space.IntRange(min=1),
            ),
            unsupported_os=[BSD, Windows],
        ),
        timeout=TIME_OUT,
        use_new_environment=True,
        priority=3,
    )
    def verify_btrfs_standard_datadisk(
        self, log_path: Path, result: TestResult
    ) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"
        node = cast(RemoteNode, environment.nodes[0])
        self._check_btrfs_supported(node)
        xfstests = self._install_xfstests(node)
        disk = node.features[Disk]
        data_disks = disk.get_raw_data_disks()
        suffix = self._get_partition_suffix(data_disks[0])
        self._execute_xfstests(
            log_path,
            xfstests,
            result,
            data_disks[0],
            f"{data_disks[0]}{suffix}1",
            f"{data_disks[0]}{suffix}2",
            file_system=FileSystem.btrfs,
            test_type=f"{FileSystem.btrfs.name}/quick",
            excluded_tests=self.excluded_tests,
        )

    @TestCaseMetadata(
        description="""
        This test case will run generic xfstests testing against
         nvme data disk with xfs type system.
        """,
        timeout=TIME_OUT,
        priority=3,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_features=[Nvme], unsupported_os=[BSD, Windows]
        ),
    )
    def verify_generic_nvme_datadisk(self, log_path: Path, result: TestResult) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"
        node = cast(RemoteNode, environment.nodes[0])
        xfstests = self._install_xfstests(node)
        nvme_disk = node.features[Nvme]
        nvme_data_disks = nvme_disk.get_raw_data_disks()
        self._execute_xfstests(
            log_path,
            xfstests,
            result,
            nvme_data_disks[0],
            f"{nvme_data_disks[0]}p1",
            f"{nvme_data_disks[0]}p2",
            excluded_tests=self.excluded_tests,
        )

    @TestCaseMetadata(
        description="""
        This test case will run generic xfstests testing against
         nvme data disk with ext4 type system.
        """,
        timeout=TIME_OUT,
        priority=3,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_features=[Nvme], unsupported_os=[BSD, Windows]
        ),
    )
    def verify_generic_ext4_nvme_datadisk(
        self, log_path: Path, result: TestResult
    ) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"
        node = cast(RemoteNode, environment.nodes[0])
        xfstests = self._install_xfstests(node)
        nvme_disk = node.features[Nvme]
        nvme_data_disks = nvme_disk.get_raw_data_disks()
        self._execute_xfstests(
            log_path,
            xfstests,
            result,
            nvme_data_disks[0],
            f"{nvme_data_disks[0]}p1",
            f"{nvme_data_disks[0]}p2",
            file_system=FileSystem.ext4,
            excluded_tests=self.excluded_tests,
        )

    @TestCaseMetadata(
        description="""
        This test case will run xfs xfstests testing against
         nvme data disk with xfs type system.
        """,
        timeout=TIME_OUT,
        priority=3,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_features=[Nvme], unsupported_os=[BSD, Windows]
        ),
    )
    def verify_xfs_nvme_datadisk(self, log_path: Path, result: TestResult) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"
        node = cast(RemoteNode, environment.nodes[0])
        xfstests = self._install_xfstests(node)
        nvme_disk = node.features[Nvme]
        nvme_data_disks = nvme_disk.get_raw_data_disks()
        self._execute_xfstests(
            log_path,
            xfstests,
            result,
            nvme_data_disks[0],
            f"{nvme_data_disks[0]}p1",
            f"{nvme_data_disks[0]}p2",
            test_type=f"{FileSystem.xfs.name}/quick",
            excluded_tests=self.excluded_tests,
        )

    @TestCaseMetadata(
        description="""
        This test case will run ext4 xfstests testing against
         nvme data disk with ext4 type system.
        """,
        timeout=TIME_OUT,
        priority=3,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_features=[Nvme], unsupported_os=[BSD, Windows]
        ),
    )
    def verify_ext4_nvme_datadisk(self, log_path: Path, result: TestResult) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"
        node = cast(RemoteNode, environment.nodes[0])
        xfstests = self._install_xfstests(node)
        nvme_disk = node.features[Nvme]
        nvme_data_disks = nvme_disk.get_raw_data_disks()
        self._execute_xfstests(
            log_path,
            xfstests,
            result,
            nvme_data_disks[0],
            f"{nvme_data_disks[0]}p1",
            f"{nvme_data_disks[0]}p2",
            file_system=FileSystem.ext4,
            test_type=f"{FileSystem.ext4.name}/quick",
            excluded_tests=self.excluded_tests,
        )

    @TestCaseMetadata(
        description="""
        This test case will run btrfs xfstests testing against
         nvme data disk with btrfs type system.
        """,
        timeout=TIME_OUT,
        priority=3,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_features=[Nvme], unsupported_os=[BSD, Windows]
        ),
    )
    def verify_btrfs_nvme_datadisk(self, log_path: Path, result: TestResult) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"
        node = cast(RemoteNode, environment.nodes[0])
        self._check_btrfs_supported(node)
        xfstests = self._install_xfstests(node)
        nvme_disk = node.features[Nvme]
        nvme_data_disks = nvme_disk.get_raw_data_disks()
        self._execute_xfstests(
            log_path,
            xfstests,
            result,
            nvme_data_disks[0],
            f"{nvme_data_disks[0]}p1",
            f"{nvme_data_disks[0]}p2",
            file_system=FileSystem.btrfs,
            test_type=f"{FileSystem.btrfs.name}/quick",
            excluded_tests=self.excluded_tests,
        )

    def _create_worker_shares(
        self,
        runner: XfstestsParallelRunner,
        random_str: str,
    ) -> Tuple[Dict[str, str], List[str], Dict[str, str], int]:
        """
        Create share names and mount point mappings for workers.

        This helper extracts the common logic for generating Azure File Share
        names and mount point mappings used by both SMB and NFS setup methods.

        Works with any worker_count (1 = single share pair, N = N share pairs).

        Args:
            runner: XfstestsParallelRunner with worker configuration
            random_str: Random string for unique share naming

        Returns:
            tuple: (share_names, all_share_names, names_dict, per_share_quota)
                - share_names: dict mapping worker keys to share names
                - all_share_names: flat list of all share names
                - names_dict: mount point to share name mapping
                - per_share_quota: Quota in GB per share
        """
        share_names: Dict[str, str] = {}
        all_share_names: List[str] = []
        names_dict: Dict[str, str] = {}

        # Create share names for each worker
        # Each worker gets: test share (w{id}fs) + scratch share (w{id}sc)
        for worker_id in runner.worker_ids():
            test_share = f"lisa{random_str}w{worker_id}fs"
            scratch_share = f"lisa{random_str}w{worker_id}sc"
            share_names[f"test_{worker_id}"] = test_share
            share_names[f"scratch_{worker_id}"] = scratch_share
            all_share_names.extend([test_share, scratch_share])

            # Build mount point to share name mapping
            test_mount = f"{_test_folder}_worker_{worker_id}"
            scratch_mount = f"{_scratch_folder}_worker_{worker_id}"
            names_dict[test_mount] = test_share
            names_dict[scratch_mount] = scratch_share

        # Calculate per-share quota (minimum 50 GB)
        per_share_quota = max(100 // runner.worker_count, 50)

        return share_names, all_share_names, names_dict, per_share_quota

    def _create_worker_mount_points(
        self,
        node: RemoteNode,
        runner: XfstestsParallelRunner,
    ) -> None:
        """
        Create mount point directories for all workers on the VM.

        Args:
            node: Remote VM node
            runner: XfstestsParallelRunner with worker configuration
        """
        for worker_id in runner.worker_ids():
            test_mount = f"{_test_folder}_worker_{worker_id}"
            scratch_mount = f"{_scratch_folder}_worker_{worker_id}"
            node.execute(f"mkdir -p {test_mount} {scratch_mount}", sudo=True)

    def _get_nfs_mount_helper(self, node: RemoteNode, log: Logger) -> NFSClient:
        """Return the aznfs helper, or plain NFSClient where it is unavailable.

        Mount and cleanup must resolve to the same tool, so both call this.
        """
        if _default_nfs_mount_helper != "aznfs":
            return node.tools[NFSClient]
        if not AzNfs.is_supported(node.os):
            log.info(
                f"aznfs publishes no package for {node.os.name}; falling back "
                "to nfs, so this run has no encryption in transit."
            )
            return node.tools[NFSClient]
        return node.tools[AzNfs]

    def _cleanup_azure_workers(
        self,
        log: Logger,
        node: RemoteNode,
        ctx: AzureFileShareContext,
        azure_file_share: AzureFileShare,
        environment: Environment,
    ) -> None:
        """
        Clean up all resources created for parallel Azure File Share workers.

        This unified cleanup method handles both SMB (CIFS) and NFS protocols
        based on the protocol field in the context object.

        Cleanup sequence (in order):
        1. Unmount worker-specific test/scratch directories
           - SMB: Uses Mount.umount()
           - NFS: Uses NFSClient.stop()
        2. Remove worker xfstests directory copies (via runner.cleanup_workers)
        3. Delete Azure file shares (respects keep_environment setting)

        Args:
            log: Logger for status messages
            node: Remote VM node to clean up
            ctx: AzureFileShareContext with all setup state
            azure_file_share: AzureFileShare feature for share deletion
            environment: LISA environment for platform settings
        """
        runner = ctx.runner

        # Step 1: Unmount worker mount points based on protocol
        log.debug(f"Cleaning up worker {ctx.protocol.upper()} mount points...")
        for worker_id in runner.worker_ids():
            test_mount = f"{_test_folder}_worker_{worker_id}"
            scratch_mount = f"{_scratch_folder}_worker_{worker_id}"
            try:
                if ctx.protocol == "nfs":
                    nfs_helper = self._get_nfs_mount_helper(node, log)
                    nfs_helper.stop(test_mount)
                    nfs_helper.stop(scratch_mount)
                else:
                    node.tools[Mount].umount("", test_mount, erase=False)
                    node.tools[Mount].umount("", scratch_mount, erase=False)
            except Exception:
                pass  # Ignore unmount failures (may already be unmounted)

        # Step 2: Remove worker xfstests directory copies
        runner.cleanup_workers()

        # Step 3: Delete Azure file shares (respects keep_environment setting).
        # User-provided shares are never deleted (LISA doesn't own them).
        if ctx.user_provided_file_share_urls:
            log.info(
                f"Skipping Azure {ctx.protocol.upper()} file share deletion "
                "(user-provided shares)"
            )
            return

        should_cleanup = True
        if environment.platform:
            keep_environment = environment.platform.runbook.keep_environment
            if keep_environment == constants.ENVIRONMENT_KEEP_ALWAYS:
                should_cleanup = False
                log.info(
                    f"Skipping Azure {ctx.protocol.upper()} file share cleanup as "
                    f"keep_environment={keep_environment}"
                )
            elif keep_environment == constants.ENVIRONMENT_KEEP_FAILED:
                if ctx.test_failed:
                    should_cleanup = False
                    log.info(
                        f"Skipping Azure {ctx.protocol.upper()} file share cleanup as "
                        f"keep_environment={keep_environment} and test failed"
                    )

        if should_cleanup:
            log.info(f"Cleaning up Azure {ctx.protocol.upper()} file shares")
            try:
                azure_file_share.delete_azure_fileshare(ctx.all_share_names)
            except Exception as cleanup_error:
                log.error(f"Failed to clean up file shares: {cleanup_error}")

    def _prepare_worker_devices(
        self,
        node: RemoteNode,
        xfstests: Xfstests,
        ctx: AzureFileShareContext,
        azure_file_share: AzureFileShare,
        worker_id: int,
        worker_path: PurePath,
        test_mount: str,
        scratch_mount: str,
        log: Logger,
    ) -> Tuple[str, str, Optional[Dict[str, str]]]:
        # Returns (test_dev, scratch_dev, mount_wrapper_config); mounts NFS
        # shares as a side effect.
        test_share_name = ctx.share_names[f"test_{worker_id}"]
        scratch_share_name = ctx.share_names[f"scratch_{worker_id}"]

        if ctx.protocol != "nfs":
            log.debug(
                f"Worker {worker_id}: Configuring CIFS local.config "
                f"(test={test_share_name}, scratch={scratch_share_name})"
            )
            return (
                ctx.fs_url_dict[test_share_name],
                ctx.fs_url_dict[scratch_share_name],
                None,
            )

        if ctx.user_provided_file_share_urls:
            # User-provided device is already in server:/export form.
            test_dev = ctx.fs_url_dict[test_share_name]
            scratch_dev = ctx.fs_url_dict[scratch_share_name]
            server, _, test_export = test_dev.partition(":")
            _, _, scratch_export = scratch_dev.partition(":")
        else:
            # NFS export path format: /storageaccount/sharename
            account = azure_file_share.storage_account_name
            test_export = f"/{account}/{test_share_name}"
            scratch_export = f"/{account}/{scratch_share_name}"
            server = ctx.nfs_server
            test_dev = f"{server}:{test_export}"
            scratch_dev = f"{server}:{scratch_export}"

        log.debug(
            f"Worker {worker_id}: Mounting NFS shares "
            f"(test={test_share_name}, scratch={scratch_share_name})"
        )
        mount_helper = self._get_nfs_mount_helper(node, log)
        mount_helper.setup(
            ctx.nfs_server, test_export, test_mount, options=ctx.mount_opts
        )
        mount_helper.setup(
            ctx.nfs_server, scratch_export, scratch_mount, options=ctx.mount_opts
        )
        # NFS device format for xfstests: server:/export
        test_dev = f"{ctx.nfs_server}:{test_export}"
        scratch_dev = f"{ctx.nfs_server}:{scratch_export}"

        if not isinstance(mount_helper, AzNfs):
            return test_dev, scratch_dev, None

        # aznfs mounts a local loopback source, so xfstests must record
        # that and remount through a wrapper that restores the endpoint.
        az_test_dev, az_scratch_dev = test_dev, scratch_dev
        test_dev = mount_helper.get_mount_source(test_mount)
        scratch_dev = mount_helper.get_mount_source(scratch_mount)
        mount_wrapper_config = xfstests.setup_mount_wrapper(
            xfstests_path=worker_path,
            helper_fstype=mount_helper.fstype,
            base_fstype="nfs",
            test_dev=test_dev,
            scratch_dev=scratch_dev,
            az_test_dev=az_test_dev,
            az_scratch_dev=az_scratch_dev,
            scratch_mnt=scratch_mount,
            mount_opts=ctx.xfstests_mount_opts,
        )
        return test_dev, scratch_dev, mount_wrapper_config

    def _setup_azure_file_share_workers(
        self,
        log: Logger,
        node: RemoteNode,
        xfstests: Xfstests,
        environment: Environment,
        azure_file_share: AzureFileShare,
        runner: XfstestsParallelRunner,
        random_str: str,
        protocol: FileShareProtocol = FileShareProtocol.SMB,
    ) -> AzureFileShareContext:
        """
        Provision per-worker Azure File Shares (SMB or NFS) and write each
        worker's local.config and exclude.txt. Requires runner.create_workers()
        to have run first. Only protocol-specific bits differ; the scaffolding
        is shared. Returns a populated AzureFileShareContext for cleanup.
        """
        is_nfs = protocol == FileShareProtocol.NFS
        proto_label = "nfs" if is_nfs else "cifs"

        # Initialize context; populate from user-provided URLs or by
        # provisioning fresh Azure shares.
        ctx = AzureFileShareContext(runner=runner, protocol=proto_label)

        if self._file_share_urls:
            self._setup_provided_shares(log, node, ctx, runner, is_nfs)
        else:
            (
                share_names,
                all_share_names,
                names_dict,
                per_share_quota,
            ) = self._create_worker_shares(runner, random_str)
            ctx.share_names = share_names
            ctx.all_share_names = all_share_names

            share_desc = "NFS shares" if is_nfs else "file shares"
            log.info(
                f"Creating {len(ctx.all_share_names)} Azure {share_desc} for workers"
            )

            # NFS requires:
            # - allow_shared_key_access=False (NFS uses network-based auth)
            # - enable_https_traffic_only=False (NFS doesn't use HTTPS)
            # - skip_mount=True (NFS mounting is done separately with NFSClient)
            deploy_kwargs: Dict[str, Any] = {
                "node": node,
                "environment": environment,
                "names": names_dict,
                "azure_file_share": azure_file_share,
                "file_share_quota_in_gb": per_share_quota,
                "provisioned_bandwidth_mibps": 110,
                "provisioned_iops": 3110,
            }
            if is_nfs:
                deploy_kwargs.update(
                    protocol=FileShareProtocol.NFS,
                    allow_shared_key_access=False,
                    enable_private_endpoint=True,
                    enable_https_traffic_only=False,
                    skip_mount=True,
                )
            ctx.fs_url_dict = _deploy_azure_file_share(**deploy_kwargs)

            # Private endpoint DNS can lag its creation
            # Wait until the VM resolves the share host so worker mounts don't fail.
            share_host = (
                f"{azure_file_share.storage_account_name}.file.core.windows.net"
            )
            log.info(f"Waiting for private DNS resolution of {share_host}")
            check_till_timeout(
                lambda: node.execute(
                    f"getent hosts {share_host}", shell=True, sudo=True
                ).exit_code
                == 0,
                timeout_message=f"private DNS resolution for {share_host}",
                timeout=300,  # PE DNS propagation can take a few minutes
                interval=10,
            )

            # Configure protocol-specific mount options
            if is_nfs:
                ctx.nfs_server = (
                    f"{azure_file_share.storage_account_name}.file.core.windows.net"
                )
                ctx.mount_opts = _default_nfs_mount_opts
                ctx.xfstests_mount_opts = _default_nfs_mount
            else:
                ctx.mount_opts = (
                    f"-o {self._smb_mount},"
                    f"credentials={azure_file_share.credential_file}"
                )
                ctx.xfstests_mount_opts = ctx.mount_opts  # Same for SMB

        # Create worker mount points on the VM
        self._create_worker_mount_points(node, runner)

        excluded_tests = (
            _default_nfs_excluded_tests if is_nfs else self._smb_excluded_tests
        )

        # Configure each worker's local.config with worker-specific paths
        worker_paths = runner.worker_paths
        for worker_id in runner.worker_ids():
            test_mount = f"{_test_folder}_worker_{worker_id}"
            scratch_mount = f"{_scratch_folder}_worker_{worker_id}"
            worker_path = worker_paths[worker_id - 1]

            test_dev, scratch_dev, mount_wrapper_config = self._prepare_worker_devices(
                node,
                xfstests,
                ctx,
                azure_file_share,
                worker_id,
                worker_path,
                test_mount,
                scratch_mount,
                log,
            )

            xfstests.set_local_config(
                scratch_dev=scratch_dev,
                scratch_mnt=scratch_mount,
                test_dev=test_dev,
                test_folder=test_mount,
                file_system=proto_label,
                test_section=proto_label,
                mount_opts=ctx.xfstests_mount_opts,
                testfs_mount_opts=ctx.xfstests_mount_opts,
                additional_parameters=mount_wrapper_config,
                overwrite_config=True,
                xfstests_path=worker_path,
            )

            xfstests.set_excluded_tests(
                excluded_tests,
                xfstests_path=worker_path,
            )

        # User-provided shares persist across runs; wipe stale contents so this
        # run starts clean even if a prior run crashed before cleanup.
        if self._file_share_urls:
            self._wipe_user_supplied_shares(log, node, ctx)

        return ctx

    def _setup_provided_shares(
        self,
        log: Logger,
        node: RemoteNode,
        ctx: AzureFileShareContext,
        runner: XfstestsParallelRunner,
        is_nfs: bool,
    ) -> None:
        """
        Populate the context from user-provided share URLs instead of
        provisioning new Azure shares. URLs are given as test/scratch pairs per
        worker: SMB as //host/share, NFS as host:/account/share. All shares
        must live in the same storage account.
        """
        account_name = ""
        for worker_id, pair_start in enumerate(
            range(0, len(self._file_share_urls), 2), start=1
        ):
            for share_url, key in (
                (self._file_share_urls[pair_start], f"test_{worker_id}"),
                (self._file_share_urls[pair_start + 1], f"scratch_{worker_id}"),
            ):
                if is_nfs:
                    # host:/account/share -> server, export, share name, account
                    server, _, export = share_url.partition(":")
                    share_name = export.rstrip("/").rsplit("/", 1)[-1]
                    share_account = server.split(".")[0]
                    ctx.nfs_server = server
                else:
                    # //host/share -> share name, account
                    parts = share_url.lstrip("/").split("/")
                    share_name = parts[-1]
                    share_account = parts[0].split(".")[0]
                if account_name and share_account != account_name:
                    raise LisaException(
                        f"Provided share '{share_url}' is in storage account "
                        f"'{share_account}', but expected '{account_name}'. All "
                        "shares must be in the same storage account."
                    )
                account_name = share_account
                ctx.share_names[key] = share_name
                ctx.all_share_names.append(share_name)
                ctx.fs_url_dict[share_name] = share_url

        if is_nfs:
            ctx.mount_opts = _default_nfs_mount_opts
            ctx.xfstests_mount_opts = _default_nfs_mount
        elif "sec=krb5" in self._smb_mount:
            # Kerberos mounts authenticate without a credentials file.
            ctx.mount_opts = f"-o {self._smb_mount}"
            ctx.xfstests_mount_opts = ctx.mount_opts
        else:
            # User SCPs the credentials file into the VM home directory.
            username = node.tools[Whoami].get_username()
            cred_file = f"/home/{username}/smbcredentials/{account_name}.cred"
            if not node.shell.exists(node.get_pure_path(cred_file)):
                raise LisaException(
                    f"SMB credentials file '{cred_file}' not found. Upload the "
                    f"credentials file for storage account '{account_name}' to "
                    "the VM home directory before running with file_share_urls."
                )
            node.tools[Chmod].chmod(cred_file, "0600", sudo=True)
            ctx.mount_opts = f"-o {self._smb_mount},credentials={cred_file}"
            ctx.xfstests_mount_opts = ctx.mount_opts

        ctx.user_provided_file_share_urls = True
        log.info(
            f"Using {len(ctx.all_share_names)} user-provided "
            f"{ctx.protocol.upper()} shares from storage account '{account_name}'"
        )

    def _wipe_user_supplied_shares(
        self,
        log: Logger,
        node: RemoteNode,
        ctx: AzureFileShareContext,
    ) -> None:
        """
        Wipe the contents of user-provided shares before a run so leftover
        state from a prior run (including one that crashed before cleanup)
        cannot pollute results. The shares themselves are preserved.
        """
        # Same helper as the worker mounts, so the wipe honours aznfs TLS.
        nfs_helper = (
            self._get_nfs_mount_helper(node, log) if ctx.protocol == "nfs" else None
        )
        for share_name in ctx.all_share_names:
            device = ctx.fs_url_dict[share_name]
            wipe_mount = f"/mnt/xfs_wipe_{share_name}"
            log.info(f"Wiping user-provided share {share_name} for clean state")

            # A mount failure here means a bad URL/credentials; fail clearly.
            if nfs_helper:
                server, _, export = device.partition(":")
                nfs_helper.setup(server, export, wipe_mount, options=ctx.mount_opts)
            else:
                # SMB mount_opts carry a leading "-o"; Mount.mount adds its own.
                node.tools[Mount].mount(
                    device,
                    wipe_mount,
                    fs_type=FileSystem.cifs,
                    options=ctx.mount_opts.removeprefix("-o "),
                )

            try:
                wipe_result = node.tools[Find].delete_files(
                    node.get_pure_path(wipe_mount),
                    min_depth=1,
                    sudo=True,
                    expected_exit_code=None,
                )
                if wipe_result.exit_code != 0:
                    log.info(
                        f"Could not fully wipe share {share_name}; proceeding "
                        f"with possibly stale contents: {wipe_result.stdout} "
                        f"{wipe_result.stderr}"
                    )
            finally:
                if nfs_helper:
                    nfs_helper.stop(wipe_mount)
                else:
                    node.tools[Mount].umount("", wipe_mount, erase=False)
                    node.tools[Rm].remove_directory(wipe_mount, sudo=True)

    def _run_azure_file_share_xfstests(
        self,
        log: Logger,
        log_path: Path,
        result: TestResult,
        protocol: FileShareProtocol,
    ) -> None:
        is_nfs = protocol == FileShareProtocol.NFS
        proto_label = "nfs" if is_nfs else "cifs"
        testcases = _default_nfs_testcases if is_nfs else self._smb_testcases

        environment = result.environment
        assert environment, "fail to get environment from testresult"
        assert isinstance(environment.platform, AzurePlatform)
        node = cast(RemoteNode, environment.nodes[0])

        # CIFS kernel module is required only for the SMB transport.
        if not is_nfs and not node.tools[KernelConfig].is_enabled("CONFIG_CIFS"):
            raise UnsupportedDistroException(
                node.os, "current distro is not enabled with cifs module."
            )

        xfstests = self._install_xfstests(node)
        azure_file_share = node.features[AzureFileShare]
        random_str = generate_random_chars(string.ascii_lowercase + string.digits, 10)

        if self._storage_account_name:
            azure_file_share.set_storage_account_name(self._storage_account_name)

        # Provided shares come in test/scratch pairs; an odd count is an
        # invalid config that would mispair shares, so fail.
        if self._file_share_urls and len(self._file_share_urls) % 2 != 0:
            raise LisaException(
                "file_share_urls must list a test and scratch share per worker "
                f"(even count); got {len(self._file_share_urls)} URLs."
            )
        runner = XfstestsParallelRunner(
            xfstests=xfstests,
            log=log,
            worker_count=self._worker_count,
        )
        log.info(
            f"Using {runner.worker_count} parallel workers for {proto_label} xfstests"
        )

        ctx = AzureFileShareContext(runner=runner, protocol=proto_label)

        try:
            # set_max_session() closes the SSH connection; the echo forces a
            # reconnect before parallel workers spawn, avoiding a shell race
            # where workers see _is_initialized=True but _inner_shell is None.
            log.debug(
                f"Increasing SSH MaxSessions for {runner.worker_count} "
                "parallel workers"
            )
            node.tools[Ssh].set_max_session()
            node.execute("echo 'SSH reconnected'")

            runner.create_workers()

            ctx = self._setup_azure_file_share_workers(
                log=log,
                node=node,
                xfstests=xfstests,
                environment=environment,
                azure_file_share=azure_file_share,
                runner=runner,
                random_str=random_str,
                protocol=protocol,
            )

            all_tests = testcases.split()
            test_batches = runner.split_tests(all_tests)
            log.info(
                f"Split {len(all_tests)} tests into {runner.worker_count} batches: "
                f"{[len(b) for b in test_batches]} tests each"
            )
            log.info(
                f"Running xfstests against Azure Files {proto_label} "
                "with parallel workers"
            )

            # Execute tests in parallel using the runner
            worker_results = runner.run_parallel(
                test_batches=test_batches,
                log_path=log_path,
                result=result,
                test_section=proto_label,
                timeout=self.TIME_OUT,
                run_id_prefix=f"{proto_label}_worker",
            )

            # Aggregate results (raises on failure)
            _, _, ctx.test_failed = runner.aggregate_results(worker_results)
        except Exception:
            ctx.test_failed = True
            raise
        finally:
            self._cleanup_azure_workers(
                log=log,
                node=node,
                ctx=ctx,
                azure_file_share=azure_file_share,
                environment=environment,
            )

    @TestCaseMetadata(
        description="""
        This test case will run cifs xfstests testing against
        azure file share.
        The case will provision storage account with private endpoint
        and use access key // ntlmv2 for authentication.

        Parallel Execution:
        Tests are split across multiple workers (default: 4) to reduce
        total execution time. Each worker gets its own:
        - xfstests directory copy (to avoid shared state conflicts)
        - Azure File Share pair (CIFS doesn't support subdirectory mounts)
        - Test and scratch mount points
        """,
        requirement=simple_requirement(
            min_core_count=8,
            supported_platform_type=[AZURE, HYPERV],
            unsupported_os=[BSD, Windows],
        ),
        timeout=TIME_OUT,
        use_new_environment=True,
        priority=5,
    )
    def verify_azure_file_share(
        self, log: Logger, log_path: Path, result: TestResult
    ) -> None:
        self._run_azure_file_share_xfstests(
            log, log_path, result, FileShareProtocol.SMB
        )

    @TestCaseMetadata(
        description="""
        This test case runs xfstests against Azure Files NFSv4.1 shares.

        This is similar to verify_azure_file_share but uses NFSv4.1 protocol
        instead of SMB/CIFS. Azure Files NFS requires:
        - Premium FileStorage storage account
        - Private endpoint connectivity (NFS doesn't support public endpoints)
        - NFSv4.1 protocol support

        Parallel Execution:
        Tests are split across multiple workers (default: 4) to reduce
        total execution time. Each worker gets its own:
        - xfstests directory copy (to avoid shared state conflicts)
        - Azure NFS File Share pair (test + scratch)
        - Test and scratch mount points

        Reference:
        https://learn.microsoft.com/en-us/azure/storage/files/files-nfs-protocol
        """,
        requirement=simple_requirement(
            min_core_count=8,
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
        ),
        timeout=TIME_OUT,
        use_new_environment=True,
        priority=5,
    )
    def verify_azure_file_share_nfsv4(
        self, log: Logger, log_path: Path, result: TestResult
    ) -> None:
        self._run_azure_file_share_xfstests(
            log, log_path, result, FileShareProtocol.NFS
        )

    def after_case(self, log: Logger, **kwargs: Any) -> None:
        """
        Cleanup after every case in this suite. Handles both sequential
        (data-disk/NVMe) and parallel Azure Files tests: removes device-mapper
        devices, unmounts standard and per-worker mount points, deletes worker
        xfstests copies, and strips test/scratch entries from fstab. The
        worker loops are best-effort (try/except) so they no-op for the
        non-parallel tests where those resources never existed.
        """
        try:
            node: Node = kwargs.pop("node")
            for path in [
                "/dev/mapper/delay-test",
                "/dev/mapper/huge-test",
                "/dev/mapper/huge-test-zero",
            ]:
                if 0 == node.execute(f"ls -lt {path}", sudo=True).exit_code:
                    node.execute(f"dmsetup remove {path}", sudo=True)

            # Unmount standard mount points (used by all tests)
            for mount_point in [_scratch_folder, _test_folder]:
                node.tools[Mount].umount("", mount_point, erase=False)

            # Best-effort cleanup of per-worker mounts (parallel Azure Files only).
            for worker_id in range(1, self._worker_count + 1):
                for base_mount in [_test_folder, _scratch_folder]:
                    worker_mount = f"{base_mount}_worker_{worker_id}"
                    try:
                        node.tools[Mount].umount("", worker_mount, erase=False)
                    except Exception:
                        pass  # Best effort - resource may not exist

            # Best-effort removal of per-worker xfstests copies.
            xfstests: Xfstests = node.tools[Xfstests]
            for worker_id in range(1, self._worker_count + 1):
                try:
                    xfstests.cleanup_worker_copy(
                        worker_id, base_dir=DEFAULT_WORKER_BASE_DIR
                    )
                except Exception:
                    pass  # Best effort - resource may not exist

            # Strip test/scratch fstab entries (CIFS only; NFS never adds them).
            # Pattern matches both standard and /mnt/*_worker_N mounts.
            for base_mount in [_test_folder, _scratch_folder]:
                node.execute(
                    f"sed -i '\\#{base_mount}#d' /etc/fstab",
                    sudo=True,
                    shell=True,
                )
        except Exception as e:
            raise BadEnvironmentStateException(f"after case, {e}")

    def _execute_xfstests(
        self,
        log_path: Path,
        xfstests: Xfstests,
        result: TestResult,
        data_disk: str = "",
        test_dev: str = "",
        scratch_dev: str = "",
        file_system: FileSystem = FileSystem.xfs,
        test_type: str = "generic/quick",
        test_cases: str = "",
        excluded_tests: str = "",
        mount_opts: str = "",
        testfs_mount_opts: str = "",
    ) -> None:
        environment = result.environment
        assert environment, "fail to get environment from testresult"

        node = cast(RemoteNode, environment.nodes[0])
        # test_group is a combination of <file_system>/<test_type>.
        # supported values for test_type are quick, auto, db and more.
        # check tests/*/group.list in xfstests-dev directory after 'make install'
        # Note: you must use correct section name from local.config when using
        # test_group
        # a test group for XFS will fail for a config for ext or btrfs
        test_group: str = ""
        if not test_type or test_type == file_system.name:
            test_group = f"{file_system.name}/quick"
        else:
            test_group = test_type
        # Fix Mariner umask for xfstests
        if isinstance(node.os, CBLMariner):
            echo = node.tools[Echo]
            profile_path = node.get_pure_path("/etc/profile")
            echo.write_to_file("umask 0022\n", profile_path, sudo=True, append=True)
            # Close the current session to apply the umask change on the next login
            node.close()

        # TODO: will include generic/641 once the kernel contains below fix.
        # exclude this case generic/641 temporarily
        # it will trigger oops on RHEL8.3/8.4, VM will reboot
        # lack of commit 5808fecc572391867fcd929662b29c12e6d08d81
        if isinstance(node.os, Redhat) and node.os.information.version >= "8.3.0":
            excluded_tests += " generic/641"

        # prepare data disk when xfstesting target is data disk
        if data_disk:
            _prepare_data_disk(
                node,
                data_disk,
                {test_dev: _test_folder, scratch_dev: _scratch_folder},
                file_system=file_system,
            )
        # We mark test_section as the name of the file system.
        xfstests.set_local_config(
            file_system=file_system.name,
            scratch_dev=scratch_dev,
            scratch_mnt=_scratch_folder,
            test_dev=test_dev,
            test_folder=_test_folder,
            test_section=file_system.name,
            mount_opts=mount_opts,
            testfs_mount_opts=testfs_mount_opts,
            overwrite_config=True,
        )
        xfstests.set_excluded_tests(excluded_tests)
        # Reduce run_test timeout by 30s to let it complete before case Timeout.
        # Set to 30 for safety check to ensure test finishes before LISA times out.
        # We mark test_section as the name of the file system.
        # Test group is a combination of <file_system>/<test_type> generated previously
        # test_cases is a string of test cases separated by space, can be empty.
        # If specified, it will add additional cases to the ones from test_group minus
        # exclusion list.
        xfstests.run_test(
            test_section=file_system.name,
            test_group=test_group,
            log_path=log_path,
            result=result,
            data_disk=data_disk,
            test_cases=test_cases,
            timeout=self.TIME_OUT - 30,
        )

    def _install_xfstests(self, node: Node) -> Xfstests:
        try:
            xfstests: Xfstests = node.tools.get(
                Xfstests, repo=self._xfstests_repo, branch=self._xfstests_branch
            )
            return xfstests
        except UnsupportedDistroException as e:
            raise SkippedException(e)

    def _check_btrfs_supported(self, node: Node) -> None:
        if not node.tools[KernelConfig].is_enabled("CONFIG_BTRFS_FS"):
            raise SkippedException("Current distro doesn't support btrfs file system.")

    def _get_partition_suffix(self, disk: str) -> str:
        """
        Returns the partition suffix based on the disk type.
        (for partitions like /dev/nvme0n2p1, /dev/nvme0n2p2).
        If it's an NVMe disk, it returns "p"
        (for partitions like /dev/sda1, /dev/sda2)
        If it's a SCSI disk, it returns ""
        """
        if "nvme" in disk:
            return "p"
        else:
            return ""
