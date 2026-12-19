# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
from __future__ import annotations

import time
from typing import Dict, List, Optional

from lisa import BadEnvironmentStateException, Logger, Node
from lisa.tools import Cat, Dmesg, Echo, KernelConfig, Lscpu, Lsvmbus, Uname
from lisa.util import SkippedException

CPU_STATE_CHANGE_TIMEOUT = 180
CPU_STATE_POLL_TIMEOUT = 5
CPU_STATE_POLL_INTERVAL = 1
VMBUS_ASSIGNMENT_WRITE_TIMEOUT = 60
VMBUS_ASSIGNMENT_READ_TIMEOUT = 10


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
        assignment_errors = assign_interrupts(log, file_path_list, node, target_cpu)
        if assignment_errors:
            rollback_errors = restore_interrupts_assignment(log, file_path_list, node)
            raise BadEnvironmentStateException(
                f"Failed to assign VMBus channel interrupts to CPU {target_cpu}. "
                f"Readback errors: {assignment_errors}. "
                f"Rollback errors: {rollback_errors or 'none'}."
            )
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
        if state == CPUState.ONLINE:
            set_state = set_cpu_state(log, node, target_cpu, True)
        else:
            set_state = set_cpu_state(log, node, target_cpu, False)
        if not set_state:
            raise BadEnvironmentStateException(
                (
                    f"Expected cpu{target_cpu} state: {state}."
                    f"The test failed leaving cpu{target_cpu} in a bad state."
                ),
            )


def set_idle_cpu_offline_online(log: Logger, node: Node, idle_cpu: List[str]) -> None:
    for target_cpu in idle_cpu:
        set_offline = set_cpu_state(log, node, target_cpu, False)
        log.debug(f"set cpu{target_cpu} from online to offline.")
        exception_message = (
            f"expected cpu{target_cpu} state: {CPUState.OFFLINE}(offline), "
            f"actual state: {CPUState.ONLINE}(online)."
        )
        if not set_offline:
            raise BadEnvironmentStateException(
                exception_message,
                f"the test failed leaving cpu{target_cpu} in a bad state.",
            )

        set_online = set_cpu_state(log, node, target_cpu, True)
        log.debug(f"set cpu{target_cpu} from offline to online.")
        exception_message = (
            f"expected cpu{target_cpu} state: {CPUState.ONLINE}(online), "
            f"actual state: {CPUState.OFFLINE}(offline)."
        )
        if not set_online:
            raise BadEnvironmentStateException(
                exception_message,
                f"the test failed leaving cpu{target_cpu} in a bad state.",
            )


def verify_cpu_hot_plug(log: Logger, node: Node, run_times: int = 1) -> None:
    check_runnable(node)
    file_path_list: Dict[str, str] = {}
    restore_attempted = False
    try:
        for iteration in range(1, run_times + 1):
            log.debug(f"start the {iteration} time(s) testing.")
            restore_attempted = False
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
            restore_attempted = True
            restore_interrupts_assignment(
                log, file_path_list, node, raise_on_error=True
            )
    finally:
        if not restore_attempted:
            restore_attempted = True
            restore_interrupts_assignment(log, file_path_list, node)


def get_cpu_state_file(cpu_id: str) -> str:
    return f"/sys/devices/system/cpu/cpu{cpu_id}/online"


def get_interrupts_assigned_cpu(device_id: str, channel_id: str) -> str:
    return f"/sys/bus/vmbus/devices/{device_id}/channels/{channel_id}/cpu"


def assign_interrupts(
    log: Logger,
    path_cpu: Dict[str, str],
    node: Node,
    target_cpu: str = "0",
) -> List[str]:
    target_cpu_by_path = {path: target_cpu for path in path_cpu}
    return _set_and_verify_interrupt_assignments(
        log, target_cpu_by_path, node, "assign"
    )


def restore_interrupts_assignment(
    log: Logger,
    path_cpu: Dict[str, str],
    node: Node,
    raise_on_error: bool = False,
) -> List[str]:
    cpu_paths: Dict[str, List[str]] = {}
    for path, target_cpu in path_cpu.items():
        cpu_paths.setdefault(target_cpu, []).append(path)

    offline_cpus: List[str] = []
    for target_cpu, paths in cpu_paths.items():
        if not _ensure_cpu_online(log, node, target_cpu):
            offline_cpus.append(target_cpu)
            log.error(
                f"Cannot restore VMBus channel assignments to CPU{target_cpu}; "
                f"it could not be brought online. Paths: {paths}"
            )

    restorable_assignments = {
        path: target_cpu
        for path, target_cpu in path_cpu.items()
        if target_cpu not in offline_cpus
    }
    readback_errors = _set_and_verify_interrupt_assignments(
        log, restorable_assignments, node, "restore"
    )
    for target_cpu in offline_cpus:
        readback_errors.append(
            f"target CPU{target_cpu} remained offline; "
            f"skipped paths: {cpu_paths[target_cpu]}"
        )
    if readback_errors and raise_on_error:
        raise BadEnvironmentStateException(
            f"Failed to restore VMBus channel CPU assignments: " f"{readback_errors}."
        )
    return readback_errors


def _ensure_cpu_online(log: Logger, node: Node, cpu: str) -> bool:
    file_path = get_cpu_state_file(cpu)
    result = node.tools[Cat].run(
        file_path,
        force_run=True,
        sudo=True,
        shell=True,
        timeout=CPU_STATE_POLL_TIMEOUT,
    )
    if result.is_timeout or result.exit_code != 0:
        log.error(
            f"Could not read CPU{cpu} state before restoring VMBus assignments: "
            f"exit_code={result.exit_code}, timed_out={result.is_timeout}, "
            f"stdout={result.stdout!r}, stderr={result.stderr!r}"
        )
        return False

    actual_state = result.stdout.strip()
    if actual_state == CPUState.ONLINE:
        return True
    if actual_state != CPUState.OFFLINE:
        log.error(
            f"Unexpected CPU{cpu} state before restoring VMBus assignments: "
            f"{actual_state!r}"
        )
        return False

    return set_cpu_state(log, node, cpu, online=True)


def _set_and_verify_interrupt_assignments(
    log: Logger,
    path_cpu: Dict[str, str],
    node: Node,
    operation: str,
) -> List[str]:
    write_errors: Dict[str, bool] = {}
    for path, target_cpu in path_cpu.items():
        if not _write_interrupt_assignment(log, node, path, target_cpu, operation):
            write_errors[path] = True

    readback_errors: List[str] = []
    for path, expected_cpu in path_cpu.items():
        error = _verify_interrupt_assignment(
            log, node, path, expected_cpu, path in write_errors
        )
        if error:
            readback_errors.append(error)

    return readback_errors


def _write_interrupt_assignment(
    log: Logger, node: Node, path: str, target_cpu: str, operation: str
) -> bool:
    cpu_path = node.get_pure_path(path)
    write_process = node.tools[Echo].run_async(
        parameters=f'"{target_cpu}" > "{cpu_path}"',
        force_run=True,
        shell=True,
        sudo=True,
    )
    write_result = write_process.wait_result(
        timeout=VMBUS_ASSIGNMENT_WRITE_TIMEOUT,
        raise_on_timeout=False,
    )
    if write_result.is_timeout or write_result.exit_code != 0:
        log.warning(
            f"Failed to {operation} VMBus channel CPU assignment at {path} "
            f"to {target_cpu}: exit_code={write_result.exit_code}, "
            f"timed_out={write_result.is_timeout}, "
            f"stdout={write_result.stdout!r}, stderr={write_result.stderr!r}"
        )
        return False
    return True


def _verify_interrupt_assignment(
    log: Logger,
    node: Node,
    path: str,
    expected_cpu: str,
    write_failed: bool,
) -> Optional[str]:
    read_result = node.tools[Cat].run(
        path,
        force_run=True,
        sudo=True,
        shell=True,
        timeout=VMBUS_ASSIGNMENT_READ_TIMEOUT,
    )
    if read_result.is_timeout or read_result.exit_code != 0:
        error = (
            f"path={path}, expected={expected_cpu!r}, "
            f"read_exit_code={read_result.exit_code}, "
            f"read_timed_out={read_result.is_timeout}, "
            f"stdout={read_result.stdout!r}, stderr={read_result.stderr!r}"
        )
        log.error(f"Could not verify VMBus channel CPU assignment: {error}")
        return error

    actual_cpu = read_result.stdout.strip()
    if actual_cpu != expected_cpu:
        error = f"path={path}, expected={expected_cpu!r}, actual={actual_cpu!r}"
        log.error(f"VMBus channel CPU assignment mismatch: {error}")
        return error
    if write_failed:
        log.warning(
            f"VMBus channel CPU assignment write reported an error, but "
            f"readback matches expected CPU {expected_cpu} at {path}"
        )
    return None


def set_cpu_state(log: Logger, node: Node, cpu: str, online: bool = False) -> bool:
    file_path = get_cpu_state_file(cpu)
    state = CPUState.OFFLINE
    if online:
        state = CPUState.ONLINE
    cpu_state_path = node.get_pure_path(file_path)
    log.debug(
        f"writing CPU{cpu} state {state!r} to {cpu_state_path}; "
        f"timeout={CPU_STATE_CHANGE_TIMEOUT}s"
    )
    write_process = node.tools[Echo].run_async(
        parameters=f'"{state}" > "{cpu_state_path}"',
        force_run=True,
        shell=True,
        sudo=True,
    )

    deadline = time.monotonic() + CPU_STATE_CHANGE_TIMEOUT
    actual_state: Optional[str] = None
    write_succeeded = False
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        read_timeout = min(CPU_STATE_POLL_TIMEOUT, max(1, int(remaining)))
        read_result = node.tools[Cat].run(
            str(cpu_state_path),
            force_run=True,
            sudo=True,
            shell=True,
            timeout=read_timeout,
        )
        if read_result.is_timeout:
            log.debug(f"timed out reading CPU{cpu} state during transition")
        elif read_result.exit_code != 0:
            log.debug(
                f"failed to read CPU{cpu} state: exit_code={read_result.exit_code}, "
                f"stdout={read_result.stdout!r}, stderr={read_result.stderr!r}"
            )
        else:
            actual_state = read_result.stdout.strip()
            if actual_state != state:
                log.debug(
                    f"CPU{cpu} state transition pending: "
                    f"expected={state!r}, actual={actual_state!r}"
                )

        if not write_succeeded and not write_process.is_running():
            write_result = write_process.wait_result(timeout=1, raise_on_timeout=False)
            if write_result.is_timeout or write_result.exit_code != 0:
                log.error(
                    f"CPU{cpu} state write failed: "
                    f"exit_code={write_result.exit_code}, "
                    f"timed_out={write_result.is_timeout}, "
                    f"stdout={write_result.stdout!r}, "
                    f"stderr={write_result.stderr!r}"
                )
                return False
            write_succeeded = True

        if write_succeeded and actual_state == state:
            log.debug(
                f"CPU{cpu} state transition completed: "
                f"expected={state!r}, actual={actual_state!r}"
            )
            return True

        time.sleep(min(CPU_STATE_POLL_INTERVAL, max(0, deadline - time.monotonic())))

    if write_process.is_running():
        log.error(
            f"CPU{cpu} state write did not finish within "
            f"{CPU_STATE_CHANGE_TIMEOUT}s; terminating the write process"
        )
        write_process.kill()
    write_result = write_process.wait_result(timeout=1, raise_on_timeout=False)
    log.error(
        f"CPU{cpu} state transition timed out: "
        f"expected={state!r}, last_readback={actual_state!r}, "
        f"write_exit_code={write_result.exit_code}, "
        f"write_timed_out={write_result.is_timeout}"
    )
    return False
