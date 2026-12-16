# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""
VM Specification Test Suite

Each test reads the expected hardware specification from the VM size's
Azure container policy (the ``resource_sku`` capabilities published by
the platform). After the platform provisions the VM, the suite asserts
that what the guest actually sees matches what the container policy declared.
"""

import re
from shlex import quote
from typing import Any, Dict, List, Optional, cast
from uuid import uuid4

from assertpy import assert_that

from lisa import (
    Environment,
    Logger,
    Node,
    SkippedException,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    schema,
    search_space,
    simple_requirement,
)
from lisa.features import Disk, Gpu, Infiniband, Nvme
from lisa.features.nvme import NvmeSettings
from lisa.microsoft.testsuites.network.common import (
    initialize_nic_info,
    skip_if_no_synthetic_nics,
    sriov_basic_test,
)
from lisa.operating_system import BSD, CpuArchitecture, Windows
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.common import AzureNodeSchema
from lisa.sut_orchestrator.azure.features import AzureDiskOptionSettings
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.tools import Df, Dmesg, Fio, Lsblk, Lscpu, Lspci
from lisa.util import LisaException, constants

# Percentage tolerance for memory comparison. Hypervisor / firmware
# reserve a portion of RAM that is not visible to the OS.
_MEMORY_TOLERANCE_PERCENT = 2

_RESOURCE_DISK_SIZE_TOLERANCE_PERCENT = 2

# Percentage tolerance for IOPS / throughput comparisons.
_PERF_TOLERANCE_PERCENT = 7

# Number of iterations for performance tests; the best result is used.
_PERF_ITERATIONS = 3

# fio run time (seconds) for sustained performance tests.
_PERF_RUN_TIME_SECONDS = 120


def _vm_size(node: Node) -> str:
    """Return the Azure VM size string for log labels (best-effort)."""
    try:
        return (
            node.capability.get_extended_runbook(AzureNodeSchema, AZURE).vm_size
            or "unknown"
        )
    except Exception:
        return "unknown"


def _get_azure_raw_caps(
    environment: Environment, node: Node, log: Logger
) -> Dict[str, str]:
    """
    Return the raw Azure SKU capability map (container policy) for the
    VM size that backs ``node``.

    Skips the test when the platform is not Azure or when no capability
    information is available for the VM size.
    """
    platform = environment.platform
    if platform is None or platform.type_name() != AZURE:
        raise SkippedException(
            "Azure container policy is only available on the Azure platform."
        )
    azure_platform = cast(AzurePlatform, platform)
    node_runbook = node.capability.get_extended_runbook(AzureNodeSchema, AZURE)
    location_info = azure_platform.get_location_info(node_runbook.location, log)
    capability = location_info.capabilities.get(node_runbook.vm_size)
    if capability is None:
        raise SkippedException(
            f"No SKU capability info available for vm size "
            f"{node_runbook.vm_size} in {node_runbook.location}."
        )
    return {
        cap["name"]: cap["value"]
        for cap in capability.resource_sku.get("capabilities", [])
    }


def _required_int_cap(caps: Dict[str, str], name: str) -> int:
    """Return ``caps[name]`` as an int, or skip if missing / non-positive."""
    raw = caps.get(name)
    if raw is None or str(raw).strip() == "":
        raise SkippedException(
            f"Container policy does not publish '{name}' for this VM size."
        )
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise SkippedException(
            f"Container policy '{name}' value {raw!r} is not an integer."
        ) from exc
    if value <= 0:
        raise SkippedException(
            f"Container policy '{name}' is {value} (zero or negative)."
        )
    return value


def _resolved_int(value: Any, name: str) -> int:
    """
    Return a concrete int from a NodeSpace capability field.

    NodeSpace fields use ``search_space.CountSpace`` (int or IntRange).
    After the platform resolves a node, these fields should be concrete
    ints; if not, skip with a clear message.
    """
    if isinstance(value, bool):
        raise SkippedException(f"Capability '{name}' is a bool, expected int.")
    if isinstance(value, int):
        return value
    raise SkippedException(
        f"Capability '{name}' is not a concrete integer (got {value!r})."
    )


def _expected_max_nic_count(node: Node) -> int:
    """Return the resolved max NIC count from the node capability."""
    nic = node.capability.network_interface
    if nic is None:
        raise SkippedException(
            "node.capability.network_interface is not set - cannot determine "
            "expected NIC count from container policy."
        )
    return _resolved_int(nic.max_nic_count, "network_interface.max_nic_count")


def _disk_size_in_bytes(node: Node, device: str) -> int:
    result = node.tools[Lsblk].run(
        f"--bytes --nodeps --noheadings --output SIZE {quote(device)}",
        force_run=True,
        sudo=True,
        expected_exit_code=0,
        expected_exit_code_failure_message=f"Cannot read raw size of {device}",
    )
    raw_size = result.stdout.strip()
    if not raw_size.isdecimal() or int(raw_size) <= 0:
        raise LisaException(f"Invalid raw size for {device}: {raw_size!r}")
    return int(raw_size)


def _expected_max_data_disk_count(node: Node) -> int:
    """Return the resolved max data disk count from the node capability."""
    disk = node.capability.disk
    if disk is None:
        raise SkippedException(
            "node.capability.disk is not set - cannot determine expected "
            "max data disk count from container policy."
        )
    return _resolved_int(disk.max_data_disk_count, "disk.max_data_disk_count")


def _require_disk_performance(
    node: Node, required_iops: int, required_bytes_per_second: int
) -> None:
    disk = node.capability.disk
    if disk is None:
        raise SkippedException(
            "Disk capability is unavailable - cannot verify provisioned performance."
        )
    count = _resolved_int(disk.data_disk_count, "disk.data_disk_count")
    iops = _resolved_int(disk.data_disk_iops, "disk.data_disk_iops")
    throughput = _resolved_int(disk.data_disk_throughput, "disk.data_disk_throughput")
    aggregate_iops = count * iops
    aggregate_bytes_per_second = count * throughput * 1_000_000
    if (
        count <= 0
        or iops <= 0
        or throughput <= 0
        or aggregate_iops < required_iops
        or aggregate_bytes_per_second < required_bytes_per_second
    ):
        raise SkippedException(
            f"Provisioned disks cannot validate the VM limit: {count} disks "
            f"provide {aggregate_iops} IOPS and "
            f"{aggregate_bytes_per_second} bytes/s; benchmark requires "
            f"{required_iops} IOPS and {required_bytes_per_second} bytes/s."
        )


@TestSuiteMetadata(
    area="vm_spec",
    category="functional",
    description="""
    Validates that a provisioned Azure VM matches the hardware
    specification published by its container policy (Azure SKU
    capabilities): CPU count and architecture, memory, GPU count, NIC
    count, disk controllers, data disk sizes and count, local NVMe
    capacity and count, and disk IOPS / throughput.

    Each disk IOPS and throughput test requires a fresh environment.
    """,
    requirement=simple_requirement(supported_platform_type=[AZURE]),
)
class VmSpec(TestSuite):
    """Validate VM hardware against the Azure container policy."""

    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify the guest CPU architecture against CpuArchitectureType
        from the Azure SKU. Normalize Azure x64/Arm64 names to the
        architecture reported by lscpu. Skip missing or unknown SKU
        architecture values; fail when the guest architecture differs.
        """,
        priority=1,
        requirement=simple_requirement(
            supported_platform_type=[AZURE], unsupported_os=[BSD, Windows]
        ),
    )
    def verify_vm_cpu_architecture(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        caps = _get_azure_raw_caps(environment, node, log)
        raw_architecture = caps.get("CpuArchitectureType", "").strip()
        architectures = {
            "x64": CpuArchitecture.X64,
            "arm64": CpuArchitecture.ARM64,
        }
        expected = architectures.get(raw_architecture.lower())
        if expected is None:
            raise SkippedException(
                f"Missing or unsupported CpuArchitectureType: {raw_architecture!r}"
            )
        actual = node.tools[Lscpu].get_architecture(force_run=True)
        vm_size = _vm_size(node)
        log.info(
            f"VM size: {vm_size} - expected CPU architecture: {expected}, "
            f"actual: {actual}"
        )
        assert_that(actual).described_as(
            f"VM size {vm_size}: CPU architecture must match {raw_architecture}"
        ).is_equal_to(expected)

    # ------------------------------------------------------------------
    # CPU validation
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify that the VM's vCPU count matches the value published by
        the VM size's container policy.

        Steps:
        1. Read expected vCPU count from ``node.capability.core_count``.
        2. Query the VM's actual vCPU count via ``lscpu``.
        3. Assert they are equal.
        """,
        priority=1,
    )
    def verify_vm_cpu_count(self, node: Node, log: Logger) -> None:
        expected_cpu = _resolved_int(node.capability.core_count, "core_count")
        actual_cpu = node.tools[Lscpu].get_thread_count()
        vm_size = _vm_size(node)
        log.info(
            f"VM size: {vm_size} - expected CPUs: {expected_cpu}, "
            f"actual CPUs: {actual_cpu}"
        )
        assert_that(actual_cpu).described_as(
            f"VM size {vm_size}: expected {expected_cpu} vCPUs "
            f"but found {actual_cpu}"
        ).is_equal_to(expected_cpu)

    # ------------------------------------------------------------------
    # Memory validation
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify that the VM's total memory is within an acceptable range
        of the value published by the VM size's container policy.

        A tolerance of 2% is allowed because the hypervisor and
        firmware reserve a portion of RAM that is not visible to the OS.

        Steps:
        1. Read expected memory (MB) from ``node.capability.memory_mb``.
        2. Read actual total memory from the kernel boot line
           ``Memory: <available>K/<total>K available`` reported by
           ``dmesg`` (the second number is the total memory the kernel
           saw from BIOS / firmware).
        3. Assert the actual value is within 2% of expected (and not
           greater than the declared value).
        """,
        priority=1,
    )
    def verify_vm_memory(self, node: Node, log: Logger) -> None:
        expected_memory_mb = _resolved_int(node.capability.memory_mb, "memory_mb")
        actual_memory_mb = _read_total_memory_mb_from_dmesg(node)
        vm_size = _vm_size(node)
        log.info(
            f"VM size: {vm_size} - expected memory: {expected_memory_mb} MB, "
            f"actual memory: {actual_memory_mb} MB"
        )
        lower_bound = int(expected_memory_mb * (100 - _MEMORY_TOLERANCE_PERCENT) / 100)
        # VMs typically report slightly less memory than the nominal value
        # due to hypervisor/firmware reservations, so we allow the actual
        # memory to be up to the expected value but not above it.
        upper_bound = expected_memory_mb
        assert_that(actual_memory_mb).described_as(
            f"VM size {vm_size}: expected ~{expected_memory_mb} MB memory "
            f"but found {actual_memory_mb} MB "
            f"(tolerance {_MEMORY_TOLERANCE_PERCENT}%)"
        ).is_between(lower_bound, upper_bound)

    # ------------------------------------------------------------------
    # GPU count validation
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify that the VM exposes the expected number of GPU devices
        as published by the container policy.

        Steps:
        1. Read expected GPU count from ``node.capability.gpu_count``.
        2. Query GPU PCI controllers via ``lspci`` across vendors,
           excluding Microsoft virtual display devices.
        3. Assert the GPU device count matches.
        """,
        priority=1,
        requirement=simple_requirement(
            supported_platform_type=[AZURE], min_gpu_count=1
        ),
    )
    def verify_vm_gpu_count(self, node: Node, log: Logger) -> None:
        expected_gpu_count = _resolved_int(node.capability.gpu_count, "gpu_count")
        vm_size = _vm_size(node)

        gpu_devices = Gpu.remove_virtual_gpus(
            node.tools[Lspci].get_devices_by_type(
                constants.DEVICE_TYPE_GPU, force_run=True
            )
        )
        actual_gpu_count = len(gpu_devices)
        log.info(
            f"VM size: {vm_size} - expected GPUs: {expected_gpu_count}, "
            f"actual GPUs: {actual_gpu_count}"
        )
        assert_that(actual_gpu_count).described_as(
            f"VM size {vm_size}: expected {expected_gpu_count} GPU device(s) "
            f"but found {actual_gpu_count}"
        ).is_equal_to(expected_gpu_count)

    # ------------------------------------------------------------------
    # SR-IOV NIC count validation
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify the VM exposes the maximum number of accelerated NICs.
        Validate PCI devices separately using the NIC-to-device mapping;
        multiple MANA NICs can share a single PCI VF.

        Steps:
        1. Provision a fresh VM with max SR-IOV NICs (choose_max_value).
        2. Read expected NIC count from
           ``node.capability.network_interface.max_nic_count``.
        3. Run initialize_nic_info to validate NIC/IP/VF pairing.
        4. Run sriov_basic_test to verify SR-IOV modules and VFs.
        5. Count Ethernet NICs with VF associations, excluding InfiniBand.
        6. Assert accelerated NIC count matches expected.
        """,
        priority=1,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            network_interface=schema.NetworkInterfaceOptionSettings(
                data_path=schema.NetworkDataPath.Sriov,
                nic_count=search_space.IntRange(min=2, choose_max_value=True),
            ),
        ),
    )
    def verify_vm_max_sriov_nic_count(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        expected_nic_count = _expected_max_nic_count(node)
        vm_size = _vm_size(node)

        # Validate SR-IOV NIC info: IP assignment + VF pairing
        initialize_nic_info(environment, is_sriov=True)
        # Verify SR-IOV modules loaded and VF device counts
        sriov_basic_test(environment)

        accelerated_nics = node.nics.get_pci_nics(exclude_ib=True)
        vf_slots = set(node.nics.get_device_slots(exclude_ib=True))
        log.info(
            f"VM size: {vm_size} - expected accelerated NICs: {expected_nic_count}, "
            f"actual NICs: {accelerated_nics}, distinct PCI slots: {vf_slots}"
        )
        assert_that(accelerated_nics).described_as(
            f"VM size {vm_size}: expected {expected_nic_count} accelerated "
            "Ethernet NICs with VF associations"
        ).is_length(expected_nic_count)

    # ------------------------------------------------------------------
    # Synthetic NIC count validation
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify the VM supports the expected number of synthetic NICs by
        provisioning with the maximum NIC count and validating that
        each NIC receives an IP address.

        Steps:
        1. Provision a fresh VM with max synthetic NICs (choose_max_value).
        2. Read expected NIC count from
           ``node.capability.network_interface.max_nic_count``.
        3. Skip if the VM has no synthetic NIC devices.
        4. Run initialize_nic_info to validate NIC/IP assignment.
        5. Count only synthetic Ethernet NICs, excluding InfiniBand.
        6. Assert synthetic Ethernet NIC count matches expected.
        """,
        priority=1,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            network_interface=schema.NetworkInterfaceOptionSettings(
                data_path=schema.NetworkDataPath.Synthetic,
                nic_count=search_space.IntRange(min=2, choose_max_value=True),
            ),
        ),
    )
    def verify_vm_max_synthetic_nic_count(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        expected_nic_count = _expected_max_nic_count(node)
        vm_size = _vm_size(node)

        skip_if_no_synthetic_nics(node)
        # Validate synthetic NIC info: IP assignment
        initialize_nic_info(environment, is_sriov=False)

        synthetic_nics = [
            nic_name
            for nic_name in node.nics.get_synthetic_devices()
            if not node.nics.get_nic(nic_name).is_infiniband
        ]
        actual_nic_count = len(synthetic_nics)
        log.info(
            f"VM size: {vm_size} - expected NICs: {expected_nic_count}, "
            f"actual synthetic NICs: {actual_nic_count}"
        )
        assert_that(actual_nic_count).described_as(
            f"VM size {vm_size}: expected {expected_nic_count} synthetic NICs "
            f"but found {actual_nic_count}"
        ).is_equal_to(expected_nic_count)

    # ------------------------------------------------------------------
    # InfiniBand / RDMA NIC count validation
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify that the VM exposes at least one InfiniBand / RDMA NIC
        when the VM size's container policy advertises ``RdmaEnabled =
        True``, and log the number of RDMA NICs available.

        Steps:
        1. Read ``RdmaEnabled`` from the container policy; skip if the
           SKU does not advertise RDMA.
        2. Enumerate InfiniBand PCI devices via ``lspci`` using the
           ``DEVICE_TYPE_INFINIBAND`` Mellanox device-id mapping.
        3. Assert at least one IB device is present and log the count.
        """,
        priority=1,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
            supported_features=[Infiniband],
        ),
    )
    def verify_vm_infiniband_nic_count(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        caps = _get_azure_raw_caps(environment, node, log)
        rdma_enabled = str(caps.get("RdmaEnabled", "")).strip().lower() == "true"
        vm_size = _vm_size(node)
        if not rdma_enabled:
            raise SkippedException(
                f"VM size {vm_size}: container policy does not advertise "
                f"RdmaEnabled=True - skipping InfiniBand NIC check."
            )

        lspci = node.tools[Lspci]
        ib_slots = lspci.get_device_names_by_type(
            constants.DEVICE_TYPE_INFINIBAND, force_run=True
        )
        ib_nic_count = len(ib_slots)
        log.info(
            f"VM size: {vm_size} - found {ib_nic_count} RDMA / InfiniBand "
            f"NIC(s) via lspci (slots: {ib_slots})"
        )
        assert_that(ib_nic_count).described_as(
            f"VM size {vm_size}: container policy advertises RdmaEnabled=True "
            f"but no InfiniBand PCI devices were found via lspci."
        ).is_greater_than_or_equal_to(1)

    # ------------------------------------------------------------------
    # Max data disk count validation — provision with max disks
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify that the VM supports the expected maximum number of data
        disks by provisioning with the maximum disk count allowed by the
        VM size's container policy and confirming the disks are visible
        inside the guest.

        Steps:
        1. Provision a fresh VM with max data disks (choose_max_value).
        2. Read expected max disks from
           ``node.capability.disk.max_data_disk_count``.
        3. Discover all attached raw data disks inside the guest.
        4. Assert the attached disk count matches.
        """,
        priority=1,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.PremiumSSDLRS,
                data_disk_count=search_space.IntRange(min=1, choose_max_value=True),
            ),
        ),
    )
    def verify_vm_max_premium_ssd_disk_count(self, node: Node, log: Logger) -> None:
        self._verify_max_data_disk_count(node, log)

    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify that the VM supports the maximum number of Standard SSD
        data disks allowed by the VM size's container policy.
        Provision a fresh VM with the maximum disk count, discover the
        attached raw data disks inside the guest, and assert their count
        matches node.capability.disk.max_data_disk_count.
        """,
        priority=1,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.StandardSSDLRS,
                data_disk_count=search_space.IntRange(min=1, choose_max_value=True),
            ),
        ),
    )
    def verify_vm_max_standard_ssd_disk_count(self, node: Node, log: Logger) -> None:
        self._verify_max_data_disk_count(node, log)

    def _verify_max_data_disk_count(self, node: Node, log: Logger) -> None:
        expected_max_disks = _expected_max_data_disk_count(node)
        vm_size = _vm_size(node)

        # Discover all raw data disks visible inside the guest
        data_disks = node.features[Disk].get_raw_data_disks()
        actual_disk_count = len(data_disks)
        log.info(
            f"VM size: {vm_size} - expected max disks: {expected_max_disks}, "
            f"actual data disks: {actual_disk_count} {data_disks}"
        )
        assert_that(actual_disk_count).described_as(
            f"VM size {vm_size}: expected {expected_max_disks} data disks "
            f"but found {actual_disk_count} inside the guest"
        ).is_equal_to(expected_max_disks)

    # ------------------------------------------------------------------
    # Disk controller and capacity validation
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify the resolved disk controller type is advertised by the
        SKU's DiskControllerTypes and matches the guest OS and every
        attached data disk. Provision at least one data disk to exercise
        both storage paths. Skip missing or unresolved expected values.
        """,
        priority=1,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
            min_data_disk_count=1,
        ),
    )
    def verify_vm_disk_controller_type(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        disk = node.capability.disk
        if disk is None or not isinstance(
            disk.disk_controller_type, schema.DiskControllerType
        ):
            raise SkippedException("Disk controller type is missing or unresolved.")
        expected = disk.disk_controller_type
        caps = _get_azure_raw_caps(environment, node, log)
        supported = [
            value.strip().lower()
            for value in caps.get("DiskControllerTypes", "").split(",")
            if value.strip()
        ]
        if not supported:
            raise SkippedException(
                "Container policy does not publish DiskControllerTypes."
            )
        vm_size = _vm_size(node)
        assert_that(expected.value.lower()).described_as(
            f"VM size {vm_size}: selected controller {expected} must be supported"
        ).is_in(*supported)
        disk_feature = node.features[Disk]
        actual = disk_feature.get_os_disk_controller_type()
        log.info(
            f"VM size: {vm_size} - selected disk controller: {expected}, "
            f"OS disk controller: {actual}"
        )
        assert_that(actual).described_as(
            f"VM size {vm_size}: OS disk controller"
        ).is_equal_to(expected)
        data_disks = disk_feature.get_raw_data_disks()
        assert_that(data_disks).described_as(
            f"VM size {vm_size}: provisioned data disks must be visible"
        ).is_not_empty()
        for device in data_disks:
            actual = schema.DiskControllerType(disk_feature.get_disk_type(device))
            log.info(f"VM size: {vm_size} - data disk {device} controller: {actual}")
            assert_that(actual).described_as(
                f"VM size {vm_size}: data disk {device} controller"
            ).is_equal_to(expected)

    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify every attached data disk has the resolved provisioned
        data_disk_size. Compare raw block-device bytes against GiB
        converted to bytes, not filesystem capacity or rounded sizes.
        Verify all provisioned data disks are visible. Skip missing,
        unresolved, or non-positive expected sizes and counts.
        """,
        priority=1,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
            min_data_disk_count=1,
        ),
    )
    def verify_vm_data_disk_size(self, node: Node, log: Logger) -> None:
        disk = node.capability.disk
        if disk is None:
            raise SkippedException("Disk capability is unavailable.")
        size_gib = _resolved_int(disk.data_disk_size, "disk.data_disk_size")
        count = _resolved_int(disk.data_disk_count, "disk.data_disk_count")
        if size_gib <= 0 or count <= 0:
            raise SkippedException(
                f"Expected positive data disk size and count, got {size_gib} GiB "
                f"and {count} disks."
            )
        expected_bytes = size_gib * 1024**3
        vm_size = _vm_size(node)
        data_disks = node.features[Disk].get_raw_data_disks()
        assert_that(data_disks).described_as(
            f"VM size {vm_size}: expected {count} provisioned data disks"
        ).is_length(count)
        for device in data_disks:
            actual_bytes = _disk_size_in_bytes(node, device)
            log.info(
                f"VM size: {vm_size} - data disk {device}: "
                f"expected {expected_bytes} bytes, actual {actual_bytes} bytes"
            )
            assert_that(actual_bytes).described_as(
                f"VM size {vm_size}: raw capacity of data disk {device}"
            ).is_equal_to(expected_bytes)

    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify local NVMe capacity against NvmeSizePerDiskInMiB for
        each device and NvmeDiskSizeInMiB for the aggregate. Request
        the maximum local NVMe disk count and exclude remote disks
        using the Nvme feature. Compare raw bytes without rounding.
        Skip unavailable or invalid SKU capacity values.
        """,
        priority=1,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
            supported_features=[
                NvmeSettings(
                    disk_count=search_space.IntRange(min=1, choose_max_value=True)
                )
            ],
        ),
    )
    def verify_vm_nvme_disk_capacity(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        caps = _get_azure_raw_caps(environment, node, log)
        expected_per_disk = _required_int_cap(caps, "NvmeSizePerDiskInMiB") * 1024**2
        expected_total = _required_int_cap(caps, "NvmeDiskSizeInMiB") * 1024**2
        vm_size = _vm_size(node)
        devices = node.features[Nvme].get_raw_nvme_disks()
        assert_that(devices).described_as(
            f"VM size {vm_size}: advertised local NVMe disks must be visible"
        ).is_not_empty()
        actual_total = 0
        for device in devices:
            actual_bytes = _disk_size_in_bytes(node, device)
            actual_total += actual_bytes
            log.info(
                f"VM size: {vm_size} - local NVMe {device}: "
                f"expected {expected_per_disk} bytes, actual {actual_bytes} bytes"
            )
            assert_that(actual_bytes).described_as(
                f"VM size {vm_size}: raw capacity of local NVMe {device}"
            ).is_equal_to(expected_per_disk)
        log.info(
            f"VM size: {vm_size} - total local NVMe capacity: "
            f"expected {expected_total} bytes, actual {actual_total} bytes"
        )
        assert_that(actual_total).described_as(
            f"VM size {vm_size}: total local NVMe capacity"
        ).is_equal_to(expected_total)

    # ------------------------------------------------------------------
    # NVMe local disk count validation
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify that the VM exposes the expected number of local NVMe
        disks by provisioning a VM size that supports NVMe and
        requesting the maximum local NVMe disk count.

        Steps:
        1. Provision the VM with max local NVMe disks.
        2. Read expected NVMe disk count from the resolved
           ``NvmeSettings`` feature on ``node.capability``.
        3. Discover local NVMe namespaces inside the guest.
        4. Assert the NVMe disk count matches.
        """,
        priority=1,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            supported_features=[
                NvmeSettings(
                    disk_count=search_space.IntRange(min=1, choose_max_value=True)
                )
            ],
        ),
    )
    def verify_vm_nvme_disk_count(self, node: Node, log: Logger) -> None:
        expected_nvme_disks = _expected_nvme_disk_count(node)
        vm_size = _vm_size(node)

        nvme_disks = node.features[Nvme].get_raw_nvme_disks()
        actual_disk_count = len(nvme_disks)
        log.info(
            f"VM size: {vm_size} - expected NVMe disks: {expected_nvme_disks}, "
            f"actual NVMe disks: {actual_disk_count} {nvme_disks}"
        )
        assert_that(actual_disk_count).described_as(
            f"VM size {vm_size}: expected {expected_nvme_disks} local NVMe "
            f"disks but found {actual_disk_count}"
        ).is_equal_to(expected_nvme_disks)

    # ------------------------------------------------------------------
    # Disk IOPS validation — provision max disks, fio all of them
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify that the VM can achieve at least the expected disk IOPS
        published by the container policy by provisioning with the
        maximum number of data disks and running a ``fio`` random-read
        benchmark across all of them.

        Expected IOPS is read from the container policy's
        ``UncachedDiskIOPS`` capability.

        Steps:
        1. Provision the VM with max data disks (choose_max_value).
        2. Read ``UncachedDiskIOPS`` from the container policy.
        3. Discover all attached raw data disks.
        4. Run fio random-read 4K across all disks simultaneously.
        5. Assert the aggregate IOPS >= expected (with tolerance).
        """,
        priority=1,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.PremiumSSDLRS,
                data_disk_iops=search_space.IntRange(min=10000),
                data_disk_count=search_space.IntRange(min=1, choose_max_value=True),
            ),
        ),
    )
    def verify_vm_premium_ssd_iops(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        self._verify_data_disk_iops(environment, node, log)

    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify aggregate Standard SSD IOPS with host caching disabled.
        The target is the resolved per-disk IOPS multiplied by the VM's
        maximum data disk count, not the VM's uncached IOPS limit.
        Provision the maximum data disk count and run fio random-read
        with 4K blocks across them. Apply the suite's performance
        tolerance to the measured aggregate IOPS. VM-side throttling
        can prevent reaching this disk-derived target.
        """,
        priority=1,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.StandardSSDLRS,
                data_disk_caching_type=constants.DATADISK_CACHING_TYPE_NONE,
                data_disk_iops=search_space.IntRange(min=6000),
                data_disk_count=search_space.IntRange(min=1, choose_max_value=True),
            ),
        ),
    )
    def verify_vm_standard_ssd_iops(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        disk = node.capability.disk
        if disk is None:
            raise SkippedException(
                "Disk capability is unavailable - cannot determine Standard SSD IOPS."
            )
        disk_iops = _resolved_int(disk.data_disk_iops, "disk.data_disk_iops")
        max_disk_count = _expected_max_data_disk_count(node)
        if disk_iops <= 0 or max_disk_count <= 0:
            raise SkippedException(
                f"Standard SSD IOPS requires positive per-disk IOPS and max disk "
                f"count, got {disk_iops} IOPS and {max_disk_count} disks."
            )
        expected_iops = disk_iops * max_disk_count
        caps = _get_azure_raw_caps(environment, node, log)
        vm_iops_limit = _required_int_cap(caps, "UncachedDiskIOPS")
        if expected_iops > vm_iops_limit:
            raise SkippedException(
                f"Standard SSD target {expected_iops} IOPS exceeds the VM's "
                f"uncached limit of {vm_iops_limit} IOPS. Select a VM size "
                "whose uncached limit supports the aggregate disk target."
            )
        log.info(
            f"Standard SSD target: {disk_iops} IOPS per disk x "
            f"{max_disk_count} max data disks = {expected_iops} IOPS"
        )
        self._verify_data_disk_iops(environment, node, log, expected_iops=expected_iops)

    def _verify_data_disk_iops(
        self,
        environment: Environment,
        node: Node,
        log: Logger,
        expected_iops: Optional[int] = None,
    ) -> None:
        if expected_iops is None:
            caps = _get_azure_raw_caps(environment, node, log)
            expected_iops = _required_int_cap(caps, "UncachedDiskIOPS")
        vm_size = _vm_size(node)

        # Discover all raw data disks attached by the platform
        data_disks = node.features[Disk].get_raw_data_disks()
        assert_that(data_disks).described_as(
            f"VM size {vm_size}: provisioned data disks must be visible "
            "for IOPS validation; inspect Azure disk attachments and guest discovery"
        ).is_not_empty()

        log.info(
            f"VM size: {vm_size} - discovered {len(data_disks)} data disk(s): "
            f"{data_disks}"
        )

        thread_count = node.tools[Lscpu].get_thread_count()
        measured_iops = _run_fio_iops(
            node, log, vm_size, data_disks, label="disk", numjob=thread_count
        )
        # Allow tolerance below the declared max
        iops_floor = int(expected_iops * (100 - _PERF_TOLERANCE_PERCENT) / 100)
        iops_ceiling = int(expected_iops * (100 + _PERF_TOLERANCE_PERCENT) / 100)
        log.info(
            f"VM size: {vm_size} - fio across {len(data_disks)} disk(s): "
            f"measured {measured_iops} IOPS, "
            f"expected >= {iops_floor} (declared max: {expected_iops})"
        )
        if measured_iops > iops_ceiling:
            log.info(
                f"VM size {vm_size}: measured aggregate disk IOPS "
                f"{measured_iops} exceeds declared max {expected_iops} "
                f"(ceiling {iops_ceiling} with "
                f"{_PERF_TOLERANCE_PERCENT}% tolerance) across "
                f"{len(data_disks)} disk(s) - check for burst limits."
            )
        assert_that(measured_iops).described_as(
            f"VM size {vm_size}: expected aggregate disk IOPS >= {iops_floor} "
            f"(declared max {expected_iops} with "
            f"{_PERF_TOLERANCE_PERCENT}% tolerance) across "
            f"{len(data_disks)} disk(s) but measured only {measured_iops}"
        ).is_greater_than_or_equal_to(iops_floor)

    # ------------------------------------------------------------------
    # Storage throughput validation — fio random read, 1024K blocks
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify that the VM can achieve at least the expected storage
        throughput published by the container policy by provisioning
        with the maximum number of data disks and running a ``fio``
        random-read benchmark with 1024K block size across all
        of them.

        Expected throughput is read from the container policy's
        ``UncachedDiskBytesPerSecond`` capability (bytes/s) and
        converted to MBps for comparison.

        Steps:
        1. Provision the VM with max data disks (choose_max_value).
        2. Read ``UncachedDiskBytesPerSecond`` from the container policy.
        3. Discover all attached raw data disks.
        4. Run fio random-read 1024K across all disks.
        5. Convert measured throughput from MiB/s to MBps.
        6. Assert throughput is within tolerance of expected.
        """,
        priority=1,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.PremiumSSDLRS,
                data_disk_iops=search_space.IntRange(min=5000),
                data_disk_count=search_space.IntRange(min=1, choose_max_value=True),
            ),
        ),
    )
    def verify_vm_premium_ssd_throughput(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        self._verify_data_disk_throughput(environment, node, log)

    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify the VM's UncachedDiskBytesPerSecond limit using Standard
        SSD data disks with host caching disabled. Provision the maximum
        data disk count and run fio random-read with 1024K blocks.
        Skip when the provisioned disks' aggregate baseline throughput
        or IOPS cannot reach the VM limit. Compare aggregate throughput
        in MBps using the suite's performance tolerance.
        """,
        priority=1,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
            disk=schema.DiskOptionSettings(
                data_disk_type=schema.DiskType.StandardSSDLRS,
                data_disk_caching_type=constants.DATADISK_CACHING_TYPE_NONE,
                data_disk_iops=search_space.IntRange(min=6000),
                data_disk_count=search_space.IntRange(min=1, choose_max_value=True),
            ),
        ),
    )
    def verify_vm_standard_ssd_throughput(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        caps = _get_azure_raw_caps(environment, node, log)
        expected_bytes_per_second = _required_int_cap(
            caps, "UncachedDiskBytesPerSecond"
        )
        block_size = 1024 * 1024
        required_iops = (expected_bytes_per_second + block_size - 1) // block_size
        _require_disk_performance(node, required_iops, expected_bytes_per_second)
        self._verify_data_disk_throughput(environment, node, log)

    def _verify_data_disk_throughput(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        caps = _get_azure_raw_caps(environment, node, log)
        expected_bytes_per_second = _required_int_cap(
            caps, "UncachedDiskBytesPerSecond"
        )
        # Convert bytes/s -> MBps (1,000,000 bytes/s).
        expected_bw = expected_bytes_per_second // 1_000_000
        vm_size = _vm_size(node)

        # Discover all raw data disks attached by the platform
        data_disks = node.features[Disk].get_raw_data_disks()
        if not data_disks:
            raise SkippedException(
                "No data disks found after provisioning "
                "- skipping storage throughput check."
            )

        log.info(
            f"VM size: {vm_size} - discovered {len(data_disks)} data disk(s): "
            f"{data_disks}"
        )

        thread_count = node.tools[Lscpu].get_thread_count()
        measured_bw = _run_fio_throughput_mbps(
            node, log, vm_size, data_disks, label="disk", numjob=thread_count
        )

        bw_floor = int(expected_bw * (100 - _PERF_TOLERANCE_PERCENT) / 100)
        bw_ceiling = int(expected_bw * (100 + _PERF_TOLERANCE_PERCENT) / 100)
        log.info(
            f"VM size: {vm_size} - fio random read across "
            f"{len(data_disks)} disk(s): "
            f"measured {measured_bw} MBps, "
            f"expected >= {bw_floor} MBps "
            f"(declared: {expected_bw} MBps)"
        )
        if measured_bw > bw_ceiling:
            log.info(
                f"VM size {vm_size}: measured throughput {measured_bw} MBps "
                f"exceeds declared max {expected_bw} MBps "
                f"(ceiling {bw_ceiling} MBps with "
                f"{_PERF_TOLERANCE_PERCENT}% tolerance) across "
                f"{len(data_disks)} disk(s) - check for burst limits."
            )
        assert_that(measured_bw).described_as(
            f"VM size {vm_size}: expected storage throughput "
            f">= {bw_floor} MBps "
            f"(declared {expected_bw} MBps with "
            f"{_PERF_TOLERANCE_PERCENT}% tolerance) across "
            f"{len(data_disks)} disk(s) but measured "
            f"{measured_bw} MBps"
        ).is_greater_than_or_equal_to(bw_floor)

    # ------------------------------------------------------------------
    # Resource (temp) disk size validation
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify that the size of the local resource (temp) disk attached
        to the VM matches the value published by the container policy
        (``MaxResourceVolumeMB``).

        Skipped when the VM size has no resource disk or when the
        capability is not published.

        Steps:
        1. Provision the VM and require a resource disk.
        2. Read ``MaxResourceVolumeMB`` from the container policy.
        3. Locate the resource disk in the guest via
           ``Disk.get_resource_disk_mount_point()`` + ``lsblk``.
        4. Assert the actual size is within 2% of expected.
        """,
        priority=1,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
            disk=AzureDiskOptionSettings(has_resource_disk=True),
        ),
    )
    def verify_vm_resource_disk_size(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        caps = _get_azure_raw_caps(environment, node, log)
        expected_mb = _required_int_cap(caps, "MaxResourceVolumeMB")
        vm_size = _vm_size(node)

        actual_mb = _get_resource_disk_size_mb(node)
        log.info(
            f"VM size: {vm_size} - expected resource disk size: "
            f"{expected_mb} MB, actual: {actual_mb} MB"
        )

        # Filesystem and partition overhead make the visible disk size
        # slightly smaller than the raw capacity advertised by Azure;
        # cap the actual at the expected value and allow a 2% tolerance
        # below.
        lower_bound = int(
            expected_mb * (100 - _RESOURCE_DISK_SIZE_TOLERANCE_PERCENT) / 100
        )
        upper_bound = expected_mb
        assert_that(actual_mb).described_as(
            f"VM size {vm_size}: expected ~{expected_mb} MB resource disk "
            f"but found {actual_mb} MB "
            f"(tolerance {_RESOURCE_DISK_SIZE_TOLERANCE_PERCENT}%)"
        ).is_between(lower_bound, upper_bound)

    # ------------------------------------------------------------------
    # Resource (temp) disk IOPS validation
    # ------------------------------------------------------------------
    @TestCaseMetadata(
        maturity="preview",
        description="""
        Verify that the local resource (temp) disk can deliver the IOPS
        published by the container policy via
        ``CombinedTempDiskAndCachedIOPS``.

        Note: this Azure capability is the *combined* limit across the
        temp disk and the cached data-disk path. The measured
        resource-disk IOPS is therefore checked against this value as
        an upper bound (with tolerance), not as a guaranteed floor.

        Skipped when the VM size has no SCSI resource disk or when the
        capability is not published.

        Steps:
        1. Provision the VM and require a resource disk.
        2. Read ``CombinedTempDiskAndCachedIOPS`` from the container
           policy.
        3. Locate the resource disk's mount point.
        4. Run ``fio`` random-read 4K for 120 seconds per iteration
           against a temporary file using at most 80% of free space,
           capped at 8 GiB. Remove the file after benchmarking.
        5. Assert the measured IOPS does not exceed the combined limit
           by more than the tolerance.
        """,
        priority=1,
        use_new_environment=True,
        requirement=simple_requirement(
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
            disk=AzureDiskOptionSettings(has_resource_disk=True),
        ),
    )
    def verify_vm_resource_disk_iops(
        self, environment: Environment, node: Node, log: Logger
    ) -> None:
        caps = _get_azure_raw_caps(environment, node, log)
        expected_iops = _required_int_cap(caps, "CombinedTempDiskAndCachedIOPS")
        vm_size = _vm_size(node)

        disk_feature = node.features[Disk]
        if disk_feature.get_resource_disk_type() != schema.ResourceDiskType.SCSI:
            raise SkippedException(
                "Resource disk IOPS test only supports SCSI resource disks."
            )
        if not disk_feature.get_resource_disks():
            raise SkippedException(
                "No resource disks visible on this VM - skipping resource "
                "disk IOPS check."
            )
        mount_point = disk_feature.get_resource_disk_mount_point()
        size_mib = _resource_disk_workload_size_mib(node, mount_point)
        fio_filename = f"{mount_point}/lisa-fio-{uuid4().hex}"

        thread_count = node.tools[Lscpu].get_thread_count()
        try:
            # Materialize all extents so random reads exercise the resource disk.
            node.tools[Fio].launch(
                name="resource_disk_prepare",
                filename=fio_filename,
                mode="write",
                iodepth=64,
                numjob=1,
                block_size="1024K",
                size_gb=size_mib,
                time=0,
                overwrite=True,
            )
            measured_iops = _run_fio_iops(
                node,
                log,
                vm_size,
                [fio_filename],
                label="resource-disk",
                numjob=thread_count,
                size_mib=size_mib,
            )
        finally:
            node.execute(
                f"rm -f -- {quote(fio_filename)}",
                sudo=True,
                expected_exit_code=0,
                expected_exit_code_failure_message="Cannot remove fio test file",
            )

        iops_ceiling = int(expected_iops * (100 + _PERF_TOLERANCE_PERCENT) / 100)
        log.info(
            f"VM size: {vm_size} - resource disk fio at {fio_filename}: "
            f"measured {measured_iops} IOPS, "
            f"combined limit (temp+cached): {expected_iops} "
            f"(ceiling with tolerance: {iops_ceiling})"
        )
        assert_that(measured_iops).described_as(
            f"VM size {vm_size}: measured resource-disk IOPS "
            f"({measured_iops}) exceeds combined temp+cached limit "
            f"{expected_iops} (with {_PERF_TOLERANCE_PERCENT}% tolerance "
            f"= {iops_ceiling}); the temp disk should not exceed the "
            f"combined SKU limit."
        ).is_less_than_or_equal_to(iops_ceiling)


# Match e.g. "Memory: 8102528K/8383228K available (...)" - case-insensitive K
# to also match older kernels that emit lowercase "k".
_DMESG_MEMORY_PATTERN = re.compile(r"Memory:\s+\d+[Kk]/(?P<total>\d+)[Kk]\s+available")


def _read_total_memory_mb_from_dmesg(node: Node) -> int:
    """
    Return the total kernel-visible memory (MiB) parsed from the dmesg
    boot line ``Memory: <available>K/<total>K available``.
    """
    dmesg_output = node.tools[Dmesg].get_output(force_run=True)
    match = _DMESG_MEMORY_PATTERN.search(dmesg_output)
    if match is None:
        raise SkippedException(
            "Could not find 'Memory: <avail>K/<total>K available' line in dmesg "
            "- cannot determine total memory."
        )
    total_kib = int(match.group("total"))
    # Kernel reports kibibytes; convert to mebibytes (the same unit as
    # node.capability.memory_mb, which is also in MiB despite the name).
    return total_kib // 1024


def _get_resource_disk_size_mb(node: Node) -> int:
    """
    Return the size (MiB) of the local resource disk attached to the VM.

    Uses ``Disk.get_resource_disk_mount_point()`` to locate the mount
    point and ``lsblk`` to read its total size. Skips when no resource
    disk is present.
    """
    disk_feature = node.features[Disk]
    resource_disks = disk_feature.get_resource_disks()
    if not resource_disks:
        raise SkippedException(
            "No resource disks visible on this VM - cannot determine "
            "resource disk size."
        )
    mount_point = disk_feature.get_resource_disk_mount_point()
    lsblk = node.tools[Lsblk]
    try:
        disk_info = lsblk.find_disk_by_mountpoint(mount_point, force_run=True)
    except LisaException as exc:
        raise SkippedException(
            f"Could not locate resource disk by mountpoint {mount_point}: {exc}"
        ) from exc
    return disk_info.size_in_gb * 1024


def _expected_nvme_disk_count(node: Node) -> int:
    """Return NVMe disk count from the resolved NvmeSettings on the node."""
    features = getattr(node.capability, "features", None)
    if features:
        for setting in features:
            if isinstance(setting, NvmeSettings):
                return _resolved_int(setting.disk_count, "NvmeSettings.disk_count")
    raise SkippedException(
        "NvmeSettings is not present on node.capability - cannot determine "
        "expected local NVMe disk count from container policy."
    )


def _resource_disk_workload_size_mib(node: Node, mount_point: str) -> int:
    partition = node.tools[Df].get_partition_by_mountpoint(mount_point, force_run=True)
    if partition is None:
        raise LisaException(f"Resource disk is not mounted at {mount_point}")
    size_mib = min(8192, partition.available_blocks * 80 // (100 * 1024))
    if size_mib < 1:
        raise SkippedException(
            f"Insufficient free space on resource disk {mount_point}: "
            f"{partition.available_blocks} KiB available."
        )
    return size_mib


def _run_fio_iops(
    node: Node,
    log: Logger,
    vm_size: str,
    disks: List[str],
    label: str,
    numjob: int,
    size_mib: int = 8192,
) -> int:
    """Run ``fio`` random-read 4K across ``disks`` and return the best IOPS."""
    filename = ":".join(disks)
    fio = node.tools[Fio]
    best_iops = 0
    for i in range(_PERF_ITERATIONS):
        result = fio.launch(
            name=f"{label.lower()}_iops_all_disks_{i}",
            filename=filename,
            mode="randread",
            iodepth=64,
            numjob=numjob,
            block_size="4K",
            # Fio's size_gb parameter is emitted as --size=<value>M.
            size_gb=size_mib,
            time=_PERF_RUN_TIME_SECONDS,
            time_based=True,
            overwrite=True,
        )
        iops = int(result.iops)
        log.info(
            f"VM size: {vm_size} - {label} IOPS iteration "
            f"{i + 1}/{_PERF_ITERATIONS}: {iops}"
        )
        best_iops = max(best_iops, iops)
    return best_iops


def _run_fio_throughput_mbps(
    node: Node,
    log: Logger,
    vm_size: str,
    disks: List[str],
    label: str,
    numjob: int,
) -> int:
    """
    Run ``fio`` random-read 1024K across ``disks`` and return the
    best throughput, converted from MiB/s to MBps.
    """
    filename = ":".join(disks)
    fio = node.tools[Fio]
    best_bw_mbps = 0
    for i in range(_PERF_ITERATIONS):
        result = fio.launch(
            name=f"{label.lower()}_throughput_all_disks_{i}",
            filename=filename,
            mode="randread",
            iodepth=64,
            numjob=numjob,
            block_size="1024K",
            size_gb=8192,
            time=_PERF_RUN_TIME_SECONDS,
            time_based=True,
            overwrite=True,
        )
        # fio IOPS with 1024K blocks = MiB/s; convert MiB/s -> MBps
        # (1 MiB = 1,048,576 bytes; 1 MB = 1,000,000 bytes).
        bw_mbps = int(int(result.iops) * 1048576 / 1000000)
        log.info(
            f"VM size: {vm_size} - {label} throughput iteration "
            f"{i + 1}/{_PERF_ITERATIONS}: {bw_mbps} MBps"
        )
        best_bw_mbps = max(best_bw_mbps, bw_mbps)
    return best_bw_mbps
