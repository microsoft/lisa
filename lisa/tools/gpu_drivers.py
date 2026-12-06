# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import re
from enum import Enum
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, List, Optional, Type

from lisa.base_tools import Sed, Uname, Wget
from lisa.executable import Tool
from lisa.operating_system import (
    CBLMariner,
    CpuArchitecture,
    Debian,
    Oracle,
    Posix,
    Redhat,
    Ubuntu,
)

# Import tools directly from their modules to avoid circular import.
# lisa.tools.__init__.py imports from this file (gpu_drivers.py), so we cannot
# import from lisa.tools package directly. Instead, import from individual modules.
from lisa.tools.df import Df
from lisa.tools.echo import Echo
from lisa.tools.gpu_smi import GpuSmi
from lisa.tools.lspci import VENDOR_ID_NVIDIA, Lspci, PciDevice
from lisa.tools.mkdir import Mkdir
from lisa.tools.mokutil import Mokutil
from lisa.tools.usermod import Usermod
from lisa.tools.whoami import Whoami
from lisa.util import BaseClassMixin, LisaException, SkippedException
from lisa.util.subclasses import Factory

if TYPE_CHECKING:
    from lisa.node import Node


class ComputeSDK(str, Enum):
    GRID = "GRID"
    CUDA = "CUDA"
    AMD = "AMD"


class GpuDriver(Tool, BaseClassMixin):
    """
    Virtual tool that wraps GPU-specific driver installation and management.

    This class uses a factory pattern to create the appropriate driver
    instance based on ComputeSDK type.

    Example usage:
        # Create AMD GPU driver
        gpu_driver = node.tools.create(
            GpuDriver,
            compute_sdk=ComputeSDK.AMD
        )
    """

    _smi_class: Type[GpuSmi]

    @property
    def command(self) -> str:
        return "echo"

    @classmethod
    def create(
        cls,
        node: Any,
        *args: Any,
        **kwargs: Any,
    ) -> "GpuDriver":
        """
        Create a GpuDriver instance with the specified ComputeSDK type.
        """
        compute_sdk: Optional[str] = kwargs.pop("compute_sdk", None)

        assert compute_sdk is not None, (
            "compute_sdk parameter is required when creating GpuDriver. "
            "Use node.tools.create(GpuDriver, compute_sdk=ComputeSDK.AMD) "
            "or similar."
        )

        assert compute_sdk in list(ComputeSDK), (
            f"Invalid compute_sdk value: {compute_sdk}. "
            f"Must be one of {list(ComputeSDK)}"
        )

        gpu_driver_factory = Factory[GpuDriver](GpuDriver)

        driver = gpu_driver_factory.create_by_type_name(
            compute_sdk, node=node, **kwargs
        )
        assert isinstance(driver, GpuDriver)
        return driver

    @classmethod
    def type_name(cls) -> str:
        """
        Return the type name for factory registration.
        Must be overridden by subclasses to return the ComputeSDK value.
        """
        raise NotImplementedError(
            f"{cls.__name__} must implement type_name() to return ComputeSDK value"
        )

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._smi_class = self.__class__.smi()

    def get_gpu_count(self) -> int:
        """
        Get GPU count using the appropriate monitoring tool.
        """
        smi_tool: GpuSmi = self.node.tools[self._smi_class]
        return smi_tool.get_gpu_count()

    @classmethod
    def smi(cls) -> Type[GpuSmi]:
        """Return the smi tool class for this driver"""
        raise NotImplementedError

    def get_version(self) -> str:
        """Get the currently installed driver version"""
        result = self.node.execute(f"{self.command} --version", shell=True, sudo=True)
        return result.stdout.strip()

    def _install_dependencies(self) -> None:
        """
        Install all required dependencies for driver installation.
        Override this method in subclasses to install driver-specific dependencies.
        """
        pass

    def _install(self) -> bool:
        """
        Main installation workflow.
        1. Install dependencies
        2. Install driver (implemented by subclass)
        3. Reboot
        4. Verify installation
        """
        compute_sdk = self.__class__.type_name()
        self._log.info(f"Starting {compute_sdk} driver installation")

        self._install_dependencies()
        self._install_driver()
        self._log.info(f"{compute_sdk} driver installation completed successfully")

        from lisa.tools.reboot import Reboot

        reboot_tool = self.node.tools[Reboot]
        reboot_tool.reboot()

        version = self.get_version()
        self._log.info(f"Installed {compute_sdk} driver \n {version}")

        return True

    def _install_driver(self) -> None:
        """
        Install the actual GPU driver.
        Must be implemented by subclass to handle driver-specific installation.
        """
        raise NotImplementedError


class NvidiaGridDriver(GpuDriver):
    """
    NVIDIA GRID driver installer for GPU-enabled VMs.

    GRID drivers are typically used for graphics and visualization workloads
    on VMs with Tesla M60, Tesla T4, or similar GPUs.

    Reference:
    https://learn.microsoft.com/en-us/azure/virtual-machines/linux/n-series-driver-setup#nvidia-grid-drivers
    """

    DEFAULT_GRID_DRIVER_URL = "https://go.microsoft.com/fwlink/?linkid=874272"

    # GRID driver is only supported on specific OS versions
    _SUPPORTED_DISTROS = {
        Redhat: ["7.9.0", "8.6.0", "8.8.0", "9.0.0", "9.2.0"],
        Ubuntu: ["20.4.0", "22.4.0"],
    }

    @classmethod
    def type_name(cls) -> str:
        return ComputeSDK.GRID

    @classmethod
    def smi(cls) -> Type[GpuSmi]:
        from lisa.tools.gpu_smi import NvidiaSmi

        return NvidiaSmi

    @property
    def command(self) -> str:
        return "nvidia-smi"

    @property
    def can_install(self) -> bool:
        """GRID drivers have limited OS support"""
        version = str(self.node.os.information.version)

        if isinstance(self.node.os, Redhat):
            return version in self._SUPPORTED_DISTROS[Redhat]
        elif isinstance(self.node.os, Ubuntu):
            return version in self._SUPPORTED_DISTROS[Ubuntu]

        return False

    def _install_dependencies(self) -> None:
        """Install NVIDIA GRID driver dependencies"""
        kernel_ver = self.node.tools[Uname].get_linux_information().kernel_version_raw

        # Determine dependencies based on OS type
        dependencies: List[str] = []

        # Oracle Linux with UEK kernel has different requirements
        if isinstance(self.node.os, Oracle) and "uek" in kernel_ver:
            dependencies = [
                "kernel-uek-devel-$(uname -r)",
                "mesa-libGL",
                "mesa-libEGL",
                "libglvnd-devel",
                "dkms",
            ]
        # RedHat family dependencies
        elif isinstance(self.node.os, Redhat):
            dependencies = [
                "kernel-devel-$(uname -r)",
                "kernel-headers-$(uname -r)",
                "mesa-libGL",
                "mesa-libEGL",
                "libglvnd-devel",
                "dkms",
            ]
        # Ubuntu dependencies
        elif isinstance(self.node.os, Ubuntu):
            dependencies = [
                "build-essential",
                "libelf-dev",
                "linux-tools-$(uname -r)",
                "linux-cloud-tools-$(uname -r)",
            ]

        if not dependencies:
            return

        compute_sdk = self.__class__.type_name()
        self._log.debug(f"Installing {compute_sdk} dependencies: {dependencies}")

        assert isinstance(
            self.node.os, Posix
        ), "GPU driver installation is only implemented for POSIX systems"

        # Install EPEL for RedHat family if needed
        if isinstance(self.node.os, Redhat):
            self.node.os.install_epel()

        self.node.os.install_packages(dependencies, signed=False)

    def _install_driver(self, driver_url: Optional[str] = None) -> None:
        """Download and install NVIDIA GRID driver"""
        if not driver_url:
            driver_url = self.DEFAULT_GRID_DRIVER_URL

        self._log.debug(f"Downloading GRID driver from {driver_url}")

        wget_tool = self.node.tools[Wget]
        grid_file_path = wget_tool.get(
            driver_url,
            str(self.node.working_path),
            "NVIDIA-Linux-x86_64-grid.run",
            executable=True,
        )

        result = self.node.execute(
            f"{grid_file_path} --no-nouveau-check --silent --no-cc-version-check",
            sudo=True,
            timeout=600,  # Installation can take time
        )

        result.assert_exit_code(
            0,
            f"Failed to install GRID driver! "
            f"exit-code: {result.exit_code} stderr: {result.stderr}",
        )

        self._log.info("Successfully installed NVIDIA GRID driver")


class NvidiaCudaDriver(GpuDriver):
    """
    NVIDIA CUDA driver installer for GPU compute workloads.

    CUDA drivers are used for general purpose GPU computing on Tesla GPUs
    (K80, P100, V100, P40, etc.).

    Debian/Ubuntu repository installations lock Pascal and Volta GPUs to R580,
    their final supported driver branch. Newer GPUs use the current driver
    metapackage. Ubuntu Secure Boot installations use hardware-compatible
    signed modules for the running kernel instead.
    On non-Secure-Boot Ubuntu 24.04 x86_64 T4 guests with Azure 7.0 headers,
    use NVIDIA's pinned open-module installer to avoid the R615 CXL build failure.

    Reference:
    https://learn.microsoft.com/en-us/azure/virtual-machines/linux/n-series-driver-setup#nvidia-cuda-drivers
    """

    DEFAULT_CUDA_VERSION = "10.1.243-1"
    DEFAULT_CUDA_PACKAGE = "cuda-drivers"
    _T4_DRIVER_VERSION = "620.85.02"
    _T4_DRIVER_SHA256 = (
        "7e4d8a1e690ca3d4b9bd5650d19450b864ef970eb4d0a8b3a74dfcb84395e534"
    )
    NVIDIA_CUDA_REPO_BASE_URL = (
        "https://developer.download.nvidia.com/compute/cuda/repos"
    )

    # PCI device ID blocks of NVIDIA Pascal (GP100, GP10x) and Volta (GV100) GPUs.
    # Device IDs are used because the lspci name database may not know the device.
    # The next block, 0x1E00 and above, starts with Turing, which current drivers
    # support.
    _LEGACY_GPU_DEVICE_ID_RANGES = (
        (0x15C0, 0x15FF),
        (0x1720, 0x172F),
        (0x1B00, 0x1DFF),
    )

    @classmethod
    def type_name(cls) -> str:
        return ComputeSDK.CUDA

    @classmethod
    def smi(cls) -> Type[GpuSmi]:
        from lisa.tools.gpu_smi import NvidiaSmi

        return NvidiaSmi

    @property
    def command(self) -> str:
        return "nvidia-smi"

    def _check_exists(self) -> bool:
        if not super()._check_exists():
            return False

        if self.requires_standalone_driver(self.node):
            self._verify_t4_driver()
            return True

        # A failed extension installation can leave only the userspace tools.
        result = self.run("-L", sudo=True, force_run=True)
        if result.exit_code == 0 and result.stdout.strip():
            return True

        self._log.info(
            "NVIDIA CUDA driver is not usable; attempting driver installation. "
            f"nvidia-smi -L exit code: {result.exit_code}, "
            f"stdout: {result.stdout}, stderr: {result.stderr}"
        )
        return False

    @staticmethod
    def requires_standalone_driver(node: "Node") -> bool:
        if not isinstance(node.os, Ubuntu) or node.os.information.release != "24.04":
            return False
        kernel = node.tools[Uname].get_linux_information()
        if kernel.hardware_platform != "x86_64" or not re.fullmatch(
            r"7\.0\.0-\d+-azure", kernel.kernel_version_raw
        ):
            return False
        devices = [
            d
            for d in node.tools[Lspci].get_gpu_devices(force_run=True)
            if d.vendor != "Microsoft Corporation"
        ]
        return (
            bool(devices)
            and all(
                (d.vendor_id.lower(), d.device_id.lower()) == (VENDOR_ID_NVIDIA, "1eb8")
                for d in devices
            )
            and not node.tools[Mokutil].is_secure_boot_enabled()
        )

    def _verify_t4_driver(self) -> str:
        result = self.node.execute(
            "nvidia-smi --query-gpu=driver_version --format=csv,noheader",
            expected_exit_code=0,
        )
        if set(result.stdout.splitlines()) != {self._T4_DRIVER_VERSION}:
            raise LisaException(
                f"Expected NVIDIA {self._T4_DRIVER_VERSION}, found {result.stdout!r}. "
                "Use a clean image rather than mixing NVIDIA driver installations."
            )
        return self._T4_DRIVER_VERSION

    def get_version(self) -> str:
        if self.requires_standalone_driver(self.node):
            return self._verify_t4_driver()
        return super().get_version()

    @property
    def can_install(self) -> bool:
        """CUDA drivers support a wider range of OS versions"""
        os_info = self.node.os.information

        if isinstance(self.node.os, Redhat):
            return bool(os_info.version >= "7.0.0")
        elif isinstance(self.node.os, Ubuntu):
            return bool(os_info.version >= "16.4.0")
        elif isinstance(self.node.os, Debian):
            return bool(os_info.version >= "10.0.0")
        elif isinstance(self.node.os, CBLMariner):
            return bool(os_info.version >= "2.0.0")

        return False

    def _install_dependencies(self) -> None:
        """Install CUDA driver dependencies with special handling for CentOS 7"""
        kernel_ver = self.node.tools[Uname].get_linux_information().kernel_version_raw

        # Determine dependencies based on OS type
        dependencies: List[str] = []

        # Oracle Linux with UEK kernel
        if isinstance(self.node.os, Oracle) and "uek" in kernel_ver:
            dependencies = [
                "kernel-uek-devel-$(uname -r)",
                "mesa-libGL",
                "mesa-libEGL",
                "libglvnd-devel",
                "dkms",
            ]
        # RedHat family dependencies
        elif isinstance(self.node.os, Redhat):
            dependencies = [
                "kernel-devel-$(uname -r)",
                "kernel-headers-$(uname -r)",
                "mesa-libGL",
                "mesa-libEGL",
                "libglvnd-devel",
                "dkms",
            ]
            # CentOS/RHEL 7 needs additional package
            release = self.node.os.information.release.split(".")[0]
            if release == "7":
                dependencies.append("nvidia-driver-latest-dkms")
        # Ubuntu dependencies
        elif isinstance(self.node.os, Ubuntu):
            dependencies = [
                "build-essential",
                "libelf-dev",
                "linux-tools-$(uname -r)",
                "linux-cloud-tools-$(uname -r)",
            ]
        elif isinstance(self.node.os, Debian):
            dependencies = [
                "build-essential",
                "libelf-dev",
                "linux-headers-$(uname -r)",
            ]
        # CBL-Mariner dependencies
        elif isinstance(self.node.os, CBLMariner):
            if self.node.os.information.version >= "4.0.0":
                # build-essential not available on Azure Linux 4.0
                dependencies = [
                    "kernel-headers",
                    "binutils",
                    "glibc-devel",
                    "gcc",
                    "make",
                    "kernel-devel",
                ]
            else:
                dependencies = ["build-essential", "binutils", "kernel-devel"]

        if not dependencies:
            return

        compute_sdk = self.__class__.type_name()
        self._log.debug(f"Installing {compute_sdk} dependencies: {dependencies}")

        assert isinstance(
            self.node.os, Posix
        ), "GPU driver installation is only implemented for POSIX systems"

        # Install EPEL for RedHat family if needed
        if isinstance(self.node.os, Redhat):
            self.node.os.install_epel()

        self.node.os.install_packages(dependencies, signed=False)

        # Special handling for CentOS 7: install vulkan-filesystem
        if isinstance(self.node.os, Redhat):
            release = self.node.os.information.release.split(".")[0]
            if release == "7":
                assert isinstance(self.node.os, Posix)
                self._log.debug("Installing vulkan-filesystem for CentOS 7")
                package_url = (
                    "https://vault.centos.org/centos/7/os/x86_64/Packages/"
                    "vulkan-filesystem-1.1.97.0-1.el7.noarch.rpm"
                )
                self.node.os.install_package_from_url(package_url, signed=False)

    def _install_driver(self) -> None:
        """Install CUDA driver based on OS"""
        if isinstance(self.node.os, Redhat):
            self._install_cuda_redhat()
        elif isinstance(self.node.os, Ubuntu):
            self._install_cuda_ubuntu()
        elif isinstance(self.node.os, Debian):
            self._install_cuda_debian()
        elif isinstance(self.node.os, CBLMariner):
            self._install_cuda_mariner()
        else:
            raise SkippedException(
                f"CUDA installation not supported on {self.node.os.name}"
            )

    def _install_cuda_redhat(self) -> None:
        """Install CUDA driver on RedHat family distributions"""
        self._log.debug("Installing CUDA driver for RedHat")

        assert isinstance(self.node.os, Posix), "CUDA installation requires Posix OS"

        release = self.node.os.information.release.split(".")[0]

        # Add CUDA repository
        self.node.os.add_repository(
            f"{self.NVIDIA_CUDA_REPO_BASE_URL}/"
            f"rhel{release}/x86_64/cuda-rhel{release}.repo"
        )

        # Install CUDA packages
        packages = ["nvidia-driver-cuda"]
        if release == "7":
            packages.append("nvidia-driver-latest-dkms")

        self.node.os.install_packages(packages, signed=False)
        self._log.info(f"Successfully installed CUDA driver packages: {packages}")

    def _install_cuda_ubuntu(self) -> None:
        """Install CUDA driver on Ubuntu"""
        if self.node.tools[Mokutil].is_secure_boot_enabled():
            self._install_cuda_ubuntu_signed()
            return

        if self.requires_standalone_driver(self.node):
            assert isinstance(self.node.os, Ubuntu)
            self.node.os.install_packages(["linux-headers-$(uname -r)", "pahole"])
            version = self._T4_DRIVER_VERSION
            filename = f"NVIDIA-Linux-x86_64-{version}.run"
            work = self.node.working_path
            self.node.tools[Wget].get(
                f"https://download.nvidia.com/XFree86/Linux-x86_64/"
                f"{version}/{filename}",
                str(work),
                filename,
            )
            self.node.execute(
                f"echo '{self._T4_DRIVER_SHA256}  {filename}' | sha256sum --check -",
                shell=True,
                cwd=work,
                expected_exit_code=0,
            )
            self.node.execute(
                f"sh {filename} --silent --kernel-module-type=open",
                cwd=work,
                sudo=True,
                timeout=900,
                expected_exit_code=0,
                expected_exit_code_failure_message="See /var/log/nvidia-installer.log",
            )
            return

        os_info = self.node.os.information

        # NVIDIA only provides CUDA repos for LTS releases (even major version, XX.04)
        # For non-LTS releases or odd major versions, use the previous LTS release
        # e.g., 21.10 -> 20.04, 22.10 -> 22.04, 23.04 -> 22.04, 23.10 -> 22.04
        major_version = os_info.version.major
        minor_version = os_info.version.minor

        # If odd major version (e.g., 21, 23), use previous even major version
        if major_version % 2 == 1:
            major_version = major_version - 1
            release = f"{major_version}04"
            self._log.debug(
                f"Using previous LTS release {release} for CUDA repository "
                f"(original: {os_info.release}, odd major version)"
            )
        elif minor_version != 4:
            # Even major but non-LTS release (not XX.04), use corresponding LTS
            release = f"{major_version}04"
            self._log.debug(
                f"Using LTS release {release} for CUDA repository "
                f"(original: {os_info.release})"
            )
        else:
            # LTS release (even major, XX.04)
            release = f"{major_version}{minor_version:0>2}"

        # For Ubuntu 16.04, use legacy installation method
        if release == "1604":
            self._log.debug("Installing CUDA driver for Ubuntu 16.04 (legacy method)")

            assert isinstance(self.node.os, Ubuntu), "Ubuntu installation expected"

            # Install CUDA keyring from NVIDIA repository
            # https://developer.download.nvidia.com/compute/cuda/repos/ubuntu1604/x86_64/
            cuda_keyring_url = (
                f"{self.NVIDIA_CUDA_REPO_BASE_URL}/"
                f"ubuntu{release}/x86_64/cuda-keyring_1.0-1_all.deb"
            )
            self.node.os.install_package_from_url(
                cuda_keyring_url,
                package_name="cuda-keyring.deb",
                signed=False,
            )

            # Install CUDA repository package
            cuda_repo_url = (
                f"{self.NVIDIA_CUDA_REPO_BASE_URL}/"
                f"ubuntu{release}/x86_64/cuda-repo-ubuntu{release}_"
                f"{self.DEFAULT_CUDA_VERSION}_amd64.deb"
            )
            self.node.os.install_package_from_url(
                cuda_repo_url,
                package_name="cuda-drivers.deb",
                signed=False,
            )
        else:
            # Modern Ubuntu versions use the same method as Debian
            self._install_cuda_debian_based(f"ubuntu{release}")

        self._log.info("Successfully installed CUDA driver for Ubuntu")

    def _install_cuda_ubuntu_signed(self) -> None:
        assert isinstance(self.node.os, Ubuntu), "Ubuntu installation expected"

        self.node.os.install_packages("ubuntu-drivers-common")
        drivers = self.node.execute(
            "ubuntu-drivers list --gpgpu",
            sudo=True,
            expected_exit_code=0,
            expected_exit_code_failure_message="Failed to discover Ubuntu GPU drivers",
        )
        kernel = (
            self.node.tools[Uname]
            .get_linux_information(force_run=True)
            .kernel_version_raw
        )
        for line in drivers.stdout.splitlines():
            match = re.match(r"^nvidia-driver-(\d+(?:-server)?(?:-open)?)(?:,|$)", line)
            if not match:
                continue

            branch = match.group(1)
            modules = f"linux-modules-nvidia-{branch}-{kernel}"
            available = self.node.execute(
                f"apt-cache show {modules}", sudo=True, no_error_log=True
            )
            if available.exit_code != 0 or not available.stdout.strip():
                self._log.debug(
                    f"No signed modules available for {modules}: "
                    f"{available.stdout}\n{available.stderr}"
                )
                continue

            # Preserve the kernel under test and avoid building unsigned DKMS modules.
            self.node.os.install_packages(
                [
                    modules,
                    f"nvidia-headless-no-dkms-{branch}",
                    f"nvidia-utils-{branch.replace('-open', '')}",
                ]
            )
            return

        raise LisaException(
            f"No supported signed NVIDIA modules found for running kernel {kernel}; "
            f"Secure Boot must remain enabled. Driver discovery output: "
            f"{drivers.stdout}\n{drivers.stderr}"
        )

    def _install_cuda_debian(self) -> None:
        """Install CUDA driver on Debian"""
        os_info = self.node.os.information
        major_version = str(os_info.version.major)
        release = f"debian{major_version}"
        self._install_cuda_debian_based(release)
        self._log.info("Successfully installed CUDA driver for Debian")

    def _install_cuda_debian_based(self, release: str) -> None:
        """
        Shared installation method for Debian-based distributions.
        Supports both Debian and Ubuntu.
        """
        self._log.debug(f"Installing CUDA driver for {release}")

        assert isinstance(
            self.node.os, Debian
        ), "Debian-based CUDA installation requires a Debian-based OS"

        # Install CUDA public GPG key
        cuda_keyring = "cuda-keyring_1.1-1_all.deb"
        self.node.tools[Wget].get(
            f"{self.NVIDIA_CUDA_REPO_BASE_URL}/{release}/x86_64/{cuda_keyring}"
        )
        # A freshly booted VM can still hold the dpkg lock in a background job.
        self.node.os.wait_running_package_process()
        self.node.execute(
            f"dpkg -i {cuda_keyring}",
            sudo=True,
            cwd=self.node.get_working_path(),
            expected_exit_code=0,
            expected_exit_code_failure_message="Failed to install CUDA keyring",
        )

        # Add CUDA repository
        repo_entry = (
            f"deb [signed-by=/usr/share/keyrings/cuda-archive-keyring.gpg] "
            f"{self.NVIDIA_CUDA_REPO_BASE_URL}/"
            f"{release}/x86_64/ /"
        )

        # Add repository to sources.list.d
        echo = self.node.tools[Echo]
        echo.write_to_file(
            repo_entry,
            PurePosixPath(f"/etc/apt/sources.list.d/cuda-{release}.list"),
            sudo=True,
            ignore_error=False,
        )

        # Update apt cache to fetch packages from the new repository
        self.node.os.wait_running_package_process()
        self.node.execute(
            "apt-get update",
            sudo=True,
            expected_exit_code=0,
            expected_exit_code_failure_message="Failed to update CUDA repository",
        )

        devices = self.node.tools[Lspci].get_gpu_devices(force_run=True)
        if not devices:
            raise LisaException("No NVIDIA GPUs found for CUDA driver selection")

        extra_args: Optional[List[str]] = None
        if any(self._is_legacy_gpu(device) for device in devices):
            self._log.info("Locking Pascal/Volta NVIDIA GPU drivers to branch R580")
            # A versioned metapackage alone allows newer dependency branches.
            # Install NVIDIA's branch pin before resolving the driver packages.
            self.node.os.install_packages("nvidia-driver-pinning-580")
            # Repairing a partial installation of a newer driver requires the
            # downgrade directed by the pin; APT refuses it with -y otherwise.
            extra_args = ["--allow-downgrades"]

        self.node.os.install_packages(self.DEFAULT_CUDA_PACKAGE, extra_args=extra_args)

    def _is_legacy_gpu(self, device: PciDevice) -> bool:
        """Whether the GPU's last supported driver branch is R580 (Pascal, Volta)."""
        if device.vendor_id.lower() != VENDOR_ID_NVIDIA:
            return False

        if not re.fullmatch(r"[0-9a-fA-F]{4}", device.device_id):
            raise LisaException(
                f"Cannot select the CUDA driver branch: invalid PCI device ID "
                f"'{device.device_id}' for {device}"
            )

        device_id = int(device.device_id, 16)
        return any(
            low <= device_id <= high for low, high in self._LEGACY_GPU_DEVICE_ID_RANGES
        )

    def _install_cuda_mariner(self) -> None:
        """Install CUDA driver on CBL-Mariner"""
        self._log.debug("Installing CUDA driver for CBL-Mariner")

        assert isinstance(self.node.os, Posix), "CUDA installation requires Posix OS"

        hw_platform = self.node.os.get_kernel_information().hardware_platform
        if hw_platform != CpuArchitecture.X64:
            raise SkippedException("CUDA driver only supported on x64 architecture")

        major_version = self.node.os.information.version.major

        # Add Mariner NVIDIA repository
        self.node.os.add_repository(
            f"https://raw.githubusercontent.com/microsoft/CBL-Mariner/"
            f"{major_version}.0/toolkit/docs/nvidia/mariner-nvidia.repo"
        )

        # Install CUDA
        self.node.os.install_packages("cuda", signed=False)
        self._log.info(
            f"Successfully installed CUDA driver for CBL-Mariner {major_version}"
        )


class AmdGpuDriver(GpuDriver):
    """
    AMD GPU driver installer with ROCm support.

    Supported Operating Systems:
    - Ubuntu 22.04 (Jammy)
    - Ubuntu 24.04 (Noble)

    Reference:
    https://learn.microsoft.com/en-us/azure/virtual-machines/linux/azure-n-series-amd-gpu-driver-linux-installation-guide
    """

    # ROCm version to install
    ROCM_VERSION = "7.0.1"
    ROCM_BUILD = "70001"

    @classmethod
    def type_name(cls) -> str:
        return ComputeSDK.AMD

    @classmethod
    def smi(cls) -> Type[GpuSmi]:
        from lisa.tools.gpu_smi import AmdSmi

        return AmdSmi

    @property
    def command(self) -> str:
        return "amd-smi"

    def get_version(self) -> str:
        """Get the currently installed AMD driver version"""
        result = self.node.execute(f"{self.command} version", shell=True, sudo=True)
        return result.stdout.strip()

    @property
    def can_install(self) -> bool:
        """AMD ROCm drivers are supported on Ubuntu 22.04 and 24.04"""
        return isinstance(self.node.os, Ubuntu) and bool(
            self.node.os.information.version >= "22.4.0"
        )

    def _add_user_to_groups(self) -> None:
        """
        Add current user to render and video groups for GPU access.
        Required for non-root users to access AMD GPU devices.
        """
        usermod = self.node.tools[Usermod]
        username = self.node.tools[Whoami].get_username()

        # Add user to both render and video groups
        for group in ["render", "video"]:
            usermod.add_user_to_group(group=group, user=username, sudo=True)

    def _install_dependencies(self) -> None:
        """Install AMD GPU driver dependencies"""
        dependencies = [
            "linux-headers-$(uname -r)",
            "linux-modules-extra-$(uname -r)",
            "python3-setuptools",
            "python3-wheel",
        ]

        compute_sdk = self.__class__.type_name()
        self._log.debug(f"Installing {compute_sdk} dependencies: {dependencies}")

        assert isinstance(
            self.node.os, Posix
        ), "GPU driver installation is only implemented for POSIX systems"

        self.node.os.install_packages(dependencies, signed=False)

    def _install_driver(self) -> None:
        """
        Install AMD GPU (ROCm) driver on Ubuntu.
        """
        # Add user to required groups
        self._add_user_to_groups()

        # Type assertion: GPU drivers only run on Linux/Posix systems
        assert isinstance(self.node.os, Posix), "AMD GPU drivers require a Posix OS"

        # Clean up before checking disk space
        self._log.debug("Cleaning package cache and temp files before installation")
        self.node.os.clean_package_cache()

        # Check available disk space (DKMS compilation requires significant space)
        df_tool = self.node.tools[Df]
        root_partition = df_tool.get_partition_by_mountpoint("/", force_run=True)

        if root_partition:
            available_gb = root_partition.available_blocks / (1024 * 1024)
            self._log.debug(
                f"Disk space: / partition has "
                f"{available_gb:.2f} GB available "
                f"({root_partition.percentage_blocks_used}% used)"
            )
            min_size_disk_space_in_gb = 20
            if available_gb < min_size_disk_space_in_gb:
                raise LisaException(
                    f"Insufficient disk space for AMD GPU driver installation. "
                    f"Available: {available_gb:.2f} GB after cleanup, "
                    f"Required: ~{min_size_disk_space_in_gb} GB minimum. "
                    f"DKMS kernel module compilation requires significant "
                    f"temporary space. Please increase the OS disk size to "
                    f"at least 50 GB."
                )

            self._log.info(f"Disk space check passed: {available_gb:.2f} GB available")

        os_info = self.node.os.information
        codename = os_info.codename.lower()

        self._log.info(f"Installing AMD GPU driver for Ubuntu {codename}")

        # Download and install the amdgpu-install package
        installer_url = (
            f"https://repo.radeon.com/amdgpu-install/{self.ROCM_VERSION}/"
            f"ubuntu/{codename}/amdgpu-install_{self.ROCM_VERSION}."
            f"{self.ROCM_BUILD}-1_all.deb"
        )

        self._log.debug(
            f"Downloading and installing AMD GPU installer from {installer_url}"
        )
        assert isinstance(self.node.os, Posix), "AMD GPU installation requires Posix OS"

        # Download the installer .deb file
        wget_tool = self.node.tools[Wget]
        installer_deb = wget_tool.get(
            installer_url,
            str(self.node.working_path),
            f"amdgpu-install_{self.ROCM_VERSION}.{self.ROCM_BUILD}-1_all.deb",
        )

        # Install using dpkg
        result = self.node.execute(
            f"dpkg -i {installer_deb}",
            sudo=True,
            timeout=300,
        )
        result.assert_exit_code(
            0,
            f"Failed to install amdgpu-install package! "
            f"exit-code: {result.exit_code} stderr: {result.stderr}",
        )

        # Update package cache after adding AMD repositories
        self._log.debug("Updating package cache after adding AMD repositories")
        assert isinstance(self.node.os, Ubuntu), "AMD GPU driver only supports Ubuntu"
        self.node.os._initialize_package_installation()

        # Install amdgpu-dkms and rocm
        self._log.info("Installing amdgpu-dkms and rocm")

        try:
            self.node.os.install_packages(["amdgpu-dkms", "rocm"], signed=False)
        except Exception as install_error:
            dkms_log_paths = [
                "/var/lib/dkms/amdgpu/*/build/make.log",
                "/var/crash/amdgpu-dkms.*.crash",
            ]

            for log_pattern in dkms_log_paths:
                log_result = self.node.execute(
                    f"tail -50 {log_pattern} 2>/dev/null || true",
                    shell=True,
                    sudo=True,
                )
                if log_result.stdout.strip():
                    self._log.debug(
                        f"DKMS build log ({log_pattern}):\n{log_result.stdout}"
                    )

            raise LisaException(
                f"AMD GPU driver installation failed. "
                f"This is often due to insufficient disk space "
                f"during DKMS compilation. Original error: {install_error}"
            )

        # Verify DKMS build succeeded
        dkms_status = self.node.execute("dkms status amdgpu", sudo=True)
        if dkms_status.exit_code != 0:
            self._log.info(f"DKMS build may have failed. Status: {dkms_status.stdout}")

            # Check for the kernel module
            kernel_version = (
                self.node.tools[Uname].get_linux_information().kernel_version_raw
            )
            self.node.execute(
                f"ls -lh /lib/modules/{kernel_version}/updates/dkms/"
                f"amdgpu.ko* 2>&1",
                shell=True,
                sudo=True,
                expected_exit_code=0,
                expected_exit_code_failure_message="amdgpu kernel module not found",
            )

        # Remove amdgpu from deny-list if present
        # Azure VMs may have amdgpu blacklisted by default
        self._log.info("Checking for amdgpu deny-list entries")
        modprobe_dir = "/etc/modprobe.d"

        # Search for files containing "blacklist amdgpu" in /etc/modprobe.d/
        # Using grep to find which file(s) contain the blacklist entry
        search_result = self.node.execute(
            f"grep -l 'blacklist amdgpu' {modprobe_dir}/*.conf 2>/dev/null || true",
            sudo=True,
            shell=True,
        )

        if search_result.stdout.strip():
            # Found file(s) with blacklist entry
            denylist_files = search_result.stdout.strip().split("\n")

            for denylist_file in denylist_files:
                denylist_file = denylist_file.strip()
                if not denylist_file:
                    continue

                self._log.info(f"Removing amdgpu blacklist from {denylist_file}")

                # Use Sed tool to comment out the blacklist line
                sed = self.node.tools[Sed]
                sed.substitute(
                    regexp="^blacklist amdgpu",
                    replacement="# blacklist amdgpu",
                    file=denylist_file,
                    sudo=True,
                )
        else:
            self._log.debug("No amdgpu deny-list entries found in /etc/modprobe.d/")

        # Create the modules-load.d configuration file
        modules_load_dir = "/etc/modules-load.d"
        amdgpu_conf = f"{modules_load_dir}/amdgpu.conf"

        # Ensure directory exists
        mkdir = self.node.tools[Mkdir]
        mkdir.create_directory(modules_load_dir, sudo=True)

        # Write amdgpu module name to the config file
        echo = self.node.tools[Echo]
        echo.write_to_file(
            "amdgpu",
            PurePosixPath(amdgpu_conf),
            sudo=True,
            ignore_error=False,
        )

        # Clean up package cache to free disk space
        self._log.debug("Cleaning up package cache to free disk space")
        self.node.os.clean_package_cache()
