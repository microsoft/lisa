# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Tuple
from unittest import TestCase, skipUnless
from unittest.mock import Mock

from lisa.microsoft.testsuites.azure.asr_540 import _ORACLE_RTC_SCRIPT, _Scenario
from lisa.microsoft.testsuites.azure.asr_540_kernel import kernel_install_script

_GIT_BASH = (
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git/bin/bash.exe"
)
_BASH = (
    str(_GIT_BASH) if os.name == "nt" and _GIT_BASH.is_file() else shutil.which("bash")
)


@skipUnless(_BASH, "Bash is required to exercise guest clock scripts")
class Asr540ClockScriptTestCase(TestCase):
    def _run(
        self,
        rtc: str,
        conversion_fails: bool = False,
        sync_fails: bool = False,
        chrony_missing: bool = False,
        adjtime: str = "UTC",
    ) -> subprocess.CompletedProcess[str]:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "adjtime").write_text(f"0\n0\n{adjtime}\n")
            script = _ORACLE_RTC_SCRIPT.replace(
                "/etc/adjtime", (root / "adjtime").as_posix()
            )
            setup = (
                f"rtc={shlex.quote(rtc)}\n"
                f"conversion_status={int(conversion_fails)}\n"
                f"sync_status={int(sync_fails)}\n"
                f"chrony_missing={int(chrony_missing)}\n"
                + r"""
id() { echo 0; }
command() {
    if [ "$2" = chronyc ] && [ "$chrony_missing" = 1 ]; then return 1; fi
    return 0
}
timedatectl() {
    if [ "$1" = show ]; then echo "$rtc"; else
        echo "RTC_CONVERTED"
        [ "$conversion_status" = 0 ] || return 1
        rtc=no
    fi
}
systemctl() { return 0; }
chronyc() { echo "CHRONYC $*"; return "$sync_status"; }
"""
            )
            return subprocess.run(
                [str(_BASH), "--noprofile", "--norc", "-c", setup + script],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )

    def test_converts_local_rtc_and_leaves_existing_utc_unchanged(self) -> None:
        for rtc in ("yes", "no"):
            with self.subTest(rtc=rtc):
                result = self._run(rtc)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(rtc == "yes", "RTC_CONVERTED" in result.stdout)
                self.assertIn("LISA_ASR_RTC=UTC", result.stdout)
                self.assertIn("CHRONYC makestep", result.stdout)
                self.assertIn("CHRONYC waitsync 60 0.5", result.stdout)
                self.assertIn("LISA_ASR_CLOCK_SYNCHRONIZED=yes", result.stdout)

    def test_fails_closed_when_rtc_conversion_or_verification_fails(self) -> None:
        for rtc, conversion_fails, adjtime in (
            ("yes", True, "UTC"),
            ("unknown", False, "UTC"),
            ("no", False, "LOCAL"),
        ):
            with self.subTest(rtc=rtc, adjtime=adjtime):
                result = self._run(rtc, conversion_fails, adjtime=adjtime)
                self.assertNotEqual(0, result.returncode)
                self.assertNotIn("LISA_ASR_RTC=UTC", result.stdout)

    def test_unavailable_or_unsynchronized_chrony_is_not_a_false_sync_pass(
        self,
    ) -> None:
        for sync_fails, chrony_missing in ((True, False), (False, True)):
            with self.subTest(sync_fails=sync_fails, chrony_missing=chrony_missing):
                result = self._run(
                    "no", sync_fails=sync_fails, chrony_missing=chrony_missing
                )
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertIn("LISA_ASR_RTC=UTC", result.stdout)
                self.assertIn("WARNING:", result.stdout)
                self.assertNotIn("LISA_ASR_CLOCK_SYNCHRONIZED=yes", result.stdout)


@skipUnless(_BASH, "Bash is required to exercise guest kernel scripts")
class Asr540KernelScriptTestCase(TestCase):
    def _run(
        self,
        distro: str,
        requested: str,
        target: str,
        current: str = "old-kernel",
        available: str = "",
        fail_install: bool = False,
    ) -> Tuple[subprocess.CompletedProcess[str], str, str]:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (
                "boot/grub",
                "boot/grub2",
                "etc/default",
                f"lib/modules/{target}",
            ):
                (root / name).mkdir(parents=True, exist_ok=True)
            (root / "boot" / f"vmlinuz-{target}").touch()
            menu = (
                "submenu 'Advanced options' {\n"
                f"menuentry 'Linux, with Linux {target} (recovery mode)' {{}}\n"
                f"menuentry 'Linux, with Linux {target}' {{}}\n"
                "}\n"
            )
            for name in ("grub", "grub2"):
                (root / "boot" / name / "grub.cfg").write_text(menu)
            script = kernel_install_script(distro, requested)
            for prefix in ("/boot", "/lib/modules", "/etc/default"):
                script = script.replace(prefix, root.as_posix() + prefix)
            script = script.replace(
                "/var/log/lisa-asr-kernel.log", (root / "kernel.log").as_posix()
            )
            setup = (
                f"root={shlex.quote(root.as_posix())}\n"
                f"current={shlex.quote(current)}\n"
                f"available={shlex.quote(available)}\n"
                f"fixture_target={shlex.quote(target)}\n"
                f"install_status={int(fail_install)}\n"
                + r"""
id() { echo 0; }
uname() { if [ "$1" = -m ]; then echo x86_64; else echo "$current"; fi; }
apt-cache() { printf '%s\n' "$available"; }
apt-get() {
    echo "apt-get $*" >> "$root/commands"
    case " $* " in *" install "*) return "$install_status" ;; esac
}
yum() {
    echo "yum $*" >> "$root/commands"
    if [ "$1" = -q ]; then printf '%s\n' "$available"; else return "$install_status"; fi
}
zypper() {
    echo "zypper $*" >> "$root/commands"
    if [ "$2" = search ]; then
        printf '%s\n' "$available"
    else return "$install_status"; fi
}
rpm() { printf '%s/boot/vmlinuz-%s\n' "$root" "$fixture_target"; }
update-grub() { echo update-grub >> "$root/commands"; }
grub2-mkconfig() { echo grub2-mkconfig >> "$root/commands"; }
grubby() {
    echo "grubby $*" >> "$root/commands"
    if [ "$1" = --set-default ]; then
        printf '%s\n' "$2" > "$root/default-kernel"
    else cat "$root/default-kernel"; fi
}
"""
            )
            result = subprocess.run(
                [str(_BASH), "--noprofile", "--norc", "-c", setup + script],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            commands = root / "commands"
            defaults = (
                root / "etc/default/grub"
                if distro.startswith("sles")
                else root / "etc/default/grub.d/99-lisa-asr-kernel.cfg"
            )
            return (
                result,
                commands.read_text() if commands.exists() else "",
                defaults.read_text() if defaults.exists() else "",
            )

    def test_exact_ubuntu_kernel_pins_boot_entry_and_forces_initrd(self) -> None:
        result, commands, defaults = self._run(
            "ubuntu", "6.8.0-1070-generic", "6.8.0-1070-generic"
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("install linux-image-6.8.0-1070-generic", commands)
        self.assertIn("Advanced options>Linux, with Linux 6.8.0-1070-generic", defaults)
        self.assertNotIn("recovery mode", defaults)
        self.assertIn('GRUB_FORCE_PARTUUID=""', defaults)

    def test_apt_latest_selects_only_requested_series_and_flavor(self) -> None:
        for distro, flavor in (("ubuntu", "azure"), ("debian", "cloud-amd64")):
            with self.subTest(distro=distro):
                target = f"6.8.0-1073-{flavor}"
                available = "\n".join(
                    f"linux-image-{version} description"
                    for version in (
                        f"6.8.0-1070-{flavor}",
                        target,
                        f"6.80.0-9999-{flavor}",
                        "6.8.0-9999-generic",
                    )
                )
                result, commands, _ = self._run(
                    distro, "latest_6.8", target, available=available
                )
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertIn(f"LISA_ASR_KERNEL={target}", result.stdout)
                self.assertIn(f"install linux-image-{target}", commands)

    def test_current_kernel_is_pinned_without_reinstalling(self) -> None:
        target = "6.8.0-1070-azure"
        result, commands, defaults = self._run("ubuntu", target, target, current=target)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertNotIn("apt-get", commands)
        self.assertIn(f"Linux, with Linux {target}", defaults)
        self.assertIn(f"LISA_ASR_KERNEL={target}", result.stdout)

    def test_rpm_exact_release_selects_boot_kernel_even_when_downgrading(self) -> None:
        for distro, target, package in (
            ("rhel", "5.14.0-570.12.1.el9_6.x86_64", "kernel"),
            ("almalinux", "5.14.0-570.12.1.el9_6.x86_64", "kernel"),
            ("rocky", "5.14.0-570.12.1.el9_6.x86_64", "kernel"),
            ("ol", "5.15.0-305.176.4.el9uek.x86_64", "kernel-uek"),
        ):
            with self.subTest(distro=distro):
                result, commands, _ = self._run(distro, target, target)
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertIn(f"yum -y install {package}-{target}", commands)
                self.assertIn("grubby --set-default", commands)

    def test_rpm_latest_selects_requested_series_and_architecture(self) -> None:
        target = "5.15.0-305.176.4.el9uek.x86_64"
        available = "\n".join(
            (
                "kernel-uek.x86_64 5.15.0-305.176.4.el9uek repo",
                "kernel-uek.x86_64 6.12.0-1.el9uek repo",
                "kernel-uek.aarch64 5.15.0-999.el9uek repo",
            )
        )
        result, commands, _ = self._run(
            "ol", "latest_5.15-uek", target, available=available
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn(f"install kernel-uek-{target}", commands)
        self.assertIn(f"LISA_ASR_KERNEL={target}", result.stdout)

    def test_suse_maps_package_revision_to_actual_kernel_release(self) -> None:
        for requested in ("6.4.0-150600.23.47-azure", "latest_6.4-azure"):
            with self.subTest(requested=requested):
                target = "6.4.0-150600.23.47-azure"
                available = (
                    " | kernel-azure | package | 6.4.0-150600.23.47.1 | x86_64 | repo\n"
                    " | kernel-azure | package | 6.12.0-1.1 | x86_64 | repo\n"
                )
                result, commands, defaults = self._run(
                    "sles", requested, target, available=available
                )
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertIn("kernel-azure=6.4.0-150600.23.47.1", commands)
                self.assertIn(f"Linux, with Linux {target}", defaults)
                self.assertIn(f"LISA_ASR_KERNEL={target}", result.stdout)

    def test_missing_series_or_package_failure_never_reports_success(self) -> None:
        for available, fail_install in (
            ("", False),
            ("linux-image-6.8.0-1070-azure description", True),
        ):
            with self.subTest(fail_install=fail_install):
                result, _, _ = self._run(
                    "ubuntu",
                    "latest_6.8",
                    "6.8.0-1070-azure",
                    available=available,
                    fail_install=fail_install,
                )
                self.assertNotEqual(0, result.returncode)
                self.assertNotIn("LISA_ASR_KERNEL=", result.stdout)

    def test_missing_disk_probe_tools_fail_guest_eligibility(self) -> None:
        scenario = object.__new__(_Scenario)
        scenario.source = Mock()
        scenario.log = Mock()
        scenario._command = Mock(side_effect=["ubuntu\n24.04\nx86_64", "", "kernel"])
        scenario._check_guest()
        script = scenario._command.call_args_list[1].args[1]
        for missing in ("wipefs", "readlink"):
            with self.subTest(missing=missing):
                setup = (
                    f"missing={shlex.quote(missing)}\n"
                    'command() { [ "$2" != "$missing" ]; }\n'
                )
                result = subprocess.run(
                    [str(_BASH), "--noprofile", "--norc", "-c", setup + script],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertNotEqual(0, result.returncode)
                self.assertIn(f"Missing required guest tool: {missing}", result.stdout)

    def _scratch_disk_script(self) -> str:
        scenario = object.__new__(_Scenario)
        scenario.source = Mock()
        scenario.arm = Mock()
        scenario._create = Mock()
        scenario._command = Mock(side_effect=["sda\nsdb", ""])
        scenario._vm = Mock(
            return_value={
                "location": "centralus",
                "properties": {"storageProfile": {"dataDisks": []}},
            }
        )
        scenario._write_data = Mock()
        scenario.source_id = "/source"
        scenario.source_rg = "/source-rg"
        scenario.mount = "/scratch"
        scenario.run_id = "run"
        scenario.name = "test"
        scenario._prepare_disk()
        return str(scenario._command.call_args.args[1])

    def _run_scratch_probe(
        self,
        link: bool = True,
        target: str = "/dev/sdd",
        probe: str = "",
        uuid_mode: str = "skip",
        late_block: bool = False,
        device_type: str = "disk",
        signature_probe: str = "",
    ) -> subprocess.CompletedProcess[str]:
        setup = (
            f"link={int(link)}\ntarget={shlex.quote(target)}\n"
            f"mount_probe={shlex.quote(probe)}\n"
            f"uuid_mode={shlex.quote(uuid_mode)}\n"
            f"late_block={int(late_block)}\n"
            f"device_type={shlex.quote(device_type)}\n"
            f"signature_probe={shlex.quote(signature_probe)}\n"
            "slept=0\n"
            + r"""
test() {
    case "$1" in
        -L) builtin test "$link" = 1 ;;
        -b) builtin test -n "$2" && {
            builtin test "$late_block" = 0 || builtin test "$slept" = 1
        } ;;
        *) builtin test "$@" ;;
    esac
}
readlink() { printf '%s\n' "$target"; }
lsblk() {
    if [ "$3" = TYPE ]; then
        if [ "$device_type" = failed ]; then return 1; fi
        printf '%s\n' "$device_type"
    elif [ "$1" = -nr ]; then
        if [ "$mount_probe" = failed ]; then return 1; fi
        printf '%s\n' "$mount_probe"
    else
        printf 'sda 0:0:0:0\nsdb 1:0:0:0\nsdc 9:0:0:0\n'
    fi
}
seq() { echo 1; }
sleep() { slept=1; }
wipefs() {
    [ "$1" = --no-act ] || { echo 'UNEXPECTED MUTATION'; return 1; }
    if [ "$signature_probe" = failed ]; then return 2; fi
    printf '%s' "$signature_probe"
}
blkid() {
    case "$uuid_mode" in
        failed) return 1 ;;
        empty) return 0 ;;
        value) echo '11111111-2222-3333-4444-555555555555' ;;
        *) return 2 ;;
    esac
}
mkfs.ext4() {
    printf 'FORMAT %s\n' "${@: -1}"
    if [ "$uuid_mode" = skip ]; then return 93; fi
}
mkdir() { :; }
mount() { :; }
sync() { :; }
set -eu
"""
        )
        with TemporaryDirectory() as directory:
            fstab = Path(directory) / "fstab"
            script = self._scratch_disk_script().replace("/etc/fstab", fstab.as_posix())
            result = subprocess.run(
                [str(_BASH), "--noprofile", "--norc", "-c", setup + script],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if uuid_mode in ("failed", "empty"):
                self.assertFalse(fstab.exists())
            elif uuid_mode == "value":
                self.assertIn(
                    "UUID=11111111-2222-3333-4444-555555555555 /scratch ",
                    fstab.read_text(),
                )
        self.assertNotIn("UNEXPECTED MUTATION", result.stdout)
        return result

    def test_scratch_disk_uses_azure_controller_link_not_same_lun_elsewhere(
        self,
    ) -> None:
        result = self._run_scratch_probe()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("FORMAT /dev/sdd", result.stdout)
        for link, target in ((False, "/dev/sdd"), (True, "/dev/sda"), (True, "")):
            with self.subTest(link=link, target=target):
                result = self._run_scratch_probe(link=link, target=target)
                self.assertNotEqual(0, result.returncode)
                self.assertNotIn("FORMAT", result.stdout)

    def test_scratch_target_must_be_a_whole_disk(self) -> None:
        for device_type in ("part", "lvm", "", "disk\npart", "failed"):
            with self.subTest(device_type=device_type):
                result = self._run_scratch_probe(
                    target="/dev/sda1", device_type=device_type
                )
                self.assertNotEqual(0, result.returncode)
                self.assertNotIn("FORMAT", result.stdout)

    def test_scratch_disk_failed_or_mounted_probe_never_formats(self) -> None:
        for probe in ("failed", "/", " /mnt/data \n"):
            with self.subTest(probe=probe):
                result = self._run_scratch_probe(probe=probe)
                self.assertNotEqual(0, result.returncode)
                self.assertNotIn("FORMAT", result.stdout)

    def test_scratch_disk_probe_errors_and_signatures_never_format(self) -> None:
        for probe in ("failed", "DEVICE OFFSET TYPE\nsdd 0x438 ext4"):
            with self.subTest(probe=probe):
                result = self._run_scratch_probe(signature_probe=probe)
                self.assertNotEqual(0, result.returncode)
                self.assertNotIn("FORMAT", result.stdout)

    def test_disk_appearing_after_final_poll_never_bypasses_identity_check(
        self,
    ) -> None:
        for target in ("/dev/sda", "/dev/sdd"):
            result = self._run_scratch_probe(target=target, late_block=True)
            self.assertNotEqual(0, result.returncode)
            self.assertNotIn("FORMAT", result.stdout)

    def test_scratch_uuid_must_resolve_before_persisting_mount(self) -> None:
        for mode in ("failed", "empty", "value"):
            with self.subTest(mode=mode):
                result = self._run_scratch_probe(uuid_mode=mode)
                self.assertEqual(mode == "value", result.returncode == 0)
