# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
from __future__ import annotations

import random
import re
from typing import Dict, List, Optional, Tuple

from lisa import BadEnvironmentStateException, Logger, Node
from lisa.features import Disk
from lisa.tools import (
    Cat,
    Df,
    Dmesg,
    Echo,
    Ethtool,
    KernelConfig,
    Lsblk,
    Lscpu,
    Lsvmbus,
    Modprobe,
    Mount,
    Pgrep,
    Pidof,
    Reboot,
    Uname,
)
from lisa.tools.lsblk import DiskInfo
from lisa.util import (
    LisaException,
    SkippedException,
    create_timer,
    retry_without_exceptions,
)
from lisa.util.process import Process

# /proc/irq/274/smp_affinity_list:0-1
IRQ_AFFINITY_PATTERN = re.compile(
    r"^/proc/irq/(?P<irq>\d+)/smp_affinity_list:(?P<affinity>[\d,-]+)", re.M
)
# tee: /proc/irq/25/smp_affinity_list: Input/output error
IRQ_AFFINITY_WRITE_ERROR_PATTERN = re.compile(
    r"/proc/irq/(?P<irq>\d+)/smp_affinity_list: (?P<error>.+?)\s*$", re.M
)
# The kernel refuses a user space affinity with EIO when it manages the
# affinity of the irq itself, e.g. a managed nvme queue interrupt, and
# restores it when its cpus come back online. ENOENT is an irq freed since it
# was read, e.g. a driver re-created its queues. glibc and musl name EIO
# differently.
IRQ_AFFINITY_KERNEL_OWNED_PATTERN = re.compile(
    r"Input/output error|I/O error|No such file or directory"
)
# errno returned when the remaining online cpus can't absorb the irq vectors
# of the cpu being offlined, e.g. "CPU 371 has 192 vectors, 2 available."
CPU_OFFLINE_NO_VECTOR_ERROR = "No space left on device"
# the value of /sys/devices/system/cpu/cpuN/online on a line by itself. With a
# pty, sudo and shell warnings are merged into stdout, so the whole output can't
# be compared with the expected state.
CPU_STATE_PATTERN = re.compile(r"^\s*([01])\s*$", re.M)
# an offline or online request normally completes in well under a second. Keep
# the limit tight, a cpu state change that stalls for minutes is what the test
# has to catch, e.g. interrupts lost during the irq migration of an offline.
CPU_STATE_CHANGE_TIMEOUT = 60
# A cpu whose offline and online requests didn't complete is brought back
# online before the failure is reported, so a vm with an offline cpu isn't
# reused. A request waits for the previous one, so allow a few slow attempts.
CPU_ONLINE_RECOVERY_TRIES = 3
CPU_ONLINE_RECOVERY_DELAY = 10
CHANNEL_CPU_WRITE_BATCH_SIZE = 100
CHANNEL_CPU_WRITE_FAILED = "failed to move vmbus channel: "
# A killed fio exits when its queued io completes, which took up to about a
# minute and a half on a throttled data disk, the disk is busy until then.
UNMOUNT_TRIES = 12
UNMOUNT_DELAY = 10


class CPUState:
    OFFLINE: str = "0"
    ONLINE: str = "1"


def check_runnable(node: Node) -> None:
    if not node.tools[KernelConfig].is_built_in("CONFIG_HOTPLUG_CPU"):
        raise SkippedException(
            f"the distro {node.os.name} doesn't support cpu hotplug."
        )


def set_interrupts_assigned_cpu(
    log: Logger, node: Node, target_cpu: str = "0"
) -> Dict[str, str]:
    uname = node.tools[Uname]
    kernel_version = uname.get_linux_information().kernel_version
    dmesg = node.tools[Dmesg]
    lsvmbus = node.tools[Lsvmbus]
    vmbus_version = dmesg.get_vmbus_version()
    file_path_list: Dict[str, str] = {}
    # the vmbus interrupt channel reassignment feature is available in 5.8+ kernel and
    # vmbus version in 4.1+, the vmbus version is negotiated with the host.
    if kernel_version >= "5.8.0" and vmbus_version >= "4.1.0":
        # save the raw cpu number for each channel for restoring later.
        channels = lsvmbus.get_device_channels(force_run=True)
        for channel in channels:
            for channel_vp_map in channel.channel_vp_map:
                current_target_cpu = channel_vp_map.target_cpu
                if current_target_cpu == target_cpu:
                    continue
                file_path_list[
                    get_interrupts_assigned_cpu(
                        channel.device_id, channel_vp_map.rel_id
                    )
                ] = current_target_cpu
        # set all vmbus channel interrupts go into cpu target_cpu.
        assign_interrupts(file_path_list, node, target_cpu)
    else:
        # if current distro doesn't support this feature, the backup dict will be empty,
        # there is nothing we can restore later, the case will rely on actual cpu usage
        # on vm, if no idle cpu, then case will be skipped.
        log.debug(
            f"current distro {node.os.name}, os version {kernel_version}, "
            f"vmbus version {vmbus_version} doesn't support "
            "change channels target cpu featue."
        )
    return file_path_list


def get_idle_cpus(node: Node) -> List[str]:
    lsvmbus = node.tools[Lsvmbus]
    channels = lsvmbus.get_device_channels(force_run=True)
    # get all cpu in used from vmbus channels assignment
    cpu_in_used = set()
    for channel in channels:
        for channel_vp_map in channel.channel_vp_map:
            target_cpu = channel_vp_map.target_cpu
            if target_cpu == "0":
                continue
            cpu_in_used.add(target_cpu)

    # get all cpu exclude cpu 0, usually cpu 0 is not allowed to do hotplug
    thread_count = node.tools[Lscpu].get_thread_count()
    all_cpu = list(range(1, thread_count))

    # get the idle cpu by excluding in used cpu from all cpu
    idle_cpu = [str(x) for x in all_cpu if str(x) not in cpu_in_used]
    return idle_cpu


def set_cpu_state_serial(
    log: Logger, node: Node, idle_cpu: List[str], state: str
) -> None:
    for target_cpu in idle_cpu:
        log.debug(f"setting cpu{target_cpu} to {state}.")
        try:
            actual_state = set_cpu_state(node, target_cpu, state)
        except (AssertionError, LisaException) as identifier:
            # e.g. the request timed out, the cpu state is unknown.
            actual_state = f"unknown, {identifier}"
        if actual_state != state:
            raise BadEnvironmentStateException(
                f"expected cpu{target_cpu} state: {state}, "
                f"actual state: {actual_state}.",
                f"the test failed leaving cpu{target_cpu} in a bad state.",
            )


def set_cpus_offline_best_effort(log: Logger, node: Node, cpus: List[str]) -> List[str]:
    # stop at the first ENOSPC, every later cpu would be refused the same way.
    offline_cpus: List[str] = []
    for cpu in cpus:
        log.debug(f"setting cpu{cpu} to {CPUState.OFFLINE}.")
        # tee reports errno on every distro, the echo builtin of dash doesn't.
        result = node.execute(
            f"echo {CPUState.OFFLINE} | tee {get_cpu_state_file(cpu)}",
            shell=True,
            sudo=True,
            timeout=CPU_STATE_CHANGE_TIMEOUT,
        )
        actual_state = get_cpu_state(node, cpu)
        if actual_state == CPUState.OFFLINE:
            offline_cpus.append(cpu)
            continue

        output = f"{result.stdout}{result.stderr}".strip()
        if CPU_OFFLINE_NO_VECTOR_ERROR not in output:
            raise LisaException(
                f"failed to take cpu{cpu} offline, expected state: "
                f"{CPUState.OFFLINE}, actual state: {actual_state}. Output: {output}"
            )

        kernel_messages = [
            line
            for line in node.tools[Dmesg].get_output(force_run=True).splitlines()
            if "Cannot disable CPU" in line
        ]
        log.info(
            f"cpu{cpu} can't be taken offline, the remaining online cpus don't "
            f"have enough free interrupt vectors: {kernel_messages[-1:]}. "
            f"Stop offlining with {len(offline_cpus)} of {len(cpus)} cpus offline."
        )
        break
    return offline_cpus


def get_irq_affinity(node: Node) -> Dict[str, str]:
    result = node.execute(
        "grep -H . /proc/irq/*/smp_affinity_list", shell=True, sudo=True
    )
    return {
        match.group("irq"): match.group("affinity")
        for match in IRQ_AFFINITY_PATTERN.finditer(result.stdout)
    }


def restore_irq_affinity(log: Logger, node: Node, irq_affinity: Dict[str, str]) -> None:
    # the kernel rewrites the affinity of an unmanaged irq to the online cpus
    # when all cpus in its mask go offline, and doesn't revert it on online.
    if not irq_affinity:
        return
    current_affinity = get_irq_affinity(node)
    changed = [
        (irq, affinity)
        for irq, affinity in irq_affinity.items()
        if current_affinity.get(irq, affinity) != affinity
    ]
    if not changed:
        return

    log.debug(f"restoring smp_affinity_list of {len(changed)} irqs.")
    batch_size = 100
    kernel_owned: List[str] = []
    failures: List[str] = []
    for index in range(0, len(changed), batch_size):
        # tee reports errno on every distro, the echo builtin of dash doesn't.
        command = "; ".join(
            f"echo {affinity} | tee /proc/irq/{irq}/smp_affinity_list 2>&1 >/dev/null"
            for irq, affinity in changed[index : index + batch_size]
        )
        output = node.execute(command, shell=True, sudo=True).stdout
        for match in IRQ_AFFINITY_WRITE_ERROR_PATTERN.finditer(output):
            if IRQ_AFFINITY_KERNEL_OWNED_PATTERN.search(match.group("error")):
                kernel_owned.append(match.group("irq"))
            else:
                failures.append(f"{match.group('irq')}: {match.group('error')}")
    if kernel_owned:
        log.debug(f"the kernel owns the affinity of irqs: {kernel_owned}")
    if failures:
        raise LisaException(f"failed to restore smp_affinity_list of irqs: {failures}")


def restore_interrupts(
    log: Logger,
    node: Node,
    vmbus_channel_cpus: Dict[str, str],
    irq_affinity: Dict[str, str],
) -> None:
    # Called from finally, where an exception replaces the failure of the case,
    # e.g. a bad environment for a cpu left offline. A failed restore leaves the
    # interrupt placement unknown as well, so raise a bad environment, and the
    # vm isn't reused either way.
    try:
        restore_interrupts_assignment(vmbus_channel_cpus, node)
        restore_irq_affinity(log, node, irq_affinity)
    except (AssertionError, LisaException) as identifier:
        raise BadEnvironmentStateException(
            f"failed to restore the vmbus channel cpus and irq affinity: {identifier}",
            "the test failed leaving the interrupt placement in a bad state.",
        ) from identifier


def restore_device_channels(node: Node, nic_name: str, channel_count: int) -> None:
    # Called from finally, see restore_interrupts.
    ethtool = node.tools[Ethtool]
    try:
        current = ethtool.get_device_channels_info(nic_name, True).current_channels
        if current != channel_count:
            ethtool.change_device_channels_info(nic_name, channel_count)
    except (AssertionError, LisaException) as identifier:
        raise BadEnvironmentStateException(
            f"failed to restore the channel count of {nic_name} to "
            f"{channel_count}: {identifier}",
            f"the test failed leaving the channels of {nic_name} in a bad state.",
        ) from identifier


def add_channels_with_offline_cpus(
    log: Logger, node: Node, nic_name: str, channel_limit: int
) -> int:
    # The channels added while cpus are offline are the ones the kernel has to
    # place on online cpus. When the adapter already uses as many channels as
    # the online cpus allow, drop to one channel first. With a limit of one,
    # e.g. only cpu 0 online, no channel can be added.
    ethtool = node.tools[Ethtool]
    current = ethtool.get_device_channels_info(nic_name, True).current_channels
    if current >= channel_limit > 1:
        current = ethtool.change_device_channels_info(nic_name, 1).current_channels
    if current >= channel_limit:
        log.info(
            f"{nic_name} can't get more than {channel_limit} channel(s), "
            "no channel is added while cpus are offline."
        )
        return current
    channel_count = random.randint(current + 1, channel_limit)
    current = ethtool.change_device_channels_info(
        nic_name, channel_count
    ).current_channels
    log.debug(
        f"current channels count: {current} after changing channel "
        f"into {channel_count}"
    )
    return current


def reload_netvsc_or_reboot(log: Logger, node: Node, nic_name: str) -> bool:
    # Resets the channel count of the adapter, returns True when it rebooted.
    # Modprobe.reload recovers DHCP on each distro, and skips before the reload
    # when it can't, e.g. on a CoreOS image without a DHCP client.
    if node.tools[KernelConfig].is_built_as_module("CONFIG_HYPERV_NET"):
        try:
            node.tools[Modprobe].reload("hv_netvsc", interface=nic_name)
            return False
        except SkippedException as identifier:
            log.info(f"rebooting, hv_netvsc can't be reloaded: {identifier}")
    node.tools[Reboot].reboot()
    return True


def set_idle_cpu_offline_online(log: Logger, node: Node, idle_cpu: List[str]) -> None:
    for target_cpu in idle_cpu:
        offline_state, online_state, output = toggle_cpu_offline_online(
            node, target_cpu
        )
        if online_state != CPUState.ONLINE:
            raise BadEnvironmentStateException(
                f"expected cpu{target_cpu} state: {CPUState.ONLINE}(online), "
                f"actual state: {online_state}. Output: {output}",
                f"the test failed leaving cpu{target_cpu} in a bad state.",
            )
        if offline_state != CPUState.OFFLINE:
            raise LisaException(
                f"failed to take cpu{target_cpu} offline, expected state: "
                f"{CPUState.OFFLINE}(offline), actual state: {offline_state}. "
                f"Output: {output}"
            )
        log.debug(f"set cpu{target_cpu} offline and back online.")


def toggle_cpu_offline_online(node: Node, cpu: str) -> Tuple[str, str, str]:
    # Take the cpu offline and back online in one remote command and read the
    # state after each step. One ssh round trip per cpu instead of four keeps
    # high vcpu count vms within the case timeout and opens fewer channels while
    # a workload is running. It always tries to online the cpu, so a failed
    # offline doesn't leave it offline. tee reports errno on every distro, the
    # echo builtin of dash doesn't.
    state_file = get_cpu_state_file(cpu)
    # Don't raise on timeout, a timed out command may leave the cpu offline.
    result = node.execute_async(
        f"echo {CPUState.OFFLINE} | tee {state_file} > /dev/null; cat {state_file}; "
        f"echo {CPUState.ONLINE} | tee {state_file} > /dev/null; cat {state_file}",
        shell=True,
        sudo=True,
    ).wait_result(timeout=CPU_STATE_CHANGE_TIMEOUT * 2, raise_on_timeout=False)
    output = f"{result.stdout}\n{result.stderr}".strip()
    states: List[str] = CPU_STATE_PATTERN.findall(result.stdout)
    if result.is_timeout or len(states) != 2:
        reason = "timed out" if result.is_timeout else "didn't return both states"
        problem = (
            f"the offline and online requests of cpu{cpu} {reason}. "
            f"Output: {output}."
        )
        ensure_cpu_online(node, cpu, problem)
        raise LisaException(f"{problem} cpu{cpu} was brought back online.")
    return states[0], states[1], output


@retry_without_exceptions(
    skipped_exceptions=[],
    tries=CPU_ONLINE_RECOVERY_TRIES,
    delay=CPU_ONLINE_RECOVERY_DELAY,
)
def bring_cpu_online(node: Node, cpu: str) -> None:
    state = set_cpu_state(node, cpu, CPUState.ONLINE)
    if state != CPUState.ONLINE:
        raise LisaException(f"cpu{cpu} state is {state} after the online request.")


def ensure_cpu_online(node: Node, cpu: str, problem: str) -> None:
    # The kernel completes an offline or online request even when the command
    # waiting for it is killed, and a new request waits for it to complete.
    # A cpu that can't be brought back online makes the environment bad, so
    # later cases don't run on a vm with an offline cpu.
    try:
        bring_cpu_online(node, cpu)
    except (AssertionError, LisaException) as identifier:
        raise BadEnvironmentStateException(
            f"{problem} cpu{cpu} can't be brought back online: {identifier}",
            f"the test failed leaving cpu{cpu} in a bad state.",
        ) from identifier


def verify_cpu_hot_plug(log: Logger, node: Node, run_times: int = 1) -> None:
    check_runnable(node)
    irq_affinity = get_irq_affinity(node)
    file_path_list: Dict[str, str] = {}
    restore_state = False
    timer = create_timer()
    try:
        for iteration in range(1, run_times + 1):
            log.debug(f"start the {iteration} time(s) testing.")
            restore_state = False
            # set vmbus channels target cpu into 0 if kernel supports this feature.
            file_path_list = set_interrupts_assigned_cpu(log, node)
            # when kernel doesn't support above feature, we have to rely on current vm's
            # cpu usage. then collect the cpu not in used exclude cpu0.
            idle_cpu = get_idle_cpus(node)
            if 0 == len(idle_cpu):
                raise SkippedException(
                    "all of the cpu are associated vmbus channels,"
                    " no idle cpu can be used to test hotplug."
                )
            # start to take idle cpu from online to offline, then offline to online.
            set_idle_cpu_offline_online(log, node, idle_cpu)
            # when kernel doesn't support set vmbus channels target cpu feature, the
            # dict which stores original status is empty, nothing need to be restored.
            restore_interrupts_assignment(file_path_list, node)
            restore_state = True
            log.info(
                f"completed {iteration} of {run_times} cpu hotplug iteration(s) "
                f"over {len(idle_cpu)} cpus, elapsed: {timer.elapsed_text(False)}"
            )
    finally:
        restore_interrupts(
            log, node, {} if restore_state else file_path_list, irq_affinity
        )


def get_cpu_state_file(cpu_id: str) -> str:
    return f"/sys/devices/system/cpu/cpu{cpu_id}/online"


def get_interrupts_assigned_cpu(device_id: str, channel_id: str) -> str:
    return f"/sys/bus/vmbus/devices/{device_id}/channels/{channel_id}/cpu"


def assign_interrupts(
    path_cpu: Dict[str, str],
    node: Node,
    target_cpu: str = "0",
) -> None:
    write_channel_cpus(node, {path: target_cpu for path in path_cpu})


def restore_interrupts_assignment(
    path_cpu: Dict[str, str],
    node: Node,
) -> None:
    write_channel_cpus(node, path_cpu)


def write_channel_cpus(node: Node, path_cpu: Dict[str, str]) -> None:
    # Large vms have hundreds of vmbus channels. One remote command per batch
    # instead of one per channel avoids opening hundreds of ssh sessions while a
    # workload is running. As before, a channel the kernel refuses to move stays
    # on its cpu, and get_idle_cpus excludes that cpu.
    items = list(path_cpu.items())
    failed_paths: List[str] = []
    for index in range(0, len(items), CHANNEL_CPU_WRITE_BATCH_SIZE):
        command = "; ".join(
            f"echo {cpu} > {path} || echo {CHANNEL_CPU_WRITE_FAILED}{path}"
            for path, cpu in items[index : index + CHANNEL_CPU_WRITE_BATCH_SIZE]
        )
        result = node.execute(
            command, shell=True, sudo=True, timeout=CPU_STATE_CHANGE_TIMEOUT
        )
        failed_paths += [
            line.strip()[len(CHANNEL_CPU_WRITE_FAILED) :]
            for line in result.stdout.splitlines()
            if line.strip().startswith(CHANNEL_CPU_WRITE_FAILED)
        ]
    if failed_paths:
        node.log.debug(f"failed to move vmbus channels: {failed_paths}")


def get_cpu_state(node: Node, cpu: str) -> str:
    output = node.tools[Cat].read(get_cpu_state_file(cpu), force_run=True, sudo=True)
    states: List[str] = CPU_STATE_PATTERN.findall(output)
    return states[-1] if states else output.strip()


def set_cpu_state(node: Node, cpu: str, state: str) -> str:
    node.tools[Echo].write_to_file(
        state,
        node.get_pure_path(get_cpu_state_file(cpu)),
        sudo=True,
        timeout=CPU_STATE_CHANGE_TIMEOUT,
    )
    return get_cpu_state(node, cpu)


def get_synthetic_nic_name(node: Node) -> str:
    # the channels under test belong to a synthetic network adapter (hv_netvsc).
    # The interface name isn't always eth0, and on MANA Direct vms the MANA VF
    # is the only nic, so there are no synthetic channels to test.
    synthetic_nics = node.nics.get_synthetic_devices()
    if not synthetic_nics:
        raise SkippedException(
            "no synthetic network adapter (hv_netvsc) on the node, the vmbus "
            "network channels under test don't exist. "
            f"NICs: {node.nics.get_nic_names()}"
        )
    default_nic = node.nics.default_nic
    return default_nic if default_nic in synthetic_nics else synthetic_nics[0]


def get_mount_points(disk: DiskInfo) -> List[str]:
    # lsblk lists partitions under a disk and logical devices (LVM, dm-crypt)
    # under a partition, each of them can be mounted while the disk isn't.
    mount_points = [disk.mountpoint]
    descendants = list(disk.partitions)
    while descendants:
        descendant = descendants.pop(0)
        mount_points.append(descendant.mountpoint)
        descendants.extend(descendant.logical_devices)
    return list(dict.fromkeys(x for x in mount_points if x))


def get_data_disk_mount_point(node: Node, size_in_gb: int) -> Tuple[str, str]:
    # Run the storage workload on the data disk the case requests. On the OS
    # disk it starves every command LISA runs, and the first non OS disk may be
    # a local temp disk on some sizes, which makes the workload differ by size.
    # Returns the mount point, and the disk formatted for it, or "" when an
    # existing filesystem is reused, so the caller cleans up only what it made.
    disks = node.tools[Lsblk].get_disks(force_run=True)
    data_disks: List[str] = []
    if node.features.is_supported(Disk):
        try:
            data_disks = node.features[Disk].get_raw_data_disks()
        except NotImplementedError:
            node.log.debug("the platform can't list the data disks of the node.")
    if data_disks:
        disks_by_name = {x.device_name: x for x in disks}
        candidates: List[Tuple[str, Optional[DiskInfo]]] = [
            (x, disks_by_name.get(x)) for x in data_disks
        ]
    else:
        # Every disk that isn't the OS disk is selected like a data disk. The
        # platform can't tell which disks it attached for the case, so only a
        # blank disk is formatted, one with partitions or a filesystem may hold
        # data.
        candidates = [(x.device_name, x) for x in disks if not x.is_os_disk]
        if not candidates:
            raise SkippedException(
                "the node has no disk other than the OS disk, the storage "
                "workload needs a data disk."
            )

    df = node.tools[Df]
    checked: List[str] = []
    for name, disk in candidates:
        if disk is None:
            checked.append(f"{name} isn't listed by lsblk")
            continue
        # An earlier case on this environment may have mounted the disk, its
        # partitions or logical devices, use one with enough free space. A disk
        # backing a mounted filesystem is never formatted.
        mount_points = get_mount_points(disk)
        for mount_point in mount_points:
            free_space = df.get_filesystem_available_space(mount_point, force_run=True)
            if free_space >= size_in_gb:
                return mount_point, ""
            checked.append(f"{mount_point} has {free_space:.1f} GB free")
        if mount_points:
            continue
        if disk.size_in_gb < size_in_gb:
            checked.append(f"{name} has {disk.size_in_gb} GB")
            continue
        if not data_disks and (disk.partitions or disk.fstype or disk.uuid):
            checked.append(f"{name} has partitions or a filesystem, not formatted")
            continue
        mount_point = str(node.working_path / disk.name)
        try:
            node.tools[Mount].mount(disk.device_name, mount_point, format_=True)
        except (AssertionError, LisaException):
            # mkfs may have written a filesystem before the mount failed, so the
            # caller can't clean it up. Remove it, so the disk isn't left changed.
            release_data_disk(node.log, node, "", disk.device_name)
            raise
        return mount_point, disk.device_name
    raise LisaException(
        f"no data disk can be used for the {size_in_gb} GB storage workload: "
        f"{checked}"
    )


@retry_without_exceptions(
    skipped_exceptions=[],
    tries=UNMOUNT_TRIES,
    delay=UNMOUNT_DELAY,
)
def unmount_with_retry(node: Node, mount_point: str) -> None:
    node.tools[Mount].umount(disk_name="", point=mount_point, erase=False)


def release_data_disk(log: Logger, node: Node, mount_point: str, disk: str) -> None:
    # Unmount the disk the case formatted, when it's mounted, and remove the
    # filesystem it made, so later cases on the environment get the disk blank,
    # and a later run selects it the same way. When that fails, mark the node
    # dirty so it isn't reused, instead of failing a case that already completed.
    try:
        if mount_point:
            unmount_with_retry(node, mount_point)
        node.execute(
            f"wipefs -a {disk}",
            sudo=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                f"failed to remove the filesystem on {disk}"
            ),
        )
    except (AssertionError, LisaException) as identifier:
        log.info(
            f"failed to release {disk}, the node is marked dirty so it isn't "
            f"reused: {identifier}"
        )
        node.mark_dirty()


def is_workload_running(
    log: Logger, node: Node, process: Process, process_name: str
) -> bool:
    if process.is_running():
        return True
    # When cpu hotplug stalls ssh past the spawn timeout, LISA closes the shared
    # ssh connection to reconnect. That also closes the channel of a workload
    # started in the background, so its process object reports it stopped while
    # it keeps running on the node. Check the node before reporting it stopped.
    try:
        pids = node.tools[Pidof].get_pids(process_name, sudo=True)
    except LisaException as identifier:
        # pidof isn't installed on every distro, and LISA can't install it.
        log.debug(f"pidof can't check {process_name}: {identifier}")
        pids = []
    if not pids:
        pids = [x.id for x in node.tools[Pgrep].get_processes(process_name)]
    if pids:
        log.info(
            f"the ssh channel of {process_name} was closed, but {process_name} "
            f"is still running on the node with pids: {pids}"
        )
    return bool(pids)
