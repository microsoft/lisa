# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
from __future__ import annotations

import math
import re
from pathlib import Path, PurePath, PurePosixPath
from time import sleep
from typing import TYPE_CHECKING, Any, List, Type, cast

from func_timeout import FunctionTimedOut, func_set_timeout
from semver import VersionInfo

from lisa.base_tools import Cat, Sed, Service, Wget
from lisa.executable import Tool
from lisa.operating_system import (
    CBLMariner,
    Debian,
    Fedora,
    OpenEuler,
    Oracle,
    Posix,
    Redhat,
    Suse,
)
from lisa.tools.df import Df
from lisa.tools.dmesg import Dmesg
from lisa.tools.echo import Echo
from lisa.tools.find import Find
from lisa.tools.free import Free
from lisa.tools.fstab import Fstab
from lisa.tools.gcc import Gcc
from lisa.tools.ls import Ls
from lisa.tools.lsblk import Lsblk
from lisa.tools.lscpu import Lscpu
from lisa.tools.make import Make
from lisa.tools.mkdir import Mkdir
from lisa.tools.mkfs import FileSystem, Mkfs
from lisa.tools.mount import Mount
from lisa.tools.stat import Stat
from lisa.tools.sysctl import Sysctl
from lisa.tools.tar import Tar
from lisa.util import LisaException, SkippedException, UnsupportedDistroException
from lisa.util.perf_timer import create_timer
from lisa.util.shell import try_connect

from .kernel_config import KernelConfig

if TYPE_CHECKING:
    from lisa.node import Node, RemoteNode


class Kexec(Tool):
    """
    kexec - directly boot into a new kernel
    kexec is a system call that enables you to load and boot into another
    kernel from the currently running kernel. The primary difference between
    a standard system boot and a kexec boot is that the hardware initialization
    normally performed by the BIOS or firmware (depending on architecture)
    is not performed during a kexec boot. This has the effect of reducing the
    time required for a reboot.

    This tool is used for managing the installation of kexec.
    """

    # kexec-tools 2.0.16
    __pattern_kexec_version_info = re.compile(
        r"^kexec\S+\s+(?P<major>\d+).(?P<minor>\d+).(?P<patch>\d+)"
    )

    # Existed bug for kexec-tools 2.0.14
    # https://bugs.launchpad.net/ubuntu/+source/kexec-tools/+bug/1713940
    # If the version of kexec-tools is lower than 2.0.15, we install kexec from source
    _target_kexec_version = "2.0.15"

    # If install kexec from source, we choose 2.0.18 version for it is stable for most
    # Debian distros
    _kexec_repo = (
        "https://mirrors.edge.kernel.org/pub/linux/utils/kernel/kexec/"
        "kexec-tools-2.0.18.tar.gz"
    )

    @property
    def command(self) -> str:
        return "kexec"

    @property
    def can_install(self) -> bool:
        return True

    def _install(self) -> bool:
        assert isinstance(self.node.os, Posix)
        self.node.os.install_packages("kexec-tools")
        if isinstance(self.node.os, Debian):
            version = self._get_version()
            if version < self._target_kexec_version:
                self._install_from_src()
        return self._check_exists()

    def _get_version(self) -> VersionInfo:
        result = self.run(
            "-v",
            force_run=False,
            no_error_log=True,
            no_info_log=True,
            sudo=True,
            shell=False,
        )
        result.assert_exit_code(message=result.stderr)
        raw_version = re.finditer(self.__pattern_kexec_version_info, result.stdout)
        for version in raw_version:
            matched_version = self.__pattern_kexec_version_info.match(version.group())
            if matched_version:
                major = matched_version.group("major")
                minor = matched_version.group("minor")
                patch = matched_version.group("patch")
                self._log.info(f"kexec version is {major}.{minor}.{patch}")
                return VersionInfo(int(major), int(minor), int(patch))
        raise LisaException("No find matched kexec version")

    def _install_from_src(self) -> None:
        tool_path = self.get_tool_path()
        wget = self.node.tools[Wget]
        kexec_tar = wget.get(self._kexec_repo, str(tool_path))
        tar = self.node.tools[Tar]
        tar.extract(kexec_tar, str(tool_path))
        find_tool = self.node.tools[Find]
        kexec_source_folder = find_tool.find_files(
            tool_path, name_pattern="kexec-tools*", file_type="d"
        )
        code_path = tool_path.joinpath(kexec_source_folder[0])
        self.node.tools.get(Gcc)  # Ensure gcc is installed
        make = self.node.tools[Make]
        self.node.execute(
            "./configure",
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                "Fail to run configure when compiling kexec-tools from source code"
            ),
            cwd=code_path,
            sudo=True,
        )
        make.make_install(cwd=code_path, sudo=True)
        self.node.execute(
            "yes | cp -f /usr/local/sbin/kexec /sbin/",
            expected_exit_code=0,
            expected_exit_code_failure_message=("It is failed to copy kexec to /sbin/"),
            sudo=True,
            shell=True,
        )


class Makedumpfile(Tool):
    """
    makedumpfile - make a small dumpfile of kdump
    With kdump, the memory image of the first kernel can be taken as vmcore
    while the second kernel is running. makedumpfile makes a small DUMPFILE by
    compressing dump data or by excluding unnecessary pages for analysis, or both.

    This tool is used for managing the installation of makedumpfile.
    """

    @property
    def command(self) -> str:
        return "makedumpfile"

    @property
    def can_install(self) -> bool:
        return True

    def _install(self) -> bool:
        assert isinstance(self.node.os, Posix)
        if isinstance(self.node.os, Redhat) or isinstance(self.node.os, CBLMariner):
            self.node.os.install_packages("kexec-tools")
        else:
            self.node.os.install_packages("makedumpfile")
        return self._check_exists()


class KdumpBase(Tool):
    """
    kdump is a feature of the Linux kernel that creates crash dumps in the event of a
    kernel crash. When triggered, kdump exports a memory image (also known as vmcore)
    that can be analyzed for the purposes of debugging and determining the cause of a
    crash.

    kdump tool manages the kdump feature of the Linux kernel. Different distro os has
    different kdump tool.

    KdumpBase is a basic class, it returns sub instance according to distros. We can
    support Redhat, Suse, Debian family distro now.
    """

    # If the file /sys/kernel/kexec_crash_loaded does not exist. This means that the
    # currently running kernel either was not configured to support kdump, or that a
    # crashkernel= commandline parameter was not used when the currently running kernel
    # booted. Value "1" means crash kernel is loaded, otherwise not loaded.
    #
    # It also has /sys/kernel/kexec_crash_size file, which record the crash kernel size
    # of memory reserved. We don't need to check this file in our test case.
    kexec_crash = "/sys/kernel/kexec_crash_loaded"

    # This file shows you the current map of the system's memory for each physical
    # device. We can check /proc/iomem file for memory reserved for crash kernel.
    iomem = "/proc/iomem"

    # Following are the configuration setting required for system and dump-capture
    # kernels for enabling kdump support.
    required_kernel_config = [
        "CONFIG_CRASH_DUMP",
        "CONFIG_PROC_VMCORE",
    ]

    kexec_kernel_configs = [
        "CONFIG_KEXEC",
        "CONFIG_KEXEC_FILE",
    ]

    dump_path = "/var/crash"

    @classmethod
    def create(cls, node: "Node", *args: Any, **kwargs: Any) -> Tool:
        # FreeBSD image doesn't support kdump since the kernel has no DDB option
        kdump_type: Type[KdumpBase]
        if isinstance(node.os, Redhat):
            kdump_type = KdumpRedhat
        elif isinstance(node.os, Debian):
            kdump_type = KdumpDebian
        elif isinstance(node.os, Suse):
            kdump_type = KdumpSuse
        elif isinstance(node.os, CBLMariner):
            if node.os.information.version.major >= 4:
                kdump_type = KdumpFedora
            else:
                kdump_type = KdumpCBLMariner
        elif type(node.os) is Fedora:
            kdump_type = KdumpFedora
        elif isinstance(node.os, OpenEuler):
            kdump_type = KdumpOpenEuler
        else:
            raise UnsupportedDistroException(os=node.os)
        return kdump_type(node)

    @property
    def dependencies(self) -> List[Type[Tool]]:
        return [Kexec, Makedumpfile]

    @property
    def command(self) -> str:
        raise NotImplementedError()

    @property
    def can_install(self) -> bool:
        return True

    def _install(self) -> bool:
        raise NotImplementedError()

    def check_required_kernel_config(self) -> None:
        kexec_config_present = False
        for config in self.kexec_kernel_configs:
            if self.node.tools[KernelConfig].is_built_in(config):
                kexec_config_present = True
                break
        if not kexec_config_present:
            raise LisaException(
                "The kernel config CONFIG_KEXEC or CONFIG_KEXEC_FILE is not set. "
                "Kdump is not supported."
            )
        for config in self.required_kernel_config:
            if not self.node.tools[KernelConfig].is_built_in(config):
                raise LisaException(
                    "The kernel config {config} is not set. Kdump is not supported."
                )

    def calculate_crashkernel_size(self, total_memory: str) -> str:
        # Ubuntu, Redhat and Suse have different proposed crashkernel settings
        # Please see below refrences:
        # Ubuntu: https://ubuntu.com/server/docs/kernel-crash-dump
        # Redhat: https://access.redhat.com/documentation/en-us/red_hat_enterprise_
        #         linux/7/html/kernel_administration_guide/kernel_crash_dump_guide
        # SUSE: https://www.suse.com/support/kb/doc/?id=000016171
        # We combine their configuration to set an empirical value
        arch = self.node.os.get_kernel_information().hardware_platform  # type: ignore
        if (
            "G" in total_memory
            and float(total_memory.strip("G")) < 1
            or "M" in total_memory
            and float(total_memory.strip("M")) < 1024
        ):
            if arch == "x86_64":
                crash_kernel = "64M"
            else:
                # For arm64 with page size == 4k, the memory "section size" is 128MB,
                # that's the granularity of memory hotplug and also the minimal size of
                # manageable memory if SPARSEMEM is selected. More memory is needed for
                # kdump kernel
                crash_kernel = "256M"
        elif (
            "G" in total_memory
            and float(total_memory.strip("G")) < 2
            or "M" in total_memory
            and float(total_memory.strip("M")) < 2048
        ):
            crash_kernel = "256M"
        elif "T" in total_memory:
            total_memory_tb = float(total_memory.strip("T"))
            if total_memory_tb > 8:
                crash_kernel = "4G"
            elif total_memory_tb > 4:
                crash_kernel = "2G"
            elif total_memory_tb > 1:
                crash_kernel = "1G"
            else:
                crash_kernel = "512M"
        else:
            crash_kernel = "512M"
        return crash_kernel

    def _get_crashkernel_cfg_file(self) -> str:
        """
        This method returns the path of cfg file where we configure crashkernel memory.
        If distro has a different cfg file path, override it.
        """
        return "/etc/default/grub"

    def _get_crashkernel_cfg_cmdline(self) -> str:
        """
        This method returns the cmdline string where we can configure crashkernel memory
        in the file _get_crashkernel_cfg_file returns.
        If distro has a different cmdline, override it.
        """
        return "GRUB_CMDLINE_LINUX"

    def _get_crashkernel_update_cmd(self, crashkernel: str) -> str:
        """
        After setting crashkernel into grub cfg file, need updating grub configuration.
        This function returns the update command string. If distro has a different
        command, override this method.
        """
        return "grub2-mkconfig -o /boot/grub2/grub.cfg"

    def _get_kdump_service_name(self) -> str:
        """
        This method returns the name of kdump service. If distro has a different name,
        needs override it.
        """
        return "kdump"

    def config_crashkernel_memory(
        self,
        crashkernel: str,
    ) -> None:
        if not crashkernel:
            # If the crashkernel is empty, use the default setting.
            # No need to config again
            return
        # For Redhat 8 and later version, the cfg_file should be None.
        cfg_file = self._get_crashkernel_cfg_file()
        cmdline = self._get_crashkernel_cfg_cmdline()
        if cfg_file:
            ls = self.node.tools[Ls]
            if not ls.path_exists(cfg_file, sudo=True):
                raise LisaException(f"{cfg_file} doesn't exist")
            cat = self.node.tools[Cat]
            sed = self.node.tools[Sed]
            result = cat.run(cfg_file, sudo=True, force_run=True)
            if "crashkernel" in result.stdout:
                sed.substitute(
                    match_lines=f"^{cmdline}",
                    regexp='crashkernel=[^[:space:]"]*',
                    replacement=f"crashkernel={crashkernel}",
                    file=cfg_file,
                    sudo=True,
                )
            else:
                sed.substitute(
                    match_lines=f"^{cmdline}",
                    regexp='"$',
                    replacement=f' crashkernel={crashkernel}"',
                    file=cfg_file,
                    sudo=True,
                )
            # Check if crashkernel is insert in cfg file
            result = cat.run(cfg_file, sudo=True, force_run=True)
            if f"crashkernel={crashkernel}" not in result.stdout:
                raise LisaException(
                    f'No find "crashkernel={crashkernel}" in {cfg_file} after'
                    "insert. Please double check the grub config file and insert"
                    "process"
                )

        # Update grub
        update_cmd = self._get_crashkernel_update_cmd(crashkernel)
        result = self.node.execute(update_cmd, sudo=True, shell=True)
        result.assert_exit_code(message="Failed to update grub")

    def config_resource_disk_dump_path(self, dump_path: str) -> None:
        """
        If the system memory size is bigger than 1T, the default size of /var/crash
        may not be enough to store the dump file, need to configure the dump path.
        The distro which may not have enough space, need override this method.
        """
        return

    def enable_kdump_service(self) -> None:
        """
        This method enables the kdump service.
        """
        service = self.node.tools[Service]
        service.enable_service(self._get_kdump_service_name())

    def restart_kdump_service(self) -> None:
        """
        This method restarts the kdump service.
        """
        service = self.node.tools[Service]
        service.restart_service(self._get_kdump_service_name())

    def check_kdump_service(self) -> None:
        """
        This method checks the kdump service status.
        """
        service = self.node.tools[Service]
        service.check_service_status(self._get_kdump_service_name())

    def set_unknown_nmi_panic(self) -> None:
        """
        /proc/sys/kernel/unknown_nmi_panic:
        The value in this file affects behavior of handling NMI. When the value is
        non-zero, unknown NMI is trapped and then panic occurs. If need to dump the
        crash, the value should be set 1. Some architectures don't provide architected
        NMIs,such as ARM64, the system doesn't have this file, we don't need to set
        either.
        """
        nmi_panic_file = PurePath("/proc/sys/kernel/unknown_nmi_panic")
        if self.node.shell.exists(nmi_panic_file):
            sysctl = self.node.tools[Sysctl]
            sysctl.write("kernel.unknown_nmi_panic", "1")

    def _ensure_dump_path_mounted(self) -> None:
        """
        Ensures the dump path mount point exists and filesystem is mounted.
        This is necessary because mount points in /mnt don't persist across reboots,
        and kdump service requires the dump path to be accessible before starting.
        """
        if self.dump_path == "/var/crash":
            # Default path doesn't need special handling
            return

        # Extract mount point from dump path (e.g., /mnt/kdump/crash -> /mnt/kdump)
        dump_mount_point = str(PurePosixPath(self.dump_path).parent)

        # Ensure mount point directory exists
        mkdir = self.node.tools[Mkdir]
        mkdir.create_directory(dump_mount_point, sudo=True)

        # Try to mount unmounted fstab entries
        mount = self.node.tools[Mount]
        mount.reload_fstab_config()

        self.restart_kdump_service()

    def _check_kexec_crash_loaded(self) -> None:
        """
        Sometimes it costs a while to load the value, so retry to check many times
        """
        cat = self.node.tools[Cat]
        max_tries = 60
        for tries in range(max_tries):
            result = cat.run(self.kexec_crash, force_run=True)
            if "1" == result.stdout:
                break
            elif "1" != result.stdout and tries == max_tries - 1:
                self.check_kdump_service()
                raise LisaException(f"{self.kexec_crash} file's value is not 1.")
            else:
                sleep(2)

    def _check_crashkernel_in_cmdline(self, crashkernel_memory: str) -> None:
        cat = self.node.tools[Cat]
        result = cat.run("/proc/cmdline", force_run=True)
        if f"crashkernel={crashkernel_memory}" not in result.stdout:
            raise LisaException(
                f"crashkernel={crashkernel_memory} boot parameter is not present in"
                "kernel cmdline"
            )

    def _check_crashkernel_memory_reserved(self) -> None:
        cat = self.node.tools[Cat]
        result = cat.run(self.iomem, force_run=True)
        if "Crash kernel" not in result.stdout:
            raise LisaException(
                f"No find 'Crash kernel' in {self.iomem}. Memory isn't reserved for"
                "crash kernel"
            )

    def check_crashkernel_loaded(self, crashkernel_memory: str) -> None:
        if crashkernel_memory:
            # Check crashkernel parameter in cmdline
            self._check_crashkernel_in_cmdline(crashkernel_memory)

        # Check crash kernel loaded
        if not self.node.shell.exists(PurePosixPath(self.kexec_crash)):
            raise LisaException(
                f"{self.kexec_crash} file doesn't exist. Kexec crash is not loaded."
            )

        # Ensure dump path is mounted before checking kdump service
        self._ensure_dump_path_mounted()

        self._check_kexec_crash_loaded()

        # Check if memory is reserved for crash kernel
        self._check_crashkernel_memory_reserved()

    def capture_info(self) -> None:
        # Override this method to print additional info before panic
        return


class KdumpRedhat(KdumpBase):
    @property
    def command(self) -> str:
        return "kdumpctl"

    def _install(self) -> bool:
        assert isinstance(self.node.os, Redhat)
        self.node.os.install_packages("kexec-tools")
        return self._check_exists()

    def _get_crashkernel_cfg_file(self) -> str:
        if (
            self.node.os.information.version >= "8.0.0-0"
            and not isinstance(self.node.os, Oracle)
        ) or (
            isinstance(self.node.os, Oracle)
            and self.node.os.information.version >= "9.0.0-0"
        ):
            # For Redhat 8 and later version or oracle 9.
            # We can use grubby command to config crashkernel.
            # No need to get the crashkernel cfg file
            return ""
        else:
            return "/etc/default/grub"

    def _get_crashkernel_update_cmd(self, crashkernel: str) -> str:
        if (
            self.node.os.information.version >= "8.0.0-0"
            and not isinstance(self.node.os, Oracle)
        ) or (
            isinstance(self.node.os, Oracle)
            and self.node.os.information.version >= "9.0.0-0"
        ):
            # First remove any existing crashkernel parameter to avoid conflicts,
            # then add the new one
            return (
                "grubby --update-kernel=/boot/vmlinuz-$(uname -r)"
                ' --remove-args="crashkernel";'
                " grubby --update-kernel=/boot/vmlinuz-$(uname -r)"
                f' --args="crashkernel={crashkernel}"'
            )
        else:
            arch = self.node.os.get_kernel_information().hardware_platform  # type: ignore  # noqa: E501
            if (
                self.node.shell.exists(PurePosixPath("/sys/firmware/efi"))
                and arch == "x86_64"
            ):
                # System with UEFI firmware
                grub_file_path = self.node.execute(
                    "find /boot/efi/EFI/* -name grub.cfg", shell=True, sudo=True
                )
                return f"grub2-mkconfig -o {grub_file_path}"
            else:
                # System with BIOS firmware Or ARM64 CentOS 7
                return "grub2-mkconfig -o /boot/grub2/grub.cfg"

    def config_resource_disk_dump_path(self, dump_path: str) -> None:
        """
        If the system memory size is bigger than 1T, the default size of /var/crash
        may not be enough to store the dump file, need to change the dump path
        """
        kdump_conf = "/etc/kdump.conf"
        mkdir = self.node.tools[Mkdir]
        mkdir.create_directory(dump_path, sudo=True)
        self.dump_path = dump_path
        # Change dump path in kdump conf
        sed = self.node.tools[Sed]
        sed.substitute(
            match_lines="^path",
            regexp="path",
            replacement="#path",
            file=kdump_conf,
            sudo=True,
        )
        sed.append(f"path {self.dump_path}", kdump_conf, sudo=True)


class KdumpOpenEuler(KdumpRedhat):
    # openEuler is an RPMDistro (not a Redhat subclass) but is RHEL-derived: it
    # ships the kdump service via the "kexec-tools" package (providing kdumpctl)
    # and uses grubby to manage the crashkernel boot argument, the same as
    # Redhat 8+. Only the install step needs its own OS assertion; the
    # crashkernel config is inherited from KdumpRedhat (openEuler version 24 >= 8
    # selects the grubby path).
    def _install(self) -> bool:
        assert isinstance(self.node.os, OpenEuler)
        self.node.os.install_packages("kexec-tools")
        return self._check_exists()


class KdumpFedora(KdumpBase):
    @property
    def command(self) -> str:
        return "kdumpctl"

    def _install(self) -> bool:
        assert isinstance(self.node.os, (Fedora, CBLMariner))
        self.node.os.install_packages("kdump-utils")
        return self._check_exists()

    def _get_crashkernel_cfg_file(self) -> str:
        # Return empty string to skip grub file editing
        # grubby will handle kernel parameters directly
        return ""

    def _get_crashkernel_update_cmd(self, crashkernel: str) -> str:
        # Use grubby to update all kernels, similar to RHEL 8+
        return f"grubby --update-kernel=ALL --args='crashkernel={crashkernel}'"

    def config_resource_disk_dump_path(self, dump_path: str) -> None:
        kdump_conf = "/etc/kdump.conf"

        # Create dump path directory
        self.node.execute(
            f"mkdir -p {dump_path}",
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                f"Failed to create dump directory {dump_path}"
            ),
            shell=True,
            sudo=True,
        )
        self.dump_path = dump_path
        sed = self.node.tools[Sed]
        sed.substitute(
            match_lines="^path",
            regexp="path",
            replacement="#path",
            file=kdump_conf,
            sudo=True,
        )
        sed.append(f"path {self.dump_path}", kdump_conf, sudo=True)


class KdumpDebian(KdumpBase):
    @property
    def command(self) -> str:
        return "kdump-config"

    def _install(self) -> bool:
        assert isinstance(self.node.os, Debian)
        self.node.os.install_packages("kdump-tools")
        return self._check_exists()

    def calculate_crashkernel_size(self, total_memory: str) -> str:
        # If the function returns empty string, it means using the default crash kernel
        # size. Currently, for x86 Ubuntu,Debian, the default setting is "512M-:192M",
        # for arm64, "2G-4G:320M,4G-32G:512M,32G-64G:1024M,64G-128G:2048M,128G-:4096M"
        arch = self.node.os.get_kernel_information().hardware_platform  # type: ignore
        if (
            "G" in total_memory
            and float(total_memory.strip("G")) < 2
            or "M" in total_memory
            and float(total_memory.strip("M")) < 2048
        ):
            if arch == "x86_64":
                return "192M"
            else:
                # For arm64 with page size == 4k, the memory "section size" is 128MB,
                # that's the granularity of memory hotplug and also the minimal size of
                # manageable memory if SPARSEMEM is selected. More memory is needed for
                # kdump kernel
                return "256M"
        else:
            if arch == "x86_64":
                return "512M"
            else:
                # Use the default crash kernel size
                return ""

    def _get_crashkernel_cfg_file(self) -> str:
        return "/etc/default/grub.d/kdump-tools.cfg"

    def _get_crashkernel_update_cmd(self, crashkernel: str) -> str:
        return "update-grub"

    def _get_kdump_service_name(self) -> str:
        return "kdump-tools"


class KdumpSuse(KdumpBase):
    @property
    def command(self) -> str:
        return "kdumptool"

    def _install(self) -> bool:
        assert isinstance(self.node.os, Suse)
        self.node.os.install_packages("kdump")
        return self._check_exists()


class KdumpCBLMariner(KdumpBase):
    @property
    def command(self) -> str:
        return "kdumpctl"

    def _install(self) -> bool:
        assert isinstance(self.node.os, CBLMariner)
        self.node.os.install_packages("kexec-tools")
        return self._check_exists()

    def enable_kdump_service(self) -> None:
        """
        This method enables the kdump service.
        """
        # Check for sufficient core numbers
        self.ensure_nr_cpus()

        super().enable_kdump_service()

    def ensure_nr_cpus(self) -> None:
        lscpu = self.node.tools[Lscpu]
        thread_count = lscpu.get_thread_count()
        preferred_nr_cpus = math.ceil(thread_count / 56)
        conf_file = "/etc/sysconfig/kdump"
        sed = self.node.tools[Sed]
        # replace nr_cpus=<whatever> to nr_cpus=preferred_nr_cpus
        sed.substitute(
            match_lines="^KDUMP_COMMANDLINE_APPEND",
            regexp="nr_cpus=[^[:space:]]*",
            replacement=f"nr_cpus={preferred_nr_cpus}",
            file=conf_file,
            sudo=True,
        )

    def calculate_crashkernel_size(self, total_memory: str) -> str:
        # For x86 and arm64 Mariner, the default setting is 256M
        return ""

    def _get_crashkernel_cfg_file(self) -> str:
        if self.node.os.information.version.major >= 3:
            return "/etc/default/grub.d/51_kexec_tools.cfg"
        else:
            return "/boot/mariner.cfg"

    def _get_crashkernel_cfg_cmdline(self) -> str:
        return "mariner_cmdline"

    def _get_crashkernel_update_cmd(self, crashkernel: str) -> str:
        return ""

    def config_resource_disk_dump_path(self, dump_path: str) -> None:
        """
        If the system memory size is bigger than 1T, the default size of /var/crash
        may not be enough to store the dump file, need to change the dump path

        path option is not supported by default initrd. Regenerated initrd will not
        boot properly in ARM64. So, skip the test if it is ARM64 and Mariner-2.0
        """
        if (
            self.node.os.information.version.major == 2
            and isinstance(self.node.os, Posix)
            and self.node.os.get_kernel_information().hardware_platform == "aarch64"
        ):
            raise SkippedException(
                "path option is not supported in Mariner-2.0 for ARM64. "
                "kdump will not work well on high memory Mariner-2.0 systems"
            )

        # Update forc_rebuild before changing the dump path. Otherwise the default
        # initrd will not honor the path
        kdump_conf = "/etc/kdump.conf"
        sed = self.node.tools[Sed]
        # Remove force_no_rebuild=1 if present
        sed.substitute(
            match_lines="^force_no_rebuild",
            regexp="force_no_rebuild",
            replacement="#force_no_rebuild",
            file=kdump_conf,
            sudo=True,
        )
        # Set mariner_2_initrd_use_suffix. Otherwise it will replace
        # the original initrd file which will cause a reboot-loop
        sed.substitute(
            match_lines="mariner_2_initrd_use_suffix",
            regexp="#mariner_2_initrd_use_suffix",
            replacement="mariner_2_initrd_use_suffix",
            file=kdump_conf,
            sudo=True,
        )

        mkdir = self.node.tools[Mkdir]
        mkdir.create_directory(dump_path, sudo=True)
        self.dump_path = dump_path
        # Change dump path in kdump conf
        kdump_conf = "/etc/kdump.conf"
        sed = self.node.tools[Sed]
        sed.substitute(
            match_lines="^path",
            regexp="path",
            replacement="#path",
            file=kdump_conf,
            sudo=True,
        )
        sed.append(f"path {self.dump_path}", kdump_conf, sudo=True)

    def capture_info(self) -> None:
        # print /proc/cmdline
        cat = self.node.tools[Cat]
        result = cat.run("/proc/cmdline", force_run=True, sudo=True)
        self._log.info(f"Current kernel command line: {result.stdout}")
        # print /etc/default/grub.d/51_kexec_tools.cfg
        result = cat.run(self._get_crashkernel_cfg_file(), force_run=True, sudo=True)
        self._log.info(f"Current kernel cmdline in config file: {result.stdout}")
        # print /etc/sysconfig/kdump
        result = cat.run("/etc/sysconfig/kdump", force_run=True, sudo=True)
        self._log.info(f"Current kdump configuration: {result.stdout}")
        # print /proc/sys/kernel/sysrq
        result = cat.run("/proc/sys/kernel/sysrq", force_run=True, sudo=True)
        self._log.info(f"Current sysrq value: {result.stdout}")
        # print lsblk -l output
        lsblk = self.node.tools[Lsblk]
        result = lsblk.run("-l", force_run=True)
        self._log.info(f"Current disk partitions: {result.stdout}")
        # print /etc/fstab
        result = cat.run("/etc/fstab", force_run=True, sudo=True)
        self._log.info(f"Current fstab: {result.stdout}")
        # print /etc/kdump.conf
        result = cat.run("/etc/kdump.conf", force_run=True, sudo=True)
        self._log.info(f"Current kdump configuration: {result.stdout}")
        return


class KdumpCheck(Tool):
    # This tool will be wrapperf on top of KdumpBase with pre/post check for crash
    # kernel operations. We will wrap it around virtual tool of KdumpCheck here.
    # kdump_test is the function we will expose to trigger the kernel crash.

    # When with large system memory, the dump file can achieve more than 7G. It will
    # cost about 10min to copy dump file to disk for some distros, such as Ubuntu.
    # So we set the timeout time 800s to make sure the dump file is completed.
    timeout_of_dump_crash = 800
    trigger_kdump_cmd = "echo c > /proc/sysrq-trigger"

    # Logged when kernel lockdown refuses to kexec an image whose signature can't
    # be verified (e.g. a self-built, unsigned kernel), so kdump can't be armed.
    # [   19.529025] Lockdown: kexec: kexec of unsigned images is restricted; see man kernel_lockdown.7 # noqa: E501
    _lockdown_kexec_pattern = re.compile(
        r"Lockdown: .*kexec of unsigned images is restricted"
    )
    _lockdown_mode_pattern = re.compile(r"\[(integrity|confidentiality)\]")

    @property
    def command(self) -> str:
        return ""

    @property
    def can_install(self) -> bool:
        return False

    def kdump_test(
        self,
        log_path: Path,
        is_auto: bool = False,
        trigger_kdump_cmd: str = "echo c > /proc/sysrq-trigger",
    ) -> None:
        try:
            self._check_supported(is_auto=is_auto)
        except UnsupportedDistroException as e:
            raise SkippedException(e)

        kdump = self.node.tools[KdumpBase]
        free = self.node.tools[Free]
        total_memory = free.get_total_memory()
        self.crash_kernel = kdump.calculate_crashkernel_size(total_memory)
        if is_auto:
            self.crash_kernel = "auto"

        if self._is_system_with_more_memory():
            # As system memory is more than free os disk size, need to
            # change the dump path and increase the timeout duration
            kdump.config_resource_disk_dump_path(self._get_disk_dump_path())
            self.timeout_of_dump_crash = 1200
            if "T" in total_memory:
                total_memory_tb = float(total_memory.strip("T"))
                if total_memory_tb > 8:
                    self.timeout_of_dump_crash = 4800
                elif total_memory_tb > 4:
                    self.timeout_of_dump_crash = 3600
                elif total_memory_tb > 1:
                    self.timeout_of_dump_crash = 2400

        kdump.config_crashkernel_memory(self.crash_kernel)
        kdump.enable_kdump_service()
        # Cleaning up any previous crash dump files
        mkdir = self.node.tools[Mkdir]
        mkdir.create_directory(kdump.dump_path, sudo=True)
        # Remove contents but keep directory
        self.node.execute(f"rm -rf {kdump.dump_path}/*", shell=True, sudo=True)

        # Reboot system to make kdump take effect
        # Large memory VMs (multi-TB) need more time for memory initialization
        reboot_timeout = 600
        if "T" in total_memory:
            total_memory_tb = float(total_memory.strip("T"))
            if total_memory_tb > 4:
                reboot_timeout = 1200
            elif total_memory_tb > 1:
                reboot_timeout = 900
        self.node.reboot(time_out=reboot_timeout)

        # Confirm that the kernel dump mechanism is enabled
        self._check_crashkernel_loaded(kdump)
        # Activate the magic SysRq option
        echo = self.node.tools[Echo]
        echo.write_to_file(
            value="1",
            file=self.node.get_pure_path("/proc/sys/kernel/sysrq"),
            sudo=True,
        )
        self.node.execute("sync", shell=True, sudo=True)

        kdump.capture_info()

        try:
            # Trigger kdump. After execute the trigger cmd, the VM will be disconnected
            # We set a timeout time 10.
            self.node.execute_async(
                trigger_kdump_cmd,
                shell=True,
                sudo=True,
            )
        except Exception as e:
            self._log.debug(f"ignorable ssh exception: {e}")

        # Check if the vmcore file is generated after triggering a crash
        self._check_kdump_result(log_path, kdump)

        # We should clean up the vmcore file since the test is passed
        self.node.execute(f"rm -rf {kdump.dump_path}/*", shell=True, sudo=True)

        # The sysrq-triggered panic is intentional for this test. Suppress the
        # post-case panic check so it doesn't flag the expected crash as a
        # failure when SerialConsole.check_panic re-scans the boot diagnostics.
        self._suppress_expected_sysrq_panic()

    def _suppress_expected_sysrq_panic(self) -> None:
        from lisa.features import SerialConsole

        if not self.node.features.is_supported(SerialConsole):
            return
        serial_console = self.node.features[SerialConsole]
        # Patterns matching the panic this test intentionally triggered via sysrq.
        # Sample sysrq generated crash from Ubuntu 24.04:
        # [   17.519224] sysrq: Trigger a crash
        # [   17.519617] Kernel panic - not syncing: sysrq triggered crash
        # [   17.519964] CPU: 18 UID: 0 PID: 8948 Comm: echo Kdump: loaded Not tainted 6.17.0-1008-azure #8~24.04.1-Ubuntu VOLUNTARY # noqa: E501
        # [   17.520541] Hardware name: Microsoft Corporation Virtual Machine/Virtual Machine, BIOS Hyper-V UEFI Release v4.1 02/25/2026 # noqa: E501
        # [   17.521245] Call Trace:
        # [   17.521366]  <TASK>
        # [   17.521510]  dump_stack_lvl+0x27/0x70
        # [   17.521758]  dump_stack+0x10/0x20
        # [   17.521996]  vpanic+0x31f/0x3b0
        # [   17.522236]  panic+0x5f/0x60
        # [   17.522468]  sysrq_handle_crash+0x15/0x20
        # [   17.522726]  __handle_sysrq+0xe0/0x250
        # [   17.522931]  write_sysrq_trigger+0x5c/0x80
        # [   17.523182]  proc_reg_write+0x5e/0xa0
        # [   17.523443]  ? __cond_resched+0x1a/0x50
        # [   17.523654]  vfs_write+0xf9/0x440
        # [   17.523868]  ? srso_return_thunk+0x5/0x5f
        # [   17.524077]  ? xas_load+0x17/0x100
        # [   17.524290]  ? get_page_from_freelist+0x471/0x6c0
        # [   17.524601]  ? srso_return_thunk+0x5/0x5f
        # [   17.524808]  ? __cond_resched+0x1a/0x50
        # [   17.525025]  ? srso_return_thunk+0x5/0x5f
        # [   17.525234]  ? mutex_lock+0x12/0x40
        # [   17.525444]  ksys_write+0x71/0xf0
        # [   17.525625]  __x64_sys_write+0x19/0x20
        # [   17.525791]  x64_sys_call+0x79/0x20d0
        # [   17.526007]  do_syscall_64+0x7b/0xb70
        # [   17.526173]  ? srso_return_thunk+0x5/0x5f
        # [   17.526487]  ? cp_new_stat+0x141/0x170
        # [   17.526720]  ? srso_return_thunk+0x5/0x5f
        # [   17.526958]  ? __do_sys_newfstat+0x4c/0x80
        # [   17.527207]  ? srso_return_thunk+0x5/0x5f
        # [   17.527499]  ? srso_return_thunk+0x5/0x5f
        # [   17.527781]  ? arch_exit_to_user_mode_prepare.isra.0+0xd/0xc0
        # [   17.528261]  ? srso_return_thunk+0x5/0x5f
        # [   17.528528]  ? do_syscall_64+0xad/0xb70
        # [   17.528740]  ? srso_return_thunk+0x5/0x5f
        # [   17.528996]  ? count_memcg_events+0xba/0x1a0
        # [   17.529252]  ? srso_return_thunk+0x5/0x5f
        # [   17.529472]  ? handle_mm_fault+0x1d3/0x2d0
        # [   17.529677]  ? srso_return_thunk+0x5/0x5f
        # [   17.529939]  ? do_user_addr_fault+0x1b9/0x860
        # [   17.530191]  ? srso_return_thunk+0x5/0x5f
        # [   17.530460]  ? arch_exit_to_user_mode_prepare.isra.0+0xd/0xe0
        # [   17.530811]  ? srso_return_thunk+0x5/0x5f
        # [   17.531025]  ? irqentry_exit_to_user_mode+0x2d/0x1b0
        # [   17.531283]  ? srso_return_thunk+0x5/0x5f
        # [   17.531443]  ? irqentry_exit+0x1d/0x30
        # [   17.531705]  ? srso_return_thunk+0x5/0x5f
        # [   17.531957]  ? exc_page_fault+0x84/0x150
        # [   17.532196]  entry_SYSCALL_64_after_hwframe+0x76/0x7e
        # [   17.532453] RIP: 0033:0x75f94711c5a4
        # [   17.532661] Code: c7 00 16 00 00 00 b8 ff ff ff ff c3 66 2e 0f 1f 84 00 00 00 00 00 f3 0f 1e fa 80 3d a5 ea 0e 00 00 74 13 b8 01 00 00 00 0f 05 <48> 3d 00 f0 ff ff 77 54 c3 0f 1f 00 55 48 89 e5 48 83 ec 20 48 89  # noqa: E501
        # [   17.533822] RSP: 002b:00007ffe3b627158 EFLAGS: 00000202 ORIG_RAX: 0000000000000001 # noqa: E501
        # [   17.534173] RAX: ffffffffffffffda RBX: 0000000000000002 RCX: 000075f94711c5a4 # noqa: E501
        # [   17.534609] RDX: 0000000000000002 RSI: 000063539a6b10b0 RDI: 0000000000000001 # noqa: E501
        # [   17.535042] RBP: 00007ffe3b627180 R08: 0000000000000000 R09: 0000000000000410 # noqa: E501
        # [   17.535587] R10: 0000000000000001 R11: 0000000000000202 R12: 0000000000000002 # noqa: E501
        # [   17.536028] R13: 000063539a6b10b0 R14: 000075f9472045c0 R15: 000075f947201ee0 # noqa: E501
        # [   17.536469]  </TASK>
        # [   17.542975] Kernel Offset: 0x28200000 from 0xffffffff81000000 (relocation range: 0xffffffff80000000-0xffffffffbfffffff) # noqa: E501

        expected_patterns: List[re.Pattern[str]] = [
            re.compile(
                r"^(.*Kernel panic - not syncing: sysrq triggered crash.*)$",
                re.MULTILINE,
            ),
            re.compile(r"^(.*sysrq: SysRq : Trigger a crash.*)$", re.MULTILINE),
            # The RIP line accompanies the sysrq-triggered panic.
            re.compile(r"^(.*RIP: 0033:.*)$", re.MULTILINE),
        ]
        # Shadow the class attribute on the instance so other nodes are unaffected.
        existing = list(serial_console.panic_ignorable_patterns)
        existing.extend(expected_patterns)
        serial_console.panic_ignorable_patterns = existing
        self._log.info(
            "Ignoring sysrq-triggered kernel panic in post-case panic check; "
            "this crash was intentionally triggered by the kdump test."
        )

    def _check_crashkernel_loaded(self, kdump: KdumpBase) -> None:
        try:
            kdump.check_crashkernel_loaded(self.crash_kernel)
        except Exception as e:
            self._skip_if_kexec_blocked_by_lockdown(e)
            raise

    def _skip_if_kexec_blocked_by_lockdown(self, error: Exception) -> None:
        lockdown = self.node.execute(
            "cat /sys/kernel/security/lockdown",
            shell=True,
            sudo=True,
            no_error_log=True,
        )
        mode = self._lockdown_mode_pattern.search(lockdown.stdout)
        if not mode:
            return
        dmesg = self.node.tools[Dmesg].get_output(force_run=True)
        if not self._lockdown_kexec_pattern.search(dmesg):
            return
        raise SkippedException(
            f"Kernel lockdown is active in '{mode.group(1)}' mode and the running "
            "kernel image is not signed, so the kernel refuses to load the crash "
            "kernel ('kexec of unsigned images is restricted'). kdump cannot be "
            "armed in this configuration; use a signed kernel or boot without "
            f"lockdown to run this test. Original error: {error}"
        ) from error

    def trigger_kdump_on_specified_cpu(self, cpu_num: int, log_path: Path) -> None:
        lscpu = self.node.tools[Lscpu]
        thread_count = lscpu.get_thread_count()
        if thread_count > cpu_num:
            trigger_kdump_cmd = f"taskset -c {cpu_num} echo c > /proc/sysrq-trigger"
            self.kdump_test(
                log_path=log_path,
                trigger_kdump_cmd=trigger_kdump_cmd,
            )
        else:
            raise SkippedException(
                "The cpu count can't meet the test case's requirement. "
                f"Expected more than {cpu_num} cpus, actual {thread_count}"
            )

    def _check_exists(self) -> bool:
        return True

    # This method might stuck after triggering crash,
    # so use timeout to recycle it faster.
    @func_set_timeout(10)  # type: ignore
    def _try_connect(self, remote_node: RemoteNode) -> Any:
        return try_connect(remote_node._connection_info)

    def _check_supported(self, is_auto: bool = False) -> None:
        # Check the kernel config for kdump supported
        kdump = self.node.tools[KdumpBase]
        kdump.check_required_kernel_config()

        # Below code aims to check the kernel config for "auto crashkernel" supported.
        # Redhat/Centos has this "auto crashkernel" feature. For version 7, it needs the
        # CONFIG_KEXEC_AUTO_RESERVE. For version 8, the ifdefine of that config is
        # removed. For these changes we can refer to Centos kernel, gotten according
        # to https://wiki.centos.org/action/show/Sources?action=show&redirect=sources
        # In addition, we didn't see upstream kernel has the auto crashkernel feature.
        # It may be a patch owned by Redhat/Centos.
        # Note that crashkernel=auto option in the boot command line is no longer
        # supported on RHEL 9 and later releases
        if not (
            isinstance(self.node.os, Redhat)
            and self.node.os.information.version >= "8.0.0-0"
            and self.node.os.information.version < "9.0.0-0"
        ):
            if is_auto and not self.node.tools[KernelConfig].is_built_in(
                "CONFIG_KEXEC_AUTO_RESERVE"
            ):
                raise SkippedException("crashkernel=auto doesn't work for the distro.")

    def _try_add_data_disk_for_dump(self, required_space_gb: int) -> str:
        """
        Attempts to add a data disk for kdump storage and returns the mount point.
        Adds fstab entry for mount persistence across reboots.
        """
        from lisa.features import Disk

        # Check if Disk feature is supported on this platform
        if not self.node.features.is_supported(Disk):
            raise LisaException("Disk feature is not supported on this platform")

        # Get current disks before adding new one
        lsblk = self.node.tools[Lsblk]
        disks_before = {disk.name for disk in lsblk.get_disks(force_run=True)}

        disk_feature = self.node.features[Disk]
        disk_size_gb = int(required_space_gb * 1.5)
        disk_feature.add_data_disk(
            count=1,
            size_in_gb=disk_size_gb,
        )

        # Find the newly added device by comparing disk lists
        disks_after = lsblk.get_disks(force_run=True)
        new_disks = [
            disk
            for disk in disks_after
            if disk.name not in disks_before and disk.size_in_gb >= disk_size_gb - 5
        ]

        if not new_disks:
            raise LisaException("Could not identify newly added disk device")
        new_disk = new_disks[0]

        # Format and mount to absolute path /mnt/kdump
        # This avoids filling small /home partitions
        mount_point = "/mnt/kdump"
        mkfs = self.node.tools[Mkfs]
        mount = self.node.tools[Mount]

        self._log.info(
            f"Formatting {new_disk.device_name} and mounting to {mount_point}"
        )

        mkdir_tool = self.node.tools[Mkdir]
        mkdir_tool.create_directory(mount_point, sudo=True)
        mkfs.format_disk(new_disk.device_name, FileSystem.ext4)
        mount.mount(new_disk.device_name, mount_point, format_=False)

        # Ensure mount persists across reboots by adding fstab entry
        self._ensure_mount_in_fstab(mount_point)

        dump_path = mount_point + "/crash"
        self._log.info(f"Successfully added data disk and mounted at {mount_point}")
        return dump_path

    def _ensure_mount_in_fstab(self, mount_point: str) -> None:
        """
        Ensures the given mount point has a persistent fstab entry.
        Checks if already in fstab, adds entry if missing.
        """
        fstab = self.node.tools[Fstab]
        # ensure_entry returns True if added, False if already exists
        was_added = fstab.ensure_entry(
            mount_point=mount_point,
            fs_type="ext4",
            options="defaults",
            dump=0,
            pass_num=2,
            use_uuid=True,
        )
        if was_added:
            self._log.info(
                f"Successfully added fstab entry for persistent mount at {mount_point}"
            )
        else:
            self._log.debug(f"Mount point {mount_point} already in /etc/fstab")

    def _get_disk_dump_path(self) -> str:
        # Calculate required space based on system memory (with 50% safety margin)
        # vmcore file can be 30-60% of total memory depending on compression
        free = self.node.tools[Free]
        total_memory_gb = free.get_total_memory_gb()
        # Formula: total_memory * 0.6 (compression) * 1.2 (safety margin)
        # Example: 128GB RAM → 128 * 0.6 * 1.2 = 92GB required
        required_space_gb = int(total_memory_gb * 0.6 * 1.2)

        self._log.debug(
            f"System has {total_memory_gb}GB memory, "
            f"requiring ~{required_space_gb}GB for vmcore dump"
        )

        # Try to find existing partition with enough space
        try:
            mount_point = self.node.find_partition_with_freespace(
                required_space_gb, raise_error=False
            )

            df = self.node.tools[Df]
            partition_info = df.get_partition_by_path(mount_point, force_run=True)

            if partition_info:
                # total_blocks is in 1K-blocks, convert to GB
                fs_total_gb = partition_info.total_blocks / (1024 * 1024)

                if fs_total_gb < required_space_gb:
                    self._log.debug(
                        f"Found mount point {mount_point} with {required_space_gb}GB "
                        f"free but filesystem total size is only {fs_total_gb:.1f}GB. "
                        "This may be a subdirectory on a small partition. Skipping."
                    )
                    raise LisaException(
                        f"Mount point {mount_point} filesystem too small"
                    )

            # Ensure mount persists across reboots by adding fstab entry
            self._ensure_mount_in_fstab(mount_point)

            dump_path = mount_point + "/crash"
            self._log.info(
                f"Found partition {mount_point} with sufficient space "
                f"for kdump ({required_space_gb}GB required)"
            )
            return dump_path
        except LisaException as e:
            self._log.debug(f"No existing partition with {required_space_gb}GB: {e}")

        # Try to add a data disk if platform supports it
        try:
            return self._try_add_data_disk_for_dump(required_space_gb)
        except Exception as e:
            self._log.debug(
                f"Could not add data disk for kdump storage: {e}. "
                "Falling back to default path"
            )

        # Fallback to /var/crash as last resort
        dump_path = "/var/crash"
        self._log.info(
            f"Using default dump path {dump_path}. "
            f"May not have sufficient space ({required_space_gb}GB required) "
            "for vmcore file. Kdump may fail during crash dump."
        )
        return dump_path

    def _is_system_with_more_memory(self) -> bool:
        free = self.node.tools[Free]
        total_memory_in_gb = free.get_total_memory_gb()

        df = self.node.tools[Df]
        available_space_in_os_disk = df.get_filesystem_available_space("/", True)

        if total_memory_in_gb > available_space_in_os_disk:
            return True
        return False

    def _is_system_connected(self) -> bool:
        from lisa.node import RemoteNode as RMNode

        remote_node = cast(RMNode, self.node)
        try:
            self._try_connect(remote_node)
        except FunctionTimedOut as e:
            # The FunctionTimedOut must be caught separated, or the process will exit.
            self._log.debug(f"ignorable timeout exception: {e}")
            return False
        except Exception as e:
            self._log.debug(
                "Fail to connect SSH "
                f"{remote_node._connection_info.address}:"
                f"{remote_node._connection_info.port}. "
                f"{e.__class__.__name__}: {e}. Retry..."
            )
            return False
        return True

    def _is_dump_file_generated(self, kdump: KdumpBase) -> bool:
        result = self.node.execute(
            f"find {kdump.dump_path} -type f -size +10M "
            "\\( -name vmcore -o -name dump.* -o -name vmcore.* \\) "
            "-exec ls -lh {} \\;",
            shell=True,
            sudo=True,
        )
        if result.stdout:
            return True
        return False

    def _check_incomplete_dump_file_generated(self, kdump: KdumpBase) -> str:
        # Check if has dump incomplete file
        result = self.node.execute(
            f"find {kdump.dump_path} -name '*incomplete*'",
            shell=True,
            sudo=True,
        )
        return result.stdout

    def _get_disk_space_debug_info(self, dump_path: str) -> str:
        df = self.node.tools[Df]
        available_space_gb = df.get_filesystem_available_space(dump_path, True)

        # Consider disk space low if less low_space_threshold_gb
        low_space_threshold_gb = 1.0

        debug_info = f"Available space in {dump_path}: {available_space_gb:.1f}GB."

        if available_space_gb < low_space_threshold_gb:
            debug_info += " Failure is likely due to insufficient disk space."

        return debug_info

    def _check_kdump_result(self, log_path: Path, kdump: KdumpBase) -> None:
        # We use this function to check if the dump file is generated.
        # Steps:
        # 1. Try to connect the VM;
        # 2. If connected:
        #    1). Check if the dump file is generated. If so, then jump the loop.
        #       The test is passed.
        #    2). If there is no dump file, check the incomplete file (When dumping
        #        hasn't completed, the dump file is named as "*incomplete").
        #           a. If there is no incomplete file either, then raise and exception.
        #           b. If there is an incomplete file, then check if the file size
        #              is growing. If so, check it in a loop until the dump completes
        #              or incomplete file doesn't grow or timeout.
        # 3. The VM can be connected may just when the crash kernel boots up. When
        #    dumping or rebooting after dump completes, the VM might be disconnected.
        #    We need to catch the exception, and retry to connect the VM. Then follow
        #    the same steps to check.
        from lisa.features import SerialConsole

        timer = create_timer()
        has_checked_console_log = False
        serial_console = self.node.features[SerialConsole]
        while timer.elapsed(False) < self.timeout_of_dump_crash:
            if not self._is_system_connected():
                if not has_checked_console_log and timer.elapsed(False) > 60:
                    serial_console.check_initramfs(
                        saved_path=log_path, stage="after_trigger_crash", force_run=True
                    )
                    has_checked_console_log = True
                continue

            # After trigger kdump, the VM will reboot. We need to close the node
            self.node.close()
            saved_dumpfile_size = 0
            # Avoid fixed 100s thresholds: large-memory machines can legitimately
            # make progress slower while vmcore is being written.
            no_file_timeout_sec = max(100, min(self.timeout_of_dump_crash // 4, 300))
            no_growth_timeout_sec = max(100, min(self.timeout_of_dump_crash // 3, 600))
            no_file_max_tries = math.ceil(no_file_timeout_sec / 5)
            no_growth_max_tries = math.ceil(no_growth_timeout_sec / 5)
            check_incomplete_file_tries = 0
            check_dump_file_tries = 0
            # Check in this loop until the dump file is generated or incomplete file
            # doesn't grow or timeout
            while True:
                try:
                    if self._is_dump_file_generated(kdump):
                        return
                    incomplete_file = self._check_incomplete_dump_file_generated(
                        kdump=kdump,
                    )
                    if incomplete_file:
                        check_dump_file_tries = 0
                        stat = self.node.tools[Stat]
                        incomplete_file_size = stat.get_total_size(incomplete_file)
                except Exception as e:
                    self._log.debug(
                        "Fail to execute command. It may be caused by the system kernel"
                        " reboot after dumping vmcore."
                        f"{e.__class__.__name__}: {e}. Retry..."
                    )
                    # Hit exception, break this loop and re-try to connect the system
                    break
                if incomplete_file:
                    # If the incomplete file doesn't grow in a timeout window,
                    # then raise exception.
                    if incomplete_file_size > saved_dumpfile_size:
                        saved_dumpfile_size = incomplete_file_size
                        check_incomplete_file_tries = 0
                    else:
                        check_incomplete_file_tries += 1
                        if check_incomplete_file_tries >= no_growth_max_tries:
                            serial_console.get_console_log(
                                saved_path=log_path, force_run=True
                            )
                            disk_debug_info = self._get_disk_space_debug_info(
                                kdump.dump_path
                            )
                            raise LisaException(
                                "The vmcore file is incomplete with file size"
                                f" {round(incomplete_file_size / 1024 / 1024, 2)}MB. "
                                "No size growth detected for "
                                f"{check_incomplete_file_tries * 5}s. "
                                f"{disk_debug_info}"
                            )
                else:
                    # If there is no dump file in a timeout window, then raise
                    # exception.
                    check_dump_file_tries += 1
                    if check_dump_file_tries >= no_file_max_tries:
                        serial_console.get_console_log(
                            saved_path=log_path, force_run=True
                        )
                        disk_debug_info = self._get_disk_space_debug_info(
                            kdump.dump_path
                        )
                        raise LisaException(
                            "No vmcore or vmcore-incomplete is found under "
                            f"{kdump.dump_path} with file size greater than 10M. "
                            f"Waited {check_dump_file_tries * 5}s without dump files. "
                            f"{disk_debug_info}"
                        )
                if timer.elapsed(False) > self.timeout_of_dump_crash:
                    serial_console.get_console_log(saved_path=log_path, force_run=True)
                    raise LisaException("Timeout to dump vmcore file.")
                sleep(5)
        serial_console.get_console_log(saved_path=log_path, force_run=True)
        raise LisaException("Timeout to connect the VM after triggering kdump.")
