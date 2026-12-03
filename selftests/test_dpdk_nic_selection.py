# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import sys
from pathlib import Path, PurePosixPath
from unittest import TestCase
from unittest.mock import MagicMock, patch

from lisa.nic import NicInfo, Nics
from lisa.tools import Ip, Readlink
from lisa.util import LisaException, LisaTimeoutException

# DPDK extensions import sibling modules through the runner's extension path.
with patch.object(sys, "path", [str(Path(__file__).parents[1] / "lisa"), *sys.path]):
    from lisa.microsoft.testsuites.dpdk import dpdkutil


class DpdkNicSelectionTestCase(TestCase):
    def setUp(self) -> None:
        self.node = MagicMock()
        self.nic = NicInfo("eth2", "vf-old", "0000:01:00.0")
        self.nic.dev_uuid = "device-1"
        self.nic.mac_addr = "aa:bb:cc:dd:ee:ff"
        self.nic.driver_sysfs_path = PurePosixPath(dpdkutil.HV_NETVSC_SYSFS_PATH)
        self.inventory = Nics(self.node)
        self.inventory.nics[self.nic.name] = self.nic
        self.node.nics.get_nic_by_identity.side_effect = (
            self.inventory.get_nic_by_identity
        )

    def test_identity_must_be_unique_and_consistent(self) -> None:
        lookup = self.inventory.get_nic_by_identity
        self.assertIs(lookup(self.nic.dev_uuid, self.nic.mac_addr.upper()), self.nic)
        for uuid, mac in [
            ("", ""),
            ("other", self.nic.mac_addr),
            ("device-1", "other"),
        ]:
            with self.subTest(uuid=uuid, mac=mac), self.assertRaises(LisaException):
                lookup(uuid, mac)
        other = NicInfo("eth3")
        other.mac_addr = self.nic.mac_addr
        self.inventory.nics[other.name] = other
        with self.assertRaisesRegex(LisaException, "eth2.*eth3"):
            lookup("", self.nic.mac_addr)

    def test_already_bound_device_fails_preflight_without_writes(self) -> None:
        driver = self.node.tools[Readlink].get_canonical_path
        driver.return_value = dpdkutil.UIO_HV_GENERIC_SYSFS_PATH
        with self.assertRaisesRegex(LisaException, "live driver=.*uio_hv_generic"):
            dpdkutil._select_test_nics(
                self.node, [(self.nic.dev_uuid, self.nic.mac_addr)], dpdkutil.Pmd.NETVSC
            )
        self.node.nics.reload.assert_called_once_with()
        self.node.nics.unbind.assert_not_called()
        self.node.nics.bind.assert_not_called()

    def test_late_vf_with_reused_name_only_takes_down_verified_port(self) -> None:
        unrelated = (self.nic.lower, "other-mac", self.nic.pci_slot, "")
        renamed = ("vf-new", self.nic.mac_addr, self.nic.pci_slot, "")
        with patch.object(
            dpdkutil,
            "_list_vf_netdevs",
            side_effect=[[unrelated], [unrelated, renamed]],
        ):
            dpdkutil.do_pmd_driver_setup(
                self.node, [self.nic], MagicMock(is_mana=True), dpdkutil.Pmd.FAILSAFE
            )
        self.node.tools[Ip].down.assert_called_once_with("vf-new")
        self.assertEqual(self.nic.lower, "vf-new")
        self.node.nics.unbind.assert_not_called()
        self.node.nics.bind.assert_not_called()

    def test_cleanup_uses_live_driver_and_restored_interface(self) -> None:
        driver = self.node.tools[Readlink].get_canonical_path
        driver.return_value = dpdkutil.UIO_HV_GENERIC_SYSFS_PATH
        restored = NicInfo("eth-restored")
        self.inventory.nics.clear()
        restored.dev_uuid, restored.mac_addr = self.nic.dev_uuid, self.nic.mac_addr
        self.inventory.nics[restored.name] = restored
        kit = MagicMock(node=self.node, test_nics=[self.nic])
        kit.testpmd.is_mana = False
        dpdkutil.undo_pmd_driver_setup(kit, dpdkutil.Pmd.NETVSC)
        self.node.nics.unbind_by_uuid.assert_called_once_with(
            self.nic.dev_uuid, dpdkutil.UIO_HV_GENERIC_SYSFS_PATH
        )
        self.node.nics.bind_by_uuid.assert_called_once_with(
            self.nic.dev_uuid, dpdkutil.HV_NETVSC_SYSFS_PATH
        )
        self.node.tools[Ip].up.assert_called_once_with("eth-restored")

    def test_missing_vf_reports_state_without_driver_recovery(self) -> None:
        self.node.tools[
            Readlink
        ].get_canonical_path.return_value = dpdkutil.UIO_HV_GENERIC_SYSFS_PATH
        with patch.object(
            dpdkutil, "check_till_timeout", side_effect=LisaTimeoutException("expired")
        ), self.assertRaisesRegex(LisaException, "uio_hv_generic.*PCI netdevs"):
            dpdkutil._wait_for_vf(self.node, self.nic)
        self.node.nics.unbind.assert_not_called()
        self.node.nics.bind.assert_not_called()
