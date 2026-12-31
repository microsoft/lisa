# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import re
from pathlib import PurePath, PurePosixPath
from typing import Any, Dict, List, Tuple, Type

from assertpy import assert_that, fail
from microsoft.testsuites.dpdk.common import (
    DependencyInstaller,
    Downloader,
    GitDownloader,
    Installer,
    OsPackageDependencies,
    PackageManagerInstall,
    Pmd,
    TarDownloader,
    get_debian_backport_repo_args,
    is_url_for_git_repo,
    is_url_for_tarball,
    unsupported_os_thrower,
)
from semver import VersionInfo

from lisa.executable import ExecutableResult, Tool
from lisa.nic import NicInfo
from lisa.operating_system import Debian, Fedora, Suse, Ubuntu
from lisa.tools import (
    Echo,
    Git,
    KernelConfig,
    Kill,
    Lscpu,
    Lspci,
    Make,
    Meson,
    Modprobe,
    Ninja,
    Pidof,
    Pip,
    Pkgconfig,
    Python,
    Timeout,
    Wget,
)
from lisa.util import (
    LisaException,
    LisaTimeoutException,
    SkippedException,
    UnsupportedDistroException,
    check_till_timeout,
    parse_version,
)
from lisa.util.constants import DEVICE_TYPE_SRIOV, SIGINT

PACKAGE_MANAGER_SOURCE = "package_manager"


# declare package dependencies for package manager DPDK installation
DPDK_PACKAGE_MANAGER_PACKAGES = DependencyInstaller(
    requirements=[
        # install linux-modules-extra-azure if it's available for mana_ib
        # older debian kernels won't have mana_ib packaged,
        # so skip the check on those kernels.
        OsPackageDependencies(
            matcher=lambda x: isinstance(x, Debian)
            and bool(x.get_kernel_information().version >= "5.15.0")
            and x.is_package_in_repo("linux-modules-extra-azure")
            and not x.package_exists("linux-modules-extra-azure"),
            packages=["linux-modules-extra-azure"],
            requires_reboot=True,
        ),
        OsPackageDependencies(
            matcher=lambda x: isinstance(x, Debian),
            packages=["dpdk", "dpdk-dev"],
            stop_on_match=True,
        ),
        OsPackageDependencies(
            matcher=lambda x: isinstance(x, Suse)
            and bool(parse_version(x.information.release) == "15.5.0"),
            packages=["dpdk22", "dpdk22-devel"],
            stop_on_match=True,
        ),
        OsPackageDependencies(
            # alma/rocky have started
            # including testpmd by default in 'dpdk'
            matcher=lambda x: isinstance(x, Fedora)
            and not x.is_package_in_repo("dpdk-devel"),
            packages=["dpdk"],
            stop_on_match=True,
        ),
        OsPackageDependencies(
            matcher=lambda x: isinstance(x, (Fedora, Suse)),
            packages=["dpdk", "dpdk-devel"],
            stop_on_match=True,
        ),
        OsPackageDependencies(matcher=unsupported_os_thrower),
    ]
)
# declare package/tool dependencies for DPDK source installation
DPDK_SOURCE_INSTALL_PACKAGES = DependencyInstaller(
    requirements=[
        OsPackageDependencies(
            matcher=lambda x: isinstance(x, Ubuntu)
            and x.information.codename == "bionic",
            packages=[
                "build-essential",
                "libmnl-dev",
                "libelf-dev",
                "libnuma-dev",
                "dpkg-dev",
                "pkg-config",
                "python3-pip",
                # 18.04 doesn't need linux-modules-extra-azure
                # since it will never have MANA support
            ],
            stop_on_match=True,
        ),
        # install linux-modules-extra-azure if it's available for mana_ib
        # older debian kernels won't have mana_ib packaged,
        # so skip the check on those kernels.
        OsPackageDependencies(
            matcher=lambda x: isinstance(x, Debian)
            and bool(x.get_kernel_information().version >= "5.15.0")
            and x.is_package_in_repo("linux-modules-extra-azure")
            and not x.package_exists("linux-modules-extra-azure"),
            packages=["linux-modules-extra-azure"],
            requires_reboot=True,
        ),
        OsPackageDependencies(
            matcher=lambda x: isinstance(x, Debian),
            packages=[
                "build-essential",
                "libnuma-dev",
                "libmnl-dev",
                "libelf-dev",
                "pkg-config",
            ],
            stop_on_match=True,
        ),
        OsPackageDependencies(
            matcher=lambda x: isinstance(x, Suse),
            packages=[
                "psmisc",
                "libnuma-devel",
                "numactl",
                "libmnl-devel meson",
                "gcc-c++",
            ],
            stop_on_match=True,
        ),
        OsPackageDependencies(
            matcher=lambda x: isinstance(x, (Fedora)),
            packages=[
                "psmisc",
                "numactl-devel",
                "pkgconfig",
                "elfutils-libelf-devel",
                "python3-pip",
                "kernel-modules-extra",
                "kernel-headers",
                "gcc-c++",
            ],
            stop_on_match=True,
        ),
        OsPackageDependencies(matcher=unsupported_os_thrower),
    ]
)


class DpdkPackageManagerInstall(PackageManagerInstall):  # type: ignore[misc]
    def _setup_node(self) -> None:
        if isinstance(self._os, Debian):
            self._package_manager_extra_args = get_debian_backport_repo_args(self._os)

        elif isinstance(self._os, Fedora):
            self._os.install_epel()

        # super setup node last in this case, since we must set
        # repo args before download/install
        super()._setup_node()

    def get_installed_version(self) -> VersionInfo:
        package_name = (
            "dpdk22"
            if parse_version(self._os.information.release) == "15.5.0"
            else "dpdk"
        )
        version: VersionInfo = self._os.get_package_information(
            package_name, use_cached=False
        )
        return version

    def _check_if_installed(self) -> bool:
        package_name = (
            "dpdk22"
            if parse_version(self._os.information.release) == "15.5.0"
            else "dpdk"
        )
        exists = self._os.package_exists(package_name)
        return bool(exists)


# implement SourceInstall for DPDK
class DpdkSourceInstall(Installer):  # type: ignore[misc]
    _sample_applications = [
        "l3fwd",
        "multi_process/client_server_mp/mp_server",
        "multi_process/client_server_mp/mp_client",
        "multi_process/symmetric_mp",
        "devname",
    ]

    def _check_if_installed(self) -> bool:
        try:
            package_manager_install = self._os.package_exists("dpdk")
            # _get_installed_version for source install throws
            # if package is not found. So we don't need the result,
            # if the function doesn't throw, the version was found.
            _ = self.get_installed_version()
            # this becomes '(not package manager installed) and
            #                _get_installed_version() doesn't throw'
            return not package_manager_install
        except AssertionError:
            # _get_installed_version threw an AssertionError
            # so PkgConfig info was not found
            return False

    def _setup_node(self) -> None:
        super()._setup_node()
        if isinstance(self._os, Debian):
            self._package_manager_extra_args = get_debian_backport_repo_args(self._os)
            if isinstance(self._os, Ubuntu) and self._os.information.version < "22.4.0":
                self._os.update_packages("linux-azure")
                self._node.reboot()
        # install( Tool ) doesn't seem to install the tool until it's used :\
        # which breaks when another tool checks for it's existence before
        # building...
        # like cmake, meson, make, autoconf, etc.
        self._node.tools[Ninja].install()
        # try multiple avenues for installing pyelftools, preferring the
        # more recent convention of prepending apt/dnf/etc python system
        # packages
        # with python3-...
        if self._os.is_package_in_repo("python3-pyelftools"):
            self._os.install_packages("python3-pyelftools")
        # then try the older package manager name if it's available
        elif self._os.is_package_in_repo("pyelftools"):
            self._os.install_packages("pyelftools")
        else:
            # otherwise try pip. This can fail to install for the system on
            # ubuntu 24.04
            self._node.tools[Pip].install_packages("pyelftools")

    def _uninstall(self) -> None:
        # undo source installation (thanks ninja)
        if not self._check_if_installed():
            return
        self._node.tools[Ninja].run(
            "uninstall", shell=True, sudo=True, cwd=self.dpdk_build_path
        )
        working_path = str(self._node.get_working_path())
        assert_that(str(self.dpdk_build_path)).described_as(
            "DPDK Installer source path was empty during attempted cleanup!"
        ).is_not_empty()
        assert_that(str(self.dpdk_build_path)).described_as(
            "DPDK Installer source path was set to root dir "
            "'/' during attempted cleanup!"
        ).is_not_equal_to("/")
        assert_that(str(self.dpdk_build_path)).described_as(
            f"DPDK Installer source path {self.dpdk_build_path} was set to "
            f"working path '{working_path}' during attempted cleanup!"
        ).is_not_equal_to(working_path)
        # remove build path only since we may want the repo again.
        self._node.execute(f"rm -rf {str(self.dpdk_build_path)}", shell=True)

    def get_installed_version(self) -> VersionInfo:
        version: VersionInfo = self._node.tools[Pkgconfig].get_package_version(
            "libdpdk", update_cached=True
        )
        return version

    __devname_files = ["main.c", "Makefile", "meson.build"]

    def _install(self) -> None:
        super()._install()
        # copy devname application into the examples directory
        devname_local_folder = PurePath(__file__).parent.joinpath("devname")
        self._node.shell.mkdir(
            self.asset_path.joinpath("examples/devname"),
            parents=False,
            exist_ok=False,
        )
        for file in self.__devname_files:
            self._node.shell.copy(
                devname_local_folder.joinpath(file),
                self.asset_path.joinpath(f"examples/devname/{file}"),
            )
        # stringify the example app list
        if self._sample_applications:
            sample_apps = f"-Dexamples={','.join(self._sample_applications)}"
        else:
            sample_apps = ""
        node = self._node
        # save the pythonpath for later
        python_path = node.tools[Python].get_python_path()
        self.dpdk_build_path = node.tools[Meson].setup(
            args=sample_apps, build_dir="build", cwd=self.asset_path
        )
        install_result = node.execute(
            "ninja",
            cwd=self.dpdk_build_path,
            shell=True,
            timeout=600,
        )
        # there are enough known installation failures to make
        # raising each as a seperate useful message annoying.
        # Also enough to make raising a single generic message useless.
        # Use this function to parse and raise them.
        _check_for_dpdk_build_errors(result=install_result)

        # using sudo and pip modules can get weird on some distros,
        # whether you install with pip3 --user or not.
        # to work around, add the user python path to sudo one
        node.tools[Ninja].run(
            "install",
            cwd=self.dpdk_build_path,
            sudo=True,
            shell=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                "ninja install failed for dpdk binaries."
            ),
            update_envs={"PYTHONPATH": f"{python_path}:$PYTHONPATH"},
            force_run=True,
        )
        node.execute(
            "ldconfig",
            cwd=self.dpdk_build_path,
            sudo=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                "ldconfig failed, check for error spew."
            ),
        )
        library_bashrc_lines = [
            "export " "PKG_CONFIG_PATH=${PKG_CONFIG_PATH}:/usr/local/lib64/pkgconfig/",
            "export LD_LIBRARY_PATH=${LD_LIBRARY_PATH}:/usr/local/lib64/",
        ]
        node.tools[Echo].write_to_file(
            ";".join(library_bashrc_lines),
            node.get_pure_path("$HOME/.bashrc"),
            append=True,
        )


class DpdkGitDownloader(GitDownloader):  # type: ignore[misc]
    # DPDK git specific configuration setup
    # checkout latest tag if none was set
    _git_ref: str

    def download(self) -> PurePath:
        super().download()
        if not self._git_ref:
            git = self._node.tools[Git]
            self._git_ref = git.get_tag(
                self.asset_path, filter_=r"^v.*"  # starts w 'v'
            )
            git.checkout(self._git_ref, cwd=self.asset_path)
        return PurePath(self.asset_path)


class DpdkTestpmd(Tool):
    # TestPMD tool to bundle the DPDK build and toolset together.
    _instance_id = "testpmd"

    # regex to identify sriov re-enable event, example:
    # EAL: Probe PCI driver: net_mlx4 (15b3:1004) device: e8ef:00:02.0 (socket
    # 0)
    _search_hotplug_regex = re.compile(
        (
            r"EAL: Probe PCI driver: ([a-z_A-Z0-9\-]+) "
            r"\([0-9a-fA-F]{4}:[0-9a-fA-F]{4}\) device: "
            r"[a-fA-F0-9]{4}:[a-fA-F0-9]{2}:"
            r"[a-fA-F0-9]{2}\.[a-fA-F0-9]"
            r" \(socket 0\)"
        )
    )
    _search_hotplug_regex_alt = re.compile(
        r"EAL: PCI device [a-fA-F0-9]{4}:"
        r"[a-fA-F0-9]{2}:[a-fA-F0-9]{2}\.[a-fA-F0-9] "
        r"on NUMA socket [0-9]+"
    )
    # for netvsc, we rely on the netvsc pmd debug log to fetch the information.
    # when hotplug function finds a matching device, it logs
    # this message (and the device args).
    # this code isn dpdk is in drivers/net/netvsc/hn_ethdev.c
    _search_hotplug_regex_netvsc = re.compile(
        r"HN_DRIVER: netvsc_hotplug_retry\(\): "
        r"Found matching MAC address, adding device"
    )

    _hotplug_search_regexes = [
        _search_hotplug_regex,
        _search_hotplug_regex_alt,
        _search_hotplug_regex_netvsc,
    ]

    # ex v19.11-rc3 or 19.11
    _version_info_from_git_tag_regex = re.compile(
        r"v?(?P<major>[0-9]+)\.(?P<minor>[0-9]+)"
    )
    # ex dpdk-21.08.zip or dpdk-21.08-rc4.zip
    _version_info_from_tarball_regex = re.compile(
        r"dpdk-(?P<major>[0-9]+)\.(?P<minor>[0-9]+)"
    )
    _dpdk_lib_name = "libdpdk"

    @property
    def command(self) -> str:
        if not self._testpmd_install_path:
            return "testpmd"
        return self._testpmd_install_path

    _rte_target = "x86_64-native-linuxapp-gcc"

    _tx_pps_key = "transmit-packets-per-second"
    _rx_pps_key = "receive-packets-per-second"
    _tx_drop_key = "tx-packet-drops"
    _rx_drop_key = "rx-packet-drops"
    _tx_total_key = "tx-total-packets"
    _rx_total_key = "rx-total-packets"
    _tx_bps_key = "transmit-bytes-per-second"
    _rx_bps_key = "receive-bytes-per-second"

    _testpmd_output_regex = {
        _tx_pps_key: r"Tx-pps:\s+([0-9]+)",
        _rx_pps_key: r"Rx-pps:\s+([0-9]+)",
        _tx_drop_key: r"TX-dropped:\s+([0-9]+)",
        _rx_drop_key: r"RX-dropped:\s+([0-9]+)",
        _tx_total_key: r"TX-packets:\s+([0-9]+)",
        _rx_total_key: r"RX-packets:\s+([0-9]+)",
        _tx_bps_key: r"Tx-bps:\s+([0-9]+)",
        _rx_bps_key: r"Rx-bps:\s+([0-9]+)",
    }
    _source_build_dest_dir = "/usr/local/bin"

    @property
    def can_install(self) -> bool:
        for _os in [Debian, Fedora, Suse]:
            if isinstance(self.node.os, _os):
                return True
        return False

    @property
    def dependencies(self) -> List[Type[Tool]]:
        return [Git, Wget, Lscpu]

    def get_dpdk_version(self) -> VersionInfo:
        self.node.log.debug(f"Found DPDK version {str(self._dpdk_version_info)}.")
        return self._dpdk_version_info

    def has_dpdk_version(self) -> bool:
        return bool(self._dpdk_version_info > "0.0.0")

    def has_tx_ip_flag(self) -> bool:
        if not self.has_dpdk_version():
            fail(
                self._error_message(
                    "Test suite bug: dpdk version was not set prior "
                    "to querying the version information."
                )
            )

        # black doesn't like to direct return VersionInfo comparison
        return bool(self.get_dpdk_version() >= "19.11.0")

    def has_per_port_tx_ip_flag(self) -> bool:
        if not self.has_dpdk_version():
            fail(
                self._error_message(
                    "Test suite bug: dpdk version was not set prior "
                    "to querying the version information."
                )
            )
        # --tx-ip=[port:]src,dst was added in DPDK 26.11
        return bool(self.get_dpdk_version() >= "26.11.0-rc0")

    def use_package_manager_install(self) -> bool:
        assert_that(hasattr(self, "_dpdk_source")).described_as(
            self._error_message(
                "_dpdk_source was not set in DpdkTestpmd instance. "
                "set_dpdk_source must be called before instantiation."
            )
        ).is_true()
        if self._dpdk_source == PACKAGE_MANAGER_SOURCE:
            return True
        else:
            return False

    def generate_testpmd_include(
        self,
        nics: List[NicInfo],
        vdev_id: int,
        pmd: Pmd,
    ) -> List[str]:
        nic_include_infos = []
        # handle them all at once for mana
        # the format is --vdev=(bus_address),mac=...,mac=...
        # as opposed to the multiple --vdev arguments
        # for non-vport setups.
        if pmd == Pmd.MANA or (self.is_mana and pmd == Pmd.NETVSC and len(nics) > 1):
            # nics which share a bus address (i.e. MANA vports) have to be
            # declared as one vdev with every mac listed on it.
            bus_to_mac: Dict[str, List[str]] = {}
            for nic in nics:
                bus_to_mac.setdefault(nic.pci_slot, []).append(nic.mac_addr)
            for bus, macs in bus_to_mac.items():
                mac_fmt = [f"mac={m}" for m in macs]
                nic_include_infos += [f"--vdev={bus}," + ",".join(mac_fmt)]
            if pmd == Pmd.NETVSC:
                include_flag = self._get_testpmd_include_flag()
                nic_include_infos += [f"{include_flag} {nic.dev_uuid}" for nic in nics]
        else:
            for node_nic in nics:
                nic_include_infos.append(
                    self._generate_testpmd_include(node_nic, vdev_id, pmd)
                )
                vdev_id += 1
        return nic_include_infos

    def _generate_testpmd_include(
        self,
        node_nic: NicInfo,
        vdev_id: int,
        pmd: Pmd,
    ) -> str:
        # MANA and mlnx both don't require these arguments if all VFs are in
        # use.
        # We have a primary nic to exclude in our tests, so we include the
        # test nic by either bus address and mac (MANA)
        # or by interface name (mlnx failsafe)
        #
        # include flag changed to 'allowlist' in 20.11
        # use 'allow' instead of 'deny' for envionments where
        # there is 1 shared bus address (MANA)
        # NOTE: I keep running into weird special cases of this.
        # 21.11 on ubuntu has -a even though 20.11+ shouldn't...
        include_flag = self._get_testpmd_include_flag()

        if self.is_mana:
            # MANA vports share one bus address, so the vmbus device uuid
            # is what actually distinguishes the devices from each other.
            include_flag = f"{include_flag} {node_nic.dev_uuid}"
        else:
            include_flag = f' {include_flag} "{node_nic.pci_slot}"'

        # build pmd argument
        if self.has_dpdk_version() and self.get_dpdk_version() < "18.11.0":
            pmd_name = "net_failsafe"
            pmd_flags = f"dev({node_nic.pci_slot}),dev(iface={node_nic.name},force=1)"
        elif self.is_mana:
            # MANA netvsc mode selects by mac.
            if pmd == Pmd.NETVSC:
                return (
                    f" {include_flag} "
                    f'--vdev="{node_nic.pci_slot},mac={node_nic.mac_addr}" '
                )
            # if mana_ib is present, use mana friendly args
            elif self.node.tools[Modprobe].module_exists("mana_ib"):
                return (
                    f' --vdev="net_vdev_netvsc0,mac={node_nic.mac_addr}"'
                    f' --vdev="{node_nic.pci_slot},mac={node_nic.mac_addr}" '
                )
            else:
                # use eth interface for failsafe otherwise
                # test will probably fail due to low throughput
                pmd_name = "net_vdev_netvsc"
                pmd_flags = f"iface={node_nic.name}"
                # reset include flag for MANA since there is only one interface
                include_flag = ""
        else:
            if pmd == Pmd.NETVSC:
                return include_flag
            # mlnx setup for failsafe
            pmd_name = "net_vdev_netvsc"
            pmd_flags = f"iface={node_nic.name},force=1"
        return f'--vdev="{pmd_name}{vdev_id},{pmd_flags}" ' + include_flag

    def _get_testpmd_include_flag(self) -> str:
        help_output = self.node.execute(
            f"{self.command} --help", no_debug_log=True, no_info_log=True
        )
        return (
            "-a" if "-a, --allow" in help_output.stderr + help_output.stdout else "-w"
        )

    def generate_testpmd_command(
        self,
        nic_to_include: List[NicInfo],
        vdev_id: int,
        mode: str,
        pmd: Pmd = Pmd.FAILSAFE,
        extra_args: str = "",
        queues: int = 1,
        service_cores: int = 1,
        mtu: int = 0,
        mbuf_size: int = 0,
        stats_period: int = 2,
    ) -> str:
        #   testpmd \
        #   -l <core-list> \
        #   -n <num of mem channels> \
        #   -w <pci address of the device you plan to use> \
        #   --vdev="net_vdev_netvsc<id>,iface=<the iface to attach to>" \
        #   -- --port-topology=chained \
        #   --nb-cores <number of cores to use for test pmd> \
        #   --forward-mode=txonly \
        #   --eth-peer=<port id>,<receiver peer MAC address> \
        #   --stats-period <display interval in seconds>

        # `queues` (txq/rxq) is an explicit value chosen by the caller: our
        # tests use equal amounts for rx and tx. The forwarding core count is
        # derived directly from it (one core per queue per port) instead of
        # being silently shrunk to fit whatever the node happens to have,
        # which used to make the actual queue/core count unpredictable.
        assert_that(queues).described_as(
            self._error_message(
                "queues must be a positive number. "
                "Callers must pick an explicit "
                "queue count instead of relying on this tool to infer one."
            )
        ).is_greater_than_or_equal_to(1)

        # MANA needs a file descriptor argument, mlnx doesn't.
        txd = 256

        # generate the flags for which devices to include in the tests
        nic_include_infos = self.generate_testpmd_include(
            nic_to_include, vdev_id, pmd=pmd
        )

        # one forwarding core per queue per port: this is the only place a
        # caller with more than one nic (i.e. a multi-port test) differs from
        # the rest, since its forwarding core count scales with port count.
        forwarding_cores = queues * len(nic_to_include)
        max_core_index = forwarding_cores + service_cores

        # verify the requested queue/core count actually fits on this node's
        # NUMA-0 core range instead of silently shrinking it: a test either
        # runs with the exact queue count it asked for, or fails immediately
        # with a clear explanation of what didn't fit.
        first, last = self.node.tools[Lscpu].get_cpu_range_in_numa_node(0)
        if last <= first:
            raise AssertionError(
                self._error_message(
                    "tool.Lscpu bug: cpu range for " f"numa 0 found as {first}-{last}."
                )
            )
        threads_available = last - first + 1
        # 1 core is always reserved for the OS/management.
        available_for_this_process = threads_available - 1
        assert_that(available_for_this_process).described_as(
            self._error_message(
                f"DPDK test requested {queues} queue(s) across "
                f"{len(nic_to_include)} port(s) "
                f"({forwarding_cores} forwarding "
                f"core(s)) plus {service_cores} service core(s) = "
                f"{max_core_index} core(s) on NUMA node 0, but only "
                f"{available_for_this_process} core(s) are available there "
                f"(node has {threads_available} total). "
                "Pick a smaller queue count for "
                "this SKU, or run this test on a "
                "bigger one."
            )
        ).is_greater_than_or_equal_to(max_core_index)

        # core range argument
        core_list = f"-l 1-{max_core_index}"
        self._log_core_queue_mapping(
            nics=nic_to_include,
            mode=mode,
            queues=queues,
            first_forwarding_core=1,
            service_cores=service_cores,
        )
        if extra_args:
            extra_args = extra_args.strip()
        else:
            extra_args = ""
        # mana pmd needs tx/rx descriptors declared.
        if self.is_mana:
            extra_args += f" --txd={txd} --rxd={txd} --stats 2"
        if queues > 1:
            extra_args += f" --txq={queues} --rxq={queues}"
            # txonly-multi-flow only varies the UDP src port, but testpmd's
            # default RSS hashes on IP only, landing every flow on one queue.
            # --rss-udp replaces (not extends) the hash types, so only use it
            # for rxonly, which only ever receives txonly's UDP traffic.
            if mode == "rxonly":
                extra_args += " --rss-udp"

        if mtu:
            # NOTE: ensure --mbuf-size is set before max-pkt-len and txpkts
            # this argument is sensitive to commandline ordering.
            # probably a bug; but unfixed as of 1/28/2026.

            # set tx offloads, see dpdk/lib/ethdev/rte_ethdev.h
            # for RTE_ETH_(RX|TX)_OFFLOAD_* definitions.
            # The availability of offloads are hw dependent,
            # but the bitmask for DPDK does not change.
            extra_args += (
                f" --mbuf-size={mbuf_size}"
                f" --max-pkt-len={mtu} --txpkts={mtu} "
                "--tx-offloads=0x00008000"  # enable multi-segment tx offload
            )

        # txonly-multi-flow will spread the sender traffic across tcp/udp ports
        # this allows RSS to improve perf.
        # the flag either doesn't exist or is buggy before 24.11
        # so skip applying it unless the version is good.
        if (
            mode == "txonly"
            and self.has_dpdk_version()
            and bool(self.get_dpdk_version() > "23.7.0")
        ):
            extra_args += " --txonly-multi-flow"
        elif mode == "txonly":
            self.node.log.debug(
                "note: skipping use of testpmd txonly-multi-flow flag "
                "before dpdk 24.11. perf on receive side may be suboptimal."
            )

        assert_that(self._testpmd_install_path).described_as(
            self._error_message(
                "Testpmd install path was not set, this indicates a logic"
                " error in the DPDK installation process."
            )
        ).is_not_empty()
        debug_log_args = self._eal_debug_log_args()
        nic_includes = " ".join(nic_include_infos)
        return (
            f"{self._testpmd_install_path} {core_list} "
            f"{nic_includes} {debug_log_args} -- --forward-mode={mode} "
            f"-a --stats-period {stats_period} "
            f"--nb-cores={forwarding_cores} {extra_args} "
        )

    def _log_core_queue_mapping(
        self,
        nics: List[NicInfo],
        mode: str,
        queues: int,
        first_forwarding_core: int,
        service_cores: int,
    ) -> None:
        """Log a machine-parseable record of the core -> queue assignment a
        generated command used, one line per port plus one for the service
        cores, tagged with DPDK_CORE_QUEUE_MAP so it's easy to grep out of
        the test log, e.g.:

            DPDK_CORE_QUEUE_MAP mode=txonly port=0 pci=0002:00:02.0 queues=4 \
cores=1-4
            DPDK_CORE_QUEUE_MAP mode=txonly role=service cores=5-5

        Each port gets its own contiguous block of ``queues`` cores (one
        dedicated forwarding core per queue), assigned in port order
        starting at ``first_forwarding_core``.
        """
        core = first_forwarding_core
        for port_id, nic in enumerate(nics):
            first_core = core
            core += queues
            self.node.log.info(
                f"DPDK_CORE_QUEUE_MAP mode={mode} port={port_id} "
                f"pci={nic.pci_slot} queues={queues} "
                f"cores={first_core}-{core - 1}"
            )
        if service_cores:
            self.node.log.info(
                f"DPDK_CORE_QUEUE_MAP mode={mode} role=service "
                f"cores={core}-{core + service_cores - 1}"
            )

    def _eal_debug_log_args(self) -> str:
        """Return the EAL debug logging flags used by generated commands.

        netvsc's debug log is the fallback used to locate a VF hotplug when
        testpmd's own ethdev event message is not available, so it stays on.
        """
        debug_logging = []
        for lib in ["netvsc"]:
            debug_logging += [f"--log-level {lib},debug"]
        return " ".join(debug_logging)

    def run_for_n_seconds(self, cmd: str, timeout: int) -> str:
        self._last_run_timeout = timeout
        self.node.log.info(f"{self.node.name} running: {cmd}")

        proc_result = self.node.tools[Timeout].run_with_timeout(
            cmd, timeout, SIGINT, kill_timeout=timeout + 10, foreground=True
        )
        return self.process_testpmd_output(proc_result)

    def start_for_n_seconds(self, cmd: str, timeout: int) -> str:
        self._last_run_timeout = timeout
        self.node.log.info(f"{self.node.name} running: {cmd}")

        proc_result = self.node.tools[Timeout].run_with_timeout(
            cmd, timeout, SIGINT, kill_timeout=timeout + 10, foreground=True
        )
        return self.process_testpmd_output(proc_result)

    def process_testpmd_output(self, result: ExecutableResult) -> str:
        self._last_run_output = result.stdout
        self._check_for_shutdown_statistics(result)
        self.populate_performance_data()
        return result.stdout

    def check_port_traffic(self, port_ids: List[int], direction: str) -> None:
        port_packets: Dict[int, int] = {}
        for match in re.finditer(
            r"Forward statistics for port\s+(\d+)\s+-+\s*"
            r"(.*?)(?=-{2,}\s*(?:Forward statistics|Accumulated)|\Z)",
            self._last_run_output,
            re.DOTALL,
        ):
            packets = re.search(rf"{direction}-packets:\s+(\d+)", match[2])
            if packets:
                port_packets[int(match[1])] = int(packets[1])
        assert_that(set(port_packets)).described_as(
            f"Expected {direction} statistics for every selected DPDK port."
        ).is_equal_to(set(port_ids))
        for port_id, packet_count in port_packets.items():
            assert_that(packet_count).described_as(
                f"DPDK port {port_id} must have {direction} traffic."
            ).is_greater_than(0)

    def get_port_throughput(
        self, port_ids: List[int], direction: str
    ) -> Dict[int, Tuple[int, int]]:
        rate_prefix = direction.capitalize()
        samples: Dict[int, Tuple[List[int], List[int]]] = {
            port_id: ([], []) for port_id in port_ids
        }
        for match in re.finditer(
            r"NIC statistics for port\s+(\d+)\s*#+(.*?)#{20,}",
            self._last_run_output,
            re.DOTALL,
        ):
            port_id = int(match[1])
            rates = re.search(
                rf"{rate_prefix}-pps:\s+(\d+)\s+{rate_prefix}-bps:\s+(\d+)",
                match[2],
            )
            if port_id in samples and rates:
                samples[port_id][0].append(int(rates[1]))
                samples[port_id][1].append(int(rates[2]))
        throughput: Dict[int, Tuple[int, int]] = {}
        for port_id, (pps, bps) in samples.items():
            assert_that(pps).described_as(
                f"Expected {direction} rate samples for DPDK port {port_id}."
            ).is_not_empty()
            throughput[port_id] = (
                _mean(_discard_first_and_last_sample(_discard_first_zeroes(pps))),
                _mean(_discard_first_and_last_sample(_discard_first_zeroes(bps))),
            )
        return throughput

    def check_testpmd_is_running(
        self, tries: int = 10, want_dead: bool = False
    ) -> bool:
        command = self.node.get_pure_path(self.command).name
        pids: List[str] = []

        def _condition() -> bool:
            nonlocal pids
            pids = self.node.tools[Pidof].get_pids(command, sudo=True)
            return (len(pids) == 0) if want_dead else (len(pids) > 0)

        try:
            check_till_timeout(
                _condition,
                f"testpmd state wait timed out (want_dead={want_dead})",
                timeout=tries,
                interval=1,
            )
        except LisaTimeoutException:
            pass

        return len(pids) > 0

    def kill_previous_testpmd_command(self) -> None:
        # kill testpmd early
        command_name = self.node.get_pure_path(self.command).name

        # try SIGINT first to get a clean termination with stats
        self.node.tools[Kill].by_name(
            command_name, signum=SIGINT, ignore_not_exist=True
        )
        # check if testpmd is running, retry a few times to let it terminate
        # gracefully
        if self.check_testpmd_is_running(tries=10, want_dead=True):
            # attempt to SIGKILL instead of SIGINT
            # doesn't give us the same exit data about send/recv/drop stats
            self.node.log.debug(
                "Testpmd did not respond to SIGINT, attempting SIGKILL."
            )
            self.node.tools[Kill].by_name(command_name, ignore_not_exist=True)

            if not self.check_testpmd_is_running(tries=10, want_dead=True):
                return

            self.node.log.debug(
                "Testpmd is not responding to signals, "
                "attempt network connection reset."
            )

            # reset node connections (quicker and less risky than netvsc reset)
            self.node.close()
            if not self.check_testpmd_is_running():
                return

            self.node.log.debug(
                "Testpmd is not responding to signals, " "attempt reload of hv_netvsc."
            )
            # if this somehow didn't kill it, reset netvsc
            self.node.tools[Modprobe].reload("hv_netvsc")
            if self.check_testpmd_is_running():
                raise LisaException(
                    self._error_message("Testpmd has hung, killing the test.")
                )
            else:
                self.node.log.debug(
                    "Testpmd killed with hv_netvsc reload. "
                    "Proceeding with processing test run results."
                )

    def _check_for_shutdown_statistics(self, result: ExecutableResult) -> None:
        # The drop and total counters only appear in the forward statistics
        # testpmd prints while shutting down cleanly. If they are missing,
        # testpmd died before finishing its cleanup.
        if re.search(self._testpmd_output_regex[self._tx_drop_key], result.stdout):
            return
        exit_code = result.exit_code
        if exit_code == 128 + SIGINT:
            reason = (
                "testpmd was terminated by SIGINT before it finished "
                "shutting down. testpmd resets SIGINT to the default action "
                "after the first signal, so a second SIGINT (ex. from "
                "'timeout' without --foreground, or an extra kill) during "
                "shutdown kills it before the final statistics are printed."
            )
        elif exit_code == 137:
            reason = (
                "testpmd was SIGKILLed (likely by timeout --kill-after or "
                "kill_previous_testpmd_command) because it did not exit "
                "after SIGINT; testpmd may be hung in port stop/close."
            )
        elif exit_code is not None and exit_code > 128:
            reason = (
                f"testpmd was terminated by signal {exit_code - 128} "
                "before printing its final statistics."
            )
        else:
            reason = (
                "testpmd exited without printing the final 'Accumulated "
                "forward statistics' block."
            )
        tail = "\n".join(result.stdout.splitlines()[-10:])
        raise LisaException(
            self._error_message(
                "testpmd output is missing shutdown statistics "
                f"(TX-dropped/RX-dropped), exit code: {exit_code}. {reason} "
                f"Last lines of output:\n{tail}"
            )
        )

    def get_data_from_testpmd_output(
        self,
        search_key_constant: str,
        testpmd_output: str,
        discard_first_and_last: bool = True,
    ) -> List[int]:
        # Find all data in the output that matches
        # Apply a list of filters to the data
        # return a single output from a final filter function
        assert_that(testpmd_output).described_as(
            self._error_message("Could not find output from last testpmd run.")
        ).is_not_equal_to("")
        matches = re.findall(
            self._testpmd_output_regex[search_key_constant], testpmd_output
        )
        assert_that(matches).described_as(
            self._error_message(
                "Could not locate any matches for search key "
                f"{self._testpmd_output_regex[search_key_constant]} "
                "in the test output."
            )
        )
        data_as_integers = list(map(int, matches))
        assert_that(data_as_integers).described_as(
            self._error_message(
                f"Could not find any data in testpmd output"
                f" for key {search_key_constant}"
            )
        ).is_not_empty()
        data_as_integers = _discard_first_zeroes(data_as_integers)
        if discard_first_and_last:
            data_as_integers = _discard_first_and_last_sample(data_as_integers)
        assert_that(data_as_integers).described_as(
            self._error_message(
                f"Could not find any data in testpmd output"
                f" for key {search_key_constant}."
            )
        ).is_not_empty()
        return data_as_integers

    def populate_performance_data(self) -> None:
        self.rx_pps_data = self.get_data_from_testpmd_output(
            self._rx_pps_key, self._last_run_output
        )
        self.tx_pps_data = self.get_data_from_testpmd_output(
            self._tx_pps_key, self._last_run_output
        )
        # The last counter match is the final shutdown total: the only port's
        # statistics, or the accumulated statistics for multiple ports.
        self.tx_packet_drops = self.get_data_from_testpmd_output(
            self._tx_drop_key, self._last_run_output, discard_first_and_last=False
        )[-1]
        self.rx_packet_drops = self.get_data_from_testpmd_output(
            self._rx_drop_key, self._last_run_output, discard_first_and_last=False
        )[-1]
        self.tx_total_packets = self.get_data_from_testpmd_output(
            self._tx_total_key, self._last_run_output, discard_first_and_last=False
        )[-1]
        self.rx_total_packets = self.get_data_from_testpmd_output(
            self._rx_total_key, self._last_run_output, discard_first_and_last=False
        )[-1]
        if self.has_dpdk_version() and self.get_dpdk_version() > "21.11.0":
            self.tx_bps_data = self.get_data_from_testpmd_output(
                self._tx_bps_key, self._last_run_output
            )
            self.rx_bps_data = self.get_data_from_testpmd_output(
                self._rx_bps_key, self._last_run_output
            )

    def get_mean_rx_pps(self) -> int:
        self._check_pps_data("RX")
        return _mean(self.rx_pps_data)

    def get_mean_tx_pps(self) -> int:
        self._check_pps_data("TX")
        return _mean(self.tx_pps_data)

    def get_max_rx_pps(self) -> int:
        self._check_pps_data("RX")
        return max(self.rx_pps_data)

    def get_max_tx_pps(self) -> int:
        self._check_pps_data("TX")
        return max(self.tx_pps_data)

    def get_min_rx_pps(self) -> int:
        self._check_pps_data("RX")
        return min(self.rx_pps_data)

    def get_min_tx_pps(self) -> int:
        self._check_pps_data("TX")
        return min(self.tx_pps_data)

    def check_tx_packet_drops(self, should_assert: bool = True) -> None:
        if self.tx_total_packets == 0:
            raise AssertionError(
                self._error_message(
                    "Test bug: tx packet data was 0, " "could not check dropped packets"
                )
            )
        # TX-packets excludes drops; testpmd's TX-total is packets + dropped.
        self.packet_drop_rate = self.tx_packet_drops / (
            self.tx_total_packets + self.tx_packet_drops
        )
        if should_assert:
            assert_that(self.packet_drop_rate).described_as(
                self._error_message("More than 33% of the tx packets were dropped!")
            ).is_close_to(0, 0.33)
        elif self.packet_drop_rate > 0.33:
            self.node.log.warning(
                self._error_message("More than 33% of the tx packets were dropped!")
            )

    def check_rx_packet_drops(self, should_assert: bool = True) -> None:
        if self.rx_total_packets == 0:
            raise AssertionError(
                self._error_message(
                    "Test bug: rx packet data was 0 " "could not check dropped packets."
                )
            )
        # RX-packets excludes drops; testpmd's RX-total is packets + dropped.
        self.packet_drop_rate = self.rx_packet_drops / (
            self.rx_total_packets + self.rx_packet_drops
        )
        if should_assert:
            assert_that(self.packet_drop_rate).described_as(
                self._error_message(
                    "More than 1% of the received packets were dropped!"
                )
            ).is_close_to(0, 0.01)
        elif self.packet_drop_rate > 0.01:
            self.node.log.warning(
                self._error_message(
                    "More than 1% of the received packets were dropped!"
                )
            )

    def get_mean_tx_pps_sriov_hotplug(self) -> Tuple[int, int, int]:
        return self._get_pps_sriov_hotplug(self._tx_pps_key)

    def get_mean_rx_pps_sriov_hotplug(self) -> Tuple[int, int, int]:
        return self._get_pps_sriov_hotplug(self._rx_pps_key)

    def get_example_app_path(self, app_name: str) -> PurePath:
        source_path = self.node.get_pure_path(
            f"/usr/local/share/dpdk/examples/{app_name}"
        )
        shell = self.node.shell
        assert_that(shell.exists(source_path)).described_as(
            self._error_message(
                "dpdk examples path does not exist, "
                f"cannot use requested dpdk example: {app_name}"
            )
        ).is_true()
        # if the application has not been built;
        # check if there is a build directory and build the application
        # (if necessary)
        if not shell.exists(source_path.joinpath("build")):
            self.node.tools[Make].make("static", cwd=source_path, sudo=True)
        return source_path.joinpath(f"build/{source_path.name}")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._dpdk_source = kwargs.pop("dpdk_source", PACKAGE_MANAGER_SOURCE)
        self._dpdk_branch = kwargs.pop("dpdk_branch", "main")
        self._sample_apps_to_build = kwargs.pop("sample_apps", [])
        self._dpdk_version_info = VersionInfo(0, 0)
        self._testpmd_install_path: str = ""
        self._expected_install_path = ""
        self._determine_network_hardware()
        if self.use_package_manager_install():
            self.installer: Installer = DpdkPackageManagerInstall(
                self.node, DPDK_PACKAGE_MANAGER_PACKAGES
            )
        # if not package manager, choose source installation
        else:
            self._dpdk_repo_path_name = "dpdk"
            self._expected_install_path = self._source_build_dest_dir

            work_path = self.node.get_working_path_with_required_space(5)
            self.current_work_path = self.node.get_pure_path(work_path)
            self.dpdk_path = self.node.get_pure_path(work_path).joinpath(
                self._dpdk_repo_path_name
            )
            if is_url_for_git_repo(self._dpdk_source):
                downloader: Downloader = DpdkGitDownloader(
                    node=self.node,
                    git_repo=self._dpdk_source,
                    git_ref=self._dpdk_branch,
                )

            elif is_url_for_tarball(self._dpdk_source):
                downloader = TarDownloader(node=self.node, tar_url=self._dpdk_source)
            else:
                raise LisaException(
                    self._error_message(
                        "URL provided for dpdk source did not validate as "
                        f"a tarball or git repo. Found {self._dpdk_source} "
                        " Expected https://___/___.git "
                        "or /path/to/tar.tar[.gz] or "
                        "https://__/__.tar[.gz]"
                    )
                )
            self.installer = DpdkSourceInstall(
                node=self.node,
                os_dependencies=DPDK_SOURCE_INSTALL_PACKAGES,
                downloader=downloader,
            )
        # if dpdk is already installed, find the binary and check the version
        if self.find_testpmd_binary(assert_on_fail=False):
            pkgconfig = self.node.tools[Pkgconfig]
            if pkgconfig.package_info_exists(self._dpdk_lib_name):
                self._dpdk_version_info = pkgconfig.get_package_version(
                    self._dpdk_lib_name
                )

    def set_instance_id(self, instance_id: str) -> None:
        self._instance_id = instance_id

    def _error_message(self, message: str) -> str:
        return f"[{self._instance_id}] {message}"

    def _determine_network_hardware(self) -> None:
        lspci = self.node.tools[Lspci]
        device_list = lspci.get_devices_by_type(DEVICE_TYPE_SRIOV)
        self.is_connect_x3 = any(
            ["ConnectX-3" in dev.device_info for dev in device_list]
        )
        self.is_mana = any(["Microsoft" in dev.vendor for dev in device_list])

    def _check_data_exists(self, rx_or_tx: str, data_type: str = "pps") -> None:
        data_attr_name = f"{rx_or_tx.lower()}_{data_type}_data"
        assert_that(hasattr(self, data_attr_name)).described_as(
            self._error_message(
                f"{data_type} data ({rx_or_tx}) did "
                "not exist for testpmd object. "
                "This indicates either testpmd did not run or the suite is "
                "missing an assert. Contact the test maintainer."
            )
        ).is_true()

    def _check_pps_data(self, rx_or_tx: str) -> None:
        self._check_data_exists(rx_or_tx)
        data_set: List[int] = []
        if rx_or_tx == "RX":
            data_set = self.rx_pps_data
        elif rx_or_tx == "TX":
            data_set = self.tx_pps_data
        else:
            fail(
                self._error_message(
                    "Identifier passed to _check_pps_data was not recognized, "
                    f"must be RX or TX. Found {rx_or_tx}"
                )
            )

        assert_that(any(data_set)).described_as(
            self._error_message(
                f"any({str(data_set)}) resolved to false. Test data was "
                "empty or all zeroes for "
                f"dpdktestpmd.{rx_or_tx.lower()}_pps_data."
            )
        ).is_true()

    def check_bps_data(self, rx_or_tx: str) -> int:
        self._check_data_exists(rx_or_tx, "bps")
        data_set: List[int] = []
        if rx_or_tx == "RX":
            data_set = self.rx_bps_data
        elif rx_or_tx == "TX":
            data_set = self.tx_bps_data
        else:
            fail(
                self._error_message(
                    "Identifier passed to _check_pps_data was not recognized, "
                    f"must be RX or TX. Found {rx_or_tx}"
                )
            )

        assert_that(any(data_set)).described_as(
            self._error_message(
                f"any({str(data_set)}) resolved to false. Test data was "
                "empty or all zeroes for "
                f"dpdktestpmd.{rx_or_tx.lower()}_bps_data."
            )
        ).is_true()

        # bits -> gigabits N>>30
        gbps = max(data_set) >> 30
        self._log.info(f"Found {rx_or_tx} Gbps: {gbps}")
        return gbps

    def _install(self) -> bool:
        self._testpmd_output_after_reenable = ""
        self._testpmd_output_before_hotplug = ""
        self._testpmd_output_during_hotplug = ""
        self._last_run_output = ""
        node = self.node
        if not isinstance(node.os, (Debian, Fedora, Suse)):
            return False
        if isinstance(node.os, Ubuntu) and node.os.information.codename == "bionic":
            # bionic needs to update to latest first
            node.os.update_packages("")
        if self.is_mana and not (
            isinstance(node.os, Ubuntu) or isinstance(node.os, Fedora)
        ):
            raise SkippedException("MANA DPDK test is not supported on this OS")

        self.installer.do_installation()
        self._dpdk_version_info = self.installer.get_installed_version()
        self._load_drivers_for_dpdk()
        self.find_testpmd_binary(check_path=self._expected_install_path)
        return True

    def _load_drivers_for_dpdk(self) -> None:
        self.node.log.info("Loading drivers for infiniband, rdma, and mellanox hw...")
        if self.is_connect_x3:
            network_drivers = ["mlx4_core", "mlx4_ib"]
        elif self.is_mana:
            network_drivers = []
            mana_builtin = self.node.tools[KernelConfig].is_built_in(
                "CONFIG_MICROSOFT_MANA"
            )
            if not mana_builtin:
                network_drivers += ["mana"]
            mana_ib_builtin = self.node.tools[KernelConfig].is_built_in(
                "CONFIG_MANA_INFINIBAND"
            )
            if not mana_ib_builtin:
                network_drivers.append("mana_ib")
        else:
            network_drivers = ["mlx5_core", "mlx5_ib"]
        modprobe = self.node.tools[Modprobe]
        if isinstance(self.node.os, (Ubuntu, Suse)):
            # Ubuntu shouldn't need any special casing, skip to loading rdma/ib
            pass
        elif isinstance(self.node.os, Debian):
            # NOTE: debian buster doesn't include rdma and ib drivers
            # on 5.4 specifically for linux-image-cloud:
            # https://bugs.debian.org/cgi-bin/bugreport.cgi?bug=1012639
            # for backports on this release we should update the kernel to
            # latest
            kernel_info = self.node.os.get_kernel_information(force_run=True)
            # update to at least 5.10 (known good for buster
            # linux-image-cloud-(arch))
            if (
                self.node.os.information.codename == "buster"
                and kernel_info.version <= "5.10.0"
            ):
                self.node.log.debug(
                    "Debian (buster) kernel version "
                    f"found: {str(kernel_info.version)} "
                    "Updating linux-image-cloud to most recent kernel."
                )
                # grab the linux-image package name from kernel version
                # metadata
                linux_image_package = "linux-image-cloud-[a-zA-Z0-9]*"
                self.node.os.install_packages([linux_image_package])
                self.node.reboot()
        elif isinstance(self.node.os, Fedora):
            if not self.is_connect_x3:
                if network_drivers:
                    self.node.execute(
                        (
                            "dracut --add-drivers "
                            f"'{' '.join(network_drivers)} ib_uverbs' -f"
                        ),
                        expected_exit_code=0,
                        expected_exit_code_failure_message=(
                            "Issue loading mlx and ib_uverb " "drivers into ramdisk."
                        ),
                        sudo=True,
                    )
        else:
            raise UnsupportedDistroException(self.node.os)
        if self.is_mana:
            # MANA has less special casing required (for now anyway)
            rdma_drivers = ["ib_uverbs"]
        else:
            rdma_drivers = ["ib_core", "ib_uverbs", "rdma_ucm"]

            # some versions of dpdk require these two, some don't.
            # some systems have them, some don't. Load if they're there.
            for module in ["ib_ipoib", "ib_umad"]:
                if modprobe.module_exists(module):
                    rdma_drivers.append(module)

        modprobe.load(rdma_drivers)
        if network_drivers:
            modprobe.load(network_drivers)

    def find_testpmd_binary(
        self, check_path: str = "", assert_on_fail: bool = True
    ) -> bool:
        node = self.node
        if self._testpmd_install_path:
            return True
        for bin_name in ["dpdk-testpmd", "testpmd"]:
            if check_path:
                bin_path = PurePosixPath(check_path).joinpath(bin_name)
                bin_name = str(bin_path)
            result = node.execute(f"which {bin_name}")
            if result.exit_code == 0:
                self._testpmd_install_path = result.stdout.strip()
                break
        found_path = PurePosixPath(self._testpmd_install_path)
        path_check = bool(self._testpmd_install_path) and node.shell.exists(found_path)
        if assert_on_fail and not path_check:
            fail(
                self._error_message(
                    "Could not locate testpmd binary after installation!"
                )
            )
        elif not path_check:
            self._testpmd_install_path = ""
        return path_check

    def _split_testpmd_output(self) -> None:
        search_str = "Port 0: device removal event"

        device_removal_index = self._last_run_output.find(search_str)
        assert_that(device_removal_index).described_as(
            self._error_message(
                "Could not locate SRIOV hotplug event in testpmd output"
            )
        ).is_not_equal_to(-1)

        self._testpmd_output_before_hotplug = self._last_run_output[
            :device_removal_index
        ]
        after_hotplug = self._last_run_output[device_removal_index:]
        # Identify the device add event using the hotplug search regexes
        for pattern in self._hotplug_search_regexes:
            hotplug_match = pattern.finditer(after_hotplug)
            matches_list = list(hotplug_match)
            if not list(matches_list):
                command_dumped = "timeout: the monitored command dumped core"
                if command_dumped in self._last_run_output:
                    raise LisaException(
                        self._error_message("Testpmd crashed after device removal.")
                    )

        # pick the last match

        if len(matches_list) > 0:
            last_match = matches_list[-1]
        else:
            raise LisaException(
                self._error_message(
                    "Found no vf hotplug events in testpmd output. "
                    "Check output to verify if PPS "
                    "drop occurred and port removal "
                    "event message matches the expected forms."
                )
            )

        self.node.log.info(f"Identified hotplug event: {last_match.group(0)}")

        before_reenable = after_hotplug[: last_match.start()]
        match_end = last_match.end()
        after_reenable = after_hotplug[match_end:]
        self._testpmd_output_during_hotplug = before_reenable
        self._testpmd_output_after_reenable = after_reenable

    def _get_pps_sriov_hotplug(
        self,
        key_constant: str,
    ) -> Tuple[int, int, int]:
        if not all(
            [
                self._testpmd_output_during_hotplug,
                self._testpmd_output_after_reenable,
                self._testpmd_output_before_hotplug,
            ]
        ):
            self._split_testpmd_output()

        before_hotplug = self.get_data_from_testpmd_output(
            key_constant,
            self._testpmd_output_before_hotplug,
        )
        during_hotplug = self.get_data_from_testpmd_output(
            key_constant,
            self._testpmd_output_during_hotplug,
        )
        after_reenable = self.get_data_from_testpmd_output(
            key_constant,
            self._testpmd_output_after_reenable,
        )
        before, during, after = map(
            _mean, [before_hotplug, during_hotplug, after_reenable]
        )
        return before, during, after


# filter functions for processing testpmd data
def _discard_first_zeroes(data: List[int]) -> List[int]:
    # NOTE: we occasionally get a 0 for the first pps result sample,
    # it's annoying to factor it into the average when
    # there are only like 10 samples so discard any
    # leading 0's if they're present.

    for i in range(len(data)):
        if data[i] != 0:
            return data[i:]

    # leave list as-is if data is all zeroes
    return data


def _discard_first_and_last_sample(data: List[int]) -> List[int]:
    # NOTE: first and last sample can be unreliable after switch messages
    # We're sampling for an order-of-magnitude difference so it
    # can mess up the average since we're using an unweighted mean

    # discard first and last sample so long as there are enough to
    # practically, we expect there to be > 20 unless hotplug
    # performance is hugely improved in the cloud
    if len(data) < 3:
        return data
    else:
        return data[1:-1]


def _mean(data: List[int]) -> int:
    return 0 if len(data) == 0 else (sum(data) // len(data))


def _check_for_dpdk_build_errors(result: ExecutableResult) -> None:
    # check for common build errors and raise specific error messages for them
    errors = [
        # build unexpectedly ran out of space
        "final link failed: No space left on device",
        # elftools module not found (new OS version or package name change)
        "Exception: elftools module not found",
    ]
    if result.exit_code == 0:
        return
    # check for known common issues
    for error in errors:
        if error in result.stdout:
            fail(f"DPDK source build issue: {error}")
    # otherwise, raise a generic error asking for triage
    fail(
        "ninja build for dpdk failed. check build spew for missing headers "
        "or dependencies. Also check that this ninja version requirement "
        "has not changed for dpdk."
    )
